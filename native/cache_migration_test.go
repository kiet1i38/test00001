package main

import (
	"database/sql"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

// deriveCacheSchemaBeforeV5 strips the version 5 tables from cacheStoreSchema
// so a test can build an older schema fixture from it.
func deriveCacheSchemaBeforeV5(t *testing.T, schema string) string {
	t.Helper()
	stripped := strings.Replace(schema, `CREATE TABLE IF NOT EXISTS catchup_markers (
	thread_id INTEGER PRIMARY KEY,
	version INTEGER NOT NULL,
	next_before INTEGER NOT NULL DEFAULT 0,
	pages_done INTEGER NOT NULL DEFAULT 0
);
`, "", 1)
	stripped = strings.Replace(stripped, `CREATE TABLE IF NOT EXISTS message_xma (
	thread_id INTEGER NOT NULL,
	message_id TEXT NOT NULL,
	url TEXT NOT NULL,
	title TEXT NOT NULL,
	PRIMARY KEY (thread_id, message_id)
);
`, "", 1)
	if strings.Contains(stripped, "catchup_markers") || strings.Contains(stripped, "message_xma") {
		t.Fatal("test could not derive the pre-version-5 schema")
	}
	return stripped
}

func TestCacheStoreMigratesRealV1DatabaseInPlace(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(1101)
	dbPath := cacheStorePath(configDir, userID)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
		t.Fatal(err)
	}
	v1Schema := strings.Replace(cacheStoreSchema, `
	reply_to TEXT NOT NULL DEFAULT '',
	reactions TEXT NOT NULL DEFAULT 'null',
	unsent INTEGER NOT NULL DEFAULT 0,`, "", 1)
	v1Schema = strings.Replace(v1Schema, `
	object_id TEXT NOT NULL DEFAULT '',
	server_media_type TEXT NOT NULL DEFAULT '',`, "", 1)
	v1Schema = strings.Replace(v1Schema, `
	width INTEGER NOT NULL DEFAULT 0,
	height INTEGER NOT NULL DEFAULT 0,`, "", 1)
	v1Schema = deriveCacheSchemaBeforeV5(t, v1Schema)
	db, err := sql.Open("sqlite3", encryptedSQLiteDSN(dbPath))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec(v1Schema); err != nil {
		db.Close()
		t.Fatalf("create v1 schema: %v", err)
	}
	attachment, ok := makeCachedEncryptedAttachment(cacheStoreTestMediaRef())
	if !ok {
		db.Close()
		t.Fatal("could not create v1 attachment fixture")
	}
	statements := []struct {
		query string
		args  []any
	}{
		{query: "PRAGMA user_version = 1"},
		{query: "INSERT INTO cache_meta (id, user_id, sequence) VALUES (1, ?, 7)", args: []any{userID}},
		{query: "INSERT INTO contacts (id, name) VALUES (2, 'Alice Example')"},
		{query: `INSERT INTO threads (id, lightspeed_id, name, snippet, snippet_sender, activity, folder,
			thread_type, encrypted, group_hint) VALUES (99, 55, 'Encrypted', 'snippet', 2, 10, 'inbox', ?, 1, 0)`,
			args: []any{int64(table.ENCRYPTED_OVER_WA_ONE_TO_ONE)}},
		{query: "INSERT INTO thread_aliases (lightspeed_id, thread_id, hybrid) VALUES (55, 99, 1)"},
		{query: "INSERT INTO participant_nicknames (thread_id, contact_id, nickname, position) VALUES (99, 2, 'Alice Nick', 0)"},
		{query: `INSERT INTO messages (thread_id, id, offline_id, sender_id, text, timestamp, primary_sort,
			secondary_sort, sequence, from_me, local, attachment_ids) VALUES (99, 'message', 'offline', 2, 'v1 text', 10, 10, 0, 1, 0, 0, '[]')`},
		{query: `INSERT INTO encrypted_attachments (thread_id, message_id, name, image, media_type,
			advertised_size, integral, position) VALUES (99, 'message', ?, ?, ?, ?, ?, 0)`,
			args: []any{attachment.name, attachment.image, string(attachment.mediaType), attachment.advertisedSize, attachment.integral}},
	}
	for _, statement := range statements {
		if _, err = db.Exec(statement.query, statement.args...); err != nil {
			db.Close()
			t.Fatalf("populate v1 fixture: %v", err)
		}
	}
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}

	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store == nil {
		t.Fatal("real v1 database did not migrate")
	}
	t.Cleanup(cache.closeStore)
	var version int
	if err = cache.store.db.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != cacheStoreSchemaVersion {
		t.Fatalf("migrated schema version = %d, %v", version, err)
	}
	for _, tableName := range []string{
		"cache_meta", "contacts", "threads", "thread_aliases", "participant_nicknames", "messages", "encrypted_attachments",
	} {
		var count int
		if err = cache.store.db.QueryRow("SELECT count(*) FROM " + tableName).Scan(&count); err != nil || count != 1 {
			t.Fatalf("migration lost %s rows: count=%d err=%v", tableName, count, err)
		}
	}
	snapshot := cache.snapshot()
	msg := snapshot.messages[messageRef{threadID: 99, id: "message"}]
	if msg.text != "v1 text" || msg.replyTo != "" || msg.reactions != nil || msg.unsent {
		t.Fatalf("unexpected migrated message: %#v", msg)
	}
	if snapshot.sequence != 7 || snapshot.contacts[2] != "Alice Example" || snapshot.aliases[55].threadID != 99 ||
		snapshot.nicknames[cachedParticipantNicknameKey{threadID: 99, contactID: 2}].nickname != "Alice Nick" {
		t.Fatalf("migration did not preserve metadata: %#v", snapshot)
	}
}

func TestCacheStoreActionMetadataRoundTrip(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1102)
	cache := newCacheStoreTestCache(t, userID)
	cache.putEncryptedMessage(99, 2, "target", "target text", 10)
	cache.putEncryptedMessageWithReply(99, 1, "reply", "reply text", 20, "target")
	cache.applyEncryptedReaction(99, 2, "target", "👍", 30)
	cache.applyEncryptedReaction(99, userID, "target", "👍", 40)
	cache = restartCacheStoreTestCache(t, cache, userID)
	messages := cache.messages(99)
	if len(messages) != 2 || messages[0].Reactions == nil {
		t.Fatalf("action metadata did not survive restart: %#v", messages)
	}
	reactions := *messages[0].Reactions
	if len(reactions) != 1 || reactions[0].Count != 2 || !reactions[0].Mine {
		t.Fatalf("unexpected restored reactions: %#v", reactions)
	}
	if messages[1].ReplyTo == nil || messages[1].ReplyTo.Text != "target text" {
		t.Fatalf("reply metadata did not survive restart: %#v", messages[1])
	}
}

func TestCacheStoreTombstoneRowsContainNoOriginalContent(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(1103)
	cache := newCacheStoreTestCache(t, userID)
	const secret = "synthetic secret that must be cleared"
	cache.putEncryptedMessage(99, 1, "own", secret, 10, cacheStoreTestMediaRef())
	cache.applyEncryptedReaction(99, 2, "own", "👍", 20)
	if !cache.applyEncryptedRevoke(99, 1, "own", 30) {
		t.Fatal("revoke failed")
	}
	var text, replyTo, reactions, snippet string
	var unsent bool
	if err := cache.store.db.QueryRow("SELECT text, reply_to, reactions, unsent FROM messages WHERE thread_id = 99 AND id = 'own'").
		Scan(&text, &replyTo, &reactions, &unsent); err != nil {
		t.Fatal(err)
	}
	if text != "" || replyTo != "" || reactions != "null" || !unsent {
		t.Fatalf("tombstone row retained content: text=%q reply=%q reactions=%q unsent=%t", text, replyTo, reactions, unsent)
	}
	if err := cache.store.db.QueryRow("SELECT snippet FROM threads WHERE id = 99").Scan(&snippet); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(snippet, secret) {
		t.Fatalf("thread snippet retained tombstone text: %q", snippet)
	}
	var attachmentRows int
	if err := cache.store.db.QueryRow("SELECT count(*) FROM encrypted_attachments WHERE thread_id = 99 AND message_id = 'own'").
		Scan(&attachmentRows); err != nil || attachmentRows != 0 {
		t.Fatalf("tombstone retained attachment rows: count=%d err=%v", attachmentRows, err)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	cache.putEncryptedMessage(99, 1, "own", secret, 40, cacheStoreTestMediaRef())
	if err := cache.store.db.QueryRow("SELECT text, unsent FROM messages WHERE thread_id = 99 AND id = 'own'").
		Scan(&text, &unsent); err != nil {
		t.Fatal(err)
	}
	if text != "" || !unsent {
		t.Fatalf("redelivery resurrected persisted tombstone: text=%q unsent=%t", text, unsent)
	}
}
