package main

import (
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

// helper to create a standard regular (non-encrypted) thread for XMA tests.
func xmaTestCache(t *testing.T) *messageCache {
	t.Helper()
	cache := newMessageCache()
	cache.setSelfID(999)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: 42, ThreadType: table.ONE_TO_ONE, FolderName: "inbox",
	}}})
	return cache
}

func xmaTestTable(threadKey int64, messageID, text, title, url string) *table.LSTable {
	return &table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   threadKey,
			MessageId:   messageID,
			SenderId:    100,
			Text:        text,
			TimestampMs: 1000,
		}},
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey:      threadKey,
			MessageId:      messageID,
			AttachmentFbid: "att-" + messageID,
			TitleText:      title,
			ActionUrl:      url,
		}},
		LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{{
			AttachmentFbid: "att-" + messageID,
			ThreadKey:      threadKey,
			MessageId:      messageID,
			NativeUrl:      url,
		}},
	}
}

func getMessageText(t *testing.T, cache *messageCache, threadID int64, messageID string) string {
	t.Helper()
	msgs := cache.messages(threadID)
	for _, m := range msgs {
		if m.ID == messageID {
			return m.Text
		}
	}
	t.Fatalf("message %q not found in thread %d", messageID, threadID)
	return ""
}

// A1: Link is lost on re-ingest. Full table twice, then message row alone.
func TestReviewA1_LinkLostOnReingest(t *testing.T) {
	cache := xmaTestCache(t)
	tbl := xmaTestTable(42, "msg1", "check this", "Example Title", "https://example.com/article")

	// First ingest: message + XMA together.
	cache.ingest(tbl)
	got := getMessageText(t, cache, 42, "msg1")
	want := "check this\nhttps://example.com/article\nExample Title"
	if got != want {
		t.Fatalf("first ingest: text = %q, want %q", got, want)
	}

	// Second ingest: same full table again.
	cache.ingest(tbl)
	got = getMessageText(t, cache, 42, "msg1")
	if got != want {
		t.Fatalf("second ingest (full table): text = %q, want %q (link lost!)", got, want)
	}

	// Third ingest: message row alone (no XMA rows).
	cache.ingest(&table.LSTable{
		LSUpsertMessage: []*table.LSUpsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg1",
			SenderId:    100,
			Text:        "check this",
			TimestampMs: 1000,
		}},
	})
	got = getMessageText(t, cache, 42, "msg1")
	if got != want {
		t.Fatalf("third ingest (message row alone): text = %q, want %q (link lost!)", got, want)
	}
}

// A2: Empty-text message arriving BEFORE its XMA row must appear once both
// parts have arrived (either order).
func TestReviewA2_EmptyMessageBeforeXMA(t *testing.T) {
	cache := xmaTestCache(t)

	// First: empty-text message arrives alone (no XMA).
	cache.ingest(&table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg-empty",
			SenderId:    100,
			Text:        "",
			TimestampMs: 1000,
		}},
	})

	// Message should NOT exist yet (empty text, no attachments).
	msgs := cache.messages(42)
	for _, m := range msgs {
		if m.ID == "msg-empty" {
			t.Fatal("empty message should not be stored before XMA arrives")
		}
	}

	// Second: XMA arrives for that message.
	cache.ingest(&table.LSTable{
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey:      42,
			MessageId:      "msg-empty",
			AttachmentFbid: "att-empty",
			TitleText:      "Late Title",
			ActionUrl:      "https://example.com/late",
		}},
		LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{{
			AttachmentFbid: "att-empty",
			ThreadKey:      42,
			MessageId:      "msg-empty",
			NativeUrl:      "https://example.com/late",
		}},
	})

	// Now the message MUST appear with the enriched text.
	got := getMessageText(t, cache, 42, "msg-empty")
	want := "https://example.com/late\nLate Title"
	if got != want {
		t.Fatalf("after XMA arrives: text = %q, want %q (message never appeared!)", got, want)
	}
}

// A2 reverse: XMA first, then empty message.
func TestReviewA2_EmptyMessageAfterXMA(t *testing.T) {
	cache := xmaTestCache(t)

	// First: XMA arrives alone.
	cache.ingest(&table.LSTable{
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey:      42,
			MessageId:      "msg-reverse",
			AttachmentFbid: "att-reverse",
			TitleText:      "Early Title",
			ActionUrl:      "https://example.com/early",
		}},
		LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{{
			AttachmentFbid: "att-reverse",
			ThreadKey:      42,
			MessageId:      "msg-reverse",
			NativeUrl:      "https://example.com/early",
		}},
	})

	// Second: empty-text message arrives.
	cache.ingest(&table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg-reverse",
			SenderId:    100,
			Text:        "",
			TimestampMs: 1000,
		}},
	})

	got := getMessageText(t, cache, 42, "msg-reverse")
	want := "https://example.com/early\nEarly Title"
	if got != want {
		t.Fatalf("text = %q, want %q", got, want)
	}
}

// A3: processXMALinksLocked must run AFTER thread mapping is ingested,
// so XMA records are stored under the same mapped thread ID that the
// message loop uses. Test with a table which introduces the thread mapping
// itself.
func TestReviewA3_ThreadMappingOrder(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(999)

	// This table introduces a hybrid thread mapping (lightspeed 100 -> encrypted 200)
	// AND has XMA rows for the lightspeed thread key 100.
	// After ingest, the XMA record must be stored under the MAPPED thread ID (200),
	// not the raw ID (100), because processXMALinksLocked now runs after the
	// mapping is processed.
	tbl := &table.LSTable{
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
			ThreadKey:               100,
			ThreadJID:               200,
			ThreadType:              table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			IsGroupThread:           false,
			LastActivityTimestampMS: 1000,
		}},
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey:      100,
			MessageId:      "msg-mapped",
			AttachmentFbid: "att-mapped",
			TitleText:      "Mapped Title",
			ActionUrl:      "https://example.com/mapped",
		}},
		LSInsertAttachmentCta: []*table.LSInsertAttachmentCta{{
			AttachmentFbid: "att-mapped",
			ThreadKey:      100,
			MessageId:      "msg-mapped",
			NativeUrl:      "https://example.com/mapped",
		}},
	}
	cache.ingest(tbl)

	// The XMA record must be under the mapped thread ID (200), not the raw ID (100).
	cache.mu.RLock()
	_, underRaw := cache.xmaRecords[messageRef{threadID: 100, id: "msg-mapped"}]
	_, underMapped := cache.xmaRecords[messageRef{threadID: 200, id: "msg-mapped"}]
	cache.mu.RUnlock()

	if underRaw {
		t.Fatal("XMA record stored under raw thread ID 100; should be under mapped ID 200")
	}
	if !underMapped {
		t.Fatal("XMA record not found under mapped thread ID 200")
	}
}

// A4: Edit must replace user text while keeping the link line.
func TestReviewA4_EditKeepsLinkLine(t *testing.T) {
	cache := xmaTestCache(t)
	tbl := xmaTestTable(42, "msg-edit", "original text", "Edit Title", "https://example.com/edit")
	cache.ingest(tbl)

	got := getMessageText(t, cache, 42, "msg-edit")
	want := "original text\nhttps://example.com/edit\nEdit Title"
	if got != want {
		t.Fatalf("initial: text = %q, want %q", got, want)
	}

	// Now an edit arrives with new user text.
	cache.ingest(&table.LSTable{
		LSEditMessage: []*table.LSEditMessage{{
			MessageID: "msg-edit",
			Text:      "edited text",
		}},
	})

	got = getMessageText(t, cache, 42, "msg-edit")
	// The edit should replace the user text but keep the link and title lines.
	wantAfterEdit := "edited text\nhttps://example.com/edit\nEdit Title"
	if got != wantAfterEdit {
		t.Fatalf("after edit: text = %q, want %q (link line lost!?)", got, wantAfterEdit)
	}
}

// A4: Unsend must clear the XMA record and never resurrect.
func TestReviewA4_UnsendClearsXMA(t *testing.T) {
	cache := xmaTestCache(t)
	tbl := xmaTestTable(42, "msg-unsent", "unsent text", "Unsent Title", "https://example.com/unsent")
	cache.ingest(tbl)

	got := getMessageText(t, cache, 42, "msg-unsent")
	if !strings.Contains(got, "https://example.com/unsent") {
		t.Fatalf("initial: text = %q, want it to contain the link", got)
	}

	// Unsend the message.
	cache.ingest(&table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg-unsent",
			SenderId:    100,
			Text:        "",
			TimestampMs: 2000,
			IsUnsent:    true,
		}},
	})

	// The message should be marked unsent, not contain the link.
	msgs := cache.messages(42)
	for _, m := range msgs {
		if m.ID == "msg-unsent" {
			if !m.Unsent {
				t.Fatal("message should be marked unsent")
			}
			if strings.Contains(m.Text, "https://example.com/unsent") {
				t.Fatalf("unsent message still has link: %q", m.Text)
			}
			return
		}
	}
	// Message might be removed entirely - that's also fine.
}

// A4: After unsend (tombstone via history ingest), a re-ingest of the
// original table must NOT resurrect the message.
func TestReviewA4_UnsendNoResurrect(t *testing.T) {
	cache := xmaTestCache(t)
	tbl := xmaTestTable(42, "msg-no-resurrect", "text", "Title", "https://example.com/x")
	cache.ingest(tbl)

	// Unsend via history ingest (creates a tombstone, not a removal).
	cache.ingestHistoryPage(&table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey:   42,
			MessageId:   "msg-no-resurrect",
			SenderId:    100,
			Text:        "",
			TimestampMs: 2000,
			IsUnsent:    true,
		}},
	}, 42)

	// Verify the message is a tombstone.
	msgs := cache.messages(42)
	found := false
	for _, m := range msgs {
		if m.ID == "msg-no-resurrect" {
			found = true
			if !m.Unsent {
				t.Fatal("message should be marked unsent after history ingest unsend")
			}
		}
	}
	if !found {
		t.Fatal("tombstone message not found after unsend")
	}

	// Re-ingest the original table via history ingest.
	cache.ingestHistoryPage(tbl, 42)

	// The tombstone must still be there, still unsent.
	msgs = cache.messages(42)
	for _, m := range msgs {
		if m.ID == "msg-no-resurrect" {
			if !m.Unsent {
				t.Fatal("message was resurrected after unsend!")
			}
			return
		}
	}
	t.Fatal("tombstone disappeared after re-ingest")
}

// xmaStoreCache returns a cache backed by a real SQLite store plus a regular
// one-to-one thread 42, so persistence across close/reopen can be exercised.
func xmaStoreCache(t *testing.T, userID int64) *messageCache {
	t.Helper()
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: 42, ThreadType: table.ONE_TO_ONE, FolderName: "inbox",
	}}})
	return cache
}

func ingestMessageText(cache *messageCache, messageID, text string) {
	cache.ingest(&table.LSTable{LSUpsertMessage: []*table.LSUpsertMessage{{
		ThreadKey: 42, MessageId: messageID, SenderId: 100, Text: text, TimestampMs: 1000,
	}}})
}

func editMessageText(cache *messageCache, messageID, text string) {
	cache.ingest(&table.LSTable{LSEditMessage: []*table.LSEditMessage{{
		MessageID: messageID, Text: text,
	}}})
}

// Shortened multiline edits on a normal (non-XMA) message must stick, both
// immediately and after the SQLite cache is closed and reopened.
func TestReviewFix_ShortenedMultilineEditSurvivesReload(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1201)
	cache := xmaStoreCache(t, userID)

	ingestMessageText(cache, "msg-multiline", "line 1\nline 2\nline 3")
	if got := getMessageText(t, cache, 42, "msg-multiline"); got != "line 1\nline 2\nline 3" {
		t.Fatalf("initial text = %q", got)
	}

	editMessageText(cache, "msg-multiline", "line 1")
	if got := getMessageText(t, cache, 42, "msg-multiline"); got != "line 1" {
		t.Fatalf("edited text = %q, want %q (shortened edit reverted)", got, "line 1")
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	if got := getMessageText(t, cache, 42, "msg-multiline"); got != "line 1" {
		t.Fatalf("text after reload = %q, want %q", got, "line 1")
	}
}

// A shortened multiline row update on a normal message must also stick.
func TestReviewFix_ShortenedMultilineUpsert(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1202)
	cache := xmaStoreCache(t, userID)

	ingestMessageText(cache, "msg-upsert", "line 1\nline 2")
	ingestMessageText(cache, "msg-upsert", "line 1")
	if got := getMessageText(t, cache, 42, "msg-upsert"); got != "line 1" {
		t.Fatalf("text = %q, want %q", got, "line 1")
	}
}

// A regular link preview must survive a reload and a raw-text-only re-ingest.
func TestReviewFix_LinkPreviewSurvivesReload(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1203)
	cache := xmaStoreCache(t, userID)

	cache.ingest(xmaTestTable(42, "msg-link", "check this", "Example Title", "https://example.com/article"))
	want := "check this\nhttps://example.com/article\nExample Title"
	if got := getMessageText(t, cache, 42, "msg-link"); got != want {
		t.Fatalf("initial text = %q, want %q", got, want)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	if got := getMessageText(t, cache, 42, "msg-link"); got != want {
		t.Fatalf("text after reload = %q, want %q", got, want)
	}
	var url, title string
	if err := cache.store.db.QueryRow("SELECT url, title FROM message_xma WHERE thread_id = 42 AND message_id = 'msg-link'").
		Scan(&url, &title); err != nil {
		t.Fatalf("message link was not persisted: %v", err)
	}
	if url != "https://example.com/article" || title != "Example Title" {
		t.Fatalf("persisted link = %q/%q", url, title)
	}

	ingestMessageText(cache, "msg-link", "check this")
	if got := getMessageText(t, cache, 42, "msg-link"); got != want {
		t.Fatalf("text after raw re-ingest = %q, want %q (link lost)", got, want)
	}
}

// A link-only regular message keeps its derived text across reloads, raw
// re-ingests, and later edits.
func TestReviewFix_LinkOnlyPreviewSurvivesReload(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1204)
	cache := xmaStoreCache(t, userID)

	cache.ingest(xmaTestTable(42, "msg-link-only", "", "Link Title", "https://example.com/link"))
	want := "https://example.com/link\nLink Title"
	if got := getMessageText(t, cache, 42, "msg-link-only"); got != want {
		t.Fatalf("initial text = %q, want %q", got, want)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	if got := getMessageText(t, cache, 42, "msg-link-only"); got != want {
		t.Fatalf("text after reload = %q, want %q", got, want)
	}

	ingestMessageText(cache, "msg-link-only", "")
	if got := getMessageText(t, cache, 42, "msg-link-only"); got != want {
		t.Fatalf("text after empty re-ingest = %q, want %q", got, want)
	}

	editMessageText(cache, "msg-link-only", "added note")
	wantEdited := "added note\nhttps://example.com/link\nLink Title"
	if got := getMessageText(t, cache, 42, "msg-link-only"); got != wantEdited {
		t.Fatalf("text after edit = %q, want %q", got, wantEdited)
	}
}

// A shortened multiline edit on an XMA message keeps the link lines even
// after the cache was reloaded.
func TestReviewFix_ShortenedMultilineEditOnLinkSurvivesReload(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1205)
	cache := xmaStoreCache(t, userID)

	cache.ingest(xmaTestTable(42, "msg-xma-edit", "line 1\nline 2", "Edit Title", "https://example.com/edit"))
	want := "line 1\nline 2\nhttps://example.com/edit\nEdit Title"
	if got := getMessageText(t, cache, 42, "msg-xma-edit"); got != want {
		t.Fatalf("initial text = %q, want %q", got, want)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	editMessageText(cache, "msg-xma-edit", "line 1")
	wantEdited := "line 1\nhttps://example.com/edit\nEdit Title"
	if got := getMessageText(t, cache, 42, "msg-xma-edit"); got != wantEdited {
		t.Fatalf("text after reload + edit = %q, want %q", got, wantEdited)
	}
}

// A title-only link preview (no URL) enriches the text and survives a reload.
func TestReviewFix_TitleOnlyPreviewSurvivesReload(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1206)
	cache := xmaStoreCache(t, userID)

	cache.ingest(&table.LSTable{
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 42, MessageId: "msg-title-only", SenderId: 100,
			Text: "check https://example.com", TimestampMs: 1000,
		}},
		LSInsertXmaAttachment: []*table.LSInsertXmaAttachment{{
			ThreadKey: 42, MessageId: "msg-title-only", AttachmentFbid: "att-title-only", TitleText: "Title",
		}},
	})
	want := "check https://example.com\nTitle"
	if got := getMessageText(t, cache, 42, "msg-title-only"); got != want {
		t.Fatalf("initial text = %q, want %q", got, want)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	ingestMessageText(cache, "msg-title-only", "check https://example.com")
	if got := getMessageText(t, cache, 42, "msg-title-only"); got != want {
		t.Fatalf("text after reload + re-ingest = %q, want %q", got, want)
	}
}

// An encrypted link preview keeps its derived text across a reload and a
// re-dispatch of the same event.
func TestReviewFix_EncryptedLinkPreviewSurvivesReload(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1207)
	cache := xmaStoreCache(t, userID)

	const preview = "look at this\nhttps://example.com/enc\nEnc Title"
	cache.putEncryptedMessage(43, 2, "enc-link", preview, 10)
	if got := getMessageText(t, cache, 43, "enc-link"); got != preview {
		t.Fatalf("initial text = %q, want %q", got, preview)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	if got := getMessageText(t, cache, 43, "enc-link"); got != preview {
		t.Fatalf("text after reload = %q, want %q", got, preview)
	}

	cache.putEncryptedMessage(43, 2, "enc-link", preview, 10)
	if got := getMessageText(t, cache, 43, "enc-link"); got != preview {
		t.Fatalf("text after re-dispatch = %q, want %q", got, preview)
	}
}

// oldestStoredTimestamp must not hold the read lock while calling into
// oldestMessage, which takes it again: a queued writer would deadlock both.
func TestReviewFix_OldestStoredTimestampDoesNotDeadlock(t *testing.T) {
	cache := xmaTestCache(t)
	cache.ingest(xmaTestTable(42, "msg-oldest", "hello", "Title", "https://example.com/oldest"))

	done := make(chan struct{})
	go func() {
		defer close(done)
		for i := 0; i < 500; i++ {
			if got := cache.oldestStoredTimestamp(42); got != 1000 {
				t.Errorf("oldest timestamp = %d, want 1000", got)
				return
			}
		}
	}()
	writer := make(chan struct{})
	go func() {
		defer close(writer)
		for i := 0; i < 500; i++ {
			cache.setSelfID(int64(999 + i))
		}
	}()
	for _, ch := range []chan struct{}{done, writer} {
		select {
		case <-ch:
		case <-time.After(10 * time.Second):
			t.Fatal("oldestStoredTimestamp deadlocked against a concurrent writer")
		}
	}
}
