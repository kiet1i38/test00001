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

var errUnsupportedEncryptedMessage = errors.New("unsupported encrypted message payload")

type encryptedIncomingKind uint8

const (
	encryptedIncomingText encryptedIncomingKind = iota
	encryptedIncomingReaction
	encryptedIncomingRevoke
	encryptedIncomingEdit
	encryptedIncomingRavenNotif
)

type encryptedRavenIncoming struct {
	typ   string
	media string
}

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
	fromMe            bool
	history           bool
	viewOnce          *viewOnceRef
	raven             *encryptedRavenIncoming
	actionKey         *waCommon.MessageKey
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

// encryptedSenderID resolves the numeric sender ID of an event. A non-numeric
// @bot JID (Meta AI) maps to the Meta AI ID instead of being dropped; human
// senders with empty, signed, overflowing or invalid IDs stay rejected.
func encryptedSenderID(jid waTypes.JID) (int64, error) {
	id, err := encryptedNumericID(jid.User, "sender")
	if err == nil {
		return id, nil
	}
	if jid.Server == waTypes.BotServer && jid.User != "" {
		return metaAIMessengerID, nil
	}
	return 0, err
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

// encryptedEffectiveChatJID returns the conversation JID for an incoming E2EE
// event. Meta AI replies in a 1-on-1 E2EE chat can arrive from
// 156025504001094@msgr with the real peer chat in MsgMetaInfo.TargetChat.
func encryptedEffectiveChatJID(evt *events.FBMessage, senderID int64) waTypes.JID {
	if evt == nil {
		return waTypes.JID{}
	}
	target := evt.Info.MsgMetaInfo.TargetChat
	if !target.IsEmpty() && (senderID == metaAIMessengerID || evt.Info.Sender.IsBot() || evt.FBApplication.GetMetadata().GetBotResponseID() != "") {
		if _, err := encryptedNumericID(target.User, "thread"); err == nil {
			return target.ToNonAD()
		}
	}
	return evt.Info.Chat
}

func encryptedQuotedTarget(evt *events.FBMessage) string {
	if evt == nil || evt.FBApplication == nil {
		return ""
	}
	quoted := evt.FBApplication.GetMetadata().GetQuotedMessage()
	if quoted == nil || quoted.GetStanzaID() == "" {
		return ""
	}
	senderID, _ := encryptedSenderID(evt.Info.Sender)
	chat := encryptedEffectiveChatJID(evt, senderID)
	if !encryptedActionRemoteJIDAllowed(chat, quoted.GetRemoteJID()) {
		return ""
	}
	return quoted.GetStanzaID()
}

func makeEncryptedMessageID(otid int64) waTypes.MessageID {
	return strconv.FormatInt(otid&^encryptedWebStanzaIDPlatformBits, 10)
}

// newEncryptedTextMessage builds a consumer text message. The summon token is
// the app layer's token for this message: empty for ordinary text, which then
// carries no AI command at all.
func newEncryptedTextMessage(text, summonToken string) *waConsumerApplication.ConsumerApplication {
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_MessageText{
						MessageText: &waCommon.MessageText{Text: &text, Commands: metaAIPromptCommands(text, summonToken)},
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
	senderID, err := encryptedSenderID(evt.Info.Sender)
	if err != nil {
		return encryptedIncomingMessage{}, err
	}
	chatJID := encryptedEffectiveChatJID(evt, senderID)
	threadID, err := encryptedNumericID(chatJID.User, "thread")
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
		fromMe:      evt.Info.IsFromMe,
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

	// Armadillo messages: return the content type name.
	if armadillo, ok := evt.Message.(*waArmadilloApplication.Armadillo); ok && armadillo != nil {
		content := armadillo.GetPayload().GetContent()
		if content == nil {
			if armadillo.GetPayload().GetApplicationData().GetAiBotResponse() != nil {
				return "armadillo_ai_bot_response"
			}
			return armadilloNoContentKind(armadillo)
		}
		switch content.GetContent().(type) {
		case *waArmadilloApplication.Armadillo_Content_ExtendedContentMessage:
			return "armadillo_xma"
		case *waArmadilloApplication.Armadillo_Content_ExtendedMessageContentWithSear:
			return "armadillo_sear"
		case *waArmadilloApplication.Armadillo_Content_ImageGalleryMessage_:
			return "armadillo_gallery"
		case *waArmadilloApplication.Armadillo_Content_CommonSticker_:
			return "armadillo_sticker"
		case *waArmadilloApplication.Armadillo_Content_PaymentsTransactionMessage_:
			return "armadillo_payment"
		case *waArmadilloApplication.Armadillo_Content_BumpExistingMessage_:
			return "armadillo_bump"
		case *waArmadilloApplication.Armadillo_Content_NoteReplyMessage_:
			return "armadillo_note_reply"
		case *waArmadilloApplication.Armadillo_Content_RavenMessage_,
			*waArmadilloApplication.Armadillo_Content_RavenMessageMsgr:
			return "armadillo_raven"
		case *waArmadilloApplication.Armadillo_Content_ScreenshotAction_:
			return "armadillo_screenshot"
		case *waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_:
			return "armadillo_raven_notif"
		case *waArmadilloApplication.Armadillo_Content_NetworkVerificationMessage_:
			return "armadillo_network_verification"
		default:
			return "armadillo"
		}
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
	content := payload.GetContent()
	if content != nil {
		switch content.GetContent().(type) {
		case *waConsumerApplication.ConsumerApplication_Content_EditMessage:
			return "edit"
		case *waConsumerApplication.ConsumerApplication_Content_LocationMessage:
			return "location"
		case *waConsumerApplication.ConsumerApplication_Content_LiveLocationMessage:
			return "live_location"
		case *waConsumerApplication.ConsumerApplication_Content_ContactMessage:
			return "contact"
		case *waConsumerApplication.ConsumerApplication_Content_ContactsArrayMessage:
			return "contacts"
		case *waConsumerApplication.ConsumerApplication_Content_GroupInviteMessage:
			return "group_invite"
		case *waConsumerApplication.ConsumerApplication_Content_PollCreationMessage:
			return "poll"
		case *waConsumerApplication.ConsumerApplication_Content_StatusTextMessage:
			return "status_text"
		case *waConsumerApplication.ConsumerApplication_Content_ExtendedTextMessage:
			return "extended_text"
		}
	}
	if evt.FBApplication.GetMetadata().GetQuotedMessage() != nil {
		return "reply"
	}
	return "message"
}

// armadilloNoContentKind classifies an Armadillo payload that carries no
// content and no AiBotResponse into a fixed kind word for the debug log.
// Only the payload shape is inspected; no content or IDs are logged. The
// cases are limited to what the pinned waArmadilloApplication proto can
// carry: a metadata sync notification, a message history document, an
// encrypted backups secrets signal, a subprotocol, any other application
// data or signal, or an empty payload.
func armadilloNoContentKind(armadillo *waArmadilloApplication.Armadillo) string {
	payload := armadillo.GetPayload()
	if payload == nil {
		return "armadillo_empty"
	}
	switch typed := payload.GetPayload().(type) {
	case *waArmadilloApplication.Armadillo_Payload_ApplicationData:
		applicationData := typed.ApplicationData
		if applicationData == nil {
			return "armadillo_app_other"
		}
		switch applicationData.GetApplicationData().(type) {
		case *waArmadilloApplication.Armadillo_ApplicationData_MetadataSync:
			return "armadillo_app_metadata_sync_notification"
		case *waArmadilloApplication.Armadillo_ApplicationData_AiBotResponse:
			return "armadillo_ai_bot_response"
		case *waArmadilloApplication.Armadillo_ApplicationData_MessageHistoryDocumentMessage_:
			return "armadillo_app_message_history_document"
		default:
			return "armadillo_app_other"
		}
	case *waArmadilloApplication.Armadillo_Payload_Signal:
		signal := typed.Signal
		if signal == nil {
			return "armadillo_signal_other"
		}
		switch signal.GetSignal().(type) {
		case *waArmadilloApplication.Armadillo_Signal_EncryptedBackupsSecrets_:
			return "armadillo_signal_encrypted_backups_secrets"
		default:
			return "armadillo_signal_other"
		}
	case *waArmadilloApplication.Armadillo_Payload_SubProtocol:
		return "armadillo_subprotocol"
	default:
		return "armadillo_empty"
	}
}

func convertEncryptedIncomingMessage(evt *events.FBMessage) (encryptedIncomingMessage, *mediaRef, error) {
	return convertEncryptedIncomingMessageWithSource(evt, "live")
}

func convertEncryptedIncomingMessageWithSource(evt *events.FBMessage, source string) (encryptedIncomingMessage, *mediaRef, error) {
	converted, err := encryptedIncomingMetadata(evt)
	if err != nil {
		return encryptedIncomingMessage{}, nil, err
	}
	converted.history = source != "live"

	// Handle Armadillo messages (waArmadilloApplication.Armadillo).
	if armadillo, ok := evt.Message.(*waArmadilloApplication.Armadillo); ok && armadillo != nil {
		return convertArmadilloIncomingMessageWithSource(converted, evt, armadillo, source)
	}

	consumer, ok := evt.Message.(*waConsumerApplication.ConsumerApplication)
	if !ok || consumer == nil {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	payload := consumer.GetPayload()
	if payload == nil {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	if content := payload.GetContent(); content != nil {
		if edit := content.GetEditMessage(); edit != nil {
			targetID, targetErr := encryptedActionTargetID(evt.Info.Chat, edit.GetKey())
			if targetErr != nil {
				return encryptedIncomingMessage{}, nil, targetErr
			}
			editedMsg := edit.GetMessage()
			if editedMsg == nil || editedMsg.Text == nil {
				return encryptedIncomingMessage{}, nil, errors.New("encrypted edit has no message text")
			}
			editedText := sanitizeXMAText(editedMsg.GetText())
			if editedText == "" {
				return encryptedIncomingMessage{}, nil, errors.New("encrypted edit has empty message text")
			}
			timestampMS := edit.GetTimestampMS()
			if timestampMS < 0 {
				return encryptedIncomingMessage{}, nil, errors.New("encrypted edit has a negative timestamp")
			}
			if timestampMS == 0 {
				timestampMS = converted.timestampMS
			}
			converted.kind = encryptedIncomingEdit
			converted.actionTargetID = targetID
			converted.text = editedText
			converted.actionTimestampMS = timestampMS
			return converted, nil, nil
		}
		if typed, viewOnce := content.GetContent().(*waConsumerApplication.ConsumerApplication_Content_ViewOnceMessage); viewOnce {
			return convertConsumerViewOnceIncomingMessage(converted, typed.ViewOnceMessage, source)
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
		if extended := content.GetExtendedTextMessage(); extended != nil {
			text, ok := convertExtendedTextMessage(extended)
			if !ok {
				return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
			}
			converted.text = text
			return converted, nil, nil
		}
		text, ok := encryptedPlaintext(consumer)
		if !ok {
			// Try visible-type labels for ConsumerApplication content types
			// that are currently dropped (location, contacts, polls, etc.).
			if label, visible := consumerVisibleContentLabel(content); visible {
				converted.text = label
				return converted, nil, nil
			}
			return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
		}
		converted.text = text
		return converted, nil, nil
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

const (
	viewOncePhotoLabel   = "[View-once photo: open in Messenger]"
	viewOnceVideoLabel   = "[View-once video: open in Messenger]"
	viewOnceMessageLabel = "[View-once message: open in Messenger]"
	replayPhotoLabel     = "[Replay photo: open in Messenger]"
	replayVideoLabel     = "[Replay video: open in Messenger]"
	replayMessageLabel   = "[Replay message: open in Messenger]"
	keepInChatPhotoLabel = "[Photo: open in Messenger]"
	keepInChatVideoLabel = "[Video: open in Messenger]"
)

// attributeAIResponseText prefixes a Meta AI reply that arrived under a sender
// other than Meta AI's own ID. The envelope sender is never rewritten, so
// revokes, encrypted edits, reactions and replies keep working.
func attributeAIResponseText(text string, senderID int64) string {
	if senderID == metaAIMessengerID {
		return text
	}
	if text == metaAIReplyFallbackLabel || strings.HasPrefix(text, "Meta AI: ") {
		return text
	}
	return "Meta AI: " + text
}

// convertArmadilloIncomingMessage converts an Armadillo application message
// using the live debug source. Protocol/control items remain ignored.
func convertArmadilloIncomingMessage(
	converted encryptedIncomingMessage,
	evt *events.FBMessage,
	armadillo *waArmadilloApplication.Armadillo,
) (encryptedIncomingMessage, *mediaRef, error) {
	return convertArmadilloIncomingMessageWithSource(converted, evt, armadillo, "live")
}

func convertArmadilloIncomingMessageWithSource(
	converted encryptedIncomingMessage,
	evt *events.FBMessage,
	armadillo *waArmadilloApplication.Armadillo,
	source string,
) (encryptedIncomingMessage, *mediaRef, error) {
	payload := armadillo.GetPayload()
	if payload == nil {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	content := payload.GetContent()
	if content == nil {
		if appData := payload.GetApplicationData(); appData != nil {
			if aiBot := appData.GetAiBotResponse(); aiBot != nil {
				text := sanitizeXMAText(aiBot.GetMessageText())
				if strings.TrimSpace(text) == "" {
					text = metaAIReplyFallbackLabel
				}
				converted.text = attributeAIResponseText(text, converted.senderID)
				return converted, nil, nil
			}
		}
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}

	switch typed := content.GetContent().(type) {
	case *waArmadilloApplication.Armadillo_Content_RavenMessage_:
		return convertRavenIncomingMessage(converted, typed.RavenMessage, "raven", source)
	case *waArmadilloApplication.Armadillo_Content_RavenMessageMsgr:
		return convertRavenIncomingMessage(converted, typed.RavenMessageMsgr, "raven_msgr", source)
	case *waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_:
		return convertRavenActionNotifIncomingMessage(converted, evt, typed.RavenActionNotifMessage, source)
	}

	xma := armadilloExtendedContentMessage(content)
	if xma != nil {
		writeArmadilloXMADebugLog(
			xma.GetTargetType(),
			source,
			strings.TrimSpace(sanitizeXMAText(xma.GetMessageText())) != "",
			sanitizeXMATitle(xma.GetTitleText()) != "",
			xmaUsableLink(xma) != "",
			xma.GetXmaDataclass() != "",
			evt.FBApplication.GetMetadata().GetBotResponseID() != "",
			converted.senderID == metaAIMessengerID,
		)
		writeAIDataclassDebugLog(xma, source)
	}

	text, ok := convertArmadilloContent(content)
	if !ok {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	if text == "" {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	if xma != nil && isAIResponseXMAType(xma.GetTargetType()) {
		text = attributeAIResponseText(text, converted.senderID)
	}
	converted.text = text
	return converted, nil, nil
}

func convertConsumerViewOnceIncomingMessage(
	converted encryptedIncomingMessage,
	viewOnce *waConsumerApplication.ConsumerApplication_ViewOnceMessage,
	source string,
) (encryptedIncomingMessage, *mediaRef, error) {
	media := consumerViewOnceMediaTypeName(viewOnce)
	converted.text = viewOnceLabel(media)
	hasPath, hasKey := false, false
	if viewOnceDebugEnabled() {
		hasPath, hasKey = consumerViewOnceDebugFlags(viewOnce, media)
		writeViewOnceDebugLog("consumer_view_once", "view_once", media, source, hasPath, hasKey)
	}
	return converted, nil, nil
}

func convertRavenIncomingMessage(
	converted encryptedIncomingMessage,
	raven *waArmadilloApplication.Armadillo_Content_RavenMessage,
	form, source string,
) (encryptedIncomingMessage, *mediaRef, error) {
	typ := ravenEphemeralTypeName(raven)
	media := ravenMediaTypeName(raven)
	converted.raven = &encryptedRavenIncoming{typ: typ, media: media}
	if typ == "keep_in_chat" {
		debug := viewOnceDebugEnabled()
		ref, text, hasPath, hasKey := convertKeepInChatRaven(raven, media, debug)
		converted.text = text
		writeViewOnceDebugLog(form, typ, media, source, hasPath, hasKey)
		return converted, ref, nil
	}

	if typ == "allow_replay" {
		converted.text = replayLabel(media)
	} else {
		converted.text = viewOnceLabel(media)
	}
	if converted.fromMe {
		if label, ok := viewOnceSentLabelForRaven(typ, media); ok {
			converted.text = label
		}
	}
	// Only a live incoming Raven photo or video with both download secrets is
	// eligible for the separate in-memory opener. All other forms remain
	// label-only and never return a normal mediaRef.
	if source == "live" && !converted.history && !converted.fromMe &&
		(typ == "view_once" || typ == "allow_replay") {
		if media == "image" {
			if transport, decodeErr := raven.DecodeImageMessage(); decodeErr == nil {
				ref := mediaRefFromImageTransport(transport)
				if validViewOnceMediaRef(ref) {
					converted.viewOnce = &viewOnceRef{media: ref, replay: typ == "allow_replay", video: false}
				}
			}
		} else if media == "video" {
			if transport, decodeErr := raven.DecodeVideoMessage(); decodeErr == nil {
				ref := mediaRefFromVideoTransport(transport)
				if validViewOnceMediaRef(ref) {
					converted.viewOnce = &viewOnceRef{media: ref, replay: typ == "allow_replay", video: true}
				}
			}
		}
	}
	hasPath, hasKey := false, false
	if viewOnceDebugEnabled() {
		hasPath, hasKey = ravenViewOnceDebugFlags(raven, media)
		writeViewOnceDebugLog(form, typ, media, source, hasPath, hasKey)
	}
	return converted, nil, nil
}

func convertRavenActionNotifIncomingMessage(
	converted encryptedIncomingMessage,
	evt *events.FBMessage,
	notif *waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage,
	source ...string,
) (encryptedIncomingMessage, *mediaRef, error) {
	logSource := "live"
	if len(source) > 0 {
		logSource = source[0]
	}
	writeRavenNotifFormDebugLogForEvent(evt, notif, logSource)
	if notif == nil || notif.GetKey() == nil || notif.GetKey().GetID() == "" ||
		notif.GetActionType() != waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_PLAYED ||
		notif.GetActionTimestamp() < 0 {
		return encryptedIncomingMessage{}, nil, errUnsupportedEncryptedMessage
	}
	if err := validateViewOnceNotificationKey(evt.Info.Chat, notif.GetKey()); err != nil {
		return encryptedIncomingMessage{}, nil, err
	}
	converted.kind = encryptedIncomingRavenNotif
	converted.actionTargetID = notif.GetKey().GetID()
	converted.actionKey = notif.GetKey()
	converted.actionTimestampMS = notif.GetActionTimestamp()
	return converted, nil, nil
}

func ravenEphemeralTypeName(raven *waArmadilloApplication.Armadillo_Content_RavenMessage) string {
	if raven == nil || raven.EphemeralType == nil {
		return "unset"
	}
	switch *raven.EphemeralType {
	case waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE:
		return "view_once"
	case waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY:
		return "allow_replay"
	case waArmadilloApplication.Armadillo_Content_RavenMessage_KEEP_IN_CHAT:
		return "keep_in_chat"
	default:
		return "unknown"
	}
}

func ravenMediaTypeName(raven *waArmadilloApplication.Armadillo_Content_RavenMessage) string {
	if raven == nil {
		return "unknown"
	}
	switch raven.GetMediaContent().(type) {
	case *waArmadilloApplication.Armadillo_Content_RavenMessage_ImageMessage:
		return "image"
	case *waArmadilloApplication.Armadillo_Content_RavenMessage_VideoMessage:
		return "video"
	default:
		return "unknown"
	}
}

func consumerViewOnceMediaTypeName(viewOnce *waConsumerApplication.ConsumerApplication_ViewOnceMessage) string {
	if viewOnce == nil {
		return "unknown"
	}
	switch viewOnce.GetViewOnceContent().(type) {
	case *waConsumerApplication.ConsumerApplication_ViewOnceMessage_ImageMessage:
		return "image"
	case *waConsumerApplication.ConsumerApplication_ViewOnceMessage_VideoMessage:
		return "video"
	default:
		return "unknown"
	}
}

func viewOnceLabel(media string) string {
	switch media {
	case "image":
		return viewOncePhotoLabel
	case "video":
		return viewOnceVideoLabel
	default:
		return viewOnceMessageLabel
	}
}

// replayLabel labels a message the sender allowed to be replayed after viewing
// it. The normal media path stays label-only; eligible live photos use the
// separate view-once opener instead.
func replayLabel(media string) string {
	switch media {
	case "image":
		return replayPhotoLabel
	case "video":
		return replayVideoLabel
	default:
		return replayMessageLabel
	}
}

func convertKeepInChatRaven(
	raven *waArmadilloApplication.Armadillo_Content_RavenMessage,
	media string,
	debug bool,
) (*mediaRef, string, bool, bool) {
	switch media {
	case "image":
		transport, err := raven.DecodeImageMessage()
		if err != nil {
			return nil, keepInChatPhotoLabel, false, false
		}
		hasPath, hasKey := false, false
		if debug {
			hasPath, hasKey = imageTransportDebugFlags(transport)
		}
		ref := mediaRefFromImageTransport(transport)
		if ref == nil {
			return nil, keepInChatPhotoLabel, hasPath, hasKey
		}
		return ref, encryptedMediaDescription(ref), hasPath, hasKey
	case "video":
		transport, err := raven.DecodeVideoMessage()
		if err != nil {
			return nil, keepInChatVideoLabel, false, false
		}
		hasPath, hasKey := false, false
		if debug {
			hasPath, hasKey = videoTransportDebugFlags(transport)
		}
		ref := mediaRefFromVideoTransport(transport)
		if ref == nil {
			return nil, keepInChatVideoLabel, hasPath, hasKey
		}
		return ref, encryptedMediaDescription(ref), hasPath, hasKey
	default:
		return nil, viewOnceMessageLabel, false, false
	}
}

// ravenViewOnceDebugFlags decodes only while the caller has enabled the log,
// and returns booleans rather than retaining the decoded transport.
func ravenViewOnceDebugFlags(raven *waArmadilloApplication.Armadillo_Content_RavenMessage, media string) (bool, bool) {
	if raven == nil {
		return false, false
	}
	switch media {
	case "image":
		transport, err := raven.DecodeImageMessage()
		if err != nil {
			return false, false
		}
		return imageTransportDebugFlags(transport)
	case "video":
		transport, err := raven.DecodeVideoMessage()
		if err != nil {
			return false, false
		}
		return videoTransportDebugFlags(transport)
	default:
		return false, false
	}
}

// consumerViewOnceDebugFlags likewise reduces a decoded transport to two
// booleans immediately; no media reference or payload metadata is returned.
func consumerViewOnceDebugFlags(viewOnce *waConsumerApplication.ConsumerApplication_ViewOnceMessage, media string) (bool, bool) {
	if viewOnce == nil {
		return false, false
	}
	switch media {
	case "image":
		message := viewOnce.GetImageMessage()
		if message == nil {
			return false, false
		}
		transport, err := message.Decode()
		if err != nil {
			return false, false
		}
		return imageTransportDebugFlags(transport)
	case "video":
		message := viewOnce.GetVideoMessage()
		if message == nil {
			return false, false
		}
		transport, err := message.Decode()
		if err != nil {
			return false, false
		}
		return videoTransportDebugFlags(transport)
	default:
		return false, false
	}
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
