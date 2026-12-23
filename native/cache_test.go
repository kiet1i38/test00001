package main

import (
	"fmt"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

func TestCacheIngestDeduplicatesOrdersAndUsesNames(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(1)
	tbl := &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			{Id: 1, Name: "Self User"},
			{Id: 2, Name: "Alice Example"},
		},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{
			{ThreadKey: 2, ThreadType: table.ONE_TO_ONE, Snippet: "later", SnippetSenderContactId: 2, LastActivityTimestampMs: 20},
			{ThreadKey: 50, ThreadName: "Team", ThreadType: table.GROUP_THREAD, LastActivityTimestampMs: 5},
		},
		LSInsertMessage: []*table.LSInsertMessage{
			{ThreadKey: 2, MessageId: "b", SenderId: 2, Text: "second", TimestampMs: 20, PrimarySortKey: 20},
			{ThreadKey: 2, MessageId: "a", SenderId: 1, Text: "first", TimestampMs: 10, PrimarySortKey: 10},
		},
	}
	cache.ingest(tbl)
	cache.ingest(tbl)

	messages := cache.messages(2)
	if len(messages) != 2 {
		t.Fatalf("got %d messages after duplicate ingest, want 2", len(messages))
	}
	if messages[0] != (message{Sender: "You", Text: "first"}) || messages[1] != (message{Sender: "Alice Example", Text: "second"}) {
		t.Fatalf("unexpected ordered messages: %#v", messages)
	}
	conversations := cache.conversations()
	if len(conversations) != 2 || conversations[0].ID != "2" {
		t.Fatalf("unexpected conversation order: %#v", conversations)
	}
	if conversations[0].Title != "Alice Example" || conversations[0].Preview != "Alice Example: later" {
		t.Fatalf("conversation did not use human names: %#v", conversations[0])
	}
}

func TestCacheBoundsMessagesAndEvictsOldest(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(1)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{
		{ThreadKey: 7, ThreadType: table.GROUP_THREAD, ThreadName: "Bounded"},
	}})
	for i := 0; i < maxCachedMessages+5; i++ {
		cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 7, MessageId: fmt.Sprintf("m-%d", i), SenderId: 2,
			Text: fmt.Sprintf("message-%d", i), TimestampMs: int64(i + 1), PrimarySortKey: int64(i + 1),
		}}})
	}
	messages := cache.messages(7)
	if len(messages) != maxCachedMessages {
		t.Fatalf("got %d cached messages, want %d", len(messages), maxCachedMessages)
	}
	if messages[0].Text != "message-5" || messages[len(messages)-1].Text != fmt.Sprintf("message-%d", maxCachedMessages+4) {
		t.Fatalf("unexpected eviction boundaries: first %q last %q", messages[0].Text, messages[len(messages)-1].Text)
	}
}

func TestCacheRoutesHybridEncryptedThreadAndDeduplicatesLocalEcho(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(1)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice"}},
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
			ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		}},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 55, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
		}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 55, MessageId: "ciphertext-row", SenderId: 2, Text: "not plaintext", TimestampMs: 1,
		}},
	})
	if _, ok := cache.thread(55); ok {
		t.Fatal("raw hybrid thread ID was exposed instead of its encrypted ID")
	}
	thread, ok := cache.thread(99)
	if !ok || !thread.encrypted || thread.lightspeedID != 55 {
		t.Fatalf("unexpected encrypted thread snapshot: %#v, %t", thread, ok)
	}
	if messages := cache.messages(99); len(messages) != 0 {
		t.Fatalf("Lightspeed ciphertext rows entered the plaintext cache: %#v", messages)
	}

	cache.putEncryptedMessage(99, 2, "incoming", "hi", 900)
	cache.addOutgoing(99, "local-1", "1", "hello", 1000, true)
	cache.putEncryptedMessage(99, 1, "real-id", "hello", 1001)
	messages := cache.messages(99)
	if len(messages) != 2 {
		t.Fatalf("local echo was not deduplicated: %#v", messages)
	}
	if messages[1] != (message{Sender: "You", Text: "hello"}) {
		t.Fatalf("unexpected outgoing echo: %#v", messages[1])
	}
	cache.mu.RLock()
	_, localRemaining := cache.messagesByThread[99]["local-1"]
	_, realPresent := cache.messagesByThread[99]["real-id"]
	cache.mu.RUnlock()
	if localRemaining || !realPresent {
		t.Fatalf("echo rekey failed: local remaining %t, real present %t", localRemaining, realPresent)
	}
}

func TestCacheEncryptionClassificationDoesNotDowngrade(t *testing.T) {
	cache := newMessageCache()
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: 77, ThreadType: table.TINCAN_ONE_TO_ONE, FolderName: "inbox",
	}}})
	cache.ingest(&table.LSTable{LSUpdateOrInsertThread: []*table.LSUpdateOrInsertThread{{
		ThreadKey: 77, ThreadType: table.ONE_TO_ONE, FolderName: "inbox",
	}}})
	thread, ok := cache.thread(77)
	if !ok || !thread.encrypted {
		t.Fatalf("encrypted thread was downgraded: %#v, %t", thread, ok)
	}
}

func TestCacheOptimisticReplacementEditAndDelete(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(1)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: 2, ThreadType: table.ONE_TO_ONE,
	}}})
	cache.addOutgoing(2, "local", "otid", "before", 10, true)
	cache.ingest(&table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{
		OfflineThreadingId: "otid", MessageId: "server-id",
	}}})
	cache.ingest(&table.LSTable{LSEditMessage: []*table.LSEditMessage{{MessageID: "server-id", Text: "after"}}})
	messages := cache.messages(2)
	if len(messages) != 1 || messages[0].Text != "after" {
		t.Fatalf("unexpected replacement/edit result: %#v", messages)
	}
	cache.ingest(&table.LSTable{LSDeleteMessage: []*table.LSDeleteMessage{{ThreadKey: 2, MessageId: "server-id"}}})
	if messages := cache.messages(2); len(messages) != 0 {
		t.Fatalf("delete left messages behind: %#v", messages)
	}
}
