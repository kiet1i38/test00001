package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"fmt"
	"image"
	"image/gif"
	"image/jpeg"
	_ "image/png"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
	"go.mau.fi/whatsmeow"
	armadillo "go.mau.fi/whatsmeow/proto"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

// maxMediaSize is the maximum allowed file size for media transfers (16 MiB).
const maxMediaSize = 16 * 1024 * 1024
const maxAttachmentDimension = 20000

// validatedAttachmentDimensions rejects untrusted or incomplete dimension pairs.
// The transport libraries do not specify whether EXIF orientation has already
// been applied, so these values are kept in the orientation supplied by the server.
func validatedAttachmentDimensions(width, height int64) (int64, int64) {
	if width < 1 || width > maxAttachmentDimension || height < 1 || height > maxAttachmentDimension {
		return 0, 0
	}
	return width, height
}

// mediaRef represents a parsed incoming image, video/GIF, or document message.
// It holds the transport metadata needed to download the encrypted payload.
type mediaRef struct {
	Name  string
	Image bool

	integral        *waMediaTransport.WAMediaTransport_Integral
	mediaType       whatsmeow.MediaType
	advertisedSize  uint64
	width, height   int64
	objectID        string
	serverMediaType string
}

func encryptedAttachmentKind(mediaType whatsmeow.MediaType, image bool) string {
	switch mediaType {
	case whatsmeow.MediaImage:
		return "image"
	case whatsmeow.MediaVideo:
		return "video"
	case whatsmeow.MediaAudio:
		return "audio"
	}
	if image {
		return "image"
	}
	return "file"
}

func encryptedAttachmentSize(size uint64) int64 {
	if size == 0 || size > uint64(1<<63-1) {
		return 0
	}
	return int64(size)
}

// Download fetches and decrypts the media payload from the server.
func (m *mediaRef) Download(ctx context.Context, client *whatsmeow.Client) ([]byte, error) {
	if m == nil || m.integral == nil {
		return nil, fmt.Errorf("mediaRef: no transport integral available")
	}
	if m.advertisedSize > uint64(maxMediaSize) {
		return nil, fmt.Errorf("mediaRef: advertised size %d exceeds limit %d", m.advertisedSize, maxMediaSize)
	}
	data, err := client.DownloadFB(ctx, m.integral, m.mediaType)
	if err != nil {
		return nil, err
	}
	if len(data) > maxMediaSize {
		return nil, fmt.Errorf("mediaRef: downloaded size %d exceeds limit %d", len(data), maxMediaSize)
	}
	return data, nil
}

type mediaKind uint8

const (
	mediaKindDocument mediaKind = iota
	mediaKindImage
	mediaKindGIF
	mediaKindVideo
)

type mediaInfo struct {
	kind          mediaKind
	mimeType      string
	width, height int
	seconds       uint32
}

type encryptedMediaUploadClient interface {
	Upload(ctx context.Context, plaintext []byte, appInfo whatsmeow.MediaType) (whatsmeow.UploadResponse, error)
}

type encryptedMediaSendClient interface {
	encryptedMediaUploadClient
	SendFBMessage(
		ctx context.Context,
		to types.JID,
		message armadillo.RealMessageApplicationSub,
		metadata *waMsgApplication.MessageApplication_Metadata,
		extra ...whatsmeow.SendRequestExtra,
	) (whatsmeow.SendResponse, error)
}

type encryptedVideoThumbnailUploader func(
	ctx context.Context,
	client encryptedMediaUploadClient,
	data []byte,
) *waMediaTransport.WAMediaTransport_Ancillary_Thumbnail

type encryptedMediaSendReceipt struct {
	messageID string
	media     *mediaRef
}

// sendEncryptedMedia uploads a local file as encrypted media and sends it to the given JID.
// The content determines whether it is sent as an image, video/GIF, or document.
func sendEncryptedMedia(ctx context.Context, client encryptedMediaSendClient, jid types.JID, path string, isImage bool) (string, error) {
	receipt, err := sendEncryptedMediaWithRef(ctx, client, jid, path, isImage)
	return receipt.messageID, err
}

func sendEncryptedMediaWithRef(
	ctx context.Context,
	client encryptedMediaSendClient,
	jid types.JID,
	path string,
	isImage bool,
) (encryptedMediaSendReceipt, error) {
	receipt, _, err := sendEncryptedMediaWithViewOnceAndRef(ctx, client, jid, path, isImage, "", uploadVideoThumbnail)
	return receipt, err
}

func sendEncryptedMediaWithViewOnce(
	ctx context.Context,
	client encryptedMediaSendClient,
	jid types.JID,
	path string,
	isImage bool,
	viewOnce string,
	uploadThumbnail encryptedVideoThumbnailUploader,
) (string, mediaInfo, error) {
	receipt, info, err := sendEncryptedMediaWithViewOnceAndRef(ctx, client, jid, path, isImage, viewOnce, uploadThumbnail)
	return receipt.messageID, info, err
}

func sendEncryptedMediaWithViewOnceAndRef(
	ctx context.Context,
	client encryptedMediaSendClient,
	jid types.JID,
	path string,
	isImage bool,
	viewOnce string,
	uploadThumbnail encryptedVideoThumbnailUploader,
) (encryptedMediaSendReceipt, mediaInfo, error) {
	mode, err := parseViewOnceSendMode(viewOnce)
	if err != nil {
		return encryptedMediaSendReceipt{}, mediaInfo{}, newViewOnceSendResultError("refused", err)
	}
	data, info, fileName, err := readMediaFileWithOptions(path, isImage, mode != "")
	if err != nil {
		if mode != "" {
			return encryptedMediaSendReceipt{}, mediaInfo{}, newViewOnceSendResultError("refused", errViewOnceSendMediaType)
		}
		return encryptedMediaSendReceipt{}, mediaInfo{}, fmt.Errorf("invalid media file: %w", err)
	}
	if mode != "" && !viewOnceSendMediaAllowed(info) {
		return encryptedMediaSendReceipt{}, info, newViewOnceSendResultError("refused", errViewOnceSendMediaType)
	}

	mediaType := whatsmeow.MediaDocument
	switch info.kind {
	case mediaKindImage:
		mediaType = whatsmeow.MediaImage
	case mediaKindGIF, mediaKindVideo:
		mediaType = whatsmeow.MediaVideo
	}
	uploaded, err := client.Upload(ctx, data, mediaType)
	if err != nil {
		return encryptedMediaSendReceipt{}, info, fmt.Errorf("failed to upload media: %w", err)
	}

	transport := buildMediaTransport(uploaded, data, info.mimeType, info.width, info.height, info.kind == mediaKindImage)
	if info.kind == mediaKindVideo {
		// Messenger requires streaming video uploads to omit the plain file length.
		transport.Ancillary.FileLength = nil
		if uploadThumbnail != nil {
			if thumbnail := uploadThumbnail(ctx, client, data); thumbnail != nil {
				transport.Ancillary.Thumbnail = thumbnail
			}
		}
	}

	var message armadillo.RealMessageApplicationSub
	if mode == "" {
		content, contentErr := buildEncryptedMediaContent(info, fileName, transport, uploaded)
		if contentErr != nil {
			return encryptedMediaSendReceipt{}, info, contentErr
		}
		message = &waConsumerApplication.ConsumerApplication{
			Payload: &waConsumerApplication.ConsumerApplication_Payload{
				Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
					Content: content,
				},
			},
			Metadata: nil,
		}
	} else {
		message, err = buildViewOnceRavenMedia(info, transport, uploaded, mode)
		if err != nil {
			return encryptedMediaSendReceipt{}, info, err
		}
	}

	messageID := makeEncryptedMessageID(methods.GenerateEpochID())
	resp, err := client.SendFBMessage(
		ctx,
		jid,
		message,
		&waMsgApplication.MessageApplication_Metadata{},
		whatsmeow.SendRequestExtra{ID: messageID},
	)
	if err != nil {
		sendErr := fmt.Errorf("failed to send media message: %w", err)
		if mode != "" && !viewOnceDefiniteSendError(err) {
			return encryptedMediaSendReceipt{}, info, newViewOnceSendResultError("unconfirmed", sendErr)
		}
		return encryptedMediaSendReceipt{}, info, sendErr
	}
	if mode != "" && resp.ID == "" {
		return encryptedMediaSendReceipt{}, info, newViewOnceSendResultError("unconfirmed", errViewOnceSendNoID)
	}
	receipt := encryptedMediaSendReceipt{messageID: string(resp.ID)}
	if mode == "" && resp.ID != "" {
		if consumer, ok := message.(*waConsumerApplication.ConsumerApplication); ok {
			receipt.media = parseEncryptedMedia(consumer)
			if receipt.media != nil && receipt.media.advertisedSize == 0 {
				// Streaming video transport omits FileLength; the uploaded bytes
				// still provide the exact size for display and download bounds.
				receipt.media.advertisedSize = uint64(len(data))
			}
		}
	}
	return receipt, info, nil
}

func buildEncryptedImageTransport(
	info mediaInfo,
	transport *waMediaTransport.WAMediaTransport,
) *waMediaTransport.ImageTransport {
	return &waMediaTransport.ImageTransport{
		Integral: &waMediaTransport.ImageTransport_Integral{Transport: transport},
		Ancillary: &waMediaTransport.ImageTransport_Ancillary{
			Height: proto.Uint32(uint32(info.height)),
			Width:  proto.Uint32(uint32(info.width)),
		},
	}
}

func buildEncryptedVideoTransport(
	info mediaInfo,
	transport *waMediaTransport.WAMediaTransport,
	uploaded whatsmeow.UploadResponse,
) *waMediaTransport.VideoTransport {
	ancillary := &waMediaTransport.VideoTransport_Ancillary{
		Height:      proto.Uint32(uint32(info.height)),
		Width:       proto.Uint32(uint32(info.width)),
		Caption:     &waCommon.MessageText{},
		GifPlayback: proto.Bool(info.kind == mediaKindGIF),
		IsHd:        proto.Bool(false),
	}
	if info.kind == mediaKindVideo {
		ancillary.Seconds = proto.Uint32(info.seconds)
		ancillary.Sidecar = uploaded.StreamingSidecar
	}
	return &waMediaTransport.VideoTransport{
		Integral:  &waMediaTransport.VideoTransport_Integral{Transport: transport},
		Ancillary: ancillary,
	}
}

func buildEncryptedMediaContent(info mediaInfo, fileName string, transport *waMediaTransport.WAMediaTransport, uploaded whatsmeow.UploadResponse) (*waConsumerApplication.ConsumerApplication_Content, error) {
	content := &waConsumerApplication.ConsumerApplication_Content{}
	switch info.kind {
	case mediaKindImage:
		imageMsg := &waConsumerApplication.ConsumerApplication_ImageMessage{Caption: &waCommon.MessageText{}}
		if err := imageMsg.Set(buildEncryptedImageTransport(info, transport)); err != nil {
			return nil, fmt.Errorf("failed to encode image transport: %w", err)
		}
		content.Content = &waConsumerApplication.ConsumerApplication_Content_ImageMessage{ImageMessage: imageMsg}
	case mediaKindGIF, mediaKindVideo:
		videoTransport := buildEncryptedVideoTransport(info, transport, uploaded)
		videoMsg := &waConsumerApplication.ConsumerApplication_VideoMessage{Caption: videoTransport.Ancillary.Caption}
		if err := videoMsg.Set(videoTransport); err != nil {
			return nil, fmt.Errorf("failed to encode video transport: %w", err)
		}
		content.Content = &waConsumerApplication.ConsumerApplication_Content_VideoMessage{VideoMessage: videoMsg}
	default:
		docMsg := &waConsumerApplication.ConsumerApplication_DocumentMessage{FileName: &fileName}
		if err := docMsg.Set(&waMediaTransport.DocumentTransport{
			Integral:  &waMediaTransport.DocumentTransport_Integral{Transport: transport},
			Ancillary: &waMediaTransport.DocumentTransport_Ancillary{},
		}); err != nil {
			return nil, fmt.Errorf("failed to encode document transport: %w", err)
		}
		content.Content = &waConsumerApplication.ConsumerApplication_Content_DocumentMessage{DocumentMessage: docMsg}
	}
	return content, nil
}

// parseEncryptedMedia extracts media metadata from an incoming ConsumerApplication message.
// Returns nil if the message does not contain a supported media payload.
// ViewOnce (ephemeral) messages are explicitly rejected.
func parseEncryptedMedia(msg *waConsumerApplication.ConsumerApplication) *mediaRef {
	if msg == nil {
		return nil
	}
	content := msg.GetPayload().GetContent()
	if content == nil {
		return nil
	}

	switch c := content.GetContent().(type) {
	case *waConsumerApplication.ConsumerApplication_Content_ImageMessage:
		return parseImageMessage(c.ImageMessage)
	case *waConsumerApplication.ConsumerApplication_Content_VideoMessage:
		return parseVideoMessage(c.VideoMessage)
	case *waConsumerApplication.ConsumerApplication_Content_StickerMessage:
		return parseStickerMessage(c.StickerMessage)
	case *waConsumerApplication.ConsumerApplication_Content_AudioMessage:
		return parseAudioMessage(c.AudioMessage)
	case *waConsumerApplication.ConsumerApplication_Content_DocumentMessage:
		return parseDocumentMessage(c.DocumentMessage)
	}
	return nil
}

func parseImageMessage(msg *waConsumerApplication.ConsumerApplication_ImageMessage) *mediaRef {
	if msg == nil {
		return nil
	}
	transport, err := msg.Decode()
	if err != nil {
		return nil
	}
	return mediaRefFromImageTransport(transport)
}

func mediaRefFromImageTransport(transport *waMediaTransport.ImageTransport) *mediaRef {
	wmTransport := transport.GetIntegral().GetTransport()
	if wmTransport == nil {
		return nil
	}
	advertisedSize := wmTransport.GetAncillary().GetFileLength()
	if advertisedSize > uint64(maxMediaSize) {
		return nil
	}
	integral := wmTransport.GetIntegral()
	if integral == nil {
		return nil
	}
	mimeType := wmTransport.GetAncillary().GetMimetype()
	name := "image"
	if strings.HasPrefix(mimeType, "image/") {
		ext := strings.TrimPrefix(mimeType, "image/")
		if ext == "jpeg" {
			ext = "jpg"
		}
		name = "image." + ext
	}
	width, height := validatedAttachmentDimensions(
		int64(transport.GetAncillary().GetWidth()),
		int64(transport.GetAncillary().GetHeight()),
	)
	return &mediaRef{
		Name:            sanitizeFilename(name),
		Image:           true,
		integral:        integral,
		mediaType:       whatsmeow.MediaImage,
		advertisedSize:  advertisedSize,
		width:           width,
		height:          height,
		objectID:        wmTransport.GetAncillary().GetObjectID(),
		serverMediaType: "image",
	}
}

func imageTransportDebugFlags(transport *waMediaTransport.ImageTransport) (bool, bool) {
	if transport == nil {
		return false, false
	}
	return mediaTransportDebugFlags(transport.GetIntegral().GetTransport())
}

func mediaTransportDebugFlags(transport *waMediaTransport.WAMediaTransport) (bool, bool) {
	if transport == nil || transport.GetIntegral() == nil {
		return false, false
	}
	integral := transport.GetIntegral()
	return integral.GetDirectPath() != "", len(integral.GetMediaKey()) > 0
}

func parseStickerMessage(msg *waConsumerApplication.ConsumerApplication_StickerMessage) *mediaRef {
	if msg == nil {
		return nil
	}
	transport, err := msg.Decode()
	if err != nil {
		return nil
	}
	wmTransport := transport.GetIntegral().GetTransport()
	if wmTransport == nil {
		return nil
	}
	advertisedSize := wmTransport.GetAncillary().GetFileLength()
	if advertisedSize > uint64(maxMediaSize) {
		return nil
	}
	integral := wmTransport.GetIntegral()
	if integral == nil {
		return nil
	}
	mimeType := wmTransport.GetAncillary().GetMimetype()
	name := "sticker"
	if strings.HasPrefix(mimeType, "image/") {
		ext := strings.TrimPrefix(mimeType, "image/")
		if ext == "jpeg" {
			ext = "jpg"
		}
		name += "." + ext
	}
	width, height := validatedAttachmentDimensions(
		int64(transport.GetAncillary().GetWidth()),
		int64(transport.GetAncillary().GetHeight()),
	)
	return &mediaRef{
		Name:            sanitizeFilename(name),
		Image:           true,
		integral:        integral,
		mediaType:       whatsmeow.MediaImage,
		advertisedSize:  advertisedSize,
		width:           width,
		height:          height,
		objectID:        wmTransport.GetAncillary().GetObjectID(),
		serverMediaType: "sticker",
	}
}

func parseAudioMessage(msg *waConsumerApplication.ConsumerApplication_AudioMessage) *mediaRef {
	if msg == nil {
		return nil
	}
	transport, err := msg.Decode()
	if err != nil {
		return nil
	}
	wmTransport := transport.GetIntegral().GetTransport()
	if wmTransport == nil {
		return nil
	}
	advertisedSize := wmTransport.GetAncillary().GetFileLength()
	if advertisedSize > uint64(maxMediaSize) {
		return nil
	}
	integral := wmTransport.GetIntegral()
	if integral == nil {
		return nil
	}
	mimeType := wmTransport.GetAncillary().GetMimetype()
	name := "audio"
	if strings.HasPrefix(mimeType, "audio/") {
		name += "." + strings.TrimPrefix(mimeType, "audio/")
	}
	return &mediaRef{
		Name:            sanitizeFilename(name),
		Image:           false,
		integral:        integral,
		mediaType:       whatsmeow.MediaAudio,
		advertisedSize:  advertisedSize,
		objectID:        wmTransport.GetAncillary().GetObjectID(),
		serverMediaType: "audio",
	}
}

func parseDocumentMessage(msg *waConsumerApplication.ConsumerApplication_DocumentMessage) *mediaRef {
	if msg == nil {
		return nil
	}
	transport, err := msg.Decode()
	if err != nil {
		return nil
	}
	wmTransport := transport.GetIntegral().GetTransport()
	if wmTransport == nil {
		return nil
	}
	advertisedSize := wmTransport.GetAncillary().GetFileLength()
	if advertisedSize > uint64(maxMediaSize) {
		return nil
	}
	integral := wmTransport.GetIntegral()
	if integral == nil {
		return nil
	}
	name := msg.GetFileName()
	if name == "" {
		name = "file"
	}
	return &mediaRef{
		Name:            sanitizeFilename(name),
		Image:           false,
		integral:        integral,
		mediaType:       whatsmeow.MediaDocument,
		advertisedSize:  advertisedSize,
		objectID:        wmTransport.GetAncillary().GetObjectID(),
		serverMediaType: "file",
	}
}

func parseVideoMessage(msg *waConsumerApplication.ConsumerApplication_VideoMessage) *mediaRef {
	if msg == nil {
		return nil
	}
	transport, err := msg.Decode()
	if err != nil {
		return nil
	}
	return mediaRefFromVideoTransport(transport)
}

func mediaRefFromVideoTransport(transport *waMediaTransport.VideoTransport) *mediaRef {
	wmTransport := transport.GetIntegral().GetTransport()
	if wmTransport == nil {
		return nil
	}
	advertisedSize := wmTransport.GetAncillary().GetFileLength()
	if advertisedSize > uint64(maxMediaSize) {
		return nil
	}
	integral := wmTransport.GetIntegral()
	if integral == nil {
		return nil
	}
	name := "video.mp4"
	serverMediaType := "video"
	if wmTransport.GetAncillary().GetMimetype() == "image/gif" || transport.GetAncillary().GetGifPlayback() {
		name = "animation.gif"
		serverMediaType = "gif"
	}
	width, height := validatedAttachmentDimensions(
		int64(transport.GetAncillary().GetWidth()),
		int64(transport.GetAncillary().GetHeight()),
	)
	return &mediaRef{
		Name:            name,
		Image:           false,
		integral:        integral,
		mediaType:       whatsmeow.MediaVideo,
		advertisedSize:  advertisedSize,
		width:           width,
		height:          height,
		objectID:        wmTransport.GetAncillary().GetObjectID(),
		serverMediaType: serverMediaType,
	}
}

func videoTransportDebugFlags(transport *waMediaTransport.VideoTransport) (bool, bool) {
	if transport == nil {
		return false, false
	}
	return mediaTransportDebugFlags(transport.GetIntegral().GetTransport())
}

func readMediaFile(path string, isImage bool) ([]byte, mediaInfo, string, error) {
	return readMediaFileWithOptions(path, isImage, false)
}

func readMediaFileWithOptions(path string, isImage, allowWebP bool) ([]byte, mediaInfo, string, error) {
	stat, err := os.Stat(path)
	if err != nil {
		return nil, mediaInfo{}, "", fmt.Errorf("cannot stat file: %w", err)
	}
	if !stat.Mode().IsRegular() {
		return nil, mediaInfo{}, "", fmt.Errorf("not a regular file: %s", path)
	}
	if stat.Size() > maxMediaSize {
		return nil, mediaInfo{}, "", fmt.Errorf("file too large: %d bytes (max %d)", stat.Size(), maxMediaSize)
	}
	if stat.Size() == 0 {
		return nil, mediaInfo{}, "", fmt.Errorf("file is empty: %s", path)
	}

	file, err := os.Open(path)
	if err != nil {
		return nil, mediaInfo{}, "", fmt.Errorf("cannot open file: %w", err)
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxMediaSize+1))
	if err != nil {
		return nil, mediaInfo{}, "", fmt.Errorf("cannot read file: %w", err)
	}
	if len(data) > maxMediaSize {
		return nil, mediaInfo{}, "", fmt.Errorf("file too large: exceeds %d bytes", maxMediaSize)
	}
	if isImage && http.DetectContentType(data) == "image/png" {
		data = trimPNGTrailer(data)
	}
	info, err := inspectMediaWithOptions(data, isImage, allowWebP)
	if err != nil {
		return nil, mediaInfo{}, "", err
	}
	return data, info, sanitizeFilename(filepath.Base(path)), nil
}

// validateMediaFile retains the original helper signature for callers and tests.
func validateMediaFile(path string, isImage bool) (data []byte, mimeType string, width, height int, fileName string, err error) {
	data, info, fileName, err := readMediaFile(path, isImage)
	if err != nil {
		return nil, "", 0, 0, "", err
	}
	return data, info.mimeType, info.width, info.height, fileName, nil
}

func detectMediaKind(data []byte) mediaKind {
	return detectMediaKindWithOptions(data, false)
}

func detectMediaKindWithOptions(data []byte, allowWebP bool) mediaKind {
	if len(data) >= 6 && (string(data[:6]) == "GIF87a" || string(data[:6]) == "GIF89a") {
		return mediaKindGIF
	}
	if isMP4(data) {
		return mediaKindVideo
	}
	switch http.DetectContentType(data) {
	case "image/jpeg", "image/png":
		return mediaKindImage
	case "image/webp":
		if allowWebP {
			return mediaKindImage
		}
		return mediaKindDocument
	default:
		return mediaKindDocument
	}
}

func inspectMedia(data []byte, isImage bool) (mediaInfo, error) {
	return inspectMediaWithOptions(data, isImage, false)
}

func inspectMediaWithOptions(data []byte, isImage, allowWebP bool) (mediaInfo, error) {
	info := mediaInfo{kind: detectMediaKindWithOptions(data, allowWebP), mimeType: http.DetectContentType(data)}
	switch info.kind {
	case mediaKindGIF:
		cfg, err := gif.DecodeConfig(bytes.NewReader(data))
		if err != nil {
			return info, fmt.Errorf("cannot decode GIF config: %w", err)
		}
		info.mimeType = "image/gif"
		info.width, info.height = cfg.Width, cfg.Height
	case mediaKindVideo:
		width, height, seconds, err := parseMP4Metadata(data)
		if err != nil {
			// A video without reliable dimensions must remain a document.
			info.kind = mediaKindDocument
			return info, nil
		}
		info.mimeType = "video/mp4"
		info.width, info.height, info.seconds = width, height, seconds
		return info, nil
	case mediaKindImage:
		if !isImage {
			info.kind = mediaKindDocument
			return info, nil
		}
		if allowWebP && info.mimeType == "image/webp" {
			width, height, err := parseWebPConfiguration(data)
			if err != nil {
				return info, fmt.Errorf("cannot decode image config: %w", err)
			}
			info.width, info.height = width, height
		} else {
			cfg, _, err := image.DecodeConfig(bytes.NewReader(data))
			if err != nil {
				return info, fmt.Errorf("cannot decode image config: %w", err)
			}
			info.width, info.height = cfg.Width, cfg.Height
		}
	default:
		if isImage {
			return info, fmt.Errorf("unsupported image type %q", info.mimeType)
		}
		return info, nil
	}
	if info.width <= 0 || info.height <= 0 {
		return info, fmt.Errorf("invalid image dimensions: %dx%d", info.width, info.height)
	}
	return info, nil
}

func nextMP4Box(data []byte) (kind string, payload, rest []byte, err error) {
	if len(data) < 8 {
		return "", nil, nil, fmt.Errorf("truncated MP4 box header")
	}
	size := uint64(binary.BigEndian.Uint32(data[:4]))
	header := 8
	switch size {
	case 0:
		size = uint64(len(data))
	case 1:
		if len(data) < 16 {
			return "", nil, nil, fmt.Errorf("truncated extended MP4 box header")
		}
		size = binary.BigEndian.Uint64(data[8:16])
		header = 16
	}
	if size < uint64(header) || size > uint64(len(data)) {
		return "", nil, nil, fmt.Errorf("invalid MP4 box size %d", size)
	}
	end := int(size)
	return string(data[4:8]), data[header:end], data[end:], nil
}

func walkMP4Boxes(data []byte, visit func(kind string, payload []byte) error) error {
	for len(data) > 0 {
		kind, payload, rest, err := nextMP4Box(data)
		if err != nil {
			return err
		}
		if err = visit(kind, payload); err != nil {
			return err
		}
		data = rest
	}
	return nil
}

func isMP4(data []byte) bool {
	kind, payload, _, err := nextMP4Box(data)
	if err != nil || kind != "ftyp" || len(payload) < 8 || len(payload)%4 != 0 {
		return false
	}
	for offset := 0; offset < len(payload); offset += 4 {
		if offset == 4 { // Minor version, not a brand.
			continue
		}
		switch string(payload[offset : offset+4]) {
		case "heic", "heif", "heix", "hevc", "hevx", "heim", "heis", "hevm", "hevs",
			"mif1", "msf1", "avif", "avis", "M4A ":
			return false
		}
	}
	return true
}

func parseMP4Metadata(data []byte) (int, int, uint32, error) {
	var mvhd []byte
	var width, height int
	foundVideo := false
	err := walkMP4Boxes(data, func(kind string, payload []byte) error {
		if kind != "moov" {
			return nil
		}
		return walkMP4Boxes(payload, func(kind string, payload []byte) error {
			switch kind {
			case "mvhd":
				mvhd = payload
			case "trak":
				if foundVideo {
					return nil
				}
				w, h, video, err := parseMP4Track(payload)
				if err != nil {
					return err
				}
				if video {
					width, height, foundVideo = w, h, true
				}
			}
			return nil
		})
	})
	if err != nil {
		return 0, 0, 0, err
	}
	if !foundVideo {
		return 0, 0, 0, fmt.Errorf("MP4 has no video track")
	}
	seconds, err := parseMP4Duration(mvhd)
	if err != nil {
		return 0, 0, 0, err
	}
	return width, height, seconds, nil
}

func parseMP4Track(data []byte) (int, int, bool, error) {
	var tkhd []byte
	video := false
	err := walkMP4Boxes(data, func(kind string, payload []byte) error {
		switch kind {
		case "tkhd":
			tkhd = payload
		case "mdia":
			return walkMP4Boxes(payload, func(kind string, payload []byte) error {
				if kind != "hdlr" {
					return nil
				}
				if len(payload) < 12 {
					return fmt.Errorf("truncated MP4 handler box")
				}
				video = video || string(payload[8:12]) == "vide"
				return nil
			})
		}
		return nil
	})
	if err != nil || !video {
		return 0, 0, false, err
	}
	width, height, err := parseMP4TrackDimensions(tkhd)
	return width, height, true, err
}

func parseMP4TrackDimensions(payload []byte) (int, int, error) {
	if len(payload) < 1 {
		return 0, 0, fmt.Errorf("missing MP4 track header")
	}
	offset := 76 // Version 0 width, after the full-box header and matrix.
	if payload[0] == 1 {
		offset = 88
	} else if payload[0] != 0 {
		return 0, 0, fmt.Errorf("unsupported MP4 track header version %d", payload[0])
	}
	if len(payload) < offset+8 {
		return 0, 0, fmt.Errorf("truncated MP4 track header")
	}
	width := int(binary.BigEndian.Uint32(payload[offset:offset+4]) >> 16)
	height := int(binary.BigEndian.Uint32(payload[offset+4:offset+8]) >> 16)
	if width <= 0 || height <= 0 {
		return 0, 0, fmt.Errorf("invalid MP4 dimensions %dx%d", width, height)
	}
	return width, height, nil
}

func parseMP4Duration(payload []byte) (uint32, error) {
	if len(payload) < 4 {
		return 0, fmt.Errorf("missing MP4 movie header")
	}
	var timescale, duration uint64
	switch payload[0] {
	case 0:
		if len(payload) < 20 {
			return 0, fmt.Errorf("truncated MP4 movie header")
		}
		timescale = uint64(binary.BigEndian.Uint32(payload[12:16]))
		duration = uint64(binary.BigEndian.Uint32(payload[16:20]))
	case 1:
		if len(payload) < 32 {
			return 0, fmt.Errorf("truncated MP4 movie header")
		}
		timescale = uint64(binary.BigEndian.Uint32(payload[20:24]))
		duration = binary.BigEndian.Uint64(payload[24:32])
	default:
		return 0, fmt.Errorf("unsupported MP4 movie header version %d", payload[0])
	}
	if timescale == 0 {
		return 0, fmt.Errorf("invalid MP4 timescale")
	}
	seconds := duration / timescale
	if duration%timescale != 0 {
		seconds++
	}
	if seconds > uint64(^uint32(0)) {
		return 0, fmt.Errorf("MP4 duration is too large")
	}
	return uint32(seconds), nil
}

const maxVideoThumbnailSize = 1 << 20

type boundedMediaBuffer struct {
	data []byte
	max  int
}

func (b *boundedMediaBuffer) Write(p []byte) (int, error) {
	if len(p) > b.max-len(b.data) {
		return 0, fmt.Errorf("video thumbnail exceeds %d bytes", b.max)
	}
	b.data = append(b.data, p...)
	return len(p), nil
}

func extractVideoThumbnail(ctx context.Context, data []byte) ([]byte, int, int, error) {
	if ctx == nil {
		return nil, 0, 0, fmt.Errorf("nil thumbnail context")
	}
	ffmpeg, err := exec.LookPath("ffmpeg")
	if err != nil {
		return nil, 0, 0, fmt.Errorf("ffmpeg is unavailable: %w", err)
	}
	thumbCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(thumbCtx, ffmpeg,
		"-hide_banner", "-loglevel", "error",
		"-i", "pipe:0",
		"-frames:v", "1",
		"-vf", "scale='if(gt(iw,ih),min(960,iw),-2)':'if(gt(iw,ih),-2,min(960,ih))'",
		"-update", "1", "-c:v", "mjpeg", "-f", "image2", "pipe:1",
	)
	cmd.Stdin = bytes.NewReader(data)
	stdout := &boundedMediaBuffer{max: maxVideoThumbnailSize}
	cmd.Stdout = stdout
	cmd.Stderr = io.Discard
	if err = cmd.Run(); err != nil {
		return nil, 0, 0, fmt.Errorf("ffmpeg thumbnail extraction failed: %w", err)
	}
	cfg, err := jpeg.DecodeConfig(bytes.NewReader(stdout.data))
	if err != nil {
		return nil, 0, 0, fmt.Errorf("invalid JPEG thumbnail: %w", err)
	}
	if cfg.Width <= 0 || cfg.Height <= 0 {
		return nil, 0, 0, fmt.Errorf("invalid JPEG thumbnail dimensions")
	}
	return stdout.data, cfg.Width, cfg.Height, nil
}

func uploadVideoThumbnail(ctx context.Context, client encryptedMediaUploadClient, data []byte) *waMediaTransport.WAMediaTransport_Ancillary_Thumbnail {
	if client == nil {
		return nil
	}
	thumbData, width, height, err := extractVideoThumbnail(ctx, data)
	if err != nil {
		return nil
	}
	uploaded, err := client.Upload(ctx, thumbData, whatsmeow.MediaImage)
	if err != nil {
		return nil
	}
	return &waMediaTransport.WAMediaTransport_Ancillary_Thumbnail{
		DownloadableThumbnail: &waMediaTransport.WAMediaTransport_Ancillary_Thumbnail_DownloadableThumbnail{
			FileSHA256:        uploaded.FileSHA256,
			FileEncSHA256:     uploaded.FileEncSHA256,
			DirectPath:        &uploaded.DirectPath,
			MediaKey:          uploaded.MediaKey,
			MediaKeyTimestamp: proto.Int64(time.Now().Unix()),
			ObjectID:          &uploaded.ObjectID,
		},
		ThumbnailWidth:  proto.Uint32(uint32(width)),
		ThumbnailHeight: proto.Uint32(uint32(height)),
	}
}

// buildMediaTransport constructs a WAMediaTransport from an upload response.
func buildMediaTransport(uploaded whatsmeow.UploadResponse, data []byte, mimeType string, width, height int, isImage bool) *waMediaTransport.WAMediaTransport {
	w, h := clampTo400(width, height)
	if w == 0 && isImage {
		w, h = 400, 400
	}
	thumbnail := &waMediaTransport.WAMediaTransport_Ancillary_Thumbnail{
		ThumbnailWidth:  proto.Uint32(uint32(w)),
		ThumbnailHeight: proto.Uint32(uint32(h)),
	}
	fileLength := proto.Uint64(uint64(len(data)))
	return &waMediaTransport.WAMediaTransport{
		Integral: &waMediaTransport.WAMediaTransport_Integral{
			FileSHA256:        uploaded.FileSHA256,
			MediaKey:          uploaded.MediaKey,
			FileEncSHA256:     uploaded.FileEncSHA256,
			DirectPath:        &uploaded.DirectPath,
			MediaKeyTimestamp: proto.Int64(time.Now().Unix()),
		},
		Ancillary: &waMediaTransport.WAMediaTransport_Ancillary{
			FileLength: fileLength,
			Mimetype:   &mimeType,
			Thumbnail:  thumbnail,
			ObjectID:   &uploaded.ObjectID,
		},
	}
}

// clampTo400 scales dimensions down proportionally so neither exceeds 400.
func clampTo400(w, h int) (int, int) {
	if w > 400 {
		h = h * 400 / w
		w = 400
	}
	if h > 400 {
		w = w * 400 / h
		h = 400
	}
	return w, h
}

const pngHeader = "\x89PNG\r\n\x1a\n"

// trimPNGTrailer removes trailing data after the PNG IEND chunk.
// Messenger Android rejects PNGs with trailing bytes.
func trimPNGTrailer(data []byte) []byte {
	if !bytes.HasPrefix(data, []byte(pngHeader)) {
		return data
	}
	for pos := 8; pos+12 <= len(data); {
		length := int(binary.BigEndian.Uint32(data[pos : pos+4]))
		end := pos + 12 + length
		if end > len(data) || end <= pos || length < 0 {
			break
		}
		if string(data[pos+4:pos+8]) == "IEND" {
			if length != 0 {
				break
			}
			return data[:end]
		}
		pos = end
	}
	return data
}

// sanitizeFilename strips directory components and dangerous characters from a filename.
func sanitizeFilename(name string) string {
	// Strip any directory components
	name = filepath.Base(name)
	// Remove null bytes and control characters
	name = strings.Map(func(r rune) rune {
		if r < 32 || r == 127 {
			return -1
		}
		return r
	}, name)
	// Collapse leading dots to prevent hidden files / traversal
	name = strings.TrimLeft(name, ".")
	if name == "" {
		return "file"
	}
	// Limit length to something reasonable
	if len(name) > 255 {
		name = name[:255]
	}
	return name
}
