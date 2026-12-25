package main

import (
	"context"
	"encoding/base32"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"
	"unicode/utf16"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waCommon"
)

// metaAIPromptTestToken stands in for a generated summon token: 52 characters
// of the RFC 4648 base32 alphabet, like the real one.
const metaAIPromptTestToken = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

// metaAIPromptTestWaitSummons waits for the app's background summons, so the
// fakes the goroutine wrote can be read without a race.
func metaAIPromptTestWaitSummons(t *testing.T, a *app) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		a.summonWG.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(15 * time.Second):
		t.Fatal("the Meta AI summon did not finish within the test deadline")
	}
}

// metaAIPromptTestSummon returns the single summon task a send issued.
func metaAIPromptTestSummon(t *testing.T, lightspeed *routerTestLightspeed) *metaAISummonTask {
	t.Helper()
	if len(lightspeed.tasks) != 1 {
		t.Fatalf("lightspeed tasks = %#v; want exactly one summon", lightspeed.tasks)
	}
	task, ok := lightspeed.tasks[0].(*metaAISummonTask)
	if !ok {
		t.Fatalf("task = %T; want a Meta AI summon", lightspeed.tasks[0])
	}
	return task
}

// metaAIPromptTestHybridThread builds an encrypted chat whose Lightspeed key (55)
// differs from the chat ID the TUI uses (99).
func metaAIPromptTestHybridThread() *table.LSTable {
	return &table.LSTable{
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
			ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		}},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 55, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
		}},
	}
}

func metaAIPromptTestMention(t *testing.T, task *socket.SendMessageTask, offset, length int) {
	t.Helper()
	if task.MentionData == nil {
		t.Fatal("text task carried no mention data")
	}
	wantID := strconv.FormatInt(metaAIMessengerID, 10)
	if task.MentionData.MentionIDs != wantID {
		t.Fatalf("mention IDs = %q; want %q", task.MentionData.MentionIDs, wantID)
	}
	if task.MentionData.MentionOffsets != strconv.Itoa(offset) {
		t.Fatalf("mention offsets = %q; want %d", task.MentionData.MentionOffsets, offset)
	}
	if task.MentionData.MentionLengths != strconv.Itoa(length) {
		t.Fatalf("mention lengths = %q; want %d", task.MentionData.MentionLengths, length)
	}
	if task.MentionData.MentionTypes != string(socket.MentionTypeAI) {
		t.Fatalf("mention types = %q; want %q", task.MentionData.MentionTypes, socket.MentionTypeAI)
	}
	mentions, err := task.MentionData.Parse()
	if err != nil {
		t.Fatalf("parse mention data: %v", err)
	}
	if len(mentions) != 1 || mentions[0].ID != metaAIMessengerID ||
		mentions[0].Offset != offset || mentions[0].Length != length ||
		mentions[0].Type != socket.MentionTypeAI {
		t.Fatalf("parsed mentions = %#v; want one AI mention at %d/%d", mentions, offset, length)
	}
}

func TestDetectMetaAIPromptMention(t *testing.T) {
	positives := []struct {
		name   string
		text   string
		offset int
		length int
	}{
		{name: "spaced spelling", text: "@Meta AI what is the weather?", length: 8},
		{name: "joined spelling", text: "@MetaAI hello", length: 7},
		{name: "lowercase", text: "@meta ai hello there", length: 8},
		{name: "uppercase", text: "@META AI hi", length: 8},
		{name: "mixed case joined", text: "@mEtAaI hi", length: 7},
		{name: "indented", text: "   @Meta AI hi", offset: 3, length: 8},
		{name: "newline and tab", text: "\n\t@MetaAI hi", offset: 2, length: 7},
		{name: "extra question spacing", text: "@Meta AI   what?", length: 8},
		{name: "question on next line", text: "@Meta AI\nwhat?", length: 8},
	}
	for _, test := range positives {
		t.Run(test.name, func(t *testing.T) {
			mention, ok := detectMetaAIPromptMention(test.text)
			if !ok {
				t.Fatalf("%q was not detected as a Meta AI prompt", test.text)
			}
			if mention.offset != test.offset || mention.length != test.length {
				t.Fatalf("mention = %d/%d; want %d/%d", mention.offset, mention.length, test.offset, test.length)
			}
		})
	}

	negatives := []struct {
		name string
		text string
	}{
		{name: "empty", text: ""},
		{name: "blank", text: "   "},
		{name: "spaced without question", text: "@Meta AI"},
		{name: "joined without question", text: "@MetaAI"},
		{name: "whitespace only question", text: "@Meta AI    "},
		{name: "mid sentence", text: "hey @Meta AI what is up"},
		{name: "mid sentence joined", text: "ask @MetaAI about this"},
		{name: "address", text: "bob@Meta AI what is up"},
		{name: "address joined", text: "bob@MetaAI.com"},
		{name: "partial spaced", text: "@Meta A hi"},
		{name: "partial joined", text: "@Met hi"},
		{name: "no at sign", text: "Meta AI what is up"},
		{name: "trailing token letter", text: "@Meta AIX hello"},
		{name: "trailing token word", text: "@MetaAIbot hello"},
		{name: "comma instead of space", text: "@Meta AI, hello"},
		{name: "double space inside", text: "@Meta  AI hello"},
		{name: "other mention", text: "@everyone hello"},
		{name: "quoted", text: `"@Meta AI hi"`},
	}
	for _, test := range negatives {
		t.Run(test.name, func(t *testing.T) {
			if mention, ok := detectMetaAIPromptMention(test.text); ok {
				t.Fatalf("%q was treated as a Meta AI prompt at %d/%d", test.text, mention.offset, mention.length)
			}
		})
	}
}

func TestUTF16CodeUnitsMatchesEncoding(t *testing.T) {
	for _, text := range []string{"", "abc", "é", "hi 👋", "🇫🇷 flag", "@Meta AI"} {
		want := len(utf16.Encode([]rune(text)))
		if got := utf16CodeUnits(text); got != want {
			t.Fatalf("utf16CodeUnits(%q) = %d; want %d", text, got, want)
		}
	}
}

func TestMetaAISummonTokenShape(t *testing.T) {
	seen := make(map[string]bool, 64)
	for i := 0; i < 64; i++ {
		token, err := newMetaAISummonToken()
		if err != nil {
			t.Fatalf("token: %v", err)
		}
		if len(token) != 52 {
			t.Fatalf("token %q is %d characters; want 52", token, len(token))
		}
		if token != strings.ToUpper(token) || strings.Contains(token, "=") {
			t.Fatalf("token %q is not unpadded uppercase base32", token)
		}
		raw, err := base32.StdEncoding.WithPadding(base32.NoPadding).DecodeString(token)
		if err != nil || len(raw) != metaAISummonTokenBytes {
			t.Fatalf("token %q does not decode to %d bytes: %v", token, metaAISummonTokenBytes, err)
		}
		if seen[token] {
			t.Fatalf("token %q was generated twice", token)
		}
		seen[token] = true
	}
}

func TestMetaAISummonTaskPayload(t *testing.T) {
	task := &metaAISummonTask{payload: metaAISummonPayload{
		ServerThreadKey: 42,
		SummonToken:     "SUMMON",
		SummonMsgOtid:   "mid.$1",
		SummonMsgText:   "@Meta AI hi",
	}}
	var _ socket.Task = task
	if label := task.GetLabel(); label != "734" {
		t.Fatalf("task label = %q; want \"734\"", label)
	}
	payload, queue := task.Create()
	if queue != "genai_e2ee_summon" {
		t.Fatalf("queue = %q; want %q", queue, "genai_e2ee_summon")
	}
	encoded, err := json.Marshal(payload)
	if err != nil {
		t.Fatalf("marshal payload: %v", err)
	}
	var fields map[string]any
	if err := json.Unmarshal(encoded, &fields); err != nil {
		t.Fatalf("unmarshal payload: %v", err)
	}
	if len(fields) != 4 {
		t.Fatalf("payload keys = %v; want exactly four", fields)
	}
	want := map[string]any{
		"server_thread_key": float64(42),
		"summon_token":      "SUMMON",
		"summon_msg_otid":   "mid.$1",
		"summon_msg_text":   "@Meta AI hi",
	}
	for key, value := range want {
		got, ok := fields[key]
		if !ok {
			t.Fatalf("payload is missing %q: %v", key, fields)
		}
		if got != value {
			t.Fatalf("payload %q = %#v; want %#v", key, got, value)
		}
	}
	if _, ok := fields["server_thread_key"].(float64); !ok {
		t.Fatalf("server_thread_key = %#v; want a JSON number", fields["server_thread_key"])
	}
}

func TestNewEncryptedTextMessageAnnotatesMetaAIPrompt(t *testing.T) {
	tests := []struct {
		text   string
		offset uint32
		length uint32
	}{
		{text: "@Meta AI what is the weather?", length: 8},
		{text: "@MetaAI hello", length: 7},
		{text: "  @MetaAI hello", offset: 2, length: 7},
	}
	for _, test := range tests {
		t.Run(test.text, func(t *testing.T) {
			message := newEncryptedTextMessage(test.text, metaAIPromptTestToken)
			messageText := message.GetPayload().GetContent().GetMessageText()
			if messageText == nil || messageText.GetText() != test.text {
				t.Fatalf("message text = %v; want pointer to %q", messageText, test.text)
			}
			commands := messageText.GetCommands()
			if len(commands) != 1 {
				t.Fatalf("commands = %v; want exactly one AI command", commands)
			}
			command := commands[0]
			if command.GetCommandType() != waCommon.Command_AI {
				t.Fatalf("command type = %v; want %v", command.GetCommandType(), waCommon.Command_AI)
			}
			if command.GetOffset() != test.offset || command.GetLength() != test.length {
				t.Fatalf("command range = %d/%d; want %d/%d", command.GetOffset(), command.GetLength(), test.offset, test.length)
			}
			if command.GetValidationToken() != metaAIPromptTestToken {
				t.Fatalf("validation token = %q; want %q", command.GetValidationToken(), metaAIPromptTestToken)
			}
			if len(messageText.GetMentionedJID()) != 0 || len(messageText.GetMentions()) != 0 {
				t.Fatalf("message text carried extra mention fields: %v", messageText)
			}
			plaintext, ok := encryptedPlaintext(message)
			if !ok || plaintext != test.text {
				t.Fatalf("round-tripped plaintext = %q/%v; want %q", plaintext, ok, test.text)
			}
		})
	}
}

func TestNewEncryptedTextMessageSkipsOrdinaryText(t *testing.T) {
	for _, text := range []string{"hello", "hey @Meta AI what is up", "@Meta AI", "bob@MetaAI.com hi"} {
		t.Run(text, func(t *testing.T) {
			messageText := newEncryptedTextMessage(text, "").GetPayload().GetContent().GetMessageText()
			if messageText == nil || messageText.GetText() != text {
				t.Fatalf("message text = %v; want pointer to %q", messageText, text)
			}
			if commands := messageText.GetCommands(); len(commands) != 0 {
				t.Fatalf("%q gained commands %v", text, commands)
			}
		})
	}
}

func TestNewEncryptedTextMessageNeedsATokenForACommand(t *testing.T) {
	messageText := newEncryptedTextMessage("@Meta AI hello", "").GetPayload().GetContent().GetMessageText()
	if commands := messageText.GetCommands(); len(commands) != 0 {
		t.Fatalf("a prompt without a token carried commands %v", commands)
	}
}

func TestRegularSendTaskAnnotatesMetaAIPrompt(t *testing.T) {
	thread := threadSnapshot{id: 2, lightspeedID: 2, folder: "inbox", threadType: table.ONE_TO_ONE}
	tests := []struct {
		text   string
		offset int
		length int
	}{
		{text: "@Meta AI summarize this", length: 8},
		{text: "@MetaAI summarize this", length: 7},
		{text: " @meta ai summarize this", offset: 1, length: 8},
	}
	for _, test := range tests {
		t.Run(test.text, func(t *testing.T) {
			task := regularSendTask(thread, test.text, 9001)
			if task.Text != test.text {
				t.Fatalf("task text = %q; want %q", task.Text, test.text)
			}
			metaAIPromptTestMention(t, task, test.offset, test.length)
		})
	}
}

func TestRegularSendTaskSkipsOrdinaryText(t *testing.T) {
	thread := threadSnapshot{id: 2, lightspeedID: 2, folder: "inbox", threadType: table.ONE_TO_ONE}
	for _, text := range []string{"hello", "hey @Meta AI what is up", "@Meta AI", "bob@MetaAI.com hi"} {
		t.Run(text, func(t *testing.T) {
			task := regularSendTask(thread, text, 9002)
			if task.Text != text {
				t.Fatalf("task text = %q; want %q", task.Text, text)
			}
			if task.MentionData != nil {
				t.Fatalf("%q gained mention data %v", text, task.MentionData)
			}
		})
	}

	pending := threadSnapshot{id: 3, lightspeedID: 3, folder: "pending", threadType: table.ONE_TO_ONE}
	task := regularSendTask(pending, "@Meta AI hello", 9003)
	if task.Source != table.MESSENGER_INBOX_PENDING_REQUESTS {
		t.Fatalf("pending folder source = %v", task.Source)
	}
	if task.MentionData == nil {
		t.Fatal("pending folder task lost its Meta AI mention")
	}
}

func metaAIPromptTestSendResponse(t *testing.T) *routerTestLightspeed {
	t.Helper()
	lightspeed := &routerTestLightspeed{}
	lightspeed.execute = func(tasks []socket.Task) (*table.LSTable, error) {
		task := tasks[0].(*socket.SendMessageTask)
		return &table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{
			OfflineThreadingId: strconv.FormatInt(task.Otid, 10), MessageId: "mid.$ai",
		}}}, nil
	}
	return lightspeed
}

func TestSendRegularMetaAIPromptKeepsTypedText(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	lightspeed := metaAIPromptTestSendResponse(t)
	a.lightspeed = lightspeed
	text := "@MetaAI what changed today?"

	if err := a.send(context.Background(), 2, text); err != nil {
		t.Fatalf("regular send: %v", err)
	}
	if len(lightspeed.tasks) != 1 {
		t.Fatalf("send used %d tasks; want 1", len(lightspeed.tasks))
	}
	task := lightspeed.tasks[0].(*socket.SendMessageTask)
	if task.Text != text {
		t.Fatalf("task text = %q; want %q", task.Text, text)
	}
	metaAIPromptTestMention(t, task, 0, 7)
	if messages := a.cache.messages(2); len(messages) != 1 || messages[0].Text != text {
		t.Fatalf("cached outgoing message = %#v", messages)
	}
}

func TestSendRegularOrdinaryTextKeepsNoMention(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	lightspeed := metaAIPromptTestSendResponse(t)
	a.lightspeed = lightspeed
	text := "ask @Meta AI later"

	if err := a.send(context.Background(), 2, text); err != nil {
		t.Fatalf("regular send: %v", err)
	}
	task := lightspeed.tasks[0].(*socket.SendMessageTask)
	if task.Text != text || task.MentionData != nil {
		t.Fatalf("ordinary text task = %#v", task)
	}
}

// metaAIPromptTestCommand returns the single AI command an encrypted prompt
// message carries, so its token can be compared with the summon's.
func metaAIPromptTestCommand(t *testing.T, text, summonToken string) *waCommon.Command {
	t.Helper()
	commands := newEncryptedTextMessage(text, summonToken).GetPayload().GetContent().GetMessageText().GetCommands()
	if len(commands) != 1 {
		t.Fatalf("commands = %v; want exactly one AI command", commands)
	}
	return commands[0]
}

func TestSendEncryptedMetaAIPromptSummonsMetaAI(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	encrypted := &routerTestConfirmedEncrypted{textID: "confirmed-ai"}
	lightspeed := &routerTestLightspeed{}
	a.encrypted = encrypted
	a.lightspeed = lightspeed
	text := "@Meta AI what is new?"

	if err := a.send(context.Background(), 99, text); err != nil {
		t.Fatalf("encrypted send: %v", err)
	}
	metaAIPromptTestWaitSummons(t, a)
	if len(encrypted.textCalls) != 1 || encrypted.textCalls[0].text != text {
		t.Fatalf("encrypted text calls = %#v; want the typed text unchanged", encrypted.textCalls)
	}
	summonToken := encrypted.textCalls[0].token
	if len(summonToken) != 52 {
		t.Fatalf("send token = %q; want a 52-character token", summonToken)
	}
	task := metaAIPromptTestSummon(t, lightspeed)
	if task.payload.SummonToken != summonToken {
		t.Fatalf("summon token = %q; want the message token %q", task.payload.SummonToken, summonToken)
	}
	if command := metaAIPromptTestCommand(t, text, summonToken); command.GetValidationToken() != summonToken {
		t.Fatalf("command token = %q; want the summon token %q", command.GetValidationToken(), summonToken)
	}
	if task.payload.SummonMsgOtid != "confirmed-ai" {
		t.Fatalf("summon otid = %q; want the confirmed ID", task.payload.SummonMsgOtid)
	}
	if task.payload.SummonMsgText != text {
		t.Fatalf("summon text = %q; want %q", task.payload.SummonMsgText, text)
	}
	if task.payload.ServerThreadKey != 99 {
		t.Fatalf("summon thread key = %d; want 99", task.payload.ServerThreadKey)
	}
	if lightspeed.waitCalls != 1 {
		t.Fatalf("wait calls = %d; want 1", lightspeed.waitCalls)
	}
	messages := a.cache.messages(99)
	if len(messages) != 1 || messages[0].Text != text {
		t.Fatalf("cached encrypted message = %#v", messages)
	}
}

func TestSendEncryptedMetaAIPromptUsesLightspeedThreadKey(t *testing.T) {
	a := newRouterTestApp(t, metaAIPromptTestHybridThread())
	encrypted := &routerTestConfirmedEncrypted{textID: "confirmed-ai"}
	lightspeed := &routerTestLightspeed{}
	a.encrypted = encrypted
	a.lightspeed = lightspeed
	thread, ok := a.cache.thread(99)
	if !ok || thread.lightspeedID != 55 || thread.id != 99 {
		t.Fatalf("thread = %#v; want chat 99 with Lightspeed key 55", thread)
	}

	if err := a.send(context.Background(), 99, "@MetaAI hello"); err != nil {
		t.Fatalf("encrypted send: %v", err)
	}
	metaAIPromptTestWaitSummons(t, a)
	task := metaAIPromptTestSummon(t, lightspeed)
	if task.payload.ServerThreadKey != 55 {
		t.Fatalf("summon thread key = %d; want the Lightspeed key 55", task.payload.ServerThreadKey)
	}
}

func TestEncryptedOrdinaryTextIssuesNoSummon(t *testing.T) {
	for _, text := range []string{"hello", "hey @Meta AI what is up", "@Meta AI"} {
		t.Run(text, func(t *testing.T) {
			a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
			encrypted := &routerTestConfirmedEncrypted{textID: "confirmed-plain"}
			lightspeed := &routerTestLightspeed{}
			a.encrypted = encrypted
			a.lightspeed = lightspeed

			if err := a.send(context.Background(), 99, text); err != nil {
				t.Fatalf("encrypted send: %v", err)
			}
			metaAIPromptTestWaitSummons(t, a)
			if len(encrypted.textCalls) != 1 || encrypted.textCalls[0].token != "" {
				t.Fatalf("text calls = %#v; want no summon token", encrypted.textCalls)
			}
			if len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
				t.Fatalf("ordinary text summoned Meta AI: %#v", lightspeed.tasks)
			}
			if notices := a.takeNotices(); len(notices) != 0 {
				t.Fatalf("ordinary text queued notices %v", notices)
			}
		})
	}
}

func TestEncryptedFailedSendIssuesNoSummon(t *testing.T) {
	tests := []struct {
		name      string
		encrypted *routerTestConfirmedEncrypted
	}{
		{name: "rejected", encrypted: &routerTestConfirmedEncrypted{textErr: errors.New("send failed")}},
		{name: "unconfirmed", encrypted: &routerTestConfirmedEncrypted{}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
			lightspeed := &routerTestLightspeed{}
			a.encrypted = test.encrypted
			a.lightspeed = lightspeed

			if err := a.send(context.Background(), 99, "@Meta AI what is new?"); err == nil {
				t.Fatal("encrypted send succeeded; want a failure")
			}
			metaAIPromptTestWaitSummons(t, a)
			if len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
				t.Fatalf("a failed send summoned Meta AI: %#v", lightspeed.tasks)
			}
			if notices := a.takeNotices(); len(notices) != 0 {
				t.Fatalf("a failed send queued notices %v", notices)
			}
		})
	}
}

func TestFailedMetaAISummonKeepsSendSuccessfulAndNotifiesOnce(t *testing.T) {
	tests := []struct {
		name      string
		failure   *routerTestLightspeed
		wantTasks int
	}{
		{name: "execute failed", failure: &routerTestLightspeed{err: errors.New("lightspeed is down")}, wantTasks: 1},
		{name: "not ready", failure: &routerTestLightspeed{waitErr: errors.New("lightspeed is not ready")}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
			encrypted := &routerTestConfirmedEncrypted{textID: "confirmed-ai"}
			a.encrypted = encrypted
			a.lightspeed = test.failure
			text := "@Meta AI what is new?"

			if err := a.send(context.Background(), 99, text); err != nil {
				t.Fatalf("send failed although the message was delivered: %v", err)
			}
			metaAIPromptTestWaitSummons(t, a)
			notices := a.takeNotices()
			if len(notices) != 1 || notices[0] != metaAISummonFailedNotice {
				t.Fatalf("notices = %v; want the one summon notice", notices)
			}
			token := encrypted.textCalls[0].token
			if strings.Contains(notices[0], text) || strings.Contains(notices[0], token) {
				t.Fatalf("the notice leaked the message or its token: %q", notices[0])
			}
			if retried := a.takeNotices(); len(retried) != 0 {
				t.Fatalf("the notice was reported twice: %v", retried)
			}
			if len(test.failure.tasks) != test.wantTasks || test.failure.waitCalls != 1 {
				t.Fatalf("summon attempts = %d/%d; want one wait and %d task(s)",
					test.failure.waitCalls, len(test.failure.tasks), test.wantTasks)
			}
			messages := a.cache.messages(99)
			if len(messages) != 1 || messages[0].Text != text {
				t.Fatalf("cached encrypted message = %#v", messages)
			}
		})
	}
}

func TestReplyRegularMetaAIPromptAnnotatesMention(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	a.cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice Example"}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "target", SenderId: 2, Text: "target text", TimestampMs: 10,
		}},
	})
	lightspeed := &routerTestLightspeed{}
	lightspeed.execute = func(tasks []socket.Task) (*table.LSTable, error) {
		task := tasks[0].(*socket.SendMessageTask)
		return &table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{
			OfflineThreadingId: strconv.FormatInt(task.Otid, 10), MessageId: "confirmed-ai-reply",
		}}}, nil
	}
	a.lightspeed = lightspeed
	text := "@Meta AI answer this"

	if err := a.reply(context.Background(), 2, "target", text); err != nil {
		t.Fatalf("regular reply: %v", err)
	}
	if len(lightspeed.tasks) != 1 {
		t.Fatalf("reply used %d tasks; want 1", len(lightspeed.tasks))
	}
	task := lightspeed.tasks[0].(*socket.SendMessageTask)
	if task.Text != text {
		t.Fatalf("reply text = %q; want %q", task.Text, text)
	}
	if task.ReplyMetaData == nil || task.ReplyMetaData.ReplyMessageId != "target" || task.ReplyMetaData.ReplySender != 2 {
		t.Fatalf("reply metadata = %#v", task.ReplyMetaData)
	}
	metaAIPromptTestMention(t, task, 0, 8)
}

func TestReplyEncryptedMetaAIPromptSummonsMetaAI(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	encrypted := &actionFakeEncrypted{}
	lightspeed := &routerTestLightspeed{}
	a.encrypted = encrypted
	a.lightspeed = lightspeed
	a.cache.putEncryptedMessage(99, 2, "target", "target text", 10)
	text := "@MetaAI answer this"

	if err := a.reply(context.Background(), 99, "target", text); err != nil {
		t.Fatalf("encrypted reply: %v", err)
	}
	metaAIPromptTestWaitSummons(t, a)
	if len(encrypted.replyCalls) != 1 || encrypted.replyCalls[0].text != text ||
		encrypted.replyCalls[0].target.messageID != "target" {
		t.Fatalf("encrypted reply calls = %#v", encrypted.replyCalls)
	}
	summonToken := encrypted.replyCalls[0].token
	if len(summonToken) != 52 {
		t.Fatalf("reply token = %q; want a 52-character token", summonToken)
	}
	task := metaAIPromptTestSummon(t, lightspeed)
	if task.payload.SummonToken != summonToken {
		t.Fatalf("summon token = %q; want the reply token %q", task.payload.SummonToken, summonToken)
	}
	if task.payload.SummonMsgOtid != "confirmed-reply" {
		t.Fatalf("summon otid = %q; want the confirmed reply ID", task.payload.SummonMsgOtid)
	}
	if task.payload.SummonMsgText != text || task.payload.ServerThreadKey != 99 {
		t.Fatalf("summon payload = %#v", task.payload)
	}
	command := metaAIPromptTestCommand(t, text, summonToken)
	if command.GetCommandType() != waCommon.Command_AI || command.GetOffset() != 0 ||
		command.GetLength() != 7 || command.GetValidationToken() != summonToken {
		t.Fatalf("encrypted reply command = %v", command)
	}
}

func TestReplyEncryptedOrdinaryTextIssuesNoSummon(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	encrypted := &actionFakeEncrypted{}
	lightspeed := &routerTestLightspeed{}
	a.encrypted = encrypted
	a.lightspeed = lightspeed
	a.cache.putEncryptedMessage(99, 2, "target", "target text", 10)

	if err := a.reply(context.Background(), 99, "target", "hey @Meta AI what is up"); err != nil {
		t.Fatalf("encrypted reply: %v", err)
	}
	metaAIPromptTestWaitSummons(t, a)
	if len(encrypted.replyCalls) != 1 || encrypted.replyCalls[0].token != "" {
		t.Fatalf("reply calls = %#v; want no summon token", encrypted.replyCalls)
	}
	if len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
		t.Fatalf("ordinary reply summoned Meta AI: %#v", lightspeed.tasks)
	}
}

func TestReplyWithFailedSendIssuesNoSummon(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	encrypted := &actionFakeEncrypted{err: errors.New("reply failed")}
	lightspeed := &routerTestLightspeed{}
	a.encrypted = encrypted
	a.lightspeed = lightspeed
	a.cache.putEncryptedMessage(99, 2, "target", "target text", 10)

	if err := a.reply(context.Background(), 99, "target", "@Meta AI answer this"); err == nil {
		t.Fatal("encrypted reply succeeded; want a failure")
	}
	metaAIPromptTestWaitSummons(t, a)
	if len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
		t.Fatalf("a failed reply summoned Meta AI: %#v", lightspeed.tasks)
	}
}

// metaAIPromptTestLogLines returns the summon debug lines without their
// timestamp prefix, so a test compares only the fixed words.
func metaAIPromptTestLogLines(t *testing.T, path string) []string {
	t.Helper()
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		t.Fatal(err)
	}
	var lines []string
	for _, line := range strings.Split(string(data), "\n") {
		if index := strings.Index(line, "kind=meta_ai_summon"); index >= 0 {
			lines = append(lines, line[index:])
		}
	}
	return lines
}

// metaAIPromptTestSummonRun sends one prompt through a summon whose Lightspeed
// answer the test decides, and returns the app and the transport.
func metaAIPromptTestSummonRun(t *testing.T, lightspeed *routerTestLightspeed, nilClient bool) (*app, *routerTestConfirmedEncrypted, string) {
	t.Helper()
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	encrypted := &routerTestConfirmedEncrypted{textID: "confirmed-ai"}
	a.encrypted = encrypted
	if nilClient {
		a.lightspeed = nil
	} else {
		a.lightspeed = lightspeed
	}
	text := "@Meta AI what is new?"
	if err := a.send(context.Background(), 99, text); err != nil {
		t.Fatalf("send failed although the message was delivered: %v", err)
	}
	metaAIPromptTestWaitSummons(t, a)
	return a, encrypted, text
}

func TestMetaAISummonRejectedByServerNotifies(t *testing.T) {
	tests := []struct {
		name     string
		response *table.LSTable
	}{
		{name: "failed task", response: &table.LSTable{
			LSHandleFailedTask: []*table.LSHandleFailedTask{{
				TaskID: 734, OTID: "confirmed-ai", Message: "the summon was refused",
			}},
		}},
		{name: "new error", response: &table.LSTable{
			LSIssueNewError: []*table.LSIssueNewError{{
				TaskID: 734, ErrorCode: 1357004, ErrorTitle: "refused", ErrorMessage: "the summon was refused",
			}},
		}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			calls := 0
			lightspeed := &routerTestLightspeed{execute: func([]socket.Task) (*table.LSTable, error) {
				calls++
				return test.response, nil
			}}
			a, _, _ := metaAIPromptTestSummonRun(t, lightspeed, false)

			if calls != 1 {
				t.Fatalf("summon executions = %d; want exactly one", calls)
			}
			if lightspeed.posts != 1 {
				t.Fatalf("publish responses = %d; want the rejected table handled once", lightspeed.posts)
			}
			notices := a.takeNotices()
			if len(notices) != 1 || notices[0] != metaAISummonFailedNotice {
				t.Fatalf("notices = %v; want the one summon notice", notices)
			}
			messages := a.cache.messages(99)
			if len(messages) != 1 || !messages[0].FromMe {
				t.Fatalf("the sent message left the cache: %#v", messages)
			}
		})
	}
}

func TestMetaAISummonPanicNotifies(t *testing.T) {
	lightspeed := &routerTestLightspeed{execute: func([]socket.Task) (*table.LSTable, error) {
		panic("invented summon failure")
	}}
	a, _, _ := metaAIPromptTestSummonRun(t, lightspeed, false)

	notices := a.takeNotices()
	if len(notices) != 1 || notices[0] != metaAISummonFailedNotice {
		t.Fatalf("notices = %v; want the one summon notice", notices)
	}
	if retried := a.takeNotices(); len(retried) != 0 {
		t.Fatalf("the panic was reported twice: %v", retried)
	}
}

func TestMetaAISummonDebugLogKeepsFixedWords(t *testing.T) {
	tests := []struct {
		name      string
		client    *routerTestLightspeed
		nilClient bool
		want      string
	}{
		{name: "accepted", client: &routerTestLightspeed{}, want: "reason=result=accepted"},
		{name: "not ready", client: &routerTestLightspeed{waitErr: errors.New("not ready")}, want: "reason=result=not_ready"},
		{name: "request failed", client: &routerTestLightspeed{err: errors.New("failed")}, want: "reason=result=request_failed"},
		{name: "no client", nilClient: true, want: "reason=result=no_client"},
		{name: "rejected", client: &routerTestLightspeed{response: &table.LSTable{
			LSHandleFailedTask: []*table.LSHandleFailedTask{{TaskID: 734, OTID: "confirmed-ai", Message: "refused"}},
		}}, want: "reason=result=rejected"},
		{name: "rejected with a server code", client: &routerTestLightspeed{response: &table.LSTable{
			LSIssueNewError: []*table.LSIssueNewError{{TaskID: 734, ErrorCode: 1357004, ErrorTitle: "refused", ErrorMessage: "refused"}},
		}}, want: "reason=result=rejected error=1357004"},
		{name: "panic", client: &routerTestLightspeed{execute: func([]socket.Task) (*table.LSTable, error) {
			panic("invented summon failure")
		}}, want: "reason=result=panic"},
	}
	// One fixed line, no free text: the timestamp, the kind and the words.
	lineShape := regexp.MustCompile(`^\S+ kind=meta_ai_summon reason=result=(accepted|rejected|not_ready|request_failed|no_client|panic)( error=[A-Z0-9_]+)?$`)
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			logPath := filepath.Join(t.TempDir(), "summon.log")
			t.Setenv("M_TUI_DEBUG_LOG", logPath)
			a, encrypted, text := metaAIPromptTestSummonRun(t, test.client, test.nilClient)

			lines := metaAIPromptTestLogLines(t, logPath)
			if len(lines) != 1 || !strings.HasSuffix(lines[0], test.want) {
				t.Fatalf("summon log = %#v; want one line ending in %q", lines, test.want)
			}
			data, err := os.ReadFile(logPath)
			if err != nil {
				t.Fatal(err)
			}
			for _, line := range strings.Split(strings.TrimSuffix(string(data), "\n"), "\n") {
				if !lineShape.MatchString(line) {
					t.Fatalf("the summon log carried more than fixed words: %q", line)
				}
			}
			token := ""
			if len(encrypted.textCalls) == 1 {
				token = encrypted.textCalls[0].token
			}
			for _, secret := range []string{text, token, "confirmed-ai", "the summon was refused"} {
				if secret != "" && strings.Contains(string(data), secret) {
					t.Fatalf("the summon log leaked %q", secret)
				}
			}
			if a == nil {
				t.Fatal("the app vanished")
			}
		})
	}
}

func TestMetaAISummonDebugLogStaysOffWithoutIt(t *testing.T) {
	t.Setenv("M_TUI_DEBUG_LOG", "")
	logPath := filepath.Join(t.TempDir(), "summon.log")
	lightspeed := &routerTestLightspeed{err: errors.New("failed")}
	a, _, _ := metaAIPromptTestSummonRun(t, lightspeed, false)

	if _, err := os.Stat(logPath); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("a summon wrote a log with the debug log disabled: %v", err)
	}
	// The notice does not depend on the log.
	if notices := a.takeNotices(); len(notices) != 1 || notices[0] != metaAISummonFailedNotice {
		t.Fatalf("notices = %v; want the one summon notice", notices)
	}
}
