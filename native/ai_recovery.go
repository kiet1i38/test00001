package main

import (
	"context"
	"errors"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	// defaultAIReplyRecoveryInterval throttles the newest-history recheck of one
	// thread, so a poll every few seconds cannot turn into an archive fetch
	// every few seconds.
	defaultAIReplyRecoveryInterval = 4 * time.Second

	// defaultAIReplyRecoveryTimeout bounds one recheck, so a hung archive
	// request cannot hold the history lock or the thread's retry state.
	defaultAIReplyRecoveryTimeout = 15 * time.Second

	// aiReplyRecoveryMaxAttempts is the small retry budget per mention. Once it
	// is spent the helper stops rechecking for that mention until it is answered
	// or leaves the recovery window.
	aiReplyRecoveryMaxAttempts = 4

	// aiReplyRecoveryWindow is how old a mention may be and still be worth a
	// recheck. An older mention is treated as abandoned.
	aiReplyRecoveryWindow = 10 * time.Minute

	// metaAIResponsePrefix is what attributeAIResponseText puts in front of an
	// answer that arrived under somebody else's envelope.
	metaAIResponsePrefix = "Meta AI: "
)

// aiReplyRecoveryState is the per-thread retry state of the Meta AI reply
// recovery. attempts counts the rechecks already spent on each mention that
// still waits for an answer, so a mention keeps its budget when another mention
// becomes the newest pending one. The state only exists while a mention is
// unanswered: it is dropped as soon as the answers are cached, the mentions age
// out, or nothing is worth another read.
type aiReplyRecoveryState struct {
	attempts    map[string]int
	lastAttempt time.Time
	running     bool
}

// spent returns the rechecks this thread spent on the mentions it still tracks.
func (s *aiReplyRecoveryState) spent() int {
	total := 0
	for _, attempts := range s.attempts {
		total += attempts
	}
	return total
}

// hasBudget reports whether the mention may still be rechecked.
func (s *aiReplyRecoveryState) hasBudget(mentionID string) bool {
	return s.attempts[mentionID] < aiReplyRecoveryMaxAttempts
}

// anyBudget reports whether any pending mention is still worth a read, so an
// answered or exhausted newer mention cannot suppress an earlier one.
func (s *aiReplyRecoveryState) anyBudget(mentions []cachedMessage) bool {
	for _, mention := range mentions {
		if s.hasBudget(mention.id) {
			return true
		}
	}
	return false
}

// charge spends one recheck on every pending mention that still has budget: the
// single read that follows covers all of them.
func (s *aiReplyRecoveryState) charge(mentions []cachedMessage) {
	for _, mention := range mentions {
		if s.hasBudget(mention.id) {
			s.attempts[mention.id]++
		}
	}
}

// refund returns the rechecks of a read that never happened, and lets the next
// poll try again at once.
func (s *aiReplyRecoveryState) refund(mentions []cachedMessage) {
	for _, mention := range mentions {
		if s.attempts[mention.id] > 0 {
			s.attempts[mention.id]--
		}
	}
	s.lastAttempt = time.Time{}
}

func (a *app) aiReplyRecoveryThrottle() time.Duration {
	if a != nil && a.aiRecoveryInterval > 0 {
		return a.aiRecoveryInterval
	}
	return defaultAIReplyRecoveryInterval
}

func (a *app) aiReplyRecoveryRunTimeout() time.Duration {
	if a != nil && a.aiRecoveryTimeout > 0 {
		return a.aiRecoveryTimeout
	}
	return defaultAIReplyRecoveryTimeout
}

// noteCachedAIMention tracks unanswered @Meta AI mentions that are already
// cached when the thread opens. The open itself just read the newest page, so
// this only starts the throttle clock: the first recheck waits for a later poll
// instead of repeating the read the open just made.
func (a *app) noteCachedAIMention(thread threadSnapshot) {
	a.trackAIReplyRecovery(thread, false)
}

// maybeRecoverAIReply starts at most one bounded background recheck of the
// newest encrypted history page for a thread with a recent unanswered @Meta AI
// mention. It returns immediately, so the poll it is called from never waits
// for the archive.
func (a *app) maybeRecoverAIReply(thread threadSnapshot) {
	a.trackAIReplyRecovery(thread, true)
}

// trackAIReplyRecovery records the pending mentions, then schedules one recheck
// when the throttle, the retry budgets and the archive's availability allow it.
// One read serves every pending mention at once. A thread without a recent
// unanswered mention keeps no state at all, so an ordinary conversation never
// fetches, and a poll that cannot read the archive spends nothing, so its
// budgets stay whole.
func (a *app) trackAIReplyRecovery(thread threadSnapshot, allowFetch bool) {
	if a == nil || a.cache == nil || thread.id <= 0 || !thread.encrypted {
		return
	}
	mentions := a.aiReplyRecoveryMentions(thread.id)
	if len(mentions) == 0 {
		a.dropAIReplyRecovery(thread.id)
		return
	}
	if !a.aiReplyRecoveryReady() {
		// Unavailable transport or a known connection failure: no attempt is
		// spent, so the full budget is still there when the connection returns.
		return
	}

	now := time.Now()
	if !allowFetch {
		// The open just read the newest page. Starting the throttle clock keeps
		// the first recheck for a later poll instead of repeating that read.
		a.aiRecoveryMu.Lock()
		if state := a.aiRecoveryStateLocked(thread.id, mentions); !state.running {
			state.lastAttempt = now
		}
		a.aiRecoveryMu.Unlock()
		return
	}

	// Take the archive before spending an attempt: a catch-up pass or manual
	// paging owns this thread's history right now, so this poll does nothing and
	// the next one still has the whole budget.
	if a.catchupRunningFor(thread.id) {
		return
	}
	lock := a.historyLock(thread.id)
	if !lock.TryLock() {
		return
	}

	a.aiRecoveryMu.Lock()
	state := a.aiRecoveryStateLocked(thread.id, mentions)
	if state.running || !state.anyBudget(mentions) ||
		(!state.lastAttempt.IsZero() && now.Sub(state.lastAttempt) < a.aiReplyRecoveryThrottle()) {
		a.aiRecoveryMu.Unlock()
		lock.Unlock()
		return
	}
	state.running = true
	state.charge(mentions)
	state.lastAttempt = now
	a.aiRecoveryMu.Unlock()

	// The history lock is handed to the goroutine, which releases it.
	go a.recoverAIReply(thread, mentions, lock)
}

// aiRecoveryStateLocked returns the thread's retry state, creating it when the
// thread has none. Entries of answered or aged-out mentions are dropped here, so
// the budgets stay bounded by the mentions that are actually pending instead of
// growing one entry per mention ever seen. The caller holds aiRecoveryMu.
func (a *app) aiRecoveryStateLocked(threadID int64, mentions []cachedMessage) *aiReplyRecoveryState {
	if a.aiRecovery == nil {
		a.aiRecovery = make(map[int64]*aiReplyRecoveryState)
	}
	state := a.aiRecovery[threadID]
	if state == nil {
		state = &aiReplyRecoveryState{}
		a.aiRecovery[threadID] = state
	}
	if state.attempts == nil {
		state.attempts = make(map[string]int, len(mentions))
	}
	pruneAIReplyRecoveryAttemptsLocked(state, mentions)
	return state
}

// pruneAIReplyRecoveryAttemptsLocked drops the budgets of mentions that are no
// longer pending. The caller holds aiRecoveryMu.
func pruneAIReplyRecoveryAttemptsLocked(state *aiReplyRecoveryState, mentions []cachedMessage) {
	if state == nil || len(state.attempts) == 0 {
		return
	}
	pending := make(map[string]bool, len(mentions))
	for _, mention := range mentions {
		pending[mention.id] = true
	}
	for mentionID := range state.attempts {
		if !pending[mentionID] {
			delete(state.attempts, mentionID)
		}
	}
}

// recoverAIReply re-reads the newest archive page of one thread, on its own
// goroutine, once. The caller already holds the thread's history lock, so the
// read never runs beside manual paging.
func (a *app) recoverAIReply(thread threadSnapshot, mentions []cachedMessage, lock *sync.Mutex) {
	defer func() {
		// A panic while decoding an archive page must not take the helper down;
		// the next poll simply tries again.
		_ = recover()
		a.finishAIReplyRecovery(thread.id)
	}()
	defer lock.Unlock()

	ctx := a.ctx
	if ctx == nil {
		ctx = context.Background()
	}
	ctx, cancel := context.WithTimeout(ctx, a.aiReplyRecoveryRunTimeout())
	defer cancel()

	if a.catchupRunningFor(thread.id) {
		// A catch-up pass took the archive after this poll checked. Put the
		// attempts back: a skipped read must cost nothing.
		a.refundAIReplyRecovery(thread.id, mentions)
		return
	}

	_ = a.readNewestEncryptedHistoryPage(ctx, thread)
}

// refundAIReplyRecovery returns attempts that were not used on a read, so a
// skipped round cannot exhaust a mention's budget.
func (a *app) refundAIReplyRecovery(threadID int64, mentions []cachedMessage) {
	if a == nil {
		return
	}
	a.aiRecoveryMu.Lock()
	if state := a.aiRecovery[threadID]; state != nil {
		state.refund(mentions)
	}
	a.aiRecoveryMu.Unlock()
}

// finishAIReplyRecovery clears the running flag, then drops the retry state once
// every mention is answered or too old, so later polls stop rechecking history.
func (a *app) finishAIReplyRecovery(threadID int64) {
	if a == nil {
		return
	}
	a.aiRecoveryMu.Lock()
	if state := a.aiRecovery[threadID]; state != nil {
		state.running = false
	}
	a.aiRecoveryMu.Unlock()
	mentions := a.aiReplyRecoveryMentions(threadID)
	if len(mentions) == 0 {
		a.dropAIReplyRecovery(threadID)
		return
	}
	a.aiRecoveryMu.Lock()
	if state := a.aiRecovery[threadID]; state != nil {
		pruneAIReplyRecoveryAttemptsLocked(state, mentions)
	}
	a.aiRecoveryMu.Unlock()
}

// dropAIReplyRecovery forgets a thread's retry state. A state whose recheck is
// still running is left alone so the running flag cannot be lost.
func (a *app) dropAIReplyRecovery(threadID int64) {
	if a == nil {
		return
	}
	a.aiRecoveryMu.Lock()
	if state := a.aiRecovery[threadID]; state != nil && !state.running {
		delete(a.aiRecovery, threadID)
	}
	a.aiRecoveryMu.Unlock()
}

// aiReplyRecoveryReady reports whether the transport that serves encrypted
// history is available, so an unreachable data source does not spend attempts.
func (a *app) aiReplyRecoveryReady() bool {
	if a == nil {
		return false
	}
	a.mu.Lock()
	started := a.started
	connectionErr := a.connectionErr
	client, ok := a.encrypted.(*encryptedClient)
	a.mu.Unlock()
	return started && connectionErr == "" && ok && client != nil
}

// catchupRunningFor reports whether a background catch-up pass is walking this
// thread's archive pages.
func (a *app) catchupRunningFor(threadID int64) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.catchupRunning[threadID]
}

// readNewestEncryptedHistoryPage re-reads the newest archive page of an
// encrypted thread through the same authorized path the initial open uses. It
// resolves the device, the fetcher and the transport itself, so a missing
// enrollment or an unavailable transport simply loads nothing.
func (a *app) readNewestEncryptedHistoryPage(ctx context.Context, thread threadSnapshot) error {
	if ctx == nil {
		return errors.New("read newest encrypted history with nil context")
	}
	current, userID, ok := a.encryptedHistoryThread(thread)
	if !ok || userID <= 0 {
		return nil
	}
	loadDevice := a.historyDeviceLoader
	if loadDevice == nil {
		loadDevice = loadHistoryDevice
	}
	device, err := loadDevice(userID)
	if err != nil || device == nil || device.ID == "" {
		return nil
	}
	saveDevice := a.catchupDeviceSaver
	if saveDevice == nil {
		saveDevice = saveHistoryDevice
	}

	a.mu.Lock()
	client := a.client
	transport, ok := a.encrypted.(*encryptedClient)
	a.mu.Unlock()
	if !ok || transport == nil {
		return nil
	}
	var fetcher encryptedHistoryFetcher
	if a.historyFetcher != nil {
		fetcher = a.historyFetcher()
	} else if client != nil {
		fetcher = client.GetSecureHistoryClient()
	}
	if fetcher == nil {
		return nil
	}

	_, err = a.readHistoryPageInfo(
		ctx,
		current,
		fetcher,
		transport,
		device,
		time.Now().Add(time.Minute).UnixMilli(),
		saveDevice,
		true,
	)
	return err
}

// aiReplyRecoveryMentions returns every cached @Meta AI mention that still waits
// for an answer and is recent enough to be worth a recheck, oldest first. A
// pending mention keeps the thread eligible even when a newer mention was
// answered or its own budget is spent.
func (a *app) aiReplyRecoveryMentions(threadID int64) []cachedMessage {
	if a == nil || a.cache == nil || threadID <= 0 {
		return nil
	}
	a.cache.mu.RLock()
	pending := pendingAIMentions(a.cache.messagesByThread[threadID])
	a.cache.mu.RUnlock()
	if len(pending) == 0 {
		return nil
	}
	recent := make([]cachedMessage, 0, len(pending))
	for _, mention := range pending {
		if time.Since(time.UnixMilli(mention.timestamp)) <= aiReplyRecoveryWindow {
			recent = append(recent, mention)
		}
	}
	if len(recent) == 0 {
		return nil
	}
	return recent
}

// aiReplyRecoveryMention returns the newest cached @Meta AI mention that is
// still unanswered and recent enough to be worth a recheck.
func (a *app) aiReplyRecoveryMention(threadID int64) (cachedMessage, bool) {
	mentions := a.aiReplyRecoveryMentions(threadID)
	if len(mentions) == 0 {
		return cachedMessage{}, false
	}
	return mentions[len(mentions)-1], true
}

// aiReplyScanCapacity is the initial size of the per-poll mention and answer
// slices. Both grow with the messages they actually collect, never with the
// length of a long chat's cache, so a poll of a busy thread allocates about as
// much as a chat with a handful of messages.
const aiReplyScanCapacity = 8

// pendingAIMentions returns the cached mentions that no answer covers, oldest
// first, in one pass over the thread's messages.
//
// An answer that names a mention in its reply link covers that mention even when
// the archive's timestamps disagree with the cache, so a clock skew cannot hide
// a reply. A link that names anything else is still a link: the answer belongs to
// a message outside these mentions, so it covers no mention here and is never
// guessed onto one. Only an answer without any link is placed by time, and then
// it covers at most the nearest preceding mention that still waits for an
// answer. A single linked response therefore cannot swallow the other prompts of
// the chat, and a link to a removed or unrelated message cannot hide a reply.
func pendingAIMentions(messages map[string]*cachedMessage) []cachedMessage {
	capacity := len(messages)
	if capacity > aiReplyScanCapacity {
		capacity = aiReplyScanCapacity
	}
	mentions := make([]cachedMessage, 0, capacity)
	replies := make([]cachedMessage, 0, capacity)
	for _, msg := range messages {
		switch {
		case cachedAIMention(msg):
			mentions = append(mentions, *msg)
		case cachedAIReply(msg):
			replies = append(replies, *msg)
		}
	}
	if len(mentions) == 0 {
		return nil
	}
	mentions = sortedOldestFirst(mentions)
	replies = sortedOldestFirst(replies)

	answered := make(map[string]bool, len(mentions))
	for _, reply := range replies {
		if reply.replyTo != "" {
			// The answer names its prompt. When that target is no mention of this
			// chat, the answer belongs to something else: guessing a prompt for it
			// would hide the reply that is still missing.
			if target := aiReplyLinkedMention(mentions, reply); target != "" {
				answered[target] = true
			}
			continue
		}
		if target := aiReplyNearestMention(mentions, answered, reply); target != "" {
			answered[target] = true
		}
	}

	pending := make([]cachedMessage, 0, len(mentions))
	for _, mention := range mentions {
		if !answered[mention.id] {
			pending = append(pending, mention)
		}
	}
	if len(pending) == 0 {
		return nil
	}
	return pending
}

// newestUnansweredAIMention returns the newest human message that asks Meta AI
// for an answer, when no answer covers it. Equal timestamps are broken by
// insertion order and then by message ID, so the same message wins on every
// poll.
func newestUnansweredAIMention(messages map[string]*cachedMessage) (cachedMessage, bool) {
	pending := pendingAIMentions(messages)
	if len(pending) == 0 {
		return cachedMessage{}, false
	}
	return pending[len(pending)-1], true
}

// sortedOldestFirst orders mentions and answers by timestamp, then insertion
// order, then message ID. Every key is stable, unlike map iteration order.
func sortedOldestFirst(messages []cachedMessage) []cachedMessage {
	if len(messages) < 2 {
		return messages
	}
	sort.Slice(messages, func(i, j int) bool {
		return aiMentionNewer(messages[j], messages[i])
	})
	return messages
}

// aiReplyLinkedMention returns the ID of the mention an answer names in its reply
// link, when that target is one of the cached mentions. The link decides on its
// own: the archive's timestamps may disagree with the cache and the answer still
// belongs to the mention it names. A target that is no mention of this chat
// returns nothing, and the caller must not guess a mention for it.
func aiReplyLinkedMention(mentions []cachedMessage, reply cachedMessage) string {
	if reply.replyTo == "" {
		return ""
	}
	for _, mention := range mentions {
		if mention.id == reply.replyTo {
			return mention.id
		}
	}
	return ""
}

// aiReplyNearestMention returns the ID of the mention an answer without a usable
// link covers: the nearest preceding mention that still waits for an answer. One
// answer covers at most that single mention.
func aiReplyNearestMention(mentions []cachedMessage, answered map[string]bool, reply cachedMessage) string {
	for i := len(mentions) - 1; i >= 0; i-- {
		mention := mentions[i]
		if mention.timestamp > reply.timestamp || answered[mention.id] {
			continue
		}
		return mention.id
	}
	return ""
}

// aiMentionNewer reports whether a is the newer of two mentions. Archive pages
// give messages the same millisecond often, so insertion order and then the
// message ID decide; both are stable, unlike map iteration order.
func aiMentionNewer(a, b cachedMessage) bool {
	if a.timestamp != b.timestamp {
		return a.timestamp > b.timestamp
	}
	if a.sequence != b.sequence {
		return a.sequence > b.sequence
	}
	return a.id > b.id
}

// cachedAIMention reports whether a cached message is a human message that
// mentions Meta AI. Any participant counts; the account itself and an answer
// that merely quotes a mention do not.
func cachedAIMention(msg *cachedMessage) bool {
	if msg == nil || msg.unsent || msg.senderID <= 0 || msg.senderID == metaAIMessengerID {
		return false
	}
	if cachedAIReply(msg) {
		return false
	}
	return mentionsMetaAI(msg.text)
}

// cachedAIReply reports whether a cached message is a Meta AI answer. The
// attribution prefix covers an answer that arrived under somebody else's
// envelope; Meta AI's own account ID covers the rest.
func cachedAIReply(msg *cachedMessage) bool {
	if msg == nil || msg.unsent {
		return false
	}
	return msg.senderID == metaAIMessengerID ||
		msg.text == metaAIReplyFallbackLabel ||
		strings.HasPrefix(msg.text, metaAIResponsePrefix)
}

// mentionsMetaAI reports whether a text asks Meta AI for an answer.
func mentionsMetaAI(text string) bool {
	if !strings.Contains(text, "@") {
		return false
	}
	lower := strings.ToLower(text)
	return strings.Contains(lower, "@meta ai") || strings.Contains(lower, "@metaai")
}
