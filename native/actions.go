package main

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"time"
	"unicode"

	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

const maxEncryptedReactionBytes = 64

var errEncryptedRevokeNotOwn = errors.New("cannot revoke an encrypted message sent by someone else")

type encryptedMessageTarget struct {
	messageID string
	senderID  int64
	fromMe    bool
}

func validateEncryptedMessageTarget(target encryptedMessageTarget) error {
	if target.messageID == "" {
		return errors.New("encrypted message target has an empty message ID")
	}
	if target.senderID <= 0 {
		return errors.New("encrypted message target has a non-positive sender ID")
	}
	return nil
}

func encryptedMessageTargetJID(target encryptedMessageTarget) (waTypes.JID, error) {
	if err := validateEncryptedMessageTarget(target); err != nil {
		return waTypes.JID{}, err
	}
	return waTypes.JID{
		User:   strconv.FormatInt(target.senderID, 10),
		Server: waTypes.MessengerServer,
	}, nil
}

func makeEncryptedMessageKey(chat waTypes.JID, target encryptedMessageTarget) (*waCommon.MessageKey, error) {
	if err := validateEncryptedMessageTarget(target); err != nil {
		return nil, err
	}
	key := &waCommon.MessageKey{
		RemoteJID: proto.String(chat.String()),
		ID:        proto.String(target.messageID),
	}
	if target.fromMe {
		key.FromMe = proto.Bool(true)
	}
	if chat.Server != waTypes.MessengerServer && chat.Server != waTypes.DefaultUserServer {
		sender, err := encryptedMessageTargetJID(target)
		if err != nil {
			return nil, err
		}
		key.Participant = proto.String(sender.String())
	}
	return key, nil
}

func makeEncryptedReplyMetadata(target encryptedMessageTarget) (*waMsgApplication.MessageApplication_Metadata, error) {
	sender, err := encryptedMessageTargetJID(target)
	if err != nil {
		return nil, err
	}
	return &waMsgApplication.MessageApplication_Metadata{
		QuotedMessage: &waMsgApplication.MessageApplication_Metadata_QuotedMessage{
			StanzaID:    proto.String(target.messageID),
			Participant: proto.String(sender.String()),
			Payload:     nil,
		},
	}, nil
}

func validateEncryptedReactionEmoji(emoji string) error {
	if len(emoji) > maxEncryptedReactionBytes {
		return fmt.Errorf("encrypted reaction exceeds %d bytes", maxEncryptedReactionBytes)
	}
	for _, r := range emoji {
		if unicode.IsControl(r) {
			return errors.New("encrypted reaction contains a control character")
		}
	}
	return nil
}

func makeEncryptedReactionMessage(
	chat waTypes.JID,
	target encryptedMessageTarget,
	emoji string,
	senderTimestampMS int64,
) (*waConsumerApplication.ConsumerApplication, error) {
	key, err := makeEncryptedMessageKey(chat, target)
	if err != nil {
		return nil, err
	}
	if err = validateEncryptedReactionEmoji(emoji); err != nil {
		return nil, err
	}
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_ReactionMessage{
						ReactionMessage: &waConsumerApplication.ConsumerApplication_ReactionMessage{
							Key:               key,
							Text:              proto.String(emoji),
							SenderTimestampMS: proto.Int64(senderTimestampMS),
						},
					},
				},
			},
		},
	}, nil
}

func makeEncryptedRevokeMessage(chat waTypes.JID, target encryptedMessageTarget) (*waConsumerApplication.ConsumerApplication, error) {
	if err := validateEncryptedMessageTarget(target); err != nil {
		return nil, err
	}
	if !target.fromMe {
		return nil, errEncryptedRevokeNotOwn
	}
	key, err := makeEncryptedMessageKey(chat, target)
	if err != nil {
		return nil, err
	}
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_ApplicationData{
				ApplicationData: &waConsumerApplication.ConsumerApplication_ApplicationData{
					ApplicationContent: &waConsumerApplication.ConsumerApplication_ApplicationData_Revoke{
						Revoke: &waConsumerApplication.ConsumerApplication_RevokeMessage{Key: key},
					},
				},
			},
		},
	}, nil
}

func (ec *encryptedClient) sendEncryptedAction(
	ctx context.Context,
	threadJID waTypes.JID,
	message *waConsumerApplication.ConsumerApplication,
	metadata *waMsgApplication.MessageApplication_Metadata,
	action string,
) (string, error) {
	opCtx, client, done, err := ec.beginOperation(ctx)
	if err != nil {
		return "", err
	}
	defer done()
	if err = encryptedConnectionReady(client); err != nil {
		return "", err
	}
	messageID := makeEncryptedMessageID(methods.GenerateEpochID())
	resp, err := client.SendFBMessage(
		opCtx,
		threadJID,
		message,
		metadata,
		whatsmeow.SendRequestExtra{ID: messageID},
	)
	if err != nil {
		return "", fmt.Errorf("send encrypted %s: %w", action, err)
	}
	if resp.ID == "" {
		return "", fmt.Errorf("send encrypted %s returned an empty message ID", action)
	}
	return string(resp.ID), nil
}

// SendReply sends one encrypted text reply and returns its confirmed ID. The
// summon token is the app layer's token for a Meta AI prompt and empty
// otherwise.
func (ec *encryptedClient) SendReply(ctx context.Context, threadID int64, text string, target encryptedMessageTarget, summonToken string) (string, error) {
	if ec == nil {
		return "", errors.New("send reply on nil encrypted client")
	}
	if ctx == nil {
		return "", errors.New("send encrypted reply with nil context")
	}
	if text == "" {
		return "", errors.New("send empty encrypted reply")
	}
	metadata, err := makeEncryptedReplyMetadata(target)
	if err != nil {
		return "", err
	}
	threadJID, err := ec.threadJID(threadID)
	if err != nil {
		return "", err
	}
	return ec.sendEncryptedAction(ctx, threadJID, newEncryptedTextMessage(text, summonToken), metadata, "reply")
}

func (ec *encryptedClient) SendReaction(ctx context.Context, threadID int64, emoji string, target encryptedMessageTarget) (string, error) {
	if ec == nil {
		return "", errors.New("send reaction on nil encrypted client")
	}
	if ctx == nil {
		return "", errors.New("send encrypted reaction with nil context")
	}
	if err := validateEncryptedMessageTarget(target); err != nil {
		return "", err
	}
	if err := validateEncryptedReactionEmoji(emoji); err != nil {
		return "", err
	}
	threadJID, err := ec.threadJID(threadID)
	if err != nil {
		return "", err
	}
	message, err := makeEncryptedReactionMessage(threadJID, target, emoji, time.Now().UnixMilli())
	if err != nil {
		return "", err
	}
	return ec.sendEncryptedAction(ctx, threadJID, message, nil, "reaction")
}

func (ec *encryptedClient) SendRevoke(ctx context.Context, threadID int64, target encryptedMessageTarget) (string, error) {
	if ec == nil {
		return "", errors.New("send revoke on nil encrypted client")
	}
	if ctx == nil {
		return "", errors.New("send encrypted revoke with nil context")
	}
	if err := validateEncryptedMessageTarget(target); err != nil {
		return "", err
	}
	if !target.fromMe {
		return "", errEncryptedRevokeNotOwn
	}
	threadJID, err := ec.threadJID(threadID)
	if err != nil {
		return "", err
	}
	message, err := makeEncryptedRevokeMessage(threadJID, target)
	if err != nil {
		return "", err
	}
	return ec.sendEncryptedAction(ctx, threadJID, message, &waMsgApplication.MessageApplication_Metadata{}, "revoke")
}

type encryptedMessageActionSender interface {
	SetGroup(threadID int64, group bool)
	SendReply(ctx context.Context, threadID int64, text string, target encryptedMessageTarget, summonToken string) (string, error)
	SendReaction(ctx context.Context, threadID int64, emoji string, target encryptedMessageTarget) (string, error)
	SendRevoke(ctx context.Context, threadID int64, target encryptedMessageTarget) (string, error)
}

type preparedMessageAction struct {
	thread        threadSnapshot
	target        messageActionTarget
	lightspeed    lightspeedAPI
	encrypted     encryptedTransport
	encryptedErr  string
	connectionErr string
}

func (a *app) prepareMessageAction(threadID int64, messageID string) (preparedMessageAction, error) {
	if a == nil || a.cache == nil {
		return preparedMessageAction{}, errors.New("native helper is not initialized")
	}
	thread, ok := a.cache.thread(threadID)
	if !ok {
		return preparedMessageAction{}, errors.New("unknown conversation id; use an id from the conversations response")
	}
	target, err := a.cache.actionTarget(threadID, messageID)
	if err != nil {
		return preparedMessageAction{}, err
	}
	if target.senderID <= 0 {
		return preparedMessageAction{}, errors.New("message action target has an invalid sender")
	}
	a.mu.Lock()
	started := a.started
	prepared := preparedMessageAction{
		thread:        thread,
		target:        target,
		lightspeed:    a.lightspeed,
		encrypted:     a.encrypted,
		encryptedErr:  a.encryptedErr,
		connectionErr: a.connectionErr,
	}
	a.mu.Unlock()
	if !started {
		return preparedMessageAction{}, errors.New("native helper is not started; send a start request first")
	}
	return prepared, nil
}

func messageActionNetworkError(action string, err error, apps ...*app) error {
	var message string
	if len(apps) > 0 && apps[0] != nil {
		message = apps[0].safeNetworkError(err, action+" failed")
	} else {
		message = safeNetworkError(err, action+" failed")
	}
	return fmt.Errorf("%s; delivery is unconfirmed; check the conversation before retrying", message)
}

func (p preparedMessageAction) encryptedSender(action string) (encryptedMessageActionSender, bool, error) {
	if p.encrypted == nil {
		if p.encryptedErr != "" {
			return nil, false, errors.New(p.encryptedErr)
		}
		return nil, false, fmt.Errorf("encrypted transport is unavailable; %s was not attempted", action)
	}
	sender, ok := p.encrypted.(encryptedMessageActionSender)
	if !ok {
		return nil, false, fmt.Errorf("encrypted transport does not support %s; the action was not attempted", action)
	}
	if p.target.senderID <= 0 {
		return nil, false, errors.New("message action target has an invalid sender")
	}
	group, known := transferEncryptedGroup(p.thread)
	if !known {
		return nil, false, fmt.Errorf("encrypted conversation type is unsupported; %s was not attempted", action)
	}
	sender.SetGroup(p.thread.id, group)
	return sender, group, nil
}

func (p preparedMessageAction) regularClient(action string) (lightspeedAPI, error) {
	if p.lightspeed == nil {
		return nil, fmt.Errorf("Messenger transport is unavailable; %s was not attempted", action)
	}
	if p.connectionErr != "" {
		return nil, errors.New(p.connectionErr)
	}
	return p.lightspeed, nil
}

func ownMessageActionTarget(target messageActionTarget) bool {
	return target.selfID > 0 && target.senderID == target.selfID && target.fromMe
}

func encryptedActionTarget(target messageActionTarget) encryptedMessageTarget {
	return encryptedMessageTarget{messageID: target.messageID, senderID: target.senderID, fromMe: target.fromMe}
}

func (a *app) ingestRegularActionResponse(client lightspeedAPI, tbl *table.LSTable) {
	if tbl == nil {
		return
	}
	a.cache.ingest(tbl)
	client.PostHandlePublishResponse(tbl)
}

func (a *app) reply(ctx context.Context, threadID int64, messageID, text string) error {
	if text == "" {
		return errors.New("reply requires non-empty text")
	}
	prepared, err := a.prepareMessageAction(threadID, messageID)
	if err != nil {
		return err
	}
	if prepared.thread.encrypted {
		sender, _, err := prepared.encryptedSender("reply")
		if err != nil {
			return err
		}
		summonToken, err := a.metaAISummonTokenFor(text)
		if err != nil {
			return err
		}
		confirmedID, err := sender.SendReply(ctx, threadID, text, encryptedActionTarget(prepared.target), summonToken)
		if err != nil {
			return messageActionNetworkError("encrypted reply failed", err, a)
		}
		if confirmedID == "" {
			return errors.New("encrypted reply returned no confirmed message ID; delivery is unconfirmed; check the conversation before retrying")
		}
		a.cache.addOutgoingWithReply(threadID, confirmedID, "", text, a.cache.currentTimestamp(), false, messageID)
		a.summonMetaAI(prepared.thread, confirmedID, text, summonToken)
		return nil
	}

	client, err := prepared.regularClient("reply")
	if err != nil {
		return err
	}
	if err = client.WaitUntilCanSendMessages(ctx, sendWaitTimeout); err != nil {
		return messageActionNetworkError("Messenger reply failed", err, a)
	}
	otid := methods.GenerateEpochID()
	task := regularSendTask(prepared.thread, text, otid)
	task.ReplyMetaData = &socket.ReplyMetaData{
		ReplyMessageId:  messageID,
		ReplySourceType: 1,
		ReplyType:       0,
		ReplySender:     prepared.target.senderID,
	}
	tbl, err := client.ExecuteTasks(ctx, task)
	if err != nil {
		return messageActionNetworkError("Messenger reply failed", err, a)
	}
	a.ingestRegularActionResponse(client, tbl)
	confirmedID, err := confirmedMessageID(tbl, otid)
	if errors.Is(err, errSendRejected) {
		return errors.New("Messenger rejected the reply; it was not confirmed as sent")
	} else if err != nil {
		return errors.New("Messenger did not confirm the reply message ID; delivery is unconfirmed; check the conversation before retrying")
	}
	timestamp := a.cache.currentTimestamp()
	if parsed, parseErr := methods.ParseMessageID(confirmedID); parseErr == nil {
		delta := timestamp - parsed
		if delta < 0 {
			delta = -delta
		}
		if delta <= time.Hour.Milliseconds() {
			timestamp = parsed
		}
	}
	a.cache.addOutgoingWithReply(threadID, confirmedID, strconv.FormatInt(otid, 10), text, timestamp, false, messageID)
	return nil
}

func (a *app) react(ctx context.Context, threadID int64, messageID, emoji string) error {
	if err := validateEncryptedReactionEmoji(emoji); err != nil {
		return err
	}
	prepared, err := a.prepareMessageAction(threadID, messageID)
	if err != nil {
		return err
	}
	if prepared.target.selfID <= 0 {
		return errors.New("message reaction account is unavailable; the action was not attempted")
	}
	if prepared.thread.encrypted {
		sender, _, err := prepared.encryptedSender("reaction")
		if err != nil {
			return err
		}
		confirmedID, err := sender.SendReaction(ctx, threadID, emoji, encryptedActionTarget(prepared.target))
		if err != nil {
			return messageActionNetworkError("encrypted reaction failed", err, a)
		}
		if confirmedID == "" {
			return errors.New("encrypted reaction returned no confirmed message ID; delivery is unconfirmed; check the conversation before retrying")
		}
		a.cache.applyEncryptedReaction(threadID, prepared.target.selfID, messageID, emoji, a.cache.currentTimestamp())
		return nil
	}

	client, err := prepared.regularClient("reaction")
	if err != nil {
		return err
	}
	if err = client.WaitUntilCanSendMessages(ctx, sendWaitTimeout); err != nil {
		return messageActionNetworkError("Messenger reaction failed", err, a)
	}
	timestamp := a.cache.currentTimestamp()
	task := &socket.SendReactionTask{
		ThreadKey:       prepared.thread.lightspeedID,
		TimestampMs:     timestamp,
		MessageID:       messageID,
		ActorID:         prepared.target.selfID,
		Reaction:        emoji,
		ReactionStyle:   nil,
		SyncGroup:       syncGroupFor(prepared.thread.threadType),
		SendAttribution: table.MESSENGER_INBOX_IN_THREAD,
	}
	tbl, err := client.ExecuteTasks(ctx, task)
	if err != nil {
		return messageActionNetworkError("Messenger reaction failed", err, a)
	}
	a.ingestRegularActionResponse(client, tbl)
	a.cache.applyRegularReaction(threadID, prepared.target.selfID, messageID, emoji, timestamp)
	return nil
}

func (a *app) unsend(ctx context.Context, threadID int64, messageID string) error {
	prepared, err := a.prepareMessageAction(threadID, messageID)
	if err != nil {
		return err
	}
	if !ownMessageActionTarget(prepared.target) {
		return errors.New("only your own messages can be unsent")
	}
	if prepared.thread.encrypted {
		sender, _, err := prepared.encryptedSender("unsend")
		if err != nil {
			return err
		}
		confirmedID, err := sender.SendRevoke(ctx, threadID, encryptedActionTarget(prepared.target))
		if err != nil {
			return messageActionNetworkError("encrypted unsend failed", err, a)
		}
		if confirmedID == "" {
			return errors.New("encrypted unsend returned no confirmed message ID; delivery is unconfirmed; check the conversation before retrying")
		}
		if a.cache.applyEncryptedRevoke(threadID, prepared.target.senderID, messageID, a.cache.currentTimestamp()) {
			a.getViewOnceStore().delete(viewOnceKey{threadID: threadID, messageID: messageID})
			if forgetter, ok := prepared.encrypted.(interface{ ForgetAttachment(int64, string) }); ok {
				forgetter.ForgetAttachment(threadID, messageID)
			}
		}
		return nil
	}

	client, err := prepared.regularClient("unsend")
	if err != nil {
		return err
	}
	if err = client.WaitUntilCanSendMessages(ctx, sendWaitTimeout); err != nil {
		return messageActionNetworkError("Messenger unsend failed", err, a)
	}
	tbl, err := client.ExecuteTasks(ctx, &socket.DeleteMessageTask{MessageId: messageID})
	if err != nil {
		return messageActionNetworkError("Messenger unsend failed", err, a)
	}
	a.ingestRegularActionResponse(client, tbl)
	a.cache.removeMessage(threadID, messageID)
	a.getViewOnceStore().delete(viewOnceKey{threadID: threadID, messageID: messageID})
	return nil
}
