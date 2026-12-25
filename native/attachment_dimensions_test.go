package main

import (
	"encoding/json"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"google.golang.org/protobuf/proto"
)

func dimensionTestImageMessage(t *testing.T, width, height uint32) *waConsumerApplication.ConsumerApplication {
	t.Helper()
	transport := makeTestMediaTransport("image/jpeg", 123, 7, 9)
	message := &waConsumerApplication.ConsumerApplication_ImageMessage{}
	if err := message.Set(&waMediaTransport.ImageTransport{
		Integral: &waMediaTransport.ImageTransport_Integral{Transport: transport},
		Ancillary: &waMediaTransport.ImageTransport_Ancillary{
			Width: proto.Uint32(width), Height: proto.Uint32(height),
		},
	}); err != nil {
		t.Fatal(err)
	}
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_ImageMessage{ImageMessage: message},
				},
			},
		},
	}
}

func dimensionTestStickerMessage(t *testing.T, width, height uint32) *waConsumerApplication.ConsumerApplication {
	t.Helper()
	transport := makeTestMediaTransport("image/webp", 123, 7, 9)
	message := &waConsumerApplication.ConsumerApplication_StickerMessage{}
	if err := message.Set(&waMediaTransport.StickerTransport{
		Integral: &waMediaTransport.StickerTransport_Integral{Transport: transport},
		Ancillary: &waMediaTransport.StickerTransport_Ancillary{
			Width: proto.Uint32(width), Height: proto.Uint32(height),
		},
	}); err != nil {
		t.Fatal(err)
	}
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_StickerMessage{StickerMessage: message},
				},
			},
		},
	}
}

func dimensionTestRef(width, height int64) *mediaRef {
	ref := cacheStoreTestMediaRef()
	ref.Name = "image.png"
	ref.Image = true
	ref.mediaType = whatsmeow.MediaImage
	ref.width, ref.height = width, height
	ref.objectID = "object"
	ref.serverMediaType = "image"
	return ref
}

func TestEncryptedAttachmentDimensionSources(t *testing.T) {
	image := parseEncryptedMedia(dimensionTestImageMessage(t, 800, 600))
	if image == nil || image.width != 800 || image.height != 600 {
		t.Fatalf("image dimensions = %#v, want 800x600", image)
	}
	video := parseEncryptedMedia(makeTestVideoMessage(t, "video/mp4", false, 123))
	if video == nil || video.width != 640 || video.height != 360 {
		t.Fatalf("video dimensions = %#v, want 640x360", video)
	}
	sticker := parseEncryptedMedia(dimensionTestStickerMessage(t, 512, 256))
	if sticker == nil || sticker.width != 512 || sticker.height != 256 || sticker.mediaType != whatsmeow.MediaImage {
		t.Fatalf("sticker dimensions = %#v, want 512x256 image", sticker)
	}
}

func TestEncryptedAttachmentDimensionValidation(t *testing.T) {
	for _, test := range []struct {
		width, height uint32
	}{
		{0, 600}, {800, 0}, {20001, 600}, {800, 20001}, {^uint32(0), 600},
	} {
		ref := parseEncryptedMedia(dimensionTestImageMessage(t, test.width, test.height))
		if ref == nil {
			t.Fatal("valid media payload was rejected with its dimensions")
		}
		if ref.width != 0 || ref.height != 0 {
			t.Errorf("dimensions %dx%d = %dx%d, want unknown", test.width, test.height, ref.width, ref.height)
		}
	}
}

func TestEncryptedAttachmentDimensionsMergeAndJSON(t *testing.T) {
	cache := newCacheActionTestCache(77, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	cache.putEncryptedMessage(77, 2, "media", "image", 10, dimensionTestRef(640, 480))
	cache.putEncryptedMessage(77, 2, "media", "image", 11, dimensionTestRef(0, 0))
	messages := cache.messages(77)
	if len(messages) != 1 || messages[0].AttachmentWidth != 640 || messages[0].AttachmentHeight != 480 {
		t.Fatalf("size-less copy erased dimensions: %#v", messages)
	}
	encoded, err := json.Marshal(messages[0])
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{`"attachment_width":640`, `"attachment_height":480`} {
		if !strings.Contains(string(encoded), field) {
			t.Errorf("JSON %s missing %s", encoded, field)
		}
	}
	unknown, err := json.Marshal(message{Text: "plain"})
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{"attachment_width", "attachment_height"} {
		if strings.Contains(string(unknown), field) {
			t.Errorf("unknown dimensions were not omitted: %s", unknown)
		}
	}

	history := newCacheActionTestCache(78, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	history.putEncryptedMessage(78, 2, "media", "image", 10, dimensionTestRef(0, 0))
	if !history.putEncryptedHistoryMessage(78, 2, "media", "image", 11, dimensionTestRef(800, 600)) {
		t.Fatal("history copy with new dimensions was ignored")
	}
	if !history.putEncryptedHistoryMessage(78, 2, "media", "image", 12, dimensionTestRef(0, 0)) {
		// A size-less copy may be a no-op; the known pair must remain either way.
		t.Log("size-less history copy was a no-op")
	}
	messages = history.messages(78)
	if len(messages) != 1 || messages[0].AttachmentWidth != 800 || messages[0].AttachmentHeight != 600 {
		t.Fatalf("history dimensions were not preserved: %#v", messages)
	}
}

func dimensionRegularTable(width, height int64) *table.LSTable {
	return &table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 11, ThreadType: table.ONE_TO_ONE, FolderName: "inbox",
		}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 11, MessageId: "message", SenderId: 2, Text: "media", TimestampMs: 10,
		}},
		LSInsertBlobAttachment: []*table.LSInsertBlobAttachment{{
			ThreadKey: 11, MessageId: "message", AttachmentFbid: "attachment", Filename: "image.png",
			AttachmentType: table.AttachmentTypeImage, PreviewUrl: "https://scontent.xx.fbcdn.net/preview",
			PreviewUrlMimeType: "image/png", PreviewWidth: width, PreviewHeight: height,
		}},
	}
}

func dimensionRegularMessage(t *testing.T, cache *messageCache) message {
	t.Helper()
	messages := cache.messages(11)
	if len(messages) != 1 {
		t.Fatalf("regular messages = %#v, want one", messages)
	}
	return messages[0]
}

func TestRegularAttachmentDimensionsPersistAndDoNotErase(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(88)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(dimensionRegularTable(640, 360))
	if got := dimensionRegularMessage(t, cache); got.AttachmentWidth != 640 || got.AttachmentHeight != 360 {
		t.Fatalf("live regular dimensions = %dx%d", got.AttachmentWidth, got.AttachmentHeight)
	}
	cache = restartCacheStoreTestCache(t, cache, userID)
	if got := dimensionRegularMessage(t, cache); got.AttachmentWidth != 640 || got.AttachmentHeight != 360 {
		t.Fatalf("restored regular dimensions = %dx%d", got.AttachmentWidth, got.AttachmentHeight)
	}
	cache.ingest(dimensionRegularTable(0, 0))
	if got := dimensionRegularMessage(t, cache); got.AttachmentWidth != 640 || got.AttachmentHeight != 360 {
		t.Fatalf("size-less regular copy erased dimensions: %#v", got)
	}
}

func TestRegularAttachmentLargePreviewAndLaterUpdate(t *testing.T) {
	cache := newCacheActionTestCache(11, table.ONE_TO_ONE)
	tbl := dimensionRegularTable(320, 180)
	tbl.LSInsertBlobAttachment[0].PreviewUrlLarge = "https://scontent.xx.fbcdn.net/large"
	tbl.LSUpdateExtraAttachmentColumns = []*table.LSUpdateExtraAttachmentColumns{{
		ThreadKey: 11, MessageID: "message", AttachmentFBID: "attachment",
		PreviewURLLarge: "https://scontent.xx.fbcdn.net/large", PreviewWidthLarge: 1280, PreviewHeightLarge: 720,
	}}
	cache.ingest(tbl)
	if got := dimensionRegularMessage(t, cache); got.AttachmentWidth != 1280 || got.AttachmentHeight != 720 {
		t.Fatalf("large preview dimensions = %dx%d, want 1280x720", got.AttachmentWidth, got.AttachmentHeight)
	}

	later := newCacheActionTestCache(11, table.ONE_TO_ONE)
	later.ingest(dimensionRegularTable(320, 180))
	later.ingest(&table.LSTable{LSUpdateExtraAttachmentColumns: []*table.LSUpdateExtraAttachmentColumns{{
		ThreadKey: 11, MessageID: "message", AttachmentFBID: "attachment",
		PreviewURLLarge: "https://scontent.xx.fbcdn.net/large", PreviewWidthLarge: 1280, PreviewHeightLarge: 720,
	}}})
	if got := dimensionRegularMessage(t, later); got.AttachmentWidth != 1280 || got.AttachmentHeight != 720 {
		t.Fatalf("later large-preview update = %dx%d, want 1280x720", got.AttachmentWidth, got.AttachmentHeight)
	}
}

func TestRegularAttachmentDimensionValidationAndAspectChoice(t *testing.T) {
	for _, test := range []struct {
		width, height int64
	}{{0, 360}, {640, 0}, {-1, 360}, {20001, 360}, {640, 20001}} {
		attachments := regularAttachments(dimensionRegularTable(test.width, test.height))
		if len(attachments) != 1 || attachments[0].Width != 0 || attachments[0].Height != 0 {
			t.Errorf("invalid regular dimensions %dx%d produced %#v", test.width, test.height, attachments)
		}
	}
	previewURL := "https://scontent.xx.fbcdn.net/preview"
	largeURL := "https://scontent.xx.fbcdn.net/large"
	playableURL := "https://scontent.xx.fbcdn.net/playable"
	width, height := regularDimensionsForDownload(
		[]string{playableURL, largeURL, previewURL}, []string{previewURL}, 100, 100,
		regularLargePreview{url: largeURL, width: 400, height: 300},
	)
	if width != 400 || height != 300 {
		t.Fatalf("square crop won over non-square alternative: %dx%d", width, height)
	}
	width, height = regularDimensionsForDownload(
		[]string{playableURL}, []string{previewURL}, 100, 60,
		regularLargePreview{url: largeURL, width: 400, height: 200},
	)
	if width != 0 || height != 0 {
		t.Fatalf("ambiguous aspect ratios were guessed: %dx%d", width, height)
	}
}

func TestOutgoingAttachmentWaitsForEncryptedEcho(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 77, 77, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
	path := transferTestUpload(t, "photo.png", regularTestImage(t, "png"))
	if err := a.cacheOutgoingAttachment(77, "outgoing", path, true); err != nil {
		t.Fatal(err)
	}
	messages := a.cache.messages(77)
	if len(messages) != 1 {
		t.Fatalf("outgoing messages = %#v, want one", messages)
	}
	outgoing := messages[0]
	if outgoing.AttachmentID != "" || outgoing.AttachmentKind != "" || outgoing.AttachmentWidth != 0 || outgoing.AttachmentHeight != 0 {
		t.Fatalf("just-sent image unexpectedly emitted attachment metadata: %#v", outgoing)
	}
	encoded, err := json.Marshal(outgoing)
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{`"attachment_id"`, `"attachment_kind"`, `"attachment_width"`, `"attachment_height"`} {
		if strings.Contains(string(encoded), field) {
			t.Errorf("just-sent JSON %s unexpectedly contains %s", encoded, field)
		}
	}

	a.cache.putEncryptedMessage(77, 1, "outgoing", "Shared an image: photo.png", 20, dimensionTestRef(2, 2))
	messages = a.cache.messages(77)
	if len(messages) != 1 || messages[0].AttachmentID != "outgoing" || messages[0].AttachmentKind != "image" ||
		messages[0].AttachmentWidth != 2 || messages[0].AttachmentHeight != 2 {
		t.Fatalf("encrypted echo did not emit its attachment metadata: %#v", messages)
	}
}
