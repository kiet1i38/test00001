package main

import (
	"database/sql"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"google.golang.org/protobuf/proto"
)

func writeDimensionV3Database(t *testing.T, userID int64, integral []byte) {
	t.Helper()
	configDir := cacheStoreTempConfig(t)
	dbPath := cacheStorePath(configDir, userID)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
		t.Fatal(err)
	}
	schema := strings.Replace(cacheStoreSchema, `
	width INTEGER NOT NULL DEFAULT 0,
	height INTEGER NOT NULL DEFAULT 0,`, "", 1)
	schema = deriveCacheSchemaBeforeV5(t, schema)
	db, err := sql.Open("sqlite3", encryptedSQLiteDSN(dbPath))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if _, err = db.Exec(schema); err != nil {
		t.Fatalf("create v3 schema: %v", err)
	}
	statements := []struct {
		query string
		args  []any
	}{
		{query: "PRAGMA user_version = 3"},
		{query: "INSERT INTO cache_meta (id, user_id, sequence) VALUES (1, ?, 7)", args: []any{userID}},
		{query: `INSERT INTO threads (id, lightspeed_id, name, snippet, snippet_sender, activity, folder,
			thread_type, encrypted, group_hint) VALUES (77, 77, 'cached', 'snippet', 0, 10, 'inbox', ?, 1, 0)`,
			args: []any{int64(table.ENCRYPTED_OVER_WA_ONE_TO_ONE)}},
		{query: `INSERT INTO messages (thread_id, id, offline_id, sender_id, text, timestamp, primary_sort,
			secondary_sort, sequence, from_me, local, attachment_ids, reply_to, reactions, unsent)
			VALUES (77, 'message', '', 2, 'cached text', 10, 10, 0, 1, 0, 0, '[]', '', 'null', 0)`},
		{query: `INSERT INTO encrypted_attachments (thread_id, message_id, name, image, media_type,
			advertised_size, integral, position, object_id, server_media_type)
			VALUES (77, 'message', 'old.png', 1, ?, 123, ?, 0, 'object', 'image')`,
			args: []any{string(whatsmeow.MediaImage), integral}},
	}
	for _, statement := range statements {
		if _, err = db.Exec(statement.query, statement.args...); err != nil {
			t.Fatalf("populate v3 fixture: %v", err)
		}
	}
}

func openDimensionTestCache(t *testing.T, userID int64) *messageCache {
	t.Helper()
	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store == nil {
		t.Fatal("temporary cache database did not open")
	}
	t.Cleanup(cache.closeStore)
	return cache
}

func TestCacheStoreV3ToV4PreservesDataAndLeavesDimensionsUnknown(t *testing.T) {
	integral, err := proto.Marshal(cacheStoreTestMediaRef().integral)
	if err != nil {
		t.Fatal(err)
	}
	const userID = int64(89)
	writeDimensionV3Database(t, userID, integral)
	cache := openDimensionTestCache(t, userID)
	var version int
	if err := cache.store.db.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != cacheStoreSchemaVersion {
		t.Fatalf("schema version = %d, %v; want %d", version, err, cacheStoreSchemaVersion)
	}
	messages := cache.messages(77)
	if len(messages) != 1 || messages[0].Text != "cached text" || messages[0].AttachmentWidth != 0 || messages[0].AttachmentHeight != 0 {
		t.Fatalf("migrated message = %#v, want unknown dimensions", messages)
	}
	var name string
	if err := cache.store.db.QueryRow("SELECT name FROM encrypted_attachments WHERE thread_id = 77 AND message_id = 'message'").Scan(&name); err != nil || name != "old.png" {
		t.Fatalf("migration lost attachment data: name=%q err=%v", name, err)
	}
	cache.closeStore()
	restarted := openDimensionTestCache(t, userID)
	messages = restarted.messages(77)
	if len(messages) != 1 || messages[0].AttachmentWidth != 0 || messages[0].AttachmentHeight != 0 {
		t.Fatalf("reopened message = %#v, want unknown dimensions", messages)
	}
}

func TestCacheStoreRefusesNewerDimensionSchema(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(90)
	dbPath := cacheStorePath(configDir, userID)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
		t.Fatal(err)
	}
	db, err := sql.Open("sqlite3", encryptedSQLiteDSN(dbPath))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec(cacheStoreSchema); err != nil {
		db.Close()
		t.Fatal(err)
	}
	if _, err = db.Exec("PRAGMA user_version = 99"); err != nil {
		db.Close()
		t.Fatal(err)
	}
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}
	if store, err := openCacheStore(userID); err == nil {
		store.Close()
		t.Fatal("newer cache schema was accepted")
	} else if !strings.Contains(err.Error(), "unsupported cache schema version") {
		t.Fatalf("newer schema error = %q", err)
	}
}

func TestCacheStoreRepeatedSizeLessApplyKeepsDimensions(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(91)
	cache := newCacheStoreTestCache(t, userID)
	cache.putEncryptedMessage(77, 2, "message", "image", 10, dimensionTestRef(640, 480))
	key := encryptedAttachmentKey{threadID: 77, messageID: "message"}
	snapshot := cache.snapshot()
	attachment := snapshot.attachments[key]
	attachment.width, attachment.height = 0, 0
	snapshot.attachments[key] = attachment
	if err := cache.store.apply(snapshot); err != nil {
		t.Fatal(err)
	}
	attachment.position++
	snapshot.attachments[key] = attachment
	if err := cache.store.apply(snapshot); err != nil {
		t.Fatal(err)
	}
	var width, height int64
	if err := cache.store.db.QueryRow("SELECT width, height FROM encrypted_attachments WHERE thread_id = 77 AND message_id = 'message'").Scan(&width, &height); err != nil {
		t.Fatal(err)
	}
	if width != 640 || height != 480 {
		t.Fatalf("repeated size-less applies stored %dx%d, want 640x480", width, height)
	}
}

func TestCachedAttachmentDimensionJSONValidation(t *testing.T) {
	for _, test := range []struct {
		name          string
		width, height string
		wantW, wantH  int64
	}{
		{name: "valid", width: "640", height: "480", wantW: 640, wantH: 480},
		{name: "string", width: `"640"`, height: "480"},
		{name: "float", width: "640.0", height: "480"},
		{name: "bool", width: "true", height: "480"},
		{name: "null", width: "null", height: "480"},
		{name: "negative", width: "-1", height: "480"},
		{name: "huge", width: "100000000000000000000000", height: "480"},
		{name: "too large", width: "20001", height: "480"},
	} {
		t.Run(test.name, func(t *testing.T) {
			payload := []byte(`{"ids":["attachment"],"metadata":{"attachment":{"kind":"image","size":1,"width":` + test.width + `,"height":` + test.height + `}}}`)
			_, metadata, err := unmarshalCachedAttachmentIDs(payload)
			if err != nil {
				t.Fatalf("dimension metadata was rejected: %v", err)
			}
			got := metadata["attachment"]
			if got.Width != test.wantW || got.Height != test.wantH {
				t.Fatalf("dimensions = %dx%d, want %dx%d", got.Width, got.Height, test.wantW, test.wantH)
			}
		})
	}
}

func TestCachedSQLiteDimensionRejectsNonIntegers(t *testing.T) {
	for _, value := range []any{nil, "640", 640.0, true, []byte("640")} {
		if got := cachedSQLiteDimension(value); got != 0 {
			t.Errorf("cachedSQLiteDimension(%#v) = %d, want 0", value, got)
		}
	}
	if got := cachedSQLiteDimension(int64(640)); got != 640 {
		t.Fatalf("integer dimension = %d, want 640", got)
	}
}
