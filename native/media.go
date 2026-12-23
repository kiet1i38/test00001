package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"fmt"
	"image"
	_ "image/jpeg"
	_ "image/png"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

// maxMediaSize is the maximum allowed file size for media transfers (16 MiB).
const maxMediaSize = 16 * 1024 * 1024

// mediaRef represents a parsed incoming media message (image or document).
// It holds the transport metadata needed to download the encrypted payload.
type mediaRef struct {
	Name  string
	Image bool

	integral       *waMediaTransport.WAMediaTransport_Integral
	mediaType      whatsmeow.MediaType
	advertisedSize uint64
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

// sendEncryptedMedia uploads a local file as encrypted media and sends it to the given JID.
// When image is true, the file must be a JPEG or PNG image; otherwise it is sent as a
// generic document. Returns the server-assigned message ID on success.
func sendEncryptedMedia(ctx context.Context, client *whatsmeow.Client, jid types.JID, path string, isImage bool) (string, error) {
	data, mimeType, width, height, fileName, err := validateMediaFile(path, isImage)
	if err != nil {
		return "", fmt.Errorf("invalid media file: %w", err)
	}

	mediaType := whatsmeow.MediaDocument
	if isImage {
		mediaType = whatsmeow.MediaImage
	}

	uploaded, err := client.Upload(ctx, data, mediaType)
	if err != nil {
		return "", fmt.Errorf("failed to upload media: %w", err)
	}

	transport := buildMediaTransport(uploaded, data, mimeType, width, height, isImage)

	content := &waConsumerApplication.ConsumerApplication_Content{}
	if isImage {
		imageMsg := &waConsumerApplication.ConsumerApplication_ImageMessage{
			Caption: &waCommon.MessageText{},
		}
		if err := imageMsg.Set(&waMediaTransport.ImageTransport{
			Integral: &waMediaTransport.ImageTransport_Integral{
				Transport: transport,
			},
			Ancillary: &waMediaTransport.ImageTransport_Ancillary{
				Height: proto.Uint32(uint32(height)),
				Width:  proto.Uint32(uint32(width)),
			},
		}); err != nil {
			return "", fmt.Errorf("failed to encode image transport: %w", err)
		}
		content.Content = &waConsumerApplication.ConsumerApplication_Content_ImageMessage{ImageMessage: imageMsg}
	} else {
		docMsg := &waConsumerApplication.ConsumerApplication_DocumentMessage{
			FileName: &fileName,
		}
		if err := docMsg.Set(&waMediaTransport.DocumentTransport{
			Integral: &waMediaTransport.DocumentTransport_Integral{
				Transport: transport,
			},
			Ancillary: &waMediaTransport.DocumentTransport_Ancillary{},
		}); err != nil {
			return "", fmt.Errorf("failed to encode document transport: %w", err)
		}
		content.Content = &waConsumerApplication.ConsumerApplication_Content_DocumentMessage{DocumentMessage: docMsg}
	}

	consumerApp := &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: content,
			},
		},
		Metadata: nil,
	}

	messageID := makeEncryptedMessageID(methods.GenerateEpochID())
	resp, err := client.SendFBMessage(
		ctx,
		jid,
		consumerApp,
		&waMsgApplication.MessageApplication_Metadata{},
		whatsmeow.SendRequestExtra{ID: messageID},
	)
	if err != nil {
		return "", fmt.Errorf("failed to send media message: %w", err)
	}
	return string(resp.ID), nil
}

// parseEncryptedMedia extracts media metadata from an incoming ConsumerApplication message.
// Returns nil if the message does not contain a supported media payload (image or document).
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
	return &mediaRef{
		Name:           sanitizeFilename(name),
		Image:          true,
		integral:       integral,
		mediaType:      whatsmeow.MediaImage,
		advertisedSize: advertisedSize,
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
		Name:           sanitizeFilename(name),
		Image:          false,
		integral:       integral,
		mediaType:      whatsmeow.MediaDocument,
		advertisedSize: advertisedSize,
	}
}

// validateMediaFile reads and validates a local file for media transfer.
// It enforces: regular file, size <= 16 MiB, and for images: JPEG/PNG format.
// Returns the file data, detected MIME type, image dimensions (0,0 for documents),
// and the sanitized filename.
func validateMediaFile(path string, isImage bool) (data []byte, mimeType string, width, height int, fileName string, err error) {
	info, err := os.Stat(path)
	if err != nil {
		return nil, "", 0, 0, "", fmt.Errorf("cannot stat file: %w", err)
	}
	if !info.Mode().IsRegular() {
		return nil, "", 0, 0, "", fmt.Errorf("not a regular file: %s", path)
	}
	if info.Size() > maxMediaSize {
		return nil, "", 0, 0, "", fmt.Errorf("file too large: %d bytes (max %d)", info.Size(), maxMediaSize)
	}
	if info.Size() == 0 {
		return nil, "", 0, 0, "", fmt.Errorf("file is empty: %s", path)
	}

	f, err := os.Open(path)
	if err != nil {
		return nil, "", 0, 0, "", fmt.Errorf("cannot open file: %w", err)
	}
	defer f.Close()

	// Bound the read to maxMediaSize+1 to guard against TOCTOU (file growing between stat and read).
	data, err = io.ReadAll(io.LimitReader(f, maxMediaSize+1))
	if err != nil {
		return nil, "", 0, 0, "", fmt.Errorf("cannot read file: %w", err)
	}
	if len(data) > maxMediaSize {
		return nil, "", 0, 0, "", fmt.Errorf("file too large: exceeds %d bytes", maxMediaSize)
	}

	fileName = sanitizeFilename(filepath.Base(path))

	mimeType = http.DetectContentType(data)

	if isImage {
		switch mimeType {
		case "image/jpeg", "image/png":
			// OK
		default:
			return nil, "", 0, 0, "", fmt.Errorf("unsupported image type %q: only JPEG and PNG are allowed", mimeType)
		}
		if mimeType == "image/png" {
			data = trimPNGTrailer(data)
		}
		cfg, _, err := image.DecodeConfig(bytes.NewReader(data))
		if err != nil {
			return nil, "", 0, 0, "", fmt.Errorf("cannot decode image config: %w", err)
		}
		width, height = cfg.Width, cfg.Height
		if width <= 0 || height <= 0 {
			return nil, "", 0, 0, "", fmt.Errorf("invalid image dimensions: %dx%d", width, height)
		}
	}

	return data, mimeType, width, height, fileName, nil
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
