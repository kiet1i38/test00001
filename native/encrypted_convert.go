package main

import (
	"errors"
	"fmt"
	"strconv"
	"strings"

	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

const encryptedWebStanzaIDPlatformBits = 0x1f << 17

var (
	errUnsupportedEncryptedMessage = errors.New("unsupported encrypted message payload")
	errViewOnceEncryptedMessage    = errors.New("view-once encrypted message ignored")
)

type encryptedIncomingMessage struct {
	threadID    int64
	senderID    int64
	messageID   string
	text        string
	timestampMS int64
}

func encryptedNumericID(value, kind string) (int64, error) {
	if value == "" || strings.HasPrefix(value, "+") || strings.HasPrefix(value, "-") {
		return 0, fmt.Errorf("invalid encrypted %s ID", kind)
	}
	id, err := strconv.ParseInt(value, 10, 64)
	if err != nil || id <= 0 {
		return 0, fmt.Errorf("invalid encrypted %s ID", kind)
	}
	return id, nil
}

func encryptedDirectJID(threadID int64) (waTypes.JID, error) {
	if threadID <= 0 {
		return waTypes.JID{}, errors.New("invalid encrypted thread ID")
	}
	return waTypes.JID{
		User:   strconv.FormatInt(threadID, 10),
		Server: waTypes.MessengerServer,
	}, nil
}

func normalizeEncryptedSendJID(jid waTypes.JID) (waTypes.JID, error) {
	if _, err := encryptedNumericID(jid.User, "thread"); err != nil {
		return waTypes.JID{}, err
	}
	jid = jid.ToNonAD()
	switch jid.Server {
	case waTypes.MessengerServer, waTypes.DefaultUserServer, waTypes.GroupServer:
		return jid, nil
	default:
		return waTypes.JID{}, errors.New("unsupported encrypted thread server")
	}
}

func makeEncryptedMessageID(otid int64) waTypes.MessageID {
	return strconv.FormatInt(otid&^encryptedWebStanzaIDPlatformBits, 10)
}

func newEncryptedTextMessage(text string) *waConsumerApplication.ConsumerApplication {
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_MessageText{
						MessageText: &waCommon.MessageText{Text: &text},
					},
				},
			},
		},
	}
}

func encryptedPlaintext(message any) (string, bool) {
	consumer, ok := message.(*waConsumerApplication.ConsumerApplication)
	if !ok || consumer == nil {
		return "", false
	}
	content := consumer.GetPayload().GetContent()
	if content == nil {
		return "", false
	}

	var text *waCommon.MessageText
	switch typed := content.GetContent().(type) {
	case *waConsumerApplication.ConsumerApplication_Content_MessageText:
		text = typed.MessageText
	case *waConsumerApplication.ConsumerApplication_Content_ExtendedTextMessage:
		text = typed.ExtendedTextMessage.GetText()
	default:
		return "", false
	}
	if text == nil || text.Text == nil {
		return "", false
	}
	return text.GetText(), true
}

func encryptedIncomingMetadata(evt *events.FBMessage) (encryptedIncomingMessage, error) {
	if evt == nil {
		return encryptedIncomingMessage{}, errUnsupportedEncryptedMessage
	}
	threadID, err := encryptedNumericID(evt.Info.Chat.User, "thread")
	if err != nil {
		return encryptedIncomingMessage{}, err
	}
	senderID, err := encryptedNumericID(evt.Info.Sender.User, "sender")
	if err != nil {
		return encryptedIncomingMessage{}, err
	}
	if evt.Info.ID == "" {
		return encryptedIncomingMessage{}, errors.New("invalid encrypted message ID")
	}
	var timestampMS int64
	if !evt.Info.Timestamp.IsZero() {
		timestampMS = evt.Info.Timestamp.UnixMilli()
	}
	return encryptedIncomingMessage{
		threadID:    threadID,
		senderID:    senderID,
		messageID:   evt.Info.ID,
		timestampMS: timestampMS,
	}, nil
}

func convertEncryptedFBMessage(evt *events.FBMessage) (encryptedIncomingMessage, error) {
	converted, err := encryptedIncomingMetadata(evt)
	if err != nil {
		return encryptedIncomingMessage{}, err
	}
	text, ok := encryptedPlaintext(evt.Message)
	if !ok {
		return encryptedIncomingMessage{}, errUnsupportedEncryptedMessage
	}
	converted.text = text
	return converted, nil
}

func convertEncryptedIncomingMessage(evt *events.FBMessage) (encryptedIncomingMessage, *mediaRef, error) {
	converted, err := encryptedIncomingMetadata(evt)
	if err != nil {
		return encryptedIncomingMessage{}, nil, err
	}
	consumer, ok := evt.Message.(*waConsumerApplication.ConsumerApplication)
	if !ok || consumer == nil {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	content := consumer.GetPayload().GetContent()
	if content == nil {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	if _, viewOnce := content.GetContent().(*waConsumerApplication.ConsumerApplication_Content_ViewOnceMessage); viewOnce {
		return encryptedIncomingMessage{}, nil, errViewOnceEncryptedMessage
	}
	if media := parseEncryptedMedia(consumer); media != nil {
		converted.text = encryptedMediaDescription(media)
		return converted, media, nil
	}
	text, ok := encryptedPlaintext(consumer)
	if !ok {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	converted.text = text
	return converted, nil, nil
}

func encryptedMediaDescription(media *mediaRef) string {
	if media == nil {
		return ""
	}
	if media.Image {
		return "Shared an image: " + media.Name
	}
	return "Shared a file: " + media.Name
}
