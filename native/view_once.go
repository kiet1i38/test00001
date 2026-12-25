package main

import (
	"errors"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

const (
	maxViewOnceRefs = 100
	viewOnceRefTTL  = 24 * time.Hour

	viewOncePhotoOpenedLabel = "[View-once photo: opened]"
	replayPhotoOpenedLabel   = "[Replay photo: opened]"
	viewOnceVideoOpenedLabel = "[View-once video: opened]"
	replayVideoOpenedLabel   = "[Replay video: opened]"
)

var (
	errViewOnceUnavailable   = errors.New("This photo can no longer be opened here. Open it in Messenger.")
	errViewOnceAlreadyOpened = errors.New("Already opened.")
)

type viewOnceLabelKind uint8

const (
	viewOnceLabelOther viewOnceLabelKind = iota
	viewOnceLabelPhoto
	viewOnceLabelReplay
	viewOnceLabelPhotoOpened
	viewOnceLabelReplayOpened
	viewOnceLabelVideo
	viewOnceLabelReplayVideo
	viewOnceLabelVideoOpened
	viewOnceLabelReplayVideoOpened
)

func viewOnceLabelKindForText(text string) viewOnceLabelKind {
	switch text {
	case viewOncePhotoLabel:
		return viewOnceLabelPhoto
	case replayPhotoLabel:
		return viewOnceLabelReplay
	case viewOncePhotoOpenedLabel:
		return viewOnceLabelPhotoOpened
	case replayPhotoOpenedLabel:
		return viewOnceLabelReplayOpened
	case viewOnceVideoLabel:
		return viewOnceLabelVideo
	case replayVideoLabel:
		return viewOnceLabelReplayVideo
	case viewOnceVideoOpenedLabel:
		return viewOnceLabelVideoOpened
	case replayVideoOpenedLabel:
		return viewOnceLabelReplayVideoOpened
	default:
		return viewOnceLabelOther
	}
}

func viewOnceLabelForReplay(replay bool) string {
	if replay {
		return replayPhotoLabel
	}
	return viewOncePhotoLabel
}

func viewOnceOpenedLabelForReplay(replay bool) string {
	return viewOnceOpenedLabelForMedia(replay, false)
}

func viewOnceOpenedLabelForMedia(replay, video bool) string {
	if video {
		if replay {
			return replayVideoOpenedLabel
		}
		return viewOnceVideoOpenedLabel
	}
	if replay {
		return replayPhotoOpenedLabel
	}
	return viewOncePhotoOpenedLabel
}

func viewOnceOpenedStateForText(text string) string {
	switch viewOnceLabelKindForText(text) {
	case viewOnceLabelPhotoOpened, viewOnceLabelReplayOpened,
		viewOnceLabelVideoOpened, viewOnceLabelReplayVideoOpened:
		return "opened"
	default:
		return ""
	}
}

// viewOnceDuplicatePreservesOpened reports whether an incoming label must not
// replace the persisted sent or opened state for the same Raven message.
func viewOnceDuplicatePreservesOpened(previous, incoming string) bool {
	if previousInfo, ok := parseViewOnceSentLabel(previous); ok {
		if incomingInfo, incomingOK := parseViewOnceSentLabel(incoming); incomingOK {
			return previousInfo.opened && !incomingInfo.opened && previousInfo.replay == incomingInfo.replay && previousInfo.video == incomingInfo.video
		}
		return incoming == viewOnceReceivedLabel(previousInfo.replay, previousInfo.video)
	}
	switch previous {
	case viewOncePhotoOpenedLabel:
		return incoming == viewOncePhotoLabel
	case replayPhotoOpenedLabel:
		return incoming == replayPhotoLabel
	case viewOnceVideoOpenedLabel:
		return incoming == viewOnceVideoLabel
	case replayVideoOpenedLabel:
		return incoming == replayVideoLabel
	default:
		return false
	}
}

func preserveViewOnceOpenedText(previous *cachedMessage, incoming string) string {
	if previous != nil && viewOnceDuplicatePreservesOpened(previous.text, incoming) {
		return previous.text
	}
	return incoming
}

func viewOnceSnippetWouldReopen(snippet, incoming string) bool {
	return viewOnceDuplicatePreservesOpened(snippet, incoming)
}

type viewOnceKey struct {
	threadID  int64
	messageID string
}

type viewOnceRef struct {
	media  *mediaRef
	replay bool
	video  bool
}

type viewOnceEntry struct {
	ref       *mediaRef
	senderID  int64
	replay    bool
	video     bool
	remaining int
	expiresAt time.Time
	claimed   bool
	deleted   bool
}

type viewOnceEntrySnapshot struct {
	key      viewOnceKey
	senderID int64
	replay   bool
	video    bool
}

// viewOnceStore is deliberately independent of messageCache's attachment
// maps and cacheStore snapshots. Its refs exist only in this process.
type viewOnceStore struct {
	mu      sync.Mutex
	entries map[viewOnceKey]*viewOnceEntry
	order   []viewOnceKey
	now     func() time.Time
}

func newViewOnceStore() *viewOnceStore {
	return &viewOnceStore{
		entries: make(map[viewOnceKey]*viewOnceEntry),
		now:     time.Now,
	}
}

func (s *viewOnceStore) initializeLocked() {
	if s.entries == nil {
		s.entries = make(map[viewOnceKey]*viewOnceEntry)
	}
	if s.now == nil {
		s.now = time.Now
	}
}

func cloneViewOnceMediaRef(ref *mediaRef) *mediaRef {
	if ref == nil {
		return nil
	}
	cloned := *ref
	if ref.integral != nil {
		integral, ok := proto.Clone(ref.integral).(*waMediaTransport.WAMediaTransport_Integral)
		if !ok || integral == nil {
			return nil
		}
		cloned.integral = integral
	}
	return &cloned
}

func wipeViewOnceMediaRef(ref *mediaRef) {
	if ref == nil {
		return
	}
	if ref.integral != nil {
		clear(ref.integral.MediaKey)
		clear(ref.integral.FileSHA256)
		clear(ref.integral.FileEncSHA256)
		ref.integral.MediaKey = nil
		ref.integral.FileSHA256 = nil
		ref.integral.FileEncSHA256 = nil
		ref.integral.DirectPath = nil
		ref.integral.MediaKeyTimestamp = nil
		ref.integral = nil
	}
	ref.Name = ""
	ref.Image = false
	ref.mediaType = ""
	ref.advertisedSize = 0
	ref.width, ref.height = 0, 0
	ref.objectID = ""
	ref.serverMediaType = ""
}

func validViewOnceMediaRef(ref *mediaRef) bool {
	if ref == nil || ref.integral == nil || ref.integral.GetDirectPath() == "" ||
		len(ref.integral.GetMediaKey()) == 0 || ref.advertisedSize > uint64(maxMediaSize) {
		return false
	}
	if ref.Image {
		return ref.mediaType == whatsmeow.MediaImage
	}
	return ref.mediaType == whatsmeow.MediaVideo
}

func (s *viewOnceStore) deleteLocked(key viewOnceKey) {
	entry, ok := s.entries[key]
	if !ok {
		return
	}
	delete(s.entries, key)
	entry.deleted = true
	wipeViewOnceMediaRef(entry.ref)
	entry.ref = nil
	for i := 0; i < len(s.order); i++ {
		if s.order[i] == key {
			s.order = append(s.order[:i], s.order[i+1:]...)
			i--
		}
	}
}

func (s *viewOnceStore) purgeExpiredLocked(now time.Time) {
	for key, entry := range s.entries {
		if entry == nil || entry.deleted || !now.Before(entry.expiresAt) {
			s.deleteLocked(key)
		}
	}
}

func (s *viewOnceStore) evictOldestLocked() {
	for len(s.entries) >= maxViewOnceRefs {
		var key viewOnceKey
		found := false
		for _, candidate := range s.order {
			if _, ok := s.entries[candidate]; ok {
				key, found = candidate, true
				break
			}
		}
		if !found {
			for candidate := range s.entries {
				key, found = candidate, true
				break
			}
		}
		if !found {
			return
		}
		s.deleteLocked(key)
	}
}

// put retains a ref only once. Redelivery cannot replace a live ref, reset its
// replay count, or extend its expiry.
func (s *viewOnceStore) put(key viewOnceKey, senderID int64, replay bool, ref *mediaRef) bool {
	video := ref != nil && !ref.Image
	return s.putWithMedia(key, senderID, replay, video, ref)
}

func (s *viewOnceStore) putWithMedia(key viewOnceKey, senderID int64, replay, video bool, ref *mediaRef) bool {
	if s == nil || key.threadID <= 0 || key.messageID == "" || senderID <= 0 || !validViewOnceMediaRef(ref) {
		return false
	}
	if ref.Image == video {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	now := s.now()
	s.purgeExpiredLocked(now)
	if _, exists := s.entries[key]; exists {
		return false
	}
	cloned := cloneViewOnceMediaRef(ref)
	if cloned == nil {
		return false
	}
	s.evictOldestLocked()
	remaining := 1
	if replay {
		remaining = 2
	}
	s.entries[key] = &viewOnceEntry{
		ref: cloned, senderID: senderID, replay: replay, video: video, remaining: remaining,
		expiresAt: now.Add(viewOnceRefTTL),
	}
	s.order = append(s.order, key)
	return true
}

func (s *viewOnceStore) has(key viewOnceKey) bool {
	if s == nil {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	s.purgeExpiredLocked(s.now())
	entry := s.entries[key]
	return entry != nil && !entry.deleted && entry.ref != nil
}

func (s *viewOnceStore) count() int {
	if s == nil {
		return 0
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	s.purgeExpiredLocked(s.now())
	return len(s.entries)
}

func (s *viewOnceStore) snapshot() []viewOnceEntrySnapshot {
	if s == nil {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	s.purgeExpiredLocked(s.now())
	items := make([]viewOnceEntrySnapshot, 0, len(s.entries))
	for key, entry := range s.entries {
		if entry != nil && !entry.deleted {
			items = append(items, viewOnceEntrySnapshot{key: key, senderID: entry.senderID, replay: entry.replay, video: entry.video})
		}
	}
	return items
}

func (s *viewOnceStore) delete(key viewOnceKey) {
	if s == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	s.deleteLocked(key)
}

func (s *viewOnceStore) removeThread(threadID int64) {
	if s == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	for key := range s.entries {
		if key.threadID == threadID {
			s.deleteLocked(key)
		}
	}
}

func (s *viewOnceStore) clear() {
	if s == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	for key := range s.entries {
		s.deleteLocked(key)
	}
	s.order = nil
}

type viewOnceClaim struct {
	store    *viewOnceStore
	key      viewOnceKey
	entry    *viewOnceEntry
	ref      *mediaRef
	finished bool
}

func (s *viewOnceStore) claim(key viewOnceKey) (*viewOnceClaim, error) {
	if s == nil {
		return nil, errViewOnceUnavailable
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.initializeLocked()
	s.purgeExpiredLocked(s.now())
	entry := s.entries[key]
	if entry == nil || entry.deleted || entry.ref == nil {
		return nil, errViewOnceUnavailable
	}
	if entry.claimed {
		return nil, errViewOnceAlreadyOpened
	}
	cloned := cloneViewOnceMediaRef(entry.ref)
	if cloned == nil {
		s.deleteLocked(key)
		return nil, errViewOnceUnavailable
	}
	entry.claimed = true
	return &viewOnceClaim{store: s, key: key, entry: entry, ref: cloned}, nil
}

func (c *viewOnceClaim) valid() bool {
	if c == nil || c.store == nil || c.finished {
		return false
	}
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	c.store.initializeLocked()
	current := c.store.entries[c.key]
	if current != c.entry || current == nil || current.deleted || current.ref == nil {
		return false
	}
	if !c.store.now().Before(current.expiresAt) {
		c.store.deleteLocked(c.key)
		return false
	}
	return true
}

func (c *viewOnceClaim) matches(senderID int64, replay bool) bool {
	return c.matchesMedia(senderID, replay, false)
}

func (c *viewOnceClaim) matchesMedia(senderID int64, replay, video bool) bool {
	if c == nil || c.store == nil || c.finished {
		return false
	}
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	c.store.initializeLocked()
	current := c.store.entries[c.key]
	if current != c.entry || current == nil || current.deleted || current.ref == nil ||
		current.senderID != senderID || current.replay != replay || current.video != video || current.remaining <= 0 {
		return false
	}
	if !c.store.now().Before(current.expiresAt) {
		c.store.deleteLocked(c.key)
		return false
	}
	return true
}

func (c *viewOnceClaim) remaining() int {
	if c == nil || c.store == nil || c.finished {
		return 0
	}
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	current := c.store.entries[c.key]
	if current != c.entry || current == nil || current.deleted {
		return 0
	}
	return current.remaining
}

func (c *viewOnceClaim) wipe() {
	if c == nil {
		return
	}
	wipeViewOnceMediaRef(c.ref)
	c.ref = nil
}

// release makes a failed download or definite notice failure retryable. The
// stored ref is untouched; only the claimed copy is wiped.
func (c *viewOnceClaim) release() {
	if c == nil || c.store == nil {
		return
	}
	c.store.mu.Lock()
	if !c.finished {
		current := c.store.entries[c.key]
		if current == c.entry && current != nil && !current.deleted {
			if !c.store.now().Before(current.expiresAt) {
				c.store.deleteLocked(c.key)
			} else {
				current.claimed = false
			}
		}
		c.finished = true
	}
	c.store.mu.Unlock()
	c.wipe()
}

// complete consumes one confirmed or unconfirmed opening. For the final open
// it calls markFinal while holding the store lock, then removes and wipes the
// stored ref. A failed mark still consumes the opening and never permits a
// retry that could return the picture.
func (c *viewOnceClaim) complete(markFinal func() bool) (remaining int, final bool, ok bool) {
	if c == nil || c.store == nil || c.finished {
		return 0, false, false
	}
	c.store.mu.Lock()
	current := c.store.entries[c.key]
	if current != c.entry || current == nil || current.deleted || current.ref == nil || current.remaining <= 0 {
		c.finished = true
		c.store.mu.Unlock()
		c.wipe()
		return 0, false, false
	}
	if !c.store.now().Before(current.expiresAt) {
		c.store.deleteLocked(c.key)
		c.finished = true
		c.store.mu.Unlock()
		c.wipe()
		return 0, false, false
	}
	final = current.remaining <= 1
	if final && markFinal != nil && !markFinal() {
		c.store.deleteLocked(c.key)
		c.finished = true
		c.store.mu.Unlock()
		c.wipe()
		return 0, true, false
	}
	if final {
		c.store.deleteLocked(c.key)
		remaining = 0
	} else {
		current.remaining--
		current.claimed = false
		remaining = current.remaining
	}
	c.finished = true
	c.store.mu.Unlock()
	c.wipe()
	return remaining, final, true
}

type viewOnceCacheState struct {
	exists    bool
	encrypted bool
	unsent    bool
	fromMe    bool
	senderID  int64
	kind      viewOnceLabelKind
	timestamp int64
}

func (c *messageCache) viewOnceState(threadID int64, messageID string) viewOnceCacheState {
	if c == nil {
		return viewOnceCacheState{}
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	msg := c.messagesByThread[threadID][messageID]
	if msg == nil {
		return viewOnceCacheState{}
	}
	thread := c.threads[threadID]
	return viewOnceCacheState{
		exists: true, encrypted: thread != nil && thread.encrypted, unsent: msg.unsent,
		fromMe:   msg.fromMe || (c.selfID != 0 && msg.senderID == c.selfID),
		senderID: msg.senderID, kind: viewOnceLabelKindForText(msg.text), timestamp: msg.timestamp,
	}
}

// markViewOnceOpened is intentionally narrow: it changes only the matching
// incoming photo/video label (or accepts an already matching opened tombstone).
func (c *messageCache) markViewOnceOpened(threadID int64, messageID string, senderID int64, replay bool) bool {
	return c.markViewOnceOpenedForMedia(threadID, messageID, senderID, replay, false)
}

func (c *messageCache) markViewOnceOpenedForMedia(threadID int64, messageID string, senderID int64, replay, video bool) bool {
	if c == nil || threadID <= 0 || messageID == "" || senderID <= 0 {
		return false
	}
	c.mu.Lock()
	msg := c.messagesByThread[threadID][messageID]
	if msg == nil || msg.unsent || msg.senderID != senderID ||
		msg.fromMe || (c.selfID != 0 && msg.senderID == c.selfID) {
		c.mu.Unlock()
		return false
	}
	kind := viewOnceLabelKindForText(msg.text)
	expected := viewOnceLabelPhoto
	openedKind := viewOnceLabelPhotoOpened
	if video {
		expected = viewOnceLabelVideo
		openedKind = viewOnceLabelVideoOpened
		if replay {
			expected = viewOnceLabelReplayVideo
			openedKind = viewOnceLabelReplayVideoOpened
		}
	} else if replay {
		expected = viewOnceLabelReplay
		openedKind = viewOnceLabelReplayOpened
	}
	if kind == openedKind {
		c.mu.Unlock()
		return true
	}
	if kind != expected {
		c.mu.Unlock()
		return false
	}
	oldText := msg.text
	msg.text = viewOnceOpenedLabelForMedia(replay, video)
	if thread := c.threads[threadID]; thread != nil && thread.snippet == oldText && msg.timestamp >= thread.activity {
		thread.snippet = msg.text
		thread.snippetSender = msg.senderID
	}
	c.mu.Unlock()
	c.flush()
	return true
}

func validateViewOnceNotificationKey(chat waTypes.JID, key *waCommon.MessageKey) error {
	if key == nil || key.GetID() == "" {
		return errors.New("view-once notification has an empty target")
	}
	if key.GetRemoteJID() != "" {
		remote, err := waTypes.ParseJID(key.GetRemoteJID())
		if err != nil || !encryptedSameChat(chat, remote) {
			return errors.New("view-once notification target is in a different chat")
		}
	}
	if chat.Server != waTypes.GroupServer && key.GetParticipant() != "" {
		return errors.New("direct view-once notification has a participant")
	}
	return nil
}

func viewOnceNotificationMatchesTarget(chat waTypes.JID, key *waCommon.MessageKey, target encryptedMessageTarget) bool {
	if validateViewOnceNotificationKey(chat, key) != nil || validateEncryptedMessageTarget(target) != nil ||
		target.fromMe || key.GetFromMe() || key.GetID() != target.messageID {
		return false
	}
	if chat.Server != waTypes.GroupServer || key.GetParticipant() == "" {
		return true
	}
	participant, err := waTypes.ParseJID(key.GetParticipant())
	expected, expectedErr := encryptedMessageTargetJID(target)
	if err != nil || expectedErr != nil {
		return false
	}
	participant = participant.ToNonAD()
	return participant.User == expected.User && participant.Server == expected.Server
}
