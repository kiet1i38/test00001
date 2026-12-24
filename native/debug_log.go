package main

import (
	"fmt"
	"os"
	"strings"
	"sync"
	"time"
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
	"unknown":  {},
	"message":  {},
	"reply":    {},
	"reaction": {},
	"revoke":   {},
	"media":    {},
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
	default:
		writeEncryptedDebugLog("message", "message dropped: invalid payload")
	}
}
