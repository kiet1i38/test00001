package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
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
