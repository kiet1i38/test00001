package main

import (
	"errors"
	"fmt"
	"strconv"
	"strings"

	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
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

type encryptedIncomingKind uint8

const (
	encryptedIncomingText encryptedIncomingKind = iota
	encryptedIncomingReaction
	encryptedIncomingRevoke
)

type encryptedIncomingMessage struct {
	threadID          int64
	senderID          int64
	messageID         string
	text              string
	timestampMS       int64
	replyTo           string
	kind              encryptedIncomingKind
	actionTargetID    string
	actionEmoji       string
	actionTimestampMS int64
}

type encryptedEventHandler func(encryptedIncomingMessage, *mediaRef)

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

func encryptedSameChat(a, b waTypes.JID) bool {
	normalizedA, errA := normalizeEncryptedSendJID(a)
	normalizedB, errB := normalizeEncryptedSendJID(b)
	if errA != nil || errB != nil {
		return false
	}
	return normalizedA.User == normalizedB.User &&
		(normalizedA.Server == waTypes.GroupServer) == (normalizedB.Server == waTypes.GroupServer)
}

func encryptedActionRemoteJIDAllowed(chat waTypes.JID, remote string) bool {
	groupChat := chat.Server == waTypes.GroupServer
	if remote == "" {
		return true // quotes and archived reactions carry only the message ID
	}
	remoteJID, err := waTypes.ParseJID(remote)
	if remoteJID.Server == waTypes.GroupServer {
		if !groupChat || err != nil {
			return false
		}
		return encryptedSameChat(chat, remoteJID)
	}
	// A direct chat's peer can write the remote JID from their own
	// perspective. In a group, a participant can do the same thing. Only a
	// group-server JID identifies the target chat; other values are not
	// authoritative for routing the action.
	return !groupChat || (err == nil && remoteJID.User != "")
}

func encryptedActionTargetID(chat waTypes.JID, key *waCommon.MessageKey) (string, error) {
	if key == nil || key.GetID() == "" {
		return "", errors.New("encrypted action has an empty target message ID")
	}
	if !encryptedActionRemoteJIDAllowed(chat, key.GetRemoteJID()) {
		return "", errors.New("encrypted action target is in a different chat")
	}
	return key.GetID(), nil
}

func encryptedQuotedTarget(evt *events.FBMessage) string {
	if evt == nil || evt.FBApplication == nil {
		return ""
	}
	quoted := evt.FBApplication.GetMetadata().GetQuotedMessage()
	if quoted == nil || quoted.GetStanzaID() == "" {
		return ""
	}
	if !encryptedActionRemoteJIDAllowed(evt.Info.Chat, quoted.GetRemoteJID()) {
		return ""
	}
	return quoted.GetStanzaID()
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
	if msg, ok := message.(*waArmadilloApplication.Armadillo); ok {
		return encryptedShare(msg)
	}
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
		extended := typed.ExtendedTextMessage
		text = extended.GetText()
		if link := shareURL(extended.GetMatchedText(), extended.GetCanonicalURL()); link != "" {
			return withShare(text.GetText(), extended.GetTitle(), link), true
		}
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
		replyTo:     encryptedQuotedTarget(evt),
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

func encryptedIncomingEventKind(evt *events.FBMessage) string {
	if evt == nil {
		return "unknown"
	}
	consumer, ok := evt.Message.(*waConsumerApplication.ConsumerApplication)
	if !ok || consumer == nil {
		return "message"
	}
	payload := consumer.GetPayload()
	if payload.GetContent().GetReactionMessage() != nil {
		return "reaction"
	}
	if payload.GetApplicationData().GetRevoke() != nil {
		return "revoke"
	}
	if evt.FBApplication.GetMetadata().GetQuotedMessage() != nil {
		return "reply"
	}
	return "message"
}

func convertEncryptedIncomingMessage(evt *events.FBMessage) (encryptedIncomingMessage, *mediaRef, error) {
	converted, err := encryptedIncomingMetadata(evt)
	if err != nil {
		return encryptedIncomingMessage{}, nil, err
	}
	consumer, ok := evt.Message.(*waConsumerApplication.ConsumerApplication)
	if !ok || consumer == nil {
		if body, valid := encryptedPlaintext(evt.Message); valid {
			converted.text = body
			if arm, ok := evt.Message.(*waArmadilloApplication.Armadillo); ok {
				return converted, sharePreview(arm.GetPayload().GetContent().GetExtendedContentMessage().GetPreviews()...), nil
			}
			return converted, nil, nil
		}
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	payload := consumer.GetPayload()
	if payload == nil {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	if content := payload.GetContent(); content != nil {
		if _, viewOnce := content.GetContent().(*waConsumerApplication.ConsumerApplication_Content_ViewOnceMessage); viewOnce {
			return encryptedIncomingMessage{}, nil, errViewOnceEncryptedMessage
		}
		if reaction := content.GetReactionMessage(); reaction != nil {
			targetID, targetErr := encryptedActionTargetID(evt.Info.Chat, reaction.GetKey())
			if targetErr != nil {
				return encryptedIncomingMessage{}, nil, targetErr
			}
			if validateErr := validateEncryptedReactionEmoji(reaction.GetText()); validateErr != nil {
				return encryptedIncomingMessage{}, nil, validateErr
			}
			timestampMS := reaction.GetSenderTimestampMS()
			if timestampMS < 0 {
				return encryptedIncomingMessage{}, nil, errors.New("encrypted reaction has a negative sender timestamp")
			}
			if timestampMS == 0 {
				timestampMS = converted.timestampMS
			}
			converted.kind = encryptedIncomingReaction
			converted.actionTargetID = targetID
			converted.actionEmoji = reaction.GetText()
			converted.actionTimestampMS = timestampMS
			return converted, nil, nil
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
		return converted, sharePreview(content.GetExtendedTextMessage().GetThumbnail()), nil
	}
	if revoke := payload.GetApplicationData().GetRevoke(); revoke != nil {
		targetID, targetErr := encryptedActionTargetID(evt.Info.Chat, revoke.GetKey())
		if targetErr != nil {
			return encryptedIncomingMessage{}, nil, targetErr
		}
		converted.kind = encryptedIncomingRevoke
		converted.actionTargetID = targetID
		converted.actionTimestampMS = converted.timestampMS
		return converted, nil, nil
	}
	return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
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
