package main

import (
	"crypto/sha256"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

const (
	maxCachedMessages      = 200
	maxCachedConversations = 500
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
}

type cachedMessage struct {
	id        string
	offlineID string
	threadID  int64
	senderID  int64
	text      string
	timestamp int64
	primary   int64
	secondary int64
	sequence  uint64
	fromMe    bool
	local     bool
}

type messageRef struct {
	threadID int64
	id       string
}

type threadSnapshot struct {
	id           int64
	lightspeedID int64
	folder       string
	threadType   table.ThreadType
	encrypted    bool
}

type messageCache struct {
	mu sync.RWMutex

	selfID           int64
	contacts         map[int64]string
	threads          map[int64]*cachedThread
	messagesByThread map[int64]map[string]*cachedMessage
	messageThreads   map[string]int64
	offlineMessages  map[string]messageRef
	threadAliases    map[int64]int64
	sequence         uint64
	now              func() time.Time
}

func newMessageCache() *messageCache {
	return &messageCache{
		contacts:         make(map[int64]string),
		threads:          make(map[int64]*cachedThread),
		messagesByThread: make(map[int64]map[string]*cachedMessage),
		messageThreads:   make(map[string]int64),
		offlineMessages:  make(map[string]messageRef),
		threadAliases:    make(map[int64]int64),
		now:              time.Now,
	}
}

func (c *messageCache) reset(selfID int64) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.selfID = selfID
	c.contacts = make(map[int64]string)
	c.threads = make(map[int64]*cachedThread)
	c.messagesByThread = make(map[int64]map[string]*cachedMessage)
	c.messageThreads = make(map[string]int64)
	c.offlineMessages = make(map[string]messageRef)
	c.threadAliases = make(map[int64]int64)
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

func (c *messageCache) ingest(tbl *table.LSTable) {
	if tbl == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()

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
		if mapping.ThreadKey != 0 && mapping.ThreadJID != 0 {
			c.threadAliases[mapping.ThreadKey] = mapping.ThreadJID
		}
	}
	for _, mapping := range tbl.LSVerifyHybridThreadExists {
		if mapping.ThreadKey != 0 && mapping.ThreadJID != 0 {
			c.threadAliases[mapping.ThreadKey] = mapping.ThreadJID
		}
	}
	for _, mapping := range tbl.LSCreateOpenToE2EEThreadLink {
		if mapping.OpenThreadID != 0 && mapping.ArmadilloThreadID != 0 {
			c.threadAliases[mapping.OpenThreadID] = mapping.ArmadilloThreadID
		}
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

	for _, msg := range tbl.LSUpsertMessage {
		c.putLightspeedMessageLocked(msg.ThreadKey, msg.MessageId, msg.OfflineThreadingId, msg.SenderId,
			msg.Text, msg.TimestampMs, msg.PrimarySortKey, msg.SecondarySortKey, msg.IsUnsent)
	}
	for _, msg := range tbl.LSInsertMessage {
		c.putLightspeedMessageLocked(msg.ThreadKey, msg.MessageId, msg.OfflineThreadingId, msg.SenderId,
			msg.Text, msg.TimestampMs, msg.PrimarySortKey, msg.SecondarySortKey, msg.IsUnsent)
	}
	for _, msg := range tbl.LSDeleteThenInsertMessage {
		c.putLightspeedMessageLocked(msg.ThreadKey, msg.MessageId, msg.OfflineThreadingId, msg.SenderId,
			msg.Text, msg.TimestampMs, msg.PrimarySortKey, msg.SecondarySortKey, msg.IsUnsent)
	}
	for _, edit := range tbl.LSEditMessage {
		if threadID, ok := c.messageThreads[edit.MessageID]; ok {
			if msg := c.messagesByThread[threadID][edit.MessageID]; msg != nil {
				msg.text = edit.Text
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
	for _, del := range tbl.LSDeleteThread {
		c.deleteThreadLocked(del.ThreadKey)
	}
	for _, del := range tbl.LSDeletePartialThread {
		c.deleteThreadLocked(del.ThreadKey)
	}
	for _, del := range tbl.LSHybridThreadDelete {
		c.deleteThreadLocked(del.ThreadKey)
	}
	c.boundThreadsLocked()
}

func (c *messageCache) putContactLocked(id int64, name string) {
	name = strings.TrimSpace(name)
	if id > 0 && name != "" {
		c.contacts[id] = name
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
	if thread := c.threads[oldID]; thread != nil {
		delete(c.threads, oldID)
		thread.id = newID
		if existing := c.threads[newID]; existing == nil {
			c.threads[newID] = thread
		}
	}
	if messages := c.messagesByThread[oldID]; len(messages) > 0 {
		delete(c.messagesByThread, oldID)
		destination := c.messagesByThread[newID]
		if destination == nil {
			destination = make(map[string]*cachedMessage)
			c.messagesByThread[newID] = destination
		}
		for id, msg := range messages {
			msg.threadID = newID
			destination[id] = msg
			c.messageThreads[id] = newID
		}
	}
}

func (c *messageCache) putLightspeedMessageLocked(lightspeedID int64, id, offlineID string, senderID int64,
	text string, timestamp, primary, secondary int64, unsent bool) {
	threadID := c.mappedThreadIDLocked(lightspeedID)
	thread := c.threads[threadID]
	if thread == nil || thread.encrypted {
		return
	}
	if unsent {
		c.removeMessageLocked(threadID, id)
		return
	}
	c.putMessageLocked(threadID, id, offlineID, senderID, text, timestamp, primary, secondary, false, false, false)
}

func (c *messageCache) putEncryptedMessage(threadID, senderID int64, id, text string, timestamp int64) {
	if threadID == 0 || text == "" {
		return
	}
	if id == "" {
		digest := sha256.Sum256([]byte(fmt.Sprintf("%d\x00%d\x00%d\x00%s", threadID, senderID, timestamp, text)))
		id = fmt.Sprintf("encrypted-%x", digest)
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if thread := c.threads[threadID]; thread != nil && !thread.encrypted {
		return
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	fromMe := c.selfID != 0 && senderID == c.selfID
	if fromMe && c.rekeyLocalEncryptedLocked(threadID, id, text, timestamp) {
		return
	}
	c.putMessageLocked(threadID, id, "", senderID, text, timestamp, timestamp, 0, fromMe, false, true)
}

func (c *messageCache) rekeyLocalEncryptedLocked(threadID int64, id, text string, timestamp int64) bool {
	messages := c.messagesByThread[threadID]
	var candidate *cachedMessage
	for _, msg := range messages {
		if !msg.local || !msg.fromMe || msg.text != text {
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
	if candidate.id == id {
		candidate.local = false
		candidate.timestamp = timestamp
		candidate.primary = timestamp
		return true
	}
	if existing := messages[id]; existing != nil {
		c.removeMessageLocked(threadID, candidate.id)
		existing.local = false
		existing.fromMe = true
		return true
	}
	delete(messages, candidate.id)
	delete(c.messageThreads, candidate.id)
	if candidate.offlineID != "" {
		delete(c.offlineMessages, candidate.offlineID)
	}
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
	timestamp, primary, secondary int64, fromMe, local, allowUnknownThread bool) {
	if threadID == 0 || id == "" || text == "" {
		return
	}
	if thread := c.threads[threadID]; thread == nil && !allowUnknownThread {
		return
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	if primary == 0 {
		primary = timestamp
	}
	c.sequence++
	msg := &cachedMessage{
		id: id, offlineID: offlineID, threadID: threadID, senderID: senderID, text: text,
		timestamp: timestamp, primary: primary, secondary: secondary, sequence: c.sequence,
		fromMe: fromMe, local: local,
	}
	if c.messagesByThread[threadID] == nil {
		c.messagesByThread[threadID] = make(map[string]*cachedMessage)
	}
	if previous := c.messagesByThread[threadID][id]; previous != nil {
		msg.sequence = previous.sequence
		if msg.offlineID == "" {
			msg.offlineID = previous.offlineID
		}
		msg.local = previous.local || local
	}
	c.messagesByThread[threadID][id] = msg
	c.messageThreads[id] = threadID
	if offlineID != "" {
		c.offlineMessages[offlineID] = messageRef{threadID: threadID, id: id}
	}
	c.boundMessagesLocked(threadID)
}

func (c *messageCache) addOutgoing(threadID int64, id, offlineID, text string, timestamp int64, local bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	thread := c.threads[threadID]
	if thread == nil {
		return
	}
	c.putMessageLocked(threadID, id, offlineID, c.selfID, text, timestamp, timestamp, 0, true, local, false)
	if thread.snippet == "" || timestamp >= thread.activity {
		thread.snippet = text
		thread.snippetSender = c.selfID
		thread.activity = timestamp
	}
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
		c.removeMessageLocked(ref.threadID, ref.id)
		existing.offlineID = offlineID
		c.offlineMessages[offlineID] = messageRef{threadID: ref.threadID, id: newID}
		return
	}
	if old == nil {
		return
	}
	delete(messages, ref.id)
	delete(c.messageThreads, ref.id)
	old.id = newID
	old.local = false
	messages[newID] = old
	c.messageThreads[newID] = ref.threadID
	c.offlineMessages[offlineID] = messageRef{threadID: ref.threadID, id: newID}
}

func (c *messageCache) removeMessageLocked(threadID int64, id string) {
	messages := c.messagesByThread[threadID]
	msg := messages[id]
	if msg == nil {
		return
	}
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

func (c *messageCache) deleteThreadLocked(lightspeedID int64) {
	id := c.mappedThreadIDLocked(lightspeedID)
	delete(c.threads, id)
	delete(c.threads, lightspeedID)
	for _, threadID := range []int64{id, lightspeedID} {
		for messageID, msg := range c.messagesByThread[threadID] {
			delete(c.messageThreads, messageID)
			if msg.offlineID != "" {
				delete(c.offlineMessages, msg.offlineID)
			}
		}
		delete(c.messagesByThread, threadID)
	}
	delete(c.threadAliases, lightspeedID)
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
	ordered := c.sortedMessagesLocked(threadID)
	for i := 0; i < len(ordered)-maxCachedMessages; i++ {
		c.removeMessageLocked(threadID, ordered[i].id)
	}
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
	if senderID == 0 {
		return "Messenger"
	}
	return "User " + strconv.FormatInt(senderID, 10)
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
		if thread.threadType.IsOneToOne() {
			if c.contacts[thread.id] != "" {
				title = c.contacts[thread.id]
			} else if c.contacts[thread.lightspeedID] != "" {
				title = c.contacts[thread.lightspeedID]
			}
		}
		if title == "" {
			title = "Conversation " + strconv.FormatInt(thread.id, 10)
		}
		preview := thread.snippet
		if preview != "" && thread.snippetSender != 0 {
			preview = c.senderNameLocked(thread.snippetSender, false) + ": " + preview
		}
		items = append(items, conversation{
			ID: strconv.FormatInt(thread.id, 10), Title: title, Preview: preview,
		})
	}
	return items
}

func (c *messageCache) messages(id int64) []message {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ordered := c.sortedMessagesLocked(id)
	items := make([]message, 0, len(ordered))
	for _, msg := range ordered {
		items = append(items, message{Sender: c.senderNameLocked(msg.senderID, msg.fromMe), Text: msg.text})
	}
	return items
}

func (c *messageCache) currentTimestamp() int64 {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.now().UnixMilli()
}
