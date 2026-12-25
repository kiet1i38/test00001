package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupCommon"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupMessage"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

type historyTestFetchCall struct {
	device      *securehistory.Device
	threadID    string
	before      bool
	timestampMS int64
	count       int
}

type historyTestFetcher struct {
	page  *securehistory.MessageRange
	err   error
	calls []historyTestFetchCall
}

func (f *historyTestFetcher) FetchMessages(
	_ context.Context,
	device *securehistory.Device,
	threadID string,
	before bool,
	timestampMS int64,
	count int,
) (*securehistory.MessageRange, error) {
	f.calls = append(f.calls, historyTestFetchCall{
		device: device, threadID: threadID, before: before, timestampMS: timestampMS, count: count,
	})
	return f.page, f.err
}

func historyTestApp(t *testing.T, threadID int64, threadType table.ThreadType) (*app, threadSnapshot) {
	t.Helper()
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache.setSelfID(999)
	a.cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: threadID, ThreadType: threadType, FolderName: "inbox",
	}}})
	thread, ok := a.cache.thread(threadID)
	if !ok {
		t.Fatalf("test thread %d was not cached", threadID)
	}
	return a, thread
}

func historyTestConsumer(content *waConsumerApplication.ConsumerApplication_Content) *waConsumerApplication.ConsumerApplication {
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{Content: content},
		},
	}
}

func historyTestRevoke(target string) *waConsumerApplication.ConsumerApplication {
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_ApplicationData{
				ApplicationData: &waConsumerApplication.ConsumerApplication_ApplicationData{
					ApplicationContent: &waConsumerApplication.ConsumerApplication_ApplicationData_Revoke{
						Revoke: &waConsumerApplication.ConsumerApplication_RevokeMessage{
							Key: &waCommon.MessageKey{ID: proto.String(target)},
						},
					},
				},
			},
		},
	}
}

func historyTestDecrypted(
	t *testing.T,
	consumer *waConsumerApplication.ConsumerApplication,
	messageID string,
	senderID string,
	timestampMS int64,
) *securehistory.DecryptedProtobuf {
	t.Helper()
	subprotocol := &waMsgApplication.MessageApplication_SubProtocolPayload_ConsumerMessage{}
	if err := subprotocol.Set(consumer); err != nil {
		t.Fatalf("marshal consumer subprotocol: %v", err)
	}
	application, err := proto.Marshal(&waMsgApplication.MessageApplication{
		Payload: &waMsgApplication.MessageApplication_Payload{
			Content: &waMsgApplication.MessageApplication_Payload_SubProtocol{
				SubProtocol: &waMsgApplication.MessageApplication_SubProtocolPayload{SubProtocol: subprotocol},
			},
		},
	})
	if err != nil {
		t.Fatalf("marshal Messenger application: %v", err)
	}
	return &securehistory.DecryptedProtobuf{
		TimestampMS: timestampMS,
		Message: &waArmadilloBackupMessage.BackupMessage{
			Metadata: &waArmadilloBackupCommon.Metadata{
				SenderID: proto.String(senderID), MessageID: proto.String(messageID), TimestampMS: proto.Int64(timestampMS),
			},
			Payload: &waArmadilloBackupMessage.BackupMessage_EncryptedTransportMessage{
				EncryptedTransportMessage: application,
			},
		},
	}
}

func historyTestPage(t *testing.T, messages ...*securehistory.DecryptedProtobuf) *securehistory.MessageRange {
	t.Helper()
	archived := make([]map[string]any, 0, len(messages))
	for i, message := range messages {
		encoded, err := proto.Marshal(message.Message)
		if err != nil {
			t.Fatalf("marshal backup message: %v", err)
		}
		archived = append(archived, map[string]any{
			"otid": fmt.Sprintf("archive-%d", i),
			"protobuf_stanzas": map[string]any{
				"top_level_protobuf_unencrypted": map[string]any{
					"unencrypted_protobuf":  base64.StdEncoding.EncodeToString(encoded),
					"protobuf_timestamp_ms": strconv.FormatInt(message.TimestampMS, 10),
				},
			},
		})
	}
	raw, err := json.Marshal(map[string]any{"encrypted_messages": archived})
	if err != nil {
		t.Fatalf("marshal archive fixture: %v", err)
	}
	var page securehistory.MessageRange
	if err = json.Unmarshal(raw, &page); err != nil {
		t.Fatalf("unmarshal archive fixture: %v", err)
	}
	return &page
}

func historyTestCachedMessage(a *app, threadID int64, messageID string) (cachedMessage, bool) {
	a.cache.mu.RLock()
	defer a.cache.mu.RUnlock()
	message := a.cache.messagesByThread[threadID][messageID]
	if message == nil {
		return cachedMessage{}, false
	}
	return *message, true
}

func TestReadHistoryPageDecryptsTextWithCorrectMetadata(t *testing.T) {
	const (
		threadID    = int64(12345)
		senderID    = int64(67890)
		timestampMS = int64(1700000000123)
	)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	decrypted := historyTestDecrypted(t, newEncryptedTextMessage("hello", ""), "mid.$real", "67890", timestampMS)
	decrypted.Message.Metadata.TimestampMS = proto.Int64(7)
	fetcher := &historyTestFetcher{page: historyTestPage(t, decrypted)}
	device := &securehistory.Device{ID: "history-device"}
	encrypted := &encryptedClient{}
	saveCalls := 0

	err := a.readHistoryPage(context.Background(), thread, fetcher, encrypted, device, 1700000001000,
		func(userID int64, device *securehistory.Device) error {
			saveCalls++
			return nil
		})
	if err != nil {
		t.Fatalf("readHistoryPage returned error: %v", err)
	}
	if len(fetcher.calls) != 1 {
		t.Fatalf("FetchMessages calls = %d; want 1", len(fetcher.calls))
	}
	call := fetcher.calls[0]
	if call.device != device || call.threadID != "12345" || !call.before ||
		call.timestampMS != 1700000001000 || call.count != encryptedHistoryPageSize {
		t.Fatalf("unexpected FetchMessages call: %#v", call)
	}
	if saveCalls != 0 {
		t.Fatalf("saveHistoryDevice calls = %d without epoch edges; want 0", saveCalls)
	}

	message, ok := historyTestCachedMessage(a, threadID, "mid.$real")
	if !ok {
		t.Fatal("decrypted text message was not cached under its metadata message ID")
	}
	if message.threadID != threadID || message.senderID != senderID || message.text != "hello" ||
		message.timestamp != timestampMS || message.fromMe || message.local {
		t.Fatalf("unexpected cached history message: %#v", message)
	}
	if _, exists := historyTestCachedMessage(a, threadID, "archive-0"); exists {
		t.Fatal("archive OTID incorrectly replaced the metadata message ID")
	}
	encrypted.threadsMu.RLock()
	learned := encrypted.threads[threadID]
	encrypted.threadsMu.RUnlock()
	if learned.User != "12345" || learned.Server != waTypes.MessengerServer {
		t.Fatalf("history event learned wrong chat JID: %#v", learned)
	}
}

func TestDecodeEncryptedHistoryMessageGroupAndSelfMetadata(t *testing.T) {
	const timestampMS = int64(1700000000456)
	decrypted := historyTestDecrypted(t, newEncryptedTextMessage("own message", ""), "mid.$self", "999", timestampMS)
	message := &securehistory.DecryptedMessage{ID: "archive-otid", Message: decrypted}
	evt, err := decodeEncryptedHistoryMessage(message, threadSnapshot{id: 54321}, 999, true)
	if err != nil {
		t.Fatalf("decodeEncryptedHistoryMessage returned error: %v", err)
	}
	if evt == nil {
		t.Fatal("decodeEncryptedHistoryMessage returned nil event")
	}
	if evt.Info.Chat.User != "54321" || evt.Info.Chat.Server != waTypes.GroupServer ||
		evt.Info.Sender.User != "999" || evt.Info.Sender.Server != waTypes.MessengerServer ||
		!evt.Info.IsFromMe || !evt.Info.IsGroup || evt.Info.ID != "mid.$self" ||
		evt.Info.Timestamp.UnixMilli() != timestampMS {
		t.Fatalf("unexpected archive event metadata: %#v", evt.Info)
	}
}

func TestReadHistoryPageStoresSupportedMedia(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	consumer := makeTestDocumentMessage(t, "report.pdf", "application/pdf", 1024)
	decrypted := historyTestDecrypted(t, consumer, "document-id", "67890", 1700000000123)
	fetcher := &historyTestFetcher{page: historyTestPage(t, decrypted)}
	encrypted := &encryptedClient{}

	if err := a.readHistoryPage(context.Background(), thread, fetcher, encrypted,
		&securehistory.Device{ID: "history-device"}, 1700000001000, nil); err != nil {
		t.Fatalf("readHistoryPage returned error: %v", err)
	}
	message, ok := historyTestCachedMessage(a, threadID, "document-id")
	if !ok || message.text != "Shared a file: report.pdf" {
		t.Fatalf("unexpected cached media message: %#v, %v", message, ok)
	}
	if !encrypted.HasAttachment(threadID, "document-id") {
		t.Fatal("supported historical media was not registered for download")
	}
}

func TestReadHistoryPageLabelsViewOnceWithoutAttachment(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	image := makeTestImageMessage(t, "image/png", 400, 400, 1024).GetPayload().GetContent().GetImageMessage()
	consumer := historyTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ViewOnceMessage{
			ViewOnceMessage: &waConsumerApplication.ConsumerApplication_ViewOnceMessage{
				ViewOnceContent: &waConsumerApplication.ConsumerApplication_ViewOnceMessage_ImageMessage{ImageMessage: image},
			},
		},
	})
	decrypted := historyTestDecrypted(t, consumer, "view-once-id", "67890", 1700000000123)
	fetcher := &historyTestFetcher{page: historyTestPage(t, decrypted)}
	encrypted := &encryptedClient{}

	if err := a.readHistoryPage(context.Background(), thread, fetcher, encrypted,
		&securehistory.Device{ID: "history-device"}, 1700000001000, nil); err != nil {
		t.Fatalf("readHistoryPage returned error: %v", err)
	}
	message, ok := historyTestCachedMessage(a, threadID, "view-once-id")
	if !ok || message.text != viewOncePhotoLabel {
		t.Fatalf("cached view-once message = %#v, %v; want text %q", message, ok, viewOncePhotoLabel)
	}
	if encrypted.HasAttachment(threadID, "view-once-id") {
		t.Fatal("view-once history media was registered for download")
	}
	a.cache.mu.RLock()
	_, stored := a.cache.encryptedAttachments[encryptedAttachmentKey{threadID: threadID, messageID: "view-once-id"}]
	a.cache.mu.RUnlock()
	if stored {
		t.Fatal("view-once history media was stored in the cache attachment table")
	}
}

func TestDecodeEncryptedHistoryMessageSkipsRevokedContent(t *testing.T) {
	thread := threadSnapshot{id: 12345, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE}
	parent := historyTestDecrypted(t, newEncryptedTextMessage("delete me", ""), "parent-id", "67890", 1000)
	for _, test := range []struct {
		name   string
		target string
		want   bool
	}{
		{name: "matching revoke", target: "parent-id", want: false},
		{name: "empty revoke target", target: "", want: true},
		{name: "unrelated revoke", target: "another-id", want: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			revoke := historyTestDecrypted(t, historyTestRevoke(test.target), "revoke-id", "67890", 1001)
			message := &securehistory.DecryptedMessage{
				ID: "archive-id", Message: parent,
				Supplementals: map[string]*securehistory.DecryptedProtobuf{"revoke": revoke},
			}
			evt, err := decodeEncryptedHistoryMessage(message, thread, 999, false)
			if err != nil {
				t.Fatalf("decodeEncryptedHistoryMessage returned error: %v", err)
			}
			if (evt != nil) != test.want {
				t.Fatalf("event presence = %v; want %v", evt != nil, test.want)
			}
		})
	}
}

func TestReadHistoryPagePreservesLiveAndLocalMessages(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	a.cache.putEncryptedMessage(threadID, 999, "live-id", "live text", 2000)
	a.cache.addOutgoing(threadID, "local-id", "", "local draft", 2001, true)
	messages := []*securehistory.DecryptedProtobuf{
		historyTestDecrypted(t, newEncryptedTextMessage("stale live", ""), "live-id", "67890", 1000),
		historyTestDecrypted(t, newEncryptedTextMessage("stale local", ""), "local-id", "999", 1500),
		historyTestDecrypted(t, newEncryptedTextMessage("history", ""), "history-id", "67890", 1600),
	}
	fetcher := &historyTestFetcher{page: historyTestPage(t, messages...)}

	if err := a.readHistoryPage(context.Background(), thread, fetcher, &encryptedClient{},
		&securehistory.Device{ID: "history-device"}, 3000, nil); err != nil {
		t.Fatalf("readHistoryPage returned error: %v", err)
	}
	live, _ := historyTestCachedMessage(a, threadID, "live-id")
	local, _ := historyTestCachedMessage(a, threadID, "local-id")
	history, ok := historyTestCachedMessage(a, threadID, "history-id")
	if live.text != "live text" || live.senderID != 999 || live.timestamp != 2000 {
		t.Fatalf("live message was overwritten: %#v", live)
	}
	if local.text != "local draft" || !local.local || local.timestamp != 2001 {
		t.Fatalf("local outgoing message was overwritten or rekeyed: %#v", local)
	}
	if !ok || history.text != "history" {
		t.Fatalf("new history message was not inserted: %#v, %v", history, ok)
	}
	a.cache.mu.RLock()
	activity, snippet := a.cache.threads[threadID].activity, a.cache.threads[threadID].snippet
	count := len(a.cache.messagesByThread[threadID])
	a.cache.mu.RUnlock()
	if activity != 2001 || snippet != "local draft" || count != 3 {
		t.Fatalf("history changed live thread state: activity=%d snippet=%q count=%d", activity, snippet, count)
	}
}

func TestReadHistoryPageSkipsUnknownThreadsAndUnenrolledDevices(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	fetcher := &historyTestFetcher{page: &securehistory.MessageRange{}}
	encrypted := &encryptedClient{}
	unknown := thread
	unknown.id = threadID + 1
	if err := a.readHistoryPage(context.Background(), unknown, fetcher, encrypted,
		&securehistory.Device{ID: "history-device"}, 1000, nil); err != nil {
		t.Fatalf("unknown thread returned error: %v", err)
	}
	if err := a.readHistoryPage(context.Background(), thread, fetcher, encrypted, nil, 1000, nil); err != nil {
		t.Fatalf("unenrolled device returned error: %v", err)
	}
	notEncrypted := thread
	notEncrypted.encrypted = false
	if err := a.readHistoryPage(context.Background(), notEncrypted, fetcher, encrypted,
		&securehistory.Device{ID: "history-device"}, 1000, nil); err != nil {
		t.Fatalf("non-encrypted thread returned error: %v", err)
	}
	if len(fetcher.calls) != 0 {
		t.Fatalf("skipped reads made %d FetchMessages calls; want 0", len(fetcher.calls))
	}
}

func TestReadHistoryPageBoundsLatestFiftyMessages(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	messages := make([]*securehistory.DecryptedProtobuf, 0, 55)
	for i := 55; i >= 1; i-- {
		id := fmt.Sprintf("id-%02d", i)
		messages = append(messages, historyTestDecrypted(t, newEncryptedTextMessage("message-"+strconv.Itoa(i), ""), id, "67890", int64(i*1000)))
	}
	fetcher := &historyTestFetcher{page: historyTestPage(t, messages...)}
	if err := a.readHistoryPage(context.Background(), thread, fetcher, &encryptedClient{},
		&securehistory.Device{ID: "history-device"}, 100000, nil); err != nil {
		t.Fatalf("readHistoryPage returned error: %v", err)
	}
	if len(fetcher.calls) != 1 || fetcher.calls[0].count != 50 {
		t.Fatalf("unexpected fetch calls: %#v", fetcher.calls)
	}
	items := a.cache.messages(threadID)
	if len(items) != 50 {
		t.Fatalf("cached history length = %d; want 50", len(items))
	}
	if items[0].Text != "message-6" || items[len(items)-1].Text != "message-55" {
		t.Fatalf("history did not retain the latest 50 messages in order: first=%q last=%q",
			items[0].Text, items[len(items)-1].Text)
	}
	for i := 1; i <= 5; i++ {
		if _, ok := historyTestCachedMessage(a, threadID, fmt.Sprintf("id-%02d", i)); ok {
			t.Fatalf("old message id-%02d was retained", i)
		}
	}
}

func TestReadHistoryPageFetchFailures(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	device := &securehistory.Device{ID: "history-device"}
	if err := a.readHistoryPage(context.Background(), thread, &historyTestFetcher{err: securehistory.ErrArchiveThreadNotFound},
		&encryptedClient{}, device, 1000, nil); err != nil {
		t.Fatalf("missing archive thread returned error: %v", err)
	}
	offlineErr := errors.New("offline test error")
	if err := a.readHistoryPage(context.Background(), thread, &historyTestFetcher{err: offlineErr},
		&encryptedClient{}, device, 1000, nil); !errors.Is(err, offlineErr) {
		t.Fatalf("fetch error = %v; want wrapped offline error", err)
	}
	if err := a.readHistoryPage(context.Background(), thread, &historyTestFetcher{},
		&encryptedClient{}, device, 1000, nil); err == nil {
		t.Fatal("nil history page unexpectedly succeeded")
	}
}

func historyTestSetQuotedTarget(t *testing.T, decrypted *securehistory.DecryptedProtobuf, target string) {
	t.Helper()
	var application waMsgApplication.MessageApplication
	if err := proto.Unmarshal(decrypted.Message.GetEncryptedTransportMessage(), &application); err != nil {
		t.Fatal(err)
	}
	application.Metadata = &waMsgApplication.MessageApplication_Metadata{
		QuotedMessage: &waMsgApplication.MessageApplication_Metadata_QuotedMessage{StanzaID: proto.String(target)},
	}
	encoded, err := proto.Marshal(&application)
	if err != nil {
		t.Fatal(err)
	}
	decrypted.Message.Payload = &waArmadilloBackupMessage.BackupMessage_EncryptedTransportMessage{
		EncryptedTransportMessage: encoded,
	}
}

func TestDispatchEncryptedHistoryReplyReactionAndRevoke(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	encrypted := &encryptedClient{}
	parent := historyTestDecrypted(t, newEncryptedTextMessage("parent text", ""), "parent", "67890", 1000)
	forged := historyTestDecrypted(t, historyTestRevoke("parent"), "forged-revoke", "999", 1001)
	archived := &securehistory.DecryptedMessage{
		ID: "archive-parent", Message: parent,
		Supplementals: map[string]*securehistory.DecryptedProtobuf{"forged": forged},
	}
	decodedEvents, err := decodeEncryptedHistoryEvents(archived, thread, 999, false)
	if err != nil {
		t.Fatal(err)
	}
	for _, evt := range decodedEvents {
		if err = a.dispatchEncryptedHistoryEvent(encrypted, evt); err != nil {
			t.Fatal(err)
		}
	}
	parentMessage, ok := historyTestCachedMessage(a, threadID, "parent")
	if !ok || parentMessage.unsent || parentMessage.text != "parent text" {
		t.Fatalf("forged history revoke changed parent: %#v", parentMessage)
	}

	chat := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}
	reaction, err := makeEncryptedReactionMessage(chat, encryptedMessageTarget{messageID: "parent", senderID: 67890}, "👍", 1002)
	if err != nil {
		t.Fatal(err)
	}
	reactionEvent, err := decodeEncryptedHistoryMessage(&securehistory.DecryptedMessage{
		Message: historyTestDecrypted(t, reaction, "reaction-id", "67890", 1002),
	}, thread, 999, false)
	if err != nil || reactionEvent == nil {
		t.Fatalf("decode history reaction: %v", err)
	}
	if err = a.dispatchEncryptedHistoryEvent(encrypted, reactionEvent); err != nil {
		t.Fatal(err)
	}
	parentMessage, _ = historyTestCachedMessage(a, threadID, "parent")
	if parentMessage.reactions[67890].emoji != "👍" {
		t.Fatalf("history reaction was not applied: %#v", parentMessage.reactions)
	}
	if _, visible := historyTestCachedMessage(a, threadID, "reaction-id"); visible {
		t.Fatal("history reaction became a visible message")
	}

	reply := historyTestDecrypted(t, newEncryptedTextMessage("reply text", ""), "reply", "999", 1003)
	historyTestSetQuotedTarget(t, reply, "parent")
	replyEvent, err := decodeEncryptedHistoryMessage(&securehistory.DecryptedMessage{Message: reply}, thread, 999, false)
	if err != nil || replyEvent == nil {
		t.Fatalf("decode history reply: %v", err)
	}
	if err = a.dispatchEncryptedHistoryEvent(encrypted, replyEvent); err != nil {
		t.Fatal(err)
	}
	replyMessage, ok := historyTestCachedMessage(a, threadID, "reply")
	if !ok || replyMessage.replyTo != "parent" {
		t.Fatalf("history reply quote was not applied: %#v", replyMessage)
	}

	revokeEvent, err := decodeEncryptedHistoryMessage(&securehistory.DecryptedMessage{
		Message: historyTestDecrypted(t, historyTestRevoke("parent"), "valid-revoke", "67890", 1004),
	}, thread, 999, false)
	if err != nil || revokeEvent == nil {
		t.Fatalf("decode history revoke: %v", err)
	}
	if err = a.dispatchEncryptedHistoryEvent(encrypted, revokeEvent); err != nil {
		t.Fatal(err)
	}
	parentMessage, _ = historyTestCachedMessage(a, threadID, "parent")
	if !parentMessage.unsent || parentMessage.text != "" || parentMessage.reactions != nil {
		t.Fatalf("valid history revoke did not tombstone parent: %#v", parentMessage)
	}
}

func TestReadHistoryPageRejectsInvalidEpochDerivationBeforeSaving(t *testing.T) {
	const threadID = int64(12345)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	page := historyTestPage(t)
	page.Epochs = &securehistory.EpochDerivationSet{Edges: []securehistory.EpochEdge{{}}}
	fetcher := &historyTestFetcher{page: page}
	saveCalls := 0
	err := a.readHistoryPage(context.Background(), thread, fetcher, &encryptedClient{},
		&securehistory.Device{ID: "history-device", Epochs: map[string]securehistory.Epoch{}}, 1000,
		func(userID int64, device *securehistory.Device) error {
			saveCalls++
			return nil
		})
	if err == nil {
		t.Fatal("invalid epoch derivation unexpectedly succeeded")
	}
	if saveCalls != 0 {
		t.Fatalf("invalid epoch derivation was saved %d times", saveCalls)
	}
}
