package main

import (
	"bytes"
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"sync"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"google.golang.org/protobuf/proto"
)

func cacheStoreTempConfig(t *testing.T) string {
	t.Helper()
	configDir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", configDir)
	return configDir
}

func newCacheStoreTestCache(t *testing.T, userID int64) *messageCache {
	t.Helper()
	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store == nil {
		t.Fatal("cache store did not open")
	}
	t.Cleanup(cache.closeStore)
	return cache
}

func restartCacheStoreTestCache(t *testing.T, cache *messageCache, userID int64) *messageCache {
	t.Helper()
	cache.closeStore()
	return newCacheStoreTestCache(t, userID)
}

func cacheStoreTestMediaRef() *mediaRef {
	return &mediaRef{
		Name:  "report.pdf",
		Image: false,
		integral: &waMediaTransport.WAMediaTransport_Integral{
			FileSHA256:        []byte("file-sha"),
			MediaKey:          []byte("media-key"),
			FileEncSHA256:     []byte("encrypted-sha"),
			DirectPath:        proto.String("/generic/media"),
			MediaKeyTimestamp: proto.Int64(1234),
		},
		mediaType:      whatsmeow.MediaDocument,
		advertisedSize: 1024,
	}
}

func TestCacheStoreRoundTripEveryPersistedType(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(1001)
	cache := newCacheStoreTestCache(t, userID)
	const cdnURL = "https://scontent.xx.fbcdn.net/generic-attachment"
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			{Id: 2, Name: "Regular Contact"},
			{Id: 202, Name: "Encrypted Contact"},
		},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
			ThreadKey: 2, ThreadName: "Regular thread", Snippet: "snippet", SnippetSenderContactId: 2,
			FolderName: "inbox", ThreadType: table.ONE_TO_ONE, LastActivityTimestampMs: 20,
		}},
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
			ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_GROUP,
			IsGroupThread: true, LastActivityTimestampMS: 40,
		}},
		LSAddParticipantIdToGroupThread: []*table.LSAddParticipantIdToGroupThread{
			{ThreadKey: 55, ContactId: 202, Nickname: "First nickname"},
			{ThreadKey: 55, ContactId: 203, Nickname: "Second nickname"},
		},
		LSInsertMessage: []*table.LSInsertMessage{
			{
				ThreadKey: 2, MessageId: "regular-message", OfflineThreadingId: "regular-offline",
				SenderId: 2, Text: "regular text", TimestampMs: 10, PrimarySortKey: 11, SecondarySortKey: 12,
			},
			{ThreadKey: 2, MessageId: "media-message", SenderId: 2, TimestampMs: 15, PrimarySortKey: 15},
		},
		LSInsertBlobAttachment: []*table.LSInsertBlobAttachment{
			{
				ThreadKey: 2, MessageId: "regular-message", AttachmentFbid: "regular-attachment",
				Filename: "generic.txt", AttachmentType: table.AttachmentTypeFile, PlayableUrl: cdnURL,
			},
			{
				ThreadKey: 2, MessageId: "media-message", AttachmentFbid: "media-attachment",
				Filename: "generic.bin", AttachmentType: table.AttachmentTypeFile, PlayableUrl: cdnURL,
			},
		},
	})
	cache.addOutgoing(2, "local-id", "local-offline", "local text", 30, true)
	cache.putEncryptedMessage(99, 202, "encrypted-message", "Shared a file: report.pdf", 40, cacheStoreTestMediaRef())
	before := cache.snapshot()
	cache.closeStore()

	restored := newCacheStoreTestCache(t, userID)
	after := restored.snapshot()
	if !reflect.DeepEqual(before, after) {
		t.Fatalf("snapshot round trip mismatch\nbefore: %#v\nafter: %#v", before, after)
	}
	if _, ok := restored.regularAttachment(2, "regular-attachment"); ok {
		t.Fatal("regular attachment URL data was restored")
	}
	messages := restored.messages(2)
	foundPlaceholder := false
	for _, msg := range messages {
		if msg.Text == "Shared an attachment" {
			foundPlaceholder = true
		}
	}
	if !foundPlaceholder {
		t.Fatalf("restored regular attachment message did not render sensibly: %#v", messages)
	}
	for _, path := range []string{
		cacheStorePath(configDir, userID),
		cacheStorePath(configDir, userID) + "-wal",
	} {
		data, err := os.ReadFile(path)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		if bytes.Contains(data, []byte(cdnURL)) {
			t.Fatal("regular CDN URL was persisted")
		}
	}
}

func TestCacheStoreRestartKeepsMessagesAndLinkOpenedThread(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1002)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{{Id: 99, Name: "Linked Contact"}},
		LSCreateOpenToE2EEThreadLink: []*table.LSCreateOpenToE2EEThreadLink{{
			OpenThreadID: 55, ArmadilloThreadID: 99, TimestampMS: 10,
		}},
	})
	cache.putEncryptedMessage(99, 99, "linked-message", "linked text", 20)
	cache = restartCacheStoreTestCache(t, cache, userID)
	if thread, ok := cache.thread(99); !ok || !thread.encrypted || thread.lightspeedID != 55 {
		t.Fatalf("link-opened thread was not restored: %#v, %t", thread, ok)
	}
	if messages := cache.messages(99); len(messages) != 1 || messages[0].Text != "linked text" {
		t.Fatalf("linked messages were not restored: %#v", messages)
	}
}

func TestCacheStoreReingestDoesNotDuplicateAndServerWins(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1003)
	cache := newCacheStoreTestCache(t, userID)
	initial := &table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{ThreadKey: 2, ThreadType: table.ONE_TO_ONE}},
		LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "same-id", SenderId: 2, Text: "old", TimestampMs: 10, PrimarySortKey: 10,
		}},
	}
	cache.ingest(initial)
	cache = restartCacheStoreTestCache(t, cache, userID)
	cache.mu.RLock()
	sequence := cache.messagesByThread[2]["same-id"].sequence
	cache.mu.RUnlock()
	cache.ingest(initial)
	cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
		ThreadKey: 2, MessageId: "same-id", SenderId: 2, Text: "fresh", TimestampMs: 20, PrimarySortKey: 20,
	}}})
	messages := cache.messages(2)
	if len(messages) != 1 || messages[0].Text != "fresh" {
		t.Fatalf("re-ingest duplicated messages or retained stale state: %#v", messages)
	}
	cache.mu.RLock()
	gotSequence := cache.messagesByThread[2]["same-id"].sequence
	cache.mu.RUnlock()
	if gotSequence != sequence {
		t.Fatalf("message sequence changed from %d to %d", sequence, gotSequence)
	}
	cache = restartCacheStoreTestCache(t, cache, userID)
	if messages := cache.messages(2); len(messages) != 1 || messages[0].Text != "fresh" {
		t.Fatalf("unexpected messages after second restart: %#v", messages)
	}
}

func TestCacheStorePersistsMessageAndThreadMutations(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1004)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{
			{ThreadKey: 2, ThreadType: table.ONE_TO_ONE},
			{ThreadKey: 3, ThreadType: table.GROUP_THREAD},
		},
		LSInsertMessage: []*table.LSInsertMessage{
			{ThreadKey: 2, MessageId: "edit", SenderId: 2, Text: "before", TimestampMs: 1},
			{ThreadKey: 2, MessageId: "unsend", SenderId: 2, Text: "unsend", TimestampMs: 2},
			{ThreadKey: 2, MessageId: "delete", SenderId: 2, Text: "delete", TimestampMs: 3},
			{ThreadKey: 3, MessageId: "thread-delete", SenderId: 2, Text: "delete thread", TimestampMs: 4},
		},
	})
	cache.addOutgoing(2, "optimistic", "offline", "outgoing", 5, true)
	cache.putEncryptedMessage(55, 2, "migrate", "migrated text", 6)
	cache.ingest(&table.LSTable{
		LSEditMessage:   []*table.LSEditMessage{{MessageID: "edit", Text: "after"}},
		LSUpsertMessage: []*table.LSUpsertMessage{{ThreadKey: 2, MessageId: "unsend", IsUnsent: true}},
		LSDeleteMessage: []*table.LSDeleteMessage{
			{ThreadKey: 2, MessageId: "delete"},
		},
		LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{OfflineThreadingId: "offline", MessageId: "confirmed"}},
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
			ThreadKey: 55, ThreadJID: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		}},
		LSDeleteThread: []*table.LSDeleteThread{{ThreadKey: 3}},
	})
	cache = restartCacheStoreTestCache(t, cache, userID)
	messages := cache.messages(2)
	if len(messages) != 2 || messages[0].Text != "after" || messages[1].Text != "outgoing" {
		t.Fatalf("unexpected mutated messages: %#v", messages)
	}
	cache.mu.RLock()
	_, optimisticRemaining := cache.messagesByThread[2]["optimistic"]
	confirmed := cache.messagesByThread[2]["confirmed"]
	cache.mu.RUnlock()
	if optimisticRemaining || confirmed == nil || confirmed.local || confirmed.offlineID != "offline" {
		t.Fatalf("optimistic replacement was not persisted: %#v", confirmed)
	}
	if _, ok := cache.thread(55); ok {
		t.Fatal("old thread ID survived migration")
	}
	if messages := cache.messages(99); len(messages) != 1 || messages[0].Text != "migrated text" {
		t.Fatalf("thread migration was not persisted: %#v", messages)
	}
	if _, ok := cache.thread(3); ok {
		t.Fatal("thread deletion was not persisted")
	}

	cache.ingest(&table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{{
		OfflineThreadingId: "offline", MessageId: "confirmed-after-restart",
	}}})
	cache = restartCacheStoreTestCache(t, cache, userID)
	cache.mu.RLock()
	_, oldRemaining := cache.messagesByThread[2]["confirmed"]
	replacement := cache.messagesByThread[2]["confirmed-after-restart"]
	cache.mu.RUnlock()
	if oldRemaining || replacement == nil {
		t.Fatal("restored offline ID could not be used for a later optimistic replacement")
	}
	cache.ingest(&table.LSTable{LSDeleteThread: []*table.LSDeleteThread{{ThreadKey: 99}}})
	cache = restartCacheStoreTestCache(t, cache, userID)
	if _, ok := cache.thread(99); ok {
		t.Fatal("encrypted thread deletion was not persisted")
	}
	cache.mu.RLock()
	_, aliasRemaining := cache.threadAliases[55]
	_, hybridRemaining := cache.hybridThreadAliases[55]
	cache.mu.RUnlock()
	if aliasRemaining || hybridRemaining {
		t.Fatal("encrypted thread deletion left a persisted alias")
	}
}

func TestCacheStorePrunesBounds(t *testing.T) {
	t.Run("messages", func(t *testing.T) {
		cacheStoreTempConfig(t)
		cache := newCacheStoreTestCache(t, 1010)
		tbl := &table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{ThreadKey: 7, ThreadType: table.GROUP_THREAD}}}
		for i := 0; i < maxCachedMessages+5; i++ {
			tbl.LSInsertMessage = append(tbl.LSInsertMessage, &table.LSInsertMessage{
				ThreadKey: 7, MessageId: fmt.Sprintf("m-%d", i), SenderId: 2,
				Text: fmt.Sprintf("message-%d", i), TimestampMs: int64(i + 1), PrimarySortKey: int64(i + 1),
			})
		}
		cache.ingest(tbl)
		cache = restartCacheStoreTestCache(t, cache, 1010)
		if got := len(cache.snapshot().messages); got != maxCachedMessages {
			t.Fatalf("persisted messages = %d, want %d", got, maxCachedMessages)
		}
		if messages := cache.messages(7); len(messages) != maxCachedMessages || messages[0].Text != "message-5" {
			t.Fatalf("unexpected message bounds after restart: len=%d first=%#v", len(messages), messages[0])
		}
	})
	t.Run("threads", func(t *testing.T) {
		cacheStoreTempConfig(t)
		cache := newCacheStoreTestCache(t, 1011)
		tbl := &table.LSTable{}
		for i := 0; i < maxCachedConversations+2; i++ {
			tbl.LSDeleteThenInsertThread = append(tbl.LSDeleteThenInsertThread, &table.LSDeleteThenInsertThread{
				ThreadKey: int64(i + 1), ThreadType: table.GROUP_THREAD, LastActivityTimestampMs: int64(i + 1),
			})
		}
		cache.ingest(tbl)
		cache = restartCacheStoreTestCache(t, cache, 1011)
		if got := len(cache.snapshot().threads); got != maxCachedConversations {
			t.Fatalf("persisted threads = %d, want %d", got, maxCachedConversations)
		}
	})
	t.Run("nicknames", func(t *testing.T) {
		cacheStoreTempConfig(t)
		cache := newCacheStoreTestCache(t, 1012)
		tbl := &table.LSTable{}
		for i := 0; i < maxCachedParticipantNicknames+2; i++ {
			tbl.LSAddParticipantIdToGroupThread = append(tbl.LSAddParticipantIdToGroupThread, &table.LSAddParticipantIdToGroupThread{
				ThreadKey: 7, ContactId: int64(1000 + i), Nickname: fmt.Sprintf("nickname-%d", i),
			})
		}
		cache.ingest(tbl)
		cache = restartCacheStoreTestCache(t, cache, 1012)
		snapshot := cache.snapshot()
		if len(snapshot.nicknames) != maxCachedParticipantNicknames {
			t.Fatalf("persisted nicknames = %d, want %d", len(snapshot.nicknames), maxCachedParticipantNicknames)
		}
	})
	t.Run("encrypted attachments", func(t *testing.T) {
		cacheStoreTempConfig(t)
		cache := newCacheStoreTestCache(t, 1013)
		for i := 0; i <= maxEncryptedAttachments; i++ {
			id := fmt.Sprintf("m-%d", i)
			cache.putEncryptedMessage(99, 2, id, "media "+id, int64(i+1), cacheStoreTestMediaRef())
		}
		cache = restartCacheStoreTestCache(t, cache, 1013)
		snapshot := cache.snapshot()
		if len(snapshot.attachments) != maxEncryptedAttachments {
			t.Fatalf("persisted attachments = %d, want %d", len(snapshot.attachments), maxEncryptedAttachments)
		}
		ec := &encryptedClient{}
		cache.restoreEncryptedAttachments(ec)
		if ec.HasAttachment(99, "m-0") || !ec.HasAttachment(99, "m-1") {
			t.Fatal("encrypted attachment bound was not preserved after restore")
		}
	})
}

func TestCacheStorePermissions(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(1020)
	cache := newCacheStoreTestCache(t, userID)
	cache.putEncryptedMessage(99, 2, "message", "text", 1)
	dbPath := cacheStorePath(configDir, userID)
	for _, path := range []string{dbPath, dbPath + "-wal", dbPath + "-shm"} {
		info, err := os.Stat(path)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		if !isPrivate(path, info, 0o600) {
			t.Fatalf("cache file mode = %o, want 600", info.Mode().Perm())
		}
	}
	for _, path := range []string{
		filepath.Join(configDir, "m-tui"),
		filepath.Join(configDir, "m-tui", "encrypted"),
		filepath.Dir(dbPath),
	} {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if !isPrivate(path, info, 0o700) {
			t.Fatalf("cache directory mode = %o, want 700", info.Mode().Perm())
		}
	}
}

func TestCacheStoreRefusesSymlinks(t *testing.T) {
	for _, suffix := range []string{"", "-wal", "-shm"} {
		t.Run(suffix, func(t *testing.T) {
			configDir := cacheStoreTempConfig(t)
			const userID = int64(1021)
			dbPath := cacheStorePath(configDir, userID)
			if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
				t.Fatal(err)
			}
			target := filepath.Join(t.TempDir(), "target")
			content := []byte("do not change")
			if err := os.WriteFile(target, content, 0o600); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(target, dbPath+suffix); err != nil {
				if symlinkPrivilegeMissing(err) {
					t.Skip("Windows symlink privilege unavailable")
				}
				t.Fatal(err)
			}
			cache := newMessageCache()
			cache.reset(userID)
			cache.openStore(userID)
			if cache.store != nil {
				cache.closeStore()
				t.Fatal("symlinked cache file was accepted")
			}
			got, err := os.ReadFile(target)
			if err != nil || !bytes.Equal(got, content) {
				t.Fatalf("symlink target changed: %q, %v", got, err)
			}
		})
	}
}

func TestCacheStoreCorruptDBFallsBackWithoutTouchingFile(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(1022)
	dbPath := cacheStorePath(configDir, userID)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
		t.Fatal(err)
	}
	content := []byte("not a sqlite database")
	if err := os.WriteFile(dbPath, content, 0o640); err != nil {
		t.Fatal(err)
	}
	oldTime := time.Unix(123456789, 0)
	if err := os.Chtimes(dbPath, oldTime, oldTime); err != nil {
		t.Fatal(err)
	}
	before, err := os.Stat(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store != nil {
		cache.closeStore()
		t.Fatal("corrupt cache store was accepted")
	}
	cache.ingest(routerTestThread(2, table.ONE_TO_ONE))
	cache.putEncryptedMessage(99, 2, "memory-only", "still running", 1)
	if messages := cache.messages(99); len(messages) != 1 {
		t.Fatalf("in-memory fallback is not usable: %#v", messages)
	}
	cache.closeStore()
	after, err := os.Stat(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, content) || after.Mode().Perm() != before.Mode().Perm() || !after.ModTime().Equal(before.ModTime()) {
		t.Fatalf("corrupt file changed: content=%q mode=%o modtime=%v", got, after.Mode().Perm(), after.ModTime())
	}
}

func TestCacheStoreInvalidSchemaFallsBackWithoutTouchingFile(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(1023)
	dbPath := cacheStorePath(configDir, userID)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
		t.Fatal(err)
	}
	db, err := sql.Open("sqlite3", encryptedSQLiteDSN(dbPath))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("PRAGMA user_version = 1; CREATE TABLE unrelated (id INTEGER)"); err != nil {
		db.Close()
		t.Fatal(err)
	}
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}
	if err = os.Chmod(dbPath, 0o640); err != nil {
		t.Fatal(err)
	}
	oldTime := time.Unix(123456789, 0)
	if err = os.Chtimes(dbPath, oldTime, oldTime); err != nil {
		t.Fatal(err)
	}
	before, err := os.Stat(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	content, err := os.ReadFile(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store != nil {
		cache.closeStore()
		t.Fatal("invalid cache schema was accepted")
	}
	cache.closeStore()
	after, err := os.Stat(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, content) || after.Mode().Perm() != before.Mode().Perm() || !after.ModTime().Equal(before.ModTime()) {
		t.Fatalf("invalid schema file changed: mode=%o modtime=%v", after.Mode().Perm(), after.ModTime())
	}
}

func TestCacheStoreAccountSeparation(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	first := newCacheStoreTestCache(t, 1030)
	first.putEncryptedMessage(101, 2, "first-message", "first account", 1)
	first.closeStore()
	second := newCacheStoreTestCache(t, 2030)
	if conversations := second.conversations(); len(conversations) != 0 {
		t.Fatalf("second account saw first account rows: %#v", conversations)
	}
	second.putEncryptedMessage(202, 2, "second-message", "second account", 1)
	second.closeStore()
	first = newCacheStoreTestCache(t, 1030)
	if messages := first.messages(101); len(messages) != 1 || messages[0].Text != "first account" {
		t.Fatalf("first account rows changed: %#v", messages)
	}
	if messages := first.messages(202); len(messages) != 0 {
		t.Fatalf("first account saw second account rows: %#v", messages)
	}
	if cacheStorePath(configDir, 1030) == cacheStorePath(configDir, 2030) {
		t.Fatal("accounts share a database path")
	}
}

func TestCacheStoreEncryptedMessageDurableWithoutClose(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1040)
	cache := newCacheStoreTestCache(t, userID)
	cache.putEncryptedMessage(99, 2, "durable", "durable text", 10, cacheStoreTestMediaRef())
	second, err := openCacheStore(userID)
	if err != nil {
		t.Fatalf("second handle could not open committed store: %v", err)
	}
	snapshot, err := second.load()
	second.Close()
	if err != nil {
		t.Fatalf("second handle could not read committed store: %v", err)
	}
	key := messageRef{threadID: 99, id: "durable"}
	if msg := snapshot.messages[key]; msg.text != "durable text" {
		t.Fatalf("committed message missing from second handle: %#v", msg)
	}
	if attachment := snapshot.attachments[encryptedAttachmentKey{threadID: 99, messageID: "durable"}]; attachment.name != "report.pdf" {
		t.Fatalf("committed media ref missing from second handle: %#v", attachment)
	}
}

func TestCacheStoreConfirmedOutgoingDurableWithoutClose(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1042)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(routerTestThread(99, table.ENCRYPTED_OVER_WA_ONE_TO_ONE))
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache = cache
	a.started = true
	a.encrypted = &routerTestConfirmedEncrypted{textID: "confirmed-outgoing"}
	a.lightspeed = &cacheStoreTestLightspeed{}
	if err := a.send(context.Background(), 99, "outgoing text"); err != nil {
		t.Fatalf("send failed: %v", err)
	}
	second, err := openCacheStore(userID)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := second.load()
	second.Close()
	if err != nil {
		t.Fatal(err)
	}
	msg := snapshot.messages[messageRef{threadID: 99, id: "confirmed-outgoing"}]
	if msg.text != "outgoing text" || !msg.fromMe || msg.local {
		t.Fatalf("confirmed outgoing message was not durable before close: %#v", msg)
	}
}

func TestCacheStoreRestoredMediaRefUsable(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1041)
	cache := newCacheStoreTestCache(t, userID)
	original := cacheStoreTestMediaRef()
	cache.putEncryptedMessage(99, 2, "media", "Shared a file: report.pdf", 10, original)
	cache = restartCacheStoreTestCache(t, cache, userID)
	ec := &encryptedClient{}
	cache.restoreEncryptedAttachments(ec)
	if !ec.HasAttachment(99, "media") {
		t.Fatal("restored media ref is not visible to the attachment checker")
	}
	ec.attachmentsMu.RLock()
	restored := ec.attachments[encryptedAttachmentKey{threadID: 99, messageID: "media"}]
	ec.attachmentsMu.RUnlock()
	if restored == nil || restored.Name != original.Name || restored.Image != original.Image ||
		restored.mediaType != original.mediaType || restored.advertisedSize != original.advertisedSize ||
		!proto.Equal(restored.integral, original.integral) {
		t.Fatalf("restored media ref differs: %#v", restored)
	}
}

type cacheStoreTestLightspeed struct {
	calls    int
	response *table.LSTable
	err      error
}

func (f *cacheStoreTestLightspeed) ExecuteTasks(context.Context, ...socket.Task) (*table.LSTable, error) {
	f.calls++
	return f.response, f.err
}

func (f *cacheStoreTestLightspeed) WaitUntilCanSendMessages(context.Context, time.Duration) error {
	return nil
}

func (f *cacheStoreTestLightspeed) PostHandlePublishResponse(*table.LSTable) {}

func TestCacheStoreRegularChatFetchesOnceWithRestoredMessages(t *testing.T) {
	t.Run("refresh", func(t *testing.T) {
		cacheStoreTempConfig(t)
		cache := newCacheStoreTestCache(t, 1050)
		cache.ingest(&table.LSTable{
			LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{ThreadKey: 2, ThreadType: table.ONE_TO_ONE}},
			LSInsertMessage:          []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "m", SenderId: 2, Text: "restored", TimestampMs: 1}},
		})
		cache = restartCacheStoreTestCache(t, cache, 1050)
		lightspeed := &cacheStoreTestLightspeed{response: &table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
			ThreadKey: 2, MessageId: "m", SenderId: 2, Text: "fresh", TimestampMs: 2,
		}}}}
		a := newApp()
		t.Cleanup(a.cancel)
		a.cache = cache
		a.started = true
		a.lightspeed = lightspeed
		for i := 0; i < 2; i++ {
			messages, err := a.messages(context.Background(), 2)
			if err != nil || len(messages) != 1 || messages[0].Text != "fresh" {
				t.Fatalf("messages call %d = %#v, %v", i, messages, err)
			}
		}
		if lightspeed.calls != 1 {
			t.Fatalf("history fetches = %d, want 1", lightspeed.calls)
		}
	})
	t.Run("failure falls back to restored", func(t *testing.T) {
		cacheStoreTempConfig(t)
		cache := newCacheStoreTestCache(t, 1051)
		cache.ingest(&table.LSTable{
			LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{ThreadKey: 2, ThreadType: table.ONE_TO_ONE}},
			LSInsertMessage:          []*table.LSInsertMessage{{ThreadKey: 2, MessageId: "m", SenderId: 2, Text: "restored", TimestampMs: 1}},
		})
		cache = restartCacheStoreTestCache(t, cache, 1051)
		lightspeed := &cacheStoreTestLightspeed{err: errors.New("offline")}
		a := newApp()
		t.Cleanup(a.cancel)
		a.cache = cache
		a.started = true
		a.lightspeed = lightspeed
		for i := 0; i < 2; i++ {
			messages, err := a.messages(context.Background(), 2)
			if err != nil || len(messages) != 1 || messages[0].Text != "restored" {
				t.Fatalf("fallback call %d = %#v, %v", i, messages, err)
			}
		}
		if lightspeed.calls != 1 {
			t.Fatalf("failed history fetches = %d, want 1", lightspeed.calls)
		}
	})
}

func TestCacheStoreRestoredDirectAliasValidation(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1060)
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	a, _, lightspeed := newDirectLookupTestApp(t)
	a.cache.reset(userID)
	a.cache.openStore(userID)
	if a.cache.store == nil {
		t.Fatal("cache store did not open")
	}
	t.Cleanup(func() { a.cache.closeStore() })
	a.cache.ingest(directLookupTestThreadTable(threadKey, recipient, "Cached Recipient"))
	a.cache.closeStore()
	a.cache = newMessageCache()
	a.cache.reset(userID)
	a.cache.openStore(userID)
	if a.cache.store == nil {
		t.Fatal("restored cache store did not open")
	}
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.response = &table.LSTable{}
	if err := a.lookupRequestedDirect(context.Background()); err != nil {
		t.Fatalf("restored alias lookup failed: %v", err)
	}
	if len(lightspeed.createTasks) != 0 {
		t.Fatal("restored alias triggered thread creation")
	}
	a.cache.mu.Lock()
	a.cache.threadAliases[1000003] = recipient
	a.cache.mu.Unlock()
	if err := a.lookupRequestedDirect(context.Background()); !errors.Is(err, errRequestedDirectConflict) {
		t.Fatalf("restored conflicting alias error = %v, want conflict", err)
	}
}

func TestCacheStoreConcurrentIngestAndReads(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1070)
	cache := newCacheStoreTestCache(t, userID)
	cache.ingest(routerTestThread(7, table.GROUP_THREAD))
	var wg sync.WaitGroup
	for writer := 0; writer < 4; writer++ {
		writer := writer
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 25; i++ {
				id := fmt.Sprintf("w-%d-%d", writer, i)
				cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{{
					ThreadKey: 7, MessageId: id, SenderId: 2, Text: id,
					TimestampMs: int64(writer*25 + i + 1), PrimarySortKey: int64(writer*25 + i + 1),
				}}})
			}
		}()
	}
	for reader := 0; reader < 4; reader++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 100; i++ {
				_ = cache.messages(7)
				_ = cache.conversations()
				_ = cache.snapshot()
			}
		}()
	}
	wg.Wait()
	if got := len(cache.snapshot().messages); got != 100 {
		t.Fatalf("concurrent ingest persisted %d messages, want 100", got)
	}
	cache = restartCacheStoreTestCache(t, cache, userID)
	if got := len(cache.snapshot().messages); got != 100 {
		t.Fatalf("concurrent ingest restored %d messages, want 100", got)
	}
}
