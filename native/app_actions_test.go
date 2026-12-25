package main

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

type actionFakeEncryptedCall struct {
	threadID int64
	text     string
	target   encryptedMessageTarget
	token    string
}

type actionFakeEncrypted struct {
	replyCalls    []actionFakeEncryptedCall
	reactionCalls []actionFakeEncryptedCall
	revokeCalls   []actionFakeEncryptedCall
	groupCalls    []routerTestGroupCall
	forgotten     []routerTestDownloadCall
	err           error
}

func (f *actionFakeEncrypted) Close() {}

func (f *actionFakeEncrypted) SetGroup(threadID int64, group bool) {
	f.groupCalls = append(f.groupCalls, routerTestGroupCall{threadID: threadID, group: group})
}

func (f *actionFakeEncrypted) SendReply(_ context.Context, threadID int64, text string, target encryptedMessageTarget, summonToken string) (string, error) {
	f.replyCalls = append(f.replyCalls, actionFakeEncryptedCall{threadID: threadID, text: text, target: target, token: summonToken})
	if f.err != nil {
		return "", f.err
	}
	return "confirmed-reply", nil
}

func (f *actionFakeEncrypted) SendReaction(_ context.Context, threadID int64, emoji string, target encryptedMessageTarget) (string, error) {
	f.reactionCalls = append(f.reactionCalls, actionFakeEncryptedCall{threadID: threadID, text: emoji, target: target})
	if f.err != nil {
		return "", f.err
	}
	return "confirmed-reaction", nil
}

func (f *actionFakeEncrypted) SendRevoke(_ context.Context, threadID int64, target encryptedMessageTarget) (string, error) {
	f.revokeCalls = append(f.revokeCalls, actionFakeEncryptedCall{threadID: threadID, target: target})
	if f.err != nil {
		return "", f.err
	}
	return "confirmed-revoke", nil
}

func (f *actionFakeEncrypted) ForgetAttachment(threadID int64, messageID string) {
	f.forgotten = append(f.forgotten, routerTestDownloadCall{threadID: threadID, messageID: messageID})
}

func TestEncryptedMessageActionRPCsUpdateCache(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_GROUP))
	encrypted := &actionFakeEncrypted{}
	lightspeed := &routerTestLightspeed{}
	a.encrypted = encrypted
	a.lightspeed = lightspeed
	a.cache.ingest(&table.LSTable{LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice Example"}}})
	a.cache.putEncryptedMessage(99, 2, "target", "target text", 10)
	a.cache.putEncryptedMessage(99, 1, "own", "own text", 20, cacheStoreTestMediaRef())

	if resp := a.handleRequest(context.Background(), request{Op: "reply", ID: "99", MessageID: "target", Text: "reply text"}); resp.Error != "" {
		t.Fatalf("reply RPC failed: %s", resp.Error)
	}
	if len(encrypted.replyCalls) != 1 || encrypted.replyCalls[0].target != (encryptedMessageTarget{messageID: "target", senderID: 2}) {
		t.Fatalf("unexpected encrypted reply calls: %#v", encrypted.replyCalls)
	}
	messages := a.cache.messages(99)
	var reply *message
	for i := range messages {
		if messages[i].ID == "confirmed-reply" {
			reply = &messages[i]
		}
	}
	if reply == nil || reply.ReplyTo == nil || reply.ReplyTo.Sender != "Alice Example" || reply.ReplyTo.Text != "target text" {
		t.Fatalf("confirmed reply was not cached with its quote: %#v", messages)
	}

	if resp := a.handleRequest(context.Background(), request{Op: "react", ID: "99", MessageID: "target", Text: "👍"}); resp.Error != "" {
		t.Fatalf("react RPC failed: %s", resp.Error)
	}
	if len(encrypted.reactionCalls) != 1 || encrypted.reactionCalls[0].text != "👍" {
		t.Fatalf("unexpected reaction calls: %#v", encrypted.reactionCalls)
	}
	messages = a.cache.messages(99)
	if messages[0].Reactions == nil || len(*messages[0].Reactions) != 1 ||
		(*messages[0].Reactions)[0].Count != 1 || !(*messages[0].Reactions)[0].Mine {
		t.Fatalf("own reaction was not cached: %#v", messages[0])
	}

	if resp := a.handleRequest(context.Background(), request{Op: "unsend", ID: "99", MessageID: "target"}); resp.Error == "" {
		t.Fatal("unsending another sender's message unexpectedly succeeded")
	}
	if len(encrypted.revokeCalls) != 0 {
		t.Fatal("own-only refusal reached the encrypted transport")
	}
	if resp := a.handleRequest(context.Background(), request{Op: "unsend", ID: "99", MessageID: "own"}); resp.Error != "" {
		t.Fatalf("own unsend RPC failed: %s", resp.Error)
	}
	if len(encrypted.revokeCalls) != 1 || !encrypted.revokeCalls[0].target.fromMe {
		t.Fatalf("unexpected revoke calls: %#v", encrypted.revokeCalls)
	}
	if len(encrypted.forgotten) != 1 || encrypted.forgotten[0].messageID != "own" {
		t.Fatalf("unsend did not forget attachments: %#v", encrypted.forgotten)
	}
	a.cache.mu.RLock()
	own := a.cache.messagesByThread[99]["own"]
	a.cache.mu.RUnlock()
	if own == nil || !own.unsent || own.text != "" {
		t.Fatalf("confirmed unsend did not create a tombstone: %#v", own)
	}
	if len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
		t.Fatal("encrypted actions fell back to Lightspeed")
	}
	if len(encrypted.groupCalls) != 3 || encrypted.groupCalls[0] != (routerTestGroupCall{threadID: 99, group: true}) {
		t.Fatalf("encrypted actions did not preserve group routing: %#v", encrypted.groupCalls)
	}
}

func TestRegularMessageActionsUseLibraryTasks(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
	a.cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice Example"}},
		LSInsertMessage: []*table.LSInsertMessage{
			{ThreadKey: 2, MessageId: "target", SenderId: 2, Text: "target text", TimestampMs: 10},
			{ThreadKey: 2, MessageId: "own", SenderId: 1, Text: "own text", TimestampMs: 20},
		},
	})
	lightspeed := &routerTestLightspeed{}
	lightspeed.execute = func(tasks []socket.Task) (*table.LSTable, error) {
		switch task := tasks[0].(type) {
		case *socket.SendMessageTask:
			return &table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{
				OfflineThreadingId: strconv.FormatInt(task.Otid, 10), MessageId: "confirmed-regular-reply",
			}}}, nil
		case *socket.SendReactionTask:
			return &table.LSTable{}, nil
		case *socket.DeleteMessageTask:
			return &table.LSTable{LSDeleteMessage: []*table.LSDeleteMessage{{ThreadKey: 2, MessageId: task.MessageId}}}, nil
		default:
			return nil, errors.New("unexpected task")
		}
	}
	a.lightspeed = lightspeed

	if err := a.reply(context.Background(), 2, "target", "regular reply"); err != nil {
		t.Fatalf("regular reply: %v", err)
	}
	if err := a.react(context.Background(), 2, "target", "👍"); err != nil {
		t.Fatalf("regular reaction: %v", err)
	}
	messages := a.cache.messages(2)
	if messages[0].Reactions == nil || !(*messages[0].Reactions)[0].Mine {
		t.Fatalf("regular reaction was not cached: %#v", messages[0])
	}
	if err := a.react(context.Background(), 2, "target", ""); err != nil {
		t.Fatalf("regular reaction removal: %v", err)
	}
	if err := a.unsend(context.Background(), 2, "own"); err != nil {
		t.Fatalf("regular unsend: %v", err)
	}
	if len(lightspeed.tasks) != 4 {
		t.Fatalf("regular task count = %d, want 4", len(lightspeed.tasks))
	}
	replyTask := lightspeed.tasks[0].(*socket.SendMessageTask)
	if replyTask.ReplyMetaData == nil || replyTask.ReplyMetaData.ReplyMessageId != "target" ||
		replyTask.ReplyMetaData.ReplySender != 2 || replyTask.ReplyMetaData.ReplySourceType != 1 ||
		replyTask.ReplyMetaData.ReplyType != 0 || replyTask.Text != "regular reply" {
		t.Fatalf("unexpected regular reply task: %#v", replyTask)
	}
	reactionTask := lightspeed.tasks[1].(*socket.SendReactionTask)
	if reactionTask.ThreadKey != 2 || reactionTask.MessageID != "target" || reactionTask.ActorID != 1 ||
		reactionTask.Reaction != "👍" || reactionTask.SendAttribution != table.MESSENGER_INBOX_IN_THREAD {
		t.Fatalf("unexpected regular reaction task: %#v", reactionTask)
	}
	removeTask := lightspeed.tasks[2].(*socket.SendReactionTask)
	if removeTask.Reaction != "" {
		t.Fatalf("regular reaction removal task = %#v", removeTask)
	}
	deleteTask := lightspeed.tasks[3].(*socket.DeleteMessageTask)
	if deleteTask.MessageId != "own" {
		t.Fatalf("unexpected regular delete task: %#v", deleteTask)
	}
	a.cache.mu.RLock()
	ownRemaining := a.cache.messagesByThread[2]["own"]
	reply := a.cache.messagesByThread[2]["confirmed-regular-reply"]
	a.cache.mu.RUnlock()
	if ownRemaining != nil || reply == nil || reply.replyTo != "target" {
		t.Fatalf("regular action cache state is wrong: own=%#v reply=%#v", ownRemaining, reply)
	}
	before := len(lightspeed.tasks)
	if err := a.unsend(context.Background(), 2, "target"); err == nil || !strings.Contains(err.Error(), "own") {
		t.Fatalf("regular own-only unsend error = %v", err)
	}
	if len(lightspeed.tasks) != before {
		t.Fatal("regular own-only refusal reached the transport")
	}
}

func TestMessageActionsRefuseInvalidTargetsBeforeTransport(t *testing.T) {
	a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	encrypted := &actionFakeEncrypted{}
	lightspeed := &routerTestLightspeed{}
	a.encrypted = encrypted
	a.lightspeed = lightspeed
	a.cache.putEncryptedMessage(99, 2, "other", "other text", 10)
	a.cache.putEncryptedMessage(99, 1, "tombstone", "secret", 20)
	a.cache.applyEncryptedRevoke(99, 1, "tombstone", 30)
	a.cache.addOutgoing(99, "local", "", "local text", 40, true)
	a.cache.ingest(routerTestThread(100, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	a.cache.putEncryptedMessage(100, 2, "elsewhere", "other thread", 50)

	for _, test := range []struct {
		name string
		call func() error
	}{
		{name: "unknown", call: func() error { return a.reply(context.Background(), 99, "missing", "text") }},
		{name: "wrong thread", call: func() error { return a.reply(context.Background(), 99, "elsewhere", "text") }},
		{name: "tombstone", call: func() error { return a.react(context.Background(), 99, "tombstone", "👍") }},
		{name: "local", call: func() error { return a.reply(context.Background(), 99, "local", "text") }},
		{name: "not own", call: func() error { return a.unsend(context.Background(), 99, "other") }},
	} {
		t.Run(test.name, func(t *testing.T) {
			if err := test.call(); err == nil {
				t.Fatal("invalid target unexpectedly succeeded")
			}
		})
	}
	if len(encrypted.replyCalls) != 0 || len(encrypted.reactionCalls) != 0 || len(encrypted.revokeCalls) != 0 ||
		len(encrypted.groupCalls) != 0 || len(lightspeed.tasks) != 0 || lightspeed.waitCalls != 0 {
		t.Fatalf("invalid targets reached a transport: encrypted=%#v lightspeed=%#v", encrypted, lightspeed)
	}
}

func TestMessageActionNetworkFailuresAreUnconfirmedAndNotRetried(t *testing.T) {
	t.Run("encrypted", func(t *testing.T) {
		a := newRouterTestApp(t, routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
		encrypted := &actionFakeEncrypted{err: errors.New("synthetic offline failure")}
		a.encrypted = encrypted
		a.lightspeed = &routerTestLightspeed{}
		a.cache.putEncryptedMessage(99, 2, "target", "text", 10)
		err := a.reply(context.Background(), 99, "target", "reply")
		if err == nil || !strings.Contains(err.Error(), "delivery is unconfirmed") {
			t.Fatalf("encrypted failure = %v", err)
		}
		if len(encrypted.replyCalls) != 1 {
			t.Fatalf("encrypted reply was retried: %#v", encrypted.replyCalls)
		}
	})
	t.Run("regular", func(t *testing.T) {
		a := newRouterTestApp(t, routerTestThread(2, table.ONE_TO_ONE))
		a.cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "target", SenderId: 2, Text: "text", TimestampMs: 10,
		}}})
		lightspeed := &routerTestLightspeed{err: errors.New("synthetic offline failure")}
		a.lightspeed = lightspeed
		err := a.react(context.Background(), 2, "target", "👍")
		if err == nil || !strings.Contains(err.Error(), "delivery is unconfirmed") {
			t.Fatalf("regular failure = %v", err)
		}
		if len(lightspeed.tasks) != 1 || lightspeed.waitCalls != 1 {
			t.Fatalf("regular reaction was retried: tasks=%d waits=%d", len(lightspeed.tasks), lightspeed.waitCalls)
		}
	})
}

func TestMessageActionJSONFields(t *testing.T) {
	reactions := []messageReaction{{Emoji: "👍", Count: 2, Mine: true}}
	encoded, err := json.Marshal(message{
		Sender: "You", Text: unsentMessageText, ID: "message-id", FromMe: true,
		ReplyTo: &messageReplyTo{Sender: "Alice", Text: "preview"}, Reactions: &reactions, Unsent: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{`"id":"message-id"`, `"from_me":true`, `"reply_to":{"sender":"Alice","text":"preview"}`,
		`"reactions":[{"emoji":"👍","count":2,"mine":true}]`, `"unsent":true`} {
		if !strings.Contains(string(encoded), field) {
			t.Fatalf("message JSON %s missing %s", encoded, field)
		}
	}
	var req request
	if err = json.Unmarshal([]byte(`{"op":"reply","id":"99","message_id":"target","text":"hello"}`), &req); err != nil {
		t.Fatal(err)
	}
	if req.Op != "reply" || req.ID != "99" || req.MessageID != "target" || req.Text != "hello" {
		t.Fatalf("unexpected action request: %#v", req)
	}
}
