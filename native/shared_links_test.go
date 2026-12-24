package main

import (
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	arm "go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	xma "go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"go.mau.fi/whatsmeow/proto/waCommon"
	consumer "go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"google.golang.org/protobuf/proto"
)

func testPreview(t *testing.T, size uint64) *waCommon.SubProtocol {
	t.Helper()
	return makeTestImageMessage(t, "image/jpeg", 320, 180, size).GetPayload().GetContent().GetImageMessage().GetImage()
}

func TestSharedLinkEncryptedLiveAndHistory(t *testing.T) {
	card := &xma.ExtendedContentMessage{
		TitleText: proto.String("Bài chia sẻ"),
		Ctas:      []*xma.ExtendedContentMessage_CTA{{NativeURL: proto.String("fb://native"), ActionURL: proto.String("https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.org%2Fpage%3Fx%3D1%26y%3D2")}},
	}
	content := &arm.Armadillo_Content{Content: &arm.Armadillo_Content_ExtendedContentMessage{ExtendedContentMessage: card}}
	evt := encryptedTestEvent(&arm.Armadillo{Payload: &arm.Armadillo_Payload{Payload: &arm.Armadillo_Payload_Content{Content: content}}})
	want := "Bài chia sẻ\nhttps://example.org/page?x=1&y=2"
	got, media, err := convertEncryptedIncomingMessage(evt)
	if err != nil || media != nil || got.text != want {
		t.Fatalf("live: %q, %v", got.text, err)
	}
	a, _ := historyTestApp(t, 12345, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	if err := a.dispatchEncryptedHistoryEvent(&encryptedClient{}, evt); err != nil {
		t.Fatal(err)
	}
	if msgs := a.cache.messages(12345); len(msgs) != 1 || msgs[0].Text != want {
		t.Fatalf("history: %#v", msgs)
	}
	card.Previews = []*waCommon.SubProtocol{{}, testPreview(t, maxMediaSize+1), testPreview(t, 1234)}
	got, media, err = convertEncryptedIncomingMessage(evt)
	if err != nil || got.text != want || media == nil || !media.Image || media.advertisedSize != 1234 {
		t.Fatalf("preview %v, %v", media, err)
	}
	if err := a.dispatchEncryptedHistoryEvent(&encryptedClient{}, evt); err != nil {
		t.Fatal(err)
	}
	if msgs := a.cache.messages(12345); len(msgs) != 1 || msgs[0].Text != want || msgs[0].AttachmentKind != "image" || msgs[0].AttachmentID == "" {
		t.Fatalf("refresh: %#v", msgs)
	}
}

func TestSharedLinkExtendedWithoutBody(t *testing.T) {
	msg := encryptedTestConsumer(&consumer.ConsumerApplication_Content{Content: &consumer.ConsumerApplication_Content_ExtendedTextMessage{
		ExtendedTextMessage: &consumer.ConsumerApplication_ExtendedTextMessage{Thumbnail: testPreview(t, 1234), CanonicalURL: proto.String("https://example.org/share")}}})
	if got, ok := encryptedPlaintext(msg); !ok || got != "https://example.org/share" {
		t.Fatalf("missing URL %q", got)
	}
	evt := encryptedTestEvent(msg)
	got, media, err := convertEncryptedIncomingMessage(evt)
	if err != nil || media == nil || !media.Image || got.text != "https://example.org/share" {
		t.Fatalf("preview: %v, %v", media, err)
	}
	msg.GetPayload().GetContent().GetExtendedTextMessage().Thumbnail = testPreview(t, maxMediaSize+1)
	got, media, err = convertEncryptedIncomingMessage(evt)
	if err != nil || media != nil || got.text != "https://example.org/share" {
		t.Fatal("oversize preview should retain link only")
	}
}

func TestSharedLinkRegular(t *testing.T) {
	a, _ := historyTestApp(t, 2, table.ONE_TO_ONE)
	const link = "https://example.org/post"
	tbl := &table.LSTable{
		LSInsertMessage:       []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "a", SenderId: 2, TimestampMs: 1}, {ThreadKey: 2, MessageId: "b", Text: link, SenderId: 2, TimestampMs: 2}},
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{ThreadKey: 2, MessageId: "a", TitleText: "Example", PreviewUrlFallback: "https://s.example.fbcdn.net/preview.jpg"}, {ThreadKey: 2, MessageId: "b", ActionUrl: link, PreviewUrl: "https://example.org/preview.jpg"}},
		LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{{ThreadKey: 3, MessageId: "a", ActionUrl: "https://other.invalid"}, {ThreadKey: 2, MessageId: "a", ActionUrl: link}},
	}
	a.cache.ingest(tbl)
	a.cache.ingest(tbl)
	msgs := a.cache.messages(2)
	if len(msgs) != 2 || msgs[0].Text != "Example\n"+link || msgs[1].Text != link || msgs[0].AttachmentKind != "image" || msgs[1].AttachmentID != "" {
		t.Fatalf("messages: %#v", msgs)
	}
}

func TestSharedLinkRejectsUnsafeDestinations(t *testing.T) {
	for _, raw := range []string{"javascript:alert(1)", "file:///private", "https://user:pass@example.org", "https://s.example.fbcdn.net/file", "https://l.facebook.com/l.php?u=file%3A%2F%2F%2Ffoo", "https://example.org/\nfoo"} {
		if shareURL(raw) != "" {
			t.Errorf("unexpected link %q", raw)
		}
	}
}

func TestProviderImage(t *testing.T) {
	t.Setenv("M_TUI_DISABLE_LINK_PREVIEWS", "")
	const yt = "https://i.ytimg.com/vi/jNQXAC9IVRw/mqdefault.jpg"
	const gh = "https://opengraph.githubassets.com/1/golang/go"
	for input, want := range map[string]string{
		"see https://youtu.be/jNQXAC9IVRw?si=secret":         yt,
		"https://www.youtube.com/watch?v=jNQXAC9IVRw&t=2":    yt,
		"https://youtube.com/shorts/jNQXAC9IVRw":             yt,
		"https://github.com/golang/go/issues/123?token=test": gh,
		"https://github.com/golang/go.git":                   gh,
		"https://github.com.attacker.invalid/golang/go":      "",
		"https://github.com/abc/../x":                        "",
		"https://github.com/abc/%2Fsecret":                   "",
		"https://youtu.be/short":                             "",
		"https://youtube.com@other.org/watch?v=jNQXAC9IVRw":  "",
	} {
		if got := providerImage(input); got != want {
			t.Errorf("%s got %q", input, got)
		}
	}
	a, _ := historyTestApp(t, 2, table.ONE_TO_ONE)
	a.cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "m:1", SenderId: 2, TimestampMs: 1, Text: "https://github.com/golang/go"}}})
	msg := a.cache.messages(2)[0]
	if msg.AttachmentKind != "image" || a.cache.previewURL(2, msg.AttachmentID) != gh || a.cache.previewURL(3, msg.AttachmentID) != "" {
		t.Fatal("bad preview lookup")
	}
	t.Setenv("M_TUI_DISABLE_LINK_PREVIEWS", "1")
	if a.cache.messages(2)[0].AttachmentID != "" || a.cache.previewURL(2, msg.AttachmentID) != "" {
		t.Fatal("opt out failed")
	}
}
