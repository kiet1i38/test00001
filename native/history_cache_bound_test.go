package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

func TestHistoryCacheSupplementalsAcrossPages(t *testing.T) {
	cache := newMessageCache()
	cache.setSelfID(1)
	cache.ingest(routerTestThread(2, table.ONE_TO_ONE))
	cache.markHistoryThread(2)
	first := historyRegularPage(2, 900, "m90", true,
		&table.LSInsertMessage{ThreadKey: 2, MessageId: "m90", SenderId: 2, Text: "first", TimestampMs: 900},
	)
	first.LSUpsertReaction = []*table.LSUpsertReaction{{
		ThreadKey: 2, MessageId: "future-reaction", ActorId: 2, Reaction: "👍", TimestampMs: 950,
	}}
	first.LSUpsertMessage = []*table.LSUpsertMessage{{
		ThreadKey: 2, MessageId: "future-unsent", SenderId: 2, IsUnsent: true, TimestampMs: 950,
	}}
	cache.ingestHistoryPage(first, 2)
	cache.mu.RLock()
	earlyUnsent := cache.messagesByThread[2]["future-unsent"]
	cache.mu.RUnlock()
	if earlyUnsent == nil || !earlyUnsent.unsent {
		t.Fatalf("unsend was not a tombstone after the first page: %#v", earlyUnsent)
	}
	second := historyRegularPage(2, 800, "future-reaction", false,
		&table.LSInsertMessage{ThreadKey: 2, MessageId: "future-reaction", SenderId: 2, Text: "target", TimestampMs: 800},
		&table.LSInsertMessage{ThreadKey: 2, MessageId: "future-unsent", SenderId: 2, Text: "original", TimestampMs: 800},
	)
	cache.ingestHistoryPage(second, 2)

	cache.mu.RLock()
	reactionTarget := cache.messagesByThread[2]["future-reaction"]
	unsentTarget := cache.messagesByThread[2]["future-unsent"]
	cache.mu.RUnlock()
	if reactionTarget == nil || reactionTarget.reactions[2].emoji != "👍" {
		t.Fatalf("reaction from an earlier page was not applied: %#v", reactionTarget)
	}
	if unsentTarget == nil || !unsentTarget.unsent || unsentTarget.text != "" {
		t.Fatalf("unsend from an earlier page did not remain a tombstone: %#v", unsentTarget)
	}
}

func TestHistoryAttachmentBoundsProtectScrolledThread(t *testing.T) {
	ec := &encryptedClient{}
	ec.SetHistoryThread(99, true)
	for i := 0; i < maxEncryptedAttachments+20; i++ {
		ec.storeEncryptedAttachment(99, fmt.Sprintf("history-%d", i), &mediaRef{Name: "history"})
	}
	for i := 0; i <= maxEncryptedAttachments; i++ {
		ec.storeEncryptedAttachment(100, fmt.Sprintf("normal-%d", i), &mediaRef{Name: "normal"})
	}
	if !ec.HasAttachment(99, "history-0") || !ec.HasAttachment(99, fmt.Sprintf("history-%d", maxEncryptedAttachments+19)) {
		t.Fatal("normal attachment traffic evicted a scrolled-back thread's refs")
	}
	if ec.HasAttachment(100, "normal-0") || !ec.HasAttachment(100, fmt.Sprintf("normal-%d", maxEncryptedAttachments)) {
		t.Fatal("normal encrypted attachment bound changed")
	}

	cache := newMessageCache()
	cache.ingest(routerTestThread(7, table.GROUP_THREAD))
	cache.ingest(routerTestThread(8, table.GROUP_THREAD))
	cache.markHistoryThread(7)
	historyAttachments := make([]regularAttachment, maxCachedAttachments+44)
	for i := range historyAttachments {
		historyAttachments[i] = regularAttachment{ThreadID: 7, MessageID: "media", id: fmt.Sprintf("history-att-%d", i)}
	}
	normalAttachments := make([]regularAttachment, maxCachedAttachments+1)
	for i := range normalAttachments {
		normalAttachments[i] = regularAttachment{ThreadID: 8, MessageID: "media", id: fmt.Sprintf("normal-att-%d", i)}
	}
	cache.mu.Lock()
	cache.putMessageLocked(7, "media", "", 2, "", 1, 1, 0, false, false, false, true)
	cache.setRegularAttachmentsLocked(7, "media", historyAttachments)
	cache.putMessageLocked(8, "media", "", 2, "", 1, 1, 0, false, false, false, true)
	cache.setRegularAttachmentsLocked(8, "media", normalAttachments)
	cache.mu.Unlock()
	if _, ok := cache.regularAttachment(7, "history-att-0"); !ok {
		t.Fatal("oldest history attachment was evicted")
	}
	if _, ok := cache.regularAttachment(7, fmt.Sprintf("history-att-%d", maxCachedAttachments+43)); !ok {
		t.Fatal("newest history attachment was evicted")
	}
	if _, ok := cache.regularAttachment(8, "normal-att-0"); ok {
		t.Fatal("normal regular attachment bound changed")
	}
}

func cacheStoreTotalChanges(t *testing.T, cache *messageCache) int64 {
	t.Helper()
	var total int64
	if err := cache.store.db.QueryRow("SELECT total_changes()").Scan(&total); err != nil {
		t.Fatal(err)
	}
	return total
}

func TestHistoryCacheFlushDoesNotRewriteForMemoryOnlyMessage(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1080)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(routerTestThread(7, table.GROUP_THREAD))
	cache.markHistoryThread(7)
	tbl := &table.LSTable{}
	for i := 0; i < 1500; i++ {
		tbl.LSInsertMessage = append(tbl.LSInsertMessage, &table.LSInsertMessage{
			ThreadKey: 7, MessageId: fmt.Sprintf("m-%d", i), SenderId: 2,
			Text: fmt.Sprintf("message-%d", i), TimestampMs: int64(1000 + i), PrimarySortKey: int64(1000 + i),
		})
	}
	cache.ingestHistoryPage(tbl, 7)
	if got := len(cache.messages(7)); got != 1500 {
		t.Fatalf("memory messages = %d, want 1500", got)
	}
	snapshot := cache.snapshot()
	if got := len(snapshot.messages); got != maxStoredHistoryMessages {
		t.Fatalf("persisted messages = %d, want %d", got, maxStoredHistoryMessages)
	}
	if _, ok := snapshot.messages[messageRef{threadID: 7, id: "m-0"}]; ok {
		t.Fatal("memory-only old message was persisted")
	}
	if _, ok := snapshot.messages[messageRef{threadID: 7, id: "m-500"}]; !ok {
		t.Fatal("newest 1000 window has the wrong start")
	}

	before := cacheStoreTotalChanges(t, cache)
	cache.ingestHistoryPage(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
		ThreadKey: 7, MessageId: "older-memory-only", SenderId: 2, Text: "older", TimestampMs: 1, PrimarySortKey: 1,
	}}}, 7)
	delta := cacheStoreTotalChanges(t, cache) - before
	if delta > 1 {
		t.Fatalf("memory-only message caused %d database changes, want at most metadata update", delta)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	messages := cache.messages(7)
	if len(messages) != maxStoredHistoryMessages {
		t.Fatalf("reopened message count = %d, want %d", len(messages), maxStoredHistoryMessages)
	}
	if messages[0].ID != "m-500" || messages[len(messages)-1].ID != "m-1499" {
		t.Fatalf("unexpected reopened boundaries: first=%q last=%q", messages[0].ID, messages[len(messages)-1].ID)
	}
}

func TestMessagesOpReturnsFiveThousandWithinResponseLimit(t *testing.T) {
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache.setSelfID(1)
	a.cache.ingest(routerTestThread(7, table.GROUP_THREAD))
	a.cache.markHistoryThread(7)
	tbl := &table.LSTable{}
	for i := 0; i < maxHistoryCachedMessages+5; i++ {
		tbl.LSInsertMessage = append(tbl.LSInsertMessage, &table.LSInsertMessage{
			ThreadKey: 7, MessageId: fmt.Sprintf("m-%d", i), SenderId: 2,
			Text: fmt.Sprintf("message-%d", i), TimestampMs: int64(i + 1), PrimarySortKey: int64(i + 1),
		})
	}
	a.cache.ingestHistoryPage(tbl, 7)
	if got := len(a.cache.messages(7)); got != maxHistoryCachedMessages {
		t.Fatalf("memory bound = %d, want %d", got, maxHistoryCachedMessages)
	}
	if got := len(a.cache.snapshot().messages); got != maxStoredHistoryMessages {
		t.Fatalf("snapshot bound = %d, want %d", got, maxStoredHistoryMessages)
	}
	a.started = true
	a.lightspeed = &routerTestLightspeed{}
	a.claimHistoryOpen(7)
	var output bytes.Buffer
	if err := serve(context.Background(), a, strings.NewReader("{\"op\":\"messages\",\"id\":\"7\"}\n"), &output); err != nil {
		t.Fatal(err)
	}
	line := bytes.TrimSuffix(output.Bytes(), []byte{'\n'})
	if len(line) > maxResponseBytes {
		t.Fatalf("response size = %d, limit %d", len(line), maxResponseBytes)
	}
	var resp response
	if err := json.Unmarshal(line, &resp); err != nil {
		t.Fatal(err)
	}
	if resp.Error != "" || resp.Messages == nil {
		t.Fatalf("unexpected messages response: %#v", resp)
	}
	if len(*resp.Messages) != maxHistoryCachedMessages {
		t.Fatalf("response message count = %d, want %d", len(*resp.Messages), maxHistoryCachedMessages)
	}
	messages := *resp.Messages
	if messages[0].ID != "m-5" || messages[len(messages)-1].ID != fmt.Sprintf("m-%d", maxHistoryCachedMessages+4) {
		t.Fatalf("unexpected response boundaries: first=%q last=%q", messages[0].ID, messages[len(messages)-1].ID)
	}
}

func TestHistoryAndRestoreUseLongTimeout(t *testing.T) {
	for _, op := range []string{"history", "restore"} {
		if timeoutForOp(op) != historyTimeout {
			t.Fatalf("%s timeout = %v, want %v", op, timeoutForOp(op), historyTimeout)
		}
	}
}
