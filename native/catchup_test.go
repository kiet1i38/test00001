package main

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"google.golang.org/protobuf/proto"
)

// catchupTestFetchCall records one FetchMessages call made by history reading.
type catchupTestFetchCall struct {
	threadID    string
	before      bool
	timestampMS int64
	count       int
}

// catchupTestFetcher is a concurrency-safe fake encryptedHistoryFetcher. Every
// call is recorded, and the page is produced by a swappable handler so a test
// can simulate a hung request, a failure, or a later retry.
type catchupTestFetcher struct {
	mu      sync.Mutex
	calls   []catchupTestFetchCall
	handler func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error)
}

func (f *catchupTestFetcher) FetchMessages(
	ctx context.Context,
	device *securehistory.Device,
	threadID string,
	before bool,
	timestampMS int64,
	count int,
) (*securehistory.MessageRange, error) {
	call := catchupTestFetchCall{threadID: threadID, before: before, timestampMS: timestampMS, count: count}
	f.mu.Lock()
	f.calls = append(f.calls, call)
	handler := f.handler
	f.mu.Unlock()
	if handler == nil {
		return nil, errors.New("catch-up test fetcher has no handler")
	}
	return handler(ctx, call)
}

func (f *catchupTestFetcher) setHandler(handler func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error)) {
	f.mu.Lock()
	f.handler = handler
	f.mu.Unlock()
}

func (f *catchupTestFetcher) snapshotCalls() []catchupTestFetchCall {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]catchupTestFetchCall(nil), f.calls...)
}

func (f *catchupTestFetcher) callCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.calls)
}

// catchupTestArchivePageCalls returns the recorded calls that went through
// catch-up or manual paging, that is every call below the "now plus a minute"
// timestamp readHistory uses for the newest page.
func catchupTestArchivePageCalls(calls []catchupTestFetchCall) []catchupTestFetchCall {
	pages := make([]catchupTestFetchCall, 0, len(calls))
	for _, call := range calls {
		if call.timestampMS <= catchupTestArchivePageTimestampLimit {
			pages = append(pages, call)
		}
	}
	return pages
}

// catchupTestArchivePageTimestampLimit separates fixture page timestamps from
// the real newest-page timestamp.
const catchupTestArchivePageTimestampLimit = int64(1_000_000_000)

// catchupTestPage builds an archive page with pagination information. Pages
// without a range are rejected by readHistoryPageInfo for catch-up reads, so
// every fake page carries one.
func catchupTestPage(t *testing.T, before int64, hasMore bool, messages ...*securehistory.DecryptedProtobuf) *securehistory.MessageRange {
	t.Helper()
	page := historyTestPage(t, messages...)
	page.Range = &securehistory.MessageRangeInfo{
		Before:        before,
		HasMoreBefore: proto.Bool(hasMore),
		HasMoreAfter:  proto.Bool(false),
	}
	return page
}

// catchupTestTextMessage builds one decrypted archive text message.
func catchupTestTextMessage(t *testing.T, messageID string, timestampMS int64, text string) *securehistory.DecryptedProtobuf {
	t.Helper()
	return historyTestDecrypted(t, newEncryptedTextMessage(text, ""), messageID, "67890", timestampMS)
}

// catchupTestApp returns an app whose encrypted transport, device, and archive
// fetcher are all fakes, so no network or device file is touched.
func catchupTestApp(t *testing.T, threadID int64, fetcher encryptedHistoryFetcher) (*app, threadSnapshot) {
	t.Helper()
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	a.mu.Lock()
	a.started = true
	a.encrypted = &encryptedClient{}
	a.mu.Unlock()
	a.historyFetcher = func() encryptedHistoryFetcher {
		return fetcher
	}
	a.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return &securehistory.Device{ID: "catchup-test-device"}, nil
	}
	a.catchupDeviceSaver = func(userID int64, device *securehistory.Device) error {
		return nil
	}
	return a, thread
}

// Catch-up runs in the background, so tests poll for completion instead of
// sleeping for a fixed interval.
func catchupTestWaitIdle(t *testing.T, a *app, threadID int64) catchupMarker {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for {
		a.mu.Lock()
		running := a.catchupRunning[threadID]
		a.mu.Unlock()
		if !running {
			return a.cache.catchupMarkerFor(threadID)
		}
		if time.Now().After(deadline) {
			t.Fatalf("catch-up for thread %d did not finish within the test deadline", threadID)
		}
		time.Sleep(time.Millisecond)
	}
}

func catchupTestWaitSignal(t *testing.T, signal <-chan struct{}, what string) {
	t.Helper()
	select {
	case <-signal:
	case <-time.After(15 * time.Second):
		t.Fatalf("timed out waiting for %s", what)
	}
}

// TestCatchupNewestFirstAndOncePerChat verifies a single catch-up pass walks
// the archive newest-first without refetching page 1, recovers messages the
// newest page skipped, and never runs twice for the same thread.
func TestCatchupNewestFirstAndOncePerChat(t *testing.T) {
	const threadID = int64(12345)
	fetcher := &catchupTestFetcher{}
	a, thread := catchupTestApp(t, threadID, fetcher)

	// Messages stored before this version: oldest page was never re-read.
	a.cache.putEncryptedMessage(threadID, 67890, "seed-old", "old message", 1000)
	a.cache.putEncryptedMessage(threadID, 67890, "seed-new", "new message", 10000)

	linkA := buildArmadilloBackupMessage(t,
		buildArmadilloLinkShare("older link", "Older Title", "https://example.com/older"),
		"mid.$link-a", "67890", 5000)
	linkB := buildArmadilloBackupMessage(t,
		buildArmadilloLinkShare("newer link", "Newer Title", "https://example.com/newer"),
		"mid.$link-b", "67890", 1000)

	fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
		switch {
		case call.timestampMS > 8000:
			return catchupTestPage(t, 8000, true,
				catchupTestTextMessage(t, "mid.$newest", 9000, "newest page message")), nil
		case call.timestampMS == 8000:
			return catchupTestPage(t, 5000, true, linkA), nil
		case call.timestampMS == 5000:
			return catchupTestPage(t, 1000, false, linkB), nil
		}
		return nil, fmt.Errorf("unexpected catch-up fetch at %d", call.timestampMS)
	})

	if err := a.readHistory(context.Background(), thread); err != nil {
		t.Fatalf("readHistory returned error: %v", err)
	}
	marker := catchupTestWaitIdle(t, a, threadID)
	if marker.version != catchupSchemaVersion {
		t.Fatalf("catch-up marker version = %d, want %d", marker.version, catchupSchemaVersion)
	}

	calls := fetcher.snapshotCalls()
	if len(calls) != 3 {
		t.Fatalf("FetchMessages calls = %d, want 3 (newest page plus two catch-up pages)", len(calls))
	}
	for i := 1; i < len(calls); i++ {
		if calls[i].timestampMS >= calls[i-1].timestampMS {
			t.Fatalf("fetch timestamps are not strictly descending: %v", calls)
		}
	}
	if calls[1].timestampMS != 8000 || calls[2].timestampMS != 5000 {
		t.Fatalf("catch-up resumed from the wrong cursor: %v", calls)
	}
	for i, call := range calls {
		if i == 0 {
			continue
		}
		if call.timestampMS == calls[0].timestampMS {
			t.Fatal("catch-up refetched the newest page")
		}
	}

	for _, want := range []struct {
		id   string
		text string
	}{
		{"mid.$link-a", "older link\nhttps://example.com/older\nOlder Title"},
		{"mid.$link-b", "newer link\nhttps://example.com/newer\nNewer Title"},
	} {
		message, ok := historyTestCachedMessage(a, threadID, want.id)
		if !ok {
			t.Fatalf("message %q skipped by the newest page was not recovered", want.id)
		}
		if message.text != want.text {
			t.Fatalf("cached text for %q = %q, want %q", want.id, message.text, want.text)
		}
	}

	// Once per chat: a second open and an explicit catch-up start do not
	// fetch any catch-up page again.
	if err := a.readHistory(context.Background(), thread); err != nil {
		t.Fatalf("second readHistory returned error: %v", err)
	}
	a.maybeStartCatchup(thread)
	if marker = catchupTestWaitIdle(t, a, threadID); marker.version != catchupSchemaVersion {
		t.Fatalf("marker version after re-open = %d, want %d", marker.version, catchupSchemaVersion)
	}
	reopened := fetcher.snapshotCalls()
	if len(reopened) != len(calls)+1 {
		t.Fatalf("FetchMessages calls after re-open = %d, want %d (only the newest page is refetched)",
			len(reopened), len(calls)+1)
	}
	if pages := catchupTestArchivePageCalls(reopened); len(pages) != 2 {
		t.Fatalf("catch-up pages after re-open = %d, want 2 (no repeated catch-up)", len(pages))
	}
}

// TestCatchupCapsAtTenPages verifies a thread whose stored messages are far
// older than the archive stops after maxCatchupPagesPerThread pages and is
// then marked caught up.
func TestCatchupCapsAtTenPages(t *testing.T) {
	const threadID = int64(12345)
	fetcher := &catchupTestFetcher{}
	a, thread := catchupTestApp(t, threadID, fetcher)

	// Older than every page boundary, so the page cap stops the pass rather
	// than the oldest stored message.
	a.cache.putEncryptedMessage(threadID, 67890, "seed-ancient", "ancient message", 100)

	fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
		before := call.timestampMS - 500
		if call.timestampMS > 8000 {
			before = 8000
		}
		return catchupTestPage(t, before, true), nil
	})

	if err := a.readHistory(context.Background(), thread); err != nil {
		t.Fatalf("readHistory returned error: %v", err)
	}
	marker := catchupTestWaitIdle(t, a, threadID)
	if marker.version != catchupSchemaVersion {
		t.Fatalf("catch-up marker version = %d, want %d", marker.version, catchupSchemaVersion)
	}

	calls := fetcher.snapshotCalls()
	if len(calls) != maxCatchupPagesPerThread {
		t.Fatalf("FetchMessages calls = %d, want %d", len(calls), maxCatchupPagesPerThread)
	}
	for i := 1; i < len(calls); i++ {
		if calls[i].timestampMS >= calls[i-1].timestampMS {
			t.Fatalf("fetch timestamps are not strictly descending: %v", calls)
		}
	}
	if calls[len(calls)-1].timestampMS != 4000 {
		t.Fatalf("last catch-up fetch timestamp = %d, want 4000", calls[len(calls)-1].timestampMS)
	}
}

// TestCatchupNewThreadSkipsBackgroundAndErrorDoesNotMarkDone covers the two
// decision outcomes readHistory must not get wrong: a brand-new thread is done
// immediately, and a failed open leaves catch-up pending.
func TestCatchupNewThreadSkipsBackgroundAndErrorDoesNotMarkDone(t *testing.T) {
	const threadID = int64(12345)

	t.Run("new thread marked done without background fetch", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := catchupTestApp(t, threadID, fetcher)
		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			return catchupTestPage(t, 8000, true,
				catchupTestTextMessage(t, "mid.$first", 9000, "first message")), nil
		})

		if err := a.readHistory(context.Background(), thread); err != nil {
			t.Fatalf("readHistory returned error: %v", err)
		}
		marker := catchupTestWaitIdle(t, a, threadID)
		if marker.version != catchupSchemaVersion {
			t.Fatalf("new-thread marker version = %d, want %d", marker.version, catchupSchemaVersion)
		}
		if got := fetcher.callCount(); got != 1 {
			t.Fatalf("FetchMessages calls = %d, want 1 (no background catch-up)", got)
		}
		if _, ok := historyTestCachedMessage(a, threadID, "mid.$first"); !ok {
			t.Fatal("newest page message was not cached")
		}
	})

	t.Run("failed open does not mark done", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := catchupTestApp(t, threadID, fetcher)
		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			return nil, errors.New("archive request failed")
		})

		err := a.readHistory(context.Background(), thread)
		if err == nil {
			t.Fatal("readHistory returned nil error for a failed archive fetch")
		}
		marker := a.cache.catchupMarkerFor(threadID)
		if marker.version != 0 {
			t.Fatalf("marker version after failed open = %d, want 0", marker.version)
		}
		if marker.nextBefore != 0 || marker.pagesDone != 0 {
			t.Fatalf("marker advanced after a failed open: %+v", marker)
		}
		a.mu.Lock()
		running := a.catchupRunning[threadID]
		a.mu.Unlock()
		if running {
			t.Fatal("catch-up started despite a failed open")
		}
		if got := fetcher.callCount(); got != 1 {
			t.Fatalf("FetchMessages calls = %d, want 1", got)
		}
	})
}

// TestCatchupHungRequestDoesNotBlockManualHistoryOrRetries verifies a hung
// catch-up request neither blocks manual older-page loading nor loses the
// cursor: the page timeout cancels it and the next open resumes from the
// persisted cursor.
func TestCatchupHungRequestDoesNotBlockManualHistoryOrRetries(t *testing.T) {
	const threadID = int64(12345)

	fetcher := &catchupTestFetcher{}
	a, thread := catchupTestApp(t, threadID, fetcher)
	a.catchupPageTimeout = 60 * time.Millisecond

	a.cache.putEncryptedMessage(threadID, 67890, "seed-old", "old message", 1000)
	a.cache.putEncryptedMessage(threadID, 67890, "seed-new", "new message", 10000)

	// The newest-page read happened on an earlier open, which already claimed
	// the session's history attempt.
	if !a.claimHistoryOpen(threadID) {
		t.Fatal("history open was already claimed before the test")
	}

	catchupHung := make(chan struct{}, 1)
	var callTwoFinished atomic.Bool
	var pageTwoAvailable atomic.Bool

	fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
		switch {
		case call.timestampMS == 8000:
			if pageTwoAvailable.Load() {
				return catchupTestPage(t, 5000, false,
					catchupTestTextMessage(t, "mid.$recovered", 5000, "recovered message")), nil
			}
			catchupHung <- struct{}{}
			select {
			case <-ctx.Done():
				callTwoFinished.Store(true)
				return nil, ctx.Err()
			}
		case call.timestampMS == 6000:
			// The concurrent manual loadOlderHistory request.
			return catchupTestPage(t, 3000, false,
				catchupTestTextMessage(t, "mid.$manual", 6000, "manual message")), nil
		case call.timestampMS > 8000:
			return catchupTestPage(t, 8000, true,
				catchupTestTextMessage(t, "mid.$newest", 9000, "newest page message")), nil
		}
		return nil, fmt.Errorf("unexpected catch-up fetch at %d", call.timestampMS)
	})

	// Call 1: the synchronous newest-page read starts a background catch-up.
	if err := a.readHistory(context.Background(), thread); err != nil {
		t.Fatalf("readHistory returned error: %v", err)
	}

	// Call 2 is now hung on the catch-up goroutine.
	catchupTestWaitSignal(t, catchupHung, "the background catch-up to hang")

	a.setHistoryPosition(threadID, historyPosition{timestampMS: 6000, hasMore: true, initialized: true})
	started := time.Now()
	response, err := a.loadOlderHistory(context.Background(), threadID)
	elapsed := time.Since(started)
	if err != nil {
		t.Fatalf("manual loadOlderHistory returned error: %v", err)
	}
	if response.Status != "loaded" || response.Added != 1 {
		t.Fatalf("manual loadOlderHistory response = %+v, want loaded with 1 message", response)
	}
	if _, ok := historyTestCachedMessage(a, threadID, "mid.$manual"); !ok {
		t.Fatal("manual history did not cache its message")
	}
	if callTwoFinished.Load() {
		t.Fatal("the hung catch-up call finished before the manual page was loaded")
	}
	if elapsed >= a.catchupPageTimeout {
		t.Fatalf("manual history took %s while the catch-up page timeout is %s; a hung catch-up blocked it",
			elapsed, a.catchupPageTimeout)
	}

	// The page timeout cancels the hung call, and the cursor is preserved.
	// The in-progress marker carries the previous schema version, not the
	// completed one.
	marker := catchupTestWaitIdle(t, a, threadID)
	if marker.version != catchupSchemaVersion-1 {
		t.Fatalf("marker version after a timed-out catch-up = %d, want %d", marker.version, catchupSchemaVersion-1)
	}
	if marker.nextBefore != 8000 {
		t.Fatalf("marker nextBefore after a timed-out catch-up = %d, want 8000", marker.nextBefore)
	}
	if !callTwoFinished.Load() {
		t.Fatal("the hung catch-up call was not cancelled by the page timeout")
	}

	// Call 3: reopening the thread retries from the preserved cursor even
	// though the session already claimed the history open.
	pageTwoAvailable.Store(true)
	if _, err := a.messages(context.Background(), threadID); err != nil {
		t.Fatalf("re-opening the thread returned error: %v", err)
	}
	marker = catchupTestWaitIdle(t, a, threadID)
	if marker.version != catchupSchemaVersion {
		t.Fatalf("marker version after the retry = %d, want %d", marker.version, catchupSchemaVersion)
	}
	if _, ok := historyTestCachedMessage(a, threadID, "mid.$recovered"); !ok {
		t.Fatal("the retried catch-up did not recover the skipped message")
	}
	retried := catchupTestArchivePageCalls(fetcher.snapshotCalls())
	found := false
	for _, call := range retried {
		if call.timestampMS == 8000 {
			found = true
		}
	}
	if !found {
		t.Fatal("the retry did not resume from the persisted 8000 cursor")
	}
}

// TestCatchupRetryRespectsTenPageCapAcrossFailure verifies dropped progress
// survives a failed page, and that a retry continues the same page budget
// rather than restarting it.
func TestCatchupRetryRespectsTenPageCapAcrossFailure(t *testing.T) {
	const threadID = int64(12345)
	fetcher := &catchupTestFetcher{}
	a, thread := catchupTestApp(t, threadID, fetcher)

	a.cache.putEncryptedMessage(threadID, 67890, "seed-ancient", "ancient message", 100)

	var failTimestampMS atomic.Int64
	failTimestampMS.Store(7000)
	fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
		if fail := failTimestampMS.Load(); fail != 0 && call.timestampMS == fail {
			return nil, errors.New("archive request failed")
		}
		before := call.timestampMS - 500
		if call.timestampMS > 8000 {
			before = 8000
		}
		return catchupTestPage(t, before, true), nil
	})

	if err := a.readHistory(context.Background(), thread); err != nil {
		t.Fatalf("readHistory returned error: %v", err)
	}
	marker := catchupTestWaitIdle(t, a, threadID)
	if marker.version != catchupSchemaVersion-1 {
		t.Fatalf("marker version after a failed page = %d, want %d", marker.version, catchupSchemaVersion-1)
	}
	if marker.pagesDone != 3 {
		t.Fatalf("marker pagesDone after three successful pages = %d, want 3", marker.pagesDone)
	}
	if marker.nextBefore != 7000 {
		t.Fatalf("marker nextBefore after a failed page = %d, want 7000", marker.nextBefore)
	}
	firstAttempt := fetcher.callCount()
	if firstAttempt != 4 {
		t.Fatalf("FetchMessages calls in the failed attempt = %d, want 4", firstAttempt)
	}

	failTimestampMS.Store(0)
	if err := a.readHistory(context.Background(), thread); err != nil {
		t.Fatalf("retried readHistory returned error: %v", err)
	}
	marker = catchupTestWaitIdle(t, a, threadID)
	if marker.version != catchupSchemaVersion {
		t.Fatalf("marker version after the retry = %d, want %d", marker.version, catchupSchemaVersion)
	}

	calls := fetcher.snapshotCalls()
	retryCalls := calls[firstAttempt:]
	if len(retryCalls) != 8 {
		t.Fatalf("FetchMessages calls in the retry = %d, want 8 (newest page plus 7 catch-up pages)", len(retryCalls))
	}
	pages := catchupTestArchivePageCalls(calls)
	if len(pages) != maxCatchupPagesPerThread {
		t.Fatalf("catch-up page fetches across both attempts = %d, want %d", len(pages), maxCatchupPagesPerThread)
	}
	// The first attempt reached page 3 and failed on page 4, so the retry
	// must restart at 7000 and walkdown from there.
	firstAttemptPages := pages[:3]
	retryPages := pages[3:]
	if len(retryPages) != 7 {
		t.Fatalf("catch-up pages in the retry = %d, want 7", len(retryPages))
	}
	if retryPages[0].timestampMS != 7000 {
		t.Fatalf("the retry resumed at %d, want 7000", retryPages[0].timestampMS)
	}
	for _, group := range [][]catchupTestFetchCall{firstAttemptPages, retryPages} {
		for i := 1; i < len(group); i++ {
			if group[i].timestampMS >= group[i-1].timestampMS {
				t.Fatalf("catch-up fetch timestamps are not strictly descending: %v", group)
			}
		}
	}
}
