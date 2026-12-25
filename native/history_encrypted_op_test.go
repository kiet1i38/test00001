package main

import (
	"context"
	"errors"
	"reflect"
	"sync"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

type historyOpFetcher struct {
	mu    sync.Mutex
	pages []*securehistory.MessageRange
	errs  []error
	calls []historyTestFetchCall
	fetch func(index int, call historyTestFetchCall) (*securehistory.MessageRange, error)
}

func (f *historyOpFetcher) FetchMessages(
	_ context.Context,
	device *securehistory.Device,
	threadID string,
	before bool,
	timestampMS int64,
	count int,
) (*securehistory.MessageRange, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, historyTestFetchCall{
		device: device, threadID: threadID, before: before, timestampMS: timestampMS, count: count,
	})
	index := len(f.calls) - 1
	if f.fetch != nil {
		return f.fetch(index, f.calls[index])
	}
	if index < len(f.errs) && f.errs[index] != nil {
		return nil, f.errs[index]
	}
	if index < len(f.pages) {
		return f.pages[index], nil
	}
	return nil, errors.New("unexpected fake fetch")
}

func (f *historyOpFetcher) timestamps() []int64 {
	f.mu.Lock()
	defer f.mu.Unlock()
	result := make([]int64, len(f.calls))
	for i, call := range f.calls {
		result[i] = call.timestampMS
	}
	return result
}

func historyOpPage(t *testing.T, before int64, hasMore bool, messages ...*securehistory.DecryptedProtobuf) *securehistory.MessageRange {
	t.Helper()
	page := historyTestPage(t, messages...)
	page.Range = &securehistory.MessageRangeInfo{
		HasMoreBefore: &hasMore,
		HasMoreAfter:  new(bool),
		Before:        before,
	}
	return page
}

func historyOpMessage(t *testing.T, id string, timestamp int64) *securehistory.DecryptedProtobuf {
	t.Helper()
	return historyTestDecrypted(t, newEncryptedTextMessage("text-"+id, ""), id, "67890", timestamp)
}

func prepareHistoryOpEncryptedApp(a *app, fetcher encryptedHistoryFetcher, device *securehistory.Device) {
	a.started = true
	a.encrypted = &encryptedClient{}
	a.historyDeviceLoader = func(int64) (*securehistory.Device, error) { return device, nil }
	a.historyFetcher = func() encryptedHistoryFetcher { return fetcher }
}

func newHistoryOpEncryptedApp(t *testing.T, fetcher encryptedHistoryFetcher, device *securehistory.Device) (*app, threadSnapshot) {
	t.Helper()
	a, thread := historyTestApp(t, 42, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	prepareHistoryOpEncryptedApp(a, fetcher, device)
	a.cache.putEncryptedMessage(thread.id, 999, "m100", "newest", 10000)
	a.setHistoryPosition(thread.id, historyPosition{timestampMS: 10000, messageID: "m100", hasMore: true, initialized: true})
	return a, thread
}

func newHistoryOpEncryptedSessionApp(t *testing.T, fetcher encryptedHistoryFetcher, device *securehistory.Device) (*app, threadSnapshot) {
	t.Helper()
	a, thread := historyTestApp(t, 42, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	prepareHistoryOpEncryptedApp(a, fetcher, device)
	return a, thread
}

func TestEncryptedHistoryOpPagesInOrderWithoutDuplicatesOrGaps(t *testing.T) {
	fetcher := &historyOpFetcher{pages: []*securehistory.MessageRange{
		historyOpPage(t, 8000, true,
			historyOpMessage(t, "m92", 9500),
			historyOpMessage(t, "m90", 9000),
			historyOpMessage(t, "m91", 9000),
		),
		historyOpPage(t, 7000, true,
			historyOpMessage(t, "m81", 8000),
			historyOpMessage(t, "m80", 8000),
		),
		historyOpPage(t, 6000, false, historyOpMessage(t, "m70", 7000)),
	}}
	a, thread := newHistoryOpEncryptedApp(t, fetcher, &securehistory.Device{ID: "history-device"})

	for i, wantAdded := range []int{3, 2, 1} {
		result, err := a.loadOlderHistory(context.Background(), thread.id)
		if err != nil {
			t.Fatalf("page %d: %v", i+1, err)
		}
		if result.Status != "loaded" || result.Added != wantAdded {
			t.Fatalf("page %d result = %#v, want loaded/%d", i+1, result, wantAdded)
		}
	}
	if result, err := a.loadOlderHistory(context.Background(), thread.id); err != nil || result.Status != "end" {
		t.Fatalf("exhausted result = %#v, %v", result, err)
	}
	if got, want := fetcher.timestamps(), []int64{10000, 8000, 7000}; !reflect.DeepEqual(got, want) {
		t.Fatalf("fetch timestamps = %v, want %v", got, want)
	}
	messages := a.cache.messages(thread.id)
	if len(messages) != 7 {
		t.Fatalf("cached messages = %d, want 7: %#v", len(messages), messages)
	}
	gotIDs := make([]string, len(messages))
	for i, message := range messages {
		gotIDs[i] = message.ID
	}
	wantIDs := []string{"m70", "m81", "m80", "m90", "m91", "m92", "m100"}
	if !reflect.DeepEqual(gotIDs, wantIDs) {
		t.Fatalf("message IDs = %v, want %v", gotIDs, wantIDs)
	}
	a.cache.mu.RLock()
	activity := a.cache.threads[thread.id].activity
	snippet := a.cache.threads[thread.id].snippet
	a.cache.mu.RUnlock()
	if activity != 10000 || snippet != "newest" {
		t.Fatalf("older pages changed thread state: activity=%d snippet=%q", activity, snippet)
	}
}

func TestEncryptedHistoryOpErrorThenRetryKeepsPosition(t *testing.T) {
	fetcher := &historyOpFetcher{
		pages: []*securehistory.MessageRange{nil, historyOpPage(t, 8000, false, historyOpMessage(t, "m90", 9000))},
		errs:  []error{errors.New("offline"), nil},
	}
	a, thread := newHistoryOpEncryptedApp(t, fetcher, &securehistory.Device{ID: "history-device"})
	if _, err := a.loadOlderHistory(context.Background(), thread.id); err == nil {
		t.Fatal("first fetch unexpectedly succeeded")
	}
	result, err := a.loadOlderHistory(context.Background(), thread.id)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("retry result = %#v, %v", result, err)
	}
	if got, want := fetcher.timestamps(), []int64{10000, 10000}; !reflect.DeepEqual(got, want) {
		t.Fatalf("retry timestamps = %v, want %v", got, want)
	}
}

func TestEncryptedHistoryOpNonAdvancingCursorStops(t *testing.T) {
	fetcher := &historyOpFetcher{pages: []*securehistory.MessageRange{historyOpPage(t, 10000, true)}}
	a, thread := newHistoryOpEncryptedApp(t, fetcher, &securehistory.Device{ID: "history-device"})
	if _, err := a.loadOlderHistory(context.Background(), thread.id); err == nil {
		t.Fatal("non-advancing cursor unexpectedly succeeded")
	}
	if result, err := a.loadOlderHistory(context.Background(), thread.id); err != nil || result.Status != "end" {
		t.Fatalf("result after stopped cursor = %#v, %v", result, err)
	}
	if got := len(fetcher.timestamps()); got != 1 {
		t.Fatalf("fetch calls = %d, want 1", got)
	}
}

func TestEncryptedHistoryOpEnrollmentStatusesMakeNoFetch(t *testing.T) {
	for _, test := range []struct {
		name       string
		device     *securehistory.Device
		wantStatus string
	}{
		{name: "pin required", device: nil, wantStatus: "pin_required"},
		{name: "pending", device: &securehistory.Device{Enrollment: &securehistory.DeviceInfo{}}, wantStatus: "restore_pending"},
	} {
		t.Run(test.name, func(t *testing.T) {
			fetcher := &historyOpFetcher{}
			a, thread := newHistoryOpEncryptedApp(t, fetcher, test.device)
			result, err := a.loadOlderHistory(context.Background(), thread.id)
			if err != nil || result.Status != test.wantStatus {
				t.Fatalf("result = %#v, %v; want %s", result, err, test.wantStatus)
			}
			if got := len(fetcher.timestamps()); got != 0 {
				t.Fatalf("FetchMessages calls = %d, want 0", got)
			}
		})
	}
}

func TestEncryptedHistoryOpArchiveUnavailable(t *testing.T) {
	fetcher := &historyOpFetcher{errs: []error{securehistory.ErrArchiveThreadNotFound}}
	a, thread := newHistoryOpEncryptedApp(t, fetcher, &securehistory.Device{ID: "history-device"})
	result, err := a.loadOlderHistory(context.Background(), thread.id)
	if err != nil || result.Status != "unavailable" || result.Reason == "" {
		t.Fatalf("result = %#v, %v", result, err)
	}
}
