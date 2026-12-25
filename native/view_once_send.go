package main

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"strings"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	waTypes "go.mau.fi/whatsmeow/types"
)

const (
	viewOncePhotoSentLabel       = "[View-once photo sent]"
	viewOnceVideoSentLabel       = "[View-once video sent]"
	replayPhotoSentLabel         = "[Replay photo sent]"
	replayVideoSentLabel         = "[Replay video sent]"
	viewOncePhotoSentOpenedLabel = "[View-once photo sent: opened]"
	viewOnceVideoSentOpenedLabel = "[View-once video sent: opened]"
	replayPhotoSentOpenedLabel   = "[Replay photo sent: opened]"
	replayVideoSentOpenedLabel   = "[Replay video sent: opened]"
)

var (
	errViewOnceSendMediaType   = errors.New("Only photos and videos can be sent as view once.")
	errViewOnceSendUnencrypted = errors.New("View-once photos can only be sent in encrypted chats.")
	errViewOnceSendMode        = errors.New("attach view_once must be empty, once, or replay")
	errViewOnceSendNoID        = errors.New("Messenger did not confirm the view-once message ID; delivery is unconfirmed, so check the conversation before retrying")
)

func parseViewOnceSendMode(value string) (string, error) {
	switch value {
	case "", "once", "replay":
		return value, nil
	default:
		return "", errViewOnceSendMode
	}
}

type viewOnceSentLabelInfo struct {
	replay bool
	video  bool
	opened bool
}

func viewOnceSentLabel(replay, video bool) string {
	switch {
	case replay && video:
		return replayVideoSentLabel
	case replay:
		return replayPhotoSentLabel
	case video:
		return viewOnceVideoSentLabel
	default:
		return viewOncePhotoSentLabel
	}
}

func viewOnceSentOpenedLabel(replay, video bool) string {
	switch {
	case replay && video:
		return replayVideoSentOpenedLabel
	case replay:
		return replayPhotoSentOpenedLabel
	case video:
		return viewOnceVideoSentOpenedLabel
	default:
		return viewOncePhotoSentOpenedLabel
	}
}

func viewOnceReceivedLabel(replay, video bool) string {
	if replay {
		if video {
			return replayVideoLabel
		}
		return replayPhotoLabel
	}
	if video {
		return viewOnceVideoLabel
	}
	return viewOncePhotoLabel
}

func parseViewOnceSentLabel(text string) (viewOnceSentLabelInfo, bool) {
	switch text {
	case viewOncePhotoSentLabel:
		return viewOnceSentLabelInfo{}, true
	case viewOnceVideoSentLabel:
		return viewOnceSentLabelInfo{video: true}, true
	case replayPhotoSentLabel:
		return viewOnceSentLabelInfo{replay: true}, true
	case replayVideoSentLabel:
		return viewOnceSentLabelInfo{replay: true, video: true}, true
	case viewOncePhotoSentOpenedLabel:
		return viewOnceSentLabelInfo{opened: true}, true
	case viewOnceVideoSentOpenedLabel:
		return viewOnceSentLabelInfo{video: true, opened: true}, true
	case replayPhotoSentOpenedLabel:
		return viewOnceSentLabelInfo{replay: true, opened: true}, true
	case replayVideoSentOpenedLabel:
		return viewOnceSentLabelInfo{replay: true, video: true, opened: true}, true
	default:
		return viewOnceSentLabelInfo{}, false
	}
}

func viewOnceSentLabelForRaven(typ, media string) (string, bool) {
	if typ != "view_once" && typ != "allow_replay" {
		return "", false
	}
	if media != "image" && media != "video" {
		return "", false
	}
	return viewOnceSentLabel(typ == "allow_replay", media == "video"), true
}

func viewOnceSentLabelForMedia(mode string, info mediaInfo) string {
	if mode != "once" && mode != "replay" {
		return ""
	}
	if !viewOnceSendMediaAllowed(info) {
		return ""
	}
	return viewOnceSentLabel(mode == "replay", info.kind == mediaKindVideo)
}

func validViewOnceSentLabelForMode(mode, label string) bool {
	info, ok := parseViewOnceSentLabel(label)
	return ok && !info.opened && info.replay == (mode == "replay") &&
		label == viewOnceSentLabel(info.replay, info.video) && (mode == "once" || mode == "replay")
}

func viewOnceSentLabelFamilyMatches(a, b string) bool {
	aInfo, aOK := parseViewOnceSentLabel(a)
	bInfo, bOK := parseViewOnceSentLabel(b)
	return aOK && bOK && aInfo.replay == bInfo.replay && aInfo.video == bInfo.video
}

func viewOnceOutgoingTextMatchesRekey(previous, incoming string) bool {
	if previous == incoming || viewOnceSentLabelFamilyMatches(previous, incoming) {
		return true
	}
	info, ok := parseViewOnceSentLabel(previous)
	return ok && incoming == viewOnceReceivedLabel(info.replay, info.video)
}

func viewOnceSendMediaAllowed(info mediaInfo) bool {
	if info.kind == mediaKindVideo {
		return info.mimeType == "video/mp4"
	}
	if info.kind != mediaKindImage {
		return false
	}
	switch info.mimeType {
	case "image/jpeg", "image/png", "image/webp":
		return true
	default:
		return false
	}
}

func (a *app) normalizeViewOnceIncoming(converted encryptedIncomingMessage) encryptedIncomingMessage {
	if a == nil || a.cache == nil || converted.raven == nil {
		return converted
	}
	a.cache.mu.RLock()
	selfID := a.cache.selfID
	a.cache.mu.RUnlock()
	own := converted.fromMe
	if selfID != 0 {
		own = selfID == converted.senderID
	}
	converted.fromMe = own
	if label, ok := viewOnceSentLabelForRaven(converted.raven.typ, converted.raven.media); ok {
		if own {
			converted.text = label
		} else {
			converted.text = viewOnceReceivedLabel(converted.raven.typ == "allow_replay", converted.raven.media == "video")
		}
	}
	return converted
}

type viewOnceSendResultError struct {
	result string
	err    error
}

func (e *viewOnceSendResultError) Error() string {
	if e == nil || e.err == nil {
		return "view-once send failed"
	}
	return e.err.Error()
}

func (e *viewOnceSendResultError) Unwrap() error {
	if e == nil {
		return nil
	}
	return e.err
}

func newViewOnceSendResultError(result string, err error) error {
	return &viewOnceSendResultError{result: result, err: err}
}

func viewOnceSendResultForError(err error) string {
	var resultErr *viewOnceSendResultError
	if errors.As(err, &resultErr) {
		switch resultErr.result {
		case "failed", "unconfirmed", "refused":
			return resultErr.result
		}
	}
	return "failed"
}

type viewOnceSendReceipt struct {
	messageID string
	label     string
	mode      string
}

type encryptedViewOnceAttachmentSender interface {
	SetGroup(threadID int64, group bool)
	SendViewOnceAttachment(ctx context.Context, threadID int64, path string, image bool, mode string) (viewOnceSendReceipt, error)
}

func (a *app) attachWithViewOnce(ctx context.Context, threadID int64, path string, image bool, viewOnce string) error {
	if viewOnce == "" {
		return a.attach(ctx, threadID, path, image)
	}
	result := "failed"
	defer func() {
		writeViewOnceSendDebugLog(result)
	}()
	mode, err := parseViewOnceSendMode(viewOnce)
	if err != nil {
		result = "refused"
		return err
	}
	if ctx == nil {
		return errors.New("attachment send requires a context")
	}
	state, err := a.transferState(threadID)
	if err != nil {
		return err
	}
	if !state.thread.encrypted {
		result = "refused"
		return errViewOnceSendUnencrypted
	}
	if err = transferAttachRoutingError(state.thread); err != nil {
		return err
	}
	if path == "" {
		return errors.New("attachment path is required")
	}
	group, known := transferEncryptedGroup(state.thread)
	if !known || state.thread.id <= 0 {
		return errors.New("encrypted conversation type is unsupported for attachments; the attachment was not sent")
	}
	if state.encrypted == nil {
		encryptedErr := state.encryptedErr
		if encryptedErr == "" {
			encryptedErr = "encrypted transport is unavailable; the attachment was not sent"
		}
		return errors.New(encryptedErr)
	}
	sender, ok := state.encrypted.(encryptedViewOnceAttachmentSender)
	if !ok {
		return errors.New("encrypted transport does not support view-once sending; the attachment was not sent")
	}
	sender.SetGroup(state.thread.id, group)
	receipt, err := sender.SendViewOnceAttachment(ctx, state.thread.id, path, image, mode)
	if err != nil {
		result = viewOnceSendResultForError(err)
		if result == "refused" {
			return err
		}
		return errors.New(a.safeNetworkError(err, "encrypted attachment send failed and delivery is unconfirmed; check the conversation before retrying"))
	}
	if err = a.cacheOutgoingViewOnce(state.thread.id, receipt); err != nil {
		result = viewOnceSendResultForError(err)
		return err
	}
	result = "sent"
	return nil
}

func (a *app) cacheOutgoingViewOnce(threadID int64, receipt viewOnceSendReceipt) error {
	if a == nil || a.cache == nil {
		return errors.New("native helper cache is unavailable; the view-once message was not cached")
	}
	messageID := strings.TrimSpace(receipt.messageID)
	if messageID == "" {
		return newViewOnceSendResultError("unconfirmed", errViewOnceSendNoID)
	}
	if _, err := parseViewOnceSendMode(receipt.mode); err != nil || receipt.mode == "" ||
		!validViewOnceSentLabelForMode(receipt.mode, receipt.label) {
		return errors.New("encrypted transport returned an invalid view-once local label; the message was not cached")
	}
	a.cache.addOutgoing(threadID, messageID, "", receipt.label, a.cache.currentTimestamp(), false)
	return nil
}

func (ec *encryptedClient) SendViewOnceAttachment(
	ctx context.Context,
	threadID int64,
	path string,
	image bool,
	mode string,
) (viewOnceSendReceipt, error) {
	if ec == nil {
		return viewOnceSendReceipt{}, errors.New("send view-once attachment on nil encrypted client")
	}
	if ctx == nil {
		return viewOnceSendReceipt{}, errors.New("send view-once attachment with nil context")
	}
	if path == "" {
		return viewOnceSendReceipt{}, errors.New("send view-once attachment with empty path")
	}
	mode, err := parseViewOnceSendMode(mode)
	if err != nil {
		return viewOnceSendReceipt{}, newViewOnceSendResultError("refused", err)
	}
	if mode == "" {
		return viewOnceSendReceipt{}, errors.New("view-once mode is required; ordinary attachment sending was not used")
	}
	threadJID, err := ec.threadJID(threadID)
	if err != nil {
		return viewOnceSendReceipt{}, err
	}
	opCtx, client, done, err := ec.beginOperation(ctx)
	if err != nil {
		return viewOnceSendReceipt{}, err
	}
	defer done()
	if err = encryptedConnectionReady(client); err != nil {
		return viewOnceSendReceipt{}, err
	}
	return sendViewOnceAttachmentWithClient(opCtx, client, threadJID, path, image, mode)
}

func sendViewOnceAttachmentWithClient(
	ctx context.Context,
	client encryptedMediaSendClient,
	jid waTypes.JID,
	path string,
	image bool,
	mode string,
) (viewOnceSendReceipt, error) {
	return sendViewOnceAttachmentWithClientAndThumbnail(ctx, client, jid, path, image, mode, uploadVideoThumbnail)
}

func sendViewOnceAttachmentWithClientAndThumbnail(
	ctx context.Context,
	client encryptedMediaSendClient,
	jid waTypes.JID,
	path string,
	image bool,
	mode string,
	uploadThumbnail encryptedVideoThumbnailUploader,
) (viewOnceSendReceipt, error) {
	mode, err := parseViewOnceSendMode(mode)
	if err != nil {
		return viewOnceSendReceipt{}, newViewOnceSendResultError("refused", err)
	}
	if mode == "" {
		return viewOnceSendReceipt{}, errors.New("view-once mode is required; ordinary attachment sending was not used")
	}
	messageID, info, err := sendEncryptedMediaWithViewOnce(ctx, client, jid, path, image, mode, uploadThumbnail)
	if err != nil {
		return viewOnceSendReceipt{}, err
	}
	if strings.TrimSpace(messageID) == "" {
		return viewOnceSendReceipt{}, newViewOnceSendResultError("unconfirmed", errViewOnceSendNoID)
	}
	label := viewOnceSentLabelForMedia(mode, info)
	if label == "" {
		return viewOnceSendReceipt{}, errors.New("view-once media has no safe local label")
	}
	return viewOnceSendReceipt{messageID: messageID, label: label, mode: mode}, nil
}

func buildViewOnceRavenMedia(
	info mediaInfo,
	transport *waMediaTransport.WAMediaTransport,
	uploaded whatsmeow.UploadResponse,
	mode string,
) (*waArmadilloApplication.Armadillo, error) {
	raven := &waArmadilloApplication.Armadillo_Content_RavenMessage{}
	switch mode {
	case "once":
		raven.EphemeralType = waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE.Enum()
	case "replay":
		raven.EphemeralType = waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY.Enum()
	default:
		return nil, newViewOnceSendResultError("refused", errViewOnceSendMode)
	}
	var err error
	switch info.kind {
	case mediaKindImage:
		err = raven.SetImageMessage(buildEncryptedImageTransport(info, transport))
	case mediaKindVideo:
		if info.mimeType != "video/mp4" {
			return nil, newViewOnceSendResultError("refused", errViewOnceSendMediaType)
		}
		err = raven.SetVideoMessage(buildEncryptedVideoTransport(info, transport, uploaded))
	default:
		return nil, newViewOnceSendResultError("refused", errViewOnceSendMediaType)
	}
	if err != nil {
		return nil, fmt.Errorf("failed to encode view-once media transport: %w", err)
	}
	return &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_RavenMessageMsgr{RavenMessageMsgr: raven},
				},
			},
		},
	}, nil
}

func (c *messageCache) markViewOnceSentOpened(threadID int64, messageID string, senderID int64) bool {
	if c == nil || threadID <= 0 || messageID == "" || senderID <= 0 {
		return false
	}
	c.mu.Lock()
	msg := c.messagesByThread[threadID][messageID]
	if msg == nil || msg.unsent || msg.senderID != senderID || !msg.fromMe || c.selfID == 0 || c.selfID != senderID {
		c.mu.Unlock()
		return false
	}
	info, ok := parseViewOnceSentLabel(msg.text)
	if !ok {
		c.mu.Unlock()
		return false
	}
	c.clearViewOnceSentAttachmentsLocked(threadID, msg)
	if info.opened {
		c.mu.Unlock()
		c.flush()
		return true
	}
	oldText := msg.text
	msg.text = viewOnceSentOpenedLabel(info.replay, info.video)
	if thread := c.threads[threadID]; thread != nil && thread.snippet == oldText && msg.timestamp >= thread.activity {
		thread.snippet = msg.text
		thread.snippetSender = msg.senderID
	}
	c.mu.Unlock()
	c.flush()
	return true
}

func (a *app) handleViewOnceSentNotification(converted encryptedIncomingMessage, state viewOnceCacheState) {
	if a == nil || a.cache == nil || !state.exists || !state.encrypted || state.unsent || !state.fromMe {
		return
	}
	a.cache.mu.RLock()
	selfID := a.cache.selfID
	a.cache.mu.RUnlock()
	if selfID == 0 || state.senderID != selfID || converted.senderID == selfID || converted.fromMe {
		return
	}
	thread, ok := a.cache.thread(converted.threadID)
	if !ok {
		return
	}
	chat, group, err := viewOnceThreadChat(thread)
	if err != nil {
		return
	}
	key := converted.actionKey
	if key == nil || key.GetID() == "" || key.GetID() != converted.actionTargetID ||
		validateViewOnceNotificationKey(chat, key) != nil {
		return
	}
	// The opener sees the target as an incoming message, so key.fromMe is
	// false even though our cached copy of the original message is fromMe.
	if key.GetFromMe() {
		return
	}
	if group && key.GetParticipant() != "" {
		participant, parseErr := waTypes.ParseJID(key.GetParticipant())
		expected, expectedErr := encryptedMessageTargetJID(encryptedMessageTarget{
			messageID: converted.actionTargetID, senderID: selfID,
		})
		if parseErr != nil || expectedErr != nil {
			return
		}
		participant = participant.ToNonAD()
		if participant.User != expected.User || participant.Server != expected.Server {
			return
		}
	} else if !group && converted.senderID != converted.threadID {
		return
	}
	a.cache.markViewOnceSentOpened(converted.threadID, converted.actionTargetID, selfID)
}

func webPUint24(payload []byte) int {
	return int(payload[0]) | int(payload[1])<<8 | int(payload[2])<<16
}

func parseWebPConfiguration(data []byte) (int, int, error) {
	if len(data) < 20 || string(data[:4]) != "RIFF" || string(data[8:12]) != "WEBP" {
		return 0, 0, errors.New("invalid WebP header")
	}
	if uint64(binary.LittleEndian.Uint32(data[4:8]))+8 != uint64(len(data)) {
		return 0, 0, errors.New("invalid WebP RIFF size")
	}
	var canvasWidth, canvasHeight int
	imageWidth, imageHeight := 0, 0
	hasCanvas := false
	hasImage := false
	for offset := 12; offset < len(data); {
		if len(data)-offset < 8 {
			return 0, 0, errors.New("truncated WebP chunk header")
		}
		kind := string(data[offset : offset+4])
		size := uint64(binary.LittleEndian.Uint32(data[offset+4 : offset+8]))
		payloadStart := offset + 8
		payloadEnd64 := uint64(payloadStart) + size
		if payloadEnd64 > uint64(len(data)) {
			return 0, 0, errors.New("truncated WebP chunk")
		}
		payloadEnd := int(payloadEnd64)
		payload := data[payloadStart:payloadEnd]
		switch kind {
		case "VP8X":
			if hasCanvas || len(payload) < 10 || payload[1] != 0 || payload[2] != 0 || payload[3] != 0 {
				return 0, 0, errors.New("invalid WebP extended header")
			}
			hasCanvas = true
			canvasWidth = webPUint24(payload[4:7]) + 1
			canvasHeight = webPUint24(payload[7:10]) + 1
		case "VP8L":
			if hasImage || len(payload) < 5 || payload[0] != 0x2f {
				return 0, 0, errors.New("invalid WebP lossless header")
			}
			packed := binary.LittleEndian.Uint32(payload[1:5])
			if packed>>29 != 0 {
				return 0, 0, errors.New("unsupported WebP lossless version")
			}
			hasImage = true
			imageWidth = int(packed&0x3fff) + 1
			imageHeight = int((packed>>14)&0x3fff) + 1
		case "VP8 ":
			if hasImage || len(payload) < 10 || payload[0]&1 != 0 ||
				payload[3] != 0x9d || payload[4] != 0x01 || payload[5] != 0x2a {
				return 0, 0, errors.New("invalid WebP lossy header")
			}
			hasImage = true
			imageWidth = int(binary.LittleEndian.Uint16(payload[6:8]) & 0x3fff)
			imageHeight = int(binary.LittleEndian.Uint16(payload[8:10]) & 0x3fff)
		}
		offset = payloadEnd
		if size%2 != 0 {
			if offset >= len(data) {
				return 0, 0, errors.New("missing WebP chunk padding")
			}
			offset++
		}
	}
	if !hasImage {
		return 0, 0, errors.New("WebP has no still-image chunk")
	}
	width, height := imageWidth, imageHeight
	if hasCanvas {
		width, height = canvasWidth, canvasHeight
	}
	if width <= 0 || height <= 0 {
		return 0, 0, errors.New("invalid WebP dimensions")
	}
	return width, height, nil
}
