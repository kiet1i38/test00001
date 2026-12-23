package main

import (
	"encoding/json"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
)

func attachmentMetadataTestRef(mediaType whatsmeow.MediaType, image bool, size uint64) *mediaRef {
	ref := cacheStoreTestMediaRef()
	ref.mediaType = mediaType
	ref.Image = image
	ref.advertisedSize = size
	return ref
}

func attachmentMetadataTestAudio(t *testing.T) *mediaRef {
	t.Helper()
	message := &waConsumerApplication.ConsumerApplication_AudioMessage{}
	if err := message.Set(&waMediaTransport.AudioTransport{
		Integral:  &waMediaTransport.AudioTransport_Integral{Transport: makeTestMediaTransport("audio/ogg", 456, 0, 0)},
		Ancillary: &waMediaTransport.AudioTransport_Ancillary{},
	}); err != nil {
		t.Fatal(err)
	}
	consumer := &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_AudioMessage{AudioMessage: message},
				},
			},
		},
	}
	ref := parseEncryptedMedia(consumer)
	if ref == nil {
		t.Fatal("audio payload was not parsed")
	}
	return ref
}

func attachmentMetadataTestByID(items []message) map[string]message {
	result := make(map[string]message, len(items))
	for _, item := range items {
		result[item.AttachmentID] = item
	}
	return result
}

func TestEncryptedAttachmentMetadataLiveAndRestored(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(4242)
	cache := newCacheStoreTestCache(t, userID)
	tests := []struct {
		id        string
		mediaType whatsmeow.MediaType
		image     bool
		size      uint64
		kind      string
	}{
		{id: "image", mediaType: whatsmeow.MediaImage, image: true, size: 101, kind: "image"},
		{id: "video", mediaType: whatsmeow.MediaVideo, size: 202, kind: "video"},
		{id: "audio", mediaType: whatsmeow.MediaAudio, size: 303, kind: "audio"},
		{id: "file", mediaType: whatsmeow.MediaDocument, size: 404, kind: "file"},
		{id: "unknown", mediaType: whatsmeow.MediaType("unknown"), size: 505, kind: "file"},
	}
	for i, test := range tests {
		cache.putEncryptedMessage(99, 2, test.id, "media", int64(i+1), attachmentMetadataTestRef(test.mediaType, test.image, test.size))
	}
	live := attachmentMetadataTestByID(cache.messages(99))
	checked := attachmentMetadataTestByID(cache.messagesWithAttachmentChecker(99, func(string) bool { return true }))
	unchecked := attachmentMetadataTestByID(cache.messagesWithAttachmentChecker(99, func(string) bool { return false }))
	for _, test := range tests {
		for source, items := range map[string]map[string]message{"live": live, "checked": checked, "unchecked": unchecked} {
			item := items[test.id]
			if item.AttachmentKind != test.kind || item.AttachmentSize != int64(test.size) {
				t.Errorf("%s %s metadata = %q/%d, want %q/%d", source, test.id, item.AttachmentKind, item.AttachmentSize, test.kind, test.size)
			}
		}
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	restored := attachmentMetadataTestByID(cache.messages(99))
	for _, test := range tests {
		item := restored[test.id]
		if item.AttachmentKind != test.kind || item.AttachmentSize != int64(test.size) {
			t.Errorf("restored %s metadata = %q/%d, want %q/%d", test.id, item.AttachmentKind, item.AttachmentSize, test.kind, test.size)
		}
	}
}

func TestEncryptedAttachmentGIFAndAudioParsing(t *testing.T) {
	gifVideo := parseEncryptedMedia(makeTestVideoMessage(t, "image/gif", true, 123))
	if gifVideo == nil || encryptedAttachmentKind(gifVideo.mediaType, gifVideo.Image) != "video" {
		t.Fatalf("GIF-playback video kind = %#v", gifVideo)
	}
	gifImage := parseEncryptedMedia(makeTestImageMessage(t, "image/gif", 10, 10, 123))
	if gifImage == nil || encryptedAttachmentKind(gifImage.mediaType, gifImage.Image) != "image" {
		t.Fatalf("image/gif image kind = %#v", gifImage)
	}
	audio := attachmentMetadataTestAudio(t)
	if encryptedAttachmentKind(audio.mediaType, audio.Image) != "audio" || encryptedAttachmentSize(audio.advertisedSize) != 456 {
		t.Fatalf("audio metadata = %#v", audio)
	}
}

func TestRegularAttachmentMetadataLiveAndRestored(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(4343)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{ThreadKey: 2, ThreadType: table.ONE_TO_ONE}},
		LSInsertMessage:          []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "media", SenderId: 2, TimestampMs: 10}},
		LSInsertBlobAttachment: []*table.LSInsertBlobAttachment{
			{ThreadKey: 2, MessageId: "media", AttachmentFbid: "image", Filename: "image.png", AttachmentType: table.AttachmentTypeImage, PlayableUrl: "https://scontent.xx.fbcdn.net/image", PlayableUrlMimeType: "image/png", Filesize: 101},
			{ThreadKey: 2, MessageId: "media", AttachmentFbid: "video", Filename: "video.mp4", AttachmentType: table.AttachmentTypeVideo, PlayableUrl: "https://video.xx.fbcdn.net/video", PlayableUrlMimeType: "video/mp4", Filesize: 202},
			{ThreadKey: 2, MessageId: "media", AttachmentFbid: "audio", Filename: "audio.ogg", AttachmentType: table.AttachmentTypeAudio, PlayableUrl: "https://audio.xx.fbcdn.net/audio", PlayableUrlMimeType: "audio/ogg", Filesize: 303},
			{ThreadKey: 2, MessageId: "media", AttachmentFbid: "file", Filename: "file.txt", AttachmentType: table.AttachmentTypeFile, PlayableUrl: "https://cdn.facebook.com/file", PlayableUrlMimeType: "text/plain", Filesize: 404},
		},
	})
	want := map[string]struct {
		kind string
		size int64
	}{
		"image": {kind: "image", size: 101},
		"video": {kind: "video", size: 202},
		"audio": {kind: "audio", size: 303},
		"file":  {kind: "file", size: 404},
	}
	live := attachmentMetadataTestByID(cache.messages(2))
	if len(live) != len(want) {
		t.Fatalf("live regular attachments = %#v", live)
	}
	for id, expected := range want {
		item := live[id]
		if item.AttachmentKind != expected.kind || item.AttachmentSize != expected.size {
			t.Errorf("live %s metadata = %q/%d", id, item.AttachmentKind, item.AttachmentSize)
		}
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	restored := attachmentMetadataTestByID(cache.messages(2))
	if len(restored) != len(want) {
		t.Fatalf("restored regular attachments = %#v", restored)
	}
	for id, expected := range want {
		item := restored[id]
		if item.AttachmentKind != expected.kind || item.AttachmentSize != expected.size {
			t.Errorf("restored %s metadata = %q/%d", id, item.AttachmentKind, item.AttachmentSize)
		}
		if _, ok := cache.regularAttachment(2, id); ok {
			t.Errorf("restored %s unexpectedly retained downloadable URL data", id)
		}
	}
}

func TestAttachmentMetadataJSONAndUnsentOmission(t *testing.T) {
	withMetadata, err := json.Marshal(message{AttachmentID: "attachment", AttachmentKind: "image", AttachmentSize: 123})
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{`"attachment_id":"attachment"`, `"attachment_kind":"image"`, `"attachment_size":123`} {
		if !strings.Contains(string(withMetadata), field) {
			t.Errorf("metadata JSON %s missing %s", withMetadata, field)
		}
	}
	withoutMetadata, err := json.Marshal(message{Text: "plain"})
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{"attachment_id", "attachment_kind", "attachment_size"} {
		if strings.Contains(string(withoutMetadata), field) {
			t.Errorf("empty metadata JSON %s contains %s", withoutMetadata, field)
		}
	}

	cache := newCacheActionTestCache(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	cache.putEncryptedMessage(99, 1, "unsent", "secret", 10, attachmentMetadataTestRef(whatsmeow.MediaImage, true, 123))
	cache.applyEncryptedRevoke(99, 1, "unsent", 20)
	messages := cache.messages(99)
	if len(messages) != 1 || !messages[0].Unsent || messages[0].AttachmentID != "" || messages[0].AttachmentKind != "" || messages[0].AttachmentSize != 0 {
		t.Fatalf("unsent metadata was exposed: %#v", messages)
	}
	encoded, err := json.Marshal(messages[0])
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{"attachment_id", "attachment_kind", "attachment_size"} {
		if strings.Contains(string(encoded), field) {
			t.Errorf("unsent JSON %s contains %s", encoded, field)
		}
	}
}
