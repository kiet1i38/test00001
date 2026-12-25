package main

import (
	"bytes"
	"context"
	"errors"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix"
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
	token    string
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
	if len(messages) != 1 || messages[0].Sender != "You" || messages[0].Text != "hello" ||
		messages[0].ID == "" || !messages[0].FromMe {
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
	if len(messages) != 1 || messages[0].Sender != "You" || messages[0].Text != "hello" ||
		messages[0].ID != "mid.$confirmed" || !messages[0].FromMe || messages[0].TimestampMs <= 0 {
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
	if err != nil || len(messages) != 1 || messages[0] != (message{Sender: "Alice", Text: "history", ID: "m1", TimestampMs: 10}) {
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

type routerTestGroupCall struct {
	threadID int64
	group    bool
}

type routerTestAttachmentCall struct {
	threadID int64
	path     string
	image    bool
}

type routerTestDownloadCall struct {
	threadID  int64
	messageID string
}

type routerTestConfirmedEncrypted struct {
	groupCalls      []routerTestGroupCall
	textCalls       []routerTestEncryptedCall
	textID          string
	textErr         error
	attachmentCalls []routerTestAttachmentCall
	attachmentID    string
	attachmentErr   error
	hasCalls        []routerTestDownloadCall
	attachments     map[string]bool
	hasAttachment   bool
	downloadCalls   []routerTestDownloadCall
	data            []byte
	downloadErr     error
}

func (f *routerTestConfirmedEncrypted) Close() {}

func (f *routerTestConfirmedEncrypted) SetGroup(threadID int64, group bool) {
	f.groupCalls = append(f.groupCalls, routerTestGroupCall{threadID: threadID, group: group})
}

func (f *routerTestConfirmedEncrypted) SendText(_ context.Context, threadID int64, text, summonToken string) (string, error) {
	f.textCalls = append(f.textCalls, routerTestEncryptedCall{threadID: threadID, text: text, token: summonToken})
	return f.textID, f.textErr
}

func (f *routerTestConfirmedEncrypted) SendAttachment(_ context.Context, threadID int64, path string, image bool) (string, error) {
	f.attachmentCalls = append(f.attachmentCalls, routerTestAttachmentCall{threadID: threadID, path: path, image: image})
	return f.attachmentID, f.attachmentErr
}

func (f *routerTestConfirmedEncrypted) HasAttachment(threadID int64, messageID string) bool {
	f.hasCalls = append(f.hasCalls, routerTestDownloadCall{threadID: threadID, messageID: messageID})
	if f.attachments != nil {
		return f.attachments[messageID]
	}
	return f.hasAttachment
}

func (f *routerTestConfirmedEncrypted) DownloadAttachment(_ context.Context, threadID int64, messageID string) ([]byte, error) {
	f.downloadCalls = append(f.downloadCalls, routerTestDownloadCall{threadID: threadID, messageID: messageID})
	return f.data, f.downloadErr
}

func TestSendEncryptedUsesConfirmedIDAndKnownGroup(t *testing.T) {
	tests := []struct {
		name       string
		threadType table.ThreadType
		group      bool
	}{
		{name: "group", threadType: table.ENCRYPTED_OVER_WA_GROUP, group: true},
		{name: "direct", threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, group: false},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newRouterTestApp(t, routerTestThread(99, test.threadType))
			encrypted := &routerTestConfirmedEncrypted{textID: "confirmed-id"}
			lightspeed := &routerTestLightspeed{}
			a.encrypted = encrypted
			a.lightspeed = lightspeed
			if err := a.send(context.Background(), 99, "hello"); err != nil {
				t.Fatalf("send: %v", err)
			}
			if len(encrypted.groupCalls) != 1 || encrypted.groupCalls[0] != (routerTestGroupCall{threadID: 99, group: test.group}) {
				t.Fatalf("unexpected group calls: %#v", encrypted.groupCalls)
			}
			if len(encrypted.textCalls) != 1 || encrypted.textCalls[0] != (routerTestEncryptedCall{threadID: 99, text: "hello"}) {
				t.Fatalf("unexpected text calls: %#v", encrypted.textCalls)
			}
			if len(lightspeed.tasks) != 0 {
				t.Fatal("confirmed encrypted send used Lightspeed")
			}
			a.cache.mu.RLock()
			msg := a.cache.messagesByThread[99]["confirmed-id"]
			a.cache.mu.RUnlock()
			if msg == nil || msg.local {
				t.Fatalf("confirmed ID was not cached correctly: %#v", msg)
			}
		})
	}
}

func TestSendEncryptedRequiresConfirmedID(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	encrypted := &routerTestConfirmedEncrypted{}
	a.encrypted = encrypted
	a.lightspeed = &routerTestLightspeed{}
	if err := a.send(context.Background(), 99, "hello"); err == nil || !strings.Contains(err.Error(), "no confirmed message ID") {
		t.Fatalf("expected missing confirmation error, got %v", err)
	}
	if messages := a.cache.messages(99); len(messages) != 0 {
		t.Fatalf("unconfirmed message was cached: %#v", messages)
	}
}

func TestSendEncryptedRejectsUnknownTypeBeforeSend(t *testing.T) {
	a := newRouterTestApp(t, &table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: 99, ThreadType: table.COMMUNITY_GROUP, FolderName: "e2ee_cutover",
	}}})
	encrypted := &routerTestConfirmedEncrypted{textID: "should-not-send"}
	a.encrypted = encrypted
	if err := a.send(context.Background(), 99, "hello"); err == nil || !strings.Contains(err.Error(), "unsupported") {
		t.Fatalf("expected unsupported type error, got %v", err)
	}
	if len(encrypted.groupCalls) != 0 || len(encrypted.textCalls) != 0 {
		t.Fatalf("unknown type reached encrypted sender: %#v %#v", encrypted.groupCalls, encrypted.textCalls)
	}
}

func TestMessagesEncryptedAttachmentUsesRealMessageID(t *testing.T) {
	a := newRouterTestApp(t, &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice"}},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		}},
	})
	a.cache.putEncryptedMessage(99, 2, "plain-id", "hello", 100)
	a.cache.putEncryptedMessage(99, 2, "real-media-id", "Shared an image: photo.png", 200)
	encrypted := &routerTestConfirmedEncrypted{attachments: map[string]bool{"real-media-id": true}}
	a.encrypted = encrypted

	messages, err := a.messages(context.Background(), 99)
	if err != nil {
		t.Fatalf("messages: %v", err)
	}
	if len(messages) != 2 || messages[0].AttachmentID != "" || messages[1].AttachmentID != "real-media-id" {
		t.Fatalf("unexpected attachment IDs: %#v", messages)
	}
	if messages[1].Sender != "Alice" || messages[1].Text != "Shared an image: photo.png" {
		t.Fatalf("media sender or description changed: %#v", messages[1])
	}
	if len(encrypted.hasCalls) != 2 || encrypted.hasCalls[1] != (routerTestDownloadCall{threadID: 99, messageID: "real-media-id"}) {
		t.Fatalf("HasAttachment did not receive real message IDs: %#v", encrypted.hasCalls)
	}
}

func TestRunMainRejectsUnknownArgsWithoutEchoingThem(t *testing.T) {
	tests := []struct {
		name string
		args []string
	}{
		{name: "unknown flag", args: []string{"--bogus"}},
		{name: "positional command", args: []string{"restore"}},
		{name: "secret bearing flag", args: []string{"--pin", "0000"}},
		{name: "restore with extra arg", args: []string{"--restore", "extra"}},
		{name: "repeated restore", args: []string{"--restore", "--restore"}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			var stderr bytes.Buffer
			if code := runMain(test.args, &stderr); code != 2 {
				t.Fatalf("runMain(%q) = %d, want 2", test.args, code)
			}
			// The rejection must be the generic usage line only: no argument
			// text is echoed back, so secrets passed by mistake stay secret.
			if out := stderr.String(); out != "usage: m-tui-protocol [--restore]\n" {
				t.Fatalf("unexpected rejection output for %q: %q", test.args, out)
			}
		})
	}
}

func TestClaimHistoryOpenOncePerSession(t *testing.T) {
	a := newApp()
	t.Cleanup(a.cancel)
	if !a.claimHistoryOpen(99) {
		t.Fatal("first claim was rejected")
	}
	if a.claimHistoryOpen(99) {
		t.Fatal("second claim for the same thread was accepted")
	}
	if !a.claimHistoryOpen(100) {
		t.Fatal("claim for a different thread was rejected")
	}
}

func TestMessagesEncryptedTypedNilTransportIsUnavailable(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	var ec *encryptedClient
	a.encrypted = ec
	if _, err := a.messages(context.Background(), 99); err == nil || !strings.Contains(err.Error(), "unavailable") {
		t.Fatalf("expected unavailable error for typed nil transport, got %v", err)
	}
}

func TestMessagesEncryptedPeerDoubleDoesNotClaimHistory(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	a.encrypted = &routerTestConfirmedEncrypted{}
	if _, err := a.messages(context.Background(), 99); err != nil {
		t.Fatalf("messages: %v", err)
	}
	if !a.claimHistoryOpen(99) {
		t.Fatal("non-*encryptedClient transport consumed the history attempt")
	}
}

func TestHandleEventIgnoresTypedNilEvents(t *testing.T) {
	a := newApp()
	t.Cleanup(a.cancel)
	handler := a.handleEvent(nil)
	var tbl *table.LSTable
	var perm *messagix.PermanentErrorEvent
	var conn *messagix.ConnectedEvent
	handler(context.Background(), tbl)
	handler(context.Background(), perm)
	handler(context.Background(), conn)
	handler(context.Background(), nil)
}
