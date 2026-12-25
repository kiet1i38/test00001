package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

type encryptedAttachmentSender interface {
	SetGroup(threadID int64, group bool)
	SendAttachment(ctx context.Context, threadID int64, path string, image bool) (string, error)
}

type encryptedAttachmentMediaSender interface {
	SetGroup(threadID int64, group bool)
	sendAttachmentWithMedia(ctx context.Context, threadID int64, path string, image bool) (encryptedMediaSendReceipt, error)
}

type encryptedAttachmentMediaStore interface {
	storeEncryptedAttachment(threadID int64, messageID string, ref *mediaRef)
}

type encryptedAttachmentDownloader interface {
	HasAttachment(threadID int64, messageID string) bool
	DownloadAttachment(ctx context.Context, threadID int64, messageID string) ([]byte, error)
}

type regularTransferSender func(ctx context.Context, client *messagix.Client, threadID int64, path string, image bool) (string, error)
type regularTransferLookup func(cache *messageCache, threadID int64, attachmentID string) (regularAttachment, bool)
type regularTransferDownloader func(ctx context.Context, attachment regularAttachment) ([]byte, error)

var (
	transferSendRegularMedia  regularTransferSender = sendRegularMedia
	transferRegularAttachment regularTransferLookup = func(cache *messageCache, threadID int64, attachmentID string) (regularAttachment, bool) {
		return cache.regularAttachment(threadID, attachmentID)
	}
	transferDownloadRegularAttachment regularTransferDownloader = func(ctx context.Context, attachment regularAttachment) ([]byte, error) {
		return attachment.Download(ctx)
	}
)

type transferAppState struct {
	thread        threadSnapshot
	client        *messagix.Client
	encrypted     encryptedTransport
	encryptedErr  string
	connectionErr string
}

func (a *app) transferState(threadID int64) (transferAppState, error) {
	a.mu.Lock()
	started := a.started
	state := transferAppState{
		client:        a.client,
		encrypted:     a.encrypted,
		encryptedErr:  a.encryptedErr,
		connectionErr: a.connectionErr,
	}
	a.mu.Unlock()
	if !started {
		return transferAppState{}, errors.New("native helper is not started; send a start request first")
	}
	if a.cache == nil {
		return transferAppState{}, errors.New("native helper cache is unavailable; retry start")
	}
	thread, ok := a.cache.thread(threadID)
	if !ok {
		return transferAppState{}, errors.New("unknown recipient; use an id from the conversations response")
	}
	state.thread = thread
	return state, nil
}

func transferAttachRoutingError(thread threadSnapshot) error {
	if strings.HasPrefix(thread.folder, "pending") {
		return errors.New("attachment sending is unsupported for pending conversations; accept the conversation first")
	}
	switch thread.threadType {
	case table.COMMUNITY_FOLDER, table.COMMUNITY_GROUP, table.COMMUNITY_GROUP_UNJOINED,
		table.COMMUNITY_CHANNEL_CATEGORY, table.COMMUNITY_PRIVATE_HIDDEN_JOINED_THREAD,
		table.COMMUNITY_PRIVATE_HIDDEN_UNJOINED_THREAD, table.COMMUNITY_BROADCAST_JOINED_THREAD,
		table.COMMUNITY_BROADCAST_UNJOINED_THREAD, table.COMMUNITY_GROUP_INVITED_UNJOINED,
		table.COMMUNITY_SUB_THREAD:
		return errors.New("attachment sending is unsupported for community conversations")
	default:
		return nil
	}
}

func transferEncryptedGroup(thread threadSnapshot) (group, known bool) {
	switch thread.threadType {
	case table.ENCRYPTED_OVER_WA_GROUP, table.TINCAN_GROUP_DISAPPEARING, table.GROUP_THREAD,
		table.ROOM, table.CARRIER_MESSAGING_GROUP, table.XAC_GROUP:
		return true, true
	case table.ENCRYPTED_OVER_WA_ONE_TO_ONE, table.TINCAN_ONE_TO_ONE,
		table.TINCAN_ONE_TO_ONE_DISAPPEARING, table.ONE_TO_ONE:
		return false, true
	default:
		return false, false
	}
}

func (a *app) attach(ctx context.Context, threadID int64, path string, image bool) error {
	if ctx == nil {
		return errors.New("attachment send requires a context")
	}
	state, err := a.transferState(threadID)
	if err != nil {
		return err
	}
	if err = transferAttachRoutingError(state.thread); err != nil {
		return err
	}
	if path == "" {
		return errors.New("attachment path is required")
	}
	if state.thread.encrypted {
		return a.attachEncrypted(ctx, state, path, image)
	}
	return a.attachRegular(ctx, state, path, image)
}

func (a *app) attachEncrypted(ctx context.Context, state transferAppState, path string, image bool) error {
	thread := state.thread
	group, known := transferEncryptedGroup(thread)
	if !known || thread.id <= 0 {
		return errors.New("encrypted conversation type is unsupported for attachments; the attachment was not sent")
	}
	if state.encrypted == nil {
		encryptedErr := state.encryptedErr
		if encryptedErr == "" {
			encryptedErr = "encrypted transport is unavailable; the attachment was not sent"
		}
		return errors.New(encryptedErr)
	}

	var messageID string
	var media *mediaRef
	var err error
	if sender, ok := state.encrypted.(encryptedAttachmentMediaSender); ok {
		sender.SetGroup(thread.id, group)
		var receipt encryptedMediaSendReceipt
		receipt, err = sender.sendAttachmentWithMedia(ctx, thread.id, path, image)
		messageID, media = receipt.messageID, receipt.media
	} else if sender, ok := state.encrypted.(encryptedAttachmentSender); ok {
		sender.SetGroup(thread.id, group)
		messageID, err = sender.SendAttachment(ctx, thread.id, path, image)
	} else {
		return errors.New("encrypted transport does not support attachment sending; the attachment was not sent")
	}
	if err != nil {
		return errors.New(a.safeNetworkError(err, "encrypted attachment send failed and delivery is unconfirmed; check the conversation before retrying"))
	}
	if err = a.cacheOutgoingAttachment(thread.id, messageID, path, image); err != nil {
		return err
	}
	if media != nil {
		a.cache.updateEncryptedAttachment(thread.id, messageID, media)
		if store, ok := state.encrypted.(encryptedAttachmentMediaStore); ok {
			store.storeEncryptedAttachment(thread.id, messageID, media)
		}
	}
	return nil
}

func (a *app) attachRegular(ctx context.Context, state transferAppState, path string, image bool) error {
	thread := state.thread
	if state.connectionErr != "" {
		return errors.New(state.connectionErr)
	}
	if state.client == nil {
		return errors.New("Messenger transport is unavailable; the attachment was not sent")
	}
	if thread.id <= 0 || thread.lightspeedID <= 0 {
		return errors.New("conversation has no valid Messenger recipient; the attachment was not sent")
	}
	if err := validateRegularTransferUpload(path, image); err != nil {
		return err
	}

	messageID, err := transferSendRegularMedia(ctx, state.client, thread.lightspeedID, path, image)
	if err != nil {
		return errors.New(a.safeNetworkError(err, "Messenger attachment send failed and delivery is unconfirmed; check the conversation before retrying"))
	}
	return a.cacheOutgoingAttachment(thread.id, messageID, path, image)
}

func (a *app) cacheOutgoingAttachment(threadID int64, messageID, path string, image bool) error {
	messageID = strings.TrimSpace(messageID)
	if messageID == "" {
		return errors.New("Messenger did not confirm the attachment message ID; delivery is unconfirmed, so check the conversation before retrying")
	}
	a.cache.addOutgoing(threadID, messageID, "", outgoingAttachmentDescription(path, image), a.cache.currentTimestamp(), false)
	return nil
}

func outgoingAttachmentDescription(path string, image bool) string {
	name := regularSafeFilename(filepath.Base(path))
	if name == "" {
		name = "attachment"
	}
	description := "Shared a file: " + name
	if image {
		description = "Shared an image: " + name
	}
	_, info, _, err := readMediaFile(path, image)
	if err != nil {
		return description
	}
	switch info.kind {
	case mediaKindGIF:
		description = "Shared a GIF: " + name
	case mediaKindVideo:
		description = "Shared a video: " + name
	}
	return description
}

func validateRegularTransferUpload(path string, image bool) error {
	file, err := os.Open(path)
	if err != nil {
		return errors.New("could not open attachment; check the file path and permissions")
	}
	defer file.Close()

	info, err := file.Stat()
	if err != nil {
		return errors.New("could not inspect attachment; check the file and permissions")
	}
	if !info.Mode().IsRegular() {
		return errors.New("attachment must be a regular file")
	}
	if info.Size() < 0 {
		return errors.New("could not determine attachment size")
	}
	if info.Size() > regularMaxFileSize {
		return fmt.Errorf("attachment is too large; maximum size is 16 MiB (%d bytes)", regularMaxFileSize)
	}
	data, err := io.ReadAll(io.LimitReader(file, regularMaxFileSize+1))
	if err != nil {
		return errors.New("could not read attachment; check the file and permissions")
	}
	if int64(len(data)) > regularMaxFileSize {
		return fmt.Errorf("attachment is too large; maximum size is 16 MiB (%d bytes)", regularMaxFileSize)
	}
	if len(data) == 0 {
		return errors.New("attachment is empty")
	}
	if regularSafeFilename(filepath.Base(path)) == "" {
		return errors.New("attachment filename is unsafe")
	}
	if image {
		if _, err = regularImageMIME(data); err != nil {
			return errors.New("attachment image must be a valid JPEG or PNG")
		}
	}
	return nil
}

func (a *app) download(ctx context.Context, threadID int64, attachmentID, path string) error {
	if ctx == nil {
		return errors.New("attachment download requires a context")
	}
	state, err := a.transferState(threadID)
	if err != nil {
		return err
	}
	if strings.TrimSpace(attachmentID) == "" {
		return errors.New("attachment id is required")
	}
	if path == "" {
		return errors.New("download path is required")
	}

	var data []byte
	if state.thread.encrypted {
		data, err = a.downloadEncrypted(ctx, state, attachmentID)
	} else {
		data, err = a.downloadRegular(ctx, state, attachmentID)
	}
	if err != nil {
		return err
	}
	if err = ctx.Err(); err != nil {
		return errors.New(a.safeNetworkError(err, "attachment download was canceled; no file was saved"))
	}
	return writeNewTransferFile(path, data)
}

func (a *app) downloadEncrypted(ctx context.Context, state transferAppState, attachmentID string) ([]byte, error) {
	thread := state.thread
	if thread.id <= 0 {
		return nil, errors.New("encrypted conversation has an invalid recipient; no file was saved")
	}
	if state.encrypted == nil {
		encryptedErr := state.encryptedErr
		if encryptedErr == "" {
			encryptedErr = "encrypted transport is unavailable; the attachment was not downloaded"
		}
		return nil, errors.New(encryptedErr)
	}
	downloader, ok := state.encrypted.(encryptedAttachmentDownloader)
	if !ok {
		return nil, errors.New("encrypted transport does not support attachment downloads; no file was saved")
	}
	if !downloader.HasAttachment(thread.id, attachmentID) {
		return nil, errors.New("unknown attachment for this conversation; no file was saved")
	}
	data, err := downloader.DownloadAttachment(ctx, thread.id, attachmentID)
	if err != nil {
		// Preserve clear user-facing sentinel messages from the re-sign flow.
		for _, known := range []error{errMediaLinkExpiredNoHistory, errMediaNoLongerAvailable, errMediaRefreshFailed} {
			if errors.Is(err, known) {
				return nil, known
			}
		}
		return nil, errors.New(a.safeNetworkError(err, "encrypted attachment download failed; check the connection and retry"))
	}
	return data, nil
}

func (a *app) downloadRegular(ctx context.Context, state transferAppState, attachmentID string) ([]byte, error) {
	if state.connectionErr != "" {
		return nil, errors.New(state.connectionErr)
	}
	thread := state.thread
	attachment, ok := transferRegularAttachment(a.cache, thread.id, attachmentID)
	if !ok || attachment.ThreadID != thread.id {
		return nil, errors.New("unknown attachment for this conversation; no file was saved")
	}
	data, err := transferDownloadRegularAttachment(ctx, attachment)
	if err != nil {
		return nil, errors.New(a.safeNetworkError(err, "Messenger attachment download failed; check the connection and retry"))
	}
	return data, nil
}

type transferOutputFile interface {
	Chmod(os.FileMode) error
	Write([]byte) (int, error)
	Close() error
}

func writeNewTransferFile(path string, data []byte) error {
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		if errors.Is(err, os.ErrExist) {
			return errors.New("download destination already exists; choose a new file path")
		}
		return errors.New("could not create download destination; check the path and permissions")
	}
	return finishNewTransferFile(path, file, data)
}

func finishNewTransferFile(path string, file transferOutputFile, data []byte) error {
	keep := false
	defer func() {
		if !keep {
			_ = file.Close()
			_ = os.Remove(path)
		}
	}()

	if err := restrictFile(path, file); err != nil {
		return errors.New("could not secure download destination; check the path and permissions")
	}
	for written := 0; written < len(data); {
		n, err := file.Write(data[written:])
		if err != nil {
			return errors.New("could not write downloaded attachment; check available disk space and permissions")
		}
		if n <= 0 {
			return errors.New("could not write downloaded attachment; check available disk space and permissions")
		}
		written += n
	}
	if err := file.Close(); err != nil {
		return errors.New("could not finish downloaded attachment; check available disk space and permissions")
	}
	keep = true
	return nil
}
