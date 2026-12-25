package main

import (
	"strconv"
	"strings"
	"testing"
	"time"

	armadillo "go.mau.fi/whatsmeow/proto"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/store"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func encryptedTestEvent(message armadillo.MessageApplicationSub) *events.FBMessage {
	return &events.FBMessage{
		Info: waTypes.MessageInfo{
			MessageSource: waTypes.MessageSource{
				Chat:   waTypes.JID{User: "12345", Server: waTypes.MessengerServer},
				Sender: waTypes.JID{User: "67890", Device: 2, Server: waTypes.MessengerServer},
			},
			ID:        "mid.$nonnumeric-message-id",
			Timestamp: time.UnixMilli(1700000000123),
		},
		Message: message,
	}
}

func encryptedTestConsumer(content *waConsumerApplication.ConsumerApplication_Content) *waConsumerApplication.ConsumerApplication {
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{Content: content},
		},
	}
}

func TestConvertEncryptedFBMessageText(t *testing.T) {
	evt := encryptedTestEvent(newEncryptedTextMessage("hello, world", ""))
	got, err := convertEncryptedFBMessage(evt)
	if err != nil {
		t.Fatalf("convertEncryptedFBMessage returned error: %v", err)
	}
	want := encryptedIncomingMessage{
		threadID:    12345,
		senderID:    67890,
		messageID:   "mid.$nonnumeric-message-id",
		text:        "hello, world",
		timestampMS: 1700000000123,
	}
	if got != want {
		t.Fatalf("unexpected conversion:\n got: %#v\nwant: %#v", got, want)
	}
}

func TestEncryptedPlaintextExtendedText(t *testing.T) {
	message := encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ExtendedTextMessage{
			ExtendedTextMessage: &waConsumerApplication.ConsumerApplication_ExtendedTextMessage{
				Text: &waCommon.MessageText{Text: proto.String("extended text")},
			},
		},
	})
	text, ok := encryptedPlaintext(message)
	if !ok || text != "extended text" {
		t.Fatalf("encryptedPlaintext = %q, %v; want %q, true", text, ok, "extended text")
	}
}

func TestEncryptedPlaintextRejectsUnsupportedPayloads(t *testing.T) {
	tests := map[string]armadillo.MessageApplicationSub{
		"nil":            nil,
		"armadillo":      &waArmadilloApplication.Armadillo{},
		"empty consumer": &waConsumerApplication.ConsumerApplication{},
		"missing text": encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
			Content: &waConsumerApplication.ConsumerApplication_Content_MessageText{
				MessageText: &waCommon.MessageText{},
			},
		}),
		"reaction": encryptedTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
			Content: &waConsumerApplication.ConsumerApplication_Content_ReactionMessage{
				ReactionMessage: &waConsumerApplication.ConsumerApplication_ReactionMessage{},
			},
		}),
	}
	for name, message := range tests {
		t.Run(name, func(t *testing.T) {
			if text, ok := encryptedPlaintext(message); ok {
				t.Fatalf("encryptedPlaintext unexpectedly returned %q", text)
			}
			if _, err := convertEncryptedFBMessage(encryptedTestEvent(message)); err == nil {
				t.Fatal("convertEncryptedFBMessage unexpectedly succeeded")
			}
		})
	}
}

func TestEncryptedPlaintextAllowsEmptyText(t *testing.T) {
	text, ok := encryptedPlaintext(newEncryptedTextMessage("", ""))
	if !ok || text != "" {
		t.Fatalf("encryptedPlaintext = %q, %v; want empty string, true", text, ok)
	}
}

func TestConvertEncryptedFBMessageRejectsInvalidIDs(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*events.FBMessage)
	}{
		{name: "empty thread", mutate: func(evt *events.FBMessage) { evt.Info.Chat.User = "" }},
		{name: "signed thread", mutate: func(evt *events.FBMessage) { evt.Info.Chat.User = "+12345" }},
		{name: "overflowing sender", mutate: func(evt *events.FBMessage) { evt.Info.Sender.User = "9223372036854775808" }},
		{name: "empty message", mutate: func(evt *events.FBMessage) { evt.Info.ID = "" }},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			evt := encryptedTestEvent(newEncryptedTextMessage("text", ""))
			test.mutate(evt)
			if _, err := convertEncryptedFBMessage(evt); err == nil {
				t.Fatal("convertEncryptedFBMessage unexpectedly succeeded")
			}
		})
	}
}

func TestNewEncryptedTextMessageUsesConsumerMessageText(t *testing.T) {
	message := newEncryptedTextMessage("plain text", "")
	content := message.GetPayload().GetContent()
	if content == nil || content.GetMessageText().GetText() != "plain text" {
		t.Fatalf("unexpected outgoing content: %#v", content)
	}
	if content.GetExtendedTextMessage() != nil {
		t.Fatal("outgoing plain text was incorrectly wrapped as extended text")
	}
}

func TestMakeEncryptedMessageIDClearsPlatformBits(t *testing.T) {
	otid := int64(encryptedWebStanzaIDPlatformBits) | 12345
	if got, want := makeEncryptedMessageID(otid), strconv.FormatInt(12345, 10); got != want {
		t.Fatalf("makeEncryptedMessageID = %q; want %q", got, want)
	}
}

func TestEncryptedJIDConversions(t *testing.T) {
	direct, err := encryptedDirectJID(12345)
	if err != nil {
		t.Fatalf("encryptedDirectJID returned error: %v", err)
	}
	if want := (waTypes.JID{User: "12345", Server: waTypes.MessengerServer}); direct != want {
		t.Fatalf("encryptedDirectJID = %#v; want %#v", direct, want)
	}
	for _, invalid := range []int64{0, -1} {
		if _, err = encryptedDirectJID(invalid); err == nil {
			t.Fatalf("encryptedDirectJID(%d) unexpectedly succeeded", invalid)
		}
	}

	normalized, err := normalizeEncryptedSendJID(waTypes.JID{
		User: "12345", Device: 7, Server: waTypes.MessengerServer,
	})
	if err != nil {
		t.Fatalf("normalizeEncryptedSendJID returned error: %v", err)
	}
	if normalized.Device != 0 || normalized.Server != waTypes.MessengerServer {
		t.Fatalf("unexpected normalized JID: %#v", normalized)
	}
	group, err := normalizeEncryptedSendJID(waTypes.JID{User: "54321", Server: waTypes.GroupServer})
	if err != nil || group.Server != waTypes.GroupServer {
		t.Fatalf("group JID was not preserved: %#v, %v", group, err)
	}
	if _, err = normalizeEncryptedSendJID(waTypes.JID{User: "12345", Server: waTypes.HiddenUserServer}); err == nil {
		t.Fatal("unsupported server unexpectedly accepted")
	}
	if _, err = normalizeEncryptedSendJID(waTypes.JID{User: "not-numeric", Server: waTypes.MessengerServer}); err == nil {
		t.Fatal("non-numeric thread unexpectedly accepted")
	}
}

func TestValidateEncryptedDevice(t *testing.T) {
	device := &store.Device{ID: &waTypes.JID{User: "12345", Device: 1, Server: waTypes.MessengerServer}}
	if err := validateEncryptedDevice(device, 12345); err != nil {
		t.Fatalf("validateEncryptedDevice returned error: %v", err)
	}
	if err := validateEncryptedDevice(device, 54321); err == nil {
		t.Fatal("device for another account unexpectedly accepted")
	}
	if err := validateEncryptedDevice(&store.Device{}, 12345); err == nil {
		t.Fatal("device without JID unexpectedly accepted")
	}
}

func TestEncryptedSQLiteDSN(t *testing.T) {
	dsn := encryptedSQLiteDSN("/tmp/config path/m-tui/encrypted/12345/whatsmeow.db")
	for _, part := range []string{
		"config%20path",
		"_busy_timeout=5000",
		"_foreign_keys=on",
		"_journal_mode=WAL",
	} {
		if !strings.Contains(dsn, part) {
			t.Errorf("DSN %q does not contain %q", dsn, part)
		}
	}
}
