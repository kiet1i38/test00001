package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strconv"
	"time"
	"unicode/utf8"
)

const (
	maxRequestBytes  = 1 << 20
	maxResponseBytes = 32 << 20
	maxMessageRunes  = 20000
	requestTimeout   = 12 * time.Second
	startupTimeout   = 75 * time.Second
	historyTimeout   = 75 * time.Second
)

type request struct {
	Op           string  `json:"op"`
	ID           string  `json:"id"`
	MessageID    string  `json:"message_id"`
	Text         string  `json:"text"`
	Path         string  `json:"path"`
	Image        bool    `json:"image"`
	ViewOnce     string  `json:"view_once,omitempty"`
	AttachmentID string  `json:"attachment_id"`
	PIN          *string `json:"pin"`
	IfVersion    uint64  `json:"if_version,omitempty"`
	Refresh      bool    `json:"refresh,omitempty"`
}

type response struct {
	Error         string           `json:"error,omitempty"`
	Code          string           `json:"code,omitempty"`
	Conversations *[]conversation  `json:"conversations,omitempty"`
	Messages      *[]message       `json:"messages,omitempty"`
	Version       uint64           `json:"version,omitempty"`
	Unchanged     bool             `json:"unchanged,omitempty"`
	History       *historyResponse `json:"history,omitempty"`
	Restore       *restoreResponse `json:"restore,omitempty"`
	Image         string           `json:"image,omitempty"`
	Mime          string           `json:"mime,omitempty"`
	ReplaysLeft   *int             `json:"replays_left,omitempty"`
	// Notices carries short, fixed texts for the TUI, such as a send that was
	// delivered while the follow-up failed. They never repeat message content.
	Notices []string `json:"notices,omitempty"`
}

type historyResponse struct {
	Status string `json:"status"`
	Added  int    `json:"added"`
	Reason string `json:"reason,omitempty"`
}

type restoreResponse struct {
	Status            string `json:"status"`
	AttemptsRemaining *int   `json:"attempts_remaining,omitempty"`
	Reason            string `json:"reason,omitempty"`
}

type conversation struct {
	ID        string `json:"id"`
	Title     string `json:"title"`
	Preview   string `json:"preview"`
	Encrypted bool   `json:"encrypted"`
	ThreadKey string `json:"thread_key,omitempty"`
}

type messageReplyTo struct {
	ID     string `json:"id,omitempty"`
	Sender string `json:"sender"`
	Text   string `json:"text"`
}

type messageReaction struct {
	Emoji string `json:"emoji"`
	Count int    `json:"count"`
	Mine  bool   `json:"mine"`
}

type message struct {
	Sender           string             `json:"sender"`
	Text             string             `json:"text"`
	AttachmentID     string             `json:"attachment_id,omitempty"`
	AttachmentKind   string             `json:"attachment_kind,omitempty"`
	AttachmentSize   int64              `json:"attachment_size,omitempty"`
	ID               string             `json:"id,omitempty"`
	FromMe           bool               `json:"from_me,omitempty"`
	ReplyTo          *messageReplyTo    `json:"reply_to,omitempty"`
	Reactions        *[]messageReaction `json:"reactions,omitempty"`
	Unsent           bool               `json:"unsent,omitempty"`
	TimestampMs      int64              `json:"timestamp_ms,omitempty"`
	AttachmentWidth  int64              `json:"attachment_width,omitempty"`
	AttachmentHeight int64              `json:"attachment_height,omitempty"`
	ViewOnce         string             `json:"view_once,omitempty"`
}

func errorResponse(format string, args ...any) response {
	return response{Error: fmt.Sprintf(format, args...)}
}

func conversationResponse(items []conversation) response {
	return response{Conversations: &items}
}

func messageResponse(items []message) response {
	return response{Messages: &items}
}

// maxPendingNotices bounds the notices waiting for the TUI, so a run of failed
// summons cannot grow the helper's memory.
const maxPendingNotices = 4

// queueNotice records a short, fixed text for the TUI to show later. The caller
// must never pass message text, a token or any other per-message content.
func (a *app) queueNotice(notice string) {
	if a == nil || notice == "" {
		return
	}
	a.noticeMu.Lock()
	defer a.noticeMu.Unlock()
	if len(a.notices) >= maxPendingNotices {
		a.notices = a.notices[1:]
	}
	a.notices = append(a.notices, notice)
}

// takeNotices returns and forgets the queued notices, so each is shown once.
func (a *app) takeNotices() []string {
	if a == nil {
		return nil
	}
	a.noticeMu.Lock()
	defer a.noticeMu.Unlock()
	if len(a.notices) == 0 {
		return nil
	}
	notices := a.notices
	a.notices = nil
	return notices
}

func (a *app) handleRequest(ctx context.Context, req request) response {
	switch req.Op {
	case "start":
		if err := a.start(ctx); err != nil {
			return response{Error: err.Error(), Code: errorCode(err)}
		}
		return response{}
	case "conversations":
		items, version, unchanged, err := a.conversationsIfChanged(req.IfVersion)
		if err != nil {
			return response{Error: err.Error()}
		}
		if unchanged {
			return response{Version: version, Unchanged: true}
		}
		resp := conversationResponse(items)
		resp.Version = version
		return resp
	case "messages":
		threadID, err := parseThreadID(req.ID)
		if err != nil {
			return response{Error: err.Error()}
		}
		items, version, unchanged, err := a.messagesIfChangedWithRefresh(ctx, threadID, req.IfVersion, req.Refresh)
		if err != nil {
			return response{Error: err.Error()}
		}
		if unchanged {
			return response{Version: version, Unchanged: true}
		}
		resp := messageResponse(items)
		resp.Version = version
		return resp
	case "send":
		threadID, err := parseThreadID(req.ID)
		if err != nil {
			return response{Error: err.Error()}
		}
		if req.Text == "" {
			return errorResponse("send requires non-empty text")
		}
		if utf8.RuneCountInString(req.Text) > maxMessageRunes {
			return errorResponse("send text exceeds the %d-character limit", maxMessageRunes)
		}
		if err := a.send(ctx, threadID, req.Text); err != nil {
			return response{Error: err.Error()}
		}
		return response{}
	case "reply", "react", "unsend":
		threadID, messageID, err := parseMessageActionRequest(req)
		if err != nil {
			return response{Error: err.Error()}
		}
		switch req.Op {
		case "reply":
			if req.Text == "" {
				return errorResponse("reply requires non-empty text")
			}
			if utf8.RuneCountInString(req.Text) > maxMessageRunes {
				return errorResponse("reply text exceeds the %d-character limit", maxMessageRunes)
			}
			err = a.reply(ctx, threadID, messageID, req.Text)
		case "react":
			if err = validateEncryptedReactionEmoji(req.Text); err == nil {
				err = a.react(ctx, threadID, messageID, req.Text)
			}
		case "unsend":
			err = a.unsend(ctx, threadID, messageID)
		}
		if err != nil {
			return response{Error: err.Error()}
		}
		return response{}
	// open_view_once accepts {"op":"open_view_once","id":"<thread>","message_id":"<message>"}
	// and returns {"image":"<base64>","mime":"image/...","replays_left":n}.
	case "open_view_once":
		threadID, messageID, err := parseMessageActionRequest(req)
		if err != nil {
			return response{Error: err.Error()}
		}
		result, err := a.openViewOnce(ctx, threadID, messageID)
		if err != nil {
			return response{Error: err.Error()}
		}
		return response{Image: result.image, Mime: result.mime, ReplaysLeft: &result.replaysLeft}
	// attach accepts {"op":"attach","id":"<thread>","path":"<file>","image":bool,
	// "view_once":""} for an ordinary attachment, or "view_once":"once" / "replay".
	case "attach":
		if _, err := parseViewOnceSendMode(req.ViewOnce); err != nil {
			writeViewOnceSendDebugLog("refused")
			return response{Error: err.Error()}
		}
		threadID, err := parseThreadID(req.ID)
		if err != nil {
			return response{Error: err.Error()}
		}
		if req.Path == "" {
			return errorResponse("attach requires a path")
		}
		if err := a.attachWithViewOnce(ctx, threadID, req.Path, req.Image, req.ViewOnce); err != nil {
			return response{Error: err.Error()}
		}
		return response{}
	case "download":
		threadID, err := parseThreadID(req.ID)
		if err != nil {
			return response{Error: err.Error()}
		}
		if req.AttachmentID == "" {
			return errorResponse("download requires an attachment_id")
		}
		if req.Path == "" {
			return errorResponse("download requires a path")
		}
		if err := a.download(ctx, threadID, req.AttachmentID, req.Path); err != nil {
			return response{Error: err.Error()}
		}
		return response{}
	case "history":
		threadID, err := parseThreadID(req.ID)
		if err != nil {
			return response{Error: err.Error()}
		}
		history, err := a.loadOlderHistory(ctx, threadID)
		if err != nil {
			return response{Error: err.Error()}
		}
		return response{History: &history}
	case "restore":
		if req.PIN != nil {
			defer func() {
				*req.PIN = ""
				req.PIN = nil
			}()
		}
		restore := a.restoreHistory(ctx, req.PIN)
		return response{Restore: &restore}
	default:
		return errorResponse("unknown op; expected start, conversations, messages, history, restore, send, reply, react, unsend, open_view_once, attach, or download")
	}
}

func parseThreadID(raw string) (int64, error) {
	if raw == "" {
		return 0, errors.New("request requires a conversation id")
	}
	id, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || id <= 0 || strconv.FormatInt(id, 10) != raw {
		return 0, errors.New("conversation id must be a positive decimal integer from the conversations response")
	}
	return id, nil
}

func parseMessageActionRequest(req request) (int64, string, error) {
	threadID, err := parseThreadID(req.ID)
	if err != nil {
		return 0, "", err
	}
	if req.MessageID == "" {
		return 0, "", errors.New("message action requires a message_id")
	}
	return threadID, req.MessageID, nil
}

func timeoutForOp(op string) time.Duration {
	switch op {
	case "start", "attach", "download", "open_view_once":
		return startupTimeout
	case "history", "restore":
		return historyTimeout
	default:
		return requestTimeout
	}
}

func serve(ctx context.Context, a *app, input io.Reader, output io.Writer) error {
	reader := bufio.NewReader(input)
	writer := bufio.NewWriter(output)
	for {
		line, tooLong, err := readRequestLine(reader)
		if errors.Is(err, io.EOF) {
			return nil
		} else if err != nil {
			return err
		}

		var resp response
		if tooLong {
			resp = errorResponse("request exceeds the %d-byte limit", maxRequestBytes)
		} else {
			line = bytes.TrimSuffix(line, []byte{'\n'})
			line = bytes.TrimSuffix(line, []byte{'\r'})
			var req request
			decodeErr := json.Unmarshal(line, &req)
			clear(line)
			line = nil
			if decodeErr != nil {
				resp = errorResponse("invalid JSON request")
			} else {
				requestCtx, cancel := context.WithTimeout(ctx, timeoutForOp(req.Op))
				resp = a.handleRequest(requestCtx, req)
				if req.PIN != nil {
					*req.PIN = ""
					req.PIN = nil
				}
				cancel()
				if resp.Error == "" {
					// Notices ride on a successful response, so the TUI sees
					// them without a second stream to read.
					resp.Notices = a.takeNotices()
				}
			}
		}

		encoded, err := json.Marshal(resp)
		if err != nil {
			return err
		}
		if len(encoded) > maxResponseBytes {
			encoded, err = json.Marshal(errorResponse("response exceeds the %d-byte limit", maxResponseBytes))
			if err != nil {
				return err
			}
		}
		if _, err := writer.Write(encoded); err != nil {
			return err
		}
		if err := writer.WriteByte('\n'); err != nil {
			return err
		}
		if err := writer.Flush(); err != nil {
			return err
		}
	}
}

func readRequestLine(reader *bufio.Reader) ([]byte, bool, error) {
	var line []byte
	tooLong := false
	for {
		fragment, err := reader.ReadSlice('\n')
		if !tooLong {
			if len(line)+len(fragment) > maxRequestBytes {
				tooLong = true
				line = nil
			} else {
				line = append(line, fragment...)
			}
		}
		switch err {
		case nil:
			return line, tooLong, nil
		case bufio.ErrBufferFull:
			continue
		case io.EOF:
			if len(line) == 0 && !tooLong {
				return nil, false, io.EOF
			}
			return line, tooLong, nil
		default:
			return nil, false, err
		}
	}
}
