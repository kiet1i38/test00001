package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"image"
	"image/color"
	"image/jpeg"
	"image/png"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"google.golang.org/protobuf/proto"
)

// --- validateMediaFile tests ---

func TestValidateMediaFile_RegularFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.txt")
	if err := os.WriteFile(path, []byte("hello world"), 0o644); err != nil {
		t.Fatal(err)
	}

	data, mimeType, w, h, name, err := validateMediaFile(path, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if string(data) != "hello world" {
		t.Errorf("data mismatch: got %q", string(data))
	}
	if mimeType == "" {
		t.Error("mimeType should not be empty")
	}
	if w != 0 || h != 0 {
		t.Errorf("document should have 0x0 dimensions, got %dx%d", w, h)
	}
	if name != "test.txt" {
		t.Errorf("filename mismatch: got %q", name)
	}
}

func TestValidateMediaFile_NotRegular(t *testing.T) {
	dir := t.TempDir()
	_, _, _, _, _, err := validateMediaFile(dir, false)
	if err == nil {
		t.Error("expected error for directory")
	}
	if !strings.Contains(err.Error(), "not a regular file") {
		t.Errorf("unexpected error: %v", err)
	}
}

func TestValidateMediaFile_TooLarge(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "big.bin")
	// Create a sparse file slightly over 16 MiB
	f, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := f.Truncate(maxMediaSize + 1); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	_, _, _, _, _, err = validateMediaFile(path, false)
	if err == nil {
		t.Error("expected error for oversized file")
	}
	if !strings.Contains(err.Error(), "too large") {
		t.Errorf("unexpected error: %v", err)
	}
}

func TestValidateMediaFile_Empty(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "empty.bin")
	if err := os.WriteFile(path, []byte{}, 0o644); err != nil {
		t.Fatal(err)
	}

	_, _, _, _, _, err := validateMediaFile(path, false)
	if err == nil {
		t.Error("expected error for empty file")
	}
	if !strings.Contains(err.Error(), "empty") {
		t.Errorf("unexpected error: %v", err)
	}
}

func TestValidateMediaFile_NonExistent(t *testing.T) {
	_, _, _, _, _, err := validateMediaFile("/nonexistent/path/file.bin", false)
	if err == nil {
		t.Error("expected error for nonexistent file")
	}
}

func TestValidateMediaFile_JPEGImage(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.jpg")

	img := image.NewRGBA(image.Rect(0, 0, 100, 50))
	for x := 0; x < 100; x++ {
		for y := 0; y < 50; y++ {
			img.Set(x, y, color.RGBA{R: 255, A: 255})
		}
	}
	f, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := jpeg.Encode(f, img, nil); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	data, mimeType, w, h, name, err := validateMediaFile(path, true)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if mimeType != "image/jpeg" {
		t.Errorf("expected image/jpeg, got %q", mimeType)
	}
	if w != 100 || h != 50 {
		t.Errorf("expected 100x50, got %dx%d", w, h)
	}
	if len(data) == 0 {
		t.Error("data should not be empty")
	}
	if name != "test.jpg" {
		t.Errorf("filename mismatch: got %q", name)
	}
}

func TestValidateMediaFile_PNGImage(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.png")

	img := image.NewRGBA(image.Rect(0, 0, 80, 60))
	f, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := png.Encode(f, img); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	_, mimeType, w, h, _, err := validateMediaFile(path, true)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if mimeType != "image/png" {
		t.Errorf("expected image/png, got %q", mimeType)
	}
	if w != 80 || h != 60 {
		t.Errorf("expected 80x60, got %dx%d", w, h)
	}
}

func TestValidateMediaFile_NonImageAsImage(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.txt")
	if err := os.WriteFile(path, []byte("not an image"), 0o644); err != nil {
		t.Fatal(err)
	}

	_, _, _, _, _, err := validateMediaFile(path, true)
	if err == nil {
		t.Error("expected error for non-image as image")
	}
	if !strings.Contains(err.Error(), "unsupported image type") {
		t.Errorf("unexpected error: %v", err)
	}
}

func TestValidateMediaFile_GIFAsImage(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.gif")
	gifData := regularTestImage(t, "gif")
	if err := os.WriteFile(path, gifData, 0o644); err != nil {
		t.Fatal(err)
	}

	_, mimeType, width, height, _, err := validateMediaFile(path, true)
	if err != nil {
		t.Fatalf("GIF should be allowed regardless of the image flag: %v", err)
	}
	if mimeType != "image/gif" || width != 2 || height != 2 {
		t.Fatalf("unexpected GIF metadata: MIME=%q dimensions=%dx%d", mimeType, width, height)
	}
}

// --- sanitizeFilename tests ---

func TestSanitizeFilename(t *testing.T) {
	tests := []struct {
		input    string
		expected string
	}{
		{"normal.txt", "normal.txt"},
		{"../etc/passwd", "passwd"},
		{"../../etc/shadow", "shadow"},
		{"/abs/path/file.pdf", "file.pdf"},
		{"file\x00name.txt", "filename.txt"},
		{"file\x01name.txt", "filename.txt"},
		{"...hidden", "hidden"},
		{".", "file"},
		{"..", "file"},
		{"", "file"},
		{"   ", "   "},
		{"a" + strings.Repeat("b", 300), "a" + strings.Repeat("b", 254)},
		{"my document (final).pdf", "my document (final).pdf"},
	}
	for _, tc := range tests {
		got := sanitizeFilename(tc.input)
		if got != tc.expected {
			t.Errorf("sanitizeFilename(%q) = %q, want %q", tc.input, got, tc.expected)
		}
	}
}

// --- clampTo400 tests ---

func TestClampTo400(t *testing.T) {
	tests := []struct {
		w, h  int
		wantW int
		wantH int
	}{
		{100, 50, 100, 50},
		{400, 400, 400, 400},
		{800, 600, 400, 300},
		{200, 800, 100, 400},
		{1000, 1000, 400, 400},
		{0, 0, 0, 0},
		{500, 200, 400, 160},
	}
	for _, tc := range tests {
		gotW, gotH := clampTo400(tc.w, tc.h)
		if gotW != tc.wantW || gotH != tc.wantH {
			t.Errorf("clampTo400(%d, %d) = (%d, %d), want (%d, %d)",
				tc.w, tc.h, gotW, gotH, tc.wantW, tc.wantH)
		}
	}
}

// --- trimPNGTrailer tests ---

func TestTrimPNGTrailer_NoTrailer(t *testing.T) {
	// Valid minimal PNG without trailer
	pngData := []byte("\x89PNG\r\n\x1a\n")
	// IHDR chunk (length=13, type=IHDR)
	pngData = append(pngData, 0x00, 0x00, 0x00, 0x0D)
	pngData = append(pngData, "IHDR"...)
	pngData = append(pngData, make([]byte, 13)...) // data
	pngData = append(pngData, make([]byte, 4)...)  // CRC
	// IEND chunk (length=0, type=IEND)
	pngData = append(pngData, 0x00, 0x00, 0x00, 0x00)
	pngData = append(pngData, "IEND"...)
	pngData = append(pngData, make([]byte, 4)...) // CRC

	got := trimPNGTrailer(pngData)
	if !bytes.Equal(got, pngData) {
		t.Error("PNG without trailer should be unchanged")
	}
}

func TestTrimPNGTrailer_WithTrailer(t *testing.T) {
	pngData := []byte("\x89PNG\r\n\x1a\n")
	// IHDR chunk
	pngData = append(pngData, 0x00, 0x00, 0x00, 0x0D)
	pngData = append(pngData, "IHDR"...)
	pngData = append(pngData, make([]byte, 13)...)
	pngData = append(pngData, make([]byte, 4)...)
	// IEND chunk
	pngData = append(pngData, 0x00, 0x00, 0x00, 0x00)
	pngData = append(pngData, "IEND"...)
	pngData = append(pngData, make([]byte, 4)...)
	// Trailer junk
	pngData = append(pngData, []byte("TRAILING JUNK")...)

	got := trimPNGTrailer(pngData)
	if len(got) >= len(pngData) {
		t.Error("trailer should have been removed")
	}
	if bytes.HasSuffix(got, []byte("TRAILING JUNK")) {
		t.Error("trailer still present")
	}
}

func TestTrimPNGTrailer_NotPNG(t *testing.T) {
	data := []byte("not a png file at all")
	got := trimPNGTrailer(data)
	if !bytes.Equal(got, data) {
		t.Error("non-PNG data should be unchanged")
	}
}

// --- parseEncryptedMedia tests ---

func makeTestMediaTransport(mimeType string, fileLength uint64, width, height uint32) *waMediaTransport.WAMediaTransport {
	return &waMediaTransport.WAMediaTransport{
		Integral: &waMediaTransport.WAMediaTransport_Integral{
			FileSHA256:        []byte("file-sha256"),
			MediaKey:          []byte("media-key"),
			FileEncSHA256:     []byte("enc-sha256"),
			DirectPath:        proto.String("/fake/path"),
			MediaKeyTimestamp: proto.Int64(time.Now().Unix()),
		},
		Ancillary: &waMediaTransport.WAMediaTransport_Ancillary{
			FileLength: proto.Uint64(fileLength),
			Mimetype:   proto.String(mimeType),
			ObjectID:   proto.String("object-id"),
			Thumbnail: &waMediaTransport.WAMediaTransport_Ancillary_Thumbnail{
				ThumbnailWidth:  proto.Uint32(width),
				ThumbnailHeight: proto.Uint32(height),
			},
		},
	}
}

func makeTestImageMessage(t *testing.T, mimeType string, width, height uint32, fileLength uint64) *waConsumerApplication.ConsumerApplication {
	t.Helper()

	transport := makeTestMediaTransport(mimeType, fileLength, width, height)

	imageMsg := &waConsumerApplication.ConsumerApplication_ImageMessage{
		Caption: &waCommon.MessageText{},
	}
	if err := imageMsg.Set(&waMediaTransport.ImageTransport{
		Integral: &waMediaTransport.ImageTransport_Integral{Transport: transport},
		Ancillary: &waMediaTransport.ImageTransport_Ancillary{
			Width:  proto.Uint32(width),
			Height: proto.Uint32(height),
		},
	}); err != nil {
		t.Fatalf("failed to set image transport: %v", err)
	}

	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_ImageMessage{
						ImageMessage: imageMsg,
					},
				},
			},
		},
	}
}

func makeTestDocumentMessage(t *testing.T, fileName, mimeType string, fileLength uint64) *waConsumerApplication.ConsumerApplication {
	t.Helper()

	transport := makeTestMediaTransport(mimeType, fileLength, 0, 0)

	docMsg := &waConsumerApplication.ConsumerApplication_DocumentMessage{
		FileName: proto.String(fileName),
	}
	if err := docMsg.Set(&waMediaTransport.DocumentTransport{
		Integral:  &waMediaTransport.DocumentTransport_Integral{Transport: transport},
		Ancillary: &waMediaTransport.DocumentTransport_Ancillary{},
	}); err != nil {
		t.Fatalf("failed to set document transport: %v", err)
	}

	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_DocumentMessage{
						DocumentMessage: docMsg,
					},
				},
			},
		},
	}
}

func makeTestViewOnceImageMessage(t *testing.T, mimeType string, width, height uint32, fileLength uint64) *waConsumerApplication.ConsumerApplication {
	t.Helper()

	transport := makeTestMediaTransport(mimeType, fileLength, width, height)

	imageMsg := &waConsumerApplication.ConsumerApplication_ImageMessage{
		Caption: &waCommon.MessageText{},
	}
	if err := imageMsg.Set(&waMediaTransport.ImageTransport{
		Integral: &waMediaTransport.ImageTransport_Integral{Transport: transport},
		Ancillary: &waMediaTransport.ImageTransport_Ancillary{
			Width:  proto.Uint32(width),
			Height: proto.Uint32(height),
		},
	}); err != nil {
		t.Fatalf("failed to set image transport: %v", err)
	}

	viewOnce := &waConsumerApplication.ConsumerApplication_ViewOnceMessage{
		ViewOnceContent: &waConsumerApplication.ConsumerApplication_ViewOnceMessage_ImageMessage{
			ImageMessage: imageMsg,
		},
	}

	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_ViewOnceMessage{
						ViewOnceMessage: viewOnce,
					},
				},
			},
		},
	}
}

func makeTestTextMessage() *waConsumerApplication.ConsumerApplication {
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_MessageText{
						MessageText: &waCommon.MessageText{Text: proto.String("hello")},
					},
				},
			},
		},
	}
}

func TestParseEncryptedMedia_Image(t *testing.T) {
	msg := makeTestImageMessage(t, "image/jpeg", 800, 600, 12345)
	ref := parseEncryptedMedia(msg)
	if ref == nil {
		t.Fatal("expected mediaRef, got nil")
	}
	if !ref.Image {
		t.Error("expected Image=true")
	}
	if ref.Name != "image.jpg" {
		t.Errorf("expected name 'image.jpg', got %q", ref.Name)
	}
	if ref.integral == nil {
		t.Error("integral should not be nil")
	}
	if ref.mediaType != whatsmeow.MediaImage {
		t.Errorf("expected MediaImage, got %v", ref.mediaType)
	}
	if ref.advertisedSize != 12345 {
		t.Errorf("expected advertisedSize 12345, got %d", ref.advertisedSize)
	}
}

func TestParseEncryptedMedia_ImagePNG(t *testing.T) {
	msg := makeTestImageMessage(t, "image/png", 400, 400, 12345)
	ref := parseEncryptedMedia(msg)
	if ref == nil {
		t.Fatal("expected mediaRef, got nil")
	}
	if ref.Name != "image.png" {
		t.Errorf("expected name 'image.png', got %q", ref.Name)
	}
}

func TestParseEncryptedMedia_Document(t *testing.T) {
	msg := makeTestDocumentMessage(t, "report.pdf", "application/pdf", 12345)
	ref := parseEncryptedMedia(msg)
	if ref == nil {
		t.Fatal("expected mediaRef, got nil")
	}
	if ref.Image {
		t.Error("expected Image=false")
	}
	if ref.Name != "report.pdf" {
		t.Errorf("expected name 'report.pdf', got %q", ref.Name)
	}
	if ref.mediaType != whatsmeow.MediaDocument {
		t.Errorf("expected MediaDocument, got %v", ref.mediaType)
	}
}

func TestParseEncryptedMedia_DocumentNoName(t *testing.T) {
	msg := makeTestDocumentMessage(t, "", "application/octet-stream", 12345)
	ref := parseEncryptedMedia(msg)
	if ref == nil {
		t.Fatal("expected mediaRef, got nil")
	}
	if ref.Name != "file" {
		t.Errorf("expected name 'file', got %q", ref.Name)
	}
}

func TestParseEncryptedMedia_DocumentUnsafeName(t *testing.T) {
	msg := makeTestDocumentMessage(t, "../../etc/passwd", "text/plain", 12345)
	ref := parseEncryptedMedia(msg)
	if ref == nil {
		t.Fatal("expected mediaRef, got nil")
	}
	if ref.Name != "passwd" {
		t.Errorf("expected sanitized name 'passwd', got %q", ref.Name)
	}
}

func TestParseEncryptedMedia_TextMessage(t *testing.T) {
	msg := makeTestTextMessage()
	ref := parseEncryptedMedia(msg)
	if ref != nil {
		t.Errorf("expected nil for text message, got %+v", ref)
	}
}

func TestParseEncryptedMedia_NilMessage(t *testing.T) {
	ref := parseEncryptedMedia(nil)
	if ref != nil {
		t.Errorf("expected nil for nil message, got %+v", ref)
	}
}

func TestParseEncryptedMedia_EmptyPayload(t *testing.T) {
	msg := &waConsumerApplication.ConsumerApplication{}
	ref := parseEncryptedMedia(msg)
	if ref != nil {
		t.Errorf("expected nil for empty payload, got %+v", ref)
	}
}

func TestParseEncryptedMedia_ViewOnceRejected(t *testing.T) {
	msg := makeTestViewOnceImageMessage(t, "image/jpeg", 800, 600, 12345)
	ref := parseEncryptedMedia(msg)
	if ref != nil {
		t.Errorf("expected nil for ViewOnce message (ephemeral content must not be saved), got %+v", ref)
	}
}

func TestParseEncryptedMedia_OversizedImageRejected(t *testing.T) {
	msg := makeTestImageMessage(t, "image/jpeg", 800, 600, uint64(maxMediaSize)+1)
	ref := parseEncryptedMedia(msg)
	if ref != nil {
		t.Errorf("expected nil for oversized advertised image, got %+v", ref)
	}
}

func TestParseEncryptedMedia_OversizedDocumentRejected(t *testing.T) {
	msg := makeTestDocumentMessage(t, "big.pdf", "application/pdf", uint64(maxMediaSize)+1)
	ref := parseEncryptedMedia(msg)
	if ref != nil {
		t.Errorf("expected nil for oversized advertised document, got %+v", ref)
	}
}

func TestParseEncryptedMedia_ExactlyMaxSizeAccepted(t *testing.T) {
	msg := makeTestImageMessage(t, "image/jpeg", 800, 600, uint64(maxMediaSize))
	ref := parseEncryptedMedia(msg)
	if ref == nil {
		t.Fatal("expected mediaRef for exactly max size, got nil")
	}
	if ref.advertisedSize != uint64(maxMediaSize) {
		t.Errorf("expected advertisedSize %d, got %d", maxMediaSize, ref.advertisedSize)
	}
}

// --- mediaRef.Download tests ---

func TestMediaRefDownload_NilRef(t *testing.T) {
	var ref *mediaRef
	_, err := ref.Download(context.Background(), nil)
	if err == nil {
		t.Error("expected error for nil mediaRef")
	}
}

func TestMediaRefDownload_NilIntegral(t *testing.T) {
	ref := &mediaRef{Name: "test", Image: true}
	_, err := ref.Download(context.Background(), nil)
	if err == nil {
		t.Error("expected error for nil integral")
	}
	if !strings.Contains(err.Error(), "no transport integral") {
		t.Errorf("unexpected error: %v", err)
	}
}

func TestMediaRefDownload_OversizedAdvertised(t *testing.T) {
	ref := &mediaRef{
		Name:           "test",
		Image:          true,
		integral:       &waMediaTransport.WAMediaTransport_Integral{},
		advertisedSize: uint64(maxMediaSize) + 1,
	}
	_, err := ref.Download(context.Background(), nil)
	if err == nil {
		t.Error("expected error for oversized advertised download")
	}
	if !strings.Contains(err.Error(), "exceeds limit") {
		t.Errorf("unexpected error: %v", err)
	}
}

// --- buildMediaTransport tests ---

func TestBuildMediaTransport_Image(t *testing.T) {
	uploaded := whatsmeow.UploadResponse{
		URL:           "https://example.com/media",
		DirectPath:    "/path/to/media",
		ObjectID:      "object-123",
		MediaKey:      []byte("key"),
		FileEncSHA256: []byte("enc-sha"),
		FileSHA256:    []byte("file-sha"),
		FileLength:    1024,
	}
	data := []byte("fake image data")
	transport := buildMediaTransport(uploaded, data, "image/jpeg", 800, 600, true)

	if transport.GetIntegral().GetDirectPath() != "/path/to/media" {
		t.Errorf("DirectPath mismatch: %q", transport.GetIntegral().GetDirectPath())
	}
	if transport.GetAncillary().GetMimetype() != "image/jpeg" {
		t.Errorf("Mimetype mismatch: %q", transport.GetAncillary().GetMimetype())
	}
	if transport.GetAncillary().GetObjectID() != "object-123" {
		t.Errorf("ObjectID mismatch: %q", transport.GetAncillary().GetObjectID())
	}
	if transport.GetAncillary().GetFileLength() != uint64(len(data)) {
		t.Errorf("FileLength mismatch: %d", transport.GetAncillary().GetFileLength())
	}
	// Thumbnail should be clamped to 400x300
	thumb := transport.GetAncillary().GetThumbnail()
	if thumb.GetThumbnailWidth() != 400 || thumb.GetThumbnailHeight() != 300 {
		t.Errorf("Thumbnail dims: got %dx%d, want 400x300",
			thumb.GetThumbnailWidth(), thumb.GetThumbnailHeight())
	}
}

func TestBuildMediaTransport_Document(t *testing.T) {
	uploaded := whatsmeow.UploadResponse{
		DirectPath: "/path/to/doc",
		ObjectID:   "obj-456",
		MediaKey:   []byte("key"),
	}
	data := []byte("fake document data")
	transport := buildMediaTransport(uploaded, data, "application/pdf", 0, 0, false)

	thumb := transport.GetAncillary().GetThumbnail()
	if thumb.GetThumbnailWidth() != 0 || thumb.GetThumbnailHeight() != 0 {
		t.Errorf("document thumbnail should be 0x0, got %dx%d",
			thumb.GetThumbnailWidth(), thumb.GetThumbnailHeight())
	}
}

func TestBuildMediaTransport_ImageZeroDims(t *testing.T) {
	uploaded := whatsmeow.UploadResponse{
		DirectPath: "/path",
		ObjectID:   "obj",
	}
	transport := buildMediaTransport(uploaded, []byte("data"), "image/png", 0, 0, true)
	thumb := transport.GetAncillary().GetThumbnail()
	// When image has zero dims, should default to 400x400
	if thumb.GetThumbnailWidth() != 400 || thumb.GetThumbnailHeight() != 400 {
		t.Errorf("zero-dim image thumbnail: got %dx%d, want 400x400",
			thumb.GetThumbnailWidth(), thumb.GetThumbnailHeight())
	}
}

func mediaTestBox(kind string, payload []byte) []byte {
	box := make([]byte, 8+len(payload))
	binary.BigEndian.PutUint32(box[:4], uint32(len(box)))
	copy(box[4:8], kind)
	copy(box[8:], payload)
	return box
}

func mediaTestBoxes(boxes ...[]byte) []byte {
	return bytes.Join(boxes, nil)
}

func mediaTestFTYP(majorBrand string) []byte {
	payload := make([]byte, 16)
	copy(payload[:4], majorBrand)
	copy(payload[8:12], majorBrand)
	copy(payload[12:16], "avc1")
	return mediaTestBox("ftyp", payload)
}

func mediaTestMP4(majorBrand string, width, height, timescale, duration uint32) []byte {
	mvhd := make([]byte, 20)
	binary.BigEndian.PutUint32(mvhd[12:16], timescale)
	binary.BigEndian.PutUint32(mvhd[16:20], duration)
	tkhd := make([]byte, 84)
	binary.BigEndian.PutUint32(tkhd[76:80], width<<16)
	binary.BigEndian.PutUint32(tkhd[80:84], height<<16)
	hdlr := make([]byte, 12)
	copy(hdlr[8:12], "vide")
	trak := mediaTestBox("trak", mediaTestBoxes(
		mediaTestBox("tkhd", tkhd),
		mediaTestBox("mdia", mediaTestBox("hdlr", hdlr)),
	))
	moov := mediaTestBox("moov", mediaTestBoxes(mediaTestBox("mvhd", mvhd), trak))
	return mediaTestBoxes(mediaTestFTYP(majorBrand), moov, mediaTestBox("mdat", []byte{0, 0, 0, 0}))
}

func TestDetectMediaKindFromContent(t *testing.T) {
	gif87a := regularTestImage(t, "gif")
	copy(gif87a[:6], "GIF87a")
	compatibleHEIC := mediaTestMP4("isom", 640, 360, 1000, 2500)
	copy(compatibleHEIC[20:24], "heic")
	tests := []struct {
		name string
		data []byte
		want mediaKind
	}{
		{name: "GIF89a", data: regularTestImage(t, "gif"), want: mediaKindGIF},
		{name: "GIF87a", data: gif87a, want: mediaKindGIF},
		{name: "MP4", data: mediaTestMP4("isom", 640, 360, 1000, 2500), want: mediaKindVideo},
		{name: "JPEG", data: regularTestImage(t, "jpeg"), want: mediaKindImage},
		{name: "PNG", data: regularTestImage(t, "png"), want: mediaKindImage},
		{name: "HEIC major brand", data: mediaTestMP4("heic", 640, 360, 1000, 2500), want: mediaKindDocument},
		{name: "HEIC compatible brand", data: compatibleHEIC, want: mediaKindDocument},
		{name: "AVIF", data: mediaTestMP4("avif", 640, 360, 1000, 2500), want: mediaKindDocument},
		{name: "M4A", data: mediaTestMP4("M4A ", 640, 360, 1000, 2500), want: mediaKindDocument},
		{name: "text", data: []byte("plain text"), want: mediaKindDocument},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			if got := detectMediaKind(test.data); got != test.want {
				t.Fatalf("detectMediaKind() = %v, want %v", got, test.want)
			}
		})
	}
}

func TestInspectMediaRegardlessOfImageFlag(t *testing.T) {
	mp4 := mediaTestMP4("isom", 640, 360, 1000, 2500)
	gifData := regularTestImage(t, "gif")
	for _, imageFlag := range []bool{false, true} {
		info, err := inspectMedia(mp4, imageFlag)
		if err != nil || info.kind != mediaKindVideo || info.mimeType != "video/mp4" ||
			info.width != 640 || info.height != 360 || info.seconds != 3 {
			t.Errorf("MP4 with image=%t: info=%+v err=%v", imageFlag, info, err)
		}
		info, err = inspectMedia(gifData, imageFlag)
		if err != nil || info.kind != mediaKindGIF || info.mimeType != "image/gif" || info.width != 2 || info.height != 2 {
			t.Errorf("GIF with image=%t: info=%+v err=%v", imageFlag, info, err)
		}
	}
	if info, err := inspectMedia(regularTestImage(t, "jpeg"), false); err != nil || info.kind != mediaKindDocument {
		t.Errorf("JPEG with image=false should remain a document: info=%+v err=%v", info, err)
	}
	if info, err := inspectMedia(regularTestImage(t, "jpeg"), true); err != nil || info.kind != mediaKindImage {
		t.Errorf("JPEG with image=true should remain an image: info=%+v err=%v", info, err)
	}
	if _, err := inspectMedia([]byte("plain text"), true); err == nil {
		t.Error("other content with image=true should fail")
	}
}

func TestParseMP4MetadataRoundsDurationUp(t *testing.T) {
	width, height, seconds, err := parseMP4Metadata(mediaTestMP4("isom", 640, 360, 1000, 2500))
	if err != nil {
		t.Fatalf("parseMP4Metadata: %v", err)
	}
	if width != 640 || height != 360 || seconds != 3 {
		t.Fatalf("got %dx%d, %ds; want 640x360, 3s", width, height, seconds)
	}
}

func TestMP4DimensionFailureFallsBackToDocument(t *testing.T) {
	data := mediaTestBoxes(mediaTestFTYP("isom"), mediaTestBox("moov", nil))
	info, err := inspectMedia(data, true)
	if err != nil {
		t.Fatalf("dimension fallback returned an error: %v", err)
	}
	if info.kind != mediaKindDocument || info.width != 0 || info.height != 0 {
		t.Fatalf("unexpected fallback info: %+v", info)
	}
}

func TestMP4ParserMalformedAndTruncatedNeverPanics(t *testing.T) {
	valid := mediaTestMP4("isom", 640, 360, 1000, 2500)
	for length := 0; length < len(valid); length++ {
		_, _, _, _ = parseMP4Metadata(valid[:length])
		_ = detectMediaKind(valid[:length])
	}
	malformed := [][]byte{
		{0, 0, 0, 4, 'f', 't', 'y', 'p'},
		{0, 0, 0, 1, 'f', 't', 'y', 'p'},
		{0, 0, 0, 0xff, 'f', 't', 'y', 'p'},
		mediaTestBox("moov", []byte{0, 0, 0}),
	}
	for _, data := range malformed {
		_, _, _, _ = parseMP4Metadata(data)
		_ = detectMediaKind(data)
	}
}

func TestBuildEncryptedMediaContentGIF(t *testing.T) {
	data := regularTestImage(t, "gif")
	info, err := inspectMedia(data, true)
	if err != nil {
		t.Fatal(err)
	}
	uploaded := whatsmeow.UploadResponse{StreamingSidecar: []byte("not-for-gif")}
	transport := buildMediaTransport(uploaded, data, info.mimeType, info.width, info.height, false)
	content, err := buildEncryptedMediaContent(info, "animation.gif", transport, uploaded)
	if err != nil {
		t.Fatalf("buildEncryptedMediaContent: %v", err)
	}
	videoMsg := content.GetVideoMessage()
	if videoMsg == nil {
		t.Fatal("GIF was not encoded as a VideoMessage")
	}
	decoded, err := videoMsg.Decode()
	if err != nil {
		t.Fatalf("decode video transport: %v", err)
	}
	ancillary := decoded.GetAncillary()
	if !ancillary.GetGifPlayback() || ancillary.GetIsHd() || ancillary.GetWidth() != 2 || ancillary.GetHeight() != 2 {
		t.Errorf("unexpected GIF ancillary: %+v", ancillary)
	}
	if len(ancillary.GetSidecar()) != 0 || ancillary.Seconds != nil {
		t.Errorf("GIF unexpectedly has video-only fields: %+v", ancillary)
	}
	if transport.GetAncillary().GetMimetype() != "image/gif" || transport.Ancillary.FileLength == nil {
		t.Errorf("unexpected GIF transport: %+v", transport.GetAncillary())
	}
}

func TestBuildEncryptedMediaContentVideo(t *testing.T) {
	data := mediaTestMP4("isom", 640, 360, 1000, 2500)
	info, err := inspectMedia(data, false)
	if err != nil {
		t.Fatal(err)
	}
	uploaded := whatsmeow.UploadResponse{StreamingSidecar: []byte("sidecar")}
	transport := buildMediaTransport(uploaded, data, info.mimeType, info.width, info.height, false)
	transport.Ancillary.FileLength = nil
	content, err := buildEncryptedMediaContent(info, "video.mp4", transport, uploaded)
	if err != nil {
		t.Fatalf("buildEncryptedMediaContent: %v", err)
	}
	decoded, err := content.GetVideoMessage().Decode()
	if err != nil {
		t.Fatalf("decode video transport: %v", err)
	}
	ancillary := decoded.GetAncillary()
	if ancillary.GetGifPlayback() || ancillary.GetIsHd() || ancillary.GetSeconds() != 3 ||
		ancillary.GetWidth() != 640 || ancillary.GetHeight() != 360 || !bytes.Equal(ancillary.GetSidecar(), uploaded.StreamingSidecar) {
		t.Errorf("unexpected video ancillary: %+v", ancillary)
	}
}

func makeTestVideoMessage(t *testing.T, mimeType string, gifPlayback bool, fileLength uint64) *waConsumerApplication.ConsumerApplication {
	t.Helper()
	transport := makeTestMediaTransport(mimeType, fileLength, 640, 360)
	videoMsg := &waConsumerApplication.ConsumerApplication_VideoMessage{Caption: &waCommon.MessageText{}}
	if err := videoMsg.Set(&waMediaTransport.VideoTransport{
		Integral: &waMediaTransport.VideoTransport_Integral{Transport: transport},
		Ancillary: &waMediaTransport.VideoTransport_Ancillary{
			Width:       proto.Uint32(640),
			Height:      proto.Uint32(360),
			GifPlayback: proto.Bool(gifPlayback),
		},
	}); err != nil {
		t.Fatalf("failed to set video transport: %v", err)
	}
	return &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_VideoMessage{VideoMessage: videoMsg},
				},
			},
		},
	}
}

func TestParseEncryptedMediaVideo(t *testing.T) {
	tests := []struct {
		name        string
		mimeType    string
		gifPlayback bool
		wantName    string
	}{
		{name: "video", mimeType: "video/mp4", wantName: "video.mp4"},
		{name: "GIF", mimeType: "image/gif", gifPlayback: true, wantName: "animation.gif"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			ref := parseEncryptedMedia(makeTestVideoMessage(t, test.mimeType, test.gifPlayback, 12345))
			if ref == nil {
				t.Fatal("expected video mediaRef, got nil")
			}
			if ref.Name != test.wantName || ref.Image || ref.mediaType != whatsmeow.MediaVideo ||
				ref.integral == nil || ref.advertisedSize != 12345 {
				t.Errorf("unexpected video ref: %+v", ref)
			}
		})
	}
}

func TestParseEncryptedMediaOversizedVideoRejected(t *testing.T) {
	msg := makeTestVideoMessage(t, "video/mp4", false, uint64(maxMediaSize)+1)
	if ref := parseEncryptedMedia(msg); ref != nil {
		t.Fatalf("expected oversized video to be rejected, got %+v", ref)
	}
}
