package main

import (
	"context"
	"errors"
	"strconv"
	"strings"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/httpclient"
	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"google.golang.org/protobuf/proto"
)

// attachmentResigner abstracts the secure-history re-sign call so tests can fake it.
type attachmentResigner interface {
	ResignAttachmentPath(ctx context.Context, device *securehistory.Device, threadID, messageID, objectID, mediaType string, serverTS time.Time) (string, error)
}

// secureHistoryResigner adapts *securehistory.Client to attachmentResigner.
type secureHistoryResigner struct {
	client *securehistory.Client
}

func (s secureHistoryResigner) ResignAttachmentPath(ctx context.Context, device *securehistory.Device, threadID, messageID, objectID, mediaType string, serverTS time.Time) (string, error) {
	if s.client == nil {
		return "", errors.New("secure history client is unavailable")
	}
	return s.client.ResignAttachmentPath(ctx, device, threadID, messageID, objectID, mediaType, serverTS)
}

var (
	errMediaLinkExpiredNoHistory = errors.New("photo or video link expired; restore history with your PIN to load it")
	errMediaNoLongerAvailable    = errors.New("no longer available on Messenger")
	errMediaRefreshFailed        = errors.New("could not refresh the expired photo or video link; press o to retry")
)

// resignRefusalPrefix matches the error text produced by ResignAttachmentPath
// when the server explicitly refuses to re-sign an attachment.
const resignRefusalPrefix = "failed to resign Messenger attachment"

// directPathExpired reports whether the oe= expiry in the direct path is in the past.
// Malformed or missing oe is treated as not expired.
func directPathExpired(directPath string, now time.Time) bool {
	idx := strings.Index(directPath, "oe=")
	if idx < 0 {
		return false
	}
	rest := directPath[idx+3:]
	hex := rest
	if end := strings.IndexByte(rest, '&'); end >= 0 {
		hex = rest[:end]
	}
	if len(hex) != 8 {
		return false
	}
	value, err := strconv.ParseUint(hex, 16, 64)
	if err != nil {
		return false
	}
	expiry := time.Unix(int64(value), 0)
	return !now.Before(expiry)
}

// isResignableDownloadError reports whether the download error is a 403/404/410.
func isResignableDownloadError(err error) bool {
	return errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith403) ||
		errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith404) ||
		errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith410)
}

// isNetworkError reports whether the error is a context, deadline, or session
// token error that safeNetworkError already translates into a clear message.
func isNetworkError(err error) bool {
	return errors.Is(err, context.Canceled) ||
		errors.Is(err, context.DeadlineExceeded) ||
		errors.Is(err, httpclient.ErrTokenInvalidated)
}

// extractResignExceptionEnum pulls the exception enum out of a resign refusal
// error. The error format is "failed to resign Messenger attachment: <ENUM> <message>".
func extractResignExceptionEnum(err error) string {
	if err == nil {
		return ""
	}
	msg := err.Error()
	if !strings.HasPrefix(msg, resignRefusalPrefix) {
		return ""
	}
	rest := strings.TrimSpace(strings.TrimPrefix(msg, resignRefusalPrefix))
	rest = strings.TrimPrefix(rest, ":")
	rest = strings.TrimSpace(rest)
	// The enum is the first space-separated token.
	if idx := strings.IndexByte(rest, ' '); idx >= 0 {
		rest = rest[:idx]
	}
	return sanitizeMediaDebugEnum(rest)
}

// classifyResignError maps a re-sign or fetch error to the correct user-facing
// sentinel. Network/session errors are returned wrapped so safeNetworkError
// translates them; explicit refusals map to errMediaNoLongerAvailable;
// everything else maps to errMediaRefreshFailed.
func classifyResignError(err error) error {
	if err == nil {
		return nil
	}
	if isNetworkError(err) {
		return err
	}
	if strings.HasPrefix(err.Error(), resignRefusalPrefix) {
		writeEncryptedDebugLog("media", mediaDebugResignRefusedPrefix+extractResignExceptionEnum(err))
		return errMediaNoLongerAvailable
	}
	writeEncryptedDebugLog("media", "resign failed: network")
	return errMediaRefreshFailed
}

// classifyFetchError maps a history fetch error to the correct sentinel.
func classifyFetchError(err error) error {
	if err == nil {
		return nil
	}
	if isNetworkError(err) {
		return err
	}
	writeEncryptedDebugLog("media", "resign failed: network")
	return errMediaRefreshFailed
}

// debugDownloadHTTPError logs the HTTP status of a resignable download error.
func debugDownloadHTTPError(err error) {
	switch {
	case errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith403):
		writeEncryptedDebugLog("media", "download http 403")
	case errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith404):
		writeEncryptedDebugLog("media", "download http 404")
	case errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith410):
		writeEncryptedDebugLog("media", "download http 410")
	}
}

// downloadWithResign downloads an encrypted attachment, re-signing the direct path
// once if the oe= expiry has passed or the first attempt returns 403/404/410.
func (ec *encryptedClient) downloadWithResign(ctx context.Context, client *whatsmeow.Client, threadID int64, messageID string, ref *mediaRef) ([]byte, error) {
	if ref == nil || ref.integral == nil {
		return nil, errors.New("mediaRef: no transport integral available")
	}
	download := ec.downloadMedia
	if download == nil {
		download = func(ctx context.Context, ref *mediaRef, client *whatsmeow.Client) ([]byte, error) {
			return ref.Download(ctx, client)
		}
	}
	if directPathExpired(ref.integral.GetDirectPath(), time.Now()) {
		writeEncryptedDebugLog("media", "link expired")
		return ec.resignAndDownload(ctx, client, threadID, messageID, ref, download)
	}
	data, err := download(ctx, ref, client)
	if err == nil {
		return data, nil
	}
	if !isResignableDownloadError(err) {
		return nil, err
	}
	debugDownloadHTTPError(err)
	return ec.resignAndDownload(ctx, client, threadID, messageID, ref, download)
}

// resignAndDownload performs a single re-sign attempt and retries the download once.
func (ec *encryptedClient) resignAndDownload(ctx context.Context, client *whatsmeow.Client, threadID int64, messageID string, ref *mediaRef, download func(ctx context.Context, ref *mediaRef, client *whatsmeow.Client) ([]byte, error)) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	// Older refs may lack objectID/serverMediaType; fetch one archive page to recover them.
	if ref.objectID == "" || ref.serverMediaType == "" {
		recover := ec.recoverMediaRef
		if recover == nil {
			recover = ec.recoverMediaRefFromHistory
		}
		recovered, err := recover(ctx, threadID, messageID)
		if err != nil {
			return nil, err
		}
		if recovered == nil {
			writeEncryptedDebugLog("media", "ids not found in archive")
			return nil, errMediaNoLongerAvailable
		}
		ref = recovered
	}

	device, err := ec.loadResignDevice()
	if err != nil {
		return nil, err
	}
	if device == nil || device.ID == "" {
		return nil, errMediaLinkExpiredNoHistory
	}

	serverTS, ok := ec.messageServerTimestamp(threadID, messageID)
	if !ok {
		return nil, errMediaNoLongerAvailable
	}

	if ec.resigner == nil {
		return nil, errMediaRefreshFailed
	}
	path, err := ec.resigner.ResignAttachmentPath(
		ctx, device, strconv.FormatInt(threadID, 10), messageID,
		ref.objectID, ref.serverMediaType, serverTS,
	)
	if err != nil {
		return nil, classifyResignError(err)
	}
	if path == "" {
		return nil, errMediaRefreshFailed
	}
	writeEncryptedDebugLog("media", "resign ok")

	// Clone the integral so the shared proto is never mutated.
	cloned, ok := proto.Clone(ref.integral).(*waMediaTransport.WAMediaTransport_Integral)
	if !ok || cloned == nil {
		return nil, errMediaRefreshFailed
	}
	cloned.DirectPath = proto.String(path)
	refreshed := &mediaRef{
		Name:            ref.Name,
		Image:           ref.Image,
		integral:        cloned,
		mediaType:       ref.mediaType,
		advertisedSize:  ref.advertisedSize,
		width:           ref.width,
		height:          ref.height,
		objectID:        ref.objectID,
		serverMediaType: ref.serverMediaType,
	}

	// Replace the stored ref and persist the refreshed path.
	ec.storeEncryptedAttachment(threadID, messageID, refreshed)
	ec.persistRefreshedAttachment(threadID, messageID, refreshed)

	data, err := download(ctx, refreshed, client)
	if err != nil {
		if isResignableDownloadError(err) {
			debugDownloadHTTPError(err)
			writeEncryptedDebugLog("media", "download after resign failed")
			return nil, errMediaNoLongerAvailable
		}
		writeEncryptedDebugLog("media", "download after resign failed")
		return nil, err
	}
	writeEncryptedDebugLog("media", "download after resign ok")
	return data, nil
}

// loadResignDevice loads the saved history device for re-signing.
func (ec *encryptedClient) loadResignDevice() (*securehistory.Device, error) {
	if ec.userID <= 0 {
		return nil, errMediaLinkExpiredNoHistory
	}
	loader := ec.historyDeviceLoader
	if loader == nil {
		loader = loadHistoryDevice
	}
	device, err := loader(ec.userID)
	if err != nil {
		return nil, errMediaLinkExpiredNoHistory
	}
	return device, nil
}

// messageServerTimestamp returns the cached message timestamp as a time.Time.
func (ec *encryptedClient) messageServerTimestamp(threadID int64, messageID string) (time.Time, bool) {
	if ec.cache == nil {
		return time.Time{}, false
	}
	ts, ok := ec.cache.messageTimestamp(threadID, messageID)
	if !ok || ts <= 0 {
		return time.Time{}, false
	}
	return time.UnixMilli(ts), true
}

// persistRefreshedAttachment stores the refreshed media ref in the message cache.
func (ec *encryptedClient) persistRefreshedAttachment(threadID int64, messageID string, ref *mediaRef) {
	if ec.cache == nil {
		return
	}
	ec.cache.updateEncryptedAttachment(threadID, messageID, ref)
}

// recoverMediaRefFromHistory fetches one archive page around the message to recover
// the objectID and serverMediaType for older refs that lack them. It updates every
// cached media attachment on the page that lacks IDs, not only the requested one.
// It does not move the user's paging position or add messages to the cache.
func (ec *encryptedClient) recoverMediaRefFromHistory(ctx context.Context, threadID int64, messageID string) (*mediaRef, error) {
	if ec.cache == nil || ec.historyFetcher == nil {
		return nil, nil
	}
	ts, ok := ec.cache.messageTimestamp(threadID, messageID)
	if !ok || ts <= 0 {
		return nil, nil
	}
	thread, ok := ec.cache.thread(threadID)
	if !ok || !thread.encrypted {
		return nil, nil
	}
	device, err := ec.loadResignDevice()
	if err != nil {
		return nil, err
	}
	if device == nil || device.ID == "" {
		return nil, errMediaLinkExpiredNoHistory
	}
	group, known := transferEncryptedGroup(thread)
	if !known {
		return nil, nil
	}
	threadIDStr := strconv.FormatInt(threadID, 10)
	page, err := ec.historyFetcher.FetchMessages(ctx, device, threadIDStr, true, ts+1, encryptedHistoryPageSize)
	if err != nil {
		return nil, classifyFetchError(err)
	}
	if page == nil {
		return nil, nil
	}
	// Apply any new epoch derivation set before decrypting, as readHistoryPageInfo does.
	if page.Epochs != nil && len(page.Epochs.Edges) > 0 {
		device, err = device.WithEpochs(page.Epochs)
		if err != nil {
			return nil, classifyFetchError(err)
		}
	}
	messages := page.Decrypt(ctx, device, threadIDStr, ec.userID, group)
	return ec.applyRecoveredMediaRefs(ctx, thread, group, messages, threadID, messageID)
}

// applyRecoveredMediaRefs decodes decrypted archive messages and updates every
// cached media attachment that lacks objectID/serverMediaType. When only the IDs
// are missing, an unexpired stored DirectPath is preserved. Returns the mediaRef
// for the requested messageID, or nil if it was not found on the page.
func (ec *encryptedClient) applyRecoveredMediaRefs(
	ctx context.Context,
	thread threadSnapshot,
	group bool,
	messages []*securehistory.DecryptedMessage,
	threadID int64,
	messageID string,
) (*mediaRef, error) {
	if ec.cache == nil {
		return nil, nil
	}
	var requested *mediaRef
	updated := false
	for _, message := range messages {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		decodedEvents, decodeErr := decodeEncryptedHistoryEvents(message, thread, ec.userID, group)
		if decodeErr != nil {
			continue
		}
		for _, evt := range decodedEvents {
			if evt == nil {
				continue
			}
			_, media, convErr := convertEncryptedIncomingMessageWithSource(evt, "history")
			if convErr != nil || media == nil {
				continue
			}
			key := encryptedAttachmentKey{threadID: threadID, messageID: evt.Info.ID}
			merged := ec.cache.mergeRecoveredAttachment(key, media)
			if merged == nil {
				continue
			}
			updated = true
			ec.storeEncryptedAttachment(threadID, evt.Info.ID, merged)
			if evt.Info.ID == messageID {
				requested = merged
			}
		}
	}
	if updated {
		writeEncryptedDebugLog("media", "ids recovered from archive")
		ec.cache.flush()
	}
	return requested, nil
}
