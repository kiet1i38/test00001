package main

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"time"
	"unicode"

	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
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

func (ec *encryptedClient) SendReply(ctx context.Context, threadID int64, text string, target encryptedMessageTarget) (string, error) {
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
	return ec.sendEncryptedAction(ctx, threadJID, newEncryptedTextMessage(text), metadata, "reply")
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
