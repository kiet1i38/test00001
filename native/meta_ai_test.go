package main

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupCommon"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupMessage"
	"go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

const (
	metaAITestThreadID = int64(12345)
	metaAITestPersonID = int64(67890)
	metaAITestSelfID   = int64(999)
	metaAITestBaseTime = int64(1700000000123)
)

// metaAITestApp returns an app with a cached encrypted one-to-one thread whose
// own account is metaAITestSelfID. No contact rows are loaded, so a Meta AI
// sender can only be named by the built-in fallback.
func metaAITestApp(t *testing.T) (*app, threadSnapshot) {
	t.Helper()
	return historyTestApp(t, metaAITestThreadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
}

func metaAITestNumericJID(id int64) waTypes.JID {
	return waTypes.JID{User: strconv.FormatInt(id, 10), Server: waTypes.MessengerServer}
}

// metaAITestArmadilloApplication encodes an Armadillo subprotocol into a real
// MessageApplication, so both paths decode it exactly like a server payload.
func metaAITestArmadilloApplication(
	t *testing.T,
	message *waArmadilloApplication.Armadillo,
	botResponseID ...string,
) *waMsgApplication.MessageApplication {
	t.Helper()
	subprotocol := &waMsgApplication.MessageApplication_SubProtocolPayload_Armadillo{}
	if err := subprotocol.Set(message); err != nil {
		t.Fatalf("marshal armadillo subprotocol: %v", err)
	}
	return metaAITestApplication(t,
		&waMsgApplication.MessageApplication_SubProtocolPayload{SubProtocol: subprotocol}, botResponseID...)
}

// metaAITestConsumerApplication is the consumer-message counterpart.
func metaAITestConsumerApplication(
	t *testing.T,
	consumer *waConsumerApplication.ConsumerApplication,
	botResponseID ...string,
) *waMsgApplication.MessageApplication {
	t.Helper()
	subprotocol := &waMsgApplication.MessageApplication_SubProtocolPayload_ConsumerMessage{}
	if err := subprotocol.Set(consumer); err != nil {
		t.Fatalf("marshal consumer subprotocol: %v", err)
	}
	return metaAITestApplication(t,
		&waMsgApplication.MessageApplication_SubProtocolPayload{SubProtocol: subprotocol}, botResponseID...)
}

// metaAITestApplication wraps an encoded subprotocol payload, optionally with
// the bot response metadata a real server payload carries.
func metaAITestApplication(
	t *testing.T,
	subprotocol *waMsgApplication.MessageApplication_SubProtocolPayload,
	botResponseID ...string,
) *waMsgApplication.MessageApplication {
	t.Helper()
	application := &waMsgApplication.MessageApplication{
		Payload: &waMsgApplication.MessageApplication_Payload{
			Content: &waMsgApplication.MessageApplication_Payload_SubProtocol{
				SubProtocol: subprotocol,
			},
		},
	}
	metaAITestSetBotResponseID(application, botResponseID...)
	return application
}

// metaAITestSetBotResponseID attaches bot response metadata when a case needs
// it.
func metaAITestSetBotResponseID(application *waMsgApplication.MessageApplication, botResponseID ...string) {
	if len(botResponseID) == 0 || botResponseID[0] == "" {
		return
	}
	if application.Metadata == nil {
		application.Metadata = &waMsgApplication.MessageApplication_Metadata{}
	}
	application.Metadata.BotResponseID = proto.String(botResponseID[0])
}

// metaAITestLiveEvent encodes an application, decodes it back through
// whatsmeow, and stamps the envelope whatsmeow would attach. It is the payload
// the live handler receives.
func metaAITestLiveEvent(
	t *testing.T,
	application *waMsgApplication.MessageApplication,
	senderID int64,
	messageID string,
	timestampMS int64,
) *events.FBMessage {
	t.Helper()
	encoded, err := proto.Marshal(application)
	if err != nil {
		t.Fatalf("marshal Messenger application: %v", err)
	}
	var decoded waMsgApplication.MessageApplication
	if err = proto.Unmarshal(encoded, &decoded); err != nil {
		t.Fatalf("unmarshal Messenger application: %v", err)
	}
	evt, err := whatsmeow.DecodeFBApplication(&decoded)
	if err != nil {
		t.Fatalf("DecodeFBApplication: %v", err)
	}
	evt.Info = waTypes.MessageInfo{
		MessageSource: waTypes.MessageSource{
			Chat:   metaAITestNumericJID(metaAITestThreadID),
			Sender: metaAITestNumericJID(senderID),
		},
		ID:        messageID,
		Timestamp: time.UnixMilli(timestampMS),
	}
	return &evt
}

// metaAITestDecrypted encodes an application into an archive entry, so the
// history path decodes it through whatsmeow.DecodeFBApplication exactly like a
// real backup stanza.
func metaAITestDecrypted(
	t *testing.T,
	application *waMsgApplication.MessageApplication,
	messageID string,
	senderID int64,
	timestampMS int64,
	botResponseID string,
) *securehistory.DecryptedProtobuf {
	t.Helper()
	metaAITestSetBotResponseID(application, botResponseID)
	encoded, err := proto.Marshal(application)
	if err != nil {
		t.Fatalf("marshal Messenger application: %v", err)
	}
	return &securehistory.DecryptedProtobuf{
		TimestampMS: timestampMS,
		Message: &waArmadilloBackupMessage.BackupMessage{
			Metadata: &waArmadilloBackupCommon.Metadata{
				SenderID:    proto.String(strconv.FormatInt(senderID, 10)),
				MessageID:   proto.String(messageID),
				TimestampMS: proto.Int64(timestampMS),
			},
			Payload: &waArmadilloBackupMessage.BackupMessage_EncryptedTransportMessage{
				EncryptedTransportMessage: encoded,
			},
		},
	}
}

// metaAITestDispatchLive mirrors encryptedClient.handleEvent for one decoded
// event: convert it, then hand it to the app exactly as the live callback does.
func metaAITestDispatchLive(t *testing.T, a *app, evt *events.FBMessage) bool {
	t.Helper()
	converted, media, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		return false
	}
	a.handleEncryptedEvent(converted, media)
	return true
}

func metaAITestDispatchHistory(t *testing.T, a *app, evt *events.FBMessage) error {
	t.Helper()
	return a.dispatchEncryptedHistoryEventMode(&encryptedClient{}, evt, false)
}

func metaAITestMessages(t *testing.T, a *app) []message {
	t.Helper()
	return a.cache.messages(metaAITestThreadID)
}

func metaAITestMessage(t *testing.T, a *app, messageID string) message {
	t.Helper()
	for _, item := range metaAITestMessages(t, a) {
		if item.ID == messageID {
			return item
		}
	}
	t.Fatalf("message %q is not cached", messageID)
	return message{}
}

func metaAITestSnippet(t *testing.T, a *app) string {
	t.Helper()
	a.cache.mu.RLock()
	defer a.cache.mu.RUnlock()
	thread := a.cache.threads[metaAITestThreadID]
	if thread == nil {
		t.Fatalf("thread %d is not cached", metaAITestThreadID)
	}
	return thread.snippet
}

func metaAITestHasContact(t *testing.T, a *app, contactID int64) bool {
	t.Helper()
	a.cache.mu.RLock()
	defer a.cache.mu.RUnlock()
	_, ok := a.cache.contacts[contactID]
	return ok
}

// metaAITestXMAArmadillo builds an Armadillo ExtendedContentMessage of one Gen
// AI response type.
func metaAITestXMAArmadillo(
	targetType waArmadilloXMA.ExtendedContentMessage_ExtendedContentType,
	mutate func(*waArmadilloXMA.ExtendedContentMessage),
) *waArmadilloApplication.Armadillo {
	content := &waArmadilloXMA.ExtendedContentMessage{TargetType: &targetType}
	if mutate != nil {
		mutate(content)
	}
	return &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessage{
						ExtendedContentMessage: content,
					},
				},
			},
		},
	}
}

func metaAITestAIBotArmadillo(messageText, serializedExtras string) *waArmadilloApplication.Armadillo {
	response := &waArmadilloApplication.Armadillo_ApplicationData_AIBotResponseMessage{}
	if messageText != "" {
		response.MessageText = proto.String(messageText)
	}
	if serializedExtras != "" {
		response.SerializedExtras = proto.String(serializedExtras)
	}
	return &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_ApplicationData{
				ApplicationData: &waArmadilloApplication.Armadillo_ApplicationData{
					ApplicationData: &waArmadilloApplication.Armadillo_ApplicationData_AiBotResponse{
						AiBotResponse: response,
					},
				},
			},
		},
	}
}

func metaAITestEditConsumer(targetID, text string, timestampMS int64) *waConsumerApplication.ConsumerApplication {
	return historyTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_EditMessage{
			EditMessage: &waConsumerApplication.ConsumerApplication_EditMessage{
				Key:         &waCommon.MessageKey{ID: proto.String(targetID)},
				Message:     &waCommon.MessageText{Text: proto.String(text)},
				TimestampMS: proto.Int64(timestampMS),
			},
		},
	})
}

func metaAITestReactionConsumer(targetID, emoji string, timestampMS int64) *waConsumerApplication.ConsumerApplication {
	return historyTestConsumer(&waConsumerApplication.ConsumerApplication_Content{
		Content: &waConsumerApplication.ConsumerApplication_Content_ReactionMessage{
			ReactionMessage: &waConsumerApplication.ConsumerApplication_ReactionMessage{
				Key:               &waCommon.MessageKey{ID: proto.String(targetID)},
				Text:              proto.String(emoji),
				SenderTimestampMS: proto.Int64(timestampMS),
			},
		},
	})
}

func metaAITestRevokeConsumer(targetID string) *waConsumerApplication.ConsumerApplication {
	return historyTestRevoke(targetID)
}

func metaAITestReplyEvent(t *testing.T, a *app, quotedID string, senderID int64, messageID, text string, timestampMS int64) {
	t.Helper()
	evt := metaAITestLiveEvent(t,
		metaAITestConsumerApplication(t, newEncryptedTextMessage(text, "")),
		senderID, messageID, timestampMS,
	)
	evt.FBApplication = &waMsgApplication.MessageApplication{
		Metadata: &waMsgApplication.MessageApplication_Metadata{
			QuotedMessage: &waMsgApplication.MessageApplication_Metadata_QuotedMessage{
				StanzaID: proto.String(quotedID),
			},
		},
	}
	if !metaAITestDispatchLive(t, a, evt) {
		t.Fatalf("reply event %q was not accepted", messageID)
	}
}

// metaAITestResponseTypes lists every Gen AI response target type that must be
// treated as an AI reply.
var metaAITestResponseTypes = []struct {
	name  string
	value waArmadilloXMA.ExtendedContentMessage_ExtendedContentType
}{
	{"search_plugin_response", waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_SEARCH_PLUGIN_RESPONSE},
	{"subscription", waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_SUBSCRIPTION},
	{"reminder", waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_REMINDER},
	{"memu_onboarding_response", waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_MEMU_ONBOARDING_RESPONSE},
	{"entity", waArmadilloXMA.ExtendedContentMessage_GEN_AI_ENTITY},
	{"rich_response", waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE},
}

type metaAITestXMAVariant struct {
	name   string
	mutate func(*waArmadilloXMA.ExtendedContentMessage)
	want   string
}

func metaAITestXMAVariants() []metaAITestXMAVariant {
	return []metaAITestXMAVariant{
		{
			name: "message text with link",
			mutate: func(content *waArmadilloXMA.ExtendedContentMessage) {
				content.MessageText = proto.String("Answer line one\nAnswer line two")
				content.Ctas = []*waArmadilloXMA.ExtendedContentMessage_CTA{
					{NativeURL: proto.String("https://example.com/ai")},
				}
			},
			want: "Answer line one\nAnswer line two\nhttps://example.com/ai",
		},
		{
			name: "readable fields without text",
			mutate: func(content *waArmadilloXMA.ExtendedContentMessage) {
				content.TitleText = proto.String("Title One")
				content.SubtitleText = proto.String("Title One")
				content.HeaderTitle = proto.String("Header line one\nHeader line two")
				content.HeaderSubtitle = proto.String("Header subtitle")
				content.OverlayTitle = proto.String("Overlay title")
				content.OverlayDescription = proto.String("Overlay description")
				content.Ctas = []*waArmadilloXMA.ExtendedContentMessage_CTA{
					{NativeURL: proto.String("https://example.com/ai")},
				}
			},
			want: "Title One\nHeader line one\nHeader line two\nHeader subtitle\n" +
				"Overlay title\nOverlay description\nhttps://example.com/ai",
		},
		{
			name: "raw dataclass and content ref only",
			mutate: func(content *waArmadilloXMA.ExtendedContentMessage) {
				content.XmaDataclass = proto.String("{\"secret\":\"raw_json\"}")
				content.ContentRef = proto.String("ref_12345")
			},
			want: metaAIReplyFallbackLabel,
		},
	}
}

// F1: every Gen AI response type is readable in both live and archive paths,
// keeps its line breaks, and never exposes raw dataclass or content refs.
func TestMetaAIResponseXMAFormattingAcrossTypes(t *testing.T) {
	variants := metaAITestXMAVariants()
	for _, responseType := range metaAITestResponseTypes {
		if !isAIResponseXMAType(responseType.value) {
			t.Fatalf("%s is not classified as an AI response type", responseType.name)
		}
		for _, variant := range variants {
			t.Run(responseType.name+"/"+variant.name, func(t *testing.T) {
				armadilloMessage := metaAITestXMAArmadillo(responseType.value, variant.mutate)
				messageID := "mid.$ai-" + responseType.name

				t.Run("live", func(t *testing.T) {
					a, _ := metaAITestApp(t)
					evt := metaAITestLiveEvent(t,
						metaAITestArmadilloApplication(t, armadilloMessage),
						metaAIMessengerID, messageID, metaAITestBaseTime,
					)
					converted, media, err := convertEncryptedIncomingMessage(evt)
					if err != nil {
						t.Fatalf("live conversion failed: %v", err)
					}
					if converted.kind != encryptedIncomingText {
						t.Fatalf("live kind = %v, want a text message", converted.kind)
					}
					if converted.text != variant.want {
						t.Fatalf("live text = %q, want %q", converted.text, variant.want)
					}
					a.handleEncryptedEvent(converted, media)

					got := metaAITestMessage(t, a, messageID)
					if got.Text != variant.want {
						t.Errorf("cached live text = %q, want %q", got.Text, variant.want)
					}
					if got.Sender != metaAIName {
						t.Errorf("cached live sender = %q, want %q", got.Sender, metaAIName)
					}
					if got.FromMe {
						t.Error("Meta AI reply must not be marked as sent by me")
					}
					metaAITestAssertNoRawPayload(t, got.Text)
				})

				t.Run("history", func(t *testing.T) {
					a, thread := metaAITestApp(t)
					backup := metaAITestDecrypted(t,
						metaAITestArmadilloApplication(t, armadilloMessage),
						messageID, metaAIMessengerID, metaAITestBaseTime, "",
					)
					evt, err := decodeEncryptedHistoryBackup(backup, thread, metaAITestSelfID, false)
					if err != nil || evt == nil {
						t.Fatalf("decodeEncryptedHistoryBackup failed: %v", err)
					}
					if _, ok := evt.Message.(*waArmadilloApplication.Armadillo); !ok {
						t.Fatalf("archive payload decoded as %T, want an Armadillo message", evt.Message)
					}
					if err = metaAITestDispatchHistory(t, a, evt); err != nil {
						t.Fatalf("history dispatch failed: %v", err)
					}

					got := metaAITestMessage(t, a, messageID)
					if got.Text != variant.want {
						t.Errorf("cached history text = %q, want %q", got.Text, variant.want)
					}
					if got.Sender != metaAIName {
						t.Errorf("cached history sender = %q, want %q", got.Sender, metaAIName)
					}
					metaAITestAssertNoRawPayload(t, got.Text)
				})
			})
		}
	}
}

// metaAITestAssertNoRawPayload checks that display text never falls back to the
// unsupported label or leaks the serialized dataclass and content reference.
func metaAITestAssertNoRawPayload(t *testing.T, text string) {
	t.Helper()
	if text == unsupportedMessageLabel {
		t.Errorf("AI reply text = %q, want a readable AI answer", text)
	}
	for _, forbidden := range []string{"raw_json", "ref_12345", "contentRef", "xmaDataclass"} {
		if strings.Contains(text, forbidden) {
			t.Errorf("AI reply text %q leaks %q", text, forbidden)
		}
	}
}

// F1: Armadillo AI bot response messages show their text only, never the
// serialized extras, and fall back to a label when the text is empty.
func TestMetaAIAIBotResponseMessage(t *testing.T) {
	const extras = "{\"raw\":true}"

	tests := []struct {
		name        string
		messageText string
		want        string
	}{
		{"multiline text", "Bot line one\nBot line two", "Bot line one\nBot line two"},
		{"empty text", "", metaAIReplyFallbackLabel},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			armadilloMessage := metaAITestAIBotArmadillo(test.messageText, extras)
			messageID := "mid.$ai-bot"

			t.Run("live", func(t *testing.T) {
				a, _ := metaAITestApp(t)
				application := metaAITestArmadilloApplication(t, armadilloMessage)
				evt := metaAITestLiveEvent(t, application, metaAIMessengerID, messageID, metaAITestBaseTime)
				if _, ok := evt.Message.(*waArmadilloApplication.Armadillo); !ok {
					t.Fatalf("live payload decoded as %T, want an Armadillo message", evt.Message)
				}
				if !metaAITestDispatchLive(t, a, evt) {
					t.Fatal("live AI bot response was not accepted")
				}
				got := metaAITestMessage(t, a, messageID)
				if got.Text != test.want {
					t.Errorf("live text = %q, want %q", got.Text, test.want)
				}
				if got.Sender != metaAIName {
					t.Errorf("live sender = %q, want %q", got.Sender, metaAIName)
				}
				if strings.Contains(got.Text, "raw") {
					t.Errorf("live text %q leaks serialized extras", got.Text)
				}
			})

			t.Run("history", func(t *testing.T) {
				a, thread := metaAITestApp(t)
				backup := buildArmadilloBackupMessage(t, armadilloMessage, messageID,
					strconv.FormatInt(metaAIMessengerID, 10), metaAITestBaseTime)
				evt, err := decodeEncryptedHistoryBackup(backup, thread, metaAITestSelfID, false)
				if err != nil || evt == nil {
					t.Fatalf("decodeEncryptedHistoryBackup failed: %v", err)
				}
				if _, ok := evt.Message.(*waArmadilloApplication.Armadillo); !ok {
					t.Fatalf("archive payload decoded as %T, want an Armadillo message", evt.Message)
				}
				if err = metaAITestDispatchHistory(t, a, evt); err != nil {
					t.Fatalf("history dispatch failed: %v", err)
				}
				got := metaAITestMessage(t, a, messageID)
				if got.Text != test.want {
					t.Errorf("history text = %q, want %q", got.Text, test.want)
				}
				if got.Sender != metaAIName {
					t.Errorf("history sender = %q, want %q", got.Sender, metaAIName)
				}
			})
		})
	}
}

// F1: an ordinary text message written by the Meta AI account keeps its text,
// even when it carries bot response metadata.
func TestMetaAIConsumerTextWithBotResponseID(t *testing.T) {
	const (
		messageID     = "mid.$ai-text"
		want          = "Direct answer from Meta AI"
		botResponseID = "bot-response-id"
	)

	t.Run("live", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		application := metaAITestConsumerApplication(t, newEncryptedTextMessage(want, ""), botResponseID)
		evt := metaAITestLiveEvent(t, application, metaAIMessengerID, messageID, metaAITestBaseTime)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatal("live Meta AI text message was not accepted")
		}
		got := metaAITestMessage(t, a, messageID)
		if got.Text != want {
			t.Errorf("live text = %q, want %q", got.Text, want)
		}
		if got.Sender != metaAIName {
			t.Errorf("live sender = %q, want %q", got.Sender, metaAIName)
		}
	})

	t.Run("history", func(t *testing.T) {
		a, thread := metaAITestApp(t)
		backup := metaAITestDecrypted(t,
			metaAITestConsumerApplication(t, newEncryptedTextMessage(want, "")),
			messageID, metaAIMessengerID, metaAITestBaseTime, botResponseID,
		)
		evt, err := decodeEncryptedHistoryBackup(backup, thread, metaAITestSelfID, false)
		if err != nil || evt == nil {
			t.Fatalf("decodeEncryptedHistoryBackup failed: %v", err)
		}
		if err = metaAITestDispatchHistory(t, a, evt); err != nil {
			t.Fatalf("history dispatch failed: %v", err)
		}
		got := metaAITestMessage(t, a, messageID)
		if got.Text != want {
			t.Errorf("history text = %q, want %q", got.Text, want)
		}
		if got.Sender != metaAIName {
			t.Errorf("history sender = %q, want %q", got.Sender, metaAIName)
		}
	})
}

// F1: background catch-up recovers a Meta AI reply from a page the newest page
// skipped.
func TestMetaAICatchupRecoversOlderReply(t *testing.T) {
	fetcher := &catchupTestFetcher{}
	a, thread := catchupTestApp(t, metaAITestThreadID, fetcher)

	// A stored message older than the reply proves the thread has pages the
	// newest fetch never covered.
	a.cache.putEncryptedMessage(metaAITestThreadID, metaAITestPersonID, "seed-old", "old message", 1000)

	reply := buildArmadilloBackupMessage(t,
		metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
			func(content *waArmadilloXMA.ExtendedContentMessage) {
				content.MessageText = proto.String("Recovered answer")
			}),
		"mid.$ai-catchup", strconv.FormatInt(metaAIMessengerID, 10), 5000)

	fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
		switch {
		case call.timestampMS > 8000:
			return catchupTestPage(t, 8000, true,
				catchupTestTextMessage(t, "mid.$newest", 9000, "newest page message")), nil
		case call.timestampMS == 8000:
			return catchupTestPage(t, 5000, false, reply), nil
		}
		return nil, fmt.Errorf("unexpected fetch at %d", call.timestampMS)
	})

	if err := a.readHistory(context.Background(), thread); err != nil {
		t.Fatalf("readHistory failed: %v", err)
	}
	if marker := catchupTestWaitIdle(t, a, metaAITestThreadID); marker.version != catchupSchemaVersion {
		t.Fatalf("catch-up marker version = %d, want %d", marker.version, catchupSchemaVersion)
	}

	got := metaAITestMessage(t, a, "mid.$ai-catchup")
	if got.Text != "Recovered answer" {
		t.Errorf("recovered text = %q, want %q", got.Text, "Recovered answer")
	}
	if got.Sender != metaAIName {
		t.Errorf("recovered sender = %q, want %q", got.Sender, metaAIName)
	}
}

// F2: an AI reply is attributed to Meta AI when Meta AI's own account sent it,
// and keeps the envelope sender with a visible prefix when a person relayed it.
func TestMetaAISenderAttribution(t *testing.T) {
	armadilloMessage := func() *waArmadilloApplication.Armadillo {
		return metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
			func(content *waArmadilloXMA.ExtendedContentMessage) {
				content.MessageText = proto.String("Answer")
			})
	}
	fallbackMessage := func() *waArmadilloApplication.Armadillo {
		return metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE, nil)
	}

	t.Run("meta ai account", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, armadilloMessage()),
			metaAIMessengerID, "mid.$ai-own", metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatal("Meta AI reply from its own account was not accepted")
		}
		if metaAITestHasContact(t, a, metaAIMessengerID) {
			t.Fatal("test fixture must not load a Meta AI contact row")
		}
		got := metaAITestMessage(t, a, "mid.$ai-own")
		if got.Sender != metaAIName {
			t.Errorf("sender = %q, want %q", got.Sender, metaAIName)
		}
		if got.FromMe {
			t.Error("Meta AI reply must not be marked as sent by me")
		}
		if got.Text != "Answer" {
			t.Errorf("text = %q, want no attribution prefix", got.Text)
		}
	})

	t.Run("person account", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, armadilloMessage()),
			metaAITestPersonID, "mid.$ai-relayed", metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatal("relayed AI reply was not accepted")
		}
		got := metaAITestMessage(t, a, "mid.$ai-relayed")
		if got.Text != "Meta AI: Answer" {
			t.Errorf("text = %q, want %q", got.Text, "Meta AI: Answer")
		}
		if got.Sender != "User "+strconv.FormatInt(metaAITestPersonID, 10) {
			t.Errorf("sender = %q, want the person's envelope identity", got.Sender)
		}
		if got.FromMe {
			t.Error("reply from another person must not be marked as mine")
		}

		cached, ok := historyTestCachedMessage(a, metaAITestThreadID, "mid.$ai-relayed")
		if !ok || cached.senderID != metaAITestPersonID {
			t.Fatalf("cached envelope sender = %d, want %d", cached.senderID, metaAITestPersonID)
		}
	})

	t.Run("own account", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, armadilloMessage()),
			metaAITestSelfID, "mid.$ai-self", metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatal("own AI reply was not accepted")
		}
		got := metaAITestMessage(t, a, "mid.$ai-self")
		if !got.FromMe {
			t.Error("reply from the own account must be marked as mine")
		}
		if got.Text != "Meta AI: Answer" {
			t.Errorf("text = %q, want %q", got.Text, "Meta AI: Answer")
		}
		cached, ok := historyTestCachedMessage(a, metaAITestThreadID, "mid.$ai-self")
		if !ok || cached.senderID != metaAITestSelfID {
			t.Fatalf("cached envelope sender = %d, want %d", cached.senderID, metaAITestSelfID)
		}
	})

	t.Run("fallback label keeps no prefix", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, fallbackMessage()),
			metaAITestPersonID, "mid.$ai-fallback", metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatal("fallback AI reply was not accepted")
		}
		got := metaAITestMessage(t, a, "mid.$ai-fallback")
		if got.Text != metaAIReplyFallbackLabel {
			t.Errorf("text = %q, want %q", got.Text, metaAIReplyFallbackLabel)
		}
	})
}

// F2: reactions, replies and revokes keep working on an AI reply, from Meta
// AI's own account and from a person's envelope.
func TestMetaAIActionsOnAIReply(t *testing.T) {
	seed := func(t *testing.T, a *app, senderID int64, messageID string, text string) {
		t.Helper()
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
				func(content *waArmadilloXMA.ExtendedContentMessage) {
					content.MessageText = proto.String(text)
				})),
			senderID, messageID, metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatalf("seed reply %q was not accepted", messageID)
		}
	}

	for _, test := range []struct {
		name     string
		senderID int64
	}{
		{"meta ai account", metaAIMessengerID},
		{"person account", metaAITestPersonID},
	} {
		t.Run(test.name+"/reaction", func(t *testing.T) {
			a, _ := metaAITestApp(t)
			seed(t, a, test.senderID, "mid.$ai-react", "Reacted answer")

			evt := metaAITestLiveEvent(t,
				metaAITestConsumerApplication(t, metaAITestReactionConsumer("mid.$ai-react", "👍", metaAITestBaseTime+10)),
				metaAITestPersonID, "mid.$reaction", metaAITestBaseTime+10,
			)
			if !metaAITestDispatchLive(t, a, evt) {
				t.Fatal("reaction event was not accepted")
			}
			got := metaAITestMessage(t, a, "mid.$ai-react")
			if got.Reactions == nil || len(*got.Reactions) != 1 {
				t.Fatalf("reactions = %v, want one reaction", got.Reactions)
			}
			if reaction := (*got.Reactions)[0]; reaction.Emoji != "👍" || reaction.Count != 1 {
				t.Errorf("reaction = %+v, want one 👍", reaction)
			}
		})

		t.Run(test.name+"/reply", func(t *testing.T) {
			a, _ := metaAITestApp(t)
			seed(t, a, test.senderID, "mid.$ai-reply", "Quoted answer")
			metaAITestReplyEvent(t, a, "mid.$ai-reply", metaAITestPersonID,
				"mid.$reply", "thanks", metaAITestBaseTime+20)

			got := metaAITestMessage(t, a, "mid.$reply")
			if got.ReplyTo == nil {
				t.Fatal("reply preview is missing")
			}
			// The preview names the envelope sender; the prefix carries the AI
			// attribution when a person relayed the answer.
			wantSender := metaAIName
			wantText := "Quoted answer"
			if test.senderID != metaAIMessengerID {
				wantSender = "User " + strconv.FormatInt(metaAITestPersonID, 10)
				wantText = "Meta AI: Quoted answer"
			}
			if got.ReplyTo.Sender != wantSender {
				t.Errorf("reply preview sender = %q, want %q", got.ReplyTo.Sender, wantSender)
			}
			if got.ReplyTo.Text != wantText {
				t.Errorf("reply preview text = %q, want %q", got.ReplyTo.Text, wantText)
			}
		})

		t.Run(test.name+"/revoke", func(t *testing.T) {
			a, _ := metaAITestApp(t)
			seed(t, a, test.senderID, "mid.$ai-revoke", "Revoked answer")

			evt := metaAITestLiveEvent(t,
				metaAITestConsumerApplication(t, metaAITestRevokeConsumer("mid.$ai-revoke")),
				test.senderID, "mid.$revoke", metaAITestBaseTime+30,
			)
			if !metaAITestDispatchLive(t, a, evt) {
				t.Fatal("revoke event was not accepted")
			}
			got := metaAITestMessage(t, a, "mid.$ai-revoke")
			if !got.Unsent {
				t.Fatal("revoked AI reply is still shown as sent")
			}
		})
	}

	t.Run("revoke from another sender is rejected", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		seed(t, a, metaAIMessengerID, "mid.$ai-forged", "Original answer")

		evt := metaAITestLiveEvent(t,
			metaAITestConsumerApplication(t, metaAITestRevokeConsumer("mid.$ai-forged")),
			metaAITestPersonID, "mid.$forged-revoke", metaAITestBaseTime+30,
		)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatal("forged revoke event was not accepted by the converter")
		}
		got := metaAITestMessage(t, a, "mid.$ai-forged")
		if got.Unsent {
			t.Fatal("a revoke from a different sender must not unset the AI reply")
		}
		if got.Text != "Original answer" {
			t.Errorf("text = %q, want the original answer", got.Text)
		}
	})
}

// F2: a live or archive re-dispatch of the same AI reply keeps one row and
// never stacks the attribution prefix.
func TestMetaAIIdempotentRedispatch(t *testing.T) {
	const (
		messageID = "mid.$ai-again"
		want      = "Meta AI: Answer"
	)
	build := func(t *testing.T) *waArmadilloApplication.Armadillo {
		return metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
			func(content *waArmadilloXMA.ExtendedContentMessage) {
				content.MessageText = proto.String("Answer")
			})
	}

	t.Run("live", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		for i := 0; i < 2; i++ {
			evt := metaAITestLiveEvent(t,
				metaAITestArmadilloApplication(t, build(t)),
				metaAITestPersonID, messageID, metaAITestBaseTime,
			)
			if !metaAITestDispatchLive(t, a, evt) {
				t.Fatalf("dispatch %d was not accepted", i+1)
			}
		}
		if rows := metaAITestMessages(t, a); len(rows) != 1 {
			t.Fatalf("rows = %d, want 1", len(rows))
		}
		if got := metaAITestMessage(t, a, messageID); got.Text != want {
			t.Errorf("text = %q, want %q", got.Text, want)
		}
	})

	t.Run("history", func(t *testing.T) {
		a, thread := metaAITestApp(t)
		backup := metaAITestDecrypted(t,
			metaAITestArmadilloApplication(t, build(t)),
			messageID, metaAITestPersonID, metaAITestBaseTime, "",
		)
		for i := 0; i < 2; i++ {
			evt, err := decodeEncryptedHistoryBackup(backup, thread, metaAITestSelfID, false)
			if err != nil || evt == nil {
				t.Fatalf("decodeEncryptedHistoryBackup failed: %v", err)
			}
			if err = metaAITestDispatchHistory(t, a, evt); err != nil {
				t.Fatalf("dispatch %d failed: %v", i+1, err)
			}
		}
		if rows := metaAITestMessages(t, a); len(rows) != 1 {
			t.Fatalf("rows = %d, want 1", len(rows))
		}
		if got := metaAITestMessage(t, a, messageID); got.Text != want {
			t.Errorf("text = %q, want %q", got.Text, want)
		}
	})
}

// F2: an ordinary message that merely mentions Meta AI is never rewritten.
func TestMetaAIMentionIsUnchanged(t *testing.T) {
	const (
		messageID = "mid.$mention"
		want      = "@Meta AI what time is it?"
	)
	for _, botResponseID := range []string{"", "bot-response-id"} {
		name := "without bot response id"
		if botResponseID != "" {
			name = "with bot response id"
		}
		t.Run(name+"/live", func(t *testing.T) {
			a, _ := metaAITestApp(t)
			application := metaAITestConsumerApplication(t, newEncryptedTextMessage(want, ""), botResponseID)
			evt := metaAITestLiveEvent(t, application, metaAITestPersonID, messageID, metaAITestBaseTime)
			if !metaAITestDispatchLive(t, a, evt) {
				t.Fatal("mention message was not accepted")
			}
			got := metaAITestMessage(t, a, messageID)
			if got.Text != want {
				t.Errorf("text = %q, want %q", got.Text, want)
			}
			if got.Sender == metaAIName {
				t.Errorf("sender = %q, want the user's identity", got.Sender)
			}
			if got.FromMe {
				t.Error("mention from another person must not be marked as mine")
			}
		})

		t.Run(name+"/history", func(t *testing.T) {
			a, thread := metaAITestApp(t)
			backup := metaAITestDecrypted(t,
				metaAITestConsumerApplication(t, newEncryptedTextMessage(want, "")),
				messageID, metaAITestPersonID, metaAITestBaseTime, botResponseID,
			)
			evt, err := decodeEncryptedHistoryBackup(backup, thread, metaAITestSelfID, false)
			if err != nil || evt == nil {
				t.Fatalf("decodeEncryptedHistoryBackup failed: %v", err)
			}
			if err = metaAITestDispatchHistory(t, a, evt); err != nil {
				t.Fatalf("history dispatch failed: %v", err)
			}
			got := metaAITestMessage(t, a, messageID)
			if got.Text != want {
				t.Errorf("text = %q, want %q", got.Text, want)
			}
		})
	}
}

// F3: a non-numeric @bot sender is Meta AI, not an invalid participant.
func TestMetaAIBotJIDSender(t *testing.T) {
	a, _ := metaAITestApp(t)
	const messageID = "mid.$ai-bot-jid"

	evt := metaAITestLiveEvent(t,
		metaAITestArmadilloApplication(t, metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
			func(content *waArmadilloXMA.ExtendedContentMessage) {
				content.MessageText = proto.String("Bot answer")
			})),
		metaAIMessengerID, messageID, metaAITestBaseTime,
	)
	evt.Info.Sender = waTypes.JID{User: "meta_ai", Server: waTypes.BotServer}

	converted, media, err := convertEncryptedIncomingMessage(evt)
	if err != nil {
		t.Fatalf("bot JID conversion failed: %v", err)
	}
	if converted.senderID != metaAIMessengerID {
		t.Fatalf("converted sender = %d, want %d", converted.senderID, metaAIMessengerID)
	}
	a.handleEncryptedEvent(converted, media)

	got := metaAITestMessage(t, a, messageID)
	if got.Sender != metaAIName {
		t.Errorf("sender = %q, want %q", got.Sender, metaAIName)
	}
	if got.Text != "Bot answer" {
		t.Errorf("text = %q, want %q", got.Text, "Bot answer")
	}
}

// F3: a live edit rewrites an existing AI answer in place, keeping one row, and
// it is rejected when it is stale or comes from somebody else.
func TestMetaAIStreamingEdit(t *testing.T) {
	t.Run("meta ai account", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		const messageID = "mid.$ai-stream"
		seedLive := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
				func(content *waArmadilloXMA.ExtendedContentMessage) {
					content.MessageText = proto.String("Partial answer")
				})),
			metaAIMessengerID, messageID, metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, seedLive) {
			t.Fatal("seed reply was not accepted")
		}

		edit := metaAITestLiveEvent(t,
			metaAITestConsumerApplication(t, metaAITestEditConsumer(messageID, "Final answer", metaAITestBaseTime+1000)),
			metaAIMessengerID, "mid.$edit", metaAITestBaseTime+1000,
		)
		if !metaAITestDispatchLive(t, a, edit) {
			t.Fatal("edit event was not accepted")
		}
		if rows := metaAITestMessages(t, a); len(rows) != 1 {
			t.Fatalf("rows = %d, want 1 after an in-place edit", len(rows))
		}
		got := metaAITestMessage(t, a, messageID)
		if got.Text != "Final answer" {
			t.Errorf("edited text = %q, want %q", got.Text, "Final answer")
		}
		if snippet := metaAITestSnippet(t, a); snippet != "Final answer" {
			t.Errorf("thread snippet = %q, want %q", snippet, "Final answer")
		}

		// A stale edit carrying an older timestamp must not win.
		stale := metaAITestLiveEvent(t,
			metaAITestConsumerApplication(t, metaAITestEditConsumer(messageID, "Stale answer", metaAITestBaseTime+500)),
			metaAIMessengerID, "mid.$edit-stale", metaAITestBaseTime+500,
		)
		if !metaAITestDispatchLive(t, a, stale) {
			t.Fatal("stale edit event was not accepted by the converter")
		}
		if got = metaAITestMessage(t, a, messageID); got.Text != "Final answer" {
			t.Errorf("text after a stale edit = %q, want %q", got.Text, "Final answer")
		}

		// A different sender must not rewrite the answer.
		forged := metaAITestLiveEvent(t,
			metaAITestConsumerApplication(t, metaAITestEditConsumer(messageID, "Forged answer", metaAITestBaseTime+2000)),
			metaAITestPersonID, "mid.$edit-forged", metaAITestBaseTime+2000,
		)
		if !metaAITestDispatchLive(t, a, forged) {
			t.Fatal("forged edit event was not accepted by the converter")
		}
		if got = metaAITestMessage(t, a, messageID); got.Text != "Final answer" {
			t.Errorf("text after a forged edit = %q, want %q", got.Text, "Final answer")
		}
	})

	t.Run("person account keeps the prefix", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		const messageID = "mid.$ai-stream-relayed"
		seedLive := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE, nil)),
			metaAITestPersonID, messageID, metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, seedLive) {
			t.Fatal("fallback reply was not accepted")
		}
		if got := metaAITestMessage(t, a, messageID); got.Text != metaAIReplyFallbackLabel {
			t.Fatalf("seed text = %q, want %q", got.Text, metaAIReplyFallbackLabel)
		}

		edit := metaAITestLiveEvent(t,
			metaAITestConsumerApplication(t, metaAITestEditConsumer(messageID, "Streamed answer", metaAITestBaseTime+1000)),
			metaAITestPersonID, "mid.$edit-relayed", metaAITestBaseTime+1000,
		)
		if !metaAITestDispatchLive(t, a, edit) {
			t.Fatal("relayed edit event was not accepted")
		}
		got := metaAITestMessage(t, a, messageID)
		if got.Text != "Meta AI: Streamed answer" {
			t.Errorf("edited text = %q, want %q", got.Text, "Meta AI: Streamed answer")
		}
		if rows := metaAITestMessages(t, a); len(rows) != 1 {
			t.Fatalf("rows = %d, want 1", len(rows))
		}
	})
}

// F3: archive supplementals carry several streaming edits per entry. They must
// apply oldest-first so the newest text is what remains.
func TestMetaAIHistoryEditSupplementals(t *testing.T) {
	a, thread := metaAITestApp(t)
	const (
		messageID = "mid.$ai-history-edit"
		senderID  = metaAIMessengerID
	)
	message := &securehistory.DecryptedMessage{
		ID: "archive-ai-edit",
		Message: metaAITestDecrypted(t,
			metaAITestConsumerApplication(t, newEncryptedTextMessage("First answer", "")),
			messageID, senderID, metaAITestBaseTime, "",
		),
		Supplementals: map[string]*securehistory.DecryptedProtobuf{
			// The archive key order is deliberately the reverse of the edit
			// timestamps.
			"0": metaAITestDecrypted(t,
				metaAITestConsumerApplication(t, metaAITestEditConsumer(messageID, "Newest answer", metaAITestBaseTime+3000)),
				messageID, senderID, metaAITestBaseTime+3000, "",
			),
			"1": metaAITestDecrypted(t,
				metaAITestConsumerApplication(t, metaAITestEditConsumer(messageID, "Middle answer", metaAITestBaseTime+2000)),
				messageID, senderID, metaAITestBaseTime+2000, "",
			),
		},
	}

	events_, err := decodeEncryptedHistoryEvents(message, thread, metaAITestSelfID, false)
	if err != nil {
		t.Fatalf("decodeEncryptedHistoryEvents failed: %v", err)
	}
	if len(events_) != 3 {
		t.Fatalf("decoded %d events, want 3 (message plus two edits)", len(events_))
	}
	previous := int64(-1)
	for i, evt := range events_[1:] {
		timestampMS := encryptedSupplementalTimestampMS(evt)
		if timestampMS < previous {
			t.Fatalf("supplemental %d has timestamp %d, want ascending order", i, timestampMS)
		}
		previous = timestampMS
	}

	for _, evt := range events_ {
		if err = metaAITestDispatchHistory(t, a, evt); err != nil {
			t.Fatalf("history dispatch failed: %v", err)
		}
	}
	if rows := metaAITestMessages(t, a); len(rows) != 1 {
		t.Fatalf("rows = %d, want 1", len(rows))
	}
	got := metaAITestMessage(t, a, messageID)
	if got.Text != "Newest answer" {
		t.Errorf("text = %q, want the newest edit %q", got.Text, "Newest answer")
	}
}

// F4: the debug log stays silent unless M_TUI_DEBUG_LOG names a file. The same
// loggable events are replayed with the variable set and then unset, so the
// check is a real difference in behaviour rather than a missing file.
func TestMetaAIDebugLogDisabledByDefault(t *testing.T) {
	logPath := t.TempDir() + "/debug.log"

	replay := func(t *testing.T) {
		t.Helper()
		a, _ := metaAITestApp(t)
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
				func(content *waArmadilloXMA.ExtendedContentMessage) {
					content.MessageText = proto.String("Quiet answer")
				})),
			metaAIMessengerID, "mid.$quiet", metaAITestBaseTime,
		)
		if !metaAITestDispatchLive(t, a, evt) {
			t.Fatal("quiet AI reply was not accepted")
		}
		if _, _, err := convertEncryptedIncomingMessageWithSource(evt, "history"); err != nil {
			t.Fatalf("history conversion failed: %v", err)
		}
		(&encryptedClient{}).handleEvent(&events.UndecryptableMessage{
			IsUnavailable:   true,
			UnavailableType: events.UnavailableTypeViewOnce,
		})
	}

	t.Run("enabled writes the configured file", func(t *testing.T) {
		t.Setenv("M_TUI_DEBUG_LOG", logPath)
		replay(t)
		data, err := os.ReadFile(logPath)
		if err != nil {
			t.Fatalf("debug log was not written while enabled: %v", err)
		}
		if !strings.Contains(string(data), "kind=armadillo_xma") ||
			!strings.Contains(string(data), "kind=undecryptable") {
			t.Fatalf("debug log is missing expected entries:\n%s", string(data))
		}
	})

	t.Run("unset writes nothing", func(t *testing.T) {
		metaAITestUnsetDebugLog(t)
		if err := os.Remove(logPath); err != nil && !os.IsNotExist(err) {
			t.Fatalf("remove debug log: %v", err)
		}
		replay(t)
		if _, err := os.Stat(logPath); !os.IsNotExist(err) {
			t.Fatalf("debug log %q was recreated while M_TUI_DEBUG_LOG was unset", logPath)
		}
	})
}

// metaAITestUnsetDebugLog clears M_TUI_DEBUG_LOG for one test and restores the
// previous value afterwards.
func metaAITestUnsetDebugLog(t *testing.T) {
	t.Helper()
	previous, had := os.LookupEnv("M_TUI_DEBUG_LOG")
	if err := os.Unsetenv("M_TUI_DEBUG_LOG"); err != nil {
		t.Fatalf("unset M_TUI_DEBUG_LOG: %v", err)
	}
	t.Cleanup(func() {
		if had {
			_ = os.Setenv("M_TUI_DEBUG_LOG", previous)
			return
		}
		_ = os.Unsetenv("M_TUI_DEBUG_LOG")
	})
}

// F4: an enabled log records the shape of an Armadillo XMA message using fixed
// vocabulary only.
func TestMetaAIDebugLogArmadilloXMA(t *testing.T) {
	dir := t.TempDir()
	logPath := dir + "/debug.log"
	t.Setenv("M_TUI_DEBUG_LOG", logPath)

	const (
		threadID    = int64(9182736450)
		messageID   = "mid.$SENTINEL_MESSAGE"
		sentinelTxt = "SENTINEL_ANSWER_TEXT"
		sentinelTtl = "SENTINEL_TITLE"
		sentinelURL = "https://example.com/sentinel-path"
		sentinelDC  = "SENTINEL_DATACLASS"
		sentinelBot = "SENTINEL_BOT_RESPONSE"
	)
	build := func(targetType waArmadilloXMA.ExtendedContentMessage_ExtendedContentType) *events.FBMessage {
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t, metaAITestXMAArmadillo(targetType,
				func(content *waArmadilloXMA.ExtendedContentMessage) {
					content.MessageText = proto.String(sentinelTxt)
					content.TitleText = proto.String(sentinelTtl)
					content.XmaDataclass = proto.String("{\"secret\":\"" + sentinelDC + "\"}")
					content.Ctas = []*waArmadilloXMA.ExtendedContentMessage_CTA{
						{NativeURL: proto.String(sentinelURL)},
					}
				})),
			metaAIMessengerID, messageID, metaAITestBaseTime,
		)
		evt.Info.Chat = metaAITestNumericJID(threadID)
		evt.FBApplication = &waMsgApplication.MessageApplication{
			Metadata: &waMsgApplication.MessageApplication_Metadata{
				BotResponseID: proto.String(sentinelBot),
			},
		}
		return evt
	}

	t.Run("live", func(t *testing.T) {
		if _, _, err := convertEncryptedIncomingMessageWithSource(
			build(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE), "live"); err != nil {
			t.Fatalf("live conversion failed: %v", err)
		}
		metaAITestAssertLogLine(t, logPath,
			"kind=armadillo_xma reason=target_type=GEN_AI_RICH_RESPONSE source=live "+
				"has_text=true has_title=true has_link=true has_dataclass=true "+
				"has_bot_response_id=true sender_is_meta_ai=true")
	})

	t.Run("history", func(t *testing.T) {
		if _, _, err := convertEncryptedIncomingMessageWithSource(
			build(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE), "history"); err != nil {
			t.Fatalf("history conversion failed: %v", err)
		}
		metaAITestAssertLogLine(t, logPath,
			"kind=armadillo_xma reason=target_type=GEN_AI_RICH_RESPONSE source=history "+
				"has_text=true has_title=true has_link=true has_dataclass=true "+
				"has_bot_response_id=true sender_is_meta_ai=true")
	})

	t.Run("unknown target type", func(t *testing.T) {
		unknown := waArmadilloXMA.ExtendedContentMessage_ExtendedContentType(99999)
		_, _, _ = convertEncryptedIncomingMessageWithSource(build(unknown), "live")
		metaAITestAssertLogLine(t, logPath, "kind=armadillo_xma reason=target_type=unknown source=live")
	})

	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read debug log: %v", err)
	}
	logged := string(data)
	for _, sentinel := range []string{
		sentinelTxt, sentinelTtl, sentinelURL, sentinelDC, sentinelBot,
		messageID, strconv.FormatInt(threadID, 10),
		strconv.FormatInt(metaAIMessengerID, 10),
	} {
		if strings.Contains(logged, sentinel) {
			t.Errorf("debug log leaks %q:\n%s", sentinel, logged)
		}
	}
}

// metaAITestAssertLogLine fails unless the log file contains the given line.
func metaAITestAssertLogLine(t *testing.T, path, want string) {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read debug log: %v", err)
	}
	if !strings.Contains(string(data), want) {
		t.Fatalf("debug log does not contain %q:\n%s", want, string(data))
	}
}

// F4: undecryptable events are logged with fixed words and never leak their
// identifiers.
func TestMetaAIDebugLogUndecryptable(t *testing.T) {
	logPath := t.TempDir() + "/debug.log"
	t.Setenv("M_TUI_DEBUG_LOG", logPath)

	tests := []struct {
		name string
		evt  *events.UndecryptableMessage
		want string
	}{
		{
			name: "view once",
			evt: &events.UndecryptableMessage{
				IsUnavailable:   true,
				UnavailableType: events.UnavailableTypeViewOnce,
			},
			want: "kind=undecryptable reason=kind=view_once is_unavailable=true",
		},
		{
			name: "sender drop",
			evt: &events.UndecryptableMessage{
				IsUnavailable:   true,
				UnavailableType: events.UnavailableTypeSenderDrop,
			},
			want: "kind=undecryptable reason=kind=sender_drop is_unavailable=true",
		},
		{
			name: "decrypt fail show",
			evt: &events.UndecryptableMessage{
				IsUnavailable:   false,
				DecryptFailMode: events.DecryptFailShow,
			},
			want: "kind=undecryptable reason=kind=decrypt_fail_show is_unavailable=false",
		},
		{
			name: "decrypt fail hide",
			evt: &events.UndecryptableMessage{
				IsUnavailable:   false,
				DecryptFailMode: events.DecryptFailHide,
			},
			want: "kind=undecryptable reason=kind=decrypt_fail_hide is_unavailable=false",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			evt := test.evt
			evt.Info = waTypes.MessageInfo{
				MessageSource: waTypes.MessageSource{
					Chat:   waTypes.JID{User: "SENTINEL_CHAT", Server: waTypes.MessengerServer},
					Sender: waTypes.JID{User: "SENTINEL_SENDER", Server: waTypes.MessengerServer},
				},
				ID: "SENTINEL_MESSAGE_ID",
			}
			(&encryptedClient{}).handleEvent(evt)
			metaAITestAssertLogLine(t, logPath, test.want)
		})
	}

	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read debug log: %v", err)
	}
	logged := string(data)
	for _, sentinel := range []string{"SENTINEL_CHAT", "SENTINEL_SENDER", "SENTINEL_MESSAGE_ID"} {
		if strings.Contains(logged, sentinel) {
			t.Errorf("debug log leaks %q:\n%s", sentinel, logged)
		}
	}
}

// F5: a regular chat names the Meta AI account and still enriches its XMA
// attachment.
func TestMetaAIRegularChatMessages(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(metaAITestSelfID)
	const threadID = int64(42)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: threadID, ThreadType: table.ONE_TO_ONE, FolderName: "inbox",
	}}})

	cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
		ThreadKey:   threadID,
		MessageId:   "meta-plain",
		SenderId:    metaAIMessengerID,
		Text:        "Meta AI plain answer",
		TimestampMs: 1000,
	}}})

	cache.ingest(&table.LSTable{
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey:      threadID,
			MessageId:      "meta-xma",
			AttachmentFbid: "meta-attachment",
			TitleText:      "Meta AI Article",
			ActionUrl:      "https://example.com/ai",
		}},
		LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{{
			AttachmentFbid: "meta-attachment",
			ThreadKey:      threadID,
			MessageId:      "meta-xma",
			NativeUrl:      "https://example.com/ai",
		}},
	})
	cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
		ThreadKey:   threadID,
		MessageId:   "meta-xma",
		SenderId:    metaAIMessengerID,
		Text:        "Here is a link",
		TimestampMs: 2000,
	}}})

	rows := cache.messages(threadID)
	if len(rows) != 2 {
		t.Fatalf("rows = %d, want 2", len(rows))
	}
	byID := make(map[string]message, len(rows))
	for _, row := range rows {
		byID[row.ID] = row
	}
	plain := byID["meta-plain"]
	if plain.Sender != metaAIName {
		t.Errorf("plain sender = %q, want %q", plain.Sender, metaAIName)
	}
	if plain.Text != "Meta AI plain answer" {
		t.Errorf("plain text = %q, want %q", plain.Text, "Meta AI plain answer")
	}
	if plain.FromMe {
		t.Error("a Meta AI message must not be marked as sent by me")
	}

	xma := byID["meta-xma"]
	want := "Here is a link\nhttps://example.com/ai\nMeta AI Article"
	if xma.Text != want {
		t.Errorf("XMA text = %q, want %q", xma.Text, want)
	}
	if xma.Sender != metaAIName {
		t.Errorf("XMA sender = %q, want %q", xma.Sender, metaAIName)
	}
}
