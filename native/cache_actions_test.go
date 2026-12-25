package main

import (
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

func newCacheActionTestCache(threadID int64, threadType table.ThreadType) *messageCache {
	cache := newMessageCache()
	cache.setSelfID(1)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			{Id: 1, Name: "Self User"},
			{Id: 2, Name: "Alice Example"},
			{Id: 3, Name: "Mallory Example"},
		},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: threadID, ThreadType: threadType, FolderName: "inbox",
		}},
	})
	return cache
}

func TestCacheReactionLatestSenderTimestampWins(t *testing.T) {
	cache := newCacheActionTestCache(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	cache.putEncryptedMessage(99, 2, "target", "hello", 10)
	if !cache.applyEncryptedReaction(99, 2, "target", "👍", 200) {
		t.Fatal("initial reaction was rejected")
	}
	if cache.applyEncryptedReaction(99, 2, "target", "❤️", 100) {
		t.Fatal("older reaction change was accepted")
	}
	if !cache.applyEncryptedReaction(99, 1, "target", "👍", 150) {
		t.Fatal("own reaction was rejected")
	}
	messages := cache.messages(99)
	if len(messages) != 1 || messages[0].Reactions == nil {
		t.Fatalf("reactions missing: %#v", messages)
	}
	reactions := *messages[0].Reactions
	if len(reactions) != 1 || reactions[0].Emoji != "👍" || reactions[0].Count != 2 || !reactions[0].Mine {
		t.Fatalf("unexpected aggregated reactions: %#v", reactions)
	}
	if !cache.applyEncryptedReaction(99, 2, "target", "", 250) {
		t.Fatal("newer reaction removal was rejected")
	}
	if cache.applyEncryptedReaction(99, 1, "target", "", 100) {
		t.Fatal("older own reaction removal was accepted")
	}
	reactions = *cache.messages(99)[0].Reactions
	if len(reactions) != 1 || reactions[0].Count != 1 || !reactions[0].Mine {
		t.Fatalf("older removal changed newer state: %#v", reactions)
	}
	if !cache.applyEncryptedReaction(99, 1, "target", "", 300) {
		t.Fatal("final reaction removal was rejected")
	}
	if reactions := cache.messages(99)[0].Reactions; reactions != nil {
		t.Fatalf("reactions remained after removal: %#v", *reactions)
	}
	if cache.applyEncryptedReaction(99, 2, "missing", "👍", 400) {
		t.Fatal("reaction for an unknown target was accepted")
	}
	if len(cache.messages(99)) != 1 {
		t.Fatal("reaction created a visible message")
	}
}

func TestCacheReplyPreviewKnownUnknownAndBounded(t *testing.T) {
	cache := newCacheActionTestCache(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	longText := strings.Repeat("x", maxReplyPreviewRunes+20)
	cache.putEncryptedMessage(99, 2, "target", longText, 10)
	cache.putEncryptedMessageWithReply(99, 1, "reply", "reply text", 20, "target")
	cache.putEncryptedMessageWithReply(99, 1, "unknown-reply", "unknown target", 30, "missing")
	messages := cache.messages(99)
	if len(messages) != 3 {
		t.Fatalf("unexpected messages: %#v", messages)
	}
	reply := messages[1].ReplyTo
	if reply == nil || reply.Sender != "Alice Example" || len([]rune(reply.Text)) != maxReplyPreviewRunes {
		t.Fatalf("unexpected known reply preview: %#v", reply)
	}
	unknown := messages[2].ReplyTo
	if unknown == nil || unknown.Text != unavailableMessageText {
		t.Fatalf("unexpected unknown reply preview: %#v", unknown)
	}
	if messages[1].ID != "reply" || !messages[1].FromMe {
		t.Fatalf("message identity metadata missing: %#v", messages[1])
	}
}

func TestCacheRevokeTombstoneForgedAndEarlyEvents(t *testing.T) {
	cache := newCacheActionTestCache(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	cache.putEncryptedMessage(99, 1, "own", "secret text", 10, cacheStoreTestMediaRef())
	cache.applyEncryptedReaction(99, 2, "own", "👍", 20)
	if !cache.applyEncryptedRevoke(99, 1, "own", 30) {
		t.Fatal("own revoke was rejected")
	}
	cache.mu.RLock()
	tombstone := cache.messagesByThread[99]["own"]
	attachmentCount := len(cache.encryptedAttachments)
	cache.mu.RUnlock()
	if tombstone == nil || !tombstone.unsent || tombstone.text != "" || tombstone.replyTo != "" ||
		tombstone.reactions != nil || len(tombstone.attachmentIDs) != 0 || attachmentCount != 0 {
		t.Fatalf("unexpected tombstone: %#v, attachments=%d", tombstone, attachmentCount)
	}
	messages := cache.messages(99)
	if len(messages) != 1 || messages[0].Text != unsentMessageText || !messages[0].Unsent || messages[0].Reactions != nil {
		t.Fatalf("unexpected tombstone protocol message: %#v", messages)
	}
	if _, err := cache.actionTarget(99, "own"); err == nil {
		t.Fatal("tombstone remained actionable")
	}
	cache.putEncryptedMessage(99, 1, "own", "secret text", 40, cacheStoreTestMediaRef())
	cache.ingest(&table.LSTable{LSEditMessage: []*table.LSEditMessage{{MessageID: "own", Text: "edited resurrection"}}})
	cache.mu.RLock()
	redelivered := cache.messagesByThread[99]["own"]
	cache.mu.RUnlock()
	if redelivered == nil || !redelivered.unsent || redelivered.text != "" {
		t.Fatalf("redelivery resurrected tombstone: %#v", redelivered)
	}

	cache.putEncryptedMessage(99, 2, "other", "other text", 50)
	if cache.applyEncryptedRevoke(99, 3, "other", 60) {
		t.Fatal("forged revoke was accepted")
	}
	cache.mu.RLock()
	other := cache.messagesByThread[99]["other"]
	cache.mu.RUnlock()
	if other == nil || other.unsent || other.text != "other text" {
		t.Fatalf("forged revoke changed target: %#v", other)
	}

	if !cache.applyEncryptedRevoke(99, 2, "early-forged", 70) {
		t.Fatal("early revoke was not remembered")
	}
	cache.putEncryptedMessage(99, 3, "early-forged", "original text", 80)
	cache.mu.RLock()
	earlyForged := cache.messagesByThread[99]["early-forged"]
	cache.mu.RUnlock()
	if earlyForged == nil || earlyForged.unsent || earlyForged.text != "original text" || earlyForged.senderID != 3 {
		t.Fatalf("forged early revoke blocked the real author: %#v", earlyForged)
	}

	if !cache.applyEncryptedRevoke(99, 2, "early-valid", 90) {
		t.Fatal("second early revoke was not remembered")
	}
	cache.putEncryptedMessage(99, 2, "early-valid", "redelivered text", 100)
	cache.mu.RLock()
	earlyValid := cache.messagesByThread[99]["early-valid"]
	cache.mu.RUnlock()
	if earlyValid == nil || !earlyValid.unsent || earlyValid.text != "" {
		t.Fatalf("valid early revoke did not survive redelivery: %#v", earlyValid)
	}
}

func TestEncryptedIncomingReplyReactionAndRevokeEvents(t *testing.T) {
	cache := newCacheActionTestCache(12345, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache = cache
	a.started = true
	ec := &encryptedClient{onEvent: a.handleEncryptedEvent}
	a.encrypted = ec
	cache.putEncryptedMessage(12345, 2, "target", "hello", 10)
	chat := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}

	quoted := encryptedTestEvent(newEncryptedTextMessage("reply text", ""))
	quoted.Info.ID = "reply-event"
	quoted.FBApplication = &waMsgApplication.MessageApplication{Metadata: &waMsgApplication.MessageApplication_Metadata{
		QuotedMessage: &waMsgApplication.MessageApplication_Metadata_QuotedMessage{
			StanzaID:  proto.String("target"),
			RemoteJID: proto.String(chat.String()),
		},
	}}
	converted, _, err := convertEncryptedIncomingMessage(quoted)
	if err != nil || converted.replyTo != "target" || converted.kind != encryptedIncomingText {
		t.Fatalf("quoted message conversion = %#v, %v", converted, err)
	}
	ec.handleEvent(quoted)
	cache.mu.RLock()
	reply := cache.messagesByThread[12345]["reply-event"]
	cache.mu.RUnlock()
	if reply == nil || reply.replyTo != "target" {
		t.Fatalf("quoted reply metadata was not cached: %#v", reply)
	}

	reaction, err := makeEncryptedReactionMessage(chat, encryptedMessageTarget{messageID: "target", senderID: 2}, "👍", 100)
	if err != nil {
		t.Fatal(err)
	}
	reactionEvent := encryptedTestEvent(reaction)
	reactionEvent.Info.ID = "reaction-event"
	reactionEvent.Info.Sender.User = "2"
	ec.handleEvent(reactionEvent)
	cache.mu.RLock()
	target := cache.messagesByThread[12345]["target"]
	reactionVisible := cache.messagesByThread[12345]["reaction-event"]
	cache.mu.RUnlock()
	if target == nil || target.reactions[2].emoji != "👍" || reactionVisible != nil {
		t.Fatalf("incoming reaction was not applied cleanly: target=%#v visible=%#v", target, reactionVisible)
	}

	peerPerspective, err := makeEncryptedReactionMessage(chat, encryptedMessageTarget{messageID: "target", senderID: 2}, "❤️", 101)
	if err != nil {
		t.Fatal(err)
	}
	// In a 1:1 chat the peer can write our own JID from their perspective.
	peerPerspective.GetPayload().GetContent().GetReactionMessage().Key.RemoteJID = proto.String("1@msgr")
	if converted, _, err = convertEncryptedIncomingMessage(encryptedTestEvent(peerPerspective)); err != nil || converted.actionTargetID != "target" {
		t.Fatalf("peer-perspective reaction target was rejected: %#v, %v", converted, err)
	}
	groupRemote, err := makeEncryptedReactionMessage(chat, encryptedMessageTarget{messageID: "target", senderID: 2}, "❤️", 102)
	if err != nil {
		t.Fatal(err)
	}
	groupRemote.GetPayload().GetContent().GetReactionMessage().Key.RemoteJID = proto.String("12345@g.us")
	if _, _, err = convertEncryptedIncomingMessage(encryptedTestEvent(groupRemote)); err == nil {
		t.Fatal("group-server reaction target was accepted in a 1:1 chat")
	}

	revoke, err := makeEncryptedRevokeMessage(chat, encryptedMessageTarget{messageID: "target", senderID: 2, fromMe: true})
	if err != nil {
		t.Fatal(err)
	}
	forged := encryptedTestEvent(revoke)
	forged.Info.ID = "forged-revoke-event"
	forged.Info.Sender.User = "3"
	ec.handleEvent(forged)
	cache.mu.RLock()
	forgedTarget := cache.messagesByThread[12345]["target"]
	cache.mu.RUnlock()
	if forgedTarget == nil || forgedTarget.unsent || forgedTarget.text != "hello" {
		t.Fatalf("forged incoming revoke changed target: %#v", forgedTarget)
	}
	valid := encryptedTestEvent(revoke)
	valid.Info.ID = "valid-revoke-event"
	valid.Info.Sender.User = "2"
	ec.handleEvent(valid)
	cache.mu.RLock()
	revokedTarget := cache.messagesByThread[12345]["target"]
	forgedVisible := cache.messagesByThread[12345]["forged-revoke-event"]
	validVisible := cache.messagesByThread[12345]["valid-revoke-event"]
	cache.mu.RUnlock()
	if revokedTarget == nil || !revokedTarget.unsent || revokedTarget.text != "" || forgedVisible != nil || validVisible != nil {
		t.Fatalf("incoming revoke was not applied cleanly: target=%#v forged=%#v valid=%#v",
			revokedTarget, forgedVisible, validVisible)
	}
}
