package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

func TestTimeoutForOp(t *testing.T) {
	if timeoutForOp("start") != 75*time.Second {
		t.Fatalf("startup timeout = %v, want 75s", timeoutForOp("start"))
	}
	if timeoutForOp("send") != requestTimeout {
		t.Fatalf("send timeout = %v, want %v", timeoutForOp("send"), requestTimeout)
	}
	for _, op := range []string{"attach", "download"} {
		if timeoutForOp(op) != 75*time.Second {
			t.Fatalf("%s timeout = %v, want 75s", op, timeoutForOp(op))
		}
	}
}

func TestParseThreadID(t *testing.T) {
	if id, err := parseThreadID("123"); err != nil || id != 123 {
		t.Fatalf("valid ID rejected: %d, %v", id, err)
	}
	for _, raw := range []string{"", "01", "+1", " 1", "1.0", "-1", "abc"} {
		if _, err := parseThreadID(raw); err == nil {
			t.Errorf("invalid ID %q accepted", raw)
		}
	}
}

func TestServeOneResponsePerRequestAndEOF(t *testing.T) {
	a := newRouterTestApp(t, &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice"}},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 2, ThreadType: table.ONE_TO_ONE, Snippet: "preview",
		}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "m1", SenderId: 2, Text: "hello", TimestampMs: 1,
		}},
	})
	a.lightspeed = &routerTestLightspeed{}
	input := strings.Join([]string{
		`{"op":"conversations"}`,
		`not-json`,
		`{"op":"messages","id":"2"}`,
		`{"op":"messages","id":"999"}`,
		`{"op":"conversations"}`,
	}, "\n")
	var output bytes.Buffer
	if err := serve(context.Background(), a, strings.NewReader(input), &output); err != nil {
		t.Fatalf("serve returned error: %v", err)
	}
	lines := strings.Split(strings.TrimSuffix(output.String(), "\n"), "\n")
	if len(lines) != 5 {
		t.Fatalf("got %d responses for 5 requests: %q", len(lines), output.String())
	}
	var first map[string]any
	if err := json.Unmarshal([]byte(lines[0]), &first); err != nil {
		t.Fatal(err)
	}
	if conversations, ok := first["conversations"].([]any); !ok || len(conversations) != 1 {
		t.Fatalf("missing conversations list: %s", lines[0])
	}
	var malformed map[string]any
	if err := json.Unmarshal([]byte(lines[1]), &malformed); err != nil || malformed["error"] == "" {
		t.Fatalf("malformed request did not get an error response: %s", lines[1])
	}
	var messages map[string]any
	if err := json.Unmarshal([]byte(lines[2]), &messages); err != nil {
		t.Fatal(err)
	}
	if items, ok := messages["messages"].([]any); !ok || len(items) != 1 {
		t.Fatalf("missing messages list: %s", lines[2])
	}
	var unknown map[string]any
	if err := json.Unmarshal([]byte(lines[3]), &unknown); err != nil || !strings.Contains(unknown["error"].(string), "unknown conversation") {
		t.Fatalf("unknown ID did not get a safe error: %s", lines[3])
	}
}

func TestServeWritesExplicitEmptyMessages(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	a.lightspeed = &routerTestLightspeed{}
	input := "{\"op\":\"conversations\"}\n{\"op\":\"messages\",\"id\":\"2\"}\n"
	var output bytes.Buffer
	if err := serve(context.Background(), a, strings.NewReader(input), &output); err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(output.String()), "\n")
	if !strings.Contains(lines[0], `"conversations":[`) {
		t.Fatalf("conversations list is missing: %s", lines[0])
	}
	if !strings.Contains(lines[1], `"messages":[]`) {
		t.Fatalf("empty messages was not an explicit list: %s", lines[1])
	}
}

func TestServeOversizedLineGetsErrorAndStreamContinues(t *testing.T) {
	a := newRouterTestApp(t, nil)
	a.lightspeed = &routerTestLightspeed{}
	input := bytes.Repeat([]byte{' '}, maxRequestBytes+1)
	input = append(input, '\n')
	input = append(input, []byte("{\"op\":\"conversations\"}\n")...)
	var output bytes.Buffer
	if err := serve(context.Background(), a, bytes.NewReader(input), &output); err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(output.String()), "\n")
	if len(lines) != 2 || !strings.Contains(lines[0], "exceeds") || !strings.Contains(lines[1], `"conversations":[]`) {
		t.Fatalf("oversized request desynchronized stream: %q", output.String())
	}
}

func TestReadRequestLineAcceptsFinalLineAtEOF(t *testing.T) {
	line, tooLong, err := readRequestLine(bufio.NewReader(strings.NewReader(`{"op":"conversations"}`)))
	if err != nil || tooLong || !strings.Contains(string(line), "conversations") {
		t.Fatalf("final line was not returned: %q, %t, %v", line, tooLong, err)
	}
}

func TestAttachmentJSONFields(t *testing.T) {
	encryptedJSON, err := json.Marshal(conversation{ID: "1", Encrypted: true})
	if err != nil || !strings.Contains(string(encryptedJSON), `"encrypted":true`) {
		t.Fatalf("encrypted flag missing: %s, %v", encryptedJSON, err)
	}
	regularJSON, err := json.Marshal(conversation{ID: "2"})
	if err != nil || !strings.Contains(string(regularJSON), `"encrypted":false`) {
		t.Fatalf("false encrypted flag missing: %s, %v", regularJSON, err)
	}
	if strings.Contains(string(regularJSON), "thread_key") {
		t.Fatalf("empty thread key was not omitted: %s", regularJSON)
	}
	withThreadKey, err := json.Marshal(conversation{ID: "1000002", ThreadKey: "1000001"})
	if err != nil || !strings.Contains(string(withThreadKey), `"thread_key":"1000001"`) {
		t.Fatalf("thread key missing: %s, %v", withThreadKey, err)
	}
	withAttachment, err := json.Marshal(message{Sender: "Alice", Text: "file", AttachmentID: "att-1"})
	if err != nil || !strings.Contains(string(withAttachment), `"attachment_id":"att-1"`) {
		t.Fatalf("attachment ID missing: %s, %v", withAttachment, err)
	}
	withoutAttachment, err := json.Marshal(message{Sender: "Alice", Text: "hello"})
	if err != nil || strings.Contains(string(withoutAttachment), "attachment_id") {
		t.Fatalf("empty attachment ID was not omitted: %s, %v", withoutAttachment, err)
	}
	var req request
	if err := json.Unmarshal([]byte(`{"op":"download","id":"1","attachment_id":"att-1","path":"/tmp/out"}`), &req); err != nil {
		t.Fatal(err)
	}
	if req.Op != "download" || req.ID != "1" || req.AttachmentID != "att-1" || req.Path != "/tmp/out" {
		t.Fatalf("unexpected download request: %#v", req)
	}
}

func TestAttachDownloadRPCDelegateToPeer(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_GROUP))
	encrypted := &routerTestConfirmedEncrypted{
		attachmentID: "mid.$media", hasAttachment: true, data: []byte("payload"),
	}
	a.encrypted = encrypted

	if resp := a.handleRequest(context.Background(), request{Op: "attach", ID: "99"}); resp.Error == "" {
		t.Fatal("attach without a path unexpectedly succeeded")
	}
	if resp := a.handleRequest(context.Background(), request{Op: "download", ID: "99", Path: "unused"}); resp.Error == "" {
		t.Fatal("download without an attachment ID unexpectedly succeeded")
	}
	if len(encrypted.attachmentCalls) != 0 || len(encrypted.downloadCalls) != 0 {
		t.Fatal("invalid transfer request reached the peer")
	}

	attachResp := a.handleRequest(context.Background(), request{
		Op: "attach", ID: "99", Path: "/tmp/photo.png", Image: true,
	})
	if attachResp.Error != "" {
		t.Fatalf("attach: %s", attachResp.Error)
	}
	if len(encrypted.attachmentCalls) != 1 || encrypted.attachmentCalls[0] != (routerTestAttachmentCall{
		threadID: 99, path: "/tmp/photo.png", image: true,
	}) {
		t.Fatalf("unexpected attachment calls: %#v", encrypted.attachmentCalls)
	}
	if len(encrypted.groupCalls) != 1 || !encrypted.groupCalls[0].group {
		t.Fatalf("attach did not set group routing: %#v", encrypted.groupCalls)
	}

	destination := filepath.Join(t.TempDir(), "download.bin")
	downloadResp := a.handleRequest(context.Background(), request{
		Op: "download", ID: "99", AttachmentID: "mid.$media", Path: destination,
	})
	if downloadResp.Error != "" {
		t.Fatalf("download: %s", downloadResp.Error)
	}
	data, err := os.ReadFile(destination)
	if err != nil || string(data) != "payload" {
		t.Fatalf("unexpected downloaded data: %q, %v", data, err)
	}
	info, err := os.Stat(destination)
	if err != nil {
		t.Fatalf("stat download: %v", err)
	}
	if !isPrivate(destination, info, 0o600) {
		t.Fatalf("download permissions = %v", info.Mode())
	}
	if len(encrypted.downloadCalls) != 1 || encrypted.downloadCalls[0] != (routerTestDownloadCall{
		threadID: 99, messageID: "mid.$media",
	}) {
		t.Fatalf("unexpected download calls: %#v", encrypted.downloadCalls)
	}
}

func TestServeMessagesIncludeTimestampMs(t *testing.T) {
	a := newRouterTestApp(t, &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice"}},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 2, ThreadType: table.ONE_TO_ONE,
		}},
		LSInsertMessage: []*table.LSInsertMessage{
			{ThreadKey: 2, MessageId: "m1", SenderId: 2, Text: "one", TimestampMs: 1700000000123},
			{ThreadKey: 2, MessageId: "m2", SenderId: 2, Text: "two"},
		},
	})
	a.lightspeed = &routerTestLightspeed{}
	input := "{\"op\":\"messages\",\"id\":\"2\"}\n"
	var output bytes.Buffer
	if err := serve(context.Background(), a, strings.NewReader(input), &output); err != nil {
		t.Fatalf("serve returned error: %v", err)
	}
	var resp map[string]any
	if err := json.Unmarshal(bytes.TrimSpace(output.Bytes()), &resp); err != nil {
		t.Fatal(err)
	}
	items, ok := resp["messages"].([]any)
	if !ok || len(items) != 2 {
		t.Fatalf("missing messages list: %s", output.String())
	}
	first := items[0].(map[string]any)
	if got := first["timestamp_ms"]; got != float64(1700000000123) {
		t.Fatalf("timestamp_ms = %v, want 1700000000123", got)
	}
	second := items[1].(map[string]any)
	if got := second["timestamp_ms"]; got == nil {
		t.Fatalf("ingested message lost its timestamp: %s", output.String())
	}
	encoded, err := json.Marshal(message{Sender: "Alice", Text: "plain"})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), "timestamp_ms") {
		t.Fatalf("zero timestamp must be omitted, got %s", encoded)
	}
}
