package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"image/gif"
	"image/jpeg"
	"image/png"
	"io"
	"mime"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/httpclient"
	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/mautrix-meta/pkg/messagix/useragent"
)

const (
	regularMaxFileSize      int64 = 16 << 20
	regularMaxFilenameBytes       = 255
	regularMaxRedirects           = 5
	regularDownloadTimeout        = 45 * time.Second
	regularSendWaitTimeout        = 15 * time.Second
)

type regularAttachment struct {
	ThreadID  int64
	MessageID string
	Name      string
	Image     bool
	Kind      string
	MimeType  string
	Size      int64
	Width     int64
	Height    int64

	id   string
	urls []string
}

// regularXMALinkInfo holds the title and URL extracted from XMA attachment
// rows for enriching a regular chat message's text.
type regularXMALinkInfo struct {
	title string
	url   string
}

// regularXMALinks extracts link info from LSInsertXmaAttachment and
// LSInsertAttachmentCta rows, keyed by message reference. Every CTA row of an
// attachment is kept, so an unusable first CTA (for example a messenger://
// URL) cannot hide a later http/https one. The first usable URL wins
// (nativeURL then actionURL), with Facebook redirects unwrapped and fbclid
// stripped. When no CTA matches the XMA attachment, CTAs of the same message
// reference are tried before the XMA row's own actionURL.
func regularXMALinks(tbl *table.LSTable) map[messageRef]regularXMALinkInfo {
	if tbl == nil {
		return nil
	}

	ctasByAttachment := make(map[string][]*table.LSInsertAttachmentCta)
	ctasByMessage := make(map[messageRef][]*table.LSInsertAttachmentCta)
	for _, cta := range tbl.LSInsertAttachmentCta {
		if cta == nil {
			continue
		}
		if cta.AttachmentFbid != "" {
			ctasByAttachment[cta.AttachmentFbid] = append(ctasByAttachment[cta.AttachmentFbid], cta)
		}
		if cta.ThreadKey > 0 && cta.MessageId != "" {
			key := messageRef{threadID: cta.ThreadKey, id: cta.MessageId}
			ctasByMessage[key] = append(ctasByMessage[key], cta)
		}
	}

	result := make(map[messageRef]regularXMALinkInfo)
	for _, xma := range tbl.LSInsertXmaAttachment {
		if xma == nil || xma.MessageId == "" || xma.ThreadKey <= 0 {
			continue
		}
		key := messageRef{threadID: xma.ThreadKey, id: xma.MessageId}

		title := sanitizeXMATitle(xma.TitleText)
		link := regularXMACtaLink(ctasByAttachment[xma.AttachmentFbid])
		if link == "" {
			link = regularXMACtaLink(ctasByMessage[key])
		}
		if link == "" {
			link = normalizeXMALink(xma.ActionUrl)
		}

		if title == "" && link == "" {
			continue
		}

		// Merge with any existing info for this message (prefer non-empty).
		if existing, ok := result[key]; ok {
			if title == "" {
				title = existing.title
			}
			if link == "" {
				link = existing.url
			}
		}
		result[key] = regularXMALinkInfo{title: title, url: link}
	}
	return result
}

// regularXMACtaLink returns the first usable http/https CTA URL, preferring
// nativeURL over actionURL on each CTA in row order.
func regularXMACtaLink(ctas []*table.LSInsertAttachmentCta) string {
	for _, cta := range ctas {
		if cta == nil {
			continue
		}
		for _, candidate := range []string{cta.NativeUrl, cta.ActionUrl} {
			if link := normalizeXMALink(candidate); link != "" {
				return link
			}
		}
	}
	return ""
}

type regularAttachmentKey struct {
	threadID     int64
	messageID    string
	attachmentID string
	url          string
}

type regularLargePreview struct {
	url           string
	width, height int64
}

func regularLargePreviews(tbl *table.LSTable) map[regularAttachmentKey]regularLargePreview {
	if tbl == nil {
		return nil
	}
	previews := make(map[regularAttachmentKey]regularLargePreview)
	for _, row := range tbl.LSUpdateExtraAttachmentColumns {
		if row == nil || row.ThreadKey <= 0 || row.MessageID == "" || row.AttachmentFBID == "" {
			continue
		}
		width, height := validatedAttachmentDimensions(row.PreviewWidthLarge, row.PreviewHeightLarge)
		key := regularAttachmentKey{threadID: row.ThreadKey, messageID: row.MessageID, attachmentID: row.AttachmentFBID}
		previews[key] = regularLargePreview{url: row.PreviewURLLarge, width: width, height: height}
	}
	return previews
}

func regularSameAspectRatio(aWidth, aHeight, bWidth, bHeight int64) bool {
	aWidth, aHeight = validatedAttachmentDimensions(aWidth, aHeight)
	bWidth, bHeight = validatedAttachmentDimensions(bWidth, bHeight)
	return aWidth != 0 && bWidth != 0 && aWidth*bHeight == bWidth*aHeight
}

func regularDimensionPair(width, height int64) (int64, int64, bool) {
	width, height = validatedAttachmentDimensions(width, height)
	return width, height, width != 0
}

func regularPreferredPreviewDimensions(width, height int64, large regularLargePreview) (int64, int64) {
	width, height, ok := regularDimensionPair(width, height)
	largeWidth, largeHeight, largeOK := regularDimensionPair(large.width, large.height)
	if !ok {
		if largeOK {
			return largeWidth, largeHeight
		}
		return 0, 0
	}
	if !largeOK {
		return width, height
	}
	if regularSameAspectRatio(width, height, largeWidth, largeHeight) ||
		width == height && largeWidth != largeHeight {
		return largeWidth, largeHeight
	}
	return width, height
}

// regularDimensionsForDownload chooses metadata for the first trusted URL.
// Preview dimensions are only a proxy for a playable/original URL when no
// conflicting aspect ratio is present; a square preview never wins over a
// non-square alternative. The table version used here has no original size
// fields, so an ambiguous proxy is deliberately left unknown.
func regularDimensionsForDownload(
	rawURLs []string,
	previewURLs []string,
	previewWidth, previewHeight int64,
	largePreview regularLargePreview,
) (int64, int64) {
	urls := regularTrustedURLs(rawURLs)
	if len(urls) == 0 {
		return 0, 0
	}
	first := urls[0]
	previewW, previewH, previewOK := regularDimensionPair(previewWidth, previewHeight)
	largeW, largeH, largeOK := regularDimensionPair(largePreview.width, largePreview.height)
	matches := func(candidates []string) bool {
		for _, candidate := range candidates {
			if candidate != "" && candidate == first {
				return true
			}
		}
		return false
	}
	if largePreview.url != "" && matches([]string{largePreview.url}) {
		if largeOK {
			return largeW, largeH
		}
		return 0, 0
	}
	if matches(previewURLs) {
		return regularPreferredPreviewDimensions(previewWidth, previewHeight, largePreview)
	}
	// The first URL is playable/original (or an image URL without its own
	// dimensions). Use a preview only as an aspect-ratio proxy.
	switch {
	case previewOK && largeOK:
		if regularSameAspectRatio(previewW, previewH, largeW, largeH) {
			return largeW, largeH
		}
		if previewW == previewH && largeW != largeH {
			return largeW, largeH
		}
		if largeW == largeH && previewW != previewH {
			return previewW, previewH
		}
		return 0, 0
	case largeOK:
		return largeW, largeH
	case previewOK:
		return previewW, previewH
	default:
		return 0, 0
	}
}

func sendRegularMedia(ctx context.Context, client *messagix.Client, threadID int64, path string, image bool) (string, error) {
	if ctx == nil {
		return "", fmt.Errorf("regular media: nil context")
	}
	if client == nil {
		return "", fmt.Errorf("regular media: nil client")
	}
	if threadID <= 0 {
		return "", fmt.Errorf("regular media: invalid thread ID %d", threadID)
	}
	platform := client.GetPlatform()
	if !platform.IsMessenger() || platform.IsMessengerLite() {
		return "", fmt.Errorf("regular media: platform %q does not support web Lightspeed uploads", platform.String())
	}
	httpClient := client.GetHTTP()
	if httpClient == nil {
		return "", fmt.Errorf("regular media: client has no HTTP client")
	}

	filename, mimeType, data, err := regularReadUpload(path, image)
	if err != nil {
		return "", err
	}
	upload, err := httpClient.SendMercuryUploadRequest(ctx, threadID, &httpclient.MercuryUploadMedia{
		Filename:  filename,
		MimeType:  mimeType,
		MediaData: data,
	})
	if err != nil {
		return "", fmt.Errorf("regular media upload failed: %w", err)
	}
	if upload == nil || upload.Payload.RealMetadata == nil {
		return "", fmt.Errorf("regular media upload returned no metadata")
	}
	attachmentID := upload.Payload.RealMetadata.GetFbId()
	if attachmentID == 0 {
		return "", fmt.Errorf("regular media upload returned no attachment ID")
	}

	otid := methods.GenerateEpochID()
	task := &socket.SendMessageTask{
		ThreadId:         threadID,
		Otid:             otid,
		Source:           table.MESSENGER_INBOX_IN_THREAD,
		InitiatingSource: table.FACEBOOK_INBOX,
		SendType:         table.MEDIA,
		AttachmentFBIds:  []int64{attachmentID},
		SyncGroup:        1,
	}
	if err = client.WaitUntilCanSendMessages(ctx, regularSendWaitTimeout); err != nil {
		return "", fmt.Errorf("regular media: uploaded but could not send: %w", err)
	}
	response, err := client.ExecuteTasks(ctx, task)
	if err != nil {
		return "", fmt.Errorf("regular media send failed; delivery is unknown: %w", err)
	}
	if response != nil {
		client.PostHandlePublishResponse(response)
	}
	return regularConfirmedMessageID(response, otid)
}

func regularReadUpload(filePath string, image bool) (string, string, []byte, error) {
	file, err := os.Open(filePath)
	if err != nil {
		return "", "", nil, fmt.Errorf("regular media: open file: %w", err)
	}
	defer file.Close()

	info, err := file.Stat()
	if err != nil {
		return "", "", nil, fmt.Errorf("regular media: stat file: %w", err)
	}
	if !info.Mode().IsRegular() {
		return "", "", nil, fmt.Errorf("regular media: not a regular file")
	}
	if info.Size() < 0 || info.Size() > regularMaxFileSize {
		return "", "", nil, fmt.Errorf("regular media: file exceeds %d bytes", regularMaxFileSize)
	}
	data, err := regularReadBounded(file, regularMaxFileSize)
	if err != nil {
		return "", "", nil, err
	}
	filename := regularSafeFilename(filepath.Base(filePath))
	if filename == "" {
		return "", "", nil, fmt.Errorf("regular media: unsafe filename")
	}

	var mimeType string
	if image {
		mimeType, err = regularImageMIME(data)
		if err != nil {
			return "", "", nil, err
		}
	} else {
		mimeType = regularDocumentMIME(filename, data)
	}
	return filename, mimeType, data, nil
}

func regularReadBounded(reader io.Reader, maxSize int64) ([]byte, error) {
	if maxSize < 0 {
		return nil, fmt.Errorf("regular media: negative size limit")
	}
	data, err := io.ReadAll(io.LimitReader(reader, maxSize+1))
	if err != nil {
		return nil, fmt.Errorf("regular media: read failed: %w", err)
	}
	if int64(len(data)) > maxSize {
		return nil, fmt.Errorf("regular media: content exceeds %d bytes", maxSize)
	}
	return data, nil
}

func regularImageMIME(data []byte) (string, error) {
	detected := http.DetectContentType(data)
	switch detected {
	case "image/jpeg":
		if _, err := jpeg.DecodeConfig(bytes.NewReader(data)); err != nil {
			return "", fmt.Errorf("regular media: invalid JPEG image: %w", err)
		}
	case "image/png":
		if _, err := png.DecodeConfig(bytes.NewReader(data)); err != nil {
			return "", fmt.Errorf("regular media: invalid PNG image: %w", err)
		}
	default:
		return "", fmt.Errorf("regular media: images must be JPEG or PNG, got %q", detected)
	}
	return detected, nil
}

func regularValidateDownloadedImage(data []byte) error {
	if http.DetectContentType(data) == "image/gif" {
		_, err := gif.DecodeConfig(bytes.NewReader(data))
		return err
	}
	_, err := regularImageMIME(data)
	return err
}

func regularDocumentMIME(filename string, data []byte) string {
	if mimeType := mime.TypeByExtension(path.Ext(filename)); mimeType != "" {
		return mimeType
	}
	if len(data) == 0 {
		return "application/octet-stream"
	}
	return http.DetectContentType(data)
}

func regularSafeFilename(filename string) string {
	filename = strings.TrimSpace(filename)
	if filename == "" {
		return ""
	}
	filename = strings.ReplaceAll(filename, "\\", "/")
	filename = path.Base(filename)
	if filename == "." || filename == ".." || filename == "/" {
		return ""
	}
	filename = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) || r == '"' || r == '/' || r == '\\' {
			return '_'
		}
		return r
	}, filename)
	filename = strings.TrimSpace(filename)
	filename = strings.TrimLeft(filename, ".")
	filename = strings.TrimRight(filename, " .")
	if filename == "" {
		return ""
	}
	if regularReservedFilename(filename) {
		filename = "_" + filename
	}
	if len(filename) > regularMaxFilenameBytes {
		var shortened strings.Builder
		for _, r := range filename {
			runeLen := utf8.RuneLen(r)
			if runeLen < 0 {
				runeLen = 1
			}
			if shortened.Len()+runeLen > regularMaxFilenameBytes {
				break
			}
			shortened.WriteRune(r)
		}
		filename = strings.TrimRight(shortened.String(), " .")
	}
	return filename
}

func regularReservedFilename(filename string) bool {
	base := strings.ToUpper(strings.SplitN(filename, ".", 2)[0])
	switch base {
	case "CON", "PRN", "AUX", "NUL",
		"COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
		"LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9":
		return true
	default:
		return false
	}
}

func regularFallbackFilename(mimeType string, image bool) string {
	if !image {
		return "attachment"
	}
	mediaType, _, _ := mime.ParseMediaType(mimeType)
	switch mediaType {
	case "image/jpeg":
		return "image.jpg"
	case "image/png":
		return "image.png"
	default:
		return "image"
	}
}

func regularConfirmedMessageID(tbl *table.LSTable, otid int64) (string, error) {
	if tbl == nil {
		return "", fmt.Errorf("regular media: empty send response; delivery is unconfirmed")
	}
	otidString := strconv.FormatInt(otid, 10)
	for _, replace := range tbl.LSReplaceOptimsiticMessage {
		if replace != nil && replace.OfflineThreadingId == otidString && replace.MessageId != "" {
			return replace.MessageId, nil
		}
	}
	for _, failed := range tbl.LSMarkOptimisticMessageFailed {
		if failed != nil && failed.OTID == otidString {
			return "", fmt.Errorf("regular media: server rejected message: %s", failed.Message)
		}
	}
	for _, failed := range tbl.LSHandleFailedTask {
		if failed != nil && failed.OTID == otidString {
			return "", fmt.Errorf("regular media: server failed send task: %s", failed.Message)
		}
	}
	return "", fmt.Errorf("regular media: server did not confirm message for OTID %s", otidString)
}

func regularAttachmentKind(attachmentType table.AttachmentType) (image bool, ok bool) {
	switch attachmentType {
	case table.AttachmentTypeImage, table.AttachmentTypeAnimatedImage:
		return true, true
	case table.AttachmentTypeVideo, table.AttachmentTypeAudio, table.AttachmentTypeFile:
		return false, true
	default:
		return false, false
	}
}

func normalizeAttachmentKind(kind string) string {
	switch kind {
	case "image", "video", "audio", "file":
		return kind
	default:
		return "file"
	}
}

func regularAttachmentKindName(attachmentType table.AttachmentType, mimeType string) string {
	switch attachmentType {
	case table.AttachmentTypeImage, table.AttachmentTypeAnimatedImage:
		return "image"
	case table.AttachmentTypeVideo:
		return "video"
	case table.AttachmentTypeAudio:
		return "audio"
	case table.AttachmentTypeFile:
		return "file"
	}
	mediaType, _, _ := mime.ParseMediaType(mimeType)
	switch {
	case strings.HasPrefix(mediaType, "image/"):
		return "image"
	case strings.HasPrefix(mediaType, "video/"):
		return "video"
	case strings.HasPrefix(mediaType, "audio/"):
		return "audio"
	default:
		return "file"
	}
}

func regularAttachmentTypeHasDimensions(attachmentType table.AttachmentType) bool {
	switch attachmentType {
	case table.AttachmentTypeImage, table.AttachmentTypeAnimatedImage, table.AttachmentTypeVideo:
		return true
	default:
		return false
	}
}

func regularAttachmentKindFor(attachment regularAttachment) string {
	if attachment.Kind != "" {
		return normalizeAttachmentKind(attachment.Kind)
	}
	if attachment.Image {
		return "image"
	}
	return regularAttachmentKindName(table.AttachmentTypeNone, attachment.MimeType)
}

func regularAttachments(tbl *table.LSTable) []regularAttachment {
	if tbl == nil {
		return nil
	}
	attachments := make([]regularAttachment, 0, len(tbl.LSInsertBlobAttachment)+len(tbl.LSInsertAttachment))
	seen := make(map[regularAttachmentKey]struct{})
	largePreviews := regularLargePreviews(tbl)
	regularAdd := func(attachment regularAttachment, ok bool) {
		if !ok {
			return
		}
		key := regularAttachmentKey{threadID: attachment.ThreadID, messageID: attachment.MessageID}
		if attachment.id != "" {
			key.attachmentID = attachment.id
		} else if len(attachment.urls) > 0 {
			key.url = attachment.urls[0]
		}
		if _, exists := seen[key]; exists {
			return
		}
		seen[key] = struct{}{}
		attachments = append(attachments, attachment)
	}

	for _, row := range tbl.LSInsertBlobAttachment {
		if row == nil {
			continue
		}
		image, ok := regularAttachmentKind(row.AttachmentType)
		if !ok {
			continue
		}
		mimeType := row.PlayableUrlMimeType
		if mimeType == "" {
			mimeType = row.AttachmentMimeType
		}
		if mimeType == "" {
			mimeType = row.PreviewUrlMimeType
		}
		key := regularAttachmentKey{threadID: row.ThreadKey, messageID: row.MessageId, attachmentID: row.AttachmentFbid}
		large := largePreviews[key]
		if large.url == "" {
			large.url = row.PreviewUrlLarge
		}
		previewURLs := []string{row.PreviewUrl, row.PreviewUrlFallback}
		rawURLs := []string{row.PlayableUrl, row.PlayableUrlFallback}
		if image {
			rawURLs = append(rawURLs, previewURLs...)
		}
		var width, height int64
		if regularAttachmentTypeHasDimensions(row.AttachmentType) {
			width, height = regularDimensionsForDownload(rawURLs, previewURLs, row.PreviewWidth, row.PreviewHeight, large)
		}
		regularAdd(regularBuildAttachmentWithDimensions(
			row.ThreadKey, row.MessageId, row.AttachmentFbid, row.Filename, mimeType,
			row.AttachmentType, false, rawURLs, row.Filesize, width, height,
		))
	}
	for _, row := range tbl.LSInsertAttachment {
		if row == nil {
			continue
		}
		image, ok := regularAttachmentKind(row.AttachmentType)
		if !ok {
			continue
		}
		mimeType := row.PlayableUrlMimeType
		if mimeType == "" {
			mimeType = row.AttachmentMimeType
		}
		if mimeType == "" && image {
			mimeType = row.ImageUrlMimeType
		}
		if mimeType == "" {
			mimeType = row.PreviewUrlMimeType
		}
		key := regularAttachmentKey{threadID: row.ThreadKey, messageID: row.MessageId, attachmentID: row.AttachmentFbid}
		large := largePreviews[key]
		previewURLs := []string{row.PreviewUrl, row.PreviewUrlFallback}
		rawURLs := []string{row.PlayableUrl, row.PlayableUrlFallback}
		if image {
			rawURLs = append(rawURLs, row.ImageUrl, row.ImageUrlFallback)
			rawURLs = append(rawURLs, previewURLs...)
		}
		var width, height int64
		if regularAttachmentTypeHasDimensions(row.AttachmentType) {
			width, height = regularDimensionsForDownload(rawURLs, previewURLs, row.PreviewWidth, row.PreviewHeight, large)
		}
		regularAdd(regularBuildAttachmentWithDimensions(
			row.ThreadKey, row.MessageId, row.AttachmentFbid, row.Filename, mimeType,
			row.AttachmentType, row.DecryptionKey != "", rawURLs, row.Filesize, width, height,
		))
	}
	return attachments
}

func regularBuildAttachment(
	threadID int64,
	messageID string,
	attachmentID string,
	filename string,
	mimeType string,
	attachmentType table.AttachmentType,
	encrypted bool,
	rawURLs []string,
) (regularAttachment, bool) {
	return regularBuildAttachmentWithSize(threadID, messageID, attachmentID, filename, mimeType,
		attachmentType, encrypted, rawURLs, 0)
}

func regularBuildAttachmentWithSize(
	threadID int64,
	messageID string,
	attachmentID string,
	filename string,
	mimeType string,
	attachmentType table.AttachmentType,
	encrypted bool,
	rawURLs []string,
	size int64,
) (regularAttachment, bool) {
	return regularBuildAttachmentWithDimensions(threadID, messageID, attachmentID, filename, mimeType,
		attachmentType, encrypted, rawURLs, size, 0, 0)
}

func regularBuildAttachmentWithDimensions(
	threadID int64,
	messageID string,
	attachmentID string,
	filename string,
	mimeType string,
	attachmentType table.AttachmentType,
	encrypted bool,
	rawURLs []string,
	size int64,
	width, height int64,
) (regularAttachment, bool) {
	image, ok := regularAttachmentKind(attachmentType)
	if !ok || encrypted || threadID <= 0 || messageID == "" {
		return regularAttachment{}, false
	}
	urls := regularTrustedURLs(rawURLs)
	if len(urls) == 0 {
		return regularAttachment{}, false
	}
	filename = regularSafeFilename(filename)
	if filename == "" {
		filename = regularFallbackFilename(mimeType, image)
	}
	if size < 0 {
		size = 0
	}
	width, height = validatedAttachmentDimensions(width, height)
	return regularAttachment{
		ThreadID:  threadID,
		MessageID: messageID,
		Name:      filename,
		Image:     image,
		Kind:      regularAttachmentKindName(attachmentType, mimeType),
		MimeType:  mimeType,
		Size:      size,
		Width:     width,
		Height:    height,
		id:        attachmentID,
		urls:      urls,
	}, true
}

func regularTrustedURLs(rawURLs []string) []string {
	urls := make([]string, 0, len(rawURLs))
	seen := make(map[string]struct{}, len(rawURLs))
	for _, rawURL := range rawURLs {
		rawURL = strings.TrimSpace(rawURL)
		if rawURL == "" {
			continue
		}
		parsed, err := url.Parse(rawURL)
		if err != nil || regularValidateMediaURL(parsed) != nil {
			continue
		}
		if _, exists := seen[rawURL]; exists {
			continue
		}
		seen[rawURL] = struct{}{}
		urls = append(urls, rawURL)
	}
	return urls
}

func regularValidateMediaURL(parsed *url.URL) error {
	if parsed == nil {
		return fmt.Errorf("regular media: nil URL")
	}
	if !strings.EqualFold(parsed.Scheme, "https") {
		return fmt.Errorf("regular media: media URL must use HTTPS")
	}
	if parsed.User != nil {
		return fmt.Errorf("regular media: media URL must not contain user information")
	}
	if port := parsed.Port(); port != "" && port != "443" {
		return fmt.Errorf("regular media: media URL uses a nonstandard port")
	}
	hostname := strings.ToLower(strings.TrimSuffix(parsed.Hostname(), "."))
	if hostname == "" || !regularTrustedMediaHost(hostname) {
		return fmt.Errorf("regular media: media URL is not on a trusted Meta host")
	}
	return nil
}

func regularTrustedMediaHost(hostname string) bool {
	switch {
	case hostname == "fbcdn.net" || strings.HasSuffix(hostname, ".fbcdn.net"),
		hostname == "facebook.com" || strings.HasSuffix(hostname, ".facebook.com"),
		hostname == "messenger.com" || strings.HasSuffix(hostname, ".messenger.com"):
		return true
	default:
		return false
	}
}

func regularCheckRedirect(req *http.Request, via []*http.Request) error {
	if len(via) >= regularMaxRedirects {
		return fmt.Errorf("regular media: too many redirects")
	}
	if req == nil {
		return fmt.Errorf("regular media: nil redirect request")
	}
	if err := regularValidateMediaURL(req.URL); err != nil {
		return fmt.Errorf("regular media: redirect rejected: %w", err)
	}
	return nil
}

func (attachment regularAttachment) Download(ctx context.Context) ([]byte, error) {
	if ctx == nil {
		return nil, fmt.Errorf("regular media: nil context")
	}
	if len(attachment.urls) == 0 {
		return nil, fmt.Errorf("regular media: no trusted Meta media URL")
	}
	client := &http.Client{
		Timeout:       regularDownloadTimeout,
		CheckRedirect: regularCheckRedirect,
	}
	errs := make([]error, 0, len(attachment.urls))
	for _, rawURL := range attachment.urls {
		data, err := regularDownloadURL(ctx, client, rawURL, regularMaxFileSize)
		if err == nil && attachment.Image {
			err = regularValidateDownloadedImage(data)
		}
		if err == nil {
			return data, nil
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		errs = append(errs, err)
	}
	return nil, fmt.Errorf("regular media download failed: %w", errors.Join(errs...))
}

func regularDownloadURL(ctx context.Context, client *http.Client, rawURL string, maxSize int64) ([]byte, error) {
	if ctx == nil {
		return nil, fmt.Errorf("regular media: nil context")
	}
	if client == nil {
		return nil, fmt.Errorf("regular media: nil HTTP client")
	}
	if maxSize < 0 {
		return nil, fmt.Errorf("regular media: negative size limit")
	}
	parsed, err := url.Parse(rawURL)
	if err != nil {
		return nil, fmt.Errorf("regular media: invalid media URL")
	}
	if err = regularValidateMediaURL(parsed); err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, parsed.String(), nil)
	if err != nil {
		return nil, fmt.Errorf("regular media: create request: %w", err)
	}
	req.Header.Set("Accept", "*/*")
	req.Header.Set("User-Agent", useragent.UserAgent)
	resp, err := client.Do(req)
	if err != nil {
		if resp != nil && resp.Body != nil {
			_ = resp.Body.Close()
		}
		return nil, fmt.Errorf("regular media: request failed: %w", regularUnwrapURLFailure(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("regular media: unexpected HTTP status %d", resp.StatusCode)
	}
	if resp.ContentLength > maxSize {
		return nil, fmt.Errorf("regular media: content exceeds %d bytes", maxSize)
	}
	return regularReadBounded(resp.Body, maxSize)
}

func regularUnwrapURLFailure(err error) error {
	var urlErr *url.Error
	if errors.As(err, &urlErr) && urlErr.Err != nil {
		return urlErr.Err
	}
	return err
}
