package main

import (
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

// Helper to build an Armadillo message with ExtendedContentMessage.
func makeArmadilloXMAEvent(targetType waArmadilloXMA.ExtendedContentMessage_ExtendedContentType, messageText, title string, ctas []*waArmadilloXMA.ExtendedContentMessage_CTA) *events.FBMessage {
	extended := &waArmadilloXMA.ExtendedContentMessage{
		TargetType:  &targetType,
		MessageText: proto.String(messageText),
		TitleText:   proto.String(title),
		Ctas:        ctas,
	}
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessage{
						ExtendedContentMessage: extended,
					},
				},
			},
		},
	}
	return encryptedTestEvent(armadilloMsg)
}

func TestXMASanitizeText(t *testing.T) {
	tests := []struct {
		name  string
		input string
		want  string
	}{
		{"clean", "hello world", "hello world"},
		{"control chars", "hello\x00\x01\x02world", "helloworld"},
		{"newline preserved", "hello\nworld", "hello\nworld"},
		{"tab preserved", "hello\tworld", "hello\tworld"},
		{"carriage return removed", "hello\rworld", "helloworld"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := sanitizeXMAText(test.input)
			if got != test.want {
				t.Errorf("sanitizeXMAText(%q) = %q, want %q", test.input, got, test.want)
			}
		})
	}
}

func TestXMASanitizeTitle(t *testing.T) {
	// Title capped at 200 runes.
	longTitle := strings.Repeat("a", 250)
	got := sanitizeXMATitle(longTitle)
	if len([]rune(got)) != 200 {
		t.Errorf("sanitizeXMATitle capped to %d runes, want 200", len([]rune(got)))
	}

	// Control chars stripped.
	got = sanitizeXMATitle("hello\x00world")
	if got != "helloworld" {
		t.Errorf("sanitizeXMATitle(%q) = %q, want %q", "hello\x00world", got, "helloworld")
	}

	// Newlines become spaces (single-line titles).
	got = sanitizeXMATitle("line one\nline two")
	if got != "line one line two" {
		t.Errorf("sanitizeXMATitle(newlines) = %q, want %q", got, "line one line two")
	}

	// Leading/trailing whitespace trimmed.
	got = sanitizeXMATitle("  padded  ")
	if got != "padded" {
		t.Errorf("sanitizeXMATitle(padded) = %q, want %q", got, "padded")
	}
}

func TestXMAResolveFacebookRedirect(t *testing.T) {
	tests := []struct {
		name  string
		input string
		want  string
	}{
		{"l.facebook.com", "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpage", "https://example.com/page"},
		{"lm.facebook.com", "https://lm.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpage", "https://example.com/page"},
		{"fbclid removed", "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpage%3Ffbclid%3Dabc123%26other%3Dvalue", "https://example.com/page?other=value"},
		{"fbclid removed order preserved", "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpage%3Fa%3D1%26fbclid%3Dxyz%26b%3D2", "https://example.com/page?a=1&b=2"},
		{"not facebook", "https://example.com/page", "https://example.com/page"},
		{"facebook wrong path", "https://l.facebook.com/other.php?u=https%3A%2F%2Fexample.com", "https://l.facebook.com/other.php?u=https%3A%2F%2Fexample.com"},
		{"facebook no u param", "https://l.facebook.com/l.php", "https://l.facebook.com/l.php"},
		{"facebook non-http target", "https://l.facebook.com/l.php?u=ftp%3A%2F%2Fexample.com", "https://l.facebook.com/l.php?u=ftp%3A%2F%2Fexample.com"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := resolveFacebookRedirect(test.input)
			if got != test.want {
				t.Errorf("resolveFacebookRedirect(%q) = %q, want %q", test.input, got, test.want)
			}
		})
	}
}

func TestNormalizeXMALink(t *testing.T) {
	tests := []struct {
		name  string
		input string
		want  string
	}{
		{"plain https", "https://example.com/page", "https://example.com/page"},
		{"plain http kept", "http://example.com/page", "http://example.com/page"},
		{"empty", "", ""},
		{"not a url", "not-a-url", ""},
		{"ftp scheme", "ftp://example.com/page", ""},
		{"messenger scheme", "messenger://location_share?lat=1&long=2", ""},
		{"no host", "https:///path", ""},
		{"fbclid stripped", "https://example.com/page?fbclid=abc123", "https://example.com/page"},
		{"fbclid stripped with other params", "https://example.com/page?a=1&fbclid=abc&b=2", "https://example.com/page?a=1&b=2"},
		{"fbclid only leading", "https://example.com/page?fbclid=abc&b=2", "https://example.com/page?b=2"},
		{"redirect unwrapped", "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Freal", "https://example.com/real"},
		{"redirect unwrapped with fbclid", "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Freal%3Ffbclid%3Dabc", "https://example.com/real"},
		{"too long", "https://example.com/" + strings.Repeat("a", maxXMAURLBytes), ""},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			if got := normalizeXMALink(test.input); got != test.want {
				t.Errorf("normalizeXMALink(%q) = %q, want %q", test.input, got, test.want)
			}
		})
	}
}

func TestXMAURLInText(t *testing.T) {
	tests := []struct {
		name string
		text string
		link string
		want bool
	}{
		{"exact match", "check https://example.com out", "https://example.com", true},
		{"trailing slash in text", "check https://example.com/ out", "https://example.com", true},
		{"trailing slash in link", "check https://example.com out", "https://example.com/", true},
		{"not present", "check example out", "https://example.com", false},
		{"empty link", "text", "", false},
		{"scheme-less match", "check example.com/a out", "https://example.com/a", true},
		{"scheme-less with trailing slash", "check example.com/a/ out", "https://example.com/a", true},
		{"boundary: longer path not matched", "check https://example.com/abc out", "https://example.com/a", false},
		{"boundary: scheme-less longer path", "check example.com/abc out", "https://example.com/a", false},
		{"boundary: preceded by path char", "check xexample.com/a out", "https://example.com/a", false},
		{"boundary: followed by space", "check https://example.com/a rest", "https://example.com/a", true},
		{"boundary: followed by punctuation", "see https://example.com/a,", "https://example.com/a", true},
		{"tracking param in text", "see https://example.com/post?fbclid=123 out", "https://example.com/post", true},
		{"tracking param in link", "see https://example.com/post out", "https://example.com/post?fbclid=123", true},
		{"different fbclid values", "see https://example.com/post?fbclid=aaa out", "https://example.com/post?fbclid=bbb", true},
		{"utm params in text", "see https://example.com/post?utm_source=fb&utm_medium=social out", "https://example.com/post", true},
		{"utm params in link", "see https://example.com/post out", "https://example.com/post?utm_campaign=x", true},
		{"facebook redirect in text", "see https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpost out", "https://example.com/post", true},
		{"lm facebook redirect in text", "see https://lm.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpost out", "https://example.com/post", true},
		{"scheme-less with fbclid", "see example.com/post?fbclid=1 out", "https://example.com/post", true},
		{"http vs https", "see http://example.com/post out", "https://example.com/post", true},
		{"query order differs", "see https://example.com/post?b=2&a=1 out", "https://example.com/post?a=1&b=2", true},
		{"tracking plus real param", "see https://example.com/post?fbclid=1&a=1 out", "https://example.com/post?a=1", true},
		{"different query value is not a duplicate", "see https://example.com/post?a=1 out", "https://example.com/post?a=2", false},
		{"extra query param is not a duplicate", "see https://example.com/post?a=1&b=2 out", "https://example.com/post?a=1", false},
		{"longer path with tracking is not a duplicate", "see https://example.com/abc?fbclid=1 out", "https://example.com/a", false},
		{"different path with tracking is not a duplicate", "see https://example.com/other?fbclid=1 out", "https://example.com/post", false},
		{"embedded in punctuation", "see (https://example.com/post?fbclid=1), done", "https://example.com/post", true},
		{"trailing sentence period", "see https://example.com/post.", "https://example.com/post", true},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := xmaURLInText(test.text, test.link)
			if got != test.want {
				t.Errorf("xmaURLInText(%q, %q) = %v, want %v", test.text, test.link, got, test.want)
			}
		})
	}
}

func TestXMLinkShareText(t *testing.T) {
	tests := []struct {
		name        string
		messageText string
		link        string
		title       string
		want        string
	}{
		{
			name:        "text only, no link no title",
			messageText: "hello",
			link:        "",
			title:       "",
			want:        "hello",
		},
		{
			name:        "text with link not in text",
			messageText: "check this",
			link:        "https://example.com",
			title:       "",
			want:        "check this\nhttps://example.com",
		},
		{
			name:        "text with link already in text",
			messageText: "check https://example.com",
			link:        "https://example.com",
			title:       "",
			want:        "check https://example.com",
		},
		{
			name:        "text with link and title",
			messageText: "check this",
			link:        "https://example.com",
			title:       "Example Title",
			want:        "check this\nhttps://example.com\nExample Title",
		},
		{
			name:        "text with title already in text",
			messageText: "check Example Title",
			link:        "https://example.com",
			title:       "Example Title",
			want:        "check Example Title\nhttps://example.com",
		},
		{
			name:        "empty text with link and title",
			messageText: "",
			link:        "https://example.com",
			title:       "Example Title",
			want:        "https://example.com\nExample Title",
		},
		{
			name:        "empty text with link only",
			messageText: "",
			link:        "https://example.com",
			title:       "",
			want:        "https://example.com",
		},
		{
			name:        "empty text with title only",
			messageText: "",
			link:        "",
			title:       "Example Title",
			want:        "Example Title",
		},
		{
			name:        "all empty",
			messageText: "",
			link:        "",
			title:       "",
			want:        "",
		},
		{
			name:        "link with trailing slash already in text",
			messageText: "check https://example.com/",
			link:        "https://example.com",
			title:       "",
			want:        "check https://example.com/",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := buildXMLinkShareText(test.messageText, test.link, test.title)
			if got != test.want {
				t.Errorf("buildXMLinkShareText(%q, %q, %q) = %q, want %q",
					test.messageText, test.link, test.title, got, test.want)
			}
		})
	}
}

func TestXMAUsableLink(t *testing.T) {
	tests := []struct {
		name string
		ctas []*waArmadilloXMA.ExtendedContentMessage_CTA
		want string
	}{
		{
			name: "nativeURL preferred",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/native"), ActionURL: proto.String("https://example.com/action")},
			},
			want: "https://example.com/native",
		},
		{
			name: "actionURL fallback",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{ActionURL: proto.String("https://example.com/action")},
			},
			want: "https://example.com/action",
		},
		{
			name: "first valid CTA wins",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("not-a-url")},
				{NativeURL: proto.String("https://example.com/second")},
			},
			want: "https://example.com/second",
		},
		{
			name: "facebook redirect unwrapped",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Freal")},
			},
			want: "https://example.com/real",
		},
		{
			name: "non-http scheme skipped",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("ftp://example.com")},
				{NativeURL: proto.String("https://example.com/good")},
			},
			want: "https://example.com/good",
		},
		{
			name: "no host skipped",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https:///path")},
			},
			want: "",
		},
		{
			name: "nil CTA skipped",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				nil,
				{NativeURL: proto.String("https://example.com")},
			},
			want: "https://example.com",
		},
		{
			name: "empty ctas",
			ctas: nil,
			want: "",
		},
		{
			name: "url too long omitted",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/" + strings.Repeat("a", 2100))},
			},
			want: "",
		},
		{
			name: "fbclid stripped from nativeURL",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/article?fbclid=abc123")},
			},
			want: "https://example.com/article",
		},
		{
			name: "fbclid stripped from actionURL fallback",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("messenger://share"), ActionURL: proto.String("https://example.com/article?fbclid=abc123&a=1")},
			},
			want: "https://example.com/article?a=1",
		},
		{
			name: "redirect with fbclid unwrapped without tracking",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Freal%3Ffbclid%3Dabc%26a%3D1")},
			},
			want: "https://example.com/real?a=1",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			content := &waArmadilloXMA.ExtendedContentMessage{Ctas: test.ctas}
			got := xmaUsableLink(content)
			if got != test.want {
				t.Errorf("xmaUsableLink() = %q, want %q", got, test.want)
			}
		})
	}
}

func TestConvertEncryptedIncomingMessageArmadilloLinkShare(t *testing.T) {
	linkShare := waArmadilloXMA.ExtendedContentMessage_MSG_EXTERNAL_LINK_SHARE

	tests := []struct {
		name        string
		messageText string
		title       string
		ctas        []*waArmadilloXMA.ExtendedContentMessage_CTA
		wantText    string
		wantErr     bool
	}{
		{
			name:        "link not in text",
			messageText: "Check this out",
			title:       "Example Article",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/article")},
			},
			wantText: "Check this out\nhttps://example.com/article\nExample Article",
		},
		{
			name:        "link already in text",
			messageText: "Check https://example.com/article",
			title:       "Example Article",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/article")},
			},
			wantText: "Check https://example.com/article\nExample Article",
		},
		{
			name:        "no link no title just text",
			messageText: "hello there",
			title:       "",
			ctas:        nil,
			wantText:    "hello there",
		},
		{
			name:        "no usable link shows text and title",
			messageText: "some text",
			title:       "Some Title",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("not-a-valid-url")},
			},
			wantText: "some text\nSome Title",
		},
		{
			name:        "nothing usable shows unsupported label",
			messageText: "",
			title:       "",
			ctas:        nil,
			wantText:    unsupportedMessageLabel,
		},
		{
			name:        "facebook redirect shows real target",
			messageText: "look",
			title:       "",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Freal")},
			},
			wantText: "look\nhttps://example.com/real",
		},
		{
			name:        "text tracking parameter is not duplicated",
			messageText: "Check https://example.com/article?fbclid=123",
			title:       "Example Article",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/article")},
			},
			wantText: "Check https://example.com/article?fbclid=123\nExample Article",
		},
		{
			name:        "cta tracking parameter is stripped",
			messageText: "Check this",
			title:       "",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/article?fbclid=123")},
			},
			wantText: "Check this\nhttps://example.com/article",
		},
		{
			name:        "different tracking values are one link",
			messageText: "Check https://example.com/article?fbclid=one&utm_source=fb",
			title:       "",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/article?fbclid=two")},
			},
			wantText: "Check https://example.com/article?fbclid=one&utm_source=fb",
		},
		{
			name:        "different query value still adds the link",
			messageText: "Check https://example.com/article?a=1",
			title:       "",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/article?a=2")},
			},
			wantText: "Check https://example.com/article?a=1\nhttps://example.com/article?a=2",
		},
		{
			name:        "different path still adds the link",
			messageText: "Check https://example.com/a",
			title:       "",
			ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
				{NativeURL: proto.String("https://example.com/abc")},
			},
			wantText: "Check https://example.com/a\nhttps://example.com/abc",
		},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			evt := makeArmadilloXMAEvent(linkShare, test.messageText, test.title, test.ctas)
			converted, _, err := convertEncryptedIncomingMessage(evt)
			if test.wantErr {
				if err == nil {
					t.Fatal("expected error, got nil")
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if converted.text != test.wantText {
				t.Errorf("text = %q, want %q", converted.text, test.wantText)
			}
			if converted.kind != encryptedIncomingText {
				t.Errorf("kind = %v, want encryptedIncomingText", converted.kind)
			}
		})
	}
}

func TestConvertEncryptedIncomingMessageArmadilloLocationShare(t *testing.T) {
	locationType := waArmadilloXMA.ExtendedContentMessage_MSG_LOCATION_SHARING

	extended := &waArmadilloXMA.ExtendedContentMessage{
		TargetType:   &locationType,
		TitleText:    proto.String("Central Park"),
		SubtitleText: proto.String("New York"),
		Ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
			{NativeURL: proto.String("messenger://location_share?lat=40.785091&long=-73.968285")},
		},
	}
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessage{
						ExtendedContentMessage: extended,
					},
				},
			},
		},
	}
	evt := encryptedTestEvent(armadilloMsg)
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	want := "[Location] Central Park\n40.785091, -73.968285"
	if converted.text != want {
		t.Errorf("text = %q, want %q", converted.text, want)
	}
}

func TestConvertEncryptedIncomingMessageArmadilloGallery(t *testing.T) {
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ImageGalleryMessage_{
						ImageGalleryMessage: &waArmadilloApplication.Armadillo_Content_ImageGalleryMessage{},
					},
				},
			},
		},
	}
	evt := encryptedTestEvent(armadilloMsg)
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if converted.text != "[Photos: open in Messenger]" {
		t.Errorf("text = %q, want %q", converted.text, "[Photos: open in Messenger]")
	}
}

func TestConvertEncryptedIncomingMessageArmadilloSticker(t *testing.T) {
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_CommonSticker_{
						CommonSticker: &waArmadilloApplication.Armadillo_Content_CommonSticker{},
					},
				},
			},
		},
	}
	evt := encryptedTestEvent(armadilloMsg)
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if converted.text != "[Sticker: open in Messenger]" {
		t.Errorf("text = %q, want %q", converted.text, "[Sticker: open in Messenger]")
	}
}

func TestConvertEncryptedIncomingMessageArmadilloBump(t *testing.T) {
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_BumpExistingMessage_{
						BumpExistingMessage: &waArmadilloApplication.Armadillo_Content_BumpExistingMessage{},
					},
				},
			},
		},
	}
	evt := encryptedTestEvent(armadilloMsg)
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if converted.text != "[Bumped a message]" {
		t.Errorf("text = %q, want %q", converted.text, "[Bumped a message]")
	}
}

func TestConvertEncryptedIncomingMessageArmadilloRavenViewOnce(t *testing.T) {
	viewOnce := waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_RavenMessage_{
						RavenMessage: &waArmadilloApplication.Armadillo_Content_RavenMessage{
							EphemeralType: &viewOnce,
						},
					},
				},
			},
		},
	}
	evt := encryptedTestEvent(armadilloMsg)
	converted, media, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if media != nil {
		t.Fatalf("media = %#v, want nil", media)
	}
	if converted.text != "[View-once message: open in Messenger]" {
		t.Errorf("text = %q, want view-once message label", converted.text)
	}
}

func TestConvertEncryptedIncomingMessageArmadilloScreenshotIgnored(t *testing.T) {
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ScreenshotAction_{
						ScreenshotAction: &waArmadilloApplication.Armadillo_Content_ScreenshotAction{},
					},
				},
			},
		},
	}
	evt := encryptedTestEvent(armadilloMsg)
	_, _, err := convertEncryptedIncomingMessage(evt)
	if err != errUnsupportedEncryptedMessage {
		t.Errorf("error = %v, want errUnsupportedEncryptedMessage", err)
	}
}

func TestConvertEncryptedIncomingMessageArmadilloNetworkVerificationIgnored(t *testing.T) {
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_NetworkVerificationMessage_{
						NetworkVerificationMessage: &waArmadilloApplication.Armadillo_Content_NetworkVerificationMessage{},
					},
				},
			},
		},
	}
	evt := encryptedTestEvent(armadilloMsg)
	_, _, err := convertEncryptedIncomingMessage(evt)
	if err != errUnsupportedEncryptedMessage {
		t.Errorf("error = %v, want errUnsupportedEncryptedMessage", err)
	}
}

func TestConvertEncryptedIncomingMessageConsumerLocation(t *testing.T) {
	lat, lng := 40.785091, -73.968285
	content := &waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_LocationMessage{
			LocationMessage: &waConsumerApplication.ConsumerApplication_LocationMessage{
				Location: &waConsumerApplication.ConsumerApplication_Location{
					DegreesLatitude:  &lat,
					DegreesLongitude: &lng,
					Name:             proto.String("Central Park"),
				},
				Address: proto.String("New York, NY"),
			},
		},
	}
	evt := encryptedTestEvent(encryptedTestConsumer(content))
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(converted.text, "[Location]") {
		t.Errorf("text = %q, want it to contain [Location]", converted.text)
	}
	if !strings.Contains(converted.text, "Central Park") {
		t.Errorf("text = %q, want it to contain Central Park", converted.text)
	}
}

func TestConvertEncryptedIncomingMessageConsumerContact(t *testing.T) {
	content := &waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ContactMessage{
			ContactMessage: &waConsumerApplication.ConsumerApplication_ContactMessage{},
		},
	}
	evt := encryptedTestEvent(encryptedTestConsumer(content))
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if converted.text != "[Contact: open in Messenger]" {
		t.Errorf("text = %q, want %q", converted.text, "[Contact: open in Messenger]")
	}
}

func TestConvertEncryptedIncomingMessageConsumerPoll(t *testing.T) {
	content := &waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_PollCreationMessage{
			PollCreationMessage: &waConsumerApplication.ConsumerApplication_PollCreationMessage{
				Name: proto.String("Favorite color"),
			},
		},
	}
	evt := encryptedTestEvent(encryptedTestConsumer(content))
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if converted.text != "[Poll: Favorite color]" {
		t.Errorf("text = %q, want %q", converted.text, "[Poll: Favorite color]")
	}
}

func TestConvertEncryptedIncomingMessageConsumerGroupInvite(t *testing.T) {
	content := &waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_GroupInviteMessage{
			GroupInviteMessage: &waConsumerApplication.ConsumerApplication_GroupInviteMessage{
				GroupName: proto.String("Awesome Group"),
			},
		},
	}
	evt := encryptedTestEvent(encryptedTestConsumer(content))
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if converted.text != "[Group invite: Awesome Group]" {
		t.Errorf("text = %q, want %q", converted.text, "[Group invite: Awesome Group]")
	}
}

func TestConvertEncryptedIncomingMessageExtendedTextCanonicalURL(t *testing.T) {
	content := &waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ExtendedTextMessage{
			ExtendedTextMessage: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("check this out")},
				CanonicalURL: proto.String("https://example.com/article"),
			},
		},
	}
	evt := encryptedTestEvent(encryptedTestConsumer(content))
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	want := "check this out\nhttps://example.com/article"
	if converted.text != want {
		t.Errorf("text = %q, want %q", converted.text, want)
	}
}

func TestConvertEncryptedIncomingMessageExtendedTextURLAlreadyPresent(t *testing.T) {
	content := &waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ExtendedTextMessage{
			ExtendedTextMessage: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("check https://example.com/article")},
				CanonicalURL: proto.String("https://example.com/article"),
			},
		},
	}
	evt := encryptedTestEvent(encryptedTestConsumer(content))
	converted, _, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	want := "check https://example.com/article"
	if converted.text != want {
		t.Errorf("text = %q, want %q", converted.text, want)
	}
}

func TestConvertEncryptedIncomingMessageNilPayloadNoPanic(t *testing.T) {
	// Nil Armadillo payload should not panic.
	armadilloMsg := &waArmadilloApplication.Armadillo{}
	evt := encryptedTestEvent(armadilloMsg)
	_, _, err := convertEncryptedIncomingMessage(evt)
	if err == nil {
		t.Error("expected error for nil Armadillo payload")
	}

	// Armadillo with nil content should not panic.
	armadilloMsg2 := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{},
	}
	evt2 := encryptedTestEvent(armadilloMsg2)
	_, _, err = convertEncryptedIncomingMessage(evt2)
	if err == nil {
		t.Error("expected error for nil Armadillo content")
	}
}

func TestEncryptedIncomingEventKindArmadillo(t *testing.T) {
	linkShare := waArmadilloXMA.ExtendedContentMessage_MSG_EXTERNAL_LINK_SHARE
	evt := makeArmadilloXMAEvent(linkShare, "text", "title", nil)
	kind := encryptedIncomingEventKind(evt)
	if kind != "armadillo_xma" {
		t.Errorf("kind = %q, want %q", kind, "armadillo_xma")
	}
}

func TestEncryptedIncomingEventKindConsumerLocation(t *testing.T) {
	content := &waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_LocationMessage{
			LocationMessage: &waConsumerApplication.ConsumerApplication_LocationMessage{},
		},
	}
	evt := encryptedTestEvent(encryptedTestConsumer(content))
	kind := encryptedIncomingEventKind(evt)
	if kind != "location" {
		t.Errorf("kind = %q, want %q", kind, "location")
	}
}

func TestRegularXMAEnrichment(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(999)

	// Create a regular (non-encrypted) thread.
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: 42, ThreadType: table.ONE_TO_ONE, FolderName: "inbox",
	}}})

	// Test 1: XMA arrives before the message.
	xmaTable := &table.LSTable{
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey:      42,
			MessageId:      "msg1",
			AttachmentFbid: "att1",
			TitleText:      "Example Title",
			ActionUrl:      "https://example.com/article",
		}},
		LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{{
			AttachmentFbid: "att1",
			ThreadKey:      42,
			MessageId:      "msg1",
			NativeUrl:      "https://example.com/article",
		}},
	}
	cache.ingest(xmaTable)

	// Now the message arrives.
	msgTable := &table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg1",
			SenderId:    100,
			Text:        "check this",
			TimestampMs: 1000,
		}},
	}
	cache.ingest(msgTable)

	msgs := cache.messages(42)
	if len(msgs) != 1 {
		t.Fatalf("expected 1 message, got %d", len(msgs))
	}
	want := "check this\nhttps://example.com/article\nExample Title"
	if msgs[0].Text != want {
		t.Errorf("XMA before message: text = %q, want %q", msgs[0].Text, want)
	}

	// Test 2: Re-ingest the same XMA table - should not duplicate lines.
	cache.ingest(xmaTable)
	msgs = cache.messages(42)
	if len(msgs) != 1 {
		t.Fatalf("after re-ingest: expected 1 message, got %d", len(msgs))
	}
	if msgs[0].Text != want {
		t.Errorf("after re-ingest: text = %q, want %q (no duplication)", msgs[0].Text, want)
	}

	// Test 3: XMA arrives after the message (different message).
	msgTable2 := &table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg2",
			SenderId:    100,
			Text:        "hello",
			TimestampMs: 2000,
		}},
	}
	cache.ingest(msgTable2)

	xmaTable2 := &table.LSTable{
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey:      42,
			MessageId:      "msg2",
			AttachmentFbid: "att2",
			TitleText:      "Second Title",
			ActionUrl:      "https://example.com/second",
		}},
	}
	cache.ingest(xmaTable2)

	msgs = cache.messages(42)
	if len(msgs) != 2 {
		t.Fatalf("expected 2 messages, got %d", len(msgs))
	}
	// Find msg2.
	var msg2 *message
	for i := range msgs {
		if msgs[i].ID == "msg2" {
			msg2 = &msgs[i]
			break
		}
	}
	if msg2 == nil {
		t.Fatal("msg2 not found")
	}
	want2 := "hello\nhttps://example.com/second\nSecond Title"
	if msg2.Text != want2 {
		t.Errorf("XMA after message: text = %q, want %q", msg2.Text, want2)
	}

	// Test 4: Normal text message without XMA is unchanged.
	msgTable3 := &table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg3",
			SenderId:    100,
			Text:        "plain text",
			TimestampMs: 3000,
		}},
	}
	cache.ingest(msgTable3)

	msgs = cache.messages(42)
	var msg3 *message
	for i := range msgs {
		if msgs[i].ID == "msg3" {
			msg3 = &msgs[i]
			break
		}
	}
	if msg3 == nil {
		t.Fatal("msg3 not found")
	}
	if msg3.Text != "plain text" {
		t.Errorf("normal message: text = %q, want %q", msg3.Text, "plain text")
	}
}

func TestCatchupMarkerBounds(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(999)

	// Initially no marker.
	if m := cache.catchupMarkerFor(42); m.version != 0 {
		t.Errorf("initial catchupMarker version = %d, want 0", m.version)
	}

	// Set a marker.
	cache.setCatchupMarker(42, catchupMarker{version: catchupSchemaVersion, nextBefore: 12345})
	m := cache.catchupMarkerFor(42)
	if m.version != catchupSchemaVersion || m.nextBefore != 12345 {
		t.Errorf("catchupMarker = %+v, want version=%d nextBefore=12345", m, catchupSchemaVersion)
	}

	// Different thread has no marker.
	if m := cache.catchupMarkerFor(43); m.version != 0 {
		t.Errorf("catchupMarkerFor(43) version = %d, want 0", m.version)
	}
}

func makeExtendedTextEvent(extended *waConsumerApplication.ConsumerApplication_ExtendedTextMessage) *events.FBMessage {
	return encryptedTestEvent(encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ExtendedTextMessage{
			ExtendedTextMessage: extended,
		},
	}))
}

func TestConvertEncryptedIncomingMessageExtendedText(t *testing.T) {
	tests := []struct {
		name     string
		extended *waConsumerApplication.ConsumerApplication_ExtendedTextMessage
		wantText string
		wantErr  bool
	}{
		{
			name: "text with url and title",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("check https://example.com/post")},
				CanonicalURL: proto.String("https://example.com/post"),
				Title:        proto.String("Post Title"),
			},
			wantText: "check https://example.com/post\nPost Title",
		},
		{
			name: "text without url gets the canonical url and title",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("check this")},
				CanonicalURL: proto.String("https://example.com/post"),
				Title:        proto.String("Post Title"),
			},
			wantText: "check this\nhttps://example.com/post\nPost Title",
		},
		{
			name: "link only without text",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				CanonicalURL: proto.String("https://example.com/post"),
				Title:        proto.String("Post Title"),
			},
			wantText: "https://example.com/post\nPost Title",
		},
		{
			name: "link only with empty text",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("")},
				CanonicalURL: proto.String("https://example.com/post"),
			},
			wantText: "https://example.com/post",
		},
		{
			name: "matched text fallback",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:        &waCommon.MessageText{Text: proto.String("see the post")},
				MatchedText: proto.String("https://example.com/post"),
				Title:       proto.String("Post Title"),
			},
			wantText: "see the post\nhttps://example.com/post\nPost Title",
		},
		{
			name: "canonical url preferred over matched text",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("see")},
				CanonicalURL: proto.String("https://example.com/canonical"),
				MatchedText:  proto.String("https://example.com/other"),
			},
			wantText: "see\nhttps://example.com/canonical",
		},
		{
			name: "tracking duplicate keeps the text link only",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("check https://example.com/post?fbclid=123")},
				CanonicalURL: proto.String("https://example.com/post"),
				Title:        proto.String("Post Title"),
			},
			wantText: "check https://example.com/post?fbclid=123\nPost Title",
		},
		{
			name: "title already in text is not repeated",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("Post Title is great")},
				CanonicalURL: proto.String("https://example.com/post"),
				Title:        proto.String("Post Title"),
			},
			wantText: "Post Title is great\nhttps://example.com/post",
		},
		{
			name: "unusable canonical url keeps text",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text:         &waCommon.MessageText{Text: proto.String("hello")},
				CanonicalURL: proto.String("messenger://share"),
				Title:        proto.String("Title"),
			},
			wantText: "hello\nTitle",
		},
		{
			name: "nothing usable is unsupported",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Title: proto.String("only title is fine"),
			},
			wantText: "only title is fine",
		},
		{
			name:     "completely empty is unsupported",
			extended: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{},
			wantErr:  true,
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			converted, media, err := convertEncryptedIncomingMessage(makeExtendedTextEvent(test.extended))
			if test.wantErr {
				if err != errUnsupportedEncryptedMessage {
					t.Fatalf("error = %v, want errUnsupportedEncryptedMessage", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if media != nil {
				t.Fatalf("media = %#v, want nil", media)
			}
			if converted.text != test.wantText {
				t.Errorf("text = %q, want %q", converted.text, test.wantText)
			}
		})
	}
}

func TestRegularXMALinks(t *testing.T) {
	const (
		threadID  = int64(42)
		messageID = "msg1"
	)
	tests := []struct {
		name string
		tbl  *table.LSTable
		want string
	}{
		{
			name: "first cta unusable, second used",
			tbl: &table.LSTable{
				LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
					ThreadKey: threadID, MessageId: messageID, AttachmentFbid: "att1", TitleText: "Title",
				}},
				LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{
					{AttachmentFbid: "att1", ThreadKey: threadID, MessageId: messageID, NativeUrl: "messenger://share"},
					{AttachmentFbid: "att1", ThreadKey: threadID, MessageId: messageID, NativeUrl: "https://example.com/second"},
				},
			},
			want: "https://example.com/second",
		},
		{
			name: "native url preferred on the second cta",
			tbl: &table.LSTable{
				LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
					ThreadKey: threadID, MessageId: messageID, AttachmentFbid: "att1",
				}},
				LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{
					{AttachmentFbid: "att1", ThreadKey: threadID, MessageId: messageID, ActionUrl: "messenger://share"},
					{AttachmentFbid: "att1", ThreadKey: threadID, MessageId: messageID,
						NativeUrl: "https://example.com/native", ActionUrl: "https://example.com/action"},
				},
			},
			want: "https://example.com/native",
		},
		{
			name: "direct fbclid on the cta url is stripped",
			tbl: &table.LSTable{
				LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
					ThreadKey: threadID, MessageId: messageID, AttachmentFbid: "att1",
				}},
				LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{
					{AttachmentFbid: "att1", ThreadKey: threadID, MessageId: messageID,
						NativeUrl: "https://example.com/article?fbclid=abc123&a=1"},
				},
			},
			want: "https://example.com/article?a=1",
		},
		{
			name: "cta fallback by message reference",
			tbl: &table.LSTable{
				LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
					ThreadKey: threadID, MessageId: messageID, AttachmentFbid: "att-unknown", TitleText: "Title",
				}},
				LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{
					{AttachmentFbid: "att-other", ThreadKey: threadID, MessageId: messageID,
						NativeUrl: "https://example.com/by-message-ref"},
				},
			},
			want: "https://example.com/by-message-ref",
		},
		{
			name: "xma action url fallback",
			tbl: &table.LSTable{
				LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
					ThreadKey: threadID, MessageId: messageID, AttachmentFbid: "att1",
					ActionUrl: "https://example.com/action?fbclid=abc&b=2",
				}},
			},
			want: "https://example.com/action?b=2",
		},
		{
			name: "unusable urls leave no link",
			tbl: &table.LSTable{
				LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
					ThreadKey: threadID, MessageId: messageID, AttachmentFbid: "att1",
					TitleText: "Title", ActionUrl: "messenger://share",
				}},
				LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{
					{AttachmentFbid: "att1", ThreadKey: threadID, MessageId: messageID, NativeUrl: "messenger://share"},
				},
			},
			want: "",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			links := regularXMALinks(test.tbl)
			info, ok := links[messageRef{threadID: threadID, id: messageID}]
			if !ok {
				t.Fatalf("no XMA link info for the message: %#v", links)
			}
			if info.url != test.want {
				t.Errorf("url = %q, want %q", info.url, test.want)
			}
		})
	}
}

func TestRegularXMAEnrichmentTracking(t *testing.T) {
	tests := []struct {
		name     string
		rawText  string
		xmaURL   string
		title    string
		wantText string
	}{
		{
			name:     "clean text with tracking cta does not duplicate",
			rawText:  "check https://example.com/post",
			xmaURL:   "https://example.com/post?fbclid=abc",
			title:    "Post Title",
			wantText: "check https://example.com/post\nPost Title",
		},
		{
			name:     "text with tracking does not duplicate clean cta",
			rawText:  "check https://example.com/post?fbclid=abc",
			xmaURL:   "https://example.com/post",
			title:    "",
			wantText: "check https://example.com/post?fbclid=abc",
		},
		{
			name:     "title only xma with url already in text",
			rawText:  "check https://example.com/post?utm_source=fb",
			xmaURL:   "https://example.com/post",
			title:    "Post Title",
			wantText: "check https://example.com/post?utm_source=fb\nPost Title",
		},
		{
			name:     "different path still adds the link",
			rawText:  "check https://example.com/a",
			xmaURL:   "https://example.com/abc",
			title:    "",
			wantText: "check https://example.com/a\nhttps://example.com/abc",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			cache := newMessageCache()
			cache.setSelfID(999)
			cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
				ThreadKey: 42, ThreadType: table.ONE_TO_ONE, FolderName: "inbox",
			}}})
			cache.ingest(&table.LSTable{
				LSInsertMessage: []*table.LSInsertMessage{{
					ThreadKey: 42, MessageId: "msg1", SenderId: 100, Text: test.rawText, TimestampMs: 1000,
				}},
			})
			xma := &table.LSInsertXmaAttachment{ThreadKey: 42, MessageId: "msg1", AttachmentFbid: "att1"}
			if test.title != "" {
				xma.TitleText = test.title
			}
			if test.xmaURL != "" {
				xma.ActionUrl = test.xmaURL
			}
			cache.ingest(&table.LSTable{LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{xma}})

			msgs := cache.messages(42)
			if len(msgs) != 1 {
				t.Fatalf("expected 1 message, got %d", len(msgs))
			}
			if msgs[0].Text != test.wantText {
				t.Errorf("text = %q, want %q", msgs[0].Text, test.wantText)
			}
		})
	}
}

func makeArmadilloContentEvent(content *waArmadilloApplication.Armadillo_Content) *events.FBMessage {
	return encryptedTestEvent(&waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{Content: content},
		},
	})
}

func TestConvertEncryptedIncomingMessageUnsupportedLabels(t *testing.T) {
	searPayload, err := proto.Marshal(&waArmadilloXMA.ExtendedContentMessage{
		TargetType:  waArmadilloXMA.ExtendedContentMessage_MSG_EXTERNAL_LINK_SHARE.Enum(),
		MessageText: proto.String("from sear"),
	})
	if err != nil {
		t.Fatalf("marshal sear payload: %v", err)
	}

	tests := []struct {
		name    string
		evt     *events.FBMessage
		want    string
		wantErr bool
	}{
		{
			name: "gallery",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_ImageGalleryMessage_{
					ImageGalleryMessage: &waArmadilloApplication.Armadillo_Content_ImageGalleryMessage{},
				},
			}),
			want: "[Photos: open in Messenger]",
		},
		{
			name: "sticker",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_CommonSticker_{
					CommonSticker: &waArmadilloApplication.Armadillo_Content_CommonSticker{},
				},
			}),
			want: "[Sticker: open in Messenger]",
		},
		{
			name: "payment with amount",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_PaymentsTransactionMessage_{
					PaymentsTransactionMessage: &waArmadilloApplication.Armadillo_Content_PaymentsTransactionMessage{
						Amount: proto.String("10.00"), Currency: proto.String("USD"),
					},
				},
			}),
			want: "[Payment: 10.00 USD]",
		},
		{
			name: "payment without amount",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_PaymentsTransactionMessage_{
					PaymentsTransactionMessage: &waArmadilloApplication.Armadillo_Content_PaymentsTransactionMessage{},
				},
			}),
			want: "[Payment: open in Messenger]",
		},
		{
			name: "bump",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_BumpExistingMessage_{
					BumpExistingMessage: &waArmadilloApplication.Armadillo_Content_BumpExistingMessage{},
				},
			}),
			want: "[Bumped a message]",
		},
		{
			name: "note reply with text",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_NoteReplyMessage_{
					NoteReplyMessage: &waArmadilloApplication.Armadillo_Content_NoteReplyMessage{
						NoteText: &waCommon.MessageText{Text: proto.String("note text")},
					},
				},
			}),
			want: "note text",
		},
		{
			name: "note reply without text",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_NoteReplyMessage_{
					NoteReplyMessage: &waArmadilloApplication.Armadillo_Content_NoteReplyMessage{},
				},
			}),
			want: "[Note reply: open in Messenger]",
		},
		{
			name: "empty xma",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessage{
					ExtendedContentMessage: &waArmadilloXMA.ExtendedContentMessage{},
				},
			}),
			want: unsupportedMessageLabel,
		},
		{
			name: "sear wrapped xma",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_ExtendedMessageContentWithSear{
					ExtendedMessageContentWithSear: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessageWithSear{
						Payload: searPayload,
					},
				},
			}),
			want: "from sear",
		},
		{
			name: "sear without payload",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_ExtendedMessageContentWithSear{
					ExtendedMessageContentWithSear: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessageWithSear{},
				},
			}),
			want: unsupportedMessageLabel,
		},
		{
			name: "consumer live location",
			evt: encryptedTestEvent(encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content_LiveLocationMessage{
					LiveLocationMessage: &waConsumerApplication.ConsumerApplication_LiveLocationMessage{
						Location: &waConsumerApplication.ConsumerApplication_Location{Name: proto.String("Here")},
					},
				},
			})),
			want: "[Live location] Here",
		},
		{
			name: "consumer contacts array",
			evt: encryptedTestEvent(encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content_ContactsArrayMessage{
					ContactsArrayMessage: &waConsumerApplication.ConsumerApplication_ContactsArrayMessage{
						DisplayName: proto.String("Team"),
					},
				},
			})),
			want: "[Contacts: Team]",
		},
		{
			name: "consumer status text",
			evt: encryptedTestEvent(encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content_StatusTextMessage{
					StatusTextMessage: &waConsumerApplication.ConsumerApplication_StatusTextMesage{
						Text: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
							Text: &waCommon.MessageText{Text: proto.String("status text")},
						},
					},
				},
			})),
			want: "status text",
		},
		{
			name: "consumer status text without text",
			evt: encryptedTestEvent(encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content_StatusTextMessage{
					StatusTextMessage: &waConsumerApplication.ConsumerApplication_StatusTextMesage{},
				},
			})),
			want: "[Status: open in Messenger]",
		},
		{
			name: "ignored screenshot",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_ScreenshotAction_{
					ScreenshotAction: &waArmadilloApplication.Armadillo_Content_ScreenshotAction{},
				},
			}),
			wantErr: true,
		},
		{
			name: "ignored raven notification",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_{
					RavenActionNotifMessage: &waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage{},
				},
			}),
			wantErr: true,
		},
		{
			name: "ignored network verification",
			evt: makeArmadilloContentEvent(&waArmadilloApplication.Armadillo_Content{
				Content: &waArmadilloApplication.Armadillo_Content_NetworkVerificationMessage_{
					NetworkVerificationMessage: &waArmadilloApplication.Armadillo_Content_NetworkVerificationMessage{},
				},
			}),
			wantErr: true,
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			converted, media, err := convertEncryptedIncomingMessage(test.evt)
			if test.wantErr {
				if err != errUnsupportedEncryptedMessage {
					t.Fatalf("error = %v, want errUnsupportedEncryptedMessage", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if media != nil {
				t.Fatalf("media = %#v, want nil", media)
			}
			if converted.text != test.want {
				t.Errorf("text = %q, want %q", converted.text, test.want)
			}
		})
	}
}
