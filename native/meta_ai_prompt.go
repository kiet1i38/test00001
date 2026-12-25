package main

import (
	"context"
	"crypto/rand"
	"encoding/base32"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"google.golang.org/protobuf/proto"
)

const (
	// metaAISummonTaskLabel and metaAISummonQueueName are the Lightspeed label
	// and queue of the summon task. Only an encrypted prompt issues it.
	metaAISummonTaskLabel = "734"
	metaAISummonQueueName = "genai_e2ee_summon"

	// metaAISummonTokenBytes is the raw token size; 32 bytes encode to 52
	// characters of unpadded base32.
	metaAISummonTokenBytes = 32

	// metaAISummonTimeout bounds one summon, so the background goroutine cannot
	// outlive the send it belongs to for long.
	metaAISummonTimeout = 15 * time.Second

	// metaAISummonFailedNotice is the fixed text the TUI shows when the message
	// was delivered but the summon was not. It never carries message text.
	metaAISummonFailedNotice = "Message sent, but Meta AI could not be asked."
)

// metaAIPromptMentionPrefixes lists the accepted leading spellings of a Meta AI
// mention. Comparison is case insensitive, but the spelling itself stays
// explicit so free text that merely mentions "Meta AI" is never rewritten.
var metaAIPromptMentionPrefixes = [...]string{"@Meta AI", "@MetaAI"}

// metaAIPromptMention is the leading Meta AI mention of an outgoing message.
// Offset and length count UTF-16 code units, including the leading "@", so both
// transports annotate the same run of text.
type metaAIPromptMention struct {
	offset int
	length int
}

// detectMetaAIPromptMention reports whether text opens with an intentional Meta
// AI prompt: after trimmed leading whitespace, an accepted mention spelling,
// then whitespace and a nonempty question. The mention must be the whole leading
// token, so mid-sentence text, addresses such as bob@Meta AI and partial
// spellings never mark a prompt. The message text itself is never modified.
func detectMetaAIPromptMention(text string) (metaAIPromptMention, bool) {
	if text == "" {
		return metaAIPromptMention{}, false
	}
	start := len(text) - len(strings.TrimLeftFunc(text, unicode.IsSpace))
	rest := text[start:]
	for _, prefix := range metaAIPromptMentionPrefixes {
		if len(rest) < len(prefix) || !strings.EqualFold(rest[:len(prefix)], prefix) {
			continue
		}
		after := rest[len(prefix):]
		first, size := utf8.DecodeRuneInString(after)
		if size == 0 || !unicode.IsSpace(first) || strings.TrimSpace(after) == "" {
			continue
		}
		return metaAIPromptMention{
			offset: utf16CodeUnits(text[:start]),
			length: utf16CodeUnits(rest[:len(prefix)]),
		}, true
	}
	return metaAIPromptMention{}, false
}

// utf16CodeUnits returns the UTF-16 length of text, the unit both mention
// formats use for offsets and lengths.
func utf16CodeUnits(text string) int {
	units := 0
	for _, r := range text {
		if r > 0xFFFF {
			units += 2
			continue
		}
		units++
	}
	return units
}

// metaAIPromptMentionData annotates the leading Meta AI mention on a Lightspeed
// text task. The AI mention type keeps the mention pointing at the assistant
// account instead of the message text being rewritten.
func metaAIPromptMentionData(mention metaAIPromptMention) *socket.MentionData {
	mentions := socket.Mentions{{
		ID:     metaAIMessengerID,
		Offset: mention.offset,
		Length: mention.length,
		Type:   socket.MentionTypeAI,
	}}
	return mentions.ToData()
}

// metaAIPromptCommands annotates the leading Meta AI mention on an encrypted
// consumer text message. The command type and its UTF-16 range point at the
// mention, the validation token is the summon token generated for this message,
// and the text stays as typed. Without a token the text is not a prompt and
// carries no command.
func metaAIPromptCommands(text, summonToken string) []*waCommon.Command {
	mention, ok := detectMetaAIPromptMention(text)
	if !ok || summonToken == "" {
		return nil
	}
	return []*waCommon.Command{{
		CommandType:     waCommon.Command_AI.Enum(),
		Offset:          proto.Uint32(uint32(mention.offset)),
		Length:          proto.Uint32(uint32(mention.length)),
		ValidationToken: proto.String(summonToken),
	}}
}

// newMetaAISummonToken returns a fresh summon token: 32 random bytes in
// unpadded uppercase base32, 52 characters. The same token goes into the
// message's AI command and into the summon task, which is what ties the two
// together.
func newMetaAISummonToken() (string, error) {
	buf := make([]byte, metaAISummonTokenBytes)
	if _, err := rand.Read(buf); err != nil {
		return "", fmt.Errorf("generate Meta AI summon token: %w", err)
	}
	return base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(buf), nil
}

// metaAISummonPayload is the task body of a summon. The official client sends
// exactly these four keys.
type metaAISummonPayload struct {
	ServerThreadKey int64  `json:"server_thread_key"`
	SummonToken     string `json:"summon_token"`
	SummonMsgOtid   string `json:"summon_msg_otid"`
	SummonMsgText   string `json:"summon_msg_text"`
}

// metaAISummonTask asks Lightspeed to summon Meta AI for one encrypted message
// that was already delivered.
type metaAISummonTask struct {
	payload metaAISummonPayload
}

func (t *metaAISummonTask) GetLabel() string {
	return metaAISummonTaskLabel
}

func (t *metaAISummonTask) Create() (any, string) {
	return t.payload, metaAISummonQueueName
}

// metaAISummonTaskFor builds the summon task of a confirmed message. Lightspeed
// knows the chat by its thread key, so the encrypted chat ID is only the
// fallback for a chat that has no Lightspeed key yet.
func metaAISummonTaskFor(thread threadSnapshot, messageID, text, summonToken string) *metaAISummonTask {
	serverThreadKey := thread.lightspeedID
	if serverThreadKey == 0 {
		serverThreadKey = thread.id
	}
	return &metaAISummonTask{payload: metaAISummonPayload{
		ServerThreadKey: serverThreadKey,
		SummonToken:     summonToken,
		SummonMsgOtid:   messageID,
		SummonMsgText:   text,
	}}
}

// metaAISummonTokenFor returns the summon token of a message: a fresh token when
// the text is a Meta AI prompt, and nothing otherwise. It runs in the app layer,
// so the command and the summon share one token per message.
func (a *app) metaAISummonTokenFor(text string) (string, error) {
	if _, ok := detectMetaAIPromptMention(text); !ok {
		return "", nil
	}
	summonToken, err := newMetaAISummonToken()
	if err != nil {
		// Nothing was sent yet, so a retry is safe and the send may fail.
		return "", errors.New("could not prepare the Meta AI prompt; the message was not sent")
	}
	return summonToken, nil
}

// summonMetaAI asks Meta AI about the encrypted message that was just confirmed.
// An empty token means the text was not a prompt and nothing is issued. The
// request runs on its own goroutine: the message is already delivered, so the
// send response must not wait for it.
func (a *app) summonMetaAI(thread threadSnapshot, messageID, text, summonToken string) {
	if a == nil || summonToken == "" || messageID == "" || text == "" {
		return
	}
	a.mu.Lock()
	client := a.lightspeed
	a.mu.Unlock()
	task := metaAISummonTaskFor(thread, messageID, text, summonToken)
	a.summonWG.Add(1)
	go func() {
		defer a.summonWG.Done()
		if a.runMetaAISummon(client, task) {
			a.startMetaAISummonFollowUp(thread, messageID)
		}
	}()
}

// runMetaAISummon issues the summon once and never retries it. A failure is not
// an error for the caller: the message itself was delivered, and an error would
// invite the user to send it again. The notice carries fixed text, never the
// message or the token. The debug log gets one line per summon.
func (a *app) runMetaAISummon(client lightspeedAPI, task *metaAISummonTask) bool {
	result := ""
	serverCode := ""
	defer func() {
		// The send already succeeded; a panic here must not take the helper
		// down nor turn into a send error, so it is reported like any other
		// failed summon.
		if recover() != nil {
			result = metaAISummonPanicked
			serverCode = ""
			a.queueNotice(metaAISummonFailedNotice)
		}
		writeMetaAISummonDebugLog(result, serverCode)
	}()
	if client == nil {
		result = metaAISummonNoClient
		a.queueNotice(metaAISummonFailedNotice)
		return false
	}
	ctx := a.ctx
	if ctx == nil {
		ctx = context.Background()
	}
	ctx, cancel := context.WithTimeout(ctx, metaAISummonTimeout)
	defer cancel()
	if err := client.WaitUntilCanSendMessages(ctx, sendWaitTimeout); err != nil {
		result = metaAISummonNotReady
		a.queueNotice(metaAISummonFailedNotice)
		return false
	}
	tbl, err := client.ExecuteTasks(ctx, task)
	if err != nil {
		result = metaAISummonRequestFailed
		a.queueNotice(metaAISummonFailedNotice)
		return false
	}
	if tbl != nil {
		a.cache.ingest(tbl)
		client.PostHandlePublishResponse(tbl)
	}
	// The call carries only the summon task, so any failed-task or error record
	// in the answer rejected it even though ExecuteTasks returned no error. A
	// nil table with a nil error stays accepted.
	if tbl != nil && (len(tbl.LSHandleFailedTask) > 0 || len(tbl.LSIssueNewError) > 0) {
		for _, issue := range tbl.LSIssueNewError {
			if issue != nil {
				serverCode = metaAISummonErrorCode(issue.ErrorCode)
			}
		}
		result = metaAISummonRejected
		a.queueNotice(metaAISummonFailedNotice)
		return false
	}
	result = metaAISummonAccepted
	return true
}

// metaAIMentionPending reports whether messageID is still waiting for a Meta AI
// reply in threadID.
func (a *app) metaAIMentionPending(threadID int64, messageID string) bool {
	if a == nil || threadID <= 0 || messageID == "" {
		return false
	}
	for _, mention := range a.aiReplyRecoveryMentions(threadID) {
		if mention.id == messageID {
			return true
		}
	}
	return false
}

// startMetaAISummonFollowUp pulls the newest encrypted archive page on a short
// schedule right after Meta AI accepts a summon, so the reply lands in the
// cache automatically within seconds without requiring manual Ctrl+R.
func (a *app) startMetaAISummonFollowUp(thread threadSnapshot, messageID string) {
	if a == nil || !thread.encrypted || thread.id <= 0 || messageID == "" {
		return
	}
	if !a.aiReplyRecoveryReady() {
		return
	}
	ctx := a.ctx
	if ctx == nil || ctx.Err() != nil {
		return
	}
	go func() {
		delays := [...]time.Duration{
			2000 * time.Millisecond,
			2000 * time.Millisecond,
			2500 * time.Millisecond,
			3500 * time.Millisecond,
			4500 * time.Millisecond,
		}
		for _, wait := range delays {
			timer := time.NewTimer(wait)
			select {
			case <-ctx.Done():
				timer.Stop()
				return
			case <-timer.C:
			}
			if !a.metaAIMentionPending(thread.id, messageID) {
				return
			}
			if !a.aiReplyRecoveryReady() || a.catchupRunningFor(thread.id) {
				continue
			}
			lock := a.historyLock(thread.id)
			if !lock.TryLock() {
				continue
			}
			syncCtx, cancel := context.WithTimeout(ctx, a.aiReplyRecoveryRunTimeout())
			_ = a.readNewestEncryptedHistoryPage(syncCtx, thread)
			cancel()
			lock.Unlock()
			if !a.metaAIMentionPending(thread.id, messageID) {
				a.finishAIReplyRecovery(thread.id)
				return
			}
		}
	}()
}

// metaAISummonErrorCode turns a server error code into the only dynamic text a
// summon may log: digits are all the sanitizer keeps, so anything else is
// dropped instead of reaching the log.
func metaAISummonErrorCode(code int64) string {
	if code == 0 {
		return ""
	}
	text := strconv.FormatInt(code, 10)
	if text != sanitizeMediaDebugEnum(text) {
		return ""
	}
	return text
}

// waitForSummons gives the background summons a bounded chance to finish, so
// none of them writes into the cache after it closes.
func (a *app) waitForSummons(timeout time.Duration) {
	done := make(chan struct{})
	go func() {
		a.summonWG.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(timeout):
	}
}
