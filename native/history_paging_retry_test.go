package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

func TestEncryptedHistoryOpEmptyChatStartsFromNow(t *testing.T) {
	fetcher := &historyOpFetcher{}
	fetcher.fetch = func(index int, call historyTestFetchCall) (*securehistory.MessageRange, error) {
		if index != 0 {
			return nil, errors.New("unexpected extra page")
		}
		return historyOpPage(t, call.timestampMS-1000, false,
			historyOpMessage(t, "m1", call.timestampMS-1000)), nil
	}
	a, thread := newHistoryOpEncryptedSessionApp(t, fetcher, &securehistory.Device{ID: "history-device"})
	before := time.Now().Add(time.Minute).UnixMilli()
	result, err := a.loadOlderHistory(context.Background(), thread.id)
	after := time.Now().Add(time.Minute).UnixMilli()
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("empty encrypted result = %#v, %v", result, err)
	}
	calls := fetcher.timestamps()
	if len(calls) != 1 || calls[0] < before || calls[0] > after {
		t.Fatalf("empty encrypted start = %v, want one timestamp in [%d, %d]", calls, before, after)
	}
}

func TestRegularHistoryOpEmptyChatUsesCreateThreadTask(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	fake := &historyRegularFake{cursor: "cursor-1"}
	a.lightspeed = fake
	fake.executeTask = func(_ int, raw socket.Task) (*table.LSTable, error) {
		task, ok := raw.(*socket.CreateThreadTask)
		if !ok {
			t.Fatalf("empty regular task = %T, want *socket.CreateThreadTask", raw)
		}
		if task.ThreadFBID != 2 || task.SyncGroup != 1 {
			t.Fatalf("empty regular CreateThreadTask = %#v", task)
		}
		return historyRegularPage(2, 1000, "m1", false,
			&table.LSInsertMessage{ThreadKey: 2, MessageId: "m1", SenderId: 2, Text: "first", TimestampMs: 1000}), nil
	}
	result, err := a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("empty regular result = %#v, %v", result, err)
	}
	tasks := fake.taskList()
	if len(tasks) != 1 {
		t.Fatalf("empty regular tasks = %d, want 1", len(tasks))
	}
	if _, ok := tasks[0].(*socket.FetchMessagesTask); ok {
		t.Fatal("empty regular chat sent a FetchMessagesTask")
	}
}

func TestRegularHistoryOpCreateThreadRowsWithoutRangeContinueFromOldest(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	a.historyRowTimeout = 20 * time.Millisecond
	fake := &historyRegularFake{cursor: "cursor-1"}
	a.lightspeed = fake
	fake.executeTask = func(call int, raw socket.Task) (*table.LSTable, error) {
		switch call {
		case 1:
			if _, ok := raw.(*socket.CreateThreadTask); !ok {
				t.Fatalf("first task = %T, want *socket.CreateThreadTask", raw)
			}
			return &table.LSTable{LSInsertMessage: []*table.LSInsertMessage{
				{ThreadKey: 2, MessageId: "m20", SenderId: 2, Text: "newer", TimestampMs: 2000},
				{ThreadKey: 2, MessageId: "m10", SenderId: 2, Text: "older", TimestampMs: 1000},
			}}, nil
		case 2:
			task, ok := raw.(*socket.FetchMessagesTask)
			if !ok {
				t.Fatalf("second task = %T, want *socket.FetchMessagesTask", raw)
			}
			if task.ReferenceTimestampMs != 1000 || task.ReferenceMessageId != "m10" {
				t.Fatalf("continuation reference = %d/%q, want 1000/m10", task.ReferenceTimestampMs, task.ReferenceMessageId)
			}
			return historyRegularPage(2, 900, "m5", false,
				&table.LSInsertMessage{ThreadKey: 2, MessageId: "m5", SenderId: 2, Text: "oldest", TimestampMs: 900}), nil
		default:
			return nil, errors.New("unexpected extra task")
		}
	}

	result, err := a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" || result.Added != 2 {
		t.Fatalf("rows without range result = %#v, %v", result, err)
	}
	position, ok := a.historyPosition(2)
	if !ok || position.timestampMS != 1000 || position.messageID != "m10" || !position.hasMore {
		t.Fatalf("rows without range position = %#v, %t", position, ok)
	}
	result, err = a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("continuation result = %#v, %v", result, err)
	}
	if got := len(fake.taskList()); got != 2 {
		t.Fatalf("task count = %d, want 2", got)
	}
}

func TestRegularHistoryOpCreateThreadLateRangeUsesOriginalPosition(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	a.historyRowTimeout = 20 * time.Millisecond
	fake := &historyRegularFake{cursor: "cursor-1"}
	a.lightspeed = fake
	handler := a.handleEvent(fake)
	fake.executeTask = func(call int, raw socket.Task) (*table.LSTable, error) {
		if call != 1 {
			return nil, errors.New("unexpected extra task")
		}
		if _, ok := raw.(*socket.CreateThreadTask); !ok {
			t.Fatalf("first task = %T, want *socket.CreateThreadTask", raw)
		}
		return &table.LSTable{LSInsertMessage: []*table.LSInsertMessage{
			{ThreadKey: 2, MessageId: "m10", SenderId: 2, Text: "row", TimestampMs: 1000},
		}}, nil
	}
	result, err := a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("rows without range result = %#v, %v", result, err)
	}
	handler(context.Background(), historyRegularPage(2, 1000, "m10", true))
	result, err = a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" {
		t.Fatalf("late range result = %#v, %v", result, err)
	}
	if got := len(fake.taskList()); got != 1 {
		t.Fatalf("late range sent %d tasks, want only the initial task", got)
	}
	position, ok := a.historyPosition(2)
	if !ok || position.timestampMS != 1000 || position.messageID != "m10" || !position.hasMore {
		t.Fatalf("late range position = %#v, %t", position, ok)
	}
}

func TestRegularHistoryOpCreateThreadTimeoutRetriesCreateThread(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	a.historyRowTimeout = 20 * time.Millisecond
	fake := &historyRegularFake{cursor: "cursor-1"}
	a.lightspeed = fake
	fake.executeTask = func(_ int, raw socket.Task) (*table.LSTable, error) {
		if _, ok := raw.(*socket.CreateThreadTask); !ok {
			t.Fatalf("retry task = %T, want *socket.CreateThreadTask", raw)
		}
		return &table.LSTable{}, nil
	}
	for call := 1; call <= 2; call++ {
		result, err := a.loadOlderHistory(context.Background(), 2)
		if err == nil || result.Status != "" {
			t.Fatalf("empty timeout call %d = %#v, %v; want retryable error", call, result, err)
		}
		position, ok := a.historyPosition(2)
		if !ok || position.messageID != "" || !position.hasMore {
			t.Fatalf("empty timeout position %d = %#v, %t", call, position, ok)
		}
	}
	tasks := fake.taskList()
	if len(tasks) != 2 {
		t.Fatalf("retry task count = %d, want 2", len(tasks))
	}
	for _, raw := range tasks {
		if _, ok := raw.(*socket.CreateThreadTask); !ok {
			t.Fatalf("retry task = %T, want *socket.CreateThreadTask", raw)
		}
	}
}

func TestEncryptedHistoryOpFillsIslandGapFromNow(t *testing.T) {
	now := time.Now().UnixMilli()
	fetcher := &historyOpFetcher{}
	fetcher.fetch = func(index int, call historyTestFetchCall) (*securehistory.MessageRange, error) {
		switch index {
		case 0:
			return historyOpPage(t, now-2000, true, historyOpMessage(t, "m100", now-1000)), nil
		case 1:
			if call.timestampMS != now-2000 {
				t.Fatalf("second page reference = %d, want %d", call.timestampMS, now-2000)
			}
			return historyOpPage(t, now-4000, false, historyOpMessage(t, "m75", now-3000)), nil
		default:
			return nil, errors.New("unexpected extra page")
		}
	}
	a, thread := newHistoryOpEncryptedSessionApp(t, fetcher, &securehistory.Device{ID: "history-device"})
	a.cache.putEncryptedMessage(thread.id, 999, "m100", "newest", now-1000)
	a.cache.putEncryptedMessage(thread.id, 67890, "m50", "older island", now-5000)
	before := time.Now().Add(time.Minute).UnixMilli()
	result, err := a.loadOlderHistory(context.Background(), thread.id)
	after := time.Now().Add(time.Minute).UnixMilli()
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("island gap result = %#v, %v", result, err)
	}
	calls := fetcher.timestamps()
	if len(calls) != 2 || calls[0] < before || calls[0] > after || calls[1] != now-2000 {
		t.Fatalf("island gap fetch positions = %v", calls)
	}
	if _, ok := historyTestCachedMessage(a, thread.id, "m75"); !ok {
		t.Fatal("message between cached islands was not loaded")
	}
	if got := len(a.cache.messages(thread.id)); got != 3 {
		t.Fatalf("cached message count = %d, want 3", got)
	}
}

func TestEncryptedHistoryOpZeroAddCapAndContinuation(t *testing.T) {
	fetcher := &historyOpFetcher{}
	fetcher.fetch = func(index int, call historyTestFetchCall) (*securehistory.MessageRange, error) {
		if index >= maxEncryptedHistoryPagesPerCall+1 {
			return nil, errors.New("unexpected extra page")
		}
		return historyOpPage(t, call.timestampMS-1000, index < maxEncryptedHistoryPagesPerCall,
			historyOpMessage(t, "m100", call.timestampMS-500)), nil
	}
	a, thread := newHistoryOpEncryptedSessionApp(t, fetcher, &securehistory.Device{ID: "history-device"})
	a.cache.putEncryptedMessage(thread.id, 999, "m100", "newest", time.Now().UnixMilli()-1000)
	result, err := a.loadOlderHistory(context.Background(), thread.id)
	if err != nil || result.Status != "loaded" || result.Added != 0 {
		t.Fatalf("capped result = %#v, %v", result, err)
	}
	calls := fetcher.timestamps()
	if len(calls) != maxEncryptedHistoryPagesPerCall {
		t.Fatalf("capped fetch count = %d, want %d", len(calls), maxEncryptedHistoryPagesPerCall)
	}
	position, ok := a.historyPosition(thread.id)
	if !ok || position.timestampMS != calls[len(calls)-1]-1000 {
		t.Fatalf("position after cap = %#v, %t", position, ok)
	}
	result, err = a.loadOlderHistory(context.Background(), thread.id)
	if err != nil || result.Status != "loaded" || result.Added != 0 {
		t.Fatalf("continuation result = %#v, %v", result, err)
	}
	calls = fetcher.timestamps()
	if len(calls) != maxEncryptedHistoryPagesPerCall+1 || calls[len(calls)-1] != position.timestampMS {
		t.Fatalf("continuation positions = %v, saved %#v", calls, position)
	}
	if result, err = a.loadOlderHistory(context.Background(), thread.id); err != nil || result.Status != "end" {
		t.Fatalf("post-continuation result = %#v, %v", result, err)
	}
}

func TestEncryptedHistoryOpLaterErrorKeepsLastGoodPosition(t *testing.T) {
	fetcher := &historyOpFetcher{}
	fetcher.fetch = func(index int, call historyTestFetchCall) (*securehistory.MessageRange, error) {
		switch index {
		case 0:
			return historyOpPage(t, call.timestampMS-1000, true,
				historyOpMessage(t, "m100", call.timestampMS-500)), nil
		case 1:
			return nil, errors.New("offline")
		case 2:
			return historyOpPage(t, call.timestampMS-1000, false,
				historyOpMessage(t, "m90", call.timestampMS-500)), nil
		default:
			return nil, errors.New("unexpected extra page")
		}
	}
	a, thread := newHistoryOpEncryptedSessionApp(t, fetcher, &securehistory.Device{ID: "history-device"})
	a.cache.putEncryptedMessage(thread.id, 999, "m100", "newest", time.Now().UnixMilli()-1000)
	if _, err := a.loadOlderHistory(context.Background(), thread.id); err == nil {
		t.Fatal("second-page error unexpectedly succeeded")
	}
	calls := fetcher.timestamps()
	position, ok := a.historyPosition(thread.id)
	if !ok || len(calls) != 2 || position.timestampMS != calls[0]-1000 {
		t.Fatalf("position after later error = %#v, %t; calls %v", position, ok, calls)
	}
	result, err := a.loadOlderHistory(context.Background(), thread.id)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("retry result = %#v, %v", result, err)
	}
	calls = fetcher.timestamps()
	if len(calls) != 3 || calls[2] != position.timestampMS {
		t.Fatalf("retry positions = %v, saved %#v", calls, position)
	}
}

func TestRegularHistoryOpKeepsLiveThreadStateDuringWait(t *testing.T) {
	a, fake := newHistoryRegularApp(t)
	handler := a.handleEvent(fake)
	fake.execute = func(_ int, _ *socket.FetchMessagesTask) (*table.LSTable, error) {
		go func() {
			handler(context.Background(), &table.LSTable{
				LSInsertMessage: []*table.LSInsertMessage{{
					ThreadKey: 2, MessageId: "m110", SenderId: 2, Text: "live", TimestampMs: 1100,
				}},
				LSUpdateOrInsertThread: []*table.LSUpdateOrInsertThread{{
					ThreadKey: 2, ThreadType: table.ONE_TO_ONE, Snippet: "live", SnippetSenderContactId: 2,
					LastActivityTimestampMs: 1100,
				}},
			})
			handler(context.Background(), historyRegularPage(2, 900, "m90", false,
				&table.LSInsertMessage{ThreadKey: 2, MessageId: "m90", SenderId: 2, Text: "older", TimestampMs: 900}))
		}()
		return &table.LSTable{}, nil
	}
	result, err := a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" || result.Added != 2 {
		t.Fatalf("live wait result = %#v, %v", result, err)
	}
	a.cache.mu.RLock()
	thread := *a.cache.threads[2]
	a.cache.mu.RUnlock()
	if thread.activity != 1100 || thread.snippet != "live" || thread.snippetSender != 2 {
		t.Fatalf("live thread state was overwritten: %#v", thread)
	}
	conversations := a.cache.conversations()
	if len(conversations) != 1 || conversations[0].Preview != "User 2: live" {
		t.Fatalf("conversation list did not keep live preview: %#v", conversations)
	}
}

func TestRegularHistoryOpLateRowsThenRetry(t *testing.T) {
	if regularHistoryRowTimeout != 10*time.Second {
		t.Fatalf("regular history timeout = %v, want 10s", regularHistoryRowTimeout)
	}
	a, fake := newHistoryRegularApp(t)
	handler := a.handleEvent(fake)
	fake.execute = func(_ int, _ *socket.FetchMessagesTask) (*table.LSTable, error) {
		return &table.LSTable{}, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	if _, err := a.loadOlderHistory(ctx, 2); err == nil {
		cancel()
		t.Fatal("initial wait unexpectedly succeeded")
	}
	cancel()
	handler(context.Background(), historyRegularPage(2, 900, "m90", false,
		&table.LSInsertMessage{ThreadKey: 2, MessageId: "m90", SenderId: 2, Text: "late", TimestampMs: 900}))

	retryCtx, retryCancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer retryCancel()
	result, err := a.loadOlderHistory(retryCtx, 2)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("late retry result = %#v, %v", result, err)
	}
	if got := len(fake.taskList()); got != 1 {
		t.Fatalf("late retry sent %d tasks, want only the initial task", got)
	}
	position, ok := a.historyPosition(2)
	if !ok || position.timestampMS != 900 || position.messageID != "m90" || position.hasMore {
		t.Fatalf("late retry position = %#v, %t", position, ok)
	}
	if got := len(a.cache.messages(2)); got != 2 {
		t.Fatalf("late retry cached messages = %d, want 2", got)
	}
	if result, err = a.loadOlderHistory(context.Background(), 2); err != nil || result.Status != "end" {
		t.Fatalf("post-retry result = %#v, %v", result, err)
	}
}
