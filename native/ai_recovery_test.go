package main

import (
	"context"
	"strconv"
	"sync/atomic"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

const (
	aiRecoveryTestThreadID  = int64(4321)
	aiRecoveryTestSelfID    = int64(999)
	aiRecoveryTestPersonID  = int64(67890)
	aiRecoveryTestMentionID = "mid.$mention"
	aiRecoveryTestReplyID   = "mid.$reply"
	aiRecoveryTestUnrelated = "Anyway, see you tomorrow."
	aiRecoveryTestMention   = "@Meta AI tell me a joke"
	aiRecoveryTestReply     = "A scarecrow won an award because he was outstanding in his field."

	aiRecoveryTestSecondMentionID = "mid.$mention2"
	aiRecoveryTestSecondMention   = "@Meta AI and what about the second question"
	aiRecoveryTestSecondReplyID   = "mid.$reply2"
	aiRecoveryTestSecondReply     = "The second answer."
	aiRecoveryTestThirdMentionID  = "mid.$mention3"
	aiRecoveryTestThirdMention    = "@Meta AI and what about the third question"
	aiRecoveryTestThirdReplyID    = "mid.$reply3"
	aiRecoveryTestThirdReply      = "The third answer."
)

// aiRecoveryTestPrompt is one message of a chat that holds several prompts. A
// prompt asks Meta AI for an answer; an answer carries the ID of the prompt it
// answers in replyTo when the archive links it.
type aiRecoveryTestPrompt struct {
	id        string
	text      string
	senderID  int64
	timestamp int64
	replyTo   string
}

// aiRecoveryTestChatPage builds the newest archive page with the prompts first
// and the answers after them, so several prompts can share one response.
func aiRecoveryTestChatPage(t *testing.T, prompts, answers []aiRecoveryTestPrompt) *securehistory.MessageRange {
	t.Helper()
	if len(prompts) == 0 {
		t.Fatal("a chat page needs at least one prompt")
	}
	messages := make([]*securehistory.DecryptedProtobuf, 0, len(prompts)+len(answers))
	for _, prompt := range prompts {
		messages = append(messages, historyTestDecrypted(t, newEncryptedTextMessage(prompt.text, ""), prompt.id,
			strconv.FormatInt(prompt.senderID, 10), prompt.timestamp))
	}
	for _, answer := range answers {
		decrypted := historyTestDecrypted(t, newEncryptedTextMessage(answer.text, ""), answer.id,
			strconv.FormatInt(answer.senderID, 10), answer.timestamp)
		if answer.replyTo != "" {
			historyTestSetQuotedTarget(t, decrypted, answer.replyTo)
		}
		messages = append(messages, decrypted)
	}
	return catchupTestPage(t, prompts[0].timestamp, false, messages...)
}

// aiRecoveryTestPage builds the newest archive page: the mention the other
// person sent, and the AI answer once replyTime is set.
func aiRecoveryTestPage(t *testing.T, mentionTime, replyTime int64) *securehistory.MessageRange {
	t.Helper()
	messages := []*securehistory.DecryptedProtobuf{
		historyTestDecrypted(t, newEncryptedTextMessage(aiRecoveryTestMention, ""), aiRecoveryTestMentionID,
			strconv.FormatInt(aiRecoveryTestPersonID, 10), mentionTime),
	}
	if replyTime > 0 {
		messages = append(messages, historyTestDecrypted(t, newEncryptedTextMessage(aiRecoveryTestReply, ""),
			aiRecoveryTestReplyID, strconv.FormatInt(metaAIMessengerID, 10), replyTime))
	}
	return catchupTestPage(t, mentionTime, false, messages...)
}

// aiRecoveryTestIncomingPage builds the reported case: the other person mentions
// Meta AI, one of their regular texts follows, and the answer is added once
// replyTime is set.
func aiRecoveryTestIncomingPage(t *testing.T, mentionTime, unrelatedTime, replyTime int64) *securehistory.MessageRange {
	t.Helper()
	messages := []*securehistory.DecryptedProtobuf{
		historyTestDecrypted(t, newEncryptedTextMessage(aiRecoveryTestMention, ""), aiRecoveryTestMentionID,
			strconv.FormatInt(aiRecoveryTestPersonID, 10), mentionTime),
		historyTestDecrypted(t, newEncryptedTextMessage(aiRecoveryTestUnrelated, ""), "mid.$unrelated",
			strconv.FormatInt(aiRecoveryTestPersonID, 10), unrelatedTime),
	}
	if replyTime > 0 {
		messages = append(messages, historyTestDecrypted(t, newEncryptedTextMessage(aiRecoveryTestReply, ""),
			aiRecoveryTestReplyID, strconv.FormatInt(metaAIMessengerID, 10), replyTime))
	}
	return catchupTestPage(t, mentionTime, false, messages...)
}

// aiRecoveryTestApp returns an app whose encrypted transport, device and archive
// are fakes, so no network and no device file is touched. The catch-up marker is
// current, so a catch-up pass adds no archive reads of its own.
func aiRecoveryTestApp(t *testing.T, fetcher encryptedHistoryFetcher) *app {
	t.Helper()
	a, _ := catchupTestApp(t, aiRecoveryTestThreadID, fetcher)
	a.cache.setCatchupMarker(aiRecoveryTestThreadID, catchupMarker{version: catchupSchemaVersion})
	return a
}

// aiRecoveryTestStaticFetcher serves one fixed page and counts the calls.
func aiRecoveryTestStaticFetcher(page *securehistory.MessageRange) *catchupTestFetcher {
	fetcher := &catchupTestFetcher{}
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		return page, nil
	})
	return fetcher
}

func aiRecoveryTestPoll(t *testing.T, a *app) []message {
	t.Helper()
	// On Windows, time.Now() tick resolution (~0.5-15ms) makes two back-to-back
	// calls return delta == 0, which trips the 1ns test interval. Backdate
	// lastAttempt when the test explicitly disabled throttling via 1ns.
	if a.aiRecoveryInterval == time.Nanosecond {
		a.aiRecoveryMu.Lock()
		if state := a.aiRecovery[aiRecoveryTestThreadID]; state != nil && !state.lastAttempt.IsZero() {
			state.lastAttempt = state.lastAttempt.Add(-time.Second)
		}
		a.aiRecoveryMu.Unlock()
	}
	items, err := a.messagesUndecorated(context.Background(), aiRecoveryTestThreadID)
	if err != nil {
		t.Fatalf("messages poll failed: %v", err)
	}
	return items
}

// aiRecoveryTestWaitIdle waits for the background recheck of the thread to end.
func aiRecoveryTestWaitIdle(t *testing.T, a *app) {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for {
		a.aiRecoveryMu.Lock()
		state := a.aiRecovery[aiRecoveryTestThreadID]
		running := state != nil && state.running
		a.aiRecoveryMu.Unlock()
		if !running {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("the Meta AI reply recheck did not finish within the test deadline")
		}
		time.Sleep(time.Millisecond)
	}
}

func aiRecoveryTestState(a *app) *aiReplyRecoveryState {
	a.aiRecoveryMu.Lock()
	defer a.aiRecoveryMu.Unlock()
	state := a.aiRecovery[aiRecoveryTestThreadID]
	if state == nil {
		return nil
	}
	copied := *state
	return &copied
}

// aiRecoveryTestSetAttempts replaces the thread's spent budgets, so a test can
// start from a mention whose retries are already used up.
func aiRecoveryTestSetAttempts(a *app, attempts map[string]int) {
	a.aiRecoveryMu.Lock()
	defer a.aiRecoveryMu.Unlock()
	state := a.aiRecovery[aiRecoveryTestThreadID]
	if state == nil {
		state = &aiReplyRecoveryState{}
		a.aiRecovery[aiRecoveryTestThreadID] = state
	}
	state.attempts = make(map[string]int, len(attempts))
	for mentionID, spent := range attempts {
		state.attempts[mentionID] = spent
	}
	state.lastAttempt = time.Time{}
}

// aiRecoveryTestPendingIDs returns the IDs of the pending mentions, oldest first.
func aiRecoveryTestPendingIDs(a *app) []string {
	pending := a.aiReplyRecoveryMentions(aiRecoveryTestThreadID)
	ids := make([]string, 0, len(pending))
	for _, mention := range pending {
		ids = append(ids, mention.id)
	}
	return ids
}

// TestAIRecoveryRechecksNewestHistoryOnLaterPoll covers the reported case: the
// live socket delivered the other person's mention and their next text, but
// never the answer. The first open reads the newest page once, and a later poll
// re-reads it, which recovers the answer that only exists in the archive.
func TestAIRecoveryRechecksNewestHistoryOnLaterPoll(t *testing.T) {
	now := time.Now().UnixMilli()
	withoutReply := aiRecoveryTestPage(t, now-2000, 0)
	withReply := aiRecoveryTestPage(t, now-2000, now-1000)
	var replyArchived atomic.Bool
	fetcher := &catchupTestFetcher{}
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		if replyArchived.Load() {
			return withReply, nil
		}
		return withoutReply, nil
	})
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	items := aiRecoveryTestPoll(t, a)
	if len(items) != 1 || items[0].Text != aiRecoveryTestMention {
		t.Fatalf("unexpected messages after the open: %#v", items)
	}
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads after the open = %d, want 1", got)
	}
	if _, ok := a.aiReplyRecoveryMention(aiRecoveryTestThreadID); !ok {
		t.Fatal("the unanswered mention was not tracked after the open")
	}

	replyArchived.Store(true)
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)

	reply, ok := historyTestCachedMessage(a, aiRecoveryTestThreadID, aiRecoveryTestReplyID)
	if !ok {
		t.Fatal("the AI reply was not recovered from the newest archive page")
	}
	if reply.text != aiRecoveryTestReply {
		t.Fatalf("recovered reply text = %q, want %q", reply.text, aiRecoveryTestReply)
	}
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads = %d, want 2 (open plus one recheck)", got)
	}

	// Answered: later polls read nothing more and keep no retry state.
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads after the reply = %d, want 2", got)
	}
	if state := aiRecoveryTestState(a); state != nil {
		t.Fatalf("retry state survived the answer: %#v", state)
	}
}

// TestAIRecoveryThrottlesAndStopsAtBudget verifies the recheck is throttled and
// then gives up: a poll every few seconds never becomes a fetch every few
// seconds, and the retry budget is small.
func TestAIRecoveryThrottlesAndStopsAtBudget(t *testing.T) {
	now := time.Now().UnixMilli()
	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestPage(t, now-2000, 0))
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Hour

	aiRecoveryTestPoll(t, a)
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads inside the throttle window = %d, want 1", got)
	}

	a.aiRecoveryInterval = time.Nanosecond
	for poll := 0; poll < aiReplyRecoveryMaxAttempts+3; poll++ {
		aiRecoveryTestPoll(t, a)
		aiRecoveryTestWaitIdle(t, a)
	}
	if got := fetcher.callCount(); got != 1+aiReplyRecoveryMaxAttempts {
		t.Fatalf("archive reads = %d, want %d (open plus the retry budget)",
			got, 1+aiReplyRecoveryMaxAttempts)
	}
	state := aiRecoveryTestState(a)
	if state == nil || state.spent() < aiReplyRecoveryMaxAttempts {
		t.Fatalf("retry budget was not spent: %#v", state)
	}
}

// TestAIRecoveryWaitsForOtherHistoryOperations verifies the recheck never runs
// beside manual paging or a catch-up pass on the same thread, and that a skipped
// round spends no attempt.
func TestAIRecoveryWaitsForOtherHistoryOperations(t *testing.T) {
	now := time.Now().UnixMilli()
	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestPage(t, now-2000, 0))
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	aiRecoveryTestPoll(t, a)

	lock := a.historyLock(aiRecoveryTestThreadID)
	lock.Lock()
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads while manual paging held the history lock = %d, want 1", got)
	}
	if state := aiRecoveryTestState(a); state != nil && state.spent() != 0 {
		t.Fatalf("a skipped lock spent %d attempts", state.spent())
	}
	lock.Unlock()

	a.mu.Lock()
	if a.catchupRunning == nil {
		a.catchupRunning = make(map[int64]bool)
	}
	a.catchupRunning[aiRecoveryTestThreadID] = true
	a.mu.Unlock()
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads during catch-up = %d, want 1", got)
	}
	if state := aiRecoveryTestState(a); state != nil && state.spent() != 0 {
		t.Fatalf("a skipped catch-up spent %d attempts", state.spent())
	}

	a.mu.Lock()
	delete(a.catchupRunning, aiRecoveryTestThreadID)
	a.mu.Unlock()
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads once the history was free = %d, want 2", got)
	}
	if state := aiRecoveryTestState(a); state == nil || state.spent() != 1 {
		t.Fatalf("attempts after the first real read = %#v, want 1", state)
	}
}

// TestAIRecoveryHandlesCachedMentionOnFirstOpen covers a mention that is already
// cached when the thread opens, for instance one delivered live while the
// archive had not stored the answer yet.
func TestAIRecoveryHandlesCachedMentionOnFirstOpen(t *testing.T) {
	now := time.Now().UnixMilli()
	withoutReply := aiRecoveryTestPage(t, now-2000, 0)
	withReply := aiRecoveryTestPage(t, now-2000, now-1000)
	var replyArchived atomic.Bool
	fetcher := &catchupTestFetcher{}
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		if replyArchived.Load() {
			return withReply, nil
		}
		return withoutReply, nil
	})
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, aiRecoveryTestPersonID, aiRecoveryTestMentionID, aiRecoveryTestMention, now-2000)

	aiRecoveryTestPoll(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads after the open = %d, want 1 (the open must not re-read its own page)", got)
	}
	if _, ok := historyTestCachedMessage(a, aiRecoveryTestThreadID, aiRecoveryTestReplyID); ok {
		t.Fatal("the reply arrived before the recheck")
	}

	replyArchived.Store(true)
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if _, ok := historyTestCachedMessage(a, aiRecoveryTestThreadID, aiRecoveryTestReplyID); !ok {
		t.Fatal("the cached mention was not recovered from the newest archive page")
	}
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads = %d, want 2", got)
	}
}

// TestAIRecoverySpendsNoAttemptWhenUnavailable verifies a known connection
// failure stops the recheck without spending the budget, and a missing
// enrollment loads no archive page.
func TestAIRecoverySpendsNoAttemptWhenUnavailable(t *testing.T) {
	now := time.Now().UnixMilli()
	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestPage(t, now-2000, 0))
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, aiRecoveryTestPersonID, aiRecoveryTestMentionID, aiRecoveryTestMention, now-2000)

	// The open reads the newest page once, which caches the mention.
	aiRecoveryTestPoll(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads after the open = %d, want 1", got)
	}

	a.mu.Lock()
	a.connectionErr = "Messenger connection failed"
	a.mu.Unlock()
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads while the connection is down = %d, want 1", got)
	}
	if state := aiRecoveryTestState(a); state != nil && state.spent() != 0 {
		t.Fatalf("a failed connection spent %d attempts", state.spent())
	}

	// Enrollment missing: the recheck runs but finds nothing to read.
	a.mu.Lock()
	a.connectionErr = ""
	a.mu.Unlock()
	a.historyDeviceLoader = func(int64) (*securehistory.Device, error) { return nil, nil }
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads without a history enrollment = %d, want 1", got)
	}

	a.historyDeviceLoader = func(int64) (*securehistory.Device, error) {
		return &securehistory.Device{ID: "catchup-test-device"}, nil
	}
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads once the enrollment returned = %d, want 2", got)
	}
}

// TestAIRecoveryRequiresAvailableTransport covers the typed-nil transport and a
// stopped helper, so no attempt is scheduled for a source that cannot answer.
func TestAIRecoveryRequiresAvailableTransport(t *testing.T) {
	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestPage(t, time.Now().UnixMilli(), 0))
	a := aiRecoveryTestApp(t, fetcher)

	a.mu.Lock()
	a.encrypted = (*encryptedClient)(nil)
	a.mu.Unlock()
	if a.aiReplyRecoveryReady() {
		t.Fatal("a typed-nil encrypted transport was treated as available")
	}

	a.mu.Lock()
	a.encrypted = &encryptedClient{}
	a.connectionErr = "offline"
	a.mu.Unlock()
	if a.aiReplyRecoveryReady() {
		t.Fatal("a known connection failure was treated as available")
	}

	a.mu.Lock()
	a.connectionErr = ""
	a.started = false
	a.mu.Unlock()
	if a.aiReplyRecoveryReady() {
		t.Fatal("a stopped helper was treated as available")
	}

	a.mu.Lock()
	a.started = true
	a.mu.Unlock()
	if !a.aiReplyRecoveryReady() {
		t.Fatal("a started helper with an encrypted transport was reported unavailable")
	}
}

// TestAIRecoveryNeverTouchesOrdinaryChat verifies no ordinary conversation gains
// an archive read or retry state from the recovery.
func TestAIRecoveryNeverTouchesOrdinaryChat(t *testing.T) {
	a, thread := historyTestApp(t, aiRecoveryTestThreadID, table.ONE_TO_ONE)
	if thread.encrypted {
		t.Fatal("the fixture thread is not an ordinary conversation")
	}
	a.cache.addOutgoing(aiRecoveryTestThreadID, aiRecoveryTestMentionID, "", aiRecoveryTestMention,
		time.Now().UnixMilli(), false)
	a.mu.Lock()
	a.started = true
	a.lightspeed = &routerTestLightspeed{}
	a.mu.Unlock()
	// The open already happened, so the poll takes the later-poll path.
	a.claimHistoryOpen(aiRecoveryTestThreadID)

	items := aiRecoveryTestPoll(t, a)
	if len(items) != 1 || items[0].Text != aiRecoveryTestMention {
		t.Fatalf("unexpected ordinary chat messages: %#v", items)
	}
	if state := aiRecoveryTestState(a); state != nil {
		t.Fatalf("an ordinary chat gained retry state: %#v", state)
	}
	if a.lightspeed.(*routerTestLightspeed).tasks != nil {
		t.Fatal("an ordinary chat gained a history task")
	}
}

// TestAIRecoveryDetection covers the mention and answer detection the recovery
// depends on.
func TestAIRecoveryDetection(t *testing.T) {
	for _, text := range []string{
		"@Meta AI tell me a joke",
		"@meta ai lower case",
		"@MetaAI without a space",
		"hey @Meta AI, summarize this",
	} {
		if !mentionsMetaAI(text) {
			t.Fatalf("%q was not detected as a Meta AI mention", text)
		}
	}
	for _, text := range []string{"", "plain text", "@someone else", "meta ai without at"} {
		if mentionsMetaAI(text) {
			t.Fatalf("%q was detected as a Meta AI mention", text)
		}
	}

	mention := cachedMessage{id: aiRecoveryTestMentionID, senderID: aiRecoveryTestPersonID,
		text: aiRecoveryTestMention, timestamp: 2000}
	for _, test := range []struct {
		name     string
		messages []cachedMessage
		wantOK   bool
	}{
		{
			name:     "incoming mention counts",
			messages: []cachedMessage{mention},
			wantOK:   true,
		},
		{
			name: "an own mention counts too",
			messages: []cachedMessage{{id: aiRecoveryTestMentionID, senderID: aiRecoveryTestSelfID,
				text: aiRecoveryTestMention, timestamp: 2000}},
			wantOK: true,
		},
		{
			name: "an incoming mention followed by unrelated text stays unanswered",
			messages: []cachedMessage{mention, {id: "mid.$unrelated", senderID: aiRecoveryTestPersonID,
				text: aiRecoveryTestUnrelated, timestamp: 2500}},
			wantOK: true,
		},
		{
			name: "answered by Meta AI account",
			messages: []cachedMessage{mention, {id: aiRecoveryTestReplyID, senderID: metaAIMessengerID,
				text: aiRecoveryTestReply, timestamp: 3000}},
		},
		{
			name: "answered under another envelope",
			messages: []cachedMessage{mention, {id: aiRecoveryTestReplyID, senderID: aiRecoveryTestPersonID,
				text: metaAIResponsePrefix + aiRecoveryTestReply, timestamp: 3000}},
		},
		{
			name: "answered by the fallback label",
			messages: []cachedMessage{mention, {id: aiRecoveryTestReplyID, senderID: aiRecoveryTestPersonID,
				text: metaAIReplyFallbackLabel, timestamp: 3000}},
		},
		{
			name: "answer before the mention does not count",
			messages: []cachedMessage{
				{id: aiRecoveryTestReplyID, senderID: metaAIMessengerID, text: aiRecoveryTestReply, timestamp: 1000},
				mention,
			},
			wantOK: true,
		},
		{
			name: "a bot message that quotes the mention does not count",
			messages: []cachedMessage{{id: aiRecoveryTestMentionID, senderID: metaAIMessengerID,
				text: aiRecoveryTestMention, timestamp: 2000}},
		},
		{
			name: "an answer that repeats the mention does not count",
			messages: []cachedMessage{{id: aiRecoveryTestMentionID, senderID: aiRecoveryTestPersonID,
				text: metaAIResponsePrefix + aiRecoveryTestMention, timestamp: 2000}},
		},
		{
			name: "unsent mention does not count",
			messages: []cachedMessage{{id: aiRecoveryTestMentionID, senderID: aiRecoveryTestPersonID,
				text: aiRecoveryTestMention, timestamp: 2000, unsent: true}},
		},
	} {
		messages := make(map[string]*cachedMessage, len(test.messages))
		for i := range test.messages {
			messages[test.messages[i].id] = &test.messages[i]
		}
		got, ok := newestUnansweredAIMention(messages)
		if ok != test.wantOK {
			t.Fatalf("%s: unanswered = %v, want %v", test.name, ok, test.wantOK)
		}
		if ok && got.id != aiRecoveryTestMentionID {
			t.Fatalf("%s: mention id = %q, want %q", test.name, got.id, aiRecoveryTestMentionID)
		}
	}
}

// TestAIRecoveryIgnoresOldMention verifies a mention outside the recovery window
// is not worth an archive read.
func TestAIRecoveryIgnoresOldMention(t *testing.T) {
	a := aiRecoveryTestApp(t, aiRecoveryTestStaticFetcher(aiRecoveryTestPage(t, 1000, 0)))
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, aiRecoveryTestPersonID, aiRecoveryTestMentionID, aiRecoveryTestMention, 1000)

	if _, ok := a.aiReplyRecoveryMention(aiRecoveryTestThreadID); ok {
		t.Fatal("a mention older than the recovery window was treated as recent")
	}

	recent := time.Now().Add(-time.Minute).UnixMilli()
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, aiRecoveryTestPersonID, "mid.$recent", aiRecoveryTestMention, recent)
	mention, ok := a.aiReplyRecoveryMention(aiRecoveryTestThreadID)
	if !ok || mention.id != "mid.$recent" {
		t.Fatalf("recent mention = %#v, ok = %v", mention, ok)
	}
}

// TestAIRecoveryUsesOneReadPerThread keeps the recheck from stacking: while one
// recheck runs, a poll does not start a second one.
func TestAIRecoveryUsesOneReadPerThread(t *testing.T) {
	now := time.Now().UnixMilli()
	page := aiRecoveryTestPage(t, now-2000, 0)
	entered := make(chan struct{}, 4)
	release := make(chan struct{})
	var reads atomic.Int32
	fetcher := &catchupTestFetcher{}
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		if reads.Add(1) > 1 {
			// Every read after the open waits until the test lets it finish.
			entered <- struct{}{}
			<-release
		}
		return page, nil
	})
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	aiRecoveryTestPoll(t, a)
	aiRecoveryTestPoll(t, a)
	select {
	case <-entered:
	case <-time.After(15 * time.Second):
		t.Fatal("the recheck never reached the archive")
	}

	aiRecoveryTestPoll(t, a)
	close(release)
	aiRecoveryTestWaitIdle(t, a)

	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads = %d, want 2 (open plus one running recheck)", got)
	}
}

// TestAIRecoveryIncomingMentionFollowedByUnrelatedText is the reported case end
// to end: the other person mentions Meta AI, one of their regular texts follows,
// and the answer the archive holds never reached the live socket.
func TestAIRecoveryIncomingMentionFollowedByUnrelatedText(t *testing.T) {
	now := time.Now().UnixMilli()
	withoutReply := aiRecoveryTestIncomingPage(t, now-3000, now-2000, 0)
	withReply := aiRecoveryTestIncomingPage(t, now-3000, now-2000, now-1000)
	var replyArchived atomic.Bool
	fetcher := &catchupTestFetcher{}
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		if replyArchived.Load() {
			return withReply, nil
		}
		return withoutReply, nil
	})
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	items := aiRecoveryTestPoll(t, a)
	if len(items) != 2 || items[0].Text != aiRecoveryTestMention || items[1].Text != aiRecoveryTestUnrelated {
		t.Fatalf("unexpected messages after the open: %#v", items)
	}
	if items[0].FromMe || items[1].FromMe {
		t.Fatal("the fixture mention is not incoming")
	}
	mention, ok := a.aiReplyRecoveryMention(aiRecoveryTestThreadID)
	if !ok {
		t.Fatal("the incoming mention was not tracked after the open")
	}
	if mention.id != aiRecoveryTestMentionID || mention.senderID != aiRecoveryTestPersonID {
		t.Fatalf("tracked mention = %#v, want the incoming mention", mention)
	}
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads after the open = %d, want 1", got)
	}

	replyArchived.Store(true)
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)

	reply, ok := historyTestCachedMessage(a, aiRecoveryTestThreadID, aiRecoveryTestReplyID)
	if !ok {
		t.Fatal("the answer to the incoming mention was not recovered from the archive")
	}
	if reply.text != aiRecoveryTestReply || reply.senderID != metaAIMessengerID {
		t.Fatalf("recovered answer = %#v, want the Meta AI reply", reply)
	}
	// Dedupe: re-reading the same newest page must not duplicate the mention or
	// the text that followed it.
	if got := len(a.cache.messages(aiRecoveryTestThreadID)); got != 3 {
		t.Fatalf("cached messages after the recovery = %d, want 3", got)
	}
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads = %d, want 2 (open plus one recheck)", got)
	}

	// Answered: later polls read nothing more.
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads after the answer = %d, want 2", got)
	}
	if state := aiRecoveryTestState(a); state != nil {
		t.Fatalf("retry state survived the answer: %#v", state)
	}
}

// TestAIRecoveryStableMentionTieBreak verifies two mentions with the same
// timestamp always resolve to the same message. The retry budget is keyed by that
// message ID, so an unstable choice would reset it on every poll.
func TestAIRecoveryStableMentionTieBreak(t *testing.T) {
	equalTime := func(id string, sequence uint64) cachedMessage {
		return cachedMessage{id: id, senderID: aiRecoveryTestPersonID,
			text: aiRecoveryTestMention, timestamp: 2000, sequence: sequence}
	}
	earlier := equalTime("mid.$a", 7)
	later := equalTime("mid.$b", 8)
	messages := map[string]*cachedMessage{"mid.$a": &earlier, "mid.$b": &later}

	want, ok := newestUnansweredAIMention(messages)
	if !ok || want.id != "mid.$b" {
		t.Fatalf("tie-break picked %#v, want the later insertion", want)
	}
	for poll := 0; poll < 50; poll++ {
		got, ok := newestUnansweredAIMention(messages)
		if !ok || got.id != want.id {
			t.Fatalf("poll %d picked %#v, want %q on every evaluation", poll, got, want.id)
		}
	}

	// Same insertion order, so the message ID decides, again stably.
	withoutOrder := map[string]*cachedMessage{
		"mid.$a": {id: "mid.$a", senderID: aiRecoveryTestPersonID, text: aiRecoveryTestMention, timestamp: 2000},
		"mid.$b": {id: "mid.$b", senderID: aiRecoveryTestPersonID, text: aiRecoveryTestMention, timestamp: 2000},
	}
	for poll := 0; poll < 50; poll++ {
		got, ok := newestUnansweredAIMention(withoutOrder)
		if !ok || got.id != "mid.$b" {
			t.Fatalf("poll %d picked %#v, want the higher message ID", poll, got)
		}
	}
}

// TestAIRecoveryLinkedResponseLeavesOtherPromptsPending is the reported case: a
// chat holds several prompts and the archive holds one response, linked to the
// first prompt. The linked response answers its own prompt only, so the recovery
// keeps rechecking for the others instead of treating them as answered.
func TestAIRecoveryLinkedResponseLeavesOtherPromptsPending(t *testing.T) {
	now := time.Now().UnixMilli()
	prompts := []aiRecoveryTestPrompt{
		{id: aiRecoveryTestMentionID, text: aiRecoveryTestMention, senderID: aiRecoveryTestPersonID, timestamp: now - 5000},
		{id: aiRecoveryTestSecondMentionID, text: aiRecoveryTestSecondMention, senderID: aiRecoveryTestSelfID, timestamp: now - 4000},
		{id: aiRecoveryTestThirdMentionID, text: aiRecoveryTestThirdMention, senderID: aiRecoveryTestPersonID, timestamp: now - 3000},
	}
	firstReply := aiRecoveryTestPrompt{id: aiRecoveryTestReplyID, text: aiRecoveryTestReply,
		senderID: metaAIMessengerID, timestamp: now - 2000, replyTo: aiRecoveryTestMentionID}
	secondReply := aiRecoveryTestPrompt{id: aiRecoveryTestSecondReplyID, text: aiRecoveryTestSecondReply,
		senderID: metaAIMessengerID, timestamp: now - 1500, replyTo: aiRecoveryTestSecondMentionID}
	thirdReply := aiRecoveryTestPrompt{id: aiRecoveryTestThirdReplyID, text: aiRecoveryTestThirdReply,
		senderID: metaAIMessengerID, timestamp: now - 1000, replyTo: aiRecoveryTestThirdMentionID}

	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestChatPage(t, prompts, []aiRecoveryTestPrompt{firstReply}))
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	items := aiRecoveryTestPoll(t, a)
	if len(items) != 4 {
		t.Fatalf("messages after the open = %d, want the three prompts and the one response", len(items))
	}
	if !items[1].FromMe {
		t.Fatal("the second prompt is not an outgoing prompt")
	}
	reply, ok := historyTestCachedMessage(a, aiRecoveryTestThreadID, aiRecoveryTestReplyID)
	if !ok || reply.replyTo != aiRecoveryTestMentionID {
		t.Fatalf("the linked response kept replyTo %q, want %q", reply.replyTo, aiRecoveryTestMentionID)
	}
	aiRecoveryTestWaitIdle(t, a)
	if got := aiRecoveryTestPendingIDs(a); len(got) != 2 ||
		got[0] != aiRecoveryTestSecondMentionID || got[1] != aiRecoveryTestThirdMentionID {
		t.Fatalf("pending mentions = %#v, want the two prompts the linked response does not answer", got)
	}
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads after the open = %d, want 1", got)
	}
	// The answered prompt holds no retry budget, so its slot cannot leak.
	if state := aiRecoveryTestState(a); state == nil {
		t.Fatal("no retry state for the two pending prompts")
	} else if _, ok := state.attempts[aiRecoveryTestMentionID]; ok {
		t.Fatalf("the answered prompt kept a budget entry: %#v", state.attempts)
	}

	// The archive now holds the answer to the second prompt as well: one read
	// still covers both pending mentions and leaves only the third one.
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		return aiRecoveryTestChatPage(t, prompts, []aiRecoveryTestPrompt{firstReply, secondReply}), nil
	})
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := aiRecoveryTestPendingIDs(a); len(got) != 1 || got[0] != aiRecoveryTestThirdMentionID {
		t.Fatalf("pending mentions = %#v, want only the third prompt", got)
	}
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads = %d, want 2 (open plus one read for both pending prompts)", got)
	}

	// The last answer stops the rechecks and drops the state.
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		return aiRecoveryTestChatPage(t, prompts, []aiRecoveryTestPrompt{firstReply, secondReply, thirdReply}), nil
	})
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := aiRecoveryTestPendingIDs(a); len(got) != 0 {
		t.Fatalf("pending mentions after every answer = %#v, want none", got)
	}
	if got := fetcher.callCount(); got != 3 {
		t.Fatalf("archive reads = %d, want 3", got)
	}
	for poll := 0; poll < 3; poll++ {
		aiRecoveryTestPoll(t, a)
		aiRecoveryTestWaitIdle(t, a)
	}
	if got := fetcher.callCount(); got != 3 {
		t.Fatalf("archive reads after every answer = %d, want 3", got)
	}
	if state := aiRecoveryTestState(a); state != nil {
		t.Fatalf("retry state survived the answers: %#v", state)
	}
}

// TestAIRecoveryUnlinkedResponseCoversOnePrompt verifies a response without a
// link cannot close several prompts at once: it covers the nearest preceding
// prompt only, so the earlier prompt stays pending.
func TestAIRecoveryUnlinkedResponseCoversOnePrompt(t *testing.T) {
	now := time.Now().UnixMilli()
	prompts := []aiRecoveryTestPrompt{
		{id: aiRecoveryTestMentionID, text: aiRecoveryTestMention, senderID: aiRecoveryTestPersonID, timestamp: now - 3000},
		{id: aiRecoveryTestSecondMentionID, text: aiRecoveryTestSecondMention, senderID: aiRecoveryTestPersonID, timestamp: now - 2000},
	}
	unlinked := aiRecoveryTestPrompt{id: aiRecoveryTestReplyID, text: aiRecoveryTestReply,
		senderID: metaAIMessengerID, timestamp: now - 1000}
	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestChatPage(t, prompts, []aiRecoveryTestPrompt{unlinked}))
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)

	if got := aiRecoveryTestPendingIDs(a); len(got) != 1 || got[0] != aiRecoveryTestMentionID {
		t.Fatalf("pending mentions = %#v, want only the earlier prompt", got)
	}
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads after the open = %d, want 1", got)
	}
}

// TestAIRecoveryLinkedResponseIgnoresTimestampSkew verifies a response that names
// its prompt answers it even when the archive's timestamps run behind, and that
// the same response without a link covers nothing when it precedes the prompt.
func TestAIRecoveryLinkedResponseIgnoresTimestampSkew(t *testing.T) {
	a := aiRecoveryTestApp(t, aiRecoveryTestStaticFetcher(aiRecoveryTestPage(t, time.Now().UnixMilli(), 0)))
	now := time.Now().UnixMilli()
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, aiRecoveryTestPersonID, aiRecoveryTestMentionID, aiRecoveryTestMention, now)
	// The response is a full minute older than the prompt it answers, which is
	// what a clock skew between the archive and the cache looks like.
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, metaAIMessengerID, aiRecoveryTestReplyID, aiRecoveryTestReply, now-60000)

	if got := aiRecoveryTestPendingIDs(a); len(got) != 1 || got[0] != aiRecoveryTestMentionID {
		t.Fatalf("pending mentions with an unlinked early response = %#v, want the prompt", got)
	}

	a.cache.putEncryptedMessageWithReply(aiRecoveryTestThreadID, metaAIMessengerID, aiRecoveryTestReplyID,
		aiRecoveryTestReply, now-60000, aiRecoveryTestMentionID)
	if got := aiRecoveryTestPendingIDs(a); len(got) != 0 {
		t.Fatalf("pending mentions with a linked response behind a skewed clock = %#v, want none", got)
	}
}

// TestAIRecoveryLinkedResponseToOtherMessageCoversNoPrompt verifies a response
// that carries a link survives on that link alone: when the message it names is
// missing from the cache or is no prompt of the chat, it answers no prompt here
// and never falls back onto one. Only a response without any link is placed by
// time.
func TestAIRecoveryLinkedResponseToOtherMessageCoversNoPrompt(t *testing.T) {
	a := aiRecoveryTestApp(t, aiRecoveryTestStaticFetcher(aiRecoveryTestPage(t, time.Now().UnixMilli(), 0)))
	now := time.Now().UnixMilli()
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, aiRecoveryTestPersonID, aiRecoveryTestMentionID,
		aiRecoveryTestMention, now-2000)
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, aiRecoveryTestPersonID, "mid.$unrelated",
		aiRecoveryTestUnrelated, now-1500)

	// A link to a message that is not cached, for instance one outside the
	// newest page, answers no prompt of this chat.
	a.cache.putEncryptedMessageWithReply(aiRecoveryTestThreadID, metaAIMessengerID, "mid.$reply-gone",
		aiRecoveryTestReply, now-1000, "mid.$gone")
	if got := aiRecoveryTestPendingIDs(a); len(got) != 1 || got[0] != aiRecoveryTestMentionID {
		t.Fatalf("pending mentions with a link to a missing message = %#v, want the prompt", got)
	}

	// A link to a cached message that is no prompt is the same: the answer
	// belongs to that message, not to the mention that precedes it.
	a.cache.putEncryptedMessageWithReply(aiRecoveryTestThreadID, metaAIMessengerID, "mid.$reply-other",
		aiRecoveryTestReply, now-1000, "mid.$unrelated")
	if got := aiRecoveryTestPendingIDs(a); len(got) != 1 || got[0] != aiRecoveryTestMentionID {
		t.Fatalf("pending mentions with a link to an unrelated message = %#v, want the prompt", got)
	}

	// Control: the same response without a link is placed by time and covers the
	// nearest preceding prompt.
	a.cache.putEncryptedMessage(aiRecoveryTestThreadID, metaAIMessengerID, "mid.$reply-unlinked",
		aiRecoveryTestReply, now-1000)
	if got := aiRecoveryTestPendingIDs(a); len(got) != 0 {
		t.Fatalf("pending mentions with an unlinked response = %#v, want none", got)
	}
}

// TestAIRecoveryExhaustedMentionKeepsEarlierPrompt verifies a newer prompt that
// used up its retries does not stop the recheck for an earlier prompt that still
// has budget, and that the thread stops reading once no prompt has budget left.
func TestAIRecoveryExhaustedMentionKeepsEarlierPrompt(t *testing.T) {
	now := time.Now().UnixMilli()
	prompts := []aiRecoveryTestPrompt{
		{id: aiRecoveryTestMentionID, text: aiRecoveryTestMention, senderID: aiRecoveryTestPersonID, timestamp: now - 3000},
		{id: aiRecoveryTestSecondMentionID, text: aiRecoveryTestSecondMention, senderID: aiRecoveryTestPersonID, timestamp: now - 2000},
	}
	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestChatPage(t, prompts, nil))
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 1 {
		t.Fatalf("archive reads after the open = %d, want 1", got)
	}

	// The newer prompt already spent its whole budget.
	aiRecoveryTestSetAttempts(a, map[string]int{aiRecoveryTestSecondMentionID: aiReplyRecoveryMaxAttempts})
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads with the newer prompt exhausted = %d, want 2", got)
	}
	state := aiRecoveryTestState(a)
	if state == nil {
		t.Fatal("the retry state was dropped while the earlier prompt was still pending")
	}
	if state.attempts[aiRecoveryTestMentionID] != 1 ||
		state.attempts[aiRecoveryTestSecondMentionID] != aiReplyRecoveryMaxAttempts {
		t.Fatalf("attempts after the read = %#v, want one for the earlier prompt only", state.attempts)
	}

	// With every budget spent the thread stops reading history.
	aiRecoveryTestSetAttempts(a, map[string]int{
		aiRecoveryTestMentionID:       aiReplyRecoveryMaxAttempts,
		aiRecoveryTestSecondMentionID: aiReplyRecoveryMaxAttempts,
	})
	for poll := 0; poll < 3; poll++ {
		aiRecoveryTestPoll(t, a)
		aiRecoveryTestWaitIdle(t, a)
	}
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads after every budget was spent = %d, want 2", got)
	}
}

// TestAIRecoveryKeepsBudgetAcrossMentionSwitching verifies the retry budget stays
// bound to its mention: an answer to the newer prompt does not hand the earlier
// prompt a fresh budget, so the thread cannot retry forever as the newest pending
// prompt changes.
func TestAIRecoveryKeepsBudgetAcrossMentionSwitching(t *testing.T) {
	now := time.Now().UnixMilli()
	prompts := []aiRecoveryTestPrompt{
		{id: aiRecoveryTestMentionID, text: aiRecoveryTestMention, senderID: aiRecoveryTestPersonID, timestamp: now - 3000},
		{id: aiRecoveryTestSecondMentionID, text: aiRecoveryTestSecondMention, senderID: aiRecoveryTestSelfID, timestamp: now - 2000},
	}
	secondReply := aiRecoveryTestPrompt{id: aiRecoveryTestSecondReplyID, text: aiRecoveryTestSecondReply,
		senderID: metaAIMessengerID, timestamp: now - 1000, replyTo: aiRecoveryTestSecondMentionID}
	fetcher := aiRecoveryTestStaticFetcher(aiRecoveryTestChatPage(t, prompts, nil))
	a := aiRecoveryTestApp(t, fetcher)
	a.aiRecoveryInterval = time.Nanosecond

	// One read serves both pending prompts and charges one retry to each.
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	aiRecoveryTestPoll(t, a)
	aiRecoveryTestWaitIdle(t, a)
	if got := fetcher.callCount(); got != 2 {
		t.Fatalf("archive reads = %d, want 2 (open plus one read for both prompts)", got)
	}
	state := aiRecoveryTestState(a)
	if state == nil {
		t.Fatal("no retry state for the two pending prompts")
	}
	if state.attempts[aiRecoveryTestMentionID] != 1 || state.attempts[aiRecoveryTestSecondMentionID] != 1 {
		t.Fatalf("attempts after one read = %#v, want one per pending prompt", state.attempts)
	}

	// The newer prompt is answered. The earlier prompt keeps the retry it spent,
	// so only the rest of its own budget remains.
	fetcher.setHandler(func(context.Context, catchupTestFetchCall) (*securehistory.MessageRange, error) {
		return aiRecoveryTestChatPage(t, prompts, []aiRecoveryTestPrompt{secondReply}), nil
	})
	for poll := 0; poll < aiReplyRecoveryMaxAttempts+1; poll++ {
		aiRecoveryTestPoll(t, a)
		aiRecoveryTestWaitIdle(t, a)
	}
	// The open, the shared read, and the three remaining retries of the earlier
	// prompt. A reset budget would have added four more reads here.
	if got := fetcher.callCount(); got != 1+aiReplyRecoveryMaxAttempts {
		t.Fatalf("archive reads = %d, want %d", got, 1+aiReplyRecoveryMaxAttempts)
	}
	state = aiRecoveryTestState(a)
	if state == nil {
		t.Fatal("the retry state was dropped while the earlier prompt was still pending")
	}
	if state.attempts[aiRecoveryTestMentionID] != aiReplyRecoveryMaxAttempts {
		t.Fatalf("earlier prompt attempts = %d, want %d",
			state.attempts[aiRecoveryTestMentionID], aiReplyRecoveryMaxAttempts)
	}
	// The answered prompt releases its slot instead of leaking one per mention.
	if _, ok := state.attempts[aiRecoveryTestSecondMentionID]; ok {
		t.Fatalf("the answered prompt kept a budget entry: %#v", state.attempts)
	}
	if got := aiRecoveryTestPendingIDs(a); len(got) != 1 || got[0] != aiRecoveryTestMentionID {
		t.Fatalf("pending mentions = %#v, want only the earlier prompt", got)
	}
}
