package main

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"
	"unicode"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
)

// Share destinations are text. Never open a share destination directly.
func shareURL(candidates ...string) string {
	for _, raw := range candidates {
		raw = strings.TrimSpace(raw)
		for depth := 0; depth < 2; depth++ {
			if len(raw) > 8192 || strings.Contains(raw, "\\") || strings.IndexFunc(raw, func(r rune) bool { return unicode.IsSpace(r) || unicode.IsControl(r) }) >= 0 {
				break
			}
			u, err := url.Parse(raw)
			if err != nil || u.User != nil || u.Hostname() == "" || (u.Scheme != "http" && u.Scheme != "https") {
				break
			}
			host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
			if (host == "facebook.com" || strings.HasSuffix(host, ".facebook.com")) && u.Path == "/l.php" {
				raw = u.Query().Get("u")
				continue
			}
			if strings.HasSuffix(host, ".fbcdn.net") || strings.HasSuffix(host, ".cdninstagram.com") {
				break
			}
			return raw
		}
	}
	return ""
}

func withShare(text, title, link string) string {
	if strings.TrimSpace(text) == "" {
		text = strings.TrimSpace(title)
	}
	if link == "" || strings.Contains(text, link) {
		return text
	}
	if text == "" {
		return link
	}
	return text + "\n" + link
}

func encryptedShare(msg *waArmadilloApplication.Armadillo) (string, bool) {
	content := msg.GetPayload().GetContent()
	x := content.GetExtendedContentMessage()
	if x == nil {
		link := shareURL(content.GetExtendedMessageContentWithSear().GetNativeURL())
		return link, link != ""
	}
	text := x.GetMessageText()
	title := x.GetTitleText()
	if title == "" {
		title = x.GetHeaderTitle()
	}
	for _, cta := range x.GetCtas() {
		if link := shareURL(cta.GetNativeURL(), cta.GetActionURL()); link != "" {
			return withShare(text, title, link), true
		}
	}
	switch x.GetTargetType() {
	case waArmadilloXMA.ExtendedContentMessage_MSG_EXTERNAL_LINK_SHARE,
		waArmadilloXMA.ExtendedContentMessage_FB_FEED_SHARE,
		waArmadilloXMA.ExtendedContentMessage_FB_FEED_VIDEO_SHARE,
		waArmadilloXMA.ExtendedContentMessage_FB_SHORT,
		waArmadilloXMA.ExtendedContentMessage_FB_GROUP_POST,
		waArmadilloXMA.ExtendedContentMessage_MSG_IG_MEDIA_SHARE:
		text = withShare(text, title, "")
		if text == "" {
			text = "Shared link (URL unavailable)"
		}
		return text, true
	}
	return "", false
}

// Both kinds of preview carry the same ImageTransport as an ordinary photo.
func sharePreview(images ...*waCommon.SubProtocol) *mediaRef {
	for _, image := range images {
		if image == nil {
			continue
		}
		ref := parseImageMessage(&waConsumerApplication.ConsumerApplication_ImageMessage{Image: image})
		if ref == nil || len(ref.integral.GetMediaKey()) == 0 {
			continue
		}
		path := ref.integral.GetDirectPath()
		if strings.HasPrefix(path, "/") && !strings.HasPrefix(path, "//") {
			return ref
		}
	}
	return nil
}

const previewPrefix = "link-preview:"

var videoID = regexp.MustCompile("^[a-zA-Z0-9_-]{11}$")
var githubRepo = regexp.MustCompile("^([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})(/|$)")

// Only construct image URLs from validated identifiers. Do not forward chat
// text, query strings, cookies or referrers to preview providers.
func providerImage(text string) string {
	if !strings.Contains(text, "://") || os.Getenv("M_TUI_DISABLE_LINK_PREVIEWS") == "1" {
		return ""
	}
	for _, word := range strings.Fields(text) {
		raw := strings.Trim(word, "<>()[]{}\"'.,!?;")
		if len(raw) > 8192 || !strings.Contains(raw, "://") {
			continue
		}
		link := shareURL(raw)
		if link == "" {
			continue
		}
		u, err := url.Parse(link)
		if err != nil || u.Port() != "" {
			continue
		}
		path := strings.TrimPrefix(u.EscapedPath(), "/")
		var id string
		switch strings.ToLower(u.Hostname()) {
		case "youtu.be", "www.youtu.be":
			id = strings.TrimSuffix(path, "/")
		case "www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com", "www.youtube-nocookie.com":
			kind, tail, _ := strings.Cut(strings.TrimSuffix(path, "/"), "/")
			switch kind {
			case "watch":
				id = u.Query().Get("v")
			case "shorts", "embed", "live":
				id = tail
			}
		case "github.com", "www.github.com":
			m := githubRepo.FindStringSubmatch(path)
			if m == nil {
				continue
			}
			repo := strings.TrimSuffix(m[2], ".git")
			if repo == "" || repo == "." || repo == ".." {
				continue
			}
			return "https://opengraph.githubassets.com/1/" + m[1] + "/" + repo
		}
		if videoID.MatchString(id) {
			return "https://i.ytimg.com/vi/" + id + "/mqdefault.jpg"
		}
	}
	return ""
}

func previewID(id, image string) string {
	return fmt.Sprintf("%s%x:%s", previewPrefix, sha256.Sum256([]byte(image)), id)
}

func (c *messageCache) previewURL(threadID int64, attachmentID string) string {
	_, id, ok := strings.Cut(strings.TrimPrefix(attachmentID, previewPrefix), ":")
	if !ok {
		return ""
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	msg := c.messagesByThread[threadID][id]
	if msg == nil || msg.unsent {
		return ""
	}
	image := providerImage(msg.text)
	if previewID(id, image) != attachmentID {
		return ""
	}
	return image
}

func downloadPreview(ctx context.Context, image string) ([]byte, error) {
	failure := errors.New("link preview unavailable")
	if image == "" {
		return nil, failure
	}
	client := &http.Client{Timeout: 6 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, image, nil)
	if err != nil {
		return nil, failure
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, failure
	}
	defer resp.Body.Close()
	const limit = 2 << 20
	if resp.StatusCode != http.StatusOK || resp.ContentLength > limit {
		return nil, failure
	}
	data, err := regularReadBounded(resp.Body, limit)
	if err != nil {
		return nil, failure
	}
	if _, err = regularImageMIME(data); err != nil {
		return nil, failure
	}
	return data, nil
}

type sharedCard struct{ title, link string }

func (c *messageCache) regularSharesLocked(tbl *table.LSTable, attachments map[messageRef][]regularAttachment) map[messageRef]sharedCard {
	cards := make(map[messageRef]sharedCard)
	for _, att := range tbl.LSInsertXmaAttachment {
		if att == nil || att.MessageId == "" {
			continue
		}
		key := messageRef{threadID: c.mappedThreadIDLocked(att.ThreadKey), id: att.MessageId}
		card := cards[key]
		if card.title == "" {
			card.title = att.TitleText
		}
		if card.link == "" {
			card.link = shareURL(att.ActionUrl)
		}
		cards[key] = card
		if len(attachments[key]) == 0 {
			preview, ok := regularBuildAttachment(att.ThreadKey, att.MessageId, att.AttachmentFbid, "", att.PreviewUrlMimeType,
				table.AttachmentTypeImage, false, []string{att.PreviewUrlLarge, att.PreviewUrl, att.PreviewUrlFallback, att.ImageUrl, att.ImageUrlFallback})
			if ok {
				attachments[key] = []regularAttachment{preview}
			}
		}
	}
	for _, cta := range tbl.LSInsertAttachmentCta {
		if cta == nil || cta.MessageId == "" {
			continue
		}
		key := messageRef{threadID: c.mappedThreadIDLocked(cta.ThreadKey), id: cta.MessageId}
		card := cards[key]
		if card.link == "" {
			card.link = shareURL(cta.ActionUrl, cta.NativeUrl)
		}
		cards[key] = card
	}
	return cards
}
