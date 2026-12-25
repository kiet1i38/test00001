package main

import (
	"fmt"
	"net/url"
	"sort"
	"strings"
	"unicode"

	"go.mau.fi/whatsmeow/proto/armadilloutil"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	"google.golang.org/protobuf/proto"
)

const (
	maxXMATitleRunes = 200
	maxXMAURLBytes   = 2048

	unsupportedMessageLabel = "[Unsupported message: open in Messenger]"
)

const (
	metaAIMessengerID        int64 = 156025504001094
	metaAIName                     = "Meta AI"
	metaAIReplyFallbackLabel       = "[Meta AI reply: open in Messenger]"
)

// isAIResponseXMAType reports whether an ExtendedContentMessage target type is
// one of the explicit Gen AI response types. Only these types may mark a
// message as an AI reply: metadata such as botResponseID is never used on its
// own, because it is not confirmed to be limited to bot answers.
func isAIResponseXMAType(targetType waArmadilloXMA.ExtendedContentMessage_ExtendedContentType) bool {
	switch targetType {
	case waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_SEARCH_PLUGIN_RESPONSE,
		waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_SUBSCRIPTION,
		waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_REMINDER,
		waArmadilloXMA.ExtendedContentMessage_MSG_GEN_AI_MEMU_ONBOARDING_RESPONSE,
		waArmadilloXMA.ExtendedContentMessage_GEN_AI_ENTITY,
		waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE:
		return true
	default:
		return false
	}
}

// formatAIResponseXMA renders an AI response XMA for display. The message text
// keeps its line breaks; when it is empty the dataclass is searched for a
// readable rich response before the plain-text fields are stacked without
// duplicates. A usable link is appended once. Raw dataclass content and
// content references are never shown raw.
func formatAIResponseXMA(content *waArmadilloXMA.ExtendedContentMessage) string {
	if content == nil {
		return metaAIReplyFallbackLabel
	}

	messageText := sanitizeXMAText(content.GetMessageText())
	link := xmaUsableLink(content)
	if strings.TrimSpace(messageText) != "" {
		if link != "" && !xmaURLInText(messageText, link) {
			return messageText + "\n" + link
		}
		return messageText
	}

	// The readable fields are empty: the answer text may be inside the
	// dataclass as a rich response. Try it before the title/subtitle
	// fallbacks.
	if dataclassText := aiReplyTextFromDataclass(content.GetXmaDataclass()); dataclassText != "" {
		if link != "" && !xmaURLInText(dataclassText, link) {
			return dataclassText + "\n" + link
		}
		return dataclassText
	}

	parts := make([]string, 0, 6)
	appendPart := func(raw string) {
		value := strings.TrimSpace(sanitizeXMAText(raw))
		if value == "" {
			return
		}
		for _, existing := range parts {
			if existing == value {
				return
			}
		}
		for _, line := range strings.Split(strings.Join(parts, "\n"), "\n") {
			if strings.TrimSpace(line) == value {
				return
			}
		}
		parts = append(parts, value)
	}
	for _, candidate := range []string{
		content.GetTitleText(),
		content.GetSubtitleText(),
		content.GetHeaderTitle(),
		content.GetHeaderSubtitle(),
		content.GetOverlayTitle(),
		content.GetOverlayDescription(),
	} {
		appendPart(candidate)
	}

	text := strings.Join(parts, "\n")
	if link != "" && !xmaURLInText(text, link) {
		if text == "" {
			text = link
		} else {
			text += "\n" + link
		}
	}
	if strings.TrimSpace(text) == "" {
		return metaAIReplyFallbackLabel
	}
	return text
}

// armadilloExtendedContentMessage returns the ExtendedContentMessage carried by
// an Armadillo content, either directly or inside a decoded
// ExtendedMessageContentWithSear payload. It returns nil when the content is not
// XMA or the wrapped payload does not decode.
func armadilloExtendedContentMessage(content *waArmadilloApplication.Armadillo_Content) *waArmadilloXMA.ExtendedContentMessage {
	switch typed := content.GetContent().(type) {
	case *waArmadilloApplication.Armadillo_Content_ExtendedContentMessage:
		return typed.ExtendedContentMessage
	case *waArmadilloApplication.Armadillo_Content_ExtendedMessageContentWithSear:
		sear := typed.ExtendedMessageContentWithSear
		if sear == nil || len(sear.GetPayload()) == 0 {
			return nil
		}
		var inner waArmadilloXMA.ExtendedContentMessage
		if err := proto.Unmarshal(sear.GetPayload(), &inner); err != nil {
			return nil
		}
		return &inner
	default:
		return nil
	}
}

// sanitizeXMAText strips control characters except newline and tab from
// untrusted text. Tab is preserved in message text to match what normal
// messages keep today.
func sanitizeXMAText(raw string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsControl(r) && r != '\n' && r != '\t' {
			return -1
		}
		return r
	}, raw)
}

// sanitizeXMATitle strips control characters, converts newlines to spaces,
// trims, and caps the title to maxXMATitleRunes runes. Titles are always
// single-line.
func sanitizeXMATitle(raw string) string {
	sanitized := sanitizeXMAText(raw)
	// Titles are single-line: newlines become spaces.
	sanitized = strings.ReplaceAll(sanitized, "\n", " ")
	sanitized = strings.TrimSpace(sanitized)
	runes := []rune(sanitized)
	if len(runes) > maxXMATitleRunes {
		return string(runes[:maxXMATitleRunes])
	}
	return sanitized
}

// resolveFacebookRedirect unwraps a Facebook l.php redirect to reveal the
// real http/https target URL. The fbclid tracking parameter is removed from
// the target while preserving the order of other parameters. Returns the
// original URL if it is not a Facebook redirect or the target is unusable.
func resolveFacebookRedirect(rawURL string) string {
	parsed, err := url.Parse(rawURL)
	if err != nil {
		return rawURL
	}
	host := strings.ToLower(parsed.Hostname())
	if (host != "l.facebook.com" && host != "lm.facebook.com") || parsed.Path != "/l.php" {
		return rawURL
	}
	target := parsed.Query().Get("u")
	if target == "" {
		return rawURL
	}
	targetParsed, err := url.Parse(target)
	if err != nil || (targetParsed.Scheme != "http" && targetParsed.Scheme != "https") || targetParsed.Host == "" {
		return rawURL
	}
	return removeFbclid(target)
}

// removeFbclid removes the fbclid query parameter from a URL while
// preserving the order of all other parameters.
func removeFbclid(rawURL string) string {
	parsed, err := url.Parse(rawURL)
	if err != nil || parsed.RawQuery == "" {
		return rawURL
	}
	parts := strings.Split(parsed.RawQuery, "&")
	kept := make([]string, 0, len(parts))
	for _, part := range parts {
		key := part
		if idx := strings.IndexByte(part, '='); idx >= 0 {
			key = part[:idx]
		}
		if key == "fbclid" {
			continue
		}
		kept = append(kept, part)
	}
	if len(kept) == len(parts) {
		return rawURL
	}
	parsed.RawQuery = strings.Join(kept, "&")
	return parsed.String()
}

// normalizeXMALink validates an untrusted link candidate and returns the
// displayable http/https URL. Facebook redirect wrappers are unwrapped to
// their real target and the fbclid tracking parameter is stripped from every
// link, not only from redirected ones, while the order of the remaining
// parameters is preserved. Returns "" when the candidate is not a usable
// http/https URL or the resolved URL exceeds maxXMAURLBytes.
func normalizeXMALink(rawURL string) string {
	if rawURL == "" {
		return ""
	}
	parsed, err := url.Parse(rawURL)
	if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" {
		return ""
	}
	resolved := removeFbclid(resolveFacebookRedirect(rawURL))
	if len(resolved) > maxXMAURLBytes {
		return ""
	}
	return resolved
}

// xmaUsableLink extracts the first usable http/https CTA URL with a host
// from an ExtendedContentMessage, preferring nativeURL over actionURL.
// Facebook redirect URLs are unwrapped and fbclid is stripped.
func xmaUsableLink(content *waArmadilloXMA.ExtendedContentMessage) string {
	if content == nil {
		return ""
	}
	for _, cta := range content.GetCtas() {
		if cta == nil {
			continue
		}
		for _, candidate := range []string{cta.GetNativeURL(), cta.GetActionURL()} {
			if link := normalizeXMALink(candidate); link != "" {
				return link
			}
		}
	}
	return ""
}

// xmaURLInText reports whether the text already contains the URL. It
// handles trailing-slash differences and scheme-less occurrences (e.g.
// "example.com/a" for "https://example.com/a"), but only at a URL boundary:
// "https://example.com/a" must NOT count as present in "https://example.com/abc".
// Tracking parameters never create a duplicate link line: URLs in the text are
// also compared canonically, ignoring scheme, host case, parameter order and
// common tracking parameters, while different paths or different non-tracking
// query parameters still count as different URLs.
func xmaURLInText(text, link string) bool {
	if link == "" || text == "" {
		return false
	}
	if textContainsURLAtBoundary(text, link) {
		return true
	}
	trimmed := strings.TrimSuffix(link, "/")
	if trimmed != link && textContainsURLAtBoundary(text, trimmed) {
		return true
	}
	// Also check if the text contains the link with a trailing slash added.
	if !strings.HasSuffix(link, "/") && textContainsURLAtBoundary(text, link+"/") {
		return true
	}
	// Scheme-less: strip the scheme and check for the host+path at a boundary.
	if idx := strings.Index(link, "://"); idx >= 0 {
		schemeLess := link[idx+3:]
		if textContainsURLAtBoundary(text, schemeLess) {
			return true
		}
		trimmedSL := strings.TrimSuffix(schemeLess, "/")
		if trimmedSL != schemeLess && textContainsURLAtBoundary(text, trimmedSL) {
			return true
		}
		if !strings.HasSuffix(schemeLess, "/") && textContainsURLAtBoundary(text, schemeLess+"/") {
			return true
		}
	}
	want := canonicalXMAURLForMatch(link)
	if want == "" {
		return false
	}
	for _, token := range xmaURLLikeTokens(text) {
		if canonicalXMAURLForMatch(token) == want {
			return true
		}
	}
	return false
}

const (
	xmaURLTokenLeadingTrim  = "([{<\"'*"
	xmaURLTokenTrailingTrim = ",.;:!?)]}\"'*>"
)

// xmaURLLikeTokens collects URL-like candidates from text: whitespace-delimited
// fields with surrounding punctuation removed, plus any http/https URL embedded
// in a longer field. Trailing sentence punctuation is trimmed so
// "see https://example.com/a." yields "https://example.com/a".
func xmaURLLikeTokens(text string) []string {
	fields := strings.Fields(text)
	tokens := make([]string, 0, len(fields))
	for _, field := range fields {
		candidate := strings.Trim(field, xmaURLTokenLeadingTrim+xmaURLTokenTrailingTrim)
		if candidate != "" {
			tokens = append(tokens, candidate)
		}
		lowered := strings.ToLower(field)
		for _, scheme := range []string{"https://", "http://"} {
			idx := strings.Index(lowered, scheme)
			if idx < 0 {
				continue
			}
			embedded := strings.TrimRight(field[idx:], xmaURLTokenTrailingTrim)
			if embedded != "" {
				tokens = append(tokens, embedded)
			}
		}
	}
	return tokens
}

// canonicalXMAURLForMatch reduces a URL, or a scheme-less host/path token, to a
// comparable form. The scheme, host case, trailing slash, parameter order and
// common tracking parameters do not affect the result; the path and any
// ordinary query parameters do.
func canonicalXMAURLForMatch(raw string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return ""
	}
	if !strings.Contains(raw, "://") {
		if !looksLikeSchemeLessURL(raw) {
			return ""
		}
		raw = "https://" + raw
	}
	parsed, err := url.Parse(resolveFacebookRedirect(raw))
	if err != nil || parsed.Host == "" {
		return ""
	}
	canonical := strings.ToLower(parsed.Host) + strings.TrimRight(parsed.EscapedPath(), "/")
	if query := canonicalXMAQueryForMatch(parsed.RawQuery); query != "" {
		canonical += "?" + query
	}
	return canonical
}

// looksLikeSchemeLessURL reports whether the value starts with a host that
// carries a dot, for example "example.com/a?b=1". A dot must appear before
// any path, query or fragment separator.
func looksLikeSchemeLessURL(raw string) bool {
	host := raw
	if idx := strings.IndexAny(host, "/?#"); idx >= 0 {
		host = host[:idx]
	}
	return strings.Contains(host, ".")
}

// canonicalXMAQueryForMatch drops tracking parameters and sorts the remaining
// ones so parameter order cannot create a false mismatch.
func canonicalXMAQueryForMatch(rawQuery string) string {
	if rawQuery == "" {
		return ""
	}
	kept := make([]string, 0, strings.Count(rawQuery, "&")+1)
	for _, part := range strings.Split(rawQuery, "&") {
		if part == "" {
			continue
		}
		key := part
		if idx := strings.IndexByte(part, '='); idx >= 0 {
			key = part[:idx]
		}
		if decoded, err := url.QueryUnescape(key); err == nil {
			key = decoded
		}
		if isXMATrackingParam(key) {
			continue
		}
		kept = append(kept, part)
	}
	sort.Strings(kept)
	return strings.Join(kept, "&")
}

// isXMATrackingParam reports whether a query parameter only tracks the click
// and must be ignored when deciding whether two URLs are the same target.
func isXMATrackingParam(key string) bool {
	key = strings.ToLower(key)
	if strings.HasPrefix(key, "utm_") {
		return true
	}
	switch key {
	case "fbclid", "mibextid", "igshid", "igsh", "si", "ref", "rdid", "share_url":
		return true
	}
	return false
}

// textContainsURLAtBoundary reports whether text contains the URL string,
// where the match must not be immediately followed by a URL path character
// (ensuring "example.com/a" does not match inside "example.com/abc").
func textContainsURLAtBoundary(text, url string) bool {
	if url == "" {
		return false
	}
	start := 0
	for {
		idx := strings.Index(text[start:], url)
		if idx < 0 {
			return false
		}
		idx += start
		end := idx + len(url)
		if end >= len(text) || !isURLPathChar(text[end]) {
			// Also check the preceding character is not a URL path char
			// (so "xexample.com/a" doesn't match "example.com/a").
			if idx == 0 || !isURLPathChar(text[idx-1]) {
				return true
			}
		}
		start = idx + 1
	}
}

// isURLPathChar reports whether a byte can appear in a URL path or query,
// used for boundary detection.
func isURLPathChar(b byte) bool {
	return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' || b >= '0' && b <= '9' ||
		b == '-' || b == '_' || b == '.' || b == '~' || b == '/' ||
		b == '?' || b == '&' || b == '=' || b == '%' || b == '+' || b == '#'
}

// buildXLinkshareText constructs the display text for a link share message.
// Text = message text; if the link is not already present, add it on a new
// line; then if there is a title not already in the text, add one more line.
// Empty parts are left out.
func buildXMLinkShareText(messageText, link, title string) string {
	messageText = sanitizeXMAText(messageText)
	title = sanitizeXMATitle(title)

	var parts []string
	if messageText != "" {
		parts = append(parts, messageText)
	}
	if link != "" && !xmaURLInText(messageText, link) {
		parts = append(parts, link)
	}
	if title != "" && !strings.Contains(messageText, title) && !strings.Contains(strings.Join(parts, "\n"), title) {
		parts = append(parts, title)
	}
	return strings.Join(parts, "\n")
}

// convertExtendedContentMessage converts an Armadillo ExtendedContentMessage
// to display text. Returns ("", false) if nothing usable can be shown.
func convertExtendedContentMessage(content *waArmadilloXMA.ExtendedContentMessage) (string, bool) {
	if content == nil {
		return "", false
	}

	targetType := content.GetTargetType()
	if isAIResponseXMAType(targetType) {
		return formatAIResponseXMA(content), true
	}

	messageText := sanitizeXMAText(content.GetMessageText())
	title := sanitizeXMATitle(content.GetTitleText())
	link := xmaUsableLink(content)

	switch targetType {
	case waArmadilloXMA.ExtendedContentMessage_MSG_EXTERNAL_LINK_SHARE:
		text := buildXMLinkShareText(messageText, link, title)
		if text == "" {
			return unsupportedMessageLabel, true
		}
		return text, true

	case waArmadilloXMA.ExtendedContentMessage_FB_STORY_REPLY,
		waArmadilloXMA.ExtendedContentMessage_IG_STORY_REPLY,
		waArmadilloXMA.ExtendedContentMessage_IG_STORY_HIGHLIGHT_REPLY,
		waArmadilloXMA.ExtendedContentMessage_FB_PRODUCER_STORY_REPLY:
		// Story reply: decode the associated message and show its text.
		if text, ok := decodeStoryReplyText(content); ok {
			return text, true
		}
		// Fall through to generic handling if story reply decode fails.

	case waArmadilloXMA.ExtendedContentMessage_MSG_LOCATION_SHARING,
		waArmadilloXMA.ExtendedContentMessage_MSG_LOCATION_SHARING_V2:
		return formatLocationShare(content, link), true
	}

	// Generic ExtendedContentMessage: message text + title + link when present.
	text := buildXMLinkShareText(messageText, link, title)
	if text == "" {
		return unsupportedMessageLabel, true
	}
	return text, true
}

// decodeStoryReplyText decodes the associated message of a story reply and
// extracts its text, following the reference implementation in msgconv.
func decodeStoryReplyText(content *waArmadilloXMA.ExtendedContentMessage) (string, bool) {
	assocMsg := content.GetAssociatedMessage()
	if assocMsg == nil {
		return "", false
	}
	var app waMsgApplication.MessageApplication
	if _, err := armadilloutil.Unmarshal(&app, assocMsg, 2); err != nil {
		return "", false
	}
	subProto := app.GetPayload().GetSubProtocol().GetConsumerMessage()
	if subProto == nil {
		return "", false
	}
	var consumer waConsumerApplication.ConsumerApplication
	if _, err := armadilloutil.Unmarshal(&consumer, subProto, 1); err != nil {
		return "", false
	}
	text, ok := encryptedPlaintext(&consumer)
	if !ok || text == "" {
		return "", false
	}
	return sanitizeXMAText(text), true
}

// formatLocationShare formats a location share ExtendedContentMessage as
// "[Location] <title>" plus coordinates or link if available.
func formatLocationShare(content *waArmadilloXMA.ExtendedContentMessage, link string) string {
	title := sanitizeXMATitle(content.GetTitleText())
	subtitle := sanitizeXMAText(content.GetSubtitleText())

	var parts []string
	header := "[Location]"
	if title != "" {
		header += " " + title
	}
	parts = append(parts, header)

	// Try to extract coordinates from the nativeURL (messenger://location_share?lat=...&long=...)
	for _, cta := range content.GetCtas() {
		if cta == nil {
			continue
		}
		nativeURL := cta.GetNativeURL()
		if nativeURL == "" {
			continue
		}
		parsed, err := url.Parse(nativeURL)
		if err != nil {
			continue
		}
		if parsed.Scheme == "messenger" && parsed.Host == "location_share" {
			lat := parsed.Query().Get("lat")
			lng := parsed.Query().Get("long")
			if lat != "" && lng != "" {
				parts = append(parts, fmt.Sprintf("%s, %s", lat, lng))
				return strings.Join(parts, "\n")
			}
		}
	}

	if subtitle != "" {
		parts = append(parts, subtitle)
	}
	if link != "" {
		parts = append(parts, link)
	}
	return strings.Join(parts, "\n")
}

// convertArmadilloContent converts an Armadillo_Content to display text.
// Returns ("", false) for protocol/control items that should stay ignored,
// and ("", true) with a label for visible-but-unsupported types.
func convertArmadilloContent(content *waArmadilloApplication.Armadillo_Content) (string, bool) {
	if content == nil {
		return "", false
	}

	switch typed := content.GetContent().(type) {
	case *waArmadilloApplication.Armadillo_Content_ExtendedContentMessage:
		return convertExtendedContentMessage(typed.ExtendedContentMessage)

	case *waArmadilloApplication.Armadillo_Content_ExtendedMessageContentWithSear:
		// Try to decode the wrapped payload as an ExtendedContentMessage.
		sear := typed.ExtendedMessageContentWithSear
		if sear == nil || len(sear.GetPayload()) == 0 {
			return unsupportedMessageLabel, true
		}
		var inner waArmadilloXMA.ExtendedContentMessage
		if err := proto.Unmarshal(sear.GetPayload(), &inner); err != nil {
			return unsupportedMessageLabel, true
		}
		return convertExtendedContentMessage(&inner)

	case *waArmadilloApplication.Armadillo_Content_ImageGalleryMessage_:
		return "[Photos: open in Messenger]", true

	case *waArmadilloApplication.Armadillo_Content_CommonSticker_:
		return "[Sticker: open in Messenger]", true

	case *waArmadilloApplication.Armadillo_Content_PaymentsTransactionMessage_:
		payment := typed.PaymentsTransactionMessage
		if payment != nil {
			amount := sanitizeXMAText(payment.GetAmount())
			currency := sanitizeXMAText(payment.GetCurrency())
			if amount != "" || currency != "" {
				return fmt.Sprintf("[Payment: %s %s]", amount, currency), true
			}
		}
		return "[Payment: open in Messenger]", true

	case *waArmadilloApplication.Armadillo_Content_BumpExistingMessage_:
		return "[Bumped a message]", true

	case *waArmadilloApplication.Armadillo_Content_NoteReplyMessage_:
		note := typed.NoteReplyMessage
		if note != nil {
			if text := note.GetNoteText().GetText(); text != "" {
				return sanitizeXMAText(text), true
			}
		}
		return "[Note reply: open in Messenger]", true

	case *waArmadilloApplication.Armadillo_Content_RavenMessage_:
		// Raven messages are handled by convertArmadilloIncomingMessage,
		// which also handles their ephemeral type and media transport.
		return "", false

	case *waArmadilloApplication.Armadillo_Content_RavenMessageMsgr:
		return "", false

	// Protocol/control items that are not chat messages - stay ignored.
	case *waArmadilloApplication.Armadillo_Content_ScreenshotAction_,
		*waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_,
		*waArmadilloApplication.Armadillo_Content_NetworkVerificationMessage_:
		return "", false

	default:
		return "", false
	}
}

// consumerVisibleContentLabel returns a short readable label for
// ConsumerApplication content types that are visible to users but not
// currently handled. Returns ("", false) for control types and types already
// handled elsewhere.
func consumerVisibleContentLabel(content *waConsumerApplication.ConsumerApplication_Content) (string, bool) {
	if content == nil {
		return "", false
	}

	switch typed := content.GetContent().(type) {
	case *waConsumerApplication.ConsumerApplication_Content_LocationMessage:
		loc := typed.LocationMessage
		if loc == nil {
			return "[Location]", true
		}
		location := loc.GetLocation()
		name := ""
		if location != nil {
			name = sanitizeXMATitle(location.GetName())
		}
		address := sanitizeXMAText(loc.GetAddress())
		var parts []string
		header := "[Location]"
		if name != "" {
			header += " " + name
		}
		parts = append(parts, header)
		if location != nil {
			lat := location.GetDegreesLatitude()
			lng := location.GetDegreesLongitude()
			if lat != 0 || lng != 0 {
				parts = append(parts, fmt.Sprintf("%f, %f", lat, lng))
			}
		}
		if address != "" {
			parts = append(parts, address)
		}
		return strings.Join(parts, "\n"), true

	case *waConsumerApplication.ConsumerApplication_Content_LiveLocationMessage:
		loc := typed.LiveLocationMessage
		if loc == nil {
			return "[Live location]", true
		}
		location := loc.GetLocation()
		name := ""
		if location != nil {
			name = sanitizeXMATitle(location.GetName())
		}
		header := "[Live location]"
		if name != "" {
			header += " " + name
		}
		if location != nil {
			lat := location.GetDegreesLatitude()
			lng := location.GetDegreesLongitude()
			if lat != 0 || lng != 0 {
				return fmt.Sprintf("%s\n%f, %f", header, lat, lng), true
			}
		}
		return header, true

	case *waConsumerApplication.ConsumerApplication_Content_ContactMessage:
		return "[Contact: open in Messenger]", true

	case *waConsumerApplication.ConsumerApplication_Content_ContactsArrayMessage:
		contacts := typed.ContactsArrayMessage
		if contacts != nil {
			name := sanitizeXMATitle(contacts.GetDisplayName())
			if name != "" {
				return fmt.Sprintf("[Contacts: %s]", name), true
			}
			if n := len(contacts.GetContacts()); n > 0 {
				return fmt.Sprintf("[Contacts: %d]", n), true
			}
		}
		return "[Contacts: open in Messenger]", true

	case *waConsumerApplication.ConsumerApplication_Content_GroupInviteMessage:
		invite := typed.GroupInviteMessage
		if invite != nil {
			name := sanitizeXMATitle(invite.GetGroupName())
			if name != "" {
				return fmt.Sprintf("[Group invite: %s]", name), true
			}
		}
		return "[Group invite: open in Messenger]", true

	case *waConsumerApplication.ConsumerApplication_Content_PollCreationMessage:
		poll := typed.PollCreationMessage
		if poll != nil {
			name := sanitizeXMATitle(poll.GetName())
			if name != "" {
				return fmt.Sprintf("[Poll: %s]", name), true
			}
		}
		return "[Poll: open in Messenger]", true

	case *waConsumerApplication.ConsumerApplication_Content_StatusTextMessage:
		status := typed.StatusTextMessage
		if status != nil {
			if text := status.GetText().GetText().GetText(); text != "" {
				return sanitizeXMAText(text), true
			}
		}
		return "[Status: open in Messenger]", true
	}

	return "", false
}

// convertExtendedTextMessage converts a Consumer ExtendedTextMessage to display
// text. The message may carry a text, a link preview title, a canonical link,
// or any combination of them, including a link-only message with no text at
// all. A link already present in the text (also when only its tracking
// parameters differ) is not appended a second time, but a title still is.
// Returns ("", false) when nothing displayable is left.
func convertExtendedTextMessage(extended *waConsumerApplication.ConsumerApplication_ExtendedTextMessage) (string, bool) {
	if extended == nil {
		return "", false
	}

	rawText := sanitizeXMAText(extended.GetText().GetText())
	title := sanitizeXMATitle(extended.GetTitle())
	link := normalizeXMALink(extended.GetCanonicalURL())
	if link == "" {
		link = normalizeXMALink(extended.GetMatchedText())
	}

	linkToAppend := link
	if link != "" && (textHasAnyHTTPLink(rawText) || xmaURLInText(rawText, link)) {
		linkToAppend = ""
	}
	if text := buildXMLinkShareText(rawText, linkToAppend, title); text != "" {
		return text, true
	}
	if extended.GetText() != nil && extended.GetText().Text != nil {
		return "", true
	}
	return "", false
}

// textHasAnyHTTPLink reports whether the text contains any http:// or
// https:// URL.
func textHasAnyHTTPLink(text string) bool {
	return strings.Contains(text, "http://") || strings.Contains(text, "https://")
}
