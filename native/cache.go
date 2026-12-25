package main

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"google.golang.org/protobuf/proto"
)

const (
	maxCachedMessages             = 200
	maxHistoryCachedMessages      = 5000
	maxStoredHistoryMessages      = 1000
	maxCachedConversations        = 500
	maxCachedAttachments          = 256
	maxHistoryCachedAttachments   = 5000
	maxCachedParticipantNicknames = 1024
	maxPendingReactions           = 256
	maxHistoryPendingReactions    = 5000
	maxReplyPreviewRunes          = 120
	unsentMessageText             = "Message unsent"
	unavailableMessageText        = "Unavailable message"
)

type cachedThread struct {
	id            int64
	lightspeedID  int64
	name          string
	snippet       string
	snippetSender int64
	activity      int64
	folder        string
	threadType    table.ThreadType
	encrypted     bool
	groupHint     bool
}

type cachedReaction struct {
	emoji     string
	timestamp int64
}

type pendingReactionKey struct {
	threadID int64
	targetID string
	senderID int64
}

type pendingReaction struct {
	reaction  cachedReaction
	encrypted bool
}

type reactionApplyResult uint8

const (
	reactionResultDropped reactionApplyResult = iota
	reactionResultPending
	reactionResultApplied
)

type cachedAttachmentMetadata struct {
	Kind   string `json:"kind,omitempty"`
	Size   int64  `json:"size,omitempty"`
	Width  int64  `json:"width,omitempty"`
	Height int64  `json:"height,omitempty"`
}

func mergeAttachmentDimensions(previousWidth, previousHeight, width, height int64) (int64, int64) {
	width, height = validatedAttachmentDimensions(width, height)
	if width != 0 {
		return width, height
	}
	return validatedAttachmentDimensions(previousWidth, previousHeight)
}

type cachedMessage struct {
	id                 string
	offlineID          string
	threadID           int64
	senderID           int64
	text               string
	timestamp          int64
	primary            int64
	secondary          int64
	sequence           uint64
	fromMe             bool
	local              bool
	attachmentIDs      []string
	attachmentMetadata map[string]cachedAttachmentMetadata
	replyTo            string
	reactions          map[int64]cachedReaction
	unsent             bool
	// editTimestamp is the timestamp of the newest encrypted edit applied to
	// this message. It is session state, not persisted, and only guards
	// against a stale edit overwriting a newer one.
	editTimestamp int64
}

func cloneCachedReactions(reactions map[int64]cachedReaction) map[int64]cachedReaction {
	if reactions == nil {
		return nil
	}
	cloned := make(map[int64]cachedReaction, len(reactions))
	for senderID, reaction := range reactions {
		cloned[senderID] = reaction
	}
	return cloned
}

func cloneCachedMessage(msg cachedMessage) cachedMessage {
	msg.attachmentIDs = append([]string(nil), msg.attachmentIDs...)
	if msg.attachmentIDs != nil && len(msg.attachmentIDs) == 0 {
		msg.attachmentIDs = make([]string, 0)
	}
	if msg.attachmentMetadata != nil {
		metadata := make(map[string]cachedAttachmentMetadata, len(msg.attachmentMetadata))
		for id, item := range msg.attachmentMetadata {
			metadata[id] = item
		}
		msg.attachmentMetadata = metadata
	}
	msg.reactions = cloneCachedReactions(msg.reactions)
	if msg.reactions != nil && len(msg.reactions) == 0 {
		msg.reactions = make(map[int64]cachedReaction)
	}
	return msg
}

func cachedReactionsEqual(a, b map[int64]cachedReaction) bool {
	if len(a) != len(b) || (a == nil) != (b == nil) {
		return false
	}
	for senderID, reaction := range a {
		if other, ok := b[senderID]; !ok || other != reaction {
			return false
		}
	}
	return true
}

func cachedAttachmentMetadataEqual(a, b map[string]cachedAttachmentMetadata) bool {
	if len(a) != len(b) || (a == nil) != (b == nil) {
		return false
	}
	for id, metadata := range a {
		if other, ok := b[id]; !ok || other != metadata {
			return false
		}
	}
	return true
}

type messageActionTarget struct {
	messageID string
	senderID  int64
	fromMe    bool
	selfID    int64
}

type cachedRegularAttachmentKey struct {
	threadID     int64
	attachmentID string
}

type messageRef struct {
	threadID int64
	id       string
}

type cachedParticipantNicknameKey struct {
	threadID  int64
	contactID int64
}

type threadSnapshot struct {
	id           int64
	lightspeedID int64
	folder       string
	threadType   table.ThreadType
	encrypted    bool
}

type historyIngestState struct {
	threadID int64
}

type messageCache struct {
	mu            sync.RWMutex
	persistMu     sync.Mutex
	store         *cacheStore
	warnOnce      sync.Once
	changeVersion atomic.Uint64
	batchDepth    int
	batchDirty    bool

	historyThreads      map[int64]bool
	activeHistoryIngest *historyIngestState

	selfID                   int64
	contacts                 map[int64]string
	threads                  map[int64]*cachedThread
	messagesByThread         map[int64]map[string]*cachedMessage
	messageThreads           map[string]int64
	offlineMessages          map[string]messageRef
	threadAliases            map[int64]int64
	hybridThreadAliases      map[int64]int64
	attachmentsByID          map[cachedRegularAttachmentKey]regularAttachment
	attachmentOrder          []cachedRegularAttachmentKey
	participantNicknames     map[cachedParticipantNicknameKey]string
	participantNicknameOrder []cachedParticipantNicknameKey
	encryptedAttachments     map[encryptedAttachmentKey]cachedEncryptedAttachment
	encryptedAttachmentOrder []encryptedAttachmentKey
	pendingReactions         map[pendingReactionKey]pendingReaction
	pendingReactionOrder     []pendingReactionKey
	xmaRecords               map[messageRef]*xmaMessageRecord
	xmaRecordOrder           []messageRef
	catchupMarkers           map[int64]catchupMarker
	sequence                 uint64
	now                      func() time.Time
}

// catchupMarker tracks the state of a thread's one-time history catch-up.
type catchupMarker struct {
	version    int64
	nextBefore int64
	pagesDone  int
}

// xmaMessageRecord holds per-message XMA link info for the session. It
// persists after the message is stored so re-ingested rows re-derive the
// same enriched text. For messages that arrived with empty text before
// their XMA row, the minimal row data is kept so the message can be
// created once the XMA arrives.
type xmaMessageRecord struct {
	title string
	url   string
	// Row data captured when an empty-text message arrived before its XMA.
	hasRow    bool
	senderID  int64
	offlineID string
	timestamp int64
	primary   int64
	secondary int64
}

const maxXMARecords = 256

func newMessageCache() *messageCache {
	return &messageCache{
		contacts:             make(map[int64]string),
		historyThreads:       make(map[int64]bool),
		threads:              make(map[int64]*cachedThread),
		messagesByThread:     make(map[int64]map[string]*cachedMessage),
		messageThreads:       make(map[string]int64),
		offlineMessages:      make(map[string]messageRef),
		threadAliases:        make(map[int64]int64),
		hybridThreadAliases:  make(map[int64]int64),
		attachmentsByID:      make(map[cachedRegularAttachmentKey]regularAttachment),
		participantNicknames: make(map[cachedParticipantNicknameKey]string),
		encryptedAttachments: make(map[encryptedAttachmentKey]cachedEncryptedAttachment),
		pendingReactions:     make(map[pendingReactionKey]pendingReaction),
		xmaRecords:           make(map[messageRef]*xmaMessageRecord),
		catchupMarkers:       make(map[int64]catchupMarker),
		now:                  time.Now,
	}
}

func (c *messageCache) reset(selfID int64) {
	c.persistMu.Lock()
	defer c.persistMu.Unlock()
	if c.store != nil {
		c.flushLocked()
		_ = c.store.Close()
		c.store = nil
	}
	c.warnOnce = sync.Once{}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.selfID = selfID
	c.contacts = make(map[int64]string)
	c.historyThreads = make(map[int64]bool)
	c.activeHistoryIngest = nil
	c.threads = make(map[int64]*cachedThread)
	c.messagesByThread = make(map[int64]map[string]*cachedMessage)
	c.messageThreads = make(map[string]int64)
	c.offlineMessages = make(map[string]messageRef)
	c.threadAliases = make(map[int64]int64)
	c.hybridThreadAliases = make(map[int64]int64)
	c.attachmentsByID = make(map[cachedRegularAttachmentKey]regularAttachment)
	c.attachmentOrder = nil
	c.participantNicknames = make(map[cachedParticipantNicknameKey]string)
	c.participantNicknameOrder = nil
	c.encryptedAttachments = make(map[encryptedAttachmentKey]cachedEncryptedAttachment)
	c.encryptedAttachmentOrder = nil
	c.pendingReactions = make(map[pendingReactionKey]pendingReaction)
	c.pendingReactionOrder = nil
	c.xmaRecords = make(map[messageRef]*xmaMessageRecord)
	c.xmaRecordOrder = nil
	c.catchupMarkers = make(map[int64]catchupMarker)
	c.sequence = 0
}

func (c *messageCache) setSelfID(selfID int64) {
	c.mu.Lock()
	c.selfID = selfID
	c.mu.Unlock()
}

func isConversationThread(threadType table.ThreadType) bool {
	switch threadType {
	case table.UNKNOWN_THREAD_TYPE, table.FOLDER, table.MONTAGE, table.COMMUNITY_FOLDER,
		table.COMMUNITY_CHANNEL_CATEGORY, table.PINNED:
		return false
	default:
		return true
	}
}

func isEncryptedThread(threadType table.ThreadType, folder string) bool {
	return threadType.IsWhatsApp() ||
		threadType == table.TINCAN_ONE_TO_ONE ||
		threadType == table.TINCAN_GROUP_DISAPPEARING ||
		threadType == table.TINCAN_ONE_TO_ONE_DISAPPEARING ||
		strings.HasPrefix(folder, "e2ee")
}

func (c *messageCache) mappedThreadIDLocked(lightspeedID int64) int64 {
	if mapped, ok := c.threadAliases[lightspeedID]; ok && mapped != 0 {
		return mapped
	}
	return lightspeedID
}

func (c *messageCache) ensureEncryptedAliasThreadLocked(lightspeedID, encryptedID int64,
	threadType, defaultType table.ThreadType, hybrid bool, activity int64) {
	if lightspeedID <= 0 || encryptedID <= 0 {
		return
	}
	c.threadAliases[lightspeedID] = encryptedID
	if hybrid {
		c.hybridThreadAliases[lightspeedID] = encryptedID
	} else {
		delete(c.hybridThreadAliases, lightspeedID)
	}
	if lightspeedID != encryptedID {
		c.migrateThreadLocked(lightspeedID, encryptedID)
	}
	thread := c.threads[encryptedID]
	if thread == nil {
		thread = &cachedThread{id: encryptedID, lightspeedID: lightspeedID}
		c.threads[encryptedID] = thread
	}
	if lightspeedID != encryptedID { // a self-alias must not hide the real link key
		thread.lightspeedID = lightspeedID
	}
	if threadType != table.UNKNOWN_THREAD_TYPE && isConversationThread(threadType) {
		thread.threadType = threadType
	}
	if thread.threadType == table.UNKNOWN_THREAD_TYPE && defaultType != table.UNKNOWN_THREAD_TYPE {
		thread.threadType = defaultType
	}
	thread.encrypted = true
	if activity > thread.activity {
		thread.activity = activity
	}
}

func (c *messageCache) ingest(tbl *table.LSTable) {
	c.ingestInternal(tbl, 0)
}

func (c *messageCache) ingestHistoryPage(tbl *table.LSTable, threadID int64) {
	c.ingestInternal(tbl, threadID)
}

func (c *messageCache) ingestInternal(tbl *table.LSTable, historyThreadID int64) {
	if tbl == nil {
		return
	}
	c.mu.Lock()
	var preservedThread *cachedThread
	if historyThreadID > 0 {
		c.activeHistoryIngest = &historyIngestState{threadID: historyThreadID}
		if thread := c.threads[historyThreadID]; thread != nil {
			cloned := *thread
			preservedThread = &cloned
		}
	}

	attachmentsByMessage := make(map[messageRef][]regularAttachment)
	for _, attachment := range regularAttachments(tbl) {
		key := messageRef{threadID: c.mappedThreadIDLocked(attachment.ThreadID), id: attachment.MessageID}
		attachmentsByMessage[key] = append(attachmentsByMessage[key], attachment)
	}

	for _, contact := range tbl.LSDeleteThenInsertContact {
		c.putContactLocked(contact.Id, contact.Name)
	}
	for _, contact := range tbl.LSVerifyContactRowExists {
		c.putContactLocked(contact.ContactId, contact.Name)
	}
	for _, contact := range tbl.LSVerifyContactParticipantExist {
		c.putContactLocked(contact.ContactID, contact.Name)
	}
	for _, mapping := range tbl.LSUpdateThreadAuthorityAndMappingWithOTIDFromJID {
		c.ensureEncryptedAliasThreadLocked(mapping.ThreadKey, mapping.ThreadJID,
			table.UNKNOWN_THREAD_TYPE, table.UNKNOWN_THREAD_TYPE, true, 0)
	}
	for _, mapping := range tbl.LSVerifyHybridThreadExists {
		defaultType := table.ENCRYPTED_OVER_WA_ONE_TO_ONE
		if mapping.IsGroupThread {
			defaultType = table.ENCRYPTED_OVER_WA_GROUP
		}
		c.ensureEncryptedAliasThreadLocked(mapping.ThreadKey, mapping.ThreadJID,
			mapping.ThreadType, defaultType, true, mapping.LastActivityTimestampMS)
		if mapping.IsGroupThread {
			if thread := c.threads[mapping.ThreadJID]; thread != nil {
				thread.groupHint = true
			}
		}
	}
	for _, mapping := range tbl.LSCreateOpenToE2EEThreadLink {
		c.ensureEncryptedAliasThreadLocked(mapping.OpenThreadID, mapping.ArmadilloThreadID,
			table.UNKNOWN_THREAD_TYPE, table.UNKNOWN_THREAD_TYPE, false, mapping.TimestampMS)
	}
	for _, participant := range tbl.LSAddParticipantIdToGroupThread {
		c.putParticipantNicknameLocked(participant.ThreadKey, participant.ContactId, participant.Nickname)
	}

	activeThreads := make(map[int64]struct{})
	addActiveThread := func(threadID int64) {
		if threadID == 0 {
			return
		}
		activeThreads[threadID] = struct{}{}
		activeThreads[c.mappedThreadIDLocked(threadID)] = struct{}{}
	}
	for _, thread := range tbl.LSVerifyThreadExists {
		addActiveThread(thread.ThreadKey)
	}
	for _, thread := range tbl.LSUpdateOrInsertThread {
		addActiveThread(thread.ThreadKey)
	}
	for _, messageRange := range tbl.LSInsertNewMessageRange {
		addActiveThread(messageRange.ThreadKey)
	}
	for _, thread := range tbl.LSDeleteThenInsertThread {
		addActiveThread(thread.ThreadKey)
	}
	for _, mapping := range tbl.LSUpdateThreadAuthorityAndMappingWithOTIDFromJID {
		addActiveThread(mapping.ThreadJID)
	}
	for _, mapping := range tbl.LSVerifyHybridThreadExists {
		addActiveThread(mapping.ThreadJID)
	}
	for _, mapping := range tbl.LSCreateOpenToE2EEThreadLink {
		addActiveThread(mapping.ArmadilloThreadID)
	}

	for _, thread := range tbl.LSDeleteThenInsertThread {
		c.upsertThreadLocked(thread.ThreadKey, thread.ThreadName, thread.Snippet, thread.FolderName,
			thread.ThreadType, thread.LastActivityTimestampMs, thread.SnippetSenderContactId)
	}
	for _, thread := range tbl.LSUpdateOrInsertThread {
		c.upsertThreadLocked(thread.ThreadKey, thread.ThreadName, thread.Snippet, thread.FolderName,
			thread.ThreadType, thread.LastActivityTimestampMs, thread.SnippetSenderContactId)
	}
	for _, thread := range tbl.LSVerifyThreadExists {
		c.verifyThreadLocked(thread.ThreadKey, thread.FolderName, thread.ThreadType)
	}
	for _, update := range tbl.LSSyncUpdateThreadName {
		if thread := c.threads[c.mappedThreadIDLocked(update.ThreadKey)]; thread != nil {
			name := update.ThreadName
			if name == "" {
				name = update.ThreadName1
			}
			if name != "" {
				thread.name = name
			}
		}
	}
	for _, update := range tbl.LSUpdateThreadSnippet {
		if thread := c.threads[c.mappedThreadIDLocked(update.ThreadKey)]; thread != nil {
			thread.snippet = update.Snippet
			thread.snippetSender = update.SnippetSenderContactId
		}
	}
	for _, update := range tbl.LSMoveThreadToE2EECutoverFolder {
		if thread := c.threads[c.mappedThreadIDLocked(update.ThreadKey)]; thread != nil {
			thread.encrypted = true
			thread.folder = "e2ee_cutover"
		}
	}

	// Process XMA link info after thread mapping is finalized so
	// mappedThreadIDLocked gives the same thread ID as the message loop.
	c.processXMALinksLocked(tbl)

	for _, msg := range tbl.LSUpsertMessage {
		attachments := attachmentsByMessage[messageRef{threadID: c.mappedThreadIDLocked(msg.ThreadKey), id: msg.MessageId}]
		c.putLightspeedMessageLocked(msg.ThreadKey, msg.MessageId, msg.OfflineThreadingId, msg.SenderId,
			msg.Text, msg.TimestampMs, msg.PrimarySortKey, msg.SecondarySortKey, msg.IsUnsent, attachments)
	}
	for _, msg := range tbl.LSInsertMessage {
		attachments := attachmentsByMessage[messageRef{threadID: c.mappedThreadIDLocked(msg.ThreadKey), id: msg.MessageId}]
		c.putLightspeedMessageLocked(msg.ThreadKey, msg.MessageId, msg.OfflineThreadingId, msg.SenderId,
			msg.Text, msg.TimestampMs, msg.PrimarySortKey, msg.SecondarySortKey, msg.IsUnsent, attachments)
	}
	for _, msg := range tbl.LSDeleteThenInsertMessage {
		attachments := attachmentsByMessage[messageRef{threadID: c.mappedThreadIDLocked(msg.ThreadKey), id: msg.MessageId}]
		c.putLightspeedMessageLocked(msg.ThreadKey, msg.MessageId, msg.OfflineThreadingId, msg.SenderId,
			msg.Text, msg.TimestampMs, msg.PrimarySortKey, msg.SecondarySortKey, msg.IsUnsent, attachments)
	}
	for _, edit := range tbl.LSEditMessage {
		if threadID, ok := c.messageThreads[edit.MessageID]; ok {
			if msg := c.messagesByThread[threadID][edit.MessageID]; msg != nil && !msg.unsent {
				// Re-derive text: new user text + any XMA link/title lines.
				ref := messageRef{threadID: threadID, id: edit.MessageID}
				msg.text = c.deriveXMATextLocked(ref, edit.Text)
			}
		}
	}
	for _, del := range tbl.LSDeleteMessage {
		c.removeMessageLocked(c.mappedThreadIDLocked(del.ThreadKey), del.MessageId)
	}
	for _, replace := range tbl.LSReplaceOptimsiticMessage {
		c.replaceOptimisticLocked(replace.OfflineThreadingId, replace.MessageId)
	}
	for _, failed := range tbl.LSMarkOptimisticMessageFailed {
		if ref, ok := c.offlineMessages[failed.OTID]; ok {
			c.removeMessageLocked(ref.threadID, ref.id)
		}
	}
	// Reaction rows can arrive for either Lightspeed or encrypted threads.
	// Process them after message rows so a target in the same table is ready.
	for _, reaction := range tbl.LSUpsertReaction {
		if reaction == nil {
			continue
		}
		threadID := c.mappedThreadIDLocked(reaction.ThreadKey)
		result := c.applyReactionLocked(threadID, reaction.ActorId,
			reaction.MessageId, reaction.Reaction, reaction.TimestampMs, false)
		c.logLightSpeedReactionResultLocked(threadID, result)
	}
	for _, reaction := range tbl.LSDeleteReaction {
		if reaction == nil {
			continue
		}
		threadID := c.mappedThreadIDLocked(reaction.ThreadKey)
		result := c.applyRegularReactionDeleteLocked(threadID, reaction.ActorId, reaction.MessageId)
		c.logLightSpeedReactionResultLocked(threadID, result)
	}
	deleteThreadIfInactive := func(threadID int64) {
		if c.activeHistoryIngest != nil &&
			(threadID == c.activeHistoryIngest.threadID || c.mappedThreadIDLocked(threadID) == c.activeHistoryIngest.threadID) {
			return
		}
		if _, active := activeThreads[threadID]; active {
			return
		}
		if _, active := activeThreads[c.mappedThreadIDLocked(threadID)]; active {
			return
		}
		c.deleteThreadLocked(threadID)
	}
	for _, del := range tbl.LSDeleteThread {
		deleteThreadIfInactive(del.ThreadKey)
	}
	for _, del := range tbl.LSDeletePartialThread {
		deleteThreadIfInactive(del.ThreadKey)
	}
	for _, del := range tbl.LSHybridThreadDelete {
		if mappedID, mapped := c.threadAliases[del.ThreadKey]; mapped && mappedID != 0 && mappedID != del.ThreadKey {
			if thread := c.threads[mappedID]; thread != nil && thread.encrypted {
				continue
			}
		}
		deleteThreadIfInactive(del.ThreadKey)
	}
	if preservedThread != nil {
		if thread := c.threads[historyThreadID]; thread != nil && thread.activity <= preservedThread.activity {
			thread.snippet = preservedThread.snippet
			thread.snippetSender = preservedThread.snippetSender
			thread.activity = preservedThread.activity
		}
	}
	c.applyRegularLargePreviewsLocked(tbl)
	c.activeHistoryIngest = nil
	c.boundThreadsLocked()
	c.mu.Unlock()
	c.flush()
}

func (c *messageCache) applyRegularLargePreviewsLocked(tbl *table.LSTable) {
	for key, preview := range regularLargePreviews(tbl) {
		if preview.width == 0 {
			continue
		}
		threadID := c.mappedThreadIDLocked(key.threadID)
		msg := c.messagesByThread[threadID][key.messageID]
		var metadata cachedAttachmentMetadata
		hasMetadata := false
		if msg != nil {
			metadata, hasMetadata = msg.attachmentMetadata[key.attachmentID]
		}
		var currentWidth, currentHeight int64
		liveFound := false
		for cachedKey, attachment := range c.attachmentsByID {
			if cachedKey.threadID != threadID || cachedKey.attachmentID != key.attachmentID || attachment.MessageID != key.messageID {
				continue
			}
			if !liveFound {
				currentWidth, currentHeight = attachment.Width, attachment.Height
				liveFound = true
			}
		}
		if !liveFound && hasMetadata {
			currentWidth, currentHeight = metadata.Width, metadata.Height
		} else if liveFound && currentWidth == 0 && hasMetadata {
			currentWidth, currentHeight = metadata.Width, metadata.Height
		}
		if !liveFound && !hasMetadata {
			continue
		}
		width, height := regularPreferredPreviewDimensions(currentWidth, currentHeight, preview)
		for cachedKey, attachment := range c.attachmentsByID {
			if cachedKey.threadID != threadID || cachedKey.attachmentID != key.attachmentID || attachment.MessageID != key.messageID {
				continue
			}
			attachment.Width, attachment.Height = width, height
			c.attachmentsByID[cachedKey] = attachment
		}
		if hasMetadata {
			metadata.Width, metadata.Height = width, height
			msg.attachmentMetadata[key.attachmentID] = metadata
		}
	}
}

func (c *messageCache) putContactLocked(id int64, name string) {
	name = strings.TrimSpace(name)
	if id > 0 && name != "" {
		c.contacts[id] = name
	}
}

func (c *messageCache) compactParticipantNicknameOrderLocked() {
	order := c.participantNicknameOrder[:0]
	seen := make(map[cachedParticipantNicknameKey]struct{}, len(order))
	for _, key := range c.participantNicknameOrder {
		if _, exists := c.participantNicknames[key]; !exists {
			continue
		}
		if _, duplicate := seen[key]; duplicate {
			continue
		}
		seen[key] = struct{}{}
		order = append(order, key)
	}
	c.participantNicknameOrder = order
}

func (c *messageCache) boundParticipantNicknamesLocked() {
	for len(c.participantNicknames) > maxCachedParticipantNicknames && len(c.participantNicknameOrder) > 0 {
		oldest := c.participantNicknameOrder[0]
		c.participantNicknameOrder = c.participantNicknameOrder[1:]
		delete(c.participantNicknames, oldest)
	}
}

func (c *messageCache) putParticipantNicknameLocked(lightspeedID, contactID int64, nickname string) {
	nickname = strings.TrimSpace(nickname)
	threadID := c.mappedThreadIDLocked(lightspeedID)
	if threadID <= 0 || contactID <= 0 || nickname == "" {
		return
	}
	key := cachedParticipantNicknameKey{threadID: threadID, contactID: contactID}
	if _, exists := c.participantNicknames[key]; !exists {
		c.participantNicknameOrder = append(c.participantNicknameOrder, key)
	}
	c.participantNicknames[key] = nickname
	c.boundParticipantNicknamesLocked()
}

func (c *messageCache) migrateParticipantNicknamesLocked(oldID, newID int64) {
	for key, nickname := range c.participantNicknames {
		if key.threadID != oldID {
			continue
		}
		delete(c.participantNicknames, key)
		migrated := cachedParticipantNicknameKey{threadID: newID, contactID: key.contactID}
		if _, exists := c.participantNicknames[migrated]; !exists {
			c.participantNicknames[migrated] = nickname
		}
	}
	for i, key := range c.participantNicknameOrder {
		if key.threadID == oldID {
			c.participantNicknameOrder[i].threadID = newID
		}
	}
	c.compactParticipantNicknameOrderLocked()
	c.boundParticipantNicknamesLocked()
}

func (c *messageCache) deleteParticipantNicknamesLocked(threadID int64) {
	for key := range c.participantNicknames {
		if key.threadID == threadID {
			delete(c.participantNicknames, key)
		}
	}
}

func (c *messageCache) upsertThreadLocked(lightspeedID int64, name, snippet, folder string,
	threadType table.ThreadType, activity, snippetSender int64) {
	if lightspeedID == 0 || !isConversationThread(threadType) {
		return
	}
	id := c.mappedThreadIDLocked(lightspeedID)
	if id != lightspeedID {
		c.migrateThreadLocked(lightspeedID, id)
	}
	thread := c.threads[id]
	if thread == nil {
		thread = &cachedThread{id: id, lightspeedID: lightspeedID}
		c.threads[id] = thread
	}
	thread.lightspeedID = lightspeedID
	if name != "" {
		thread.name = strings.TrimSpace(name)
	}
	thread.snippet = snippet
	thread.snippetSender = snippetSender
	if activity != 0 {
		thread.activity = activity
	}
	if folder != "" {
		thread.folder = folder
	}
	thread.threadType = threadType
	_, hybrid := c.threadAliases[lightspeedID]
	thread.encrypted = thread.encrypted || hybrid || isEncryptedThread(threadType, thread.folder)
}

func (c *messageCache) verifyThreadLocked(lightspeedID int64, folder string, threadType table.ThreadType) {
	if lightspeedID == 0 || !isConversationThread(threadType) {
		return
	}
	id := c.mappedThreadIDLocked(lightspeedID)
	if c.threads[id] == nil {
		c.upsertThreadLocked(lightspeedID, "", "", folder, threadType, 0, 0)
		return
	}
	if id != lightspeedID {
		c.migrateThreadLocked(lightspeedID, id)
	}
	thread := c.threads[id]
	thread.lightspeedID = lightspeedID
	if folder != "" {
		thread.folder = folder
	}
	thread.threadType = threadType
	_, hybrid := c.threadAliases[lightspeedID]
	thread.encrypted = thread.encrypted || hybrid || isEncryptedThread(threadType, thread.folder)
}

func (c *messageCache) migrateThreadLocked(oldID, newID int64) {
	if oldID == newID {
		return
	}
	if c.historyThreads[oldID] {
		c.historyThreads[newID] = true
		delete(c.historyThreads, oldID)
	}
	if marker, ok := c.catchupMarkers[oldID]; ok {
		if _, exists := c.catchupMarkers[newID]; !exists {
			c.catchupMarkers[newID] = marker
		}
		delete(c.catchupMarkers, oldID)
	}
	c.migrateParticipantNicknamesLocked(oldID, newID)
	c.migrateEncryptedAttachmentsLocked(oldID, newID)
	c.migratePendingReactionsLocked(oldID, newID)
	c.migrateXMARecordsLocked(oldID, newID)
	if thread := c.threads[oldID]; thread != nil {
		delete(c.threads, oldID)
		thread.id = newID
		if existing := c.threads[newID]; existing == nil {
			c.threads[newID] = thread
		}
	}
	c.deleteThreadRegularAttachmentsLocked(oldID)
	if messages := c.messagesByThread[oldID]; len(messages) > 0 {
		delete(c.messagesByThread, oldID)
		destination := c.messagesByThread[newID]
		if destination == nil {
			destination = make(map[string]*cachedMessage)
			c.messagesByThread[newID] = destination
		}
		for id, msg := range messages {
			msg.threadID = newID
			msg.attachmentIDs = nil
			msg.attachmentMetadata = nil
			destination[id] = msg
			c.messageThreads[id] = newID
		}
	}
	for id := range c.messagesByThread[newID] {
		c.applyPendingReactionsLocked(newID, id)
	}
}

func (c *messageCache) putLightspeedMessageLocked(lightspeedID int64, id, offlineID string, senderID int64,
	text string, timestamp, primary, secondary int64, unsent bool, attachments []regularAttachment) {
	threadID := c.mappedThreadIDLocked(lightspeedID)
	thread := c.threads[threadID]
	if thread == nil || thread.encrypted {
		return
	}
	ref := messageRef{threadID: threadID, id: id}
	if unsent {
		c.clearXMARecordLocked(ref)
		if c.activeHistoryIngest != nil && c.activeHistoryIngest.threadID == threadID {
			c.unsentMessageLocked(threadID, senderID, id, timestamp)
		} else {
			c.removeMessageLocked(threadID, id)
		}
		return
	}

	record := c.xmaRecords[ref]

	// Derive the display text from the raw row text plus any XMA record.
	derived := c.deriveXMATextLocked(ref, text)

	if derived == "" && len(attachments) == 0 {
		// Empty message with no attachments. If we have an XMA record with
		// row data, the message was already created. Otherwise, capture the
		// row data so the message can be created when the XMA arrives.
		if record == nil || !record.hasRow {
			c.captureXMARowLocked(ref, senderID, offlineID, timestamp, primary, secondary)
		}
		return
	}
	if c.activeHistoryIngest != nil && c.activeHistoryIngest.threadID == threadID && c.messagesByThread[threadID][id] != nil {
		return
	}
	c.putMessageLocked(threadID, id, offlineID, senderID, derived, timestamp, primary, secondary, false, false, false, len(attachments) > 0)
	if len(attachments) > 0 {
		c.setRegularAttachmentsLocked(threadID, id, attachments)
	}
	// Mark that we have row data now.
	if record != nil {
		record.hasRow = true
		record.senderID = senderID
		record.offlineID = offlineID
		record.timestamp = timestamp
		record.primary = primary
		record.secondary = secondary
	}
}

// deriveXMATextLocked computes the display text for a message row by
// combining the raw text with any stored XMA record. Called with the cache
// lock held.
func (c *messageCache) deriveXMATextLocked(ref messageRef, rawText string) string {
	record := c.xmaRecords[ref]
	if record != nil && (record.title != "" || record.url != "") {
		return buildXMLinkShareText(rawText, record.url, record.title)
	}
	return rawText
}

// captureXMARowLocked stores minimal row data in the XMA record for an
// empty-text message that arrived before its XMA row. Called with the cache
// lock held.
func (c *messageCache) captureXMARowLocked(ref messageRef, senderID int64, offlineID string, timestamp, primary, secondary int64) {
	record := c.xmaRecords[ref]
	if record == nil {
		record = &xmaMessageRecord{}
		c.putXMARecordLocked(ref, record)
	}
	record.hasRow = true
	record.senderID = senderID
	record.offlineID = offlineID
	record.timestamp = timestamp
	record.primary = primary
	record.secondary = secondary
}

// putXMARecordLocked stores an XMA record. Only orphan records (those without
// a cached message) are bounded, so a cached message keeps its link metadata
// for as long as it stays cached. Called with the cache lock held.
func (c *messageCache) putXMARecordLocked(ref messageRef, record *xmaMessageRecord) {
	if c.xmaRecords == nil {
		c.xmaRecords = make(map[messageRef]*xmaMessageRecord)
	}
	if _, exists := c.xmaRecords[ref]; !exists {
		c.xmaRecordOrder = append(c.xmaRecordOrder, ref)
	}
	c.xmaRecords[ref] = record
	if c.messagesByThread[ref.threadID][ref.id] != nil {
		return
	}
	orphans := 0
	for _, key := range c.xmaRecordOrder {
		if c.messagesByThread[key.threadID][key.id] != nil {
			continue
		}
		orphans++
		if orphans > maxXMARecords {
			break
		}
	}
	for orphans > maxXMARecords {
		evicted := false
		for i, key := range c.xmaRecordOrder {
			if c.messagesByThread[key.threadID][key.id] != nil {
				continue
			}
			c.xmaRecordOrder = append(c.xmaRecordOrder[:i], c.xmaRecordOrder[i+1:]...)
			delete(c.xmaRecords, key)
			evicted = true
			break
		}
		if !evicted {
			break
		}
		orphans--
	}
}

// clearXMARecordLocked removes an XMA record. Called with the cache lock held.
func (c *messageCache) clearXMARecordLocked(ref messageRef) {
	if c.xmaRecords == nil {
		return
	}
	delete(c.xmaRecords, ref)
	for i := 0; i < len(c.xmaRecordOrder); i++ {
		if c.xmaRecordOrder[i] == ref {
			c.xmaRecordOrder = append(c.xmaRecordOrder[:i], c.xmaRecordOrder[i+1:]...)
			i--
		}
	}
}

// processXMALinksLocked extracts XMA link info from the table, stores it in
// persistent per-message records, updates existing messages, and creates
// messages for empty-text rows that were captured earlier. Called with the
// cache lock held, after thread mapping is finalized.
func (c *messageCache) processXMALinksLocked(tbl *table.LSTable) {
	xmaLinks := regularXMALinks(tbl)
	if len(xmaLinks) == 0 {
		return
	}
	for ref, info := range xmaLinks {
		mappedRef := messageRef{threadID: c.mappedThreadIDLocked(ref.threadID), id: ref.id}
		record := c.xmaRecords[mappedRef]
		if record == nil {
			record = &xmaMessageRecord{}
			c.putXMARecordLocked(mappedRef, record)
		}
		// Keep the link lines that the stored text was derived from so the
		// user's own lines survive this update.
		prev := *record
		if info.title != "" {
			record.title = info.title
		}
		if info.url != "" {
			record.url = info.url
		}

		msg := c.messagesByThread[mappedRef.threadID][mappedRef.id]
		if msg != nil {
			if msg.unsent {
				continue
			}
			// Message exists - re-derive its text from the raw user text
			// (the part before any link/title lines) plus the record.
			rawText := rawUserText(msg.text, &prev)
			derived := buildXMLinkShareText(rawText, record.url, record.title)
			if derived != msg.text {
				msg.text = derived
			}
			continue
		}

		// Message doesn't exist yet. If we captured row data from an earlier
		// empty-text message, create it now.
		if record.hasRow && (record.title != "" || record.url != "") {
			thread := c.threads[mappedRef.threadID]
			if thread == nil || thread.encrypted {
				continue
			}
			derived := buildXMLinkShareText("", record.url, record.title)
			if derived == "" {
				continue
			}
			c.putMessageLocked(mappedRef.threadID, mappedRef.id, record.offlineID,
				record.senderID, derived, record.timestamp, record.primary,
				record.secondary, false, false, false, false)
		}
	}
}

// rawUserText extracts the user's original text from a stored message text
// that may have XMA link/title lines appended. It strips lines matching the
// record's URL or title from the end.
func rawUserText(storedText string, record *xmaMessageRecord) string {
	if record == nil {
		return storedText
	}
	lines := strings.Split(storedText, "\n")
	for len(lines) > 0 {
		last := lines[len(lines)-1]
		if record.url != "" && (last == record.url || last == record.url+"/" || strings.TrimSuffix(last, "/") == strings.TrimSuffix(record.url, "/")) {
			lines = lines[:len(lines)-1]
			continue
		}
		if record.title != "" && last == record.title {
			lines = lines[:len(lines)-1]
			continue
		}
		break
	}
	return strings.Join(lines, "\n")
}

func (c *messageCache) compactEncryptedAttachmentOrderLocked() {
	order := c.encryptedAttachmentOrder[:0]
	seen := make(map[encryptedAttachmentKey]struct{}, len(order))
	for _, key := range c.encryptedAttachmentOrder {
		if _, exists := c.encryptedAttachments[key]; !exists {
			continue
		}
		if _, duplicate := seen[key]; duplicate {
			continue
		}
		seen[key] = struct{}{}
		order = append(order, key)
	}
	c.encryptedAttachmentOrder = order
}

func (c *messageCache) boundEncryptedAttachmentsLocked() {
	for len(c.encryptedAttachmentOrder) > 0 {
		normalCount := 0
		historyCounts := make(map[int64]int)
		for key := range c.encryptedAttachments {
			if c.historyThreads[key.threadID] {
				historyCounts[key.threadID]++
			} else {
				normalCount++
			}
		}
		evictNormal := normalCount > maxEncryptedAttachments
		var evictThread int64
		for threadID, count := range historyCounts {
			if count > maxHistoryEncryptedAttachments {
				evictThread = threadID
				break
			}
		}
		if !evictNormal && evictThread == 0 {
			return
		}
		evicted := false
		for i, key := range c.encryptedAttachmentOrder {
			eligible := evictNormal && !c.historyThreads[key.threadID] || evictThread != 0 && key.threadID == evictThread
			if !eligible {
				continue
			}
			c.encryptedAttachmentOrder = append(c.encryptedAttachmentOrder[:i], c.encryptedAttachmentOrder[i+1:]...)
			delete(c.encryptedAttachments, key)
			evicted = true
			break
		}
		if !evicted {
			return
		}
	}
}

func (c *messageCache) putEncryptedAttachmentLocked(threadID int64, messageID string, attachment cachedEncryptedAttachment) {
	if threadID <= 0 || messageID == "" {
		return
	}
	key := encryptedAttachmentKey{threadID: threadID, messageID: messageID}
	if msg := c.messagesByThread[threadID][messageID]; msg != nil {
		if _, sentViewOnce := parseViewOnceSentLabel(msg.text); sentViewOnce {
			c.deleteEncryptedAttachmentLocked(key)
			return
		}
	}
	if c.encryptedAttachments == nil {
		c.encryptedAttachments = make(map[encryptedAttachmentKey]cachedEncryptedAttachment)
	}
	if previous, exists := c.encryptedAttachments[key]; exists {
		attachment.width, attachment.height = mergeAttachmentDimensions(
			previous.width, previous.height, attachment.width, attachment.height,
		)
		if attachment.advertisedSize == 0 {
			attachment.advertisedSize = previous.advertisedSize
		}
	} else {
		c.encryptedAttachmentOrder = append(c.encryptedAttachmentOrder, key)
	}
	attachment.width, attachment.height = validatedAttachmentDimensions(attachment.width, attachment.height)
	attachment.integral = append([]byte(nil), attachment.integral...)
	c.encryptedAttachments[key] = attachment
	c.boundEncryptedAttachmentsLocked()
}

// mergeRecoveredAttachment merges recovered objectID/serverMediaType into a cached
// attachment that lacks them. When only the IDs are missing, an unexpired stored
// DirectPath is preserved rather than replaced by the page's (possibly expired) one.
// Returns the merged mediaRef, or nil if no update is needed. Callers must hold no
// lock; this method takes the cache lock internally.
func (c *messageCache) mergeRecoveredAttachment(key encryptedAttachmentKey, recovered *mediaRef) *mediaRef {
	if c == nil || recovered == nil || recovered.integral == nil {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	existing, ok := c.encryptedAttachments[key]
	if !ok {
		return nil
	}
	// Already has both IDs and no newer dimensions to recover.
	existingWidth, existingHeight := validatedAttachmentDimensions(existing.width, existing.height)
	recoveredWidth, recoveredHeight := validatedAttachmentDimensions(recovered.width, recovered.height)
	if existing.objectID != "" && existing.serverMediaType != "" &&
		(recoveredWidth == 0 || existingWidth == recoveredWidth && existingHeight == recoveredHeight) {
		return nil
	}
	if c.messagesByThread[key.threadID][key.messageID] == nil {
		return nil
	}

	existingIntegral := &waMediaTransport.WAMediaTransport_Integral{}
	if proto.Unmarshal(existing.integral, existingIntegral) != nil {
		return nil
	}

	// Build the merged ref from the recovered data.
	merged := &mediaRef{
		Name:            recovered.Name,
		Image:           recovered.Image,
		integral:        recovered.integral,
		mediaType:       recovered.mediaType,
		advertisedSize:  recovered.advertisedSize,
		width:           recoveredWidth,
		height:          recoveredHeight,
		objectID:        recovered.objectID,
		serverMediaType: recovered.serverMediaType,
	}
	merged.width, merged.height = mergeAttachmentDimensions(
		existingWidth, existingHeight, merged.width, merged.height,
	)

	// If the existing ref already has IDs but the recovered one does not enhance them,
	// keep the existing IDs.
	if merged.objectID == "" {
		merged.objectID = existing.objectID
	}
	if merged.serverMediaType == "" {
		merged.serverMediaType = existing.serverMediaType
	}

	// When only the IDs were missing, preserve an unexpired stored DirectPath.
	if existing.objectID == "" || existing.serverMediaType == "" {
		existingPath := existingIntegral.GetDirectPath()
		recoveredPath := recovered.integral.GetDirectPath()
		if existingPath != "" && !directPathExpired(existingPath, time.Now()) {
			// Stored path is still valid; keep it and only take the IDs.
			cloned, ok := proto.Clone(existingIntegral).(*waMediaTransport.WAMediaTransport_Integral)
			if ok && cloned != nil {
				merged.integral = cloned
			}
		} else if directPathExpired(recoveredPath, time.Now()) && !directPathExpired(existingPath, time.Now()) {
			// Recovered path is expired but stored is not; keep stored.
			cloned, ok := proto.Clone(existingIntegral).(*waMediaTransport.WAMediaTransport_Integral)
			if ok && cloned != nil {
				merged.integral = cloned
			}
		}
	}

	attachment, ok := makeCachedEncryptedAttachment(merged)
	if !ok {
		return nil
	}
	c.putEncryptedAttachmentLocked(key.threadID, key.messageID, attachment)
	return merged
}

// updateEncryptedAttachment replaces the cached attachment for a message, used to
// persist refreshed direct paths and recovered object IDs.
func (c *messageCache) updateEncryptedAttachment(threadID int64, messageID string, ref *mediaRef) {
	if c == nil || threadID <= 0 || messageID == "" || ref == nil {
		return
	}
	attachment, ok := makeCachedEncryptedAttachment(ref)
	if !ok {
		return
	}
	c.mu.Lock()
	if c.messagesByThread[threadID][messageID] == nil {
		c.mu.Unlock()
		return
	}
	c.putEncryptedAttachmentLocked(threadID, messageID, attachment)
	c.mu.Unlock()
	c.flush()
}

func (c *messageCache) deleteEncryptedAttachmentLocked(key encryptedAttachmentKey) {
	delete(c.encryptedAttachments, key)
	for i := 0; i < len(c.encryptedAttachmentOrder); i++ {
		if c.encryptedAttachmentOrder[i] == key {
			c.encryptedAttachmentOrder = append(c.encryptedAttachmentOrder[:i], c.encryptedAttachmentOrder[i+1:]...)
			i--
		}
	}
}

func (c *messageCache) rekeyEncryptedAttachmentLocked(threadID int64, oldID, newID string) {
	if oldID == newID {
		return
	}
	oldKey := encryptedAttachmentKey{threadID: threadID, messageID: oldID}
	attachment, ok := c.encryptedAttachments[oldKey]
	if !ok {
		return
	}
	newKey := encryptedAttachmentKey{threadID: threadID, messageID: newID}
	c.deleteEncryptedAttachmentLocked(oldKey)
	if _, exists := c.encryptedAttachments[newKey]; !exists {
		c.encryptedAttachments[newKey] = attachment
		c.encryptedAttachmentOrder = append(c.encryptedAttachmentOrder, newKey)
	}
}

func (c *messageCache) migrateEncryptedAttachmentsLocked(oldID, newID int64) {
	for key, attachment := range c.encryptedAttachments {
		if key.threadID != oldID {
			continue
		}
		delete(c.encryptedAttachments, key)
		migrated := encryptedAttachmentKey{threadID: newID, messageID: key.messageID}
		if _, exists := c.encryptedAttachments[migrated]; !exists {
			c.encryptedAttachments[migrated] = attachment
		}
	}
	for i, key := range c.encryptedAttachmentOrder {
		if key.threadID == oldID {
			c.encryptedAttachmentOrder[i].threadID = newID
		}
	}
	c.compactEncryptedAttachmentOrderLocked()
	c.boundEncryptedAttachmentsLocked()
}

func (c *messageCache) putEncryptedMessage(threadID, senderID int64, id, text string, timestamp int64, media ...*mediaRef) {
	c.putEncryptedMessageWithReply(threadID, senderID, id, text, timestamp, "", media...)
}

func (c *messageCache) putEncryptedMessageWithReply(threadID, senderID int64, id, text string, timestamp int64, replyTo string, media ...*mediaRef) {
	if threadID <= 0 || text == "" {
		return
	}
	if id == "" {
		digest := sha256.Sum256([]byte(fmt.Sprintf("%d\x00%d\x00%d\x00%s", threadID, senderID, timestamp, text)))
		id = fmt.Sprintf("encrypted-%x", digest)
	}
	var attachment cachedEncryptedAttachment
	hasAttachment := false
	if len(media) > 0 {
		attachment, hasAttachment = makeCachedEncryptedAttachment(media[0])
	}
	c.mu.Lock()
	if thread := c.threads[threadID]; thread != nil && !thread.encrypted {
		c.mu.Unlock()
		return
	}
	if existing := c.messagesByThread[threadID][id]; existing != nil && existing.unsent {
		if existing.senderID == senderID {
			c.mu.Unlock()
			return
		}
		// A revoke that arrived before its target is provisional until the
		// original author is known. A different author proves it was forged.
		c.removeMessageLocked(threadID, id)
	}
	if existing := c.messagesByThread[threadID][id]; existing != nil {
		text = preserveViewOnceOpenedText(existing, text)
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	thread := c.threads[threadID]
	if thread == nil {
		thread = &cachedThread{
			id: threadID, lightspeedID: threadID, threadType: table.UNKNOWN_THREAD_TYPE, encrypted: true,
		}
		c.threads[threadID] = thread
	}
	if timestamp > thread.activity {
		thread.activity = timestamp
		if !viewOnceSnippetWouldReopen(thread.snippet, text) {
			thread.snippet = text
			thread.snippetSender = senderID
		}
	}
	fromMe := c.selfID != 0 && senderID == c.selfID
	rekeyed := fromMe && c.rekeyLocalEncryptedLocked(threadID, id, text, timestamp)
	if !rekeyed {
		c.putMessageLocked(threadID, id, "", senderID, text, timestamp, timestamp, 0, fromMe, false, true, false)
	}
	c.applyPendingReactionsLocked(threadID, id)
	if stored := c.messagesByThread[threadID][id]; stored != nil && replyTo != "" {
		stored.replyTo = replyTo
	}
	if stored := c.messagesByThread[threadID][id]; hasAttachment && stored != nil {
		if _, sentViewOnce := parseViewOnceSentLabel(stored.text); !sentViewOnce {
			c.putEncryptedAttachmentLocked(threadID, id, attachment)
		}
	}
	c.boundThreadsLocked()
	c.mu.Unlock()
	c.flush()
}

func (c *messageCache) clearViewOnceSentAttachmentsLocked(threadID int64, msg *cachedMessage) {
	if msg == nil {
		return
	}
	if _, sentViewOnce := parseViewOnceSentLabel(msg.text); !sentViewOnce {
		return
	}
	for _, attachmentID := range msg.attachmentIDs {
		c.deleteRegularAttachmentLocked(cachedRegularAttachmentKey{threadID: threadID, attachmentID: attachmentID})
	}
	msg.attachmentIDs = nil
	msg.attachmentMetadata = nil
	c.deleteEncryptedAttachmentLocked(encryptedAttachmentKey{threadID: threadID, messageID: msg.id})
}

func (c *messageCache) rekeyLocalEncryptedLocked(threadID int64, id, text string, timestamp int64) bool {
	messages := c.messagesByThread[threadID]
	var candidate *cachedMessage
	for _, msg := range messages {
		if !msg.local || !msg.fromMe || !viewOnceOutgoingTextMatchesRekey(msg.text, text) {
			continue
		}
		delta := msg.timestamp - timestamp
		if delta < 0 {
			delta = -delta
		}
		if delta <= 10000 && (candidate == nil || msg.sequence < candidate.sequence) {
			candidate = msg
		}
	}
	if candidate == nil {
		return false
	}
	text = preserveViewOnceOpenedText(candidate, text)
	if candidate.id == id {
		candidate.text = text
		c.clearViewOnceSentAttachmentsLocked(threadID, candidate)
		candidate.local = false
		candidate.timestamp = timestamp
		candidate.primary = timestamp
		return true
	}
	if existing := messages[id]; existing != nil {
		text = preserveViewOnceOpenedText(existing, text)
		text = preserveViewOnceOpenedText(candidate, text)
		oldText := existing.text
		existing.text = text
		c.clearViewOnceSentAttachmentsLocked(threadID, existing)
		c.clearViewOnceSentAttachmentsLocked(threadID, candidate)
		existing.local = false
		existing.fromMe = true
		if thread := c.threads[threadID]; thread != nil && thread.snippet == oldText && existing.timestamp >= thread.activity {
			thread.snippet = text
			thread.snippetSender = existing.senderID
		}
		c.rekeyPendingReactionsLocked(threadID, candidate.id, id)
		c.removeMessageLocked(threadID, candidate.id)
		return true
	}
	candidate.text = text
	c.clearViewOnceSentAttachmentsLocked(threadID, candidate)
	delete(messages, candidate.id)
	delete(c.messageThreads, candidate.id)
	if candidate.offlineID != "" {
		delete(c.offlineMessages, candidate.offlineID)
	}
	c.rekeyEncryptedAttachmentLocked(threadID, candidate.id, id)
	c.rekeyPendingReactionsLocked(threadID, candidate.id, id)
	candidate.id = id
	candidate.offlineID = ""
	candidate.local = false
	candidate.timestamp = timestamp
	candidate.primary = timestamp
	candidate.secondary = 0
	messages[id] = candidate
	c.messageThreads[id] = threadID
	return true
}

func (c *messageCache) putMessageLocked(threadID int64, id, offlineID string, senderID int64, text string,
	timestamp, primary, secondary int64, fromMe, local, allowUnknownThread, allowEmpty bool) {
	if threadID == 0 || id == "" || (text == "" && !allowEmpty) {
		return
	}
	if thread := c.threads[threadID]; thread == nil && !allowUnknownThread {
		return
	}
	if c.messagesByThread[threadID] == nil {
		c.messagesByThread[threadID] = make(map[string]*cachedMessage)
	}
	previous := c.messagesByThread[threadID][id]
	if previous != nil && c.activeHistoryIngest != nil && c.activeHistoryIngest.threadID == threadID {
		return
	}
	if previous != nil && previous.unsent {
		return
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	if primary == 0 {
		primary = timestamp
	}
	text = preserveViewOnceOpenedText(previous, text)
	c.sequence++
	msg := &cachedMessage{
		id: id, offlineID: offlineID, threadID: threadID, senderID: senderID, text: text,
		timestamp: timestamp, primary: primary, secondary: secondary, sequence: c.sequence,
		fromMe: fromMe, local: local,
	}
	if previous != nil {
		msg.sequence = previous.sequence
		if msg.offlineID == "" {
			msg.offlineID = previous.offlineID
		}
		msg.local = previous.local || local
		msg.attachmentIDs = append([]string(nil), previous.attachmentIDs...)
		if previous.attachmentMetadata != nil {
			msg.attachmentMetadata = make(map[string]cachedAttachmentMetadata, len(previous.attachmentMetadata))
			for attachmentID, metadata := range previous.attachmentMetadata {
				msg.attachmentMetadata[attachmentID] = metadata
			}
		}
		msg.replyTo = previous.replyTo
		msg.reactions = cloneCachedReactions(previous.reactions)
	}
	c.clearViewOnceSentAttachmentsLocked(threadID, msg)
	c.messagesByThread[threadID][id] = msg
	c.messageThreads[id] = threadID
	if offlineID != "" {
		c.offlineMessages[offlineID] = messageRef{threadID: threadID, id: id}
	}
	c.applyPendingReactionsLocked(threadID, id)
	c.boundMessagesLocked(threadID)
}

func regularAttachmentCacheID(attachment regularAttachment) string {
	if attachment.id != "" {
		return attachment.id
	}
	digest := sha256.Sum256([]byte(attachment.MessageID + "\x00" + strings.Join(attachment.urls, "\x00")))
	return fmt.Sprintf("regular-%x", digest)
}

func cloneRegularAttachment(attachment regularAttachment) regularAttachment {
	attachment.urls = append([]string(nil), attachment.urls...)
	return attachment
}

func removeString(values []string, target string) []string {
	result := values[:0]
	for _, value := range values {
		if value != target {
			result = append(result, value)
		}
	}
	return result
}

func (c *messageCache) deleteRegularAttachmentLocked(key cachedRegularAttachmentKey) {
	delete(c.attachmentsByID, key)
	for i := 0; i < len(c.attachmentOrder); i++ {
		if c.attachmentOrder[i] == key {
			c.attachmentOrder = append(c.attachmentOrder[:i], c.attachmentOrder[i+1:]...)
			i--
		}
	}
}

func (c *messageCache) deleteThreadRegularAttachmentsLocked(threadID int64) {
	for key := range c.attachmentsByID {
		if key.threadID == threadID {
			c.deleteRegularAttachmentLocked(key)
		}
	}
}

func (c *messageCache) setRegularAttachmentsLocked(threadID int64, messageID string, attachments []regularAttachment) {
	msg := c.messagesByThread[threadID][messageID]
	if msg == nil {
		return
	}
	previousMetadata := msg.attachmentMetadata
	for _, attachmentID := range msg.attachmentIDs {
		c.deleteRegularAttachmentLocked(cachedRegularAttachmentKey{threadID: threadID, attachmentID: attachmentID})
	}
	msg.attachmentIDs = nil
	msg.attachmentMetadata = nil
	seen := make(map[string]struct{}, len(attachments))
	for _, attachment := range attachments {
		if c.mappedThreadIDLocked(attachment.ThreadID) != threadID || attachment.MessageID != messageID {
			continue
		}
		attachmentID := regularAttachmentCacheID(attachment)
		if _, duplicate := seen[attachmentID]; duplicate {
			continue
		}
		key := cachedRegularAttachmentKey{threadID: threadID, attachmentID: attachmentID}
		if existing, exists := c.attachmentsByID[key]; exists && existing.MessageID != messageID {
			digest := sha256.Sum256([]byte(fmt.Sprintf("%d\x00%s\x00%s", threadID, messageID, attachmentID)))
			attachmentID = fmt.Sprintf("regular-%x", digest)
			key.attachmentID = attachmentID
			if _, duplicate := seen[attachmentID]; duplicate {
				continue
			}
		}
		seen[attachmentID] = struct{}{}
		if _, exists := c.attachmentsByID[key]; !exists {
			c.attachmentOrder = append(c.attachmentOrder, key)
		}
		attachment.ThreadID = threadID
		attachment.MessageID = messageID
		msg.attachmentIDs = append(msg.attachmentIDs, attachmentID)
		if msg.attachmentMetadata == nil {
			msg.attachmentMetadata = make(map[string]cachedAttachmentMetadata)
		}
		size := attachment.Size
		if size < 0 {
			size = 0
		}
		width, height := validatedAttachmentDimensions(attachment.Width, attachment.Height)
		if previous, ok := previousMetadata[attachmentID]; ok {
			width, height = mergeAttachmentDimensions(previous.Width, previous.Height, width, height)
		}
		attachment.Width, attachment.Height = width, height
		c.attachmentsByID[key] = cloneRegularAttachment(attachment)
		msg.attachmentMetadata[attachmentID] = cachedAttachmentMetadata{
			Kind: regularAttachmentKindFor(attachment), Size: size, Width: width, Height: height,
		}
	}
	c.boundRegularAttachmentsLocked()
}

func (c *messageCache) boundRegularAttachmentsLocked() {
	for len(c.attachmentOrder) > 0 {
		normalCount := 0
		historyCounts := make(map[int64]int)
		for key := range c.attachmentsByID {
			if c.historyThreads[key.threadID] {
				historyCounts[key.threadID]++
			} else {
				normalCount++
			}
		}
		evictNormal := normalCount > maxCachedAttachments
		var evictThread int64
		for threadID, count := range historyCounts {
			if count > maxHistoryCachedAttachments {
				evictThread = threadID
				break
			}
		}
		if !evictNormal && evictThread == 0 {
			return
		}
		evicted := false
		for _, key := range c.attachmentOrder {
			eligible := evictNormal && !c.historyThreads[key.threadID] || evictThread != 0 && key.threadID == evictThread
			if !eligible {
				continue
			}
			attachment := c.attachmentsByID[key]
			c.deleteRegularAttachmentLocked(key)
			if msg := c.messagesByThread[key.threadID][attachment.MessageID]; msg != nil {
				msg.attachmentIDs = removeString(msg.attachmentIDs, key.attachmentID)
				delete(msg.attachmentMetadata, key.attachmentID)
				if msg.text == "" && len(msg.attachmentIDs) == 0 {
					c.removeMessageLocked(key.threadID, msg.id)
				}
			}
			evicted = true
			break
		}
		if !evicted {
			return
		}
	}
}

func (c *messageCache) regularAttachment(threadID int64, attachmentID string) (regularAttachment, bool) {
	if threadID <= 0 || attachmentID == "" {
		return regularAttachment{}, false
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	attachment, ok := c.attachmentsByID[cachedRegularAttachmentKey{threadID: threadID, attachmentID: attachmentID}]
	return cloneRegularAttachment(attachment), ok
}

func (c *messageCache) addOutgoing(threadID int64, id, offlineID, text string, timestamp int64, local bool) {
	c.addOutgoingWithReply(threadID, id, offlineID, text, timestamp, local, "")
}

func (c *messageCache) addOutgoingWithReply(threadID int64, id, offlineID, text string, timestamp int64, local bool, replyTo string) {
	c.mu.Lock()
	thread := c.threads[threadID]
	if thread == nil {
		c.mu.Unlock()
		return
	}
	c.putMessageLocked(threadID, id, offlineID, c.selfID, text, timestamp, timestamp, 0, true, local, false, false)
	if stored := c.messagesByThread[threadID][id]; stored != nil && replyTo != "" {
		stored.replyTo = replyTo
	}
	if thread.snippet == "" || timestamp >= thread.activity {
		thread.snippet = text
		thread.snippetSender = c.selfID
		thread.activity = timestamp
	}
	c.mu.Unlock()
	c.flush()
}

func (c *messageCache) replaceOptimisticLocked(offlineID, newID string) {
	ref, ok := c.offlineMessages[offlineID]
	if !ok || newID == "" {
		return
	}
	if ref.id == newID {
		return
	}
	messages := c.messagesByThread[ref.threadID]
	old := messages[ref.id]
	if existing := messages[newID]; existing != nil {
		c.rekeyPendingReactionsLocked(ref.threadID, ref.id, newID)
		c.removeMessageLocked(ref.threadID, ref.id)
		existing.offlineID = offlineID
		c.offlineMessages[offlineID] = messageRef{threadID: ref.threadID, id: newID}
		c.applyPendingReactionsLocked(ref.threadID, newID)
		return
	}
	if old == nil {
		return
	}
	delete(messages, ref.id)
	delete(c.messageThreads, ref.id)
	c.rekeyEncryptedAttachmentLocked(ref.threadID, ref.id, newID)
	c.rekeyPendingReactionsLocked(ref.threadID, ref.id, newID)
	old.id = newID
	old.local = false
	for _, attachmentID := range old.attachmentIDs {
		key := cachedRegularAttachmentKey{threadID: ref.threadID, attachmentID: attachmentID}
		if attachment, ok := c.attachmentsByID[key]; ok {
			attachment.MessageID = newID
			c.attachmentsByID[key] = attachment
		}
	}
	messages[newID] = old
	c.messageThreads[newID] = ref.threadID
	c.offlineMessages[offlineID] = messageRef{threadID: ref.threadID, id: newID}
	c.applyPendingReactionsLocked(ref.threadID, newID)
}

func (c *messageCache) removeMessageLocked(threadID int64, id string) {
	c.deletePendingReactionsForTargetLocked(threadID, id)
	c.clearXMARecordLocked(messageRef{threadID: threadID, id: id})
	messages := c.messagesByThread[threadID]
	msg := messages[id]
	if msg == nil {
		return
	}
	c.deleteEncryptedAttachmentLocked(encryptedAttachmentKey{threadID: threadID, messageID: id})
	for _, attachmentID := range msg.attachmentIDs {
		c.deleteRegularAttachmentLocked(cachedRegularAttachmentKey{threadID: threadID, attachmentID: attachmentID})
	}
	msg.attachmentIDs = nil
	msg.attachmentMetadata = nil
	delete(messages, id)
	if c.messageThreads[id] == threadID {
		delete(c.messageThreads, id)
	}
	if msg.offlineID != "" {
		if ref, ok := c.offlineMessages[msg.offlineID]; ok && ref.threadID == threadID && ref.id == id {
			delete(c.offlineMessages, msg.offlineID)
		}
	}
}

func (c *messageCache) removeMessage(threadID int64, id string) {
	c.mu.Lock()
	c.removeMessageLocked(threadID, id)
	c.mu.Unlock()
	c.flush()
}

func (c *messageCache) actionTarget(threadID int64, messageID string) (messageActionTarget, error) {
	if threadID <= 0 || messageID == "" {
		return messageActionTarget{}, errors.New("message action target: a conversation and message ID are required")
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	msg := c.messagesByThread[threadID][messageID]
	if msg == nil {
		return messageActionTarget{}, errors.New("message action target: unknown message in this conversation")
	}
	if msg.unsent {
		return messageActionTarget{}, errors.New("message action target: message is unsent and not actionable")
	}
	if msg.local {
		return messageActionTarget{}, errors.New("message action target: message is not confirmed yet")
	}
	fromMe := msg.fromMe || (c.selfID != 0 && msg.senderID == c.selfID)
	return messageActionTarget{
		messageID: msg.id,
		senderID:  msg.senderID,
		fromMe:    fromMe,
		selfID:    c.selfID,
	}, nil
}

func (c *messageCache) logLightSpeedReactionResultLocked(threadID int64, result reactionApplyResult) {
	if thread := c.threads[threadID]; thread != nil && thread.encrypted {
		debugEncryptedReactionResult(result)
	}
}

func (c *messageCache) applyEncryptedReaction(threadID, senderID int64, targetID, emoji string, timestamp int64) bool {
	result := c.applyReactionStatus(threadID, senderID, targetID, emoji, timestamp, true)
	debugEncryptedReactionResult(result)
	return result == reactionResultApplied
}

func (c *messageCache) applyRegularReaction(threadID, senderID int64, targetID, emoji string, timestamp int64) bool {
	return c.applyReaction(threadID, senderID, targetID, emoji, timestamp, false)
}

const maxReactionTimestamp = int64(1<<63 - 1)

func reactionIsOlder(timestamp int64, emoji string, previous cachedReaction) bool {
	return timestamp < previous.timestamp ||
		(timestamp == previous.timestamp && emoji != "" && previous.emoji == "")
}

func reactionDeleteTimestamp(timestamp int64, previous cachedReaction, exists bool) int64 {
	if exists && timestamp <= previous.timestamp && previous.timestamp < maxReactionTimestamp {
		return previous.timestamp + 1
	}
	return timestamp
}

func (c *messageCache) compactPendingReactionOrderLocked() {
	order := c.pendingReactionOrder[:0]
	seen := make(map[pendingReactionKey]struct{}, len(order))
	for _, key := range c.pendingReactionOrder {
		if _, exists := c.pendingReactions[key]; !exists {
			continue
		}
		if _, duplicate := seen[key]; duplicate {
			continue
		}
		seen[key] = struct{}{}
		order = append(order, key)
	}
	remaining := make([]pendingReactionKey, 0)
	for key := range c.pendingReactions {
		if _, exists := seen[key]; !exists {
			remaining = append(remaining, key)
		}
	}
	sort.Slice(remaining, func(i, j int) bool {
		if remaining[i].threadID != remaining[j].threadID {
			return remaining[i].threadID < remaining[j].threadID
		}
		if remaining[i].targetID != remaining[j].targetID {
			return remaining[i].targetID < remaining[j].targetID
		}
		return remaining[i].senderID < remaining[j].senderID
	})
	c.pendingReactionOrder = append(order, remaining...)
}

func (c *messageCache) deletePendingReactionsForTargetLocked(threadID int64, targetID string) {
	for key := range c.pendingReactions {
		if key.threadID == threadID && key.targetID == targetID {
			delete(c.pendingReactions, key)
		}
	}
	c.compactPendingReactionOrderLocked()
}

func (c *messageCache) deletePendingReactionsForThreadLocked(threadID int64) {
	for key := range c.pendingReactions {
		if key.threadID == threadID {
			delete(c.pendingReactions, key)
		}
	}
	c.compactPendingReactionOrderLocked()
}

func (c *messageCache) mergePendingReactionLocked(key pendingReactionKey, pending pendingReaction) {
	if previous, exists := c.pendingReactions[key]; exists &&
		reactionIsOlder(pending.reaction.timestamp, pending.reaction.emoji, previous.reaction) {
		return
	}
	if c.pendingReactions == nil {
		c.pendingReactions = make(map[pendingReactionKey]pendingReaction)
	}
	c.pendingReactions[key] = pending
}

func (c *messageCache) migratePendingReactionsLocked(oldID, newID int64) {
	if oldID == newID {
		return
	}
	for key, pending := range c.pendingReactions {
		if key.threadID != oldID {
			continue
		}
		delete(c.pendingReactions, key)
		migrated := key
		migrated.threadID = newID
		c.mergePendingReactionLocked(migrated, pending)
	}
	for i, key := range c.pendingReactionOrder {
		if key.threadID == oldID {
			c.pendingReactionOrder[i].threadID = newID
		}
	}
	c.compactPendingReactionOrderLocked()
}

func (c *messageCache) migrateXMARecordsLocked(oldID, newID int64) {
	if oldID == newID {
		return
	}
	for ref, record := range c.xmaRecords {
		if ref.threadID != oldID {
			continue
		}
		delete(c.xmaRecords, ref)
		migrated := messageRef{threadID: newID, id: ref.id}
		if _, exists := c.xmaRecords[migrated]; !exists {
			c.xmaRecords[migrated] = record
		}
	}
	for i, ref := range c.xmaRecordOrder {
		if ref.threadID == oldID {
			c.xmaRecordOrder[i].threadID = newID
		}
	}
}

func (c *messageCache) rekeyPendingReactionsLocked(threadID int64, oldID, newID string) {
	if oldID == newID {
		return
	}
	for key, pending := range c.pendingReactions {
		if key.threadID != threadID || key.targetID != oldID {
			continue
		}
		delete(c.pendingReactions, key)
		migrated := key
		migrated.targetID = newID
		c.mergePendingReactionLocked(migrated, pending)
	}
	for i, key := range c.pendingReactionOrder {
		if key.threadID == threadID && key.targetID == oldID {
			c.pendingReactionOrder[i].targetID = newID
		}
	}
	c.compactPendingReactionOrderLocked()
}

func (c *messageCache) storePendingReactionLocked(threadID, senderID int64, targetID, emoji string,
	timestamp int64, encrypted bool) reactionApplyResult {
	if threadID <= 0 || senderID <= 0 || targetID == "" || validateEncryptedReactionEmoji(emoji) != nil {
		return reactionResultDropped
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	key := pendingReactionKey{threadID: threadID, targetID: targetID, senderID: senderID}
	pending := pendingReaction{reaction: cachedReaction{emoji: emoji, timestamp: timestamp}, encrypted: encrypted}
	if previous, exists := c.pendingReactions[key]; exists &&
		reactionIsOlder(timestamp, emoji, previous.reaction) {
		return reactionResultDropped
	}
	if c.pendingReactions == nil {
		c.pendingReactions = make(map[pendingReactionKey]pendingReaction)
	}
	for i, ordered := range c.pendingReactionOrder {
		if ordered == key {
			c.pendingReactionOrder = append(c.pendingReactionOrder[:i], c.pendingReactionOrder[i+1:]...)
			break
		}
	}
	c.pendingReactions[key] = pending
	c.pendingReactionOrder = append(c.pendingReactionOrder, key)
	c.boundPendingReactionsLocked()
	return reactionResultPending
}

func (c *messageCache) boundPendingReactionsLocked() {
	for len(c.pendingReactionOrder) > 0 {
		normalCount := 0
		historyCounts := make(map[int64]int)
		for key := range c.pendingReactions {
			if c.historyThreads[key.threadID] {
				historyCounts[key.threadID]++
			} else {
				normalCount++
			}
		}
		evictNormal := normalCount > maxPendingReactions
		var evictThread int64
		for threadID, count := range historyCounts {
			if count > maxHistoryPendingReactions {
				evictThread = threadID
				break
			}
		}
		if !evictNormal && evictThread == 0 {
			return
		}
		evicted := false
		for i, key := range c.pendingReactionOrder {
			eligible := evictNormal && !c.historyThreads[key.threadID] || evictThread != 0 && key.threadID == evictThread
			if !eligible {
				continue
			}
			c.pendingReactionOrder = append(c.pendingReactionOrder[:i], c.pendingReactionOrder[i+1:]...)
			pending := c.pendingReactions[key]
			delete(c.pendingReactions, key)
			if pending.encrypted {
				writeEncryptedDebugLog("reaction", "reaction dropped: target not cached")
			}
			evicted = true
			break
		}
		if !evicted {
			return
		}
	}
}

func (c *messageCache) applyReactionToMessageLocked(msg *cachedMessage, senderID int64, emoji string, timestamp int64) bool {
	if msg == nil || msg.unsent {
		return false
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	previous, exists := msg.reactions[senderID]
	if exists && reactionIsOlder(timestamp, emoji, previous) {
		return false
	}
	if msg.reactions == nil {
		msg.reactions = make(map[int64]cachedReaction)
	}
	// Keep empty-emoji entries as removal tombstones. They are hidden by
	// reactionsLocked but prevent an older upsert from resurrecting a reaction.
	msg.reactions[senderID] = cachedReaction{emoji: emoji, timestamp: timestamp}
	return true
}

func (c *messageCache) applyPendingReactionsLocked(threadID int64, targetID string) {
	msg := c.messagesByThread[threadID][targetID]
	if msg == nil || msg.unsent || len(c.pendingReactions) == 0 {
		return
	}
	encryptedApplied := 0
	for key, pending := range c.pendingReactions {
		if key.threadID != threadID || key.targetID != targetID {
			continue
		}
		if c.applyReactionToMessageLocked(msg, key.senderID, pending.reaction.emoji, pending.reaction.timestamp) && pending.encrypted {
			encryptedApplied++
		}
		delete(c.pendingReactions, key)
	}
	c.compactPendingReactionOrderLocked()
	for i := 0; i < encryptedApplied; i++ {
		debugEncryptedReactionResult(reactionResultApplied)
	}
}

func (c *messageCache) applyReactionLocked(threadID, senderID int64, targetID, emoji string,
	timestamp int64, encryptedOnly bool) reactionApplyResult {
	if threadID <= 0 || senderID <= 0 || targetID == "" || validateEncryptedReactionEmoji(emoji) != nil {
		return reactionResultDropped
	}
	thread := c.threads[threadID]
	if thread == nil {
		if encryptedOnly {
			return c.storePendingReactionLocked(threadID, senderID, targetID, emoji, timestamp, true)
		}
		return reactionResultDropped
	}
	if encryptedOnly && !thread.encrypted {
		return reactionResultDropped
	}
	msg := c.messagesByThread[threadID][targetID]
	if msg == nil {
		return c.storePendingReactionLocked(threadID, senderID, targetID, emoji, timestamp,
			encryptedOnly || thread.encrypted)
	}
	if msg.unsent {
		return reactionResultDropped
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	if !c.applyReactionToMessageLocked(msg, senderID, emoji, timestamp) {
		return reactionResultDropped
	}
	return reactionResultApplied
}

func (c *messageCache) applyRegularReactionDeleteLocked(threadID, senderID int64, targetID string) reactionApplyResult {
	if threadID <= 0 || senderID <= 0 || targetID == "" {
		return reactionResultDropped
	}
	timestamp := c.now().UnixMilli()
	key := pendingReactionKey{threadID: threadID, targetID: targetID, senderID: senderID}
	if msg := c.messagesByThread[threadID][targetID]; msg != nil {
		previous, exists := msg.reactions[senderID]
		timestamp = reactionDeleteTimestamp(timestamp, previous, exists)
	}
	if pending, exists := c.pendingReactions[key]; exists {
		timestamp = reactionDeleteTimestamp(timestamp, pending.reaction, true)
	}
	return c.applyReactionLocked(threadID, senderID, targetID, "", timestamp, false)
}

func (c *messageCache) applyReactionStatus(threadID, senderID int64, targetID, emoji string,
	timestamp int64, encryptedOnly bool) reactionApplyResult {
	c.mu.Lock()
	result := c.applyReactionLocked(threadID, senderID, targetID, emoji, timestamp, encryptedOnly)
	c.mu.Unlock()
	if result == reactionResultApplied {
		c.flush()
	}
	return result
}

func (c *messageCache) applyReaction(threadID, senderID int64, targetID, emoji string, timestamp int64, encryptedOnly bool) bool {
	return c.applyReactionStatus(threadID, senderID, targetID, emoji, timestamp, encryptedOnly) == reactionResultApplied
}

func (c *messageCache) applyEncryptedRevoke(threadID, authorID int64, targetID string, timestamp int64) bool {
	return c.applyEncryptedRevokeMode(threadID, authorID, targetID, timestamp, false)
}

func (c *messageCache) applyEncryptedRevokeMode(threadID, authorID int64, targetID string, timestamp int64, protectThread bool) (applied bool) {
	reason := "revoke dropped: target unavailable"
	defer func() {
		writeEncryptedDebugLog("revoke", reason)
	}()
	if threadID <= 0 || authorID <= 0 || targetID == "" {
		return false
	}
	c.mu.Lock()
	thread := c.threads[threadID]
	if thread == nil || !thread.encrypted {
		c.mu.Unlock()
		return false
	}
	msg := c.messagesByThread[threadID][targetID]
	if msg != nil && msg.senderID != authorID {
		reason = "revoke dropped: author mismatch"
		c.mu.Unlock()
		return false
	}
	if msg != nil && msg.unsent {
		c.mu.Unlock()
		return false
	}
	c.unsentMessageLockedMode(threadID, authorID, targetID, timestamp, protectThread)
	c.mu.Unlock()
	c.flush()
	reason = "revoke applied"
	return true
}

// applyEncryptedEdit replaces the text of an already cached encrypted message
// in place, so a streaming or corrected AI answer keeps its message ID, its
// position and its reactions. The envelope sender must match the author:
// otherwise any participant could rewrite somebody else's message. Edits also
// carry their own timestamp, and an older edit never overwrites a newer one.
func (c *messageCache) applyEncryptedEdit(threadID, senderID int64, targetID, text string, timestampMS int64) bool {
	if c == nil || threadID <= 0 || senderID <= 0 || targetID == "" || strings.TrimSpace(text) == "" {
		return false
	}
	c.mu.Lock()
	thread := c.threads[threadID]
	if thread == nil || !thread.encrypted {
		c.mu.Unlock()
		return false
	}
	msg := c.messagesByThread[threadID][targetID]
	if msg == nil || msg.unsent {
		c.mu.Unlock()
		return false
	}
	if msg.senderID != senderID {
		c.mu.Unlock()
		return false
	}
	if timestampMS > 0 && msg.editTimestamp > 0 && timestampMS < msg.editTimestamp {
		c.mu.Unlock()
		return false
	}
	// An AI reply that arrived under a person's envelope keeps its attribution
	// prefix when the edit text would otherwise drop it.
	if (strings.HasPrefix(msg.text, "Meta AI: ") || msg.text == metaAIReplyFallbackLabel) &&
		senderID != metaAIMessengerID && !strings.HasPrefix(text, "Meta AI: ") {
		text = "Meta AI: " + text
	}
	msg.text = text
	if timestampMS > 0 {
		msg.editTimestamp = timestampMS
	}
	if msg.timestamp >= thread.activity {
		thread.snippet = msg.text
	}
	c.mu.Unlock()
	c.flush()
	return true
}

func (c *messageCache) unsentMessageLocked(threadID, authorID int64, targetID string, timestamp int64) {
	c.unsentMessageLockedMode(threadID, authorID, targetID, timestamp, false)
}

func (c *messageCache) unsentMessageLockedMode(threadID, authorID int64, targetID string, timestamp int64, protectThread bool) {
	c.deletePendingReactionsForTargetLocked(threadID, targetID)
	c.clearXMARecordLocked(messageRef{threadID: threadID, id: targetID})
	messages := c.messagesByThread[threadID]
	msg := messages[targetID]
	created := msg == nil
	if created {
		fromMe := c.selfID != 0 && authorID == c.selfID
		c.putMessageLocked(threadID, targetID, "", authorID, "", timestamp, timestamp, 0, fromMe, false, false, true)
		msg = c.messagesByThread[threadID][targetID]
		if msg == nil {
			return
		}
	}
	oldText := msg.text
	c.deleteEncryptedAttachmentLocked(encryptedAttachmentKey{threadID: threadID, messageID: targetID})
	for _, attachmentID := range msg.attachmentIDs {
		c.deleteRegularAttachmentLocked(cachedRegularAttachmentKey{threadID: threadID, attachmentID: attachmentID})
	}
	msg.attachmentIDs = nil
	msg.attachmentMetadata = nil
	if msg.offlineID != "" {
		if ref, ok := c.offlineMessages[msg.offlineID]; ok && ref.threadID == threadID && ref.id == targetID {
			delete(c.offlineMessages, msg.offlineID)
		}
	}
	msg.offlineID = ""
	msg.text = ""
	msg.replyTo = ""
	msg.reactions = nil
	msg.unsent = true
	msg.local = false
	if thread := c.threads[threadID]; !protectThread && thread != nil && ((created && thread.snippet == "") ||
		(!created && thread.snippet == oldText && thread.snippetSender == msg.senderID)) {
		thread.snippet = unsentMessageText
		thread.snippetSender = msg.senderID
		if msg.timestamp > thread.activity {
			thread.activity = msg.timestamp
		}
	}
	if created {
		c.boundMessagesLocked(threadID)
	}
}

func (c *messageCache) deleteThreadLocked(lightspeedID int64) {
	id := c.mappedThreadIDLocked(lightspeedID)
	delete(c.historyThreads, id)
	delete(c.historyThreads, lightspeedID)
	c.deletePendingReactionsForThreadLocked(id)
	c.deletePendingReactionsForThreadLocked(lightspeedID)
	// Clear XMA records for this thread.
	for ref := range c.xmaRecords {
		if ref.threadID == id || ref.threadID == lightspeedID {
			c.clearXMARecordLocked(ref)
		}
	}
	delete(c.threads, id)
	delete(c.threads, lightspeedID)
	c.deleteParticipantNicknamesLocked(id)
	c.deleteParticipantNicknamesLocked(lightspeedID)
	c.compactParticipantNicknameOrderLocked()
	for _, threadID := range []int64{id, lightspeedID} {
		for messageID := range c.messagesByThread[threadID] {
			c.removeMessageLocked(threadID, messageID)
		}
		delete(c.messagesByThread, threadID)
	}
	for key, mappedID := range c.threadAliases {
		if key == id || key == lightspeedID || mappedID == id || mappedID == lightspeedID {
			delete(c.threadAliases, key)
		}
	}
	for key, mappedID := range c.hybridThreadAliases {
		if key == id || key == lightspeedID || mappedID == id || mappedID == lightspeedID {
			delete(c.hybridThreadAliases, key)
		}
	}
}

func messageLess(a, b *cachedMessage) bool {
	if a.timestamp != b.timestamp {
		return a.timestamp < b.timestamp
	}
	if a.primary != b.primary {
		return a.primary < b.primary
	}
	if a.secondary != b.secondary {
		return a.secondary < b.secondary
	}
	if a.sequence != b.sequence {
		return a.sequence < b.sequence
	}
	return a.id < b.id
}

func (c *messageCache) sortedMessagesLocked(threadID int64) []*cachedMessage {
	messages := c.messagesByThread[threadID]
	ordered := make([]*cachedMessage, 0, len(messages))
	for _, msg := range messages {
		ordered = append(ordered, msg)
	}
	sort.Slice(ordered, func(i, j int) bool { return messageLess(ordered[i], ordered[j]) })
	return ordered
}

func (c *messageCache) boundMessagesLocked(threadID int64) {
	limit := maxCachedMessages
	if c.historyThreads[threadID] {
		limit = maxHistoryCachedMessages
	}
	if len(c.messagesByThread[threadID]) <= limit {
		return
	}
	ordered := c.sortedMessagesLocked(threadID)
	for i := 0; i < len(ordered)-limit; i++ {
		c.removeMessageLocked(threadID, ordered[i].id)
	}
}

func (c *messageCache) markHistoryThread(threadID int64) {
	if threadID <= 0 {
		return
	}
	c.mu.Lock()
	if c.historyThreads == nil {
		c.historyThreads = make(map[int64]bool)
	}
	c.historyThreads[threadID] = true
	c.mu.Unlock()
}

func (c *messageCache) historyThreadIDs() []int64 {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ids := make([]int64, 0, len(c.historyThreads))
	for threadID, enabled := range c.historyThreads {
		if enabled {
			ids = append(ids, threadID)
		}
	}
	sort.Slice(ids, func(i, j int) bool { return ids[i] < ids[j] })
	return ids
}

func (c *messageCache) oldestMessage(threadID int64) (cachedMessage, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	for _, msg := range c.sortedMessagesLocked(threadID) {
		if msg != nil && msg.id != "" && msg.timestamp > 0 {
			return cloneCachedMessage(*msg), true
		}
	}
	return cachedMessage{}, false
}

func (c *messageCache) messageTimestamp(threadID int64, messageID string) (int64, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	msg := c.messagesByThread[threadID][messageID]
	if msg == nil || msg.timestamp <= 0 {
		return 0, false
	}
	return msg.timestamp, true
}

func (c *messageCache) messageIDSet(threadID int64) map[string]struct{} {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ids := make(map[string]struct{}, len(c.messagesByThread[threadID]))
	for id := range c.messagesByThread[threadID] {
		ids[id] = struct{}{}
	}
	return ids
}

func (c *messageCache) countNewMessages(threadID int64, before map[string]struct{}) int {
	c.mu.RLock()
	defer c.mu.RUnlock()
	added := 0
	for id := range c.messagesByThread[threadID] {
		if _, exists := before[id]; !exists {
			added++
		}
	}
	return added
}

func (c *messageCache) boundThreadsLocked() {
	if len(c.threads) <= maxCachedConversations {
		return
	}
	ordered := make([]*cachedThread, 0, len(c.threads))
	for _, thread := range c.threads {
		ordered = append(ordered, thread)
	}
	sort.Slice(ordered, func(i, j int) bool {
		if ordered[i].activity != ordered[j].activity {
			return ordered[i].activity > ordered[j].activity
		}
		return ordered[i].id > ordered[j].id
	})
	for _, thread := range ordered[maxCachedConversations:] {
		c.deleteThreadLocked(thread.lightspeedID)
	}
}

func (c *messageCache) thread(id int64) (threadSnapshot, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	thread := c.threads[id]
	if thread == nil {
		return threadSnapshot{}, false
	}
	return threadSnapshot{
		id: thread.id, lightspeedID: thread.lightspeedID, folder: thread.folder,
		threadType: thread.threadType, encrypted: thread.encrypted,
	}, true
}

func (c *messageCache) hasMessages(id int64) bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return len(c.messagesByThread[id]) > 0
}

func (c *messageCache) senderNameLocked(senderID int64, fromMe bool) string {
	if fromMe || (c.selfID != 0 && senderID == c.selfID) {
		return "You"
	}
	if name := c.contacts[senderID]; name != "" {
		return name
	}
	// Meta AI writes from its own Messenger account. Show its name even when
	// no contact row has been loaded yet.
	if senderID == metaAIMessengerID {
		return metaAIName
	}
	if senderID == 0 {
		return "Messenger"
	}
	return "User " + strconv.FormatInt(senderID, 10)
}

func (c *messageCache) senderNameInThreadLocked(threadID, senderID int64, fromMe bool) string {
	if !fromMe && c.selfID != senderID {
		key := cachedParticipantNicknameKey{threadID: threadID, contactID: senderID}
		if nickname := c.participantNicknames[key]; nickname != "" {
			return nickname
		}
	}
	return c.senderNameLocked(senderID, fromMe)
}

func (c *messageCache) otherParticipantNicknameLocked(thread *cachedThread) string {
	if c.selfID <= 0 {
		return ""
	}
	var selectedID int64
	var selectedName string
	for key, nickname := range c.participantNicknames {
		if key.threadID != thread.id || key.contactID == c.selfID || nickname == "" {
			continue
		}
		if selectedID != 0 && selectedID != key.contactID {
			return ""
		}
		selectedID = key.contactID
		selectedName = nickname
	}
	return selectedName
}

// blankSnippetPreviewLocked derives a conversation preview for a thread whose
// stored snippet is blank from the newest cached message that has something to
// show. It makes one linear pass over the thread's messages, breaking ties the
// same way messageLess orders them, and modifies no state. Called with the
// cache lock held.
func (c *messageCache) blankSnippetPreviewLocked(threadID int64) (string, int64, bool) {
	var best *cachedMessage
	var bestText string
	for _, msg := range c.messagesByThread[threadID] {
		text := c.messagePreviewTextLocked(threadID, msg)
		if text == "" {
			continue
		}
		if best == nil || messageLess(best, msg) {
			best, bestText = msg, text
		}
	}
	if best == nil {
		return "", 0, false
	}
	return bestText, best.senderID, true
}

// messagePreviewTextLocked returns the text a cached message contributes to a
// conversation preview: the unsent label, the stored text (view-once labels
// are already stored as text), or the attachment label the message list
// shows. It returns "" when the message has nothing to show. Called with the
// cache lock held.
func (c *messageCache) messagePreviewTextLocked(threadID int64, msg *cachedMessage) string {
	if msg.unsent {
		return unsentMessageText
	}
	if msg.text != "" {
		return msg.text
	}
	for _, attachmentID := range msg.attachmentIDs {
		if attachment, live := c.attachmentsByID[cachedRegularAttachmentKey{threadID: threadID, attachmentID: attachmentID}]; live {
			return regularAttachmentMessageText("", attachment)
		}
		if _, ok := msg.attachmentMetadata[attachmentID]; ok {
			return "Shared an attachment"
		}
	}
	if len(msg.attachmentIDs) > 0 {
		return "Shared an attachment"
	}
	return ""
}

// snippetPrefixNamesLocked returns every name form a leading snippet prefix
// may duplicate: the sender's display name, their nickname in this chat, and
// whole leading or trailing runs of words of their full name (names can be
// Vietnamese, multiple words, given name last). Called with the cache lock
// held.
func (c *messageCache) snippetPrefixNamesLocked(threadID, senderID int64, displayName string) []string {
	names := []string{displayName}
	if nickname := c.participantNicknames[cachedParticipantNicknameKey{threadID: threadID, contactID: senderID}]; nickname != "" {
		names = append(names, nickname)
	}
	fullName := c.contacts[senderID]
	if fullName == "" {
		fullName = displayName
	}
	words := strings.Fields(fullName)
	for i := 1; i < len(words); i++ {
		names = append(names, strings.Join(words[:i], " "), strings.Join(words[i:], " "))
	}
	return names
}

// stripDoubledSnippetPrefix removes one leading "<name>: " from snippet when
// the name equals, case-insensitively, one of the given sender name forms.
// Anything else, such as "Note: buy milk", is kept. The stored snippet is
// never modified; only the displayed preview changes.
func stripDoubledSnippetPrefix(snippet string, names []string) string {
	index := strings.Index(snippet, ": ")
	if index <= 0 || index+2 >= len(snippet) {
		return snippet
	}
	prefix := snippet[:index]
	for _, name := range names {
		if name != "" && strings.EqualFold(prefix, name) {
			return snippet[index+2:]
		}
	}
	return snippet
}

func (c *messageCache) conversations() []conversation {
	c.mu.RLock()
	defer c.mu.RUnlock()
	threads := make([]*cachedThread, 0, len(c.threads))
	for _, thread := range c.threads {
		threads = append(threads, thread)
	}
	sort.Slice(threads, func(i, j int) bool {
		if threads[i].activity != threads[j].activity {
			return threads[i].activity > threads[j].activity
		}
		if threads[i].name != threads[j].name {
			return threads[i].name < threads[j].name
		}
		return threads[i].id < threads[j].id
	})
	items := make([]conversation, 0, len(threads))
	for _, thread := range threads {
		title := strings.TrimSpace(thread.name)
		if thread.threadType.IsOneToOne() || thread.threadType == table.UNKNOWN_THREAD_TYPE {
			if nickname := c.otherParticipantNicknameLocked(thread); nickname != "" {
				title = nickname
			} else if c.contacts[thread.id] != "" {
				title = c.contacts[thread.id]
			} else if c.contacts[thread.lightspeedID] != "" {
				title = c.contacts[thread.lightspeedID]
			}
		}
		if title == "" {
			title = "Conversation " + strconv.FormatInt(thread.id, 10)
		}
		preview := thread.snippet
		previewSender := thread.snippetSender
		if preview == "" {
			// Blank snippet (messages were only loaded from history):
			// derive the preview from the newest cached message at read
			// time. Thread state and order are not modified.
			if text, senderID, ok := c.blankSnippetPreviewLocked(thread.id); ok {
				preview, previewSender = text, senderID
			}
		}
		if preview != "" && previewSender != 0 {
			name := c.senderNameLocked(previewSender, false)
			if thread.snippet != "" {
				// Server snippets often already start with the sender's
				// name; drop one duplicated leading "<name>: " so the
				// preview does not show the name twice.
				preview = stripDoubledSnippetPrefix(preview, c.snippetPrefixNamesLocked(thread.id, previewSender, name))
			}
			preview = name + ": " + preview
		}
		item := conversation{
			ID: strconv.FormatInt(thread.id, 10), Title: title, Preview: preview, Encrypted: thread.encrypted,
		}
		if thread.lightspeedID > 0 && thread.lightspeedID != thread.id {
			item.ThreadKey = strconv.FormatInt(thread.lightspeedID, 10)
		}
		items = append(items, item)
	}
	return items
}

func regularAttachmentMessageText(text string, attachment regularAttachment) string {
	if text != "" {
		return text
	}
	if attachment.Image {
		return "Shared an image: " + attachment.Name
	}
	return "Shared a file: " + attachment.Name
}

func (c *messageCache) messages(id int64) []message {
	return c.messagesWithAttachmentChecker(id, nil)
}

func truncateReplyPreview(text string) string {
	runes := []rune(text)
	if len(runes) > maxReplyPreviewRunes {
		return string(runes[:maxReplyPreviewRunes])
	}
	return text
}

func (c *messageCache) replyPreviewLocked(threadID int64, msg *cachedMessage) *messageReplyTo {
	if msg.replyTo == "" {
		return nil
	}
	target := c.messagesByThread[threadID][msg.replyTo]
	if target == nil {
		return &messageReplyTo{ID: msg.replyTo, Sender: "Unknown", Text: unavailableMessageText}
	}
	fromMe := target.fromMe || (c.selfID != 0 && target.senderID == c.selfID)
	text := target.text
	switch {
	case target.unsent:
		text = unsentMessageText
	case text == "" && len(target.attachmentIDs) > 0:
		text = "Shared an attachment"
	case text == "":
		text = unavailableMessageText
	}
	return &messageReplyTo{
		ID:     msg.replyTo,
		Sender: c.senderNameInThreadLocked(threadID, target.senderID, fromMe),
		Text:   truncateReplyPreview(text),
	}
}

func (c *messageCache) reactionsLocked(msg *cachedMessage) *[]messageReaction {
	if len(msg.reactions) == 0 {
		return nil
	}
	byEmoji := make(map[string]*messageReaction)
	for senderID, reaction := range msg.reactions {
		if reaction.emoji == "" {
			continue
		}
		aggregate := byEmoji[reaction.emoji]
		if aggregate == nil {
			aggregate = &messageReaction{Emoji: reaction.emoji}
			byEmoji[reaction.emoji] = aggregate
		}
		aggregate.Count++
		if c.selfID != 0 && senderID == c.selfID {
			aggregate.Mine = true
		}
	}
	if len(byEmoji) == 0 {
		return nil
	}
	ordered := make([]messageReaction, 0, len(byEmoji))
	for _, reaction := range byEmoji {
		ordered = append(ordered, *reaction)
	}
	sort.Slice(ordered, func(i, j int) bool { return ordered[i].Emoji < ordered[j].Emoji })
	return &ordered
}

func (c *messageCache) messagesWithAttachmentChecker(id int64, hasAttachment func(string) bool) []message {
	type pendingMessage struct {
		item      message
		messageID string
	}

	c.mu.RLock()
	ordered := c.sortedMessagesLocked(id)
	pending := make([]pendingMessage, 0, len(ordered))
	for _, msg := range ordered {
		fromMe := msg.fromMe || (c.selfID != 0 && msg.senderID == c.selfID)
		base := message{
			Sender:      c.senderNameInThreadLocked(id, msg.senderID, fromMe),
			Text:        msg.text,
			ID:          msg.id,
			FromMe:      fromMe,
			Unsent:      msg.unsent,
			TimestampMs: msg.timestamp,
		}
		if thread := c.threads[id]; thread != nil && thread.encrypted {
			base.ViewOnce = viewOnceOpenedStateForText(msg.text)
		}
		if msg.unsent {
			base.Text = unsentMessageText
			pending = append(pending, pendingMessage{item: base, messageID: msg.id})
			continue
		}
		base.ReplyTo = c.replyPreviewLocked(id, msg)
		base.Reactions = c.reactionsLocked(msg)
		if _, sentViewOnce := parseViewOnceSentLabel(msg.text); !sentViewOnce {
			if attachment, ok := c.encryptedAttachments[encryptedAttachmentKey{threadID: id, messageID: msg.id}]; ok {
				base.AttachmentID = msg.id
				base.AttachmentKind = encryptedAttachmentKind(attachment.mediaType, attachment.image)
				base.AttachmentSize = encryptedAttachmentSize(attachment.advertisedSize)
				base.AttachmentWidth, base.AttachmentHeight = validatedAttachmentDimensions(attachment.width, attachment.height)
			}
		}
		emittedAttachment := false
		for _, attachmentID := range msg.attachmentIDs {
			attachment, live := c.attachmentsByID[cachedRegularAttachmentKey{threadID: id, attachmentID: attachmentID}]
			metadata, hasMetadata := msg.attachmentMetadata[attachmentID]
			if !live && !hasMetadata {
				continue
			}
			item := base
			item.AttachmentID = attachmentID
			if live {
				item.Text = regularAttachmentMessageText(msg.text, attachment)
				item.AttachmentKind = regularAttachmentKindFor(attachment)
				item.AttachmentSize = attachment.Size
				if item.AttachmentSize == 0 {
					item.AttachmentSize = metadata.Size
				}
				item.AttachmentWidth, item.AttachmentHeight = mergeAttachmentDimensions(
					metadata.Width, metadata.Height, attachment.Width, attachment.Height,
				)
			} else {
				if item.Text == "" {
					item.Text = "Shared an attachment"
				}
				item.AttachmentKind = normalizeAttachmentKind(metadata.Kind)
				item.AttachmentSize = metadata.Size
				item.AttachmentWidth, item.AttachmentHeight = validatedAttachmentDimensions(metadata.Width, metadata.Height)
			}
			if item.AttachmentSize < 0 {
				item.AttachmentSize = 0
			}
			pending = append(pending, pendingMessage{item: item, messageID: msg.id})
			emittedAttachment = true
		}
		if !emittedAttachment {
			if base.Text == "" && len(msg.attachmentIDs) > 0 {
				base.Text = "Shared an attachment"
			}
			if base.Text != "" || len(msg.attachmentIDs) == 0 {
				pending = append(pending, pendingMessage{item: base, messageID: msg.id})
			}
		}
	}
	c.mu.RUnlock()

	items := make([]message, 0, len(pending))
	for _, pending := range pending {
		item := pending.item
		_, sentViewOnce := parseViewOnceSentLabel(item.Text)
		if !item.Unsent && !sentViewOnce && hasAttachment != nil && item.AttachmentID == "" && hasAttachment(pending.messageID) {
			item.AttachmentID = pending.messageID
		}
		if item.Unsent || item.AttachmentID == "" {
			item.AttachmentKind = ""
			item.AttachmentSize = 0
			item.AttachmentWidth = 0
			item.AttachmentHeight = 0
		} else if item.AttachmentKind == "" {
			item.AttachmentKind = "file"
		}
		if item.Unsent {
			item.AttachmentID = ""
		}
		items = append(items, item)
	}
	return items
}

func (c *messageCache) currentTimestamp() int64 {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.now().UnixMilli()
}

// catchupMarkerFor returns the stored catch-up marker for a thread.
// Returns a zero marker if none exists (meaning catch-up is needed).
func (c *messageCache) catchupMarkerFor(threadID int64) catchupMarker {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.catchupMarkers[threadID]
}

// setCatchupMarker stores the catch-up marker for a thread and flushes.
func (c *messageCache) setCatchupMarker(threadID int64, marker catchupMarker) {
	if c == nil || threadID <= 0 {
		return
	}
	c.mu.Lock()
	if c.catchupMarkers == nil {
		c.catchupMarkers = make(map[int64]catchupMarker)
	}
	c.catchupMarkers[threadID] = marker
	c.mu.Unlock()
	c.flush()
}

// storedMessageCount returns the number of stored messages for a thread.
func (c *messageCache) storedMessageCount(threadID int64) int {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return len(c.messagesByThread[threadID])
}

// oldestStoredTimestamp returns the timestamp of the oldest stored message
// for a thread, or 0 if no messages are stored.
func (c *messageCache) oldestStoredTimestamp(threadID int64) int64 {
	oldest, ok := c.oldestMessage(threadID)
	if !ok {
		return 0
	}
	return oldest.timestamp
}
