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
	if messages[0] != (message{Sender: "You", Text: "first", ID: "a", FromMe: true, TimestampMs: 10}) ||
		messages[1] != (message{Sender: "Alice Example", Text: "second", ID: "b", TimestampMs: 20}) {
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
	if messages[1] != (message{Sender: "You", Text: "hello", ID: "real-id", FromMe: true, TimestampMs: 1001}) {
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

func TestCacheRegularAttachmentsPreserveMediaNamesAndLookupScope(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(1)
	tbl := &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice"}},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 2, ThreadType: table.ONE_TO_ONE,
		}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "media", SenderId: 2, Text: "", TimestampMs: 10, PrimarySortKey: 10,
		}},
		LSInsertBlobAttachment: []*table.LSInsertBlobAttachment{
			{
				ThreadKey: 2, MessageId: "media", AttachmentFbid: "att-image", Filename: "photo.png",
				AttachmentType: table.AttachmentTypeImage, PlayableUrl: "https://scontent.xx.fbcdn.net/photo",
				PlayableUrlMimeType: "image/png",
			},
			{
				ThreadKey: 2, MessageId: "media", AttachmentFbid: "att-file", Filename: "notes.txt",
				AttachmentType: table.AttachmentTypeFile, PlayableUrl: "https://cdn.facebook.com/notes",
				PlayableUrlMimeType: "text/plain",
			},
		},
	}
	cache.ingest(tbl)
	cache.ingest(tbl)

	messages := cache.messages(2)
	if len(messages) != 2 {
		t.Fatalf("got %d media entries, want 2: %#v", len(messages), messages)
	}
	if messages[0] != (message{Sender: "Alice", Text: "Shared an image: photo.png", AttachmentID: "att-image", AttachmentKind: "image", ID: "media", TimestampMs: 10}) {
		t.Fatalf("unexpected image entry: %#v", messages[0])
	}
	if messages[1] != (message{Sender: "Alice", Text: "Shared a file: notes.txt", AttachmentID: "att-file", AttachmentKind: "file", ID: "media", TimestampMs: 10}) {
		t.Fatalf("unexpected file entry: %#v", messages[1])
	}
	attachment, ok := cache.regularAttachment(2, "att-image")
	if !ok || attachment.ThreadID != 2 || attachment.MessageID != "media" || attachment.Name != "photo.png" || !attachment.Image {
		t.Fatalf("unexpected regular attachment lookup: %#v, %t", attachment, ok)
	}
	if _, ok := cache.regularAttachment(3, "att-image"); ok {
		t.Fatal("attachment lookup crossed thread boundaries")
	}
	cache.mu.RLock()
	orderLen := len(cache.attachmentOrder)
	cache.mu.RUnlock()
	if orderLen != 2 {
		t.Fatalf("duplicate ingest produced %d attachment references, want 2", orderLen)
	}

	cache.ingest(&table.LSTable{LSDeleteMessage: []*table.LSDeleteMessage{{ThreadKey: 2, MessageId: "media"}}})
	if _, ok := cache.regularAttachment(2, "att-image"); ok {
		t.Fatal("deleted message left a downloadable attachment reference")
	}
}

func TestCacheBoundsRegularAttachmentReferences(t *testing.T) {
	cache := newMessageCache()
	cache.ingest(routerTestThread(7, table.GROUP_THREAD))
	attachments := make([]regularAttachment, maxCachedAttachments+1)
	for i := range attachments {
		attachments[i] = regularAttachment{
			ThreadID: 7, MessageID: "media", Name: fmt.Sprintf("file-%d", i), id: fmt.Sprintf("att-%d", i),
		}
	}
	cache.mu.Lock()
	cache.putMessageLocked(7, "media", "", 2, "", 1, 1, 0, false, false, false, true)
	cache.setRegularAttachmentsLocked(7, "media", attachments)
	mapLen := len(cache.attachmentsByID)
	orderLen := len(cache.attachmentOrder)
	cache.mu.Unlock()
	if mapLen != maxCachedAttachments || orderLen != maxCachedAttachments {
		t.Fatalf("attachment store exceeded bound: map=%d order=%d", mapLen, orderLen)
	}
	if _, ok := cache.regularAttachment(7, "att-0"); ok {
		t.Fatal("oldest attachment was not evicted")
	}
	if _, ok := cache.regularAttachment(7, fmt.Sprintf("att-%d", maxCachedAttachments)); !ok {
		t.Fatal("newest attachment was evicted")
	}
	if _, ok := cache.regularAttachment(8, fmt.Sprintf("att-%d", maxCachedAttachments)); ok {
		t.Fatal("bounded attachment lookup crossed threads")
	}
	messages := cache.messages(7)
	if len(messages) != maxCachedAttachments {
		t.Fatalf("got %d bounded media entries, want %d", len(messages), maxCachedAttachments)
	}
	if messages[0].AttachmentID != "att-1" {
		t.Fatalf("unexpected first bounded media entry: %#v", messages[0])
	}
}

func TestCacheHybridRowsCreateEncryptedInboxEntries(t *testing.T) {
	tests := []struct {
		name       string
		threadType table.ThreadType
		groupHint  bool
		wantType   table.ThreadType
	}{
		{name: "explicit group", threadType: table.ENCRYPTED_OVER_WA_GROUP, wantType: table.ENCRYPTED_OVER_WA_GROUP},
		{name: "default direct", threadType: table.UNKNOWN_THREAD_TYPE, wantType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE},
		{name: "default group", threadType: table.UNKNOWN_THREAD_TYPE, groupHint: true, wantType: table.ENCRYPTED_OVER_WA_GROUP},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			cache := newMessageCache()
			cache.ingest(&table.LSTable{LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
				ThreadKey: 55, ThreadJID: 99, ThreadType: test.threadType, IsGroupThread: test.groupHint,
				LastActivityTimestampMS: 123,
			}}})
			thread, ok := cache.thread(99)
			if !ok || !thread.encrypted || thread.lightspeedID != 55 || thread.threadType != test.wantType {
				t.Fatalf("unexpected hybrid inbox entry: %#v, %t", thread, ok)
			}
			if _, ok := cache.thread(55); ok {
				t.Fatal("raw hybrid ID was exposed as a separate conversation")
			}
			conversations := cache.conversations()
			if len(conversations) != 1 || conversations[0].ID != "99" || !conversations[0].Encrypted {
				t.Fatalf("hybrid conversation missing encrypted flag: %#v", conversations)
			}
		})
	}
}

func TestCacheLinkAndRealEventCreateMissingEncryptedThreads(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(1)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 2, Name: "Alice"}},
		LSCreateOpenToE2EEThreadLink: []*table.LSCreateOpenToE2EEThreadLink{{
			OpenThreadID: 55, ArmadilloThreadID: 99, TimestampMS: 100,
		}},
	})
	linkThread, ok := cache.thread(99)
	if !ok || !linkThread.encrypted || linkThread.threadType != table.UNKNOWN_THREAD_TYPE || linkThread.lightspeedID != 55 {
		t.Fatalf("unexpected link-only thread: %#v, %t", linkThread, ok)
	}
	cache.putEncryptedMessage(77, 2, "event-id", "hello", 200)
	eventThread, ok := cache.thread(77)
	cache.mu.RLock()
	var eventActivity int64
	if thread := cache.threads[77]; thread != nil {
		eventActivity = thread.activity
	}
	cache.mu.RUnlock()
	if !ok || !eventThread.encrypted || eventThread.threadType != table.UNKNOWN_THREAD_TYPE || eventActivity != 200 {
		t.Fatalf("unexpected event-only thread: %#v, %t, activity %d", eventThread, ok, eventActivity)
	}
	messages := cache.messages(77)
	if len(messages) != 1 || messages[0] != (message{Sender: "Alice", Text: "hello", ID: "event-id", TimestampMs: 200}) {
		t.Fatalf("event-only message missing: %#v", messages)
	}
	conversations := cache.conversations()
	if len(conversations) != 2 || !conversations[0].Encrypted || !conversations[1].Encrypted {
		t.Fatalf("missing encrypted inbox conversations: %#v", conversations)
	}
}

func TestCacheEncryptedEventDoesNotOverwriteRegularThread(t *testing.T) {
	cache := newMessageCache()
	cache.ingest(routerTestThread(88, table.ONE_TO_ONE))
	cache.putEncryptedMessage(88, 2, "event-id", "hello", 200)
	thread, ok := cache.thread(88)
	if !ok || thread.encrypted {
		t.Fatalf("regular thread was overwritten by encrypted event: %#v", thread)
	}
	if messages := cache.messages(88); len(messages) != 0 {
		t.Fatalf("encrypted event entered regular thread: %#v", messages)
	}
}

func TestCacheSameBatchActiveRowsSurviveTombstones(t *testing.T) {
	cache := newMessageCache()
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{
		{ThreadKey: 1, ThreadType: table.GROUP_THREAD},
		{ThreadKey: 2, ThreadType: table.GROUP_THREAD},
		{ThreadKey: 3, ThreadType: table.GROUP_THREAD},
		{ThreadKey: 4, ThreadType: table.GROUP_THREAD},
	}})
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{
			{ThreadKey: 1, ThreadType: table.GROUP_THREAD},
		},
		LSUpdateOrInsertThread: []*table.LSUpdateOrInsertThread{
			{ThreadKey: 2, ThreadType: table.GROUP_THREAD},
		},
		LSVerifyThreadExists: []*table.LSVerifyThreadExists{
			{ThreadKey: 3, ThreadType: table.GROUP_THREAD},
		},
		LSInsertNewMessageRange: []*table.LSInsertNewMessageRange{
			{ThreadKey: 4},
		},
		LSDeleteThread: []*table.LSDeleteThread{
			{ThreadKey: 1},
			{ThreadKey: 3},
		},
		LSDeletePartialThread: []*table.LSDeletePartialThread{
			{ThreadKey: 2},
		},
		LSHybridThreadDelete: []*table.LSHybridThreadDelete{
			{ThreadKey: 4},
		},
	})
	for threadID := int64(1); threadID <= 4; threadID++ {
		if _, ok := cache.thread(threadID); !ok {
			t.Errorf("thread %d with a same-batch active row was deleted", threadID)
		}
	}

	cache.ingest(&table.LSTable{
		LSDeleteThread: []*table.LSDeleteThread{
			{ThreadKey: 1},
			{ThreadKey: 3},
		},
		LSDeletePartialThread: []*table.LSDeletePartialThread{
			{ThreadKey: 2},
		},
		LSHybridThreadDelete: []*table.LSHybridThreadDelete{
			{ThreadKey: 4},
		},
	})
	for threadID := int64(1); threadID <= 4; threadID++ {
		if _, ok := cache.thread(threadID); ok {
			t.Errorf("thread %d survived a delete-only batch", threadID)
		}
	}
}

func TestCacheHybridTombstonesYieldToSameBatchMapping(t *testing.T) {
	tests := []struct {
		name          string
		addDelete     func(*table.LSTable)
		legacyCleanup bool
	}{
		{name: "delete", addDelete: func(tbl *table.LSTable) {
			tbl.LSDeleteThread = []*table.LSDeleteThread{{ThreadKey: 55}}
		}},
		{name: "partial delete", addDelete: func(tbl *table.LSTable) {
			tbl.LSDeletePartialThread = []*table.LSDeletePartialThread{{ThreadKey: 55}}
		}},
		{name: "hybrid legacy delete", legacyCleanup: true, addDelete: func(tbl *table.LSTable) {
			tbl.LSHybridThreadDelete = []*table.LSHybridThreadDelete{{ThreadKey: 55}}
		}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			cache := newMessageCache()
			cache.putEncryptedMessage(99, 2, "event-id", "hello", 100)
			tbl := &table.LSTable{LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
				ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			}}}
			test.addDelete(tbl)
			cache.ingest(tbl)

			thread, ok := cache.thread(99)
			if !ok || !thread.encrypted || thread.lightspeedID != 55 {
				t.Fatalf("same-batch mapping did not preserve encrypted thread: %#v, %t", thread, ok)
			}
			if messages := cache.messages(99); len(messages) != 1 {
				t.Fatalf("same-batch mapping lost %d encrypted messages, want 1", len(messages))
			}
			if _, ok := cache.thread(55); ok {
				t.Fatal("raw hybrid ID was exposed as a separate conversation")
			}

			deleteOnly := &table.LSTable{}
			test.addDelete(deleteOnly)
			cache.ingest(deleteOnly)
			if test.legacyCleanup {
				if _, ok := cache.thread(99); !ok {
					t.Fatal("legacy row cleanup removed the mapped encrypted thread")
				}
				if messages := cache.messages(99); len(messages) != 1 {
					t.Fatalf("legacy row cleanup left %d encrypted messages, want 1", len(messages))
				}
				cache.ingest(&table.LSTable{LSDeleteThread: []*table.LSDeleteThread{{ThreadKey: 55}}})
			}
			if _, ok := cache.thread(99); ok {
				t.Fatal("mapped encrypted thread survived a true delete-only batch")
			}
			if messages := cache.messages(99); len(messages) != 0 {
				t.Fatalf("delete-only batch left %d encrypted messages", len(messages))
			}
			cache.mu.RLock()
			_, aliasRemaining := cache.threadAliases[55]
			cache.mu.RUnlock()
			if aliasRemaining {
				t.Fatal("delete-only batch left the hybrid alias behind")
			}
		})
	}
}

func TestCacheParticipantNicknamesMigrateFormatAndDelete(t *testing.T) {
	const selfID = int64(1000001)
	const threadKey = int64(1000002)
	const recipient = int64(1000003)
	cache := newMessageCache()
	cache.setSelfID(selfID)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: recipient, Name: "Contact Name"}},
		LSAddParticipantIdToGroupThread: []*table.LSAddParticipantIdToGroupThread{
			{ThreadKey: threadKey, ContactId: recipient, Nickname: "  Thread Nickname  "},
			{ThreadKey: threadKey, ContactId: selfID, Nickname: "Self Nickname"},
		},
	})
	cache.ingest(&table.LSTable{LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
		ThreadKey: threadKey, ThreadJID: recipient, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
	}}})

	cache.mu.RLock()
	_, rawRemaining := cache.participantNicknames[cachedParticipantNicknameKey{threadID: threadKey, contactID: recipient}]
	mappedName := cache.participantNicknames[cachedParticipantNicknameKey{threadID: recipient, contactID: recipient}]
	cache.mu.RUnlock()
	if rawRemaining || mappedName != "Thread Nickname" {
		t.Fatalf("nickname migration failed: raw=%t mapped=%q", rawRemaining, mappedName)
	}
	conversations := cache.conversations()
	if len(conversations) != 1 || conversations[0].Title != "Thread Nickname" ||
		conversations[0].ThreadKey != "1000002" || conversations[0].ID != "1000003" {
		t.Fatalf("unexpected nickname conversation: %#v", conversations)
	}
	cache.putEncryptedMessage(recipient, recipient, "incoming", "hello", 100)
	cache.putEncryptedMessage(recipient, selfID, "outgoing", "hi", 101)
	messages := cache.messages(recipient)
	if len(messages) != 2 || messages[0].Sender != "Thread Nickname" || messages[1].Sender != "You" {
		t.Fatalf("unexpected nickname senders: %#v", messages)
	}

	cache.ingest(&table.LSTable{LSDeleteThread: []*table.LSDeleteThread{{ThreadKey: threadKey}}})
	cache.mu.RLock()
	remaining := len(cache.participantNicknames)
	orderRemaining := len(cache.participantNicknameOrder)
	cache.mu.RUnlock()
	if remaining != 0 || orderRemaining != 0 {
		t.Fatalf("thread deletion left nicknames: map=%d order=%d", remaining, orderRemaining)
	}
}

func TestCacheParticipantNicknameAfterMappingAndSelfFallback(t *testing.T) {
	const selfID = int64(1000001)
	const threadKey = int64(1000002)
	const recipient = int64(1000003)
	t.Run("row after mapping", func(t *testing.T) {
		cache := newMessageCache()
		cache.setSelfID(selfID)
		cache.ingest(&table.LSTable{
			LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
				ThreadKey: threadKey, ThreadJID: recipient, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			}},
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: recipient, Name: "Contact Name"}},
			LSAddParticipantIdToGroupThread: []*table.LSAddParticipantIdToGroupThread{{
				ThreadKey: threadKey, ContactId: recipient, Nickname: "  Later Nickname  ",
			}},
		})
		conversations := cache.conversations()
		if len(conversations) != 1 || conversations[0].Title != "Later Nickname" {
			t.Fatalf("later nickname was not applied: %#v", conversations)
		}
	})
	t.Run("self nickname is not a title", func(t *testing.T) {
		cache := newMessageCache()
		cache.setSelfID(selfID)
		cache.ingest(&table.LSTable{
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: recipient, Name: "Contact Name"}},
			LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
				ThreadKey: recipient, ThreadType: table.ONE_TO_ONE,
			}},
			LSAddParticipantIdToGroupThread: []*table.LSAddParticipantIdToGroupThread{{
				ThreadKey: recipient, ContactId: selfID, Nickname: "Self Nickname",
			}},
		})
		conversations := cache.conversations()
		if len(conversations) != 1 || conversations[0].Title != "Contact Name" {
			t.Fatalf("self nickname became a title: %#v", conversations)
		}
	})
}

func TestCacheBoundsParticipantNicknames(t *testing.T) {
	cache := newMessageCache()
	tbl := &table.LSTable{}
	for i := 0; i < maxCachedParticipantNicknames+1; i++ {
		tbl.LSAddParticipantIdToGroupThread = append(tbl.LSAddParticipantIdToGroupThread,
			&table.LSAddParticipantIdToGroupThread{
				ThreadKey: 7, ContactId: int64(1000 + i), Nickname: fmt.Sprintf("nickname-%d", i),
			})
	}
	cache.ingest(tbl)
	cache.mu.RLock()
	mapLen := len(cache.participantNicknames)
	orderLen := len(cache.participantNicknameOrder)
	_, oldestRemaining := cache.participantNicknames[cachedParticipantNicknameKey{threadID: 7, contactID: 1000}]
	_, newestRemaining := cache.participantNicknames[cachedParticipantNicknameKey{
		threadID: 7, contactID: int64(1000 + maxCachedParticipantNicknames),
	}]
	cache.mu.RUnlock()
	if mapLen != maxCachedParticipantNicknames || orderLen != maxCachedParticipantNicknames || oldestRemaining || !newestRemaining {
		t.Fatalf("unexpected nickname bounds: map=%d order=%d oldest=%t newest=%t",
			mapLen, orderLen, oldestRemaining, newestRemaining)
	}
}
