package main

import (
	"context"
	"errors"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

type routerTestLightspeed struct {
	tasks     []socket.Task
	execute   func([]socket.Task) (*table.LSTable, error)
	response  *table.LSTable
	err       error
	waitErr   error
	waitCalls int
	posts     int
}

func (f *routerTestLightspeed) ExecuteTasks(_ context.Context, tasks ...socket.Task) (*table.LSTable, error) {
	f.tasks = append(f.tasks, tasks...)
	if f.execute != nil {
		return f.execute(tasks)
	}
	return f.response, f.err
}

func (f *routerTestLightspeed) WaitUntilCanSendMessages(_ context.Context, _ time.Duration) error {
	f.waitCalls++
	return f.waitErr
}

func (f *routerTestLightspeed) PostHandlePublishResponse(_ *table.LSTable) {
	f.posts++
}

type routerTestEncryptedCall struct {
	threadID int64
	text     string
}

type routerTestEncrypted struct {
	calls  []routerTestEncryptedCall
	err    error
	closed bool
}

func (f *routerTestEncrypted) Send(_ context.Context, threadID int64, text string) error {
	f.calls = append(f.calls, routerTestEncryptedCall{threadID: threadID, text: text})
	return f.err
}

func (f *routerTestEncrypted) Close() {
	f.closed = true
}

func newRouterTestApp(t *testing.T, tbl *table.LSTable) *app {
	t.Helper()
	a := newApp()
	t.Cleanup(a.cancel)
	a.started = true
	a.cache.setSelfID(1)
	a.cache.ingest(tbl)
	return a
}

func routerTestThread(threadID int64, threadType table.ThreadType) *table.LSTable {
	return &table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: threadID, ThreadType: threadType, FolderName: "inbox",
	}}}
}

func TestAsEncryptedTransportRejectsTypedNil(t *testing.T) {
	var client *encryptedClient
	if transport := asEncryptedTransport(client); transport != nil {
		t.Fatalf("typed nil became a non-nil interface: %#v", transport)
	}
}

func TestSendEncryptedUsesOnlyPeerTransport(t *testing.T) {
	a := newRouterTestApp(t, &table.LSTable{
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
			ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		}},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 55, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		}},
	})
	lightspeed := &routerTestLightspeed{}
	encrypted := &routerTestEncrypted{}
	a.lightspeed = lightspeed
	a.encrypted = encrypted

	if err := a.send(context.Background(), 99, "hello"); err != nil {
		t.Fatalf("encrypted send returned error: %v", err)
	}
	if len(encrypted.calls) != 1 || encrypted.calls[0] != (routerTestEncryptedCall{threadID: 99, text: "hello"}) {
		t.Fatalf("unexpected encrypted calls: %#v", encrypted.calls)
	}
	if len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
		t.Fatalf("encrypted send downgraded to Lightspeed: %#v", lightspeed.tasks)
	}
	messages := a.cache.messages(99)
	if len(messages) != 1 || messages[0] != (message{Sender: "You", Text: "hello"}) {
		t.Fatalf("outgoing encrypted message missing: %#v", messages)
	}
}

func TestSendEncryptedUnavailableNeverFallsBack(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	lightspeed := &routerTestLightspeed{}
	a.lightspeed = lightspeed
	a.encryptedErr = "safe encrypted setup failure"

	err := a.send(context.Background(), 99, "hello")
	if err == nil || !strings.Contains(err.Error(), "safe encrypted setup failure") {
		t.Fatalf("expected retained encrypted failure, got %v", err)
	}
	if len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
		t.Fatal("unavailable encrypted transport fell back to Lightspeed")
	}
}

func TestSendRejectsUnknownRecipientWithoutTransportCalls(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	lightspeed := &routerTestLightspeed{}
	encrypted := &routerTestEncrypted{}
	a.lightspeed = lightspeed
	a.encrypted = encrypted
	if err := a.send(context.Background(), 999, "hello"); err == nil || !strings.Contains(err.Error(), "unknown recipient") {
		t.Fatalf("expected unknown recipient error, got %v", err)
	}
	if len(lightspeed.tasks) != 0 || len(encrypted.calls) != 0 {
		t.Fatal("unknown recipient reached a transport")
	}
}

func TestSendLightspeedUsesTextTaskAndRequiresConfirmation(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	lightspeed := &routerTestLightspeed{}
	lightspeed.execute = func(tasks []socket.Task) (*table.LSTable, error) {
		task := tasks[0].(*socket.SendMessageTask)
		return &table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{
			OfflineThreadingId: strconv.FormatInt(task.Otid, 10), MessageId: "mid.$confirmed",
		}}}, nil
	}
	a.lightspeed = lightspeed

	if err := a.send(context.Background(), 2, "hello"); err != nil {
		t.Fatalf("confirmed send returned error: %v", err)
	}
	if lightspeed.waitCalls != 1 || len(lightspeed.tasks) != 1 {
		t.Fatalf("unexpected send calls: wait %d tasks %d", lightspeed.waitCalls, len(lightspeed.tasks))
	}
	task := lightspeed.tasks[0].(*socket.SendMessageTask)
	if task.ThreadId != 2 || task.Text != "hello" || task.SendType != table.TEXT ||
		task.Source != table.MESSENGER_INBOX_IN_THREAD || task.InitiatingSource != table.FACEBOOK_INBOX ||
		task.SyncGroup != 1 || task.Otid <= 0 {
		t.Fatalf("invalid Lightspeed text task: %#v", task)
	}
	messages := a.cache.messages(2)
	if len(messages) != 1 || messages[0] != (message{Sender: "You", Text: "hello"}) {
		t.Fatalf("confirmed outgoing message missing: %#v", messages)
	}
}

func TestSendLightspeedDoesNotRetryUnconfirmedSend(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	lightspeed := &routerTestLightspeed{response: &table.LSTable{}}
	a.lightspeed = lightspeed
	err := a.send(context.Background(), 2, "hello")
	if err == nil || !strings.Contains(err.Error(), "did not confirm") {
		t.Fatalf("expected unconfirmed send error, got %v", err)
	}
	if len(lightspeed.tasks) != 1 {
		t.Fatalf("unconfirmed send was retried %d times", len(lightspeed.tasks)-1)
	}
	if messages := a.cache.messages(2); len(messages) != 0 {
		t.Fatalf("unconfirmed message was cached as sent: %#v", messages)
	}
}

func TestMessagesFetchesKnownPlaintextThreadOnlyWhenCacheEmpty(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	lightspeed := &routerTestLightspeed{response: &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice"}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "m1", SenderId: 2, Text: "history", TimestampMs: 10,
		}},
	}}
	a.lightspeed = lightspeed
	messages, err := a.messages(context.Background(), 2)
	if err != nil || len(messages) != 1 || messages[0] != (message{Sender: "Alice", Text: "history"}) {
		t.Fatalf("unexpected history response: %#v, %v", messages, err)
	}
	if len(lightspeed.tasks) != 1 {
		t.Fatalf("got %d history tasks, want 1", len(lightspeed.tasks))
	}
	if _, ok := lightspeed.tasks[0].(*socket.CreateThreadTask); !ok {
		t.Fatalf("unexpected history task type %T", lightspeed.tasks[0])
	}
	if _, err := a.messages(context.Background(), 2); err != nil {
		t.Fatal(err)
	}
	if len(lightspeed.tasks) != 1 {
		t.Fatal("cached history triggered a duplicate fetch")
	}
}

func TestConfirmedMessageIDFailures(t *testing.T) {
	const otid = int64(12345)
	offlineID := strconv.FormatInt(otid, 10)
	tests := []struct {
		name string
		tbl  *table.LSTable
		want error
	}{
		{name: "nil", tbl: nil, want: errSendUnconfirmed},
		{name: "empty", tbl: &table.LSTable{}, want: errSendUnconfirmed},
		{name: "wrong otid", tbl: &table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{OfflineThreadingId: "wrong", MessageId: "id"}}}, want: errSendUnconfirmed},
		{name: "rejected", tbl: &table.LSTable{LSMarkOptimisticMessageFailed: []*table.LSMarkOptimisticMessageFailed{{OTID: offlineID}}}, want: errSendRejected},
		{name: "failed task", tbl: &table.LSTable{LSHandleFailedTask: []*table.LSHandleFailedTask{{OTID: offlineID}}}, want: errSendUnconfirmed},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			if _, err := confirmedMessageID(test.tbl, otid); !errors.Is(err, test.want) {
				t.Fatalf("got error %v, want %v", err, test.want)
			}
		})
	}
}
