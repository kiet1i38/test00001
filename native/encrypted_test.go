package main

import (
	"context"
	"strconv"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/store"
	waTypes "go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
)

func TestEncryptedClientSetGroupPreservesLearnedJIDAndRejectsConflicts(t *testing.T) {
	ec := &encryptedClient{}
	ec.SetGroup(12345, true)
	jid, err := ec.threadJID(12345)
	if err != nil || jid.Server != waTypes.GroupServer {
		t.Fatalf("configured group JID = %#v, %v; want group server", jid, err)
	}

	ec.rememberEncryptedThread(waTypes.JID{User: "23456", Server: waTypes.MessengerServer})
	ec.SetGroup(23456, true)
	if _, err = ec.threadJID(23456); err == nil {
		t.Fatal("conflicting learned direct JID was not rejected")
	}
	ec.threadsMu.RLock()
	learned := ec.threads[23456]
	ec.threadsMu.RUnlock()
	if learned.Server != waTypes.MessengerServer {
		t.Fatalf("SetGroup overrode learned JID: %#v", learned)
	}
	if _, err = ec.SendText(context.Background(), 23456, "must not send", ""); err == nil {
		t.Fatal("SendText unexpectedly accepted a conflicting thread JID")
	}

	ec.SetGroup(34567, true)
	ec.rememberEncryptedThread(waTypes.JID{User: "34567", Server: waTypes.MessengerServer})
	if _, err = ec.threadJID(34567); err == nil {
		t.Fatal("conflicting learned JID did not conflict with configured group")
	}
	ec.threadsMu.RLock()
	configured := ec.threads[34567]
	ec.threadsMu.RUnlock()
	if configured.Server != waTypes.GroupServer {
		t.Fatalf("learned event overrode configured group JID: %#v", configured)
	}

	ec.SetGroup(45678, false)
	ec.rememberEncryptedThread(waTypes.JID{User: "45678", Server: waTypes.DefaultUserServer})
	if _, err = ec.threadJID(45678); err != nil {
		t.Fatalf("equivalent direct JID servers conflicts: %v", err)
	}
}

func TestConvertEncryptedIncomingMessageMedia(t *testing.T) {
	tests := []struct {
		name      string
		message   *waConsumerApplication.ConsumerApplication
		wantText  string
		wantName  string
		wantImage bool
	}{
		{
			name:      "image",
			message:   makeTestImageMessage(t, "image/jpeg", 800, 600, 1024),
			wantText:  "Shared an image: image.jpg",
			wantName:  "image.jpg",
			wantImage: true,
		},
		{
			name:     "document",
			message:  makeTestDocumentMessage(t, "report.pdf", "application/pdf", 1024),
			wantText: "Shared a file: report.pdf",
			wantName: "report.pdf",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			evt := encryptedTestEvent(test.message)
			evt.Info.ID = "media-message-id"
			converted, media, err := convertEncryptedIncomingMessage(evt)
			if err != nil {
				t.Fatalf("convertEncryptedIncomingMessage returned error: %v", err)
			}
			if media == nil {
				t.Fatal("convertEncryptedIncomingMessage returned no media reference")
			}
			if converted.messageID != evt.Info.ID || converted.text != test.wantText {
				t.Fatalf("unexpected converted message: %#v", converted)
			}
			if media.Name != test.wantName || media.Image != test.wantImage {
				t.Fatalf("unexpected media reference: %#v", media)
			}
		})
	}
}

func TestEncryptedClientHandleEventStoresMediaWithSameMessageID(t *testing.T) {
	evt := encryptedTestEvent(makeTestDocumentMessage(t, "report.pdf", "application/pdf", 1024))
	evt.Info.ID = "document-message-id"
	calls := 0
	var gotThreadID, gotSenderID, gotTimestamp int64
	var gotMessageID, gotText string
	ec := &encryptedClient{onMessage: func(threadID, senderID int64, messageID, text string, timestampMS int64) {
		calls++
		gotThreadID = threadID
		gotSenderID = senderID
		gotMessageID = messageID
		gotText = text
		gotTimestamp = timestampMS
	}}
	ec.handleEvent(evt)
	if calls != 1 {
		t.Fatalf("onMessage calls = %d; want 1", calls)
	}
	if gotThreadID != 12345 || gotSenderID != 67890 || gotMessageID != evt.Info.ID ||
		gotText != "Shared a file: report.pdf" || gotTimestamp != 1700000000123 {
		t.Fatalf("unexpected callback: thread=%d sender=%d id=%q text=%q timestamp=%d",
			gotThreadID, gotSenderID, gotMessageID, gotText, gotTimestamp)
	}
	if !ec.HasAttachment(12345, evt.Info.ID) {
		t.Fatal("incoming attachment was not stored under its thread and message ID")
	}
	if ec.HasAttachment(67890, evt.Info.ID) || ec.HasAttachment(12345, "another-id") {
		t.Fatal("attachment lookup ignored part of its thread/message key")
	}
}

func TestEncryptedClientLabelsViewOnceMedia(t *testing.T) {
	image := makeTestImageMessage(t, "image/png", 400, 400, 1024).GetPayload().GetContent().GetImageMessage()
	message := encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ViewOnceMessage{
			ViewOnceMessage: &waConsumerApplication.ConsumerApplication_ViewOnceMessage{
				ViewOnceContent: &waConsumerApplication.ConsumerApplication_ViewOnceMessage_ImageMessage{
					ImageMessage: image,
				},
			},
		},
	})
	evt := encryptedTestEvent(message)
	converted, media, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("view-once conversion returned error: %v", err)
	}
	if media != nil {
		t.Fatalf("view-once conversion returned media: %#v", media)
	}
	if converted.text != "[View-once photo: open in Messenger]" {
		t.Fatalf("view-once text = %q", converted.text)
	}

	calls := 0
	gotText := ""
	ec := &encryptedClient{onMessage: func(threadID, senderID int64, messageID, text string, timestampMS int64) {
		calls++
		gotText = text
	}}
	ec.handleEvent(evt)
	if calls != 1 {
		t.Fatalf("view-once message triggered %d callbacks; want 1", calls)
	}
	if gotText != "[View-once photo: open in Messenger]" {
		t.Fatalf("view-once callback text = %q", gotText)
	}
	if ec.HasAttachment(12345, evt.Info.ID) {
		t.Fatal("view-once media was stored")
	}
	if _, err := ec.DownloadAttachment(context.Background(), 12345, evt.Info.ID); err == nil {
		t.Fatal("view-once media download unexpectedly succeeded")
	}
}

func TestEncryptedClientAttachmentStoreIsKeyedAndBounded(t *testing.T) {
	keyed := &encryptedClient{}
	keyed.storeEncryptedAttachment(1, "shared-id", &mediaRef{Name: "first"})
	keyed.storeEncryptedAttachment(2, "shared-id", &mediaRef{Name: "second"})
	keyed.storeEncryptedAttachment(1, "shared-id", &mediaRef{Name: "updated"})
	if len(keyed.attachments) != 2 || len(keyed.attachmentOrder) != 2 {
		t.Fatalf("duplicate attachment changed store size: map=%d order=%d",
			len(keyed.attachments), len(keyed.attachmentOrder))
	}
	first := keyed.attachments[encryptedAttachmentKey{threadID: 1, messageID: "shared-id"}]
	second := keyed.attachments[encryptedAttachmentKey{threadID: 2, messageID: "shared-id"}]
	if first == nil || first.Name != "updated" || second == nil || second.Name != "second" {
		t.Fatalf("attachment keys were not independent: first=%#v second=%#v", first, second)
	}

	bounded := &encryptedClient{}
	for i := 0; i <= maxEncryptedAttachments; i++ {
		bounded.storeEncryptedAttachment(99, strconv.Itoa(i), &mediaRef{Name: strconv.Itoa(i)})
	}
	if len(bounded.attachments) != maxEncryptedAttachments || len(bounded.attachmentOrder) != maxEncryptedAttachments {
		t.Fatalf("attachment store exceeded bound: map=%d order=%d",
			len(bounded.attachments), len(bounded.attachmentOrder))
	}
	if bounded.HasAttachment(99, "0") {
		t.Fatal("oldest attachment was not evicted")
	}
	if !bounded.HasAttachment(99, "1") || !bounded.HasAttachment(99, strconv.Itoa(maxEncryptedAttachments)) {
		t.Fatal("newer attachments were incorrectly evicted")
	}
}

func TestEncryptedClientDownloadAttachmentRejectsUnknownReference(t *testing.T) {
	ec := &encryptedClient{}
	if _, err := ec.DownloadAttachment(context.Background(), 1, "missing"); err == nil {
		t.Fatal("unknown attachment download unexpectedly succeeded")
	}
}

func TestEncryptedClientCloseFromMessageCallbackDoesNotDeadlock(t *testing.T) {
	done := make(chan struct{})
	var ec *encryptedClient
	ec = &encryptedClient{onMessage: func(threadID, senderID int64, messageID, text string, timestampMS int64) {
		ec.Close()
		close(done)
	}}
	go ec.handleEvent(encryptedTestEvent(newEncryptedTextMessage("hello", "")))
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("Close deadlocked when called from onMessage")
	}
	ec.Close()
	if !ec.isClosed() {
		t.Fatal("client is not marked closed")
	}
}

func TestEncryptedClientCloseCancelsOperations(t *testing.T) {
	runCtx, cancel := context.WithCancel(context.Background())
	defer cancel()
	client := whatsmeow.NewClient(&store.Device{ID: &waTypes.JID{
		User: "12345", Device: 1, Server: waTypes.MessengerServer,
	}}, waLog.Noop)
	ec := &encryptedClient{client: client, runCtx: runCtx, cancel: cancel}
	ec.storeEncryptedAttachment(1, "message-id", &mediaRef{Name: "file"})
	opCtx, _, done, err := ec.beginOperation(context.Background())
	if err != nil {
		t.Fatalf("beginOperation returned error: %v", err)
	}
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(done) }
	defer release()
	operationDone := make(chan struct{})
	go func() {
		<-opCtx.Done()
		release()
		close(operationDone)
	}()

	closeDone := make(chan struct{})
	go func() {
		ec.Close()
		close(closeDone)
	}()
	select {
	case <-closeDone:
	case <-time.After(2 * time.Second):
		t.Fatal("Close did not cancel and drain the active operation")
	}
	select {
	case <-operationDone:
	default:
		t.Fatal("Close returned before the active operation finished")
	}
	if opCtx.Err() == nil {
		t.Fatal("operation context was not canceled")
	}
	if ec.HasAttachment(1, "message-id") {
		t.Fatal("Close did not clear attachment references")
	}
	if _, _, _, err = ec.beginOperation(context.Background()); err == nil {
		t.Fatal("new operation unexpectedly started after Close")
	}
}

func TestEncryptedConnectionReadyRejectsDisconnectedClient(t *testing.T) {
	client := whatsmeow.NewClient(&store.Device{ID: &waTypes.JID{
		User: "12345", Device: 1, Server: waTypes.MessengerServer,
	}}, waLog.Noop)
	if err := encryptedConnectionReady(client); err == nil {
		t.Fatal("disconnected client unexpectedly passed connection validation")
	}
}
