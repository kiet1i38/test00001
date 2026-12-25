package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func reactionFixEvent(chat waTypes.JID, sender, id string, message *waConsumerApplication.ConsumerApplication) *events.FBMessage {
	evt := encryptedTestEvent(message)
	evt.Info.Chat = chat
	evt.Info.Sender = waTypes.JID{User: sender, Server: waTypes.MessengerServer}
	evt.Info.ID = id
	return evt
}

func reactionFixApp(t *testing.T, cache *messageCache) (*app, *encryptedClient) {
	t.Helper()
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache = cache
	a.started = true
	ec := &encryptedClient{onEvent: a.handleEncryptedEvent}
	a.encrypted = ec
	return a, ec
}

func reactionFixMessage(t *testing.T, chat waTypes.JID, target, emoji string, timestamp int64) *waConsumerApplication.ConsumerApplication {
	t.Helper()
	message, err := makeEncryptedReactionMessage(chat, encryptedMessageTarget{messageID: target, senderID: 2}, emoji, timestamp)
	if err != nil {
		t.Fatal(err)
	}
	return message
}

func reactionFixValues(t *testing.T, cache *messageCache, threadID int64) []messageReaction {
	t.Helper()
	messages := cache.messages(threadID)
	if len(messages) != 1 || messages[0].Reactions == nil {
		return nil
	}
	return *messages[0].Reactions
}

func TestEncryptedActionRemoteJIDRules(t *testing.T) {
	direct := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}
	group := waTypes.JID{User: "12345", Server: waTypes.GroupServer}
	for _, remote := range []string{"", "1@msgr", "1@s.whatsapp.net", "unexpected", "1@unexpected"} {
		key := &waCommon.MessageKey{ID: proto.String("target"), RemoteJID: proto.String(remote)}
		if got, err := encryptedActionTargetID(direct, key); err != nil || got != "target" {
			t.Errorf("direct remote %q: got %q, %v", remote, got, err)
		}
	}
	for _, remote := range []string{"12345@g.us", "99999@g.us"} {
		key := &waCommon.MessageKey{ID: proto.String("target"), RemoteJID: proto.String(remote)}
		if _, err := encryptedActionTargetID(direct, key); err == nil {
			t.Errorf("direct group remote %q was accepted", remote)
		}
	}
	for _, test := range []struct {
		remote string
		want   bool
	}{
		{remote: "", want: true},
		{remote: "12345@g.us", want: true},
		{remote: "99999@g.us", want: false},
		{remote: "2@msgr", want: true},
		{remote: "not a JID", want: false},
		{remote: "123.bad@msgr", want: false},
	} {
		key := &waCommon.MessageKey{ID: proto.String("target"), RemoteJID: proto.String(test.remote)}
		_, err := encryptedActionTargetID(group, key)
		if (err == nil) != test.want {
			t.Errorf("group remote %q: err=%v, want accepted=%t", test.remote, err, test.want)
		}
	}

	quoted := reactionFixEvent(direct, "2", "reply", newEncryptedTextMessage("reply", ""))
	quoted.FBApplication = &waMsgApplication.MessageApplication{Metadata: &waMsgApplication.MessageApplication_Metadata{
		QuotedMessage: &waMsgApplication.MessageApplication_Metadata_QuotedMessage{
			StanzaID: proto.String("target"), RemoteJID: proto.String("1@msgr"),
		},
	}}
	if got := encryptedQuotedTarget(quoted); got != "target" {
		t.Fatalf("peer-perspective quoted target = %q", got)
	}
	converted, _, err := convertEncryptedIncomingMessage(quoted)
	if err != nil || converted.replyTo != "target" {
		t.Fatalf("peer-perspective reply conversion = %#v, %v", converted, err)
	}
	quoted.FBApplication.GetMetadata().GetQuotedMessage().RemoteJID = proto.String("12345@g.us")
	if got := encryptedQuotedTarget(quoted); got != "" {
		t.Fatalf("group-server quoted target in direct chat = %q", got)
	}
}

func TestEncryptedPeerReactionAddChangeRemoveAndJSON(t *testing.T) {
	cache := newCacheActionTestCache(12345, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	_, ec := reactionFixApp(t, cache)
	cache.putEncryptedMessage(12345, 2, "target", "hello", 10)
	chat := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}

	send := func(id, emoji string, timestamp int64) {
		message := reactionFixMessage(t, chat, "target", emoji, timestamp)
		message.GetPayload().GetContent().GetReactionMessage().Key.RemoteJID = proto.String("1@msgr")
		ec.handleEvent(reactionFixEvent(chat, "2", id, message))
	}
	send("reaction-add", "👍", 100)
	encoded, err := json.Marshal(messageResponse(cache.messages(12345)))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(encoded), `"reactions":[{"emoji":"👍","count":1,"mine":false}]`) {
		t.Fatalf("peer reaction missing from messages JSON: %s", encoded)
	}
	send("reaction-change", "❤️", 200)
	if got := reactionFixValues(t, cache, 12345); len(got) != 1 || got[0].Emoji != "❤️" || got[0].Count != 1 || got[0].Mine {
		t.Fatalf("peer reaction change = %#v", got)
	}
	send("reaction-remove", "", 300)
	if got := reactionFixValues(t, cache, 12345); len(got) != 0 {
		t.Fatalf("peer reaction removal = %#v", got)
	}

	// The same emoji from both people aggregates, with one contribution from us.
	send("peer-same", "👍", 400)
	cache.applyEncryptedReaction(12345, 1, "target", "👍", 401)
	cache.applyEncryptedReaction(12345, 1, "target", "👍", 402)
	if got := reactionFixValues(t, cache, 12345); len(got) != 1 || got[0].Count != 2 || !got[0].Mine {
		t.Fatalf("shared emoji aggregation = %#v", got)
	}
}

func TestEncryptedReactionBeforeTargetAndPendingBound(t *testing.T) {
	cache := newCacheActionTestCache(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	if cache.applyEncryptedReaction(99, 2, "early", "👍", 100) {
		t.Fatal("pending reaction reported an already-applied result")
	}
	if len(cache.messages(99)) != 0 {
		t.Fatal("pending reaction created a visible message")
	}
	cache.putEncryptedMessage(99, 2, "early", "target", 10)
	if got := reactionFixValues(t, cache, 99); len(got) != 1 || got[0].Count != 1 || got[0].Mine {
		t.Fatalf("early reaction was not applied: %#v", got)
	}

	cache.applyEncryptedReaction(99, 2, "removed-early", "👍", 100)
	cache.applyEncryptedReaction(99, 2, "removed-early", "", 200)
	cache.putEncryptedMessage(99, 2, "removed-early", "target", 10)
	cache.mu.RLock()
	removed := cache.messagesByThread[99]["removed-early"]
	cache.mu.RUnlock()
	if removed == nil || removed.reactions[2].emoji != "" {
		t.Fatalf("early removal did not win: %#v", removed)
	}

	for i := 0; i < maxPendingReactions+20; i++ {
		cache.applyEncryptedReaction(99, 2, "pending-"+strconv.Itoa(i), "👍", int64(i+1))
	}
	cache.mu.RLock()
	pendingCount := len(cache.pendingReactions)
	_, oldestPresent := cache.pendingReactions[pendingReactionKey{threadID: 99, targetID: "pending-0", senderID: 2}]
	_, newestPresent := cache.pendingReactions[pendingReactionKey{threadID: 99, targetID: "pending-" + strconv.Itoa(maxPendingReactions+19), senderID: 2}]
	cache.mu.RUnlock()
	if pendingCount > maxPendingReactions || oldestPresent || !newestPresent {
		t.Fatalf("pending bound = %d, oldest=%t newest=%t", pendingCount, oldestPresent, newestPresent)
	}
}

func TestPendingReactionFollowsRekeyAndThreadAlias(t *testing.T) {
	t.Run("local confirmed ID", func(t *testing.T) {
		cache := newCacheActionTestCache(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
		cache.addOutgoing(99, "local", "offline", "hello", 10, true)
		cache.applyEncryptedReaction(99, 2, "confirmed", "👍", 100)
		cache.putEncryptedMessage(99, 1, "confirmed", "hello", 11)
		if got := reactionFixValues(t, cache, 99); len(got) != 1 || got[0].Count != 1 || got[0].Mine {
			t.Fatalf("pending reaction did not follow confirmed ID: %#v", got)
		}
		cache.mu.RLock()
		_, localRemaining := cache.messagesByThread[99]["local"]
		cache.mu.RUnlock()
		if localRemaining {
			t.Fatal("local echo was not rekeyed")
		}
	})

	t.Run("thread alias", func(t *testing.T) {
		cache := newCacheActionTestCache(55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
		cache.applyEncryptedReaction(55, 2, "early", "👍", 100)
		cache.ingest(&table.LSTable{LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
			ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		}}})
		cache.mu.RLock()
		_, pendingAtNewThread := cache.pendingReactions[pendingReactionKey{threadID: 99, targetID: "early", senderID: 2}]
		cache.mu.RUnlock()
		if !pendingAtNewThread {
			t.Fatal("pending reaction did not follow thread alias")
		}
		cache.putEncryptedMessage(99, 2, "early", "target", 10)
		if got := reactionFixValues(t, cache, 99); len(got) != 1 || got[0].Count != 1 {
			t.Fatalf("aliased pending reaction was not applied: %#v", got)
		}
	})
}

func TestLightSpeedReactionUpsertDeleteEchoAndEncryptedThread(t *testing.T) {
	t.Run("regular", func(t *testing.T) {
		cache := newCacheActionTestCache(2, table.ONE_TO_ONE)
		cache.now = func() time.Time { return time.UnixMilli(1000) }
		cache.ingest(&table.LSTable{
			LSInsertMessage: []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "target", SenderId: 2, Text: "hello", TimestampMs: 10}},
			LSUpsertReaction: []*table.LSUpsertReaction{
				{ThreadKey: 2, MessageId: "target", ActorId: 2, Reaction: "👍", TimestampMs: 100},
				{ThreadKey: 2, MessageId: "target", ActorId: 1, Reaction: "👍", TimestampMs: 100},
				{ThreadKey: 2, MessageId: "target", ActorId: 1, Reaction: "👍", TimestampMs: 100},
			},
		})
		if got := reactionFixValues(t, cache, 2); len(got) != 1 || got[0].Count != 2 || !got[0].Mine {
			t.Fatalf("regular upsert/echo = %#v", got)
		}
		cache.ingest(&table.LSTable{LSUpsertReaction: []*table.LSUpsertReaction{{ThreadKey: 2, MessageId: "target", ActorId: 2, Reaction: "❤️", TimestampMs: 50}}})
		if got := reactionFixValues(t, cache, 2); len(got) != 1 || got[0].Emoji != "👍" {
			t.Fatalf("older regular upsert changed state: %#v", got)
		}
		cache.ingest(&table.LSTable{LSDeleteReaction: []*table.LSDeleteReaction{{ThreadKey: 2, MessageId: "target", ActorId: 2}}})
		if got := reactionFixValues(t, cache, 2); len(got) != 1 || got[0].Count != 1 || !got[0].Mine {
			t.Fatalf("regular delete = %#v", got)
		}
		cache.ingest(&table.LSTable{LSUpsertReaction: []*table.LSUpsertReaction{{ThreadKey: 2, MessageId: "target", ActorId: 2, Reaction: "👍", TimestampMs: 50}}})
		if got := reactionFixValues(t, cache, 2); len(got) != 1 || got[0].Count != 1 {
			t.Fatalf("older upsert resurrected deleted reaction: %#v", got)
		}
	})

	t.Run("encrypted and alias", func(t *testing.T) {
		cache := newCacheActionTestCache(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
		cache.ingest(&table.LSTable{LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE}}})
		cache.putEncryptedMessage(99, 2, "target", "hello", 10)
		cache.ingest(&table.LSTable{LSUpsertReaction: []*table.LSUpsertReaction{{ThreadKey: 55, MessageId: "target", ActorId: 2, Reaction: "👍", TimestampMs: 100}}})
		if got := reactionFixValues(t, cache, 99); len(got) != 1 || got[0].Count != 1 || got[0].Mine {
			t.Fatalf("encrypted Lightspeed reaction = %#v", got)
		}
		cache.ingest(&table.LSTable{LSUpsertReaction: []*table.LSUpsertReaction{{ThreadKey: 55, MessageId: "early", ActorId: 2, Reaction: "❤️", TimestampMs: 100}}})
		cache.putEncryptedMessage(99, 2, "early", "early target", 20)
		cache.mu.RLock()
		early := cache.messagesByThread[99]["early"]
		cache.mu.RUnlock()
		if early == nil || early.reactions[2].emoji != "❤️" {
			t.Fatalf("early Lightspeed reaction was not applied: %#v", early)
		}
	})
}

func TestReactionSurvivesCacheStoreReopen(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{ThreadKey: 2, ThreadType: table.ONE_TO_ONE}},
		LSInsertMessage:          []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "regular", SenderId: 2, Text: "regular", TimestampMs: 10}},
		LSUpsertReaction:         []*table.LSUpsertReaction{{ThreadKey: 2, MessageId: "regular", ActorId: 2, Reaction: "👍", TimestampMs: 100}},
	})
	cache.putEncryptedMessage(99, 2, "encrypted", "encrypted", 10)
	cache.applyEncryptedReaction(99, 2, "encrypted", "❤️", 100)
	cache = restartCacheStoreTestCache(t, cache, userID)
	if got := reactionFixValues(t, cache, 2); len(got) != 1 || got[0].Count != 1 || got[0].Mine {
		t.Fatalf("regular reaction did not survive reopen: %#v", got)
	}
	if got := reactionFixValues(t, cache, 99); len(got) != 1 || got[0].Emoji != "❤️" || got[0].Mine {
		t.Fatalf("encrypted reaction did not survive reopen: %#v", got)
	}
}

func TestReactionRemovalTombstoneSurvivesCacheStoreReopen(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(5353)
	cache := newCacheStoreTestCache(t, userID)
	cache.now = func() time.Time { return time.UnixMilli(1000) }
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{ThreadKey: 2, ThreadType: table.ONE_TO_ONE}},
		LSInsertMessage:          []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "target", SenderId: 2, Text: "hello", TimestampMs: 10}},
		LSUpsertReaction:         []*table.LSUpsertReaction{{ThreadKey: 2, MessageId: "target", ActorId: 2, Reaction: "👍", TimestampMs: 100}},
	})
	cache.ingest(&table.LSTable{LSDeleteReaction: []*table.LSDeleteReaction{{ThreadKey: 2, MessageId: "target", ActorId: 2}}})
	cache = restartCacheStoreTestCache(t, cache, userID)
	cache.ingest(&table.LSTable{LSUpsertReaction: []*table.LSUpsertReaction{{ThreadKey: 2, MessageId: "target", ActorId: 2, Reaction: "👍", TimestampMs: 50}}})
	messages := cache.messages(2)
	if len(messages) != 1 || messages[0].Reactions != nil {
		t.Fatalf("removed reaction was resurrected after reopen: %#v", messages)
	}
	cache.mu.RLock()
	reaction := cache.messagesByThread[2]["target"].reactions[2]
	cache.mu.RUnlock()
	if reaction.emoji != "" || reaction.timestamp != 1000 {
		t.Fatalf("removal tombstone was not restored: %#v", reaction)
	}
}

func TestForgedRevokeWithPeerPerspectiveRemoteJIDStillRefused(t *testing.T) {
	cache := newCacheActionTestCache(12345, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	_, ec := reactionFixApp(t, cache)
	cache.putEncryptedMessage(12345, 2, "target", "hello", 10)
	chat := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}
	revoke, err := makeEncryptedRevokeMessage(chat, encryptedMessageTarget{messageID: "target", senderID: 2, fromMe: true})
	if err != nil {
		t.Fatal(err)
	}
	revoke.GetPayload().GetApplicationData().GetRevoke().Key.RemoteJID = proto.String("1@msgr")
	forged := reactionFixEvent(chat, "3", "forged", revoke)
	ec.handleEvent(forged)
	cache.mu.RLock()
	target := cache.messagesByThread[12345]["target"]
	cache.mu.RUnlock()
	if target == nil || target.unsent || target.text != "hello" {
		t.Fatalf("forged revoke changed target: %#v", target)
	}
}

func TestEncryptedDebugLogRedactsPayloadAndFailuresAreIgnored(t *testing.T) {
	path := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", path)
	cache := newCacheActionTestCache(12345, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	_, ec := reactionFixApp(t, cache)
	cache.putEncryptedMessage(12345, 2, "target-secret-id", "hello", 10)
	chat := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}
	message := reactionFixMessage(t, chat, "target-secret-id", "👍", 100)
	message.GetPayload().GetContent().GetReactionMessage().Key.RemoteJID = proto.String("1@msgr")
	ec.handleEvent(reactionFixEvent(chat, "2", "reaction-secret-id", message))

	bad := reactionFixMessage(t, chat, "target-secret-id", "💥", 101)
	bad.GetPayload().GetContent().GetReactionMessage().Key.RemoteJID = proto.String("12345@g.us")
	ec.handleEvent(reactionFixEvent(chat, "2", "bad-secret-id", bad))
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	text := string(data)
	for _, want := range []string{"kind=reaction", "reaction applied", "reaction dropped: invalid payload"} {
		if !strings.Contains(text, want) {
			t.Errorf("debug log missing %q: %s", want, text)
		}
	}
	for _, secret := range []string{"target-secret-id", "reaction-secret-id", "bad-secret-id", "👍", "💥", "12345@msgr", "1@msgr", "hello"} {
		if strings.Contains(text, secret) {
			t.Errorf("debug log contains sensitive value %q: %s", secret, text)
		}
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if !isPrivate(path, info, 0o600) {
		t.Fatalf("debug log mode = %o", info.Mode().Perm())
	}

	// An unwritable path must not prevent the reaction from being applied.
	t.Setenv("M_TUI_DEBUG_LOG", t.TempDir())
	ec.handleEvent(reactionFixEvent(chat, "2", "another-reaction", message))
	if got := reactionFixValues(t, cache, 12345); len(got) != 1 || got[0].Count != 1 {
		t.Fatalf("logging failure changed reaction state: %#v", got)
	}

	unsetPath := filepath.Join(t.TempDir(), "unset.log")
	t.Setenv("M_TUI_DEBUG_LOG", unsetPath)
	if err := os.Unsetenv("M_TUI_DEBUG_LOG"); err != nil {
		t.Fatal(err)
	}
	ec.handleEvent(reactionFixEvent(chat, "2", "unset-reaction", message))
	if _, err := os.Stat(unsetPath); !os.IsNotExist(err) {
		t.Fatalf("unset debug variable created a file: %v", err)
	}
}
