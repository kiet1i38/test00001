package main

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"strconv"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	armadillo "go.mau.fi/whatsmeow/proto"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

type outgoingAttachmentTestTransport struct {
	*encryptedClient
	mediaClient encryptedMediaSendClient
	wire        *viewOnceSendTestClient
	group       bool
}

func newOutgoingAttachmentTestTransport() *outgoingAttachmentTestTransport {
	wire := newViewOnceSendTestClient()
	return &outgoingAttachmentTestTransport{
		encryptedClient: &encryptedClient{attachments: make(map[encryptedAttachmentKey]*mediaRef)},
		mediaClient:     wire,
		wire:            wire,
	}
}

func (t *outgoingAttachmentTestTransport) SetGroup(_ int64, group bool) {
	t.group = group
}

func (t *outgoingAttachmentTestTransport) sendAttachmentWithMedia(
	ctx context.Context,
	threadID int64,
	path string,
	image bool,
) (encryptedMediaSendReceipt, error) {
	jid, err := encryptedDirectJID(threadID)
	if err != nil {
		return encryptedMediaSendReceipt{}, err
	}
	if t.group {
		jid.Server = waTypes.GroupServer
	}
	receipt, _, err := sendEncryptedMediaWithViewOnceAndRef(ctx, t.mediaClient, jid, path, image, "", nil)
	return receipt, err
}

func (t *outgoingAttachmentTestTransport) SendRevoke(
	context.Context,
	int64,
	encryptedMessageTarget,
) (string, error) {
	return "invented-confirmed-revoke", nil
}

type outgoingAttachmentCorruptClient struct {
	*viewOnceSendTestClient
}

func (c *outgoingAttachmentCorruptClient) SendFBMessage(
	ctx context.Context,
	to waTypes.JID,
	message armadillo.RealMessageApplicationSub,
	metadata *waMsgApplication.MessageApplication_Metadata,
	extra ...whatsmeow.SendRequestExtra,
) (whatsmeow.SendResponse, error) {
	if consumer, ok := message.(*waConsumerApplication.ConsumerApplication); ok {
		consumer.Payload = nil
	}
	return c.viewOnceSendTestClient.SendFBMessage(ctx, to, message, metadata, extra...)
}

func newOutgoingAttachmentTestApp(t *testing.T, cache *messageCache) (*app, *outgoingAttachmentTestTransport) {
	t.Helper()
	a := newTransferTestApp(t)
	a.cache = cache
	a.cache.setSelfID(viewOnceTestSelfID)
	transferTestSetThread(a, viewOnceTestThreadID, viewOnceTestThreadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
	transport := newOutgoingAttachmentTestTransport()
	transport.encryptedClient.onEvent = a.handleEncryptedEvent
	a.encrypted = transport
	return a, transport
}

func outgoingAttachmentTestCheckMessage(
	t *testing.T,
	item message,
	messageID, kind, text string,
	size int64,
	width, height int64,
) {
	t.Helper()
	if item.ID != messageID || item.AttachmentID != messageID || item.AttachmentKind != kind ||
		item.AttachmentSize != size || item.AttachmentWidth != width || item.AttachmentHeight != height {
		t.Fatalf("attachment metadata = %#v, want ID %q kind %q size %d dimensions %dx%d", item, messageID, kind, size, width, height)
	}
	if text != "" && item.Text != text {
		t.Fatalf("attachment text = %q, want %q", item.Text, text)
	}
}

func outgoingAttachmentTestCheckRef(t *testing.T, got, want *mediaRef, size uint64) {
	t.Helper()
	if got == nil || want == nil {
		t.Fatalf("media ref = %#v, want non-nil %#v", got, want)
	}
	if !proto.Equal(got.integral, want.integral) || got.mediaType != want.mediaType ||
		got.advertisedSize != size || got.width != want.width || got.height != want.height ||
		got.objectID != want.objectID || got.serverMediaType != want.serverMediaType ||
		got.Name != want.Name || got.Image != want.Image {
		t.Fatalf("media ref = %#v, want transport %#v with size %d", got, want, size)
	}
}

func outgoingAttachmentTestCounts(cache *messageCache, ec *encryptedClient, threadID int64, messageID string) (int, int, int, int, int) {
	cache.mu.RLock()
	messages := len(cache.messagesByThread[threadID])
	attachments := len(cache.encryptedAttachments)
	order := len(cache.encryptedAttachmentOrder)
	cache.mu.RUnlock()
	ec.attachmentsMu.RLock()
	liveAttachments := len(ec.attachments)
	liveOrder := len(ec.attachmentOrder)
	ec.attachmentsMu.RUnlock()
	if !ec.HasAttachment(threadID, messageID) {
		liveAttachments = -1
	}
	return messages, attachments, order, liveAttachments, liveOrder
}

func TestAttachEncryptedCachesExactSentMedia(t *testing.T) {
	for _, test := range []struct {
		name     string
		fileName string
		data     func(*testing.T) []byte
		image    bool
		kind     string
		width    int64
		height   int64
	}{
		{name: "photo", fileName: "invented-photo.png", data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, image: true, kind: "image", width: 2, height: 2},
		{name: "video", fileName: "invented-video.mp4", data: func(t *testing.T) []byte { return mediaTestMP4("isom", 640, 360, 1000, 2500) }, kind: "video", width: 640, height: 360},
		{name: "GIF", fileName: "invented-animation.gif", data: func(t *testing.T) []byte { return regularTestImage(t, "gif") }, kind: "video", width: 2, height: 2},
		{name: "file", fileName: "invented-notes.txt", data: func(*testing.T) []byte { return []byte("invented document") }, kind: "file"},
	} {
		t.Run(test.name, func(t *testing.T) {
			cacheStoreTempConfig(t)
			cache := newCacheStoreTestCache(t, viewOnceTestSelfID)
			a, transport := newOutgoingAttachmentTestApp(t, cache)
			path := viewOnceSendTestFile(t, test.fileName, test.data(t))
			if err := a.attach(context.Background(), viewOnceTestThreadID, path, test.image); err != nil {
				t.Fatal(err)
			}
			if len(transport.wire.sends) != 1 || len(transport.wire.uploads) != 1 {
				t.Fatalf("sends/uploads = %d/%d, want 1/1", len(transport.wire.sends), len(transport.wire.uploads))
			}
			messageID := string(transport.wire.sendResponse.ID)
			size := int64(len(transport.wire.uploads[0].data))
			items, err := a.messages(context.Background(), viewOnceTestThreadID)
			if err != nil || len(items) != 1 {
				t.Fatalf("messages = %#v, %v", items, err)
			}
			outgoingAttachmentTestCheckMessage(t, items[0], messageID, test.kind, outgoingAttachmentDescription(path, test.image), size, test.width, test.height)

			consumer, ok := transport.wire.sends[0].message.(*waConsumerApplication.ConsumerApplication)
			if !ok {
				t.Fatalf("sent message type = %T", transport.wire.sends[0].message)
			}
			wantRef := parseEncryptedMedia(consumer)
			if wantRef == nil {
				t.Fatal("sent media did not parse")
			}
			key := encryptedAttachmentKey{threadID: viewOnceTestThreadID, messageID: messageID}
			transport.attachmentsMu.RLock()
			liveRef := transport.attachments[key]
			transport.attachmentsMu.RUnlock()
			outgoingAttachmentTestCheckRef(t, liveRef, wantRef, uint64(size))
			if messages, attachments, order, liveAttachments, liveOrder := outgoingAttachmentTestCounts(cache, transport.encryptedClient, viewOnceTestThreadID, messageID); messages != 1 || attachments != 1 || order != 1 || liveAttachments != 1 || liveOrder != 1 {
				t.Fatalf("initial counts = messages %d attachments %d order %d live %d live-order %d", messages, attachments, order, liveAttachments, liveOrder)
			}

			evt := viewOnceEvent(consumer, messageID, cache.currentTimestamp()+1)
			evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
			evt.Info.IsFromMe = true
			transport.handleEvent(evt)
			if err := a.dispatchEncryptedHistoryEvent(transport.encryptedClient, evt); err != nil {
				t.Fatal(err)
			}
			if messages, attachments, order, liveAttachments, liveOrder := outgoingAttachmentTestCounts(cache, transport.encryptedClient, viewOnceTestThreadID, messageID); messages != 1 || attachments != 1 || order != 1 || liveAttachments != 1 || liveOrder != 1 {
				t.Fatalf("echo/history counts = messages %d attachments %d order %d live %d live-order %d", messages, attachments, order, liveAttachments, liveOrder)
			}
			items = cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(id string) bool {
				return transport.HasAttachment(viewOnceTestThreadID, id)
			})
			if len(items) != 1 {
				t.Fatalf("echo/history messages = %#v", items)
			}
			outgoingAttachmentTestCheckMessage(t, items[0], messageID, test.kind, "", size, test.width, test.height)

			cache = restartCacheStoreTestCache(t, cache, viewOnceTestSelfID)
			restored := &encryptedClient{}
			cache.restoreEncryptedAttachments(restored)
			if !restored.HasAttachment(viewOnceTestThreadID, messageID) {
				t.Fatal("outgoing attachment did not survive restart")
			}
			restored.attachmentsMu.RLock()
			restoredRef := restored.attachments[key]
			restored.attachmentsMu.RUnlock()
			outgoingAttachmentTestCheckRef(t, restoredRef, wantRef, uint64(size))
			items = cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(id string) bool {
				return restored.HasAttachment(viewOnceTestThreadID, id)
			})
			if len(items) != 1 {
				t.Fatalf("restored messages = %#v", items)
			}
			outgoingAttachmentTestCheckMessage(t, items[0], messageID, test.kind, "", size, test.width, test.height)

			a.cache = cache
			transport.encryptedClient = restored
			a.encrypted = transport
			if err := a.unsend(context.Background(), viewOnceTestThreadID, messageID); err != nil {
				t.Fatal(err)
			}
			if restored.HasAttachment(viewOnceTestThreadID, messageID) {
				t.Fatal("unsend retained the downloadable attachment")
			}
			cache.mu.RLock()
			_, stored := cache.encryptedAttachments[key]
			order := len(cache.encryptedAttachmentOrder)
			cache.mu.RUnlock()
			if stored || order != 0 {
				t.Fatalf("unsend retained cache attachment stored=%t order=%d", stored, order)
			}
			items = cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(id string) bool {
				return restored.HasAttachment(viewOnceTestThreadID, id)
			})
			if len(items) != 1 || !items[0].Unsent || items[0].AttachmentID != "" || items[0].AttachmentKind != "" || items[0].AttachmentSize != 0 {
				t.Fatalf("unsent message = %#v", items)
			}

			cache = restartCacheStoreTestCache(t, cache, viewOnceTestSelfID)
			restored = &encryptedClient{}
			cache.restoreEncryptedAttachments(restored)
			if restored.HasAttachment(viewOnceTestThreadID, messageID) {
				t.Fatal("unsent attachment returned after restart")
			}
		})
	}
}

func TestAttachEncryptedMediaParseFailureKeepsTextSend(t *testing.T) {
	a, transport := newOutgoingAttachmentTestApp(t, newMessageCache())
	transport.mediaClient = &outgoingAttachmentCorruptClient{viewOnceSendTestClient: transport.wire}
	path := viewOnceSendTestFile(t, "invented-photo.png", regularTestImage(t, "png"))
	if err := a.attach(context.Background(), viewOnceTestThreadID, path, true); err != nil {
		t.Fatalf("confirmed send failed after media parsing failure: %v", err)
	}
	messageID := string(transport.wire.sendResponse.ID)
	items := a.cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(id string) bool {
		return transport.HasAttachment(viewOnceTestThreadID, id)
	})
	if len(items) != 1 || items[0].Text != outgoingAttachmentDescription(path, true) || items[0].AttachmentID != "" {
		t.Fatalf("fallback message = %#v", items)
	}
	if transport.HasAttachment(viewOnceTestThreadID, messageID) {
		t.Fatal("parse failure registered a downloadable attachment")
	}
	a.cache.mu.RLock()
	stored := len(a.cache.encryptedAttachments)
	a.cache.mu.RUnlock()
	if stored != 0 {
		t.Fatalf("parse failure stored %d attachments", stored)
	}
}

func TestViewOnceMediaSendReceiptNeverBuildsRef(t *testing.T) {
	for _, test := range []struct {
		name  string
		mode  string
		data  func(*testing.T) []byte
		image bool
	}{
		{name: "photo once", mode: "once", data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, image: true},
		{name: "photo replay", mode: "replay", data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, image: true},
		{name: "video once", mode: "once", data: func(t *testing.T) []byte { return mediaTestMP4("isom", 640, 360, 1000, 2500) }},
		{name: "video replay", mode: "replay", data: func(t *testing.T) []byte { return mediaTestMP4("isom", 640, 360, 1000, 2500) }},
	} {
		t.Run(test.name, func(t *testing.T) {
			client := newViewOnceSendTestClient()
			jid, _ := encryptedDirectJID(viewOnceTestThreadID)
			path := viewOnceSendTestFile(t, "invented-view-once.bin", test.data(t))
			receipt, _, err := sendEncryptedMediaWithViewOnceAndRef(context.Background(), client, jid, path, test.image, test.mode, nil)
			if err != nil {
				t.Fatal(err)
			}
			if receipt.messageID == "" || receipt.media != nil {
				t.Fatalf("view-once receipt = %#v, want confirmed ID and nil media", receipt)
			}
		})
	}
}

func TestViewOnceSendPersistsNoMediaData(t *testing.T) {
	for _, test := range []struct {
		name  string
		mode  string
		media string
		video bool
		data  func(*testing.T) []byte
		image bool
	}{
		{name: "photo once", mode: "once", media: "photo", data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, image: true},
		{name: "photo replay", mode: "replay", media: "photo", data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, image: true},
		{name: "video once", mode: "once", media: "video", video: true, data: func(t *testing.T) []byte { return mediaTestMP4("isom", 640, 360, 1000, 2500) }},
		{name: "video replay", mode: "replay", media: "video", video: true, data: func(t *testing.T) []byte { return mediaTestMP4("isom", 640, 360, 1000, 2500) }},
	} {
		t.Run(test.name, func(t *testing.T) {
			configDir := cacheStoreTempConfig(t)
			cacheDir := t.TempDir()
			t.Setenv("XDG_CACHE_HOME", cacheDir)
			t.Setenv("M_TUI_DEBUG_LOG", "")
			cache := newCacheStoreTestCache(t, viewOnceTestSelfID)
			a := newApp()
			t.Cleanup(a.cancel)
			a.cache = cache
			a.cache.setSelfID(viewOnceTestSelfID)
			a.started = true
			transferTestSetThread(a, viewOnceTestThreadID, viewOnceTestThreadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
			client := newViewOnceSendTestClient()
			a.encrypted = &viewOnceSendTestTransport{client: client}
			fileName := "invented-" + test.mode + "-" + test.media + ".bin"
			path := viewOnceSendTestFile(t, fileName, test.data(t))
			if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, test.image, test.mode); err != nil {
				t.Fatal(err)
			}
			messageID := string(client.sendResponse.ID)
			evt := viewOnceEvent(client.sends[0].message, messageID, cache.currentTimestamp()+1)
			evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
			evt.Info.IsFromMe = true
			if err := viewOnceSendTestDeliver(t, a, evt, false); err != nil {
				t.Fatal(err)
			}
			if err := viewOnceSendTestDeliver(t, a, evt, true); err != nil {
				t.Fatal(err)
			}
			items := cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(string) bool { return true })
			wantLabel := viewOnceSentLabel(test.mode == "replay", test.video)
			if len(items) != 1 || items[0].Text != wantLabel || items[0].AttachmentID != "" || items[0].AttachmentKind != "" {
				t.Fatalf("view-once messages = %#v, want text-only %q", items, wantLabel)
			}
			cache.mu.RLock()
			attachments := len(cache.encryptedAttachments)
			cache.mu.RUnlock()
			if attachments != 0 {
				t.Fatalf("view-once send stored %d attachments", attachments)
			}
			cache.closeStore()

			upload := client.uploadResponse
			secrets := map[string][]byte{
				"name":           []byte(fileName),
				"path":           []byte(path),
				"direct path":    []byte(upload.DirectPath),
				"object ID":      []byte(upload.ObjectID),
				"media key":      upload.MediaKey,
				"file hash":      upload.FileSHA256,
				"encrypted hash": upload.FileEncSHA256,
				"sidecar":        upload.StreamingSidecar,
			}
			for _, root := range []string{configDir, cacheDir} {
				err := filepath.WalkDir(root, func(path string, item os.DirEntry, err error) error {
					if err != nil {
						return err
					}
					if item.IsDir() {
						return nil
					}
					info, err := item.Info()
					if err != nil {
						return err
					}
					if !info.Mode().IsRegular() {
						return nil
					}
					data, err := os.ReadFile(path)
					if err != nil {
						return err
					}
					for name, secret := range secrets {
						if len(secret) > 0 && bytes.Contains(data, secret) {
							t.Errorf("view-once %s found in %s", name, path)
						}
					}
					return nil
				})
				if err != nil {
					t.Fatal(err)
				}
			}
		})
	}
}
