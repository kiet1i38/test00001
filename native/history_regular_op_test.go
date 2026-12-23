package main

import (
	"context"
	"errors"
	"reflect"
	"sync"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

type historyRegularFake struct {
	mu          sync.Mutex
	tasks       []socket.Task
	execute     func(call int, task *socket.FetchMessagesTask) (*table.LSTable, error)
	executeTask func(call int, task socket.Task) (*table.LSTable, error)
	posts       int
	cursor      string
}

func (f *historyRegularFake) ExecuteTasks(_ context.Context, tasks ...socket.Task) (*table.LSTable, error) {
	f.mu.Lock()
	f.tasks = append(f.tasks, tasks...)
	call := len(f.tasks)
	f.mu.Unlock()
	if f.executeTask != nil {
		return f.executeTask(call, tasks[0])
	}
	if f.execute != nil {
		task, ok := tasks[0].(*socket.FetchMessagesTask)
		if !ok {
			return nil, errors.New("expected FetchMessagesTask")
		}
		return f.execute(call, task)
	}
	return &table.LSTable{}, nil
}

func (f *historyRegularFake) WaitUntilCanSendMessages(context.Context, time.Duration) error {
	return nil
}

func (f *historyRegularFake) PostHandlePublishResponse(*table.LSTable) {
	f.mu.Lock()
	f.posts++
	f.mu.Unlock()
}

func (f *historyRegularFake) GetCursor(int64) string { return f.cursor }

func (f *historyRegularFake) taskList() []socket.Task {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]socket.Task(nil), f.tasks...)
}

func newHistoryRegularApp(t *testing.T) (*app, *historyRegularFake) {
	t.Helper()
	a := newRouterTestApp(t, &table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 2, ThreadType: table.ONE_TO_ONE, Snippet: "newest", SnippetSenderContactId: 2,
			LastActivityTimestampMs: 1000,
		}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "m100", SenderId: 2, Text: "newest", TimestampMs: 1000, PrimarySortKey: 1000,
		}},
	})
	fake := &historyRegularFake{cursor: "cursor-1"}
	a.lightspeed = fake
	return a, fake
}

func historyRegularPage(threadID int64, timestamp int64, id string, hasMore bool, messages ...*table.LSInsertMessage) *table.LSTable {
	return &table.LSTable{
		LSInsertNewMessageRange: []*table.LSInsertNewMessageRange{{
			ThreadKey: threadID, MinTimestampMs: timestamp, MinMessageId: id, HasMoreBefore: hasMore,
		}},
		LSInsertMessage: messages,
	}
}

func TestRegularHistoryOpSynchronousRowsAndProtocol(t *testing.T) {
	a, fake := newHistoryRegularApp(t)
	fake.execute = func(_ int, task *socket.FetchMessagesTask) (*table.LSTable, error) {
		if task.ThreadKey != 2 || task.ReferenceTimestampMs != 1000 || task.ReferenceMessageId != "m100" ||
			task.SyncGroup != 1 || task.Cursor != "cursor-1" || task.Direction != 0 {
			t.Fatalf("unexpected FetchMessagesTask: %#v", task)
		}
		page := historyRegularPage(2, 900, "m90", true,
			&table.LSInsertMessage{ThreadKey: 2, MessageId: "m90", SenderId: 2, Text: "older-90", TimestampMs: 900},
			&table.LSInsertMessage{ThreadKey: 2, MessageId: "m91", SenderId: 2, Text: "older-91", TimestampMs: 900},
			&table.LSInsertMessage{ThreadKey: 2, MessageId: "m100", SenderId: 2, Text: "stale", TimestampMs: 1},
		)
		page.LSUpdateOrInsertThread = []*table.LSUpdateOrInsertThread{{
			ThreadKey: 2, ThreadType: table.ONE_TO_ONE, Snippet: "stale snippet", LastActivityTimestampMs: 1,
		}}
		return page, nil
	}

	resp := a.handleRequest(context.Background(), request{Op: "history", ID: "2"})
	if resp.Error != "" || resp.History == nil || resp.History.Status != "loaded" || resp.History.Added != 2 {
		t.Fatalf("history response = %#v", resp)
	}
	messages := a.cache.messages(2)
	if len(messages) != 3 || messages[0].ID != "m90" || messages[1].ID != "m91" || messages[2].ID != "m100" || messages[2].Text != "newest" {
		t.Fatalf("unexpected messages: %#v", messages)
	}
	a.cache.mu.RLock()
	activity := a.cache.threads[2].activity
	snippet := a.cache.threads[2].snippet
	a.cache.mu.RUnlock()
	if activity != 1000 || snippet != "newest" {
		t.Fatalf("history changed thread state: activity=%d snippet=%q", activity, snippet)
	}
}

func TestRegularHistoryOpAsynchronousRows(t *testing.T) {
	a, fake := newHistoryRegularApp(t)
	handler := a.handleEvent(fake)
	fake.execute = func(_ int, _ *socket.FetchMessagesTask) (*table.LSTable, error) {
		go func() {
			time.Sleep(10 * time.Millisecond)
			handler(context.Background(), &table.LSTable{LSInsertMessage: []*table.LSInsertMessage{
				{ThreadKey: 2, MessageId: "m80", SenderId: 2, Text: "async", TimestampMs: 800},
				{ThreadKey: 2, MessageId: "m100", SenderId: 2, Text: "stale", TimestampMs: 1},
			}})
			handler(context.Background(), historyRegularPage(2, 800, "m80", false))
		}()
		return &table.LSTable{}, nil
	}
	result, err := a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("async result = %#v, %v", result, err)
	}
	messages := a.cache.messages(2)
	if len(messages) != 2 || messages[1].ID != "m100" || messages[1].Text != "newest" {
		t.Fatalf("split async rows changed the newest message: %#v", messages)
	}
	if result, err = a.loadOlderHistory(context.Background(), 2); err != nil || result.Status != "end" {
		t.Fatalf("exhausted result = %#v, %v", result, err)
	}
	if got := len(fake.taskList()); got != 1 {
		t.Fatalf("task calls = %d, want 1", got)
	}
}

func TestRegularHistoryOpTimeoutThenRetryKeepsPosition(t *testing.T) {
	a, fake := newHistoryRegularApp(t)
	fake.execute = func(call int, _ *socket.FetchMessagesTask) (*table.LSTable, error) {
		if call == 1 {
			return &table.LSTable{}, nil
		}
		return historyRegularPage(2, 900, "m90", false,
			&table.LSInsertMessage{ThreadKey: 2, MessageId: "m90", SenderId: 2, Text: "retry", TimestampMs: 900},
		), nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	if _, err := a.loadOlderHistory(ctx, 2); err == nil {
		t.Fatal("timeout unexpectedly succeeded")
	}
	result, err := a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "loaded" || result.Added != 1 {
		t.Fatalf("retry result = %#v, %v", result, err)
	}
	tasks := fake.taskList()
	if len(tasks) != 2 {
		t.Fatalf("tasks = %d, want 2", len(tasks))
	}
	for _, raw := range tasks {
		task := raw.(*socket.FetchMessagesTask)
		if task.ReferenceTimestampMs != 1000 || task.ReferenceMessageId != "m100" {
			t.Fatalf("retry moved cursor: %#v", task)
		}
	}
}

func TestRegularHistoryOpUpdateExistingRangeEndsEmptyChat(t *testing.T) {
	a, fake := newHistoryRegularApp(t)
	handler := a.handleEvent(fake)
	fake.execute = func(_ int, _ *socket.FetchMessagesTask) (*table.LSTable, error) {
		go handler(context.Background(), &table.LSTable{LSUpdateExistingMessageRange: []*table.LSUpdateExistingMessageRange{{
			ThreadKey: 2, TimestampMS: 1000, UnknownBool2: true,
		}}})
		return nil, nil
	}
	result, err := a.loadOlderHistory(context.Background(), 2)
	if err != nil || result.Status != "end" {
		t.Fatalf("result = %#v, %v", result, err)
	}
}

func TestRegularHistoryOpSerializesPerThread(t *testing.T) {
	a, fake := newHistoryRegularApp(t)
	var mu sync.Mutex
	active := 0
	maxActive := 0
	fake.execute = func(call int, _ *socket.FetchMessagesTask) (*table.LSTable, error) {
		mu.Lock()
		active++
		if active > maxActive {
			maxActive = active
		}
		mu.Unlock()
		time.Sleep(15 * time.Millisecond)
		mu.Lock()
		active--
		mu.Unlock()
		if call == 1 {
			return historyRegularPage(2, 900, "m90", true,
				&table.LSInsertMessage{ThreadKey: 2, MessageId: "m90", SenderId: 2, Text: "first", TimestampMs: 900},
			), nil
		}
		return historyRegularPage(2, 800, "m80", false,
			&table.LSInsertMessage{ThreadKey: 2, MessageId: "m80", SenderId: 2, Text: "second", TimestampMs: 800},
		), nil
	}

	var wg sync.WaitGroup
	errs := make(chan error, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := a.loadOlderHistory(context.Background(), 2)
			errs <- err
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatal(err)
		}
	}
	mu.Lock()
	if maxActive != 1 {
		t.Fatalf("concurrent requests = %d, want 1", maxActive)
	}
	mu.Unlock()
	tasks := fake.taskList()
	gotReferences := []int64{tasks[0].(*socket.FetchMessagesTask).ReferenceTimestampMs, tasks[1].(*socket.FetchMessagesTask).ReferenceTimestampMs}
	if !reflect.DeepEqual(gotReferences, []int64{1000, 900}) {
		t.Fatalf("request references = %v", gotReferences)
	}
}
