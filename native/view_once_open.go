package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

var (
	errViewOnceDownloadFailed    = errors.New("Could not download the photo. No notice was sent; try again.")
	errViewOnceNoticeFailed      = errors.New("Could not tell the sender, so the photo was not opened.")
	errViewOnceNoticeUnconfirmed = errors.New("The sender may have been told; delivery is unconfirmed, so the photo counts as opened.")
	errViewOnceResponseTooLarge  = errors.New("The photo is too large to return safely.")
	errViewOnceTransportMissing  = errors.New("Encrypted transport does not support view-once photos.")
)

type viewOnceOpenResult struct {
	image       string
	mime        string
	replaysLeft int
}

type encryptedViewOnceTransport interface {
	DownloadViewOnce(ctx context.Context, ref *mediaRef) ([]byte, error)
	SendViewOncePlayed(ctx context.Context, threadID int64, target encryptedMessageTarget) (string, error)
}

func (a *app) getViewOnceStore() *viewOnceStore {
	if a == nil {
		return nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.viewOnce == nil {
		a.viewOnce = newViewOnceStore()
	}
	return a.viewOnce
}

func (a *app) decorateViewOnceMessages(threadID int64, items []message) []message {
	store := a.getViewOnceStore()
	if store == nil {
		return items
	}
	for i := range items {
		if items[i].Unsent || items[i].FromMe || items[i].ViewOnce == "opened" {
			continue
		}
		switch viewOnceLabelKindForText(items[i].Text) {
		case viewOnceLabelPhoto, viewOnceLabelReplay, viewOnceLabelVideo, viewOnceLabelReplayVideo:
			if store.has(viewOnceKey{threadID: threadID, messageID: items[i].ID}) {
				items[i].ViewOnce = "available"
			}
		}
	}
	return items
}

// pruneViewOnceRefs removes refs whose message or thread disappeared, was
// revoked, or was replaced by a non-photo label. It runs after cache ingest,
// outside both the cache and store locks.
func (a *app) pruneViewOnceRefs() {
	if a == nil {
		return
	}
	store := a.getViewOnceStore()
	if store == nil {
		return
	}
	if a.cache == nil {
		store.clear()
		return
	}
	for _, item := range store.snapshot() {
		state := a.cache.viewOnceState(item.key.threadID, item.key.messageID)
		valid := state.exists && state.encrypted && !state.unsent && !state.fromMe &&
			state.senderID == item.senderID
		switch state.kind {
		case viewOnceLabelPhoto:
			valid = valid && !item.replay && !item.video
		case viewOnceLabelReplay:
			valid = valid && item.replay && !item.video
		case viewOnceLabelVideo:
			valid = valid && !item.replay && item.video
		case viewOnceLabelReplayVideo:
			valid = valid && item.replay && item.video
		default:
			valid = false
		}
		if !valid {
			store.delete(item.key)
		}
	}
}

func (c *messageCache) isSelfSender(senderID int64) bool {
	if c == nil || senderID <= 0 {
		return false
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.selfID != 0 && c.selfID == senderID
}

func viewOnceThreadChat(thread threadSnapshot) (waTypes.JID, bool, error) {
	if thread.id <= 0 || !thread.encrypted {
		return waTypes.JID{}, false, errViewOnceUnavailable
	}
	group, known := transferEncryptedGroup(thread)
	if !known {
		return waTypes.JID{}, false, errViewOnceUnavailable
	}
	chat, err := encryptedDirectJID(thread.id)
	if err != nil {
		return waTypes.JID{}, false, err
	}
	if group {
		chat.Server = waTypes.GroupServer
	}
	return chat, group, nil
}

// handleViewOnceNotification applies a PLAYED notification from our own
// account to an incoming photo, or from another participant to our own sent
// photo or video. Every direction validates its own target and sender rules.
func (a *app) handleViewOnceNotification(converted encryptedIncomingMessage) {
	if a == nil || a.cache == nil || converted.kind != encryptedIncomingRavenNotif {
		return
	}
	state := a.cache.viewOnceState(converted.threadID, converted.actionTargetID)
	if !a.cache.isSelfSender(converted.senderID) {
		a.handleViewOnceSentNotification(converted, state)
		return
	}
	if !state.exists || !state.encrypted || state.unsent || state.fromMe {
		return
	}
	replay := false
	video := false
	switch state.kind {
	case viewOnceLabelPhoto:
	case viewOnceLabelReplay:
		replay = true
	case viewOnceLabelVideo:
		video = true
	case viewOnceLabelReplayVideo:
		replay = true
		video = true
	case viewOnceLabelPhotoOpened, viewOnceLabelReplayOpened,
		viewOnceLabelVideoOpened, viewOnceLabelReplayVideoOpened:
		a.getViewOnceStore().delete(viewOnceKey{threadID: converted.threadID, messageID: converted.actionTargetID})
		return
	default:
		return
	}
	thread, ok := a.cache.thread(converted.threadID)
	if !ok {
		return
	}
	chat, _, err := viewOnceThreadChat(thread)
	if err != nil {
		return
	}
	target := encryptedMessageTarget{messageID: converted.actionTargetID, senderID: state.senderID}
	if !viewOnceNotificationMatchesTarget(chat, converted.actionKey, target) {
		return
	}
	a.cache.markViewOnceOpenedForMedia(converted.threadID, converted.actionTargetID, state.senderID, replay, video)
	a.getViewOnceStore().delete(viewOnceKey{threadID: converted.threadID, messageID: converted.actionTargetID})
}

func viewOncePhotoMIME(data []byte) (string, bool) {
	switch {
	case len(data) >= 3 && data[0] == 0xff && data[1] == 0xd8 && data[2] == 0xff:
		return "image/jpeg", true
	case len(data) >= 8 && string(data[:8]) == pngHeader:
		return "image/png", true
	case len(data) >= 12 && string(data[:4]) == "RIFF" && string(data[8:12]) == "WEBP":
		return "image/webp", true
	default:
		return "", false
	}
}

func viewOnceVideoMIME(data []byte) (string, bool) {
	switch {
	case len(data) >= 12 && string(data[4:8]) == "ftyp":
		return "video/mp4", true
	case len(data) >= 4 && data[0] == 0x1a && data[1] == 0x45 && data[2] == 0xdf && data[3] == 0xa3:
		return "video/webm", true
	default:
		return "", false
	}
}

func viewOnceMediaMIME(data []byte, video bool) (string, bool) {
	if video {
		return viewOnceVideoMIME(data)
	}
	return viewOncePhotoMIME(data)
}

func clearViewOnceBytes(data []byte) {
	clear(data)
}

// viewOnceResponseFits computes the exact JSON size without making a base64
// copy before the notice has been confirmed. The one-byte placeholder is
// replaced by base64, whose alphabet needs no JSON escaping.
func viewOnceResponseFits(dataLen int, mime string, replaysLeft int) bool {
	if dataLen <= 0 {
		return false
	}
	encoded, err := json.Marshal(response{Image: "x", Mime: mime, ReplaysLeft: &replaysLeft})
	if err != nil {
		return false
	}
	return len(encoded)+base64.StdEncoding.EncodedLen(dataLen)-1 <= maxResponseBytes
}

func viewOnceNoticeWasUnconfirmed(err error) bool {
	if err == nil {
		return true
	}
	if errors.Is(err, errViewOnceNoticeUnconfirmed) || errors.Is(err, errSendUnconfirmed) ||
		errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) ||
		errors.Is(err, whatsmeow.ErrMessageTimedOut) || isNetworkError(err) {
		return true
	}
	var networkError net.Error
	return errors.As(err, &networkError)
}

func (a *app) openViewOnce(ctx context.Context, threadID int64, messageID string) (viewOnceOpenResult, error) {
	if a == nil || a.cache == nil {
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}
	defer a.cache.bumpVersion()
	if ctx == nil {
		return viewOnceOpenResult{}, errors.New("open view-once photo with nil context")
	}
	prepared, err := a.prepareMessageAction(threadID, messageID)
	if err != nil {
		return viewOnceOpenResult{}, err
	}
	state := a.cache.viewOnceState(threadID, messageID)
	store := a.getViewOnceStore()
	key := viewOnceKey{threadID: threadID, messageID: messageID}
	if state.exists && (state.kind == viewOnceLabelPhotoOpened || state.kind == viewOnceLabelReplayOpened ||
		state.kind == viewOnceLabelVideoOpened || state.kind == viewOnceLabelReplayVideoOpened) {
		store.delete(key)
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceAlreadyOpened
	}
	replay := state.kind == viewOnceLabelReplay || state.kind == viewOnceLabelReplayVideo
	video := state.kind == viewOnceLabelVideo || state.kind == viewOnceLabelReplayVideo
	if !state.exists || !state.encrypted || state.unsent || state.fromMe ||
		(state.kind != viewOnceLabelPhoto && state.kind != viewOnceLabelReplay &&
			state.kind != viewOnceLabelVideo && state.kind != viewOnceLabelReplayVideo) {
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}
	_, group, err := viewOnceThreadChat(prepared.thread)
	if err != nil {
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}
	claim, err := store.claim(key)
	if err != nil {
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, err
	}
	defer claim.release()
	if !claim.matchesMedia(state.senderID, replay, video) {
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}
	transport, ok := prepared.encrypted.(encryptedViewOnceTransport)
	if !ok || transport == nil {
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceTransportMissing
	}
	if setter, ok := prepared.encrypted.(interface{ SetGroup(int64, bool) }); ok {
		setter.SetGroup(threadID, group)
	} else if group {
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}

	data, err := transport.DownloadViewOnce(ctx, claim.ref)
	if err != nil {
		clearViewOnceBytes(data)
		writeViewOnceOpenDebugLog("download_failed")
		return viewOnceOpenResult{}, errViewOnceDownloadFailed
	}
	if len(data) > maxMediaSize {
		clearViewOnceBytes(data)
		writeViewOnceOpenDebugLog("download_failed")
		return viewOnceOpenResult{}, errViewOnceDownloadFailed
	}
	mime, validMedia := viewOnceMediaMIME(data, video)
	if !validMedia {
		clearViewOnceBytes(data)
		writeViewOnceOpenDebugLog("download_failed")
		return viewOnceOpenResult{}, errViewOnceDownloadFailed
	}
	if !claim.valid() {
		clearViewOnceBytes(data)
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}
	remaining := claim.remaining()
	if remaining <= 0 || !viewOnceResponseFits(len(data), mime, remaining-1) {
		clearViewOnceBytes(data)
		writeViewOnceOpenDebugLog("download_failed")
		return viewOnceOpenResult{}, errViewOnceResponseTooLarge
	}

	confirmedID, noticeErr := transport.SendViewOncePlayed(ctx, threadID, encryptedMessageTarget{
		messageID: messageID, senderID: state.senderID,
	})
	if noticeErr != nil || confirmedID == "" {
		clearViewOnceBytes(data)
		if viewOnceNoticeWasUnconfirmed(noticeErr) {
			_, _, _ = claim.complete(func() bool {
				return a.cache.markViewOnceOpenedForMedia(threadID, messageID, state.senderID, replay, video)
			})
			writeViewOnceOpenDebugLog("notice_unconfirmed")
			return viewOnceOpenResult{}, errViewOnceNoticeUnconfirmed
		}
		writeViewOnceOpenDebugLog("notice_failed")
		return viewOnceOpenResult{}, errViewOnceNoticeFailed
	}
	if !claim.valid() {
		clearViewOnceBytes(data)
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}
	replaysLeft, _, ok := claim.complete(func() bool {
		return a.cache.markViewOnceOpenedForMedia(threadID, messageID, state.senderID, replay, video)
	})
	if !ok {
		clearViewOnceBytes(data)
		writeViewOnceOpenDebugLog("unavailable")
		return viewOnceOpenResult{}, errViewOnceUnavailable
	}
	encoded := base64.StdEncoding.EncodeToString(data)
	clearViewOnceBytes(data)
	writeViewOnceOpenDebugLog("opened")
	return viewOnceOpenResult{image: encoded, mime: mime, replaysLeft: replaysLeft}, nil
}

// DownloadViewOnce uses the ordinary encrypted media verifier directly. It
// deliberately does not use DownloadAttachment or downloadWithResign.
func (ec *encryptedClient) DownloadViewOnce(ctx context.Context, ref *mediaRef) ([]byte, error) {
	if ec == nil {
		return nil, errors.New("download view-once photo on nil encrypted client")
	}
	if ctx == nil {
		return nil, errors.New("download view-once photo with nil context")
	}
	if !validViewOnceMediaRef(ref) {
		return nil, errors.New("invalid view-once photo reference")
	}
	opCtx, client, done, err := ec.beginOperation(ctx)
	if err != nil {
		return nil, err
	}
	defer done()
	if err = encryptedConnectionReady(client); err != nil {
		return nil, err
	}
	return ref.Download(opCtx, client)
}

func makeEncryptedViewOncePlayedMessage(
	chat waTypes.JID,
	target encryptedMessageTarget,
	actionTimestamp int64,
) (*waArmadilloApplication.Armadillo, error) {
	if err := validateEncryptedMessageTarget(target); err != nil {
		return nil, err
	}
	if target.fromMe {
		return nil, errors.New("view-once played notice target must be incoming")
	}
	key := &waCommon.MessageKey{ID: proto.String(target.messageID)}
	if chat.Server == waTypes.GroupServer {
		var err error
		key, err = makeEncryptedMessageKey(chat, target)
		if err != nil {
			return nil, err
		}
	}
	return &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_{
						RavenActionNotifMessage: &waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage{
							Key: key, ActionTimestamp: proto.Int64(actionTimestamp),
							ActionType: waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_PLAYED.Enum(),
						},
					},
				},
			},
		},
	}, nil
}

func viewOnceDefiniteSendError(err error) bool {
	return errors.Is(err, whatsmeow.ErrClientIsNil) || errors.Is(err, whatsmeow.ErrNotLoggedIn) ||
		errors.Is(err, whatsmeow.ErrRecipientADJID) || errors.Is(err, whatsmeow.ErrUnknownServer) ||
		errors.Is(err, whatsmeow.ErrServerReturnedError)
}

func writeOutgoingViewOncePlayedFormDebugLog(
	chat waTypes.JID,
	message *waArmadilloApplication.Armadillo,
	metadata *waMsgApplication.MessageApplication_Metadata,
) {
	writeRavenNotifFormDebugLog(
		"out", chat, chat.Server == waTypes.GroupServer, true,
		message.GetPayload().GetContent().GetRavenActionNotifMessage(), metadata,
	)
}

func (ec *encryptedClient) SendViewOncePlayed(
	ctx context.Context,
	threadID int64,
	target encryptedMessageTarget,
) (string, error) {
	if ec == nil {
		return "", errors.New("send view-once notice on nil encrypted client")
	}
	if ctx == nil {
		return "", errors.New("send view-once notice with nil context")
	}
	if target.fromMe {
		return "", errors.New("view-once played notice target must be incoming")
	}
	chat, err := ec.threadJID(threadID)
	if err != nil {
		return "", err
	}
	message, err := makeEncryptedViewOncePlayedMessage(chat, target, time.Now().UnixMilli())
	if err != nil {
		return "", err
	}
	metadata := &waMsgApplication.MessageApplication_Metadata{}
	writeOutgoingViewOncePlayedFormDebugLog(chat, message, metadata)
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
		chat,
		message,
		metadata,
		whatsmeow.SendRequestExtra{ID: messageID},
	)
	if err != nil {
		if viewOnceDefiniteSendError(err) {
			return "", err
		}
		return "", fmt.Errorf("%w: %w", errViewOnceNoticeUnconfirmed, err)
	}
	if resp.ID == "" {
		return "", errViewOnceNoticeUnconfirmed
	}
	return string(resp.ID), nil
}
