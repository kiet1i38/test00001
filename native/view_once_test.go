package main

import (
	"context"
	"encoding/base64"
	"encoding/hex"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	armadillo "go.mau.fi/whatsmeow/proto"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupCommon"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupMessage"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

const (
	viewOnceTestThreadID = int64(987654)
	viewOnceTestSenderID = "555111"
	viewOnceTestSelfID   = int64(999)
	viewOnceTestClockMS  = int64(1700000000123)
)

// viewOnceMediaFixture describes the payload metadata of a test media message.
// An empty directPath omits the path and a nil mediaKey omits the key, which is
// what the opt-in diagnostic reports as has_path/has_key.
type viewOnceMediaFixture struct {
	mimeType   string
	fileLength uint64
	directPath string
	mediaKey   []byte
	objectID   string
}

func viewOnceCompleteFixture(media string) viewOnceMediaFixture {
	mimeType := "image/png"
	if media == "video" {
		mimeType = "video/mp4"
	}
	return viewOnceMediaFixture{
		mimeType:   mimeType,
		fileLength: 1024,
		directPath: "/fake/path",
		mediaKey:   []byte("media-key"),
		objectID:   "object-id",
	}
}

func (fixture viewOnceMediaFixture) transport() *waMediaTransport.WAMediaTransport {
	transport := &waMediaTransport.WAMediaTransport{
		Integral: &waMediaTransport.WAMediaTransport_Integral{
			FileSHA256:        []byte("file-sha256"),
			FileEncSHA256:     []byte("enc-sha256"),
			MediaKeyTimestamp: proto.Int64(1700000000),
		},
		Ancillary: &waMediaTransport.WAMediaTransport_Ancillary{
			FileLength: proto.Uint64(fixture.fileLength),
			Mimetype:   proto.String(fixture.mimeType),
		},
	}
	if fixture.directPath != "" {
		transport.Integral.DirectPath = proto.String(fixture.directPath)
	}
	if fixture.mediaKey != nil {
		transport.Integral.MediaKey = fixture.mediaKey
	}
	if fixture.objectID != "" {
		transport.Ancillary.ObjectID = proto.String(fixture.objectID)
	}
	return transport
}

func viewOnceRavenMedia(
	t *testing.T,
	media string,
	fixture viewOnceMediaFixture,
) *waArmadilloApplication.Armadillo_Content_RavenMessage {
	t.Helper()
	raven := &waArmadilloApplication.Armadillo_Content_RavenMessage{}
	switch media {
	case "image":
		if err := raven.SetImageMessage(&waMediaTransport.ImageTransport{
			Integral: &waMediaTransport.ImageTransport_Integral{Transport: fixture.transport()},
			Ancillary: &waMediaTransport.ImageTransport_Ancillary{
				Width: proto.Uint32(400), Height: proto.Uint32(300),
			},
		}); err != nil {
			t.Fatalf("set raven image message: %v", err)
		}
	case "video":
		if err := raven.SetVideoMessage(&waMediaTransport.VideoTransport{
			Integral: &waMediaTransport.VideoTransport_Integral{Transport: fixture.transport()},
			Ancillary: &waMediaTransport.VideoTransport_Ancillary{
				Width: proto.Uint32(640), Height: proto.Uint32(360),
			},
		}); err != nil {
			t.Fatalf("set raven video message: %v", err)
		}
	}
	return raven
}

// viewOnceCorruptRavenMedia builds a raven payload whose media sub-protocol
// cannot be decoded, so the converter has to fall back to a label.
func viewOnceCorruptRavenMedia(media string) *waArmadilloApplication.Armadillo_Content_RavenMessage {
	raven := &waArmadilloApplication.Armadillo_Content_RavenMessage{}
	corrupt := &waCommon.SubProtocol{Payload: []byte{0xff, 0xff, 0xff}}
	switch media {
	case "image":
		raven.MediaContent = &waArmadilloApplication.Armadillo_Content_RavenMessage_ImageMessage{ImageMessage: corrupt}
	case "video":
		raven.MediaContent = &waArmadilloApplication.Armadillo_Content_RavenMessage_VideoMessage{VideoMessage: corrupt}
	}
	return raven
}

func viewOnceRavenContent(
	raven *waArmadilloApplication.Armadillo_Content_RavenMessage,
	msgr bool,
) *waArmadilloApplication.Armadillo_Content {
	if msgr {
		return &waArmadilloApplication.Armadillo_Content{
			Content: &waArmadilloApplication.Armadillo_Content_RavenMessageMsgr{RavenMessageMsgr: raven},
		}
	}
	return &waArmadilloApplication.Armadillo_Content{
		Content: &waArmadilloApplication.Armadillo_Content_RavenMessage_{RavenMessage: raven},
	}
}

func viewOnceArmadilloApplication(content *waArmadilloApplication.Armadillo_Content) *waArmadilloApplication.Armadillo {
	return &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{Content: content},
		},
	}
}

func viewOnceEvent(
	message armadillo.MessageApplicationSub,
	messageID string,
	timestampMS int64,
) *events.FBMessage {
	return &events.FBMessage{
		Info: waTypes.MessageInfo{
			MessageSource: waTypes.MessageSource{
				Chat:   waTypes.JID{User: strconv.FormatInt(viewOnceTestThreadID, 10), Server: waTypes.MessengerServer},
				Sender: waTypes.NewJID(viewOnceTestSenderID, waTypes.MessengerServer),
			},
			ID:        messageID,
			Timestamp: time.UnixMilli(timestampMS),
		},
		Message: message,
	}
}

func viewOnceEnum(value waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType) *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType {
	return &value
}

func consumerViewOnceApplication(
	t *testing.T,
	media string,
	caption string,
) *waConsumerApplication.ConsumerApplication {
	t.Helper()
	viewOnce := &waConsumerApplication.ConsumerApplication_ViewOnceMessage{}
	switch media {
	case "image":
		image := makeTestImageMessage(t, "image/png", 400, 300, 1024).GetPayload().GetContent().GetImageMessage()
		if caption != "" {
			image.Caption = &waCommon.MessageText{Text: proto.String(caption)}
		}
		viewOnce.ViewOnceContent = &waConsumerApplication.ConsumerApplication_ViewOnceMessage_ImageMessage{ImageMessage: image}
	case "video":
		video := makeTestVideoMessage(t, "video/mp4", false, 1024).GetPayload().GetContent().GetVideoMessage()
		if caption != "" {
			video.Caption = &waCommon.MessageText{Text: proto.String(caption)}
		}
		viewOnce.ViewOnceContent = &waConsumerApplication.ConsumerApplication_ViewOnceMessage_VideoMessage{VideoMessage: video}
	}
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_ViewOnceMessage{ViewOnceMessage: viewOnce},
				},
			},
		},
	}
}

// viewOnceHistoryArmadillo wraps an Armadillo application in the archive
// backup envelope that readHistoryPage decrypts.
func viewOnceHistoryArmadillo(
	t *testing.T,
	message *waArmadilloApplication.Armadillo,
	messageID string,
	timestampMS int64,
) *securehistory.DecryptedProtobuf {
	t.Helper()
	subprotocol := &waMsgApplication.MessageApplication_SubProtocolPayload_Armadillo{}
	if err := subprotocol.Set(message); err != nil {
		t.Fatalf("marshal armadillo subprotocol: %v", err)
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
				SenderID:    proto.String(viewOnceTestSenderID),
				MessageID:   proto.String(messageID),
				TimestampMS: proto.Int64(timestampMS),
			},
			Payload: &waArmadilloBackupMessage.BackupMessage_EncryptedTransportMessage{
				EncryptedTransportMessage: application,
			},
		},
	}
}

// viewOnceLiveHarness converts a message the way the live socket path does and
// stores the result in a real app cache.
type viewOnceLiveHarness struct {
	app    *app
	client *encryptedClient
	called bool
	text   string
	media  *mediaRef
}

func newViewOnceLiveHarness(t *testing.T) *viewOnceLiveHarness {
	t.Helper()
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache.setSelfID(viewOnceTestSelfID)
	a.cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: viewOnceTestThreadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})
	harness := &viewOnceLiveHarness{app: a}
	harness.client = &encryptedClient{onMessageWithMedia: func(
		threadID, senderID int64, messageID, text string, timestampMS int64, media *mediaRef,
	) {
		harness.called = true
		harness.text = text
		harness.media = media
		a.putEncryptedMessageWithMedia(threadID, senderID, messageID, text, timestampMS, media)
	}}
	return harness
}

func (harness *viewOnceLiveHarness) send(t *testing.T, evt *events.FBMessage) {
	t.Helper()
	harness.called = false
	harness.text = ""
	harness.media = nil
	harness.client.handleEvent(evt)
	if !harness.called {
		t.Fatal("live conversion did not deliver a message")
	}
}

// assertLabelledOnly checks that a message was kept as a label with no media
// reference, no attachment entry and no cache attachment record.
func (harness *viewOnceLiveHarness) assertLabelledOnly(t *testing.T, evt *events.FBMessage, wantText string) {
	t.Helper()
	harness.send(t, evt)
	if harness.text != wantText {
		t.Fatalf("text = %q, want %q", harness.text, wantText)
	}
	if harness.media != nil {
		t.Fatalf("media = %#v, want nil", harness.media)
	}
	if harness.client.HasAttachment(viewOnceTestThreadID, evt.Info.ID) {
		t.Fatal("labelled-only message registered a downloadable attachment")
	}
	if _, err := harness.client.DownloadAttachment(
		context.Background(), viewOnceTestThreadID, evt.Info.ID,
	); err == nil {
		t.Fatal("labelled-only message download unexpectedly succeeded")
	}
	cached, ok := historyTestCachedMessage(harness.app, viewOnceTestThreadID, evt.Info.ID)
	if !ok || cached.text != wantText {
		t.Fatalf("cached message = %#v, %v; want text %q", cached, ok, wantText)
	}
	if _, stored := harness.cacheAttachment(evt.Info.ID); stored {
		t.Fatal("labelled-only message stored a cache attachment")
	}
}

func (harness *viewOnceLiveHarness) cacheAttachment(messageID string) (cachedEncryptedAttachment, bool) {
	harness.app.cache.mu.RLock()
	defer harness.app.cache.mu.RUnlock()
	attachment, ok := harness.app.cache.encryptedAttachments[encryptedAttachmentKey{
		threadID: viewOnceTestThreadID, messageID: messageID,
	}]
	return attachment, ok
}

// assertKeepInChatMedia checks that a keep-in-chat message stayed downloadable.
func (harness *viewOnceLiveHarness) assertKeepInChatMedia(t *testing.T, evt *events.FBMessage, wantText string) {
	t.Helper()
	harness.send(t, evt)
	if harness.text != wantText {
		t.Fatalf("text = %q, want %q", harness.text, wantText)
	}
	if harness.media == nil {
		t.Fatal("keep-in-chat message lost its media reference")
	}
	if !harness.client.HasAttachment(viewOnceTestThreadID, evt.Info.ID) {
		t.Fatal("keep-in-chat message was not registered as a downloadable attachment")
	}
	if _, stored := harness.cacheAttachment(evt.Info.ID); !stored {
		t.Fatal("keep-in-chat message did not store its cache attachment")
	}
	cached, ok := historyTestCachedMessage(harness.app, viewOnceTestThreadID, evt.Info.ID)
	if !ok || cached.text != wantText {
		t.Fatalf("cached message = %#v, %v; want text %q", cached, ok, wantText)
	}
}

// viewOnceHistoryResult reads one archived message into the app cache and
// returns the client that would hold any restored attachment.
func viewOnceHistoryResult(
	t *testing.T,
	a *app,
	decrypted *securehistory.DecryptedProtobuf,
) *encryptedClient {
	t.Helper()
	thread, ok := a.cache.thread(viewOnceTestThreadID)
	if !ok {
		t.Fatalf("test thread %d was not cached", viewOnceTestThreadID)
	}
	encrypted := &encryptedClient{}
	fetcher := &historyTestFetcher{page: historyTestPage(t, decrypted)}
	if err := a.readHistoryPage(context.Background(), thread, fetcher, encrypted,
		&securehistory.Device{ID: "history-device"}, viewOnceTestClockMS+1000, nil); err != nil {
		t.Fatalf("readHistoryPage returned error: %v", err)
	}
	return encrypted
}

// viewOnceCachedText returns the cached display text of one message.
func viewOnceCachedText(t *testing.T, cache *messageCache, messageID string) (string, bool) {
	t.Helper()
	cache.mu.RLock()
	defer cache.mu.RUnlock()
	message := cache.messagesByThread[viewOnceTestThreadID][messageID]
	if message == nil {
		return "", false
	}
	return message.text, true
}

func newViewOnceHistoryApp(t *testing.T) *app {
	t.Helper()
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache.setSelfID(viewOnceTestSelfID)
	a.cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: viewOnceTestThreadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})
	return a
}

func TestViewOnceConsumerLabelsLive(t *testing.T) {
	tests := []struct {
		media string
		want  string
	}{
		{media: "image", want: viewOncePhotoLabel},
		{media: "video", want: viewOnceVideoLabel},
		{media: "unknown", want: viewOnceMessageLabel},
	}
	for _, test := range tests {
		t.Run(test.media, func(t *testing.T) {
			harness := newViewOnceLiveHarness(t)
			evt := viewOnceEvent(consumerViewOnceApplication(t, test.media, ""), "consumer-"+test.media, viewOnceTestClockMS)
			harness.assertLabelledOnly(t, evt, test.want)
		})
	}
}

func TestViewOnceConsumerLabelsHistory(t *testing.T) {
	tests := []struct {
		media string
		want  string
	}{
		{media: "image", want: viewOncePhotoLabel},
		{media: "video", want: viewOnceVideoLabel},
		{media: "unknown", want: viewOnceMessageLabel},
	}
	for _, test := range tests {
		t.Run(test.media, func(t *testing.T) {
			a := newViewOnceHistoryApp(t)
			messageID := "history-consumer-" + test.media
			decrypted := historyTestDecrypted(t, consumerViewOnceApplication(t, test.media, ""),
				messageID, viewOnceTestSenderID, viewOnceTestClockMS)
			encrypted := viewOnceHistoryResult(t, a, decrypted)
			if text, ok := viewOnceCachedText(t, a.cache, messageID); !ok || text != test.want {
				t.Fatalf("cached text = %q, %v; want %q", text, ok, test.want)
			}
			if encrypted.HasAttachment(viewOnceTestThreadID, messageID) {
				t.Fatal("historical view-once media was registered for download")
			}
			a.cache.mu.RLock()
			_, stored := a.cache.encryptedAttachments[encryptedAttachmentKey{
				threadID: viewOnceTestThreadID, messageID: messageID,
			}]
			a.cache.mu.RUnlock()
			if stored {
				t.Fatal("historical view-once media was stored in the cache attachment table")
			}
		})
	}
}

func TestRavenEphemeralLabelsLive(t *testing.T) {
	tests := []struct {
		name      string
		ephemeral *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType
		media     string
		want      string
	}{
		{name: "view once image", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), media: "image", want: viewOncePhotoLabel},
		{name: "view once video", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), media: "video", want: viewOnceVideoLabel},
		{name: "view once unknown media", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), media: "unknown", want: viewOnceMessageLabel},
		{name: "allow replay image", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY), media: "image", want: replayPhotoLabel},
		{name: "allow replay video", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY), media: "video", want: replayVideoLabel},
		{name: "allow replay unknown media", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY), media: "unknown", want: replayMessageLabel},
		{name: "unset ephemeral image", ephemeral: nil, media: "image", want: viewOncePhotoLabel},
		{name: "unset ephemeral video", ephemeral: nil, media: "video", want: viewOnceVideoLabel},
		{name: "unknown ephemeral enum", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType(99)), media: "image", want: viewOncePhotoLabel},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			for _, msgr := range []bool{false, true} {
				form := "raven"
				if msgr {
					form = "raven_msgr"
				}
				t.Run(form, func(t *testing.T) {
					raven := viewOnceRavenMedia(t, test.media, viewOnceCompleteFixture(test.media))
					raven.EphemeralType = test.ephemeral
					harness := newViewOnceLiveHarness(t)
					evt := viewOnceEvent(viewOnceArmadilloApplication(viewOnceRavenContent(raven, msgr)),
						form+"-"+test.name, viewOnceTestClockMS)
					harness.assertLabelledOnly(t, evt, test.want)
				})
			}
		})
	}
}

func TestRavenEphemeralLabelsHistory(t *testing.T) {
	tests := []struct {
		name      string
		ephemeral *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType
		media     string
		want      string
	}{
		{name: "view once image", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), media: "image", want: viewOncePhotoLabel},
		{name: "view once video", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), media: "video", want: viewOnceVideoLabel},
		{name: "allow replay image", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY), media: "image", want: replayPhotoLabel},
		{name: "allow replay video", ephemeral: viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY), media: "video", want: replayVideoLabel},
		{name: "unset ephemeral image", ephemeral: nil, media: "image", want: viewOncePhotoLabel},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			for _, msgr := range []bool{false, true} {
				form := "raven"
				if msgr {
					form = "raven_msgr"
				}
				t.Run(form, func(t *testing.T) {
					raven := viewOnceRavenMedia(t, test.media, viewOnceCompleteFixture(test.media))
					raven.EphemeralType = test.ephemeral
					messageID := "history-" + form + "-" + test.name
					a := newViewOnceHistoryApp(t)
					decrypted := viewOnceHistoryArmadillo(t,
						viewOnceArmadilloApplication(viewOnceRavenContent(raven, msgr)),
						messageID, viewOnceTestClockMS)
					encrypted := viewOnceHistoryResult(t, a, decrypted)
					if text, ok := viewOnceCachedText(t, a.cache, messageID); !ok || text != test.want {
						t.Fatalf("cached text = %q, %v; want %q", text, ok, test.want)
					}
					if encrypted.HasAttachment(viewOnceTestThreadID, messageID) {
						t.Fatal("historical labelled-only media was registered for download")
					}
					a.cache.mu.RLock()
					_, stored := a.cache.encryptedAttachments[encryptedAttachmentKey{
						threadID: viewOnceTestThreadID, messageID: messageID,
					}]
					a.cache.mu.RUnlock()
					if stored {
						t.Fatal("historical labelled-only media was stored in the cache attachment table")
					}
				})
			}
		})
	}
}

func TestRavenKeepInChatMediaLive(t *testing.T) {
	tests := []struct {
		media string
		want  string
	}{
		{media: "image", want: "Shared an image: image.png"},
		{media: "video", want: "Shared a file: video.mp4"},
	}
	for _, test := range tests {
		t.Run(test.media, func(t *testing.T) {
			for _, msgr := range []bool{false, true} {
				form := "raven"
				if msgr {
					form = "raven_msgr"
				}
				t.Run(form, func(t *testing.T) {
					raven := viewOnceRavenMedia(t, test.media, viewOnceCompleteFixture(test.media))
					raven.EphemeralType = viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_KEEP_IN_CHAT)
					harness := newViewOnceLiveHarness(t)
					evt := viewOnceEvent(viewOnceArmadilloApplication(viewOnceRavenContent(raven, msgr)),
						"keep-"+form+"-"+test.media, viewOnceTestClockMS)
					harness.assertKeepInChatMedia(t, evt, test.want)
				})
			}
		})
	}
}

func TestRavenKeepInChatMediaHistory(t *testing.T) {
	tests := []struct {
		media string
		want  string
	}{
		{media: "image", want: "Shared an image: image.png"},
		{media: "video", want: "Shared a file: video.mp4"},
	}
	for _, test := range tests {
		t.Run(test.media, func(t *testing.T) {
			raven := viewOnceRavenMedia(t, test.media, viewOnceCompleteFixture(test.media))
			raven.EphemeralType = viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_KEEP_IN_CHAT)
			messageID := "history-keep-" + test.media
			a := newViewOnceHistoryApp(t)
			decrypted := viewOnceHistoryArmadillo(t,
				viewOnceArmadilloApplication(viewOnceRavenContent(raven, false)), messageID, viewOnceTestClockMS)
			encrypted := viewOnceHistoryResult(t, a, decrypted)
			if text, ok := viewOnceCachedText(t, a.cache, messageID); !ok || text != test.want {
				t.Fatalf("cached text = %q, %v; want %q", text, ok, test.want)
			}
			if !encrypted.HasAttachment(viewOnceTestThreadID, messageID) {
				t.Fatal("historical keep-in-chat media was not registered for download")
			}
			a.cache.mu.RLock()
			_, stored := a.cache.encryptedAttachments[encryptedAttachmentKey{
				threadID: viewOnceTestThreadID, messageID: messageID,
			}]
			a.cache.mu.RUnlock()
			if !stored {
				t.Fatal("historical keep-in-chat media was not stored in the cache attachment table")
			}
		})
	}
}

func TestRavenKeepInChatCorruptPayload(t *testing.T) {
	tests := []struct {
		media string
		want  string
	}{
		{media: "image", want: keepInChatPhotoLabel},
		{media: "video", want: keepInChatVideoLabel},
	}
	for _, test := range tests {
		t.Run(test.media, func(t *testing.T) {
			raven := viewOnceCorruptRavenMedia(test.media)
			raven.EphemeralType = viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_KEEP_IN_CHAT)
			harness := newViewOnceLiveHarness(t)
			evt := viewOnceEvent(viewOnceArmadilloApplication(viewOnceRavenContent(raven, false)),
				"corrupt-"+test.media, viewOnceTestClockMS)
			harness.send(t, evt)
			if harness.text != test.want {
				t.Fatalf("text = %q, want %q", harness.text, test.want)
			}
			if harness.media != nil {
				t.Fatalf("media = %#v, want nil", harness.media)
			}
			if harness.client.HasAttachment(viewOnceTestThreadID, evt.Info.ID) {
				t.Fatal("corrupt keep-in-chat payload registered an attachment")
			}
			if _, stored := harness.cacheAttachment(evt.Info.ID); stored {
				t.Fatal("corrupt keep-in-chat payload stored a cache attachment")
			}
		})
	}
}

func TestRavenKeepInChatPersistsAcrossCacheStoreRestart(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1001)
	cache := newCacheStoreTestCache(t, userID)
	// The store refuses snapshots for another account, so this cache is owned
	// by the test user.
	cache.setSelfID(userID)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: viewOnceTestThreadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})

	raven := viewOnceRavenMedia(t, "image", viewOnceCompleteFixture("image"))
	raven.EphemeralType = viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_KEEP_IN_CHAT)
	evt := viewOnceEvent(viewOnceArmadilloApplication(viewOnceRavenContent(raven, false)),
		"persisted-keep", viewOnceTestClockMS)

	var text string
	var ref *mediaRef
	client := &encryptedClient{onMessageWithMedia: func(
		threadID, senderID int64, messageID, messageText string, timestampMS int64, media *mediaRef,
	) {
		text = messageText
		ref = media
		cache.putEncryptedMessage(threadID, senderID, messageID, messageText, timestampMS, media)
	}}
	client.handleEvent(evt)
	if text != "Shared an image: image.png" || ref == nil {
		t.Fatalf("keep-in-chat conversion = %q, %#v", text, ref)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	restoredClient := &encryptedClient{}
	cache.restoreEncryptedAttachments(restoredClient)
	if !restoredClient.HasAttachment(viewOnceTestThreadID, "persisted-keep") {
		t.Fatal("keep-in-chat attachment did not survive the cache store restart")
	}
	if text, ok := viewOnceCachedText(t, cache, "persisted-keep"); !ok || text != "Shared an image: image.png" {
		t.Fatalf("cached text after restart = %q, %v", text, ok)
	}
}

func TestViewOnceDebugLogOffByDefault(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("M_TUI_DEBUG_LOG", "")
	if viewOnceDebugEnabled() {
		t.Fatal("view-once diagnostics enabled without M_TUI_DEBUG_LOG")
	}

	harness := newViewOnceLiveHarness(t)
	harness.send(t, viewOnceEvent(consumerViewOnceApplication(t, "image", ""), "no-log-image", viewOnceTestClockMS))

	raven := viewOnceRavenMedia(t, "image", viewOnceCompleteFixture("image"))
	raven.EphemeralType = viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_KEEP_IN_CHAT)
	harness.send(t, viewOnceEvent(viewOnceArmadilloApplication(viewOnceRavenContent(raven, false)),
		"no-log-keep", viewOnceTestClockMS))

	a := newViewOnceHistoryApp(t)
	decrypted := historyTestDecrypted(t, consumerViewOnceApplication(t, "video", ""),
		"no-log-history", viewOnceTestSenderID, viewOnceTestClockMS)
	viewOnceHistoryResult(t, a, decrypted)

	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("read temp dir: %v", err)
	}
	if len(entries) != 0 {
		t.Fatalf("diagnostics wrote %d entries without M_TUI_DEBUG_LOG", len(entries))
	}
}

// viewOnceDebugReasons returns the fixed field portion of each view_once log
// line, failing when a line does not have the expected shape.
func viewOnceDebugReasons(t *testing.T, path string) []string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read debug log: %v", err)
	}
	lines := strings.Split(strings.TrimSuffix(string(data), "\n"), "\n")
	if len(lines) == 1 && lines[0] == "" {
		return nil
	}
	reasons := make([]string, 0, len(lines))
	for _, line := range lines {
		if !strings.Contains(line, "kind=view_once") {
			t.Fatalf("unexpected log line: %q", line)
		}
		idx := strings.Index(line, "reason=")
		if idx < 0 {
			t.Fatalf("log line has no reason: %q", line)
		}
		reason := line[idx+len("reason="):]
		for _, field := range []string{"form=", "type=", "media=", "source=", "has_path=", "has_key="} {
			if !strings.Contains(reason, field) {
				t.Fatalf("reason %q is missing %q", reason, field)
			}
		}
		if strings.Count(reason, " ") != 5 {
			t.Fatalf("reason %q carries more than the six fixed fields", reason)
		}
		reasons = append(reasons, reason)
	}
	return reasons
}

func TestViewOnceDebugLogWritesOnlyFixedFields(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)

	sentinelPath := "/sentinel-direct-path-value"
	sentinelKey := []byte("sentinel-media-key-value")
	sentinelObjectID := "sentinel-object-id-value"
	sentinelCaption := "sentinel-caption-value"
	sentinelMessageID := "sentinel-message-id-value"
	sentinelThreadID := int64(741852)
	sentinelSender := "963852"
	sentinelFixture := viewOnceMediaFixture{
		mimeType: "image/png", fileLength: 1024,
		directPath: sentinelPath, mediaKey: sentinelKey, objectID: sentinelObjectID,
	}
	withoutPath := viewOnceMediaFixture{
		mimeType: "image/png", fileLength: 1024, mediaKey: sentinelKey, objectID: sentinelObjectID,
	}
	withoutKey := viewOnceMediaFixture{
		mimeType: "image/png", fileLength: 1024, directPath: sentinelPath, objectID: sentinelObjectID,
	}

	sendWithThread := func(a *app, evt *events.FBMessage) {
		client := &encryptedClient{onMessageWithMedia: func(
			threadID, senderID int64, messageID, text string, timestampMS int64, media *mediaRef,
		) {
			a.cache.putEncryptedMessage(threadID, senderID, messageID, text, timestampMS, media)
		}}
		client.handleEvent(evt)
	}
	sentinelEvent := func(message armadillo.MessageApplicationSub) *events.FBMessage {
		return &events.FBMessage{
			Info: waTypes.MessageInfo{
				MessageSource: waTypes.MessageSource{
					Chat:   waTypes.JID{User: strconv.FormatInt(sentinelThreadID, 10), Server: waTypes.MessengerServer},
					Sender: waTypes.NewJID(sentinelSender, waTypes.MessengerServer),
				},
				ID:        sentinelMessageID,
				Timestamp: time.UnixMilli(viewOnceTestClockMS),
			},
			Message: message,
		}
	}
	newSentinelApp := func() *app {
		a := newApp()
		t.Cleanup(a.cancel)
		a.cache.setSelfID(viewOnceTestSelfID)
		a.cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: sentinelThreadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
		}}})
		return a
	}

	ravenWith := func(
		media string,
		ephemeral *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType,
		fixture viewOnceMediaFixture,
	) *waArmadilloApplication.Armadillo {
		raven := viewOnceRavenMedia(t, media, fixture)
		raven.EphemeralType = ephemeral
		return viewOnceArmadilloApplication(viewOnceRavenContent(raven, false))
	}
	ravenMsgrWith := func(
		media string,
		ephemeral *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType,
		fixture viewOnceMediaFixture,
	) *waArmadilloApplication.Armadillo {
		raven := viewOnceRavenMedia(t, media, fixture)
		raven.EphemeralType = ephemeral
		return viewOnceArmadilloApplication(viewOnceRavenContent(raven, true))
	}

	app1 := newSentinelApp()
	sendWithThread(app1, sentinelEvent(ravenWith("image",
		viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), sentinelFixture)))
	sendWithThread(app1, sentinelEvent(ravenWith("image",
		viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), withoutPath)))
	sendWithThread(app1, sentinelEvent(ravenMsgrWith("video",
		viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY), withoutKey)))
	sendWithThread(app1, sentinelEvent(ravenMsgrWith("image", nil, sentinelFixture)))
	sendWithThread(app1, sentinelEvent(ravenWith("image",
		viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_KEEP_IN_CHAT), sentinelFixture)))
	sendWithThread(app1, sentinelEvent(consumerViewOnceApplication(t, "image", sentinelCaption)))

	historyApp := newApp()
	t.Cleanup(historyApp.cancel)
	historyApp.cache.setSelfID(viewOnceTestSelfID)
	historyApp.cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: viewOnceTestThreadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})
	ravenHistory := viewOnceRavenMedia(t, "video", sentinelFixture)
	ravenHistory.EphemeralType = viewOnceEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE)
	viewOnceHistoryResult(t, historyApp, viewOnceHistoryArmadillo(t,
		viewOnceArmadilloApplication(viewOnceRavenContent(ravenHistory, false)),
		sentinelMessageID, viewOnceTestClockMS))
	viewOnceHistoryResult(t, historyApp, historyTestDecrypted(t,
		consumerViewOnceApplication(t, "image", sentinelCaption),
		sentinelMessageID+"-consumer", sentinelSender, viewOnceTestClockMS))

	want := []string{
		"form=raven type=view_once media=image source=live has_path=true has_key=true",
		"form=raven type=view_once media=image source=live has_path=false has_key=true",
		"form=raven_msgr type=allow_replay media=video source=live has_path=true has_key=false",
		"form=raven_msgr type=unset media=image source=live has_path=true has_key=true",
		"form=raven type=keep_in_chat media=image source=live has_path=true has_key=true",
		"form=consumer_view_once type=view_once media=image source=live has_path=true has_key=true",
		"form=raven type=view_once media=video source=history has_path=true has_key=true",
		"form=consumer_view_once type=view_once media=image source=history has_path=true has_key=true",
	}
	got := viewOnceDebugReasons(t, logPath)
	if len(got) != len(want) {
		t.Fatalf("log lines = %d, want %d: %#v", len(got), len(want), got)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("log line %d = %q, want %q", i, got[i], want[i])
		}
	}

	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read debug log: %v", err)
	}
	log := string(data)
	for name, secret := range map[string]string{
		"direct path":      sentinelPath,
		"media key":        string(sentinelKey),
		"media key base64": base64.StdEncoding.EncodeToString(sentinelKey),
		"media key hex":    hex.EncodeToString(sentinelKey),
		"object id":        sentinelObjectID,
		"caption":          sentinelCaption,
		"message id":       sentinelMessageID,
		"thread id":        strconv.FormatInt(sentinelThreadID, 10),
		"sender id":        sentinelSender,
	} {
		if strings.Contains(log, secret) {
			t.Errorf("diagnostic log leaked the %s sentinel", name)
		}
	}
}
