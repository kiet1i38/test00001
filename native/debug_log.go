package main

import (
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// sanitizeMediaDebugEnum filters a resign exception enum to [A-Z0-9_] with a
// maximum of 40 characters. Returns "unknown" if nothing valid remains.
func sanitizeMediaDebugEnum(enum string) string {
	var b strings.Builder
	for _, r := range enum {
		if (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '_' {
			b.WriteRune(r)
		}
		if b.Len() >= 40 {
			break
		}
	}
	if b.Len() == 0 {
		return "unknown"
	}
	return b.String()
}

var encryptedDebugLogMu sync.Mutex

var encryptedDebugKinds = map[string]struct{}{
	"unknown":                        {},
	"message":                        {},
	"reply":                          {},
	"reaction":                       {},
	"revoke":                         {},
	"edit":                           {},
	"media":                          {},
	"armadillo":                      {},
	"armadillo_xma":                  {},
	"armadillo_sear":                 {},
	"armadillo_gallery":              {},
	"armadillo_sticker":              {},
	"armadillo_payment":              {},
	"armadillo_bump":                 {},
	"armadillo_note_reply":           {},
	"armadillo_raven":                {},
	"armadillo_screenshot":           {},
	"armadillo_raven_notif":          {},
	"view_once_open":                 {},
	"armadillo_network_verification": {},
	"armadillo_ai_bot_response":      {},
	"armadillo_app_metadata_sync_notification":   {},
	"armadillo_app_message_history_document":     {},
	"armadillo_app_other":                        {},
	"armadillo_signal_encrypted_backups_secrets": {},
	"armadillo_signal_other":                     {},
	"armadillo_subprotocol":                      {},
	"armadillo_empty":                            {},
	"location":                                   {},
	"live_location":                              {},
	"contact":                                    {},
	"contacts":                                   {},
	"group_invite":                               {},
	"poll":                                       {},
	"status_text":                                {},
	"extended_text":                              {},
}

var encryptedDebugReasons = map[string]struct{}{
	"message dropped: invalid payload":       {},
	"reply dropped: invalid payload":         {},
	"reaction dropped: invalid payload":      {},
	"reaction dropped: event not accepted":   {},
	"reaction dropped: no event handler":     {},
	"reaction dropped: target not cached":    {},
	"reaction waiting: target not cached":    {},
	"reaction dropped: reaction not applied": {},
	"reaction applied":                       {},
	"revoke dropped: invalid payload":        {},
	"revoke dropped: event not accepted":     {},
	"revoke dropped: no event handler":       {},
	"revoke dropped: target unavailable":     {},
	"revoke dropped: author mismatch":        {},
	"revoke applied":                         {},
	"edit dropped: invalid payload":          {},
	"edit dropped: event not accepted":       {},
	"edit dropped: no event handler":         {},
	"edit applied":                           {},
	"link expired":                           {},
	"download http 403":                      {},
	"download http 404":                      {},
	"download http 410":                      {},
	"ids recovered from archive":             {},
	"ids not found in archive":               {},
	"resign ok":                              {},
	"resign failed: network":                 {},
	"download after resign ok":               {},
	"download after resign failed":           {},
	"result=opened":                          {},
	"result=download_failed":                 {},
	"result=notice_failed":                   {},
	"result=notice_unconfirmed":              {},
	"result=unavailable":                     {},
}

// mediaDebugResignRefusedPrefix is the only dynamic reason prefix. The caller
// must sanitize the enum portion to [A-Z0-9_] with max 40 chars.
const mediaDebugResignRefusedPrefix = "resign refused: "

// writeEncryptedDebugLog accepts only fixed kind and reason strings. Event
// IDs, JIDs, message text, and emoji must never be passed to this function.
// The sole exception is the "resign refused: <ENUM>" reason, where the caller
// must pass a sanitized enum (see sanitizeMediaDebugEnum).
func writeEncryptedDebugLog(kind, reason string) {
	if _, ok := encryptedDebugKinds[kind]; !ok {
		return
	}
	if _, ok := encryptedDebugReasons[reason]; !ok {
		if !strings.HasPrefix(reason, mediaDebugResignRefusedPrefix) {
			return
		}
		enum := strings.TrimPrefix(reason, mediaDebugResignRefusedPrefix)
		if enum != sanitizeMediaDebugEnum(enum) {
			return
		}
	}
	writeDebugLogLine(kind, reason)
}

var networkDebugKinds = map[string]struct{}{
	"token_invalidated":   {},
	"challenge_required":  {},
	"checkpoint_required": {},
	"consent_required":    {},
	"account_suspended":   {},
}

// writeNetworkDebugLog builds its reason exclusively from fixed kinds and
// booleans, so URLs, cookie names, cookie values, and server text cannot leak.
func writeNetworkDebugLog(kind string, redirected, cookieDeleted, userIDZero bool) {
	if _, ok := networkDebugKinds[kind]; !ok {
		return
	}
	reason := "auth " + kind
	if redirected {
		reason += " redirect"
	}
	if cookieDeleted {
		reason += " cookie_deleted"
	}
	if userIDZero {
		reason += " user_id_zero"
	}
	writeDebugLogLine("network", reason)
}

var viewOnceDebugForms = map[string]struct{}{
	"raven":              {},
	"raven_msgr":         {},
	"consumer_view_once": {},
}

var viewOnceDebugTypes = map[string]struct{}{
	"view_once":    {},
	"allow_replay": {},
	"keep_in_chat": {},
	"unset":        {},
	"unknown":      {},
}

var viewOnceDebugMedia = map[string]struct{}{
	"image":   {},
	"video":   {},
	"unknown": {},
}

var viewOnceDebugSources = map[string]struct{}{
	"live":    {},
	"history": {},
}

func viewOnceDebugEnabled() bool {
	return os.Getenv("M_TUI_DEBUG_LOG") != ""
}

var viewOnceOpenDebugResults = map[string]struct{}{
	"opened":             {},
	"download_failed":    {},
	"notice_failed":      {},
	"notice_unconfirmed": {},
	"unavailable":        {},
}

func writeViewOnceOpenDebugLog(result string) {
	if !viewOnceDebugEnabled() {
		return
	}
	if _, ok := viewOnceOpenDebugResults[result]; !ok {
		return
	}
	writeEncryptedDebugLog("view_once_open", "result="+result)
}

var viewOnceSendDebugResults = map[string]struct{}{
	"sent":        {},
	"failed":      {},
	"unconfirmed": {},
	"refused":     {},
}

func writeViewOnceSendDebugLog(result string) {
	if !viewOnceDebugEnabled() {
		return
	}
	if _, ok := viewOnceSendDebugResults[result]; !ok {
		return
	}
	writeDebugLogLine("view_once_send", "result="+result)
}

const (
	metaAISummonAccepted      = "accepted"
	metaAISummonRejected      = "rejected"
	metaAISummonNotReady      = "not_ready"
	metaAISummonRequestFailed = "request_failed"
	metaAISummonNoClient      = "no_client"
	metaAISummonPanicked      = "panic"
)

var metaAISummonDebugResults = map[string]struct{}{
	metaAISummonAccepted:      {},
	metaAISummonRejected:      {},
	metaAISummonNotReady:      {},
	metaAISummonRequestFailed: {},
	metaAISummonNoClient:      {},
	metaAISummonPanicked:      {},
}

// writeMetaAISummonDebugLog records one summon as fixed words. The server code
// distinguishes rejections and is the only dynamic part; it is limited to the
// sanitizer's alphabet and dropped otherwise. Server text, message text, IDs,
// and the summon token never reach the line.
func writeMetaAISummonDebugLog(result, serverCode string) {
	if os.Getenv("M_TUI_DEBUG_LOG") == "" {
		return
	}
	if _, ok := metaAISummonDebugResults[result]; !ok {
		return
	}
	reason := "result=" + result
	if result == metaAISummonRejected && serverCode != "" && serverCode == sanitizeMediaDebugEnum(serverCode) {
		reason += " error=" + serverCode
	}
	writeDebugLogLine("meta_ai_summon", reason)
}

func ravenNotifActionForm(notif *waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage) string {
	if notif == nil || notif.ActionType == nil {
		return "unset"
	}
	switch *notif.ActionType {
	case waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_PLAYED:
		return "played"
	case waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_SCREENSHOT:
		return "screenshot"
	case waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_FORCE_DISABLE:
		return "force_disable"
	default:
		return "unknown"
	}
}

func ravenNotifTimestampForm(notif *waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage) string {
	if notif == nil || notif.ActionTimestamp == nil {
		return "unset"
	}
	value := *notif.ActionTimestamp
	if value == 0 {
		return "zero"
	}
	magnitude := uint64(value)
	if value < 0 {
		// This also handles MinInt64 without overflowing.
		magnitude = uint64(-(value + 1)) + 1
	}
	digits := 0
	for magnitude > 0 {
		digits++
		magnitude /= 10
	}
	switch digits {
	case 10:
		return "s"
	case 13:
		return "ms"
	case 16:
		return "us"
	default:
		return "other"
	}
}

// ravenNotifMetadataForm returns a presence category and descriptor field
// names only. Franking is ignored for the category, but remains visible in the
// name list so a franking-only form is distinguishable from absent metadata.
func ravenNotifMetadataForm(metadata *waMsgApplication.MessageApplication_Metadata) (string, string) {
	if metadata == nil {
		return "none", "none"
	}
	reflected := metadata.ProtoReflect()
	fields := reflected.Descriptor().Fields()
	names := make([]string, 0, fields.Len())
	nonFranking := false
	for i := 0; i < fields.Len(); i++ {
		field := fields.Get(i)
		if !reflected.Has(field) {
			continue
		}
		name := string(field.Name())
		names = append(names, name)
		if !strings.HasPrefix(name, "franking") {
			nonFranking = true
		}
	}
	sort.Strings(names)
	category := "empty"
	if nonFranking {
		category = "set"
	}
	if len(names) == 0 {
		return category, "none"
	}
	return category, strings.Join(names, "+")
}

func ravenNotifRemoteSameChat(chat waTypes.JID, keyRemote string) bool {
	if keyRemote == "" {
		return false
	}
	remote, err := waTypes.ParseJID(keyRemote)
	return err == nil && encryptedSameChat(chat, remote)
}

// writeRavenNotifFormDebugLog writes only fixed categories, booleans, and
// protobuf descriptor field names. It never formats IDs, JIDs, timestamps, or
// metadata values.
func writeRavenNotifFormDebugLog(
	source string,
	chat waTypes.JID,
	group, senderSelf bool,
	notif *waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage,
	metadata *waMsgApplication.MessageApplication_Metadata,
) {
	if !viewOnceDebugEnabled() {
		return
	}
	switch source {
	case "live", "history", "out":
	default:
		return
	}
	key := notif.GetKey()
	keyRemote := key != nil && key.GetRemoteJID() != ""
	keyParticipant := key != nil && key.GetParticipant() != ""
	keyID := key != nil && key.GetID() != ""
	keyFromMe := key != nil && key.GetFromMe()
	metadataCategory, metadataFields := ravenNotifMetadataForm(metadata)
	reason := fmt.Sprintf(
		"\"action=%s ts=%s key_remote=%t key_remote_same_chat=%t key_from_me=%t key_participant=%t key_id=%t sender_self=%t group=%t source=%s metadata=%s\" metadata_fields=%s",
		ravenNotifActionForm(notif), ravenNotifTimestampForm(notif),
		keyRemote, ravenNotifRemoteSameChat(chat, key.GetRemoteJID()), keyFromMe,
		keyParticipant, keyID, senderSelf, group, source, metadataCategory, metadataFields,
	)
	writeDebugLogLine("raven_notif_form", reason)
}

func writeRavenNotifFormDebugLogForEvent(
	evt *events.FBMessage,
	notif *waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage,
	source string,
) {
	if evt == nil {
		writeRavenNotifFormDebugLog(source, waTypes.JID{}, false, false, notif, nil)
		return
	}
	var metadata *waMsgApplication.MessageApplication_Metadata
	if evt.FBApplication != nil {
		metadata = evt.FBApplication.GetMetadata()
	}
	group := evt.Info.IsGroup || evt.Info.Chat.Server == waTypes.GroupServer
	writeRavenNotifFormDebugLog(source, evt.Info.Chat, group, evt.Info.IsFromMe, notif, metadata)
}

// writeViewOnceDebugLog accepts only fixed vocabulary and booleans. Payload
// URLs, paths, keys, hashes, thumbnails, sizes, and message IDs never enter
// the line.
func writeViewOnceDebugLog(form, typ, media, source string, hasPath, hasKey bool) {
	if !viewOnceDebugEnabled() {
		return
	}
	if _, ok := viewOnceDebugForms[form]; !ok {
		return
	}
	if _, ok := viewOnceDebugTypes[typ]; !ok {
		return
	}
	if _, ok := viewOnceDebugMedia[media]; !ok {
		return
	}
	if _, ok := viewOnceDebugSources[source]; !ok {
		return
	}
	reason := "form=" + form + " type=" + typ + " media=" + media + " source=" + source +
		" has_path=" + strconv.FormatBool(hasPath) + " has_key=" + strconv.FormatBool(hasKey)
	writeDebugLogLine("view_once", reason)
}

// writeArmadilloXMADebugLog records which XMA target type arrived and which
// readable fields were present. It never logs message text, titles, links,
// dataclass content, the botResponseID value or any other ID. Logging is off
// unless M_TUI_DEBUG_LOG names a file.
func writeArmadilloXMADebugLog(targetType waArmadilloXMA.ExtendedContentMessage_ExtendedContentType, source string,
	hasText, hasTitle, hasLink, hasDataclass, hasBotResponseID, senderIsMetaAI bool) {
	if os.Getenv("M_TUI_DEBUG_LOG") == "" {
		return
	}
	if source != "live" && source != "history" {
		return
	}
	name, ok := waArmadilloXMA.ExtendedContentMessage_ExtendedContentType_name[int32(targetType)]
	if !ok || name == "" {
		name = "unknown"
	}
	reason := "target_type=" + name + " source=" + source +
		" has_text=" + strconv.FormatBool(hasText) +
		" has_title=" + strconv.FormatBool(hasTitle) +
		" has_link=" + strconv.FormatBool(hasLink) +
		" has_dataclass=" + strconv.FormatBool(hasDataclass) +
		" has_bot_response_id=" + strconv.FormatBool(hasBotResponseID) +
		" sender_is_meta_ai=" + strconv.FormatBool(senderIsMetaAI)
	writeDebugLogLine("armadillo_xma", reason)
}

// writeAIDataclassDebugLog records, for an AI response XMA that carries a
// dataclass, whether the dataclass yielded readable text and its structural
// shape. The shape contains only key paths, value kinds and __typename names:
// no dataclass text, URLs, IDs or lengths ever reach the line. No shape work
// happens at all unless M_TUI_DEBUG_LOG names a file.
func writeAIDataclassDebugLog(content *waArmadilloXMA.ExtendedContentMessage, source string) {
	if os.Getenv("M_TUI_DEBUG_LOG") == "" {
		return
	}
	if content == nil || (source != "live" && source != "history") {
		return
	}
	if !isAIResponseXMAType(content.GetTargetType()) {
		return
	}
	raw := content.GetXmaDataclass()
	if raw == "" {
		return
	}
	reason := "source=" + source +
		" text_found=" + strconv.FormatBool(aiReplyTextFromDataclass(raw) != "") +
		" shape=" + aiDataclassShape(raw)
	writeDebugLogLine("ai_dataclass", reason)
}

// writeUndecryptableDebugLog reduces an undecryptable event to fixed words. The
// chat and sender JIDs, message IDs and any content never reach the line.
func writeUndecryptableDebugLog(evt *events.UndecryptableMessage) {
	if os.Getenv("M_TUI_DEBUG_LOG") == "" || evt == nil {
		return
	}
	kind := "unknown"
	switch {
	case evt.UnavailableType == events.UnavailableTypeViewOnce:
		kind = "view_once"
	case evt.UnavailableType == events.UnavailableTypeSenderDrop:
		kind = "sender_drop"
	case evt.DecryptFailMode == events.DecryptFailHide:
		kind = "decrypt_fail_hide"
	case evt.DecryptFailMode == events.DecryptFailShow:
		kind = "decrypt_fail_show"
	}
	writeDebugLogLine("undecryptable", "kind="+kind+" is_unavailable="+strconv.FormatBool(evt.IsUnavailable))
}

func writeDebugLogLine(kind, reason string) {
	path := os.Getenv("M_TUI_DEBUG_LOG")
	if path == "" {
		return
	}
	line := fmt.Sprintf("%s kind=%s reason=%s\n", time.Now().UTC().Format(time.RFC3339Nano), kind, reason)
	encryptedDebugLogMu.Lock()
	defer encryptedDebugLogMu.Unlock()
	file, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return
	}
	if err := restrictFile(path, file); err != nil {
		_ = file.Close()
		return
	}
	_, _ = file.WriteString(line)
	_ = file.Close()
}

func debugEncryptedReactionResult(result reactionApplyResult) {
	switch result {
	case reactionResultPending:
		writeEncryptedDebugLog("reaction", "reaction waiting: target not cached")
	case reactionResultApplied:
		writeEncryptedDebugLog("reaction", "reaction applied")
	case reactionResultDropped:
		writeEncryptedDebugLog("reaction", "reaction dropped: reaction not applied")
	}
}

func debugEncryptedConversionDrop(kind string) {
	switch kind {
	case "reaction":
		writeEncryptedDebugLog(kind, "reaction dropped: invalid payload")
	case "revoke":
		writeEncryptedDebugLog(kind, "revoke dropped: invalid payload")
	case "reply":
		writeEncryptedDebugLog(kind, "reply dropped: invalid payload")
	case "edit":
		writeEncryptedDebugLog(kind, "edit dropped: invalid payload")
	default:
		// For content-type kinds (armadillo_*, location, etc.), log the
		// type name with a generic drop reason. Only the type name is
		// logged, never text, links or IDs.
		writeEncryptedDebugLog(kind, "message dropped: invalid payload")
	}
}
