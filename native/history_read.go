package main

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupMessage"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

const encryptedHistoryPageSize = 50

type encryptedHistoryFetcher interface {
	FetchMessages(ctx context.Context, device *securehistory.Device, threadID string, before bool, timestampMS int64, count int) (*securehistory.MessageRange, error)
}

type encryptedHistoryDeviceSaver func(userID int64, device *securehistory.Device) error

func (a *app) readHistory(ctx context.Context, thread threadSnapshot) error {
	if ctx == nil {
		return errors.New("read encrypted history with nil context")
	}
	current, userID, ok := a.encryptedHistoryThread(thread)
	if !ok {
		return nil
	}
	if userID <= 0 {
		return errors.New("encrypted history account is unavailable")
	}

	device, err := loadHistoryDevice(userID)
	if err != nil {
		return fmt.Errorf("load encrypted history device: %w", err)
	}
	if device == nil || device.ID == "" {
		return nil
	}

	a.mu.Lock()
	started := a.started
	client := a.client
	transport := a.encrypted
	a.mu.Unlock()
	if !started || client == nil {
		return errors.New("native helper is not started; encrypted history cannot be loaded")
	}
	encrypted, ok := transport.(*encryptedClient)
	if !ok || encrypted == nil {
		return errors.New("encrypted transport does not support history loading")
	}

	return a.readHistoryPage(
		ctx,
		current,
		client.GetSecureHistoryClient(),
		encrypted,
		device,
		time.Now().Add(time.Minute).UnixMilli(),
		saveHistoryDevice,
	)
}

func (a *app) encryptedHistoryThread(snapshot threadSnapshot) (threadSnapshot, int64, bool) {
	if a == nil || a.cache == nil || snapshot.id <= 0 || !snapshot.encrypted {
		return threadSnapshot{}, 0, false
	}
	a.cache.mu.RLock()
	defer a.cache.mu.RUnlock()
	thread := a.cache.threads[snapshot.id]
	if thread == nil || !thread.encrypted {
		return threadSnapshot{}, 0, false
	}
	current := threadSnapshot{
		id:           thread.id,
		lightspeedID: thread.lightspeedID,
		folder:       thread.folder,
		threadType:   thread.threadType,
		encrypted:    thread.encrypted,
	}
	if _, known := transferEncryptedGroup(current); !known {
		return threadSnapshot{}, 0, false
	}
	return current, a.cache.selfID, true
}

func (a *app) readHistoryPage(
	ctx context.Context,
	snapshot threadSnapshot,
	fetcher encryptedHistoryFetcher,
	encrypted *encryptedClient,
	device *securehistory.Device,
	timestampMS int64,
	saveDevice encryptedHistoryDeviceSaver,
) error {
	if ctx == nil {
		return errors.New("read encrypted history page with nil context")
	}
	thread, userID, ok := a.encryptedHistoryThread(snapshot)
	if !ok || device == nil || device.ID == "" {
		return nil
	}
	if userID <= 0 {
		return errors.New("encrypted history account is unavailable")
	}
	if fetcher == nil {
		return errors.New("encrypted history client is unavailable")
	}
	if encrypted == nil {
		return errors.New("encrypted transport does not support history loading")
	}
	if err := ctx.Err(); err != nil {
		return err
	}

	group, _ := transferEncryptedGroup(thread)
	threadID := strconv.FormatInt(thread.id, 10)
	page, err := fetcher.FetchMessages(ctx, device, threadID, true, timestampMS, encryptedHistoryPageSize)
	if errors.Is(err, securehistory.ErrArchiveThreadNotFound) {
		return nil
	} else if err != nil {
		return fmt.Errorf("fetch encrypted history: %w", err)
	}
	if page == nil {
		return errors.New("encrypted history fetch returned no page")
	}

	if page.Epochs != nil && len(page.Epochs.Edges) > 0 {
		device, err = device.WithEpochs(page.Epochs)
		if err != nil {
			return fmt.Errorf("derive encrypted history epochs: %w", err)
		}
		if saveDevice == nil {
			return errors.New("encrypted history device saver is unavailable")
		}
		if err = saveDevice(userID, device); err != nil {
			return fmt.Errorf("save encrypted history epochs: %w", err)
		}
	}
	if err = ctx.Err(); err != nil {
		return err
	}

	messages := page.Decrypt(ctx, device, threadID, userID, group)
	slices.SortFunc(messages, compareEncryptedHistoryMessages)
	if len(messages) > encryptedHistoryPageSize {
		messages = messages[len(messages)-encryptedHistoryPageSize:]
	}
	for _, message := range messages {
		if err = ctx.Err(); err != nil {
			return err
		}
		decodedEvents, decodeErr := decodeEncryptedHistoryEvents(message, thread, userID, group)
		if decodeErr != nil {
			continue
		}
		for _, evt := range decodedEvents {
			if evt == nil {
				continue
			}
			if err = a.dispatchEncryptedHistoryEvent(encrypted, evt); err != nil {
				return fmt.Errorf("cache encrypted history message: %w", err)
			}
		}
	}
	return nil
}

func compareEncryptedHistoryMessages(a, b *securehistory.DecryptedMessage) int {
	if a == nil {
		if b == nil {
			return 0
		}
		return -1
	}
	if b == nil {
		return 1
	}
	if a.Message == nil {
		if b.Message == nil {
			return cmp.Compare(a.ID, b.ID)
		}
		return -1
	}
	if b.Message == nil {
		return 1
	}
	return cmp.Or(
		cmp.Compare(a.Message.TimestampMS, b.Message.TimestampMS),
		cmp.Compare(a.ID, b.ID),
	)
}

func decodeEncryptedHistoryMessageAndSupplementals(
	message *securehistory.DecryptedMessage,
	thread threadSnapshot,
	userID int64,
	group bool,
) (*events.FBMessage, []*events.FBMessage, error) {
	if message == nil || message.Message == nil {
		return nil, nil, errors.New("missing decrypted encrypted history message")
	}
	decoded, err := decodeEncryptedHistoryBackup(message.Message, thread, userID, group)
	if err != nil || decoded == nil {
		return nil, nil, err
	}
	keys := make([]string, 0, len(message.Supplementals))
	for key := range message.Supplementals {
		keys = append(keys, key)
	}
	slices.Sort(keys)
	supplementals := make([]*events.FBMessage, 0, len(keys))
	for _, key := range keys {
		supplemental := message.Supplementals[key]
		if supplemental == nil {
			continue
		}
		supplementalEvent, supplementalErr := decodeEncryptedHistoryBackup(supplemental, thread, userID, group)
		if supplementalErr != nil || supplementalEvent == nil {
			continue
		}
		supplementals = append(supplementals, supplementalEvent)
	}
	return decoded, supplementals, nil
}

func decodeEncryptedHistoryEvents(
	message *securehistory.DecryptedMessage,
	thread threadSnapshot,
	userID int64,
	group bool,
) ([]*events.FBMessage, error) {
	decoded, supplementals, err := decodeEncryptedHistoryMessageAndSupplementals(message, thread, userID, group)
	if err != nil || decoded == nil {
		return nil, err
	}
	return append([]*events.FBMessage{decoded}, supplementals...), nil
}

func decodeEncryptedHistoryMessage(
	message *securehistory.DecryptedMessage,
	thread threadSnapshot,
	userID int64,
	group bool,
) (*events.FBMessage, error) {
	decoded, supplementals, err := decodeEncryptedHistoryMessageAndSupplementals(message, thread, userID, group)
	if err != nil || decoded == nil {
		return nil, err
	}
	for _, supplementalEvent := range supplementals {
		consumer := supplementalEvent.GetConsumerApplication()
		if consumer == nil {
			continue
		}
		revoke := consumer.GetPayload().GetApplicationData().GetRevoke()
		if revoke == nil || supplementalEvent.Info.Sender.User != decoded.Info.Sender.User {
			continue
		}
		target, targetErr := encryptedActionTargetID(decoded.Info.Chat, revoke.GetKey())
		if targetErr == nil && target == decoded.Info.ID {
			return nil, nil
		}
	}
	return decoded, nil
}

func decodeEncryptedHistoryBackup(
	decrypted *securehistory.DecryptedProtobuf,
	thread threadSnapshot,
	userID int64,
	group bool,
) (*events.FBMessage, error) {
	if decrypted == nil || decrypted.Message == nil {
		return nil, errors.New("missing decrypted history protobuf")
	}
	if thread.id <= 0 || userID <= 0 || decrypted.TimestampMS < 0 {
		return nil, errors.New("invalid encrypted history metadata")
	}

	backup := decrypted.Message
	var decoded events.FBMessage
	switch payload := backup.GetPayload().(type) {
	case *waArmadilloBackupMessage.BackupMessage_EncryptedTransportMessage:
		var application waMsgApplication.MessageApplication
		if err := proto.Unmarshal(payload.EncryptedTransportMessage, &application); err != nil {
			return nil, fmt.Errorf("invalid archived Messenger application: %w", err)
		}
		var err error
		decoded, err = whatsmeow.DecodeFBApplication(&application)
		if err != nil {
			return nil, err
		}
	case *waArmadilloBackupMessage.BackupMessage_EncryptedTransportEvent,
		*waArmadilloBackupMessage.BackupMessage_EncryptedTransportLocallyTransformedMessage,
		*waArmadilloBackupMessage.BackupMessage_MiTransportAdminMessage:
		return nil, nil
	default:
		return nil, errors.New("missing Messenger archive message payload")
	}

	metadata := backup.GetMetadata()
	if metadata == nil || metadata.GetMessageID() == "" || metadata.GetSenderID() == "" {
		return nil, errors.New("missing Messenger archive message metadata")
	}
	senderID, err := encryptedNumericID(metadata.GetSenderID(), "sender")
	if err != nil {
		return nil, err
	}
	chat := waTypes.JID{User: strconv.FormatInt(thread.id, 10), Server: waTypes.MessengerServer}
	if group {
		chat.Server = waTypes.GroupServer
	}
	decoded.Info = waTypes.MessageInfo{
		MessageSource: waTypes.MessageSource{
			Chat:     chat,
			Sender:   waTypes.NewJID(metadata.GetSenderID(), waTypes.MessengerServer),
			IsFromMe: senderID == userID,
			IsGroup:  group,
		},
		ID:        metadata.GetMessageID(),
		Timestamp: time.UnixMilli(decrypted.TimestampMS),
	}
	return &decoded, nil
}

func (a *app) dispatchEncryptedHistoryEvent(encrypted *encryptedClient, evt *events.FBMessage) error {
	if encrypted == nil {
		return errors.New("encrypted transport does not support history loading")
	}
	done, err := encrypted.beginEvent()
	if err != nil {
		return err
	}
	defer done()

	var pending *encryptedIncomingMessage
	var ref *mediaRef
	// Decode separately from the live callback so history cannot overwrite live
	// messages or recreate unknown threads; supported media is transferred below.
	decoder := &encryptedClient{suppressDebugLog: true, onEvent: func(converted encryptedIncomingMessage, media *mediaRef) {
		pending = &converted
		ref = media
	}}
	decoder.handleEvent(evt)
	if pending == nil {
		debugEncryptedConversionDrop(encryptedIncomingEventKind(evt))
		return nil
	}
	if a == nil || a.cache == nil {
		return nil
	}
	key := encryptedAttachmentKey{threadID: pending.threadID, messageID: pending.messageID}
	switch pending.kind {
	case encryptedIncomingText:
		if !a.cache.putEncryptedHistoryMessageWithReply(
			pending.threadID,
			pending.senderID,
			pending.messageID,
			pending.text,
			pending.timestampMS,
			pending.replyTo,
			ref,
		) {
			return nil
		}
		if ref != nil {
			encrypted.storeEncryptedAttachment(key.threadID, key.messageID, ref)
		}
	case encryptedIncomingReaction:
		if !a.cache.applyEncryptedReaction(
			pending.threadID,
			pending.senderID,
			pending.actionTargetID,
			pending.actionEmoji,
			pending.actionTimestampMS,
		) {
			return nil
		}
	case encryptedIncomingRevoke:
		if !a.cache.applyEncryptedRevoke(
			pending.threadID,
			pending.senderID,
			pending.actionTargetID,
			pending.actionTimestampMS,
		) {
			return nil
		}
		encrypted.ForgetAttachment(pending.threadID, pending.actionTargetID)
	}
	encrypted.rememberEncryptedThread(evt.Info.Chat)
	return nil
}

func (c *messageCache) putEncryptedHistoryMessage(threadID, senderID int64, id, text string, timestamp int64, media ...*mediaRef) bool {
	return c.putEncryptedHistoryMessageWithReply(threadID, senderID, id, text, timestamp, "", media...)
}

func (c *messageCache) putEncryptedHistoryMessageWithReply(threadID, senderID int64, id, text string, timestamp int64, replyTo string, media ...*mediaRef) bool {
	if c == nil || threadID <= 0 || senderID <= 0 || id == "" || text == "" {
		return false
	}
	var attachment cachedEncryptedAttachment
	hasAttachment := false
	if len(media) > 0 {
		attachment, hasAttachment = makeCachedEncryptedAttachment(media[0])
	}
	c.mu.Lock()
	thread := c.threads[threadID]
	if thread == nil || !thread.encrypted || c.messagesByThread[threadID][id] != nil {
		c.mu.Unlock()
		return false
	}
	if timestamp <= 0 {
		timestamp = c.now().UnixMilli()
	}
	fromMe := c.selfID != 0 && senderID == c.selfID
	c.putMessageLocked(threadID, id, "", senderID, text, timestamp, timestamp, 0, fromMe, false, false, false)
	if stored := c.messagesByThread[threadID][id]; stored != nil && replyTo != "" {
		stored.replyTo = replyTo
	}
	if hasAttachment {
		c.putEncryptedAttachmentLocked(threadID, id, attachment)
	}
	if timestamp > thread.activity {
		thread.activity = timestamp
		thread.snippet = text
		thread.snippetSender = senderID
	}
	c.boundThreadsLocked()
	c.mu.Unlock()
	c.flush()
	return true
}
