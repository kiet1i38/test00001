package main

import (
	"context"
	"database/sql"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/armadilloutil"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupCommon"
	"go.mau.fi/whatsmeow/proto/waArmadilloBackupMessage"
	"go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

// buildArmadilloMessageApplication encodes an Armadillo message inside a
// MessageApplication, ready for whatsmeow.DecodeFBApplication.
func buildArmadilloMessageApplication(t *testing.T, armadilloMsg *waArmadilloApplication.Armadillo) []byte {
	t.Helper()
	subprotocol := &waMsgApplication.MessageApplication_SubProtocolPayload_Armadillo{}
	if err := subprotocol.Set(armadilloMsg); err != nil {
		t.Fatalf("marshal armadillo subprotocol: %v", err)
	}
	application, err := proto.Marshal(&waMsgApplication.MessageApplication{
		Payload: &waMsgApplication.MessageApplication_Payload{
			Content: &waMsgApplication.MessageApplication_Payload_SubProtocol{
				SubProtocol: &waMsgApplication.MessageApplication_SubProtocolPayload{SubProtocol: subprotocol},
			},
		},
	})
	if err != nil {
		t.Fatalf("marshal Messenger application: %v", err)
	}
	return application
}

// buildArmadilloLinkShare creates an Armadillo message with an
// ExtendedContentMessage link share.
func buildArmadilloLinkShare(messageText, title, url string) *waArmadilloApplication.Armadillo {
	targetType := waArmadilloXMA.ExtendedContentMessage_MSG_EXTERNAL_LINK_SHARE
	extended := &waArmadilloXMA.ExtendedContentMessage{
		TargetType:  &targetType,
		MessageText: proto.String(messageText),
		TitleText:   proto.String(title),
		Ctas: []*waArmadilloXMA.ExtendedContentMessage_CTA{
			{NativeURL: proto.String(url)},
		},
	}
	return &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessage{
						ExtendedContentMessage: extended,
					},
				},
			},
		},
	}
}

// buildArmadilloBackupMessage creates a BackupMessage containing an
// Armadillo application, for use with decodeEncryptedHistoryBackup.
func buildArmadilloBackupMessage(t *testing.T, armadilloMsg *waArmadilloApplication.Armadillo, messageID, senderID string, timestampMS int64) *securehistory.DecryptedProtobuf {
	t.Helper()
	application := buildArmadilloMessageApplication(t, armadilloMsg)
	return &securehistory.DecryptedProtobuf{
		TimestampMS: timestampMS,
		Message: &waArmadilloBackupMessage.BackupMessage{
			Metadata: &waArmadilloBackupCommon.Metadata{
				SenderID: proto.String(senderID), MessageID: proto.String(messageID), TimestampMS: proto.Int64(timestampMS),
			},
			Payload: &waArmadilloBackupMessage.BackupMessage_EncryptedTransportMessage{
				EncryptedTransportMessage: application,
			},
		},
	}
}

// D1: End-to-end: encode an Armadillo link share inside a MessageApplication,
// decode through whatsmeow.DecodeFBApplication, then through
// decodeEncryptedHistoryBackup + dispatchEncryptedHistoryEventMode.
// Verify it lands in the cache once, and again after re-dispatch.
func TestRequiredD1_EndToEndArmadilloLinkShare(t *testing.T) {
	const (
		threadID    = int64(12345)
		senderID    = int64(67890)
		timestampMS = int64(1700000000123)
	)
	a, thread := historyTestApp(t, threadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)

	// Build the Armadillo link share and encode it in a MessageApplication.
	armadilloMsg := buildArmadilloLinkShare("check this", "Example Article", "https://example.com/article")
	application := buildArmadilloMessageApplication(t, armadilloMsg)

	// Verify whatsmeow.DecodeFBApplication decodes it as an Armadillo message.
	var app waMsgApplication.MessageApplication
	if err := proto.Unmarshal(application, &app); err != nil {
		t.Fatalf("unmarshal application: %v", err)
	}
	decoded, err := whatsmeow.DecodeFBApplication(&app)
	if err != nil {
		t.Fatalf("DecodeFBApplication: %v", err)
	}
	if _, ok := decoded.Message.(*waArmadilloApplication.Armadillo); !ok {
		t.Fatalf("DecodeFBApplication returned %T, want *waArmadilloApplication.Armadillo", decoded.Message)
	}

	// Now build a BackupMessage and decode through decodeEncryptedHistoryBackup.
	backup := buildArmadilloBackupMessage(t, armadilloMsg, "mid.$link", "67890", timestampMS)
	decodedEvt, err := decodeEncryptedHistoryBackup(backup, thread, 999, false)
	if err != nil {
		t.Fatalf("decodeEncryptedHistoryBackup: %v", err)
	}
	if decodedEvt == nil {
		t.Fatal("decodeEncryptedHistoryBackup returned nil event")
	}

	// Dispatch through dispatchEncryptedHistoryEventMode.
	encrypted := &encryptedClient{}
	if err := a.dispatchEncryptedHistoryEventMode(encrypted, decodedEvt, false); err != nil {
		t.Fatalf("dispatchEncryptedHistoryEventMode: %v", err)
	}

	// Verify the message landed in the cache with the expected text.
	msg, ok := historyTestCachedMessage(a, threadID, "mid.$link")
	if !ok {
		t.Fatal("message not found in cache after dispatch")
	}
	want := "check this\nhttps://example.com/article\nExample Article"
	if msg.text != want {
		t.Fatalf("cached text = %q, want %q", msg.text, want)
	}

	// Re-dispatch: should not duplicate or change the message.
	if err := a.dispatchEncryptedHistoryEventMode(encrypted, decodedEvt, false); err != nil {
		t.Fatalf("re-dispatch: %v", err)
	}
	msg2, ok := historyTestCachedMessage(a, threadID, "mid.$link")
	if !ok {
		t.Fatal("message disappeared after re-dispatch")
	}
	if msg2.text != want {
		t.Fatalf("after re-dispatch: text = %q, want %q", msg2.text, want)
	}

	// Verify only one message exists for this ID.
	count := 0
	a.cache.mu.RLock()
	for id := range a.cache.messagesByThread[threadID] {
		if id == "mid.$link" {
			count++
		}
	}
	a.cache.mu.RUnlock()
	if count != 1 {
		t.Fatalf("expected 1 message with ID mid.$link, got %d", count)
	}
}

// D2: Live handleEvent for incoming, own-device message, and reply target.
func TestRequiredD2_LiveHandleEvent(t *testing.T) {
	const (
		threadID = int64(12345)
		senderID = int64(67890)
		selfID   = int64(999)
	)

	newTestClient := func() (*encryptedClient, *[]encryptedIncomingMessage) {
		var received []encryptedIncomingMessage
		ec := &encryptedClient{
			onEvent: func(msg encryptedIncomingMessage, media *mediaRef) {
				received = append(received, msg)
			},
		}
		return ec, &received
	}

	// Incoming message from another user.
	t.Run("incoming", func(t *testing.T) {
		ec, received := newTestClient()
		armadilloMsg := buildArmadilloLinkShare("hello", "Title", "https://example.com/x")
		evt := encryptedTestEvent(armadilloMsg)
		ec.handleEvent(evt)
		if len(*received) != 1 {
			t.Fatalf("expected 1 message, got %d", len(*received))
		}
		msg := (*received)[0]
		if msg.threadID != threadID || msg.senderID != senderID {
			t.Errorf("threadID=%d senderID=%d, want %d/%d", msg.threadID, msg.senderID, threadID, senderID)
		}
		want := "hello\nhttps://example.com/x\nTitle"
		if msg.text != want {
			t.Errorf("text = %q, want %q", msg.text, want)
		}
	})

	// Own message from another device (IsFromMe via sender == self).
	t.Run("own device", func(t *testing.T) {
		ec, received := newTestClient()
		armadilloMsg := buildArmadilloLinkShare("my link", "My Title", "https://example.com/mine")
		evt := encryptedTestEvent(armadilloMsg)
		// Set sender to self.
		evt.Info.Sender = waTypes.JID{User: "999", Server: waTypes.MessengerServer}
		evt.Info.IsFromMe = true
		ec.handleEvent(evt)
		if len(*received) != 1 {
			t.Fatalf("expected 1 message, got %d", len(*received))
		}
		msg := (*received)[0]
		if msg.senderID != selfID {
			t.Errorf("senderID = %d, want %d (self)", msg.senderID, selfID)
		}
	})

	// Reply: message with quoted message metadata.
	t.Run("reply", func(t *testing.T) {
		ec, received := newTestClient()
		armadilloMsg := buildArmadilloLinkShare("reply text", "Reply Title", "https://example.com/reply")
		evt := encryptedTestEvent(armadilloMsg)
		// Add quoted message metadata.
		evt.FBApplication = &waMsgApplication.MessageApplication{
			Metadata: &waMsgApplication.MessageApplication_Metadata{
				QuotedMessage: &waMsgApplication.MessageApplication_Metadata_QuotedMessage{
					StanzaID:  proto.String("mid.$original"),
					RemoteJID: proto.String(""),
				},
			},
		}
		ec.handleEvent(evt)
		if len(*received) != 1 {
			t.Fatalf("expected 1 message, got %d", len(*received))
		}
		msg := (*received)[0]
		if msg.replyTo != "mid.$original" {
			t.Errorf("replyTo = %q, want %q", msg.replyTo, "mid.$original")
		}
	})
}

// D3: Story reply with a real encoded associated message, and corrupted bytes.
func TestRequiredD3_StoryReply(t *testing.T) {
	// Build a consumer message to use as the associated (story) message.
	storyText := "story caption text"
	consumerMsg := newEncryptedTextMessage(storyText, "")

	// Encode the consumer message as a SubProtocol (version 1).
	consumerSub, err := armadilloutil.Marshal(consumerMsg, 1)
	if err != nil {
		t.Fatalf("marshal consumer subprotocol: %v", err)
	}

	// Wrap it in a MessageApplication.
	innerApp := &waMsgApplication.MessageApplication{
		Payload: &waMsgApplication.MessageApplication_Payload{
			Content: &waMsgApplication.MessageApplication_Payload_SubProtocol{
				SubProtocol: &waMsgApplication.MessageApplication_SubProtocolPayload{
					SubProtocol: &waMsgApplication.MessageApplication_SubProtocolPayload_ConsumerMessage{
						ConsumerMessage: consumerSub,
					},
				},
			},
		},
	}

	// Encode the MessageApplication as a SubProtocol (version 2).
	assocSub, err := armadilloutil.Marshal(innerApp, 2)
	if err != nil {
		t.Fatalf("marshal associated message subprotocol: %v", err)
	}

	// Build the story reply ExtendedContentMessage.
	targetType := waArmadilloXMA.ExtendedContentMessage_FB_STORY_REPLY
	extended := &waArmadilloXMA.ExtendedContentMessage{
		TargetType:        &targetType,
		AssociatedMessage: assocSub,
	}
	armadilloMsg := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessage{
						ExtendedContentMessage: extended,
					},
				},
			},
		},
	}

	// Test the conversion directly.
	content := armadilloMsg.GetPayload().GetContent()
	text, ok := convertArmadilloContent(content)
	if !ok {
		t.Fatal("convertArmadilloContent returned not-ok for story reply")
	}
	if text != storyText {
		t.Errorf("story reply text = %q, want %q", text, storyText)
	}

	// Test with corrupted associated message bytes.
	extendedCorrupted := &waArmadilloXMA.ExtendedContentMessage{
		TargetType:        &targetType,
		AssociatedMessage: &waCommon.SubProtocol{Payload: []byte{0xff, 0xff, 0xff}, Version: proto.Int32(2)},
	}
	armadilloCorrupted := &waArmadilloApplication.Armadillo{
		Payload: &waArmadilloApplication.Armadillo_Payload{
			Payload: &waArmadilloApplication.Armadillo_Payload_Content{
				Content: &waArmadilloApplication.Armadillo_Content{
					Content: &waArmadilloApplication.Armadillo_Content_ExtendedContentMessage{
						ExtendedContentMessage: extendedCorrupted,
					},
				},
			},
		},
	}
	contentCorrupted := armadilloCorrupted.GetPayload().GetContent()
	textCorrupted, okCorrupted := convertArmadilloContent(contentCorrupted)
	// Corrupted story reply should fall through to generic handling.
	// With no message text, title, or link, it should produce the unsupported label.
	if !okCorrupted {
		t.Fatal("convertArmadilloContent returned not-ok for corrupted story reply")
	}
	if textCorrupted != unsupportedMessageLabel {
		t.Errorf("corrupted story reply text = %q, want %q", textCorrupted, unsupportedMessageLabel)
	}
}

// D4: readHistory-level catch-up through a fake archive fetcher.
func TestRequiredD4_CatchupReadHistoryLevel(t *testing.T) {
	const threadID = int64(12345)

	t.Run("new thread marked done without fetch", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := catchupTestApp(t, threadID, fetcher)
		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			return catchupTestPage(t, 8000, true,
				catchupTestTextMessage(t, "mid.$d4-newest", 9000, "newest page message")), nil
		})

		// No messages stored before the open: a new thread.
		if err := a.readHistory(context.Background(), thread); err != nil {
			t.Fatalf("readHistory returned error: %v", err)
		}
		marker := catchupTestWaitIdle(t, a, threadID)
		if marker.version != catchupSchemaVersion {
			t.Fatalf("new thread marker version = %d, want %d", marker.version, catchupSchemaVersion)
		}
		if got := fetcher.callCount(); got != 1 {
			t.Fatalf("FetchMessages calls = %d, want 1 (no background catch-up)", got)
		}
	})

	t.Run("existing thread catches up skipped history", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := catchupTestApp(t, threadID, fetcher)
		// Store a message so the thread looks like it predates the version.
		a.cache.putEncryptedMessage(threadID, 67890, "mid.$d4-seed", "stored before this version", 1000)
		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			switch {
			case call.timestampMS > 8000:
				return catchupTestPage(t, 8000, true), nil
			case call.timestampMS == 8000:
				return catchupTestPage(t, 0, false,
					catchupTestTextMessage(t, "mid.$d4-skipped", 5000, "previously skipped message")), nil
			}
			return nil, errors.New("unexpected catch-up fetch")
		})

		if err := a.readHistory(context.Background(), thread); err != nil {
			t.Fatalf("readHistory returned error: %v", err)
		}
		marker := catchupTestWaitIdle(t, a, threadID)
		if marker.version != catchupSchemaVersion {
			t.Fatalf("catch-up marker version = %d, want %d", marker.version, catchupSchemaVersion)
		}
		message, ok := historyTestCachedMessage(a, threadID, "mid.$d4-skipped")
		if !ok {
			t.Fatal("catch-up did not recover the skipped message")
		}
		if message.text != "previously skipped message" {
			t.Fatalf("recovered text = %q, want %q", message.text, "previously skipped message")
		}
		calls := fetcher.snapshotCalls()
		if len(calls) != 2 {
			t.Fatalf("FetchMessages calls = %d, want 2 (newest page plus catch-up page)", len(calls))
		}
		if calls[1].timestampMS != 8000 {
			t.Fatalf("catch-up fetch timestamp = %d, want 8000", calls[1].timestampMS)
		}
	})

	t.Run("already done thread skipped", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := catchupTestApp(t, threadID, fetcher)
		a.cache.putEncryptedMessage(threadID, 67890, "mid.$d4-seed", "hello", 1000)
		a.cache.setCatchupMarker(threadID, catchupMarker{version: catchupSchemaVersion})
		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			return catchupTestPage(t, 8000, true), nil
		})

		if err := a.readHistory(context.Background(), thread); err != nil {
			t.Fatalf("readHistory returned error: %v", err)
		}
		marker := catchupTestWaitIdle(t, a, threadID)
		if marker.version != catchupSchemaVersion {
			t.Fatalf("marker version = %d, want %d", marker.version, catchupSchemaVersion)
		}
		if got := fetcher.callCount(); got != 1 {
			t.Fatalf("FetchMessages calls = %d, want 1 (only the newest page)", got)
		}
	})
}

// D5: Migration from a real v4 database with rows preserved.
func TestRequiredD5_MigrateV4Database(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(1105)
	dbPath := cacheStorePath(configDir, userID)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
		t.Fatal(err)
	}

	// Build a v4 schema (current schema minus the v5 tables).
	v4Schema := deriveCacheSchemaBeforeV5(t, cacheStoreSchema)

	db, err := openSQLiteDB(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec(v4Schema); err != nil {
		db.Close()
		t.Fatalf("create v4 schema: %v", err)
	}
	statements := []string{
		"PRAGMA user_version = 4",
		"INSERT INTO cache_meta (id, user_id, sequence) VALUES (1, 1105, 7)",
		"INSERT INTO contacts (id, name) VALUES (2, 'Alice Example')",
		`INSERT INTO threads (id, lightspeed_id, name, snippet, snippet_sender, activity, folder,
			thread_type, encrypted, group_hint) VALUES (99, 55, 'Encrypted', 'snippet', 2, 10, 'inbox', 0, 1, 0)`,
		`INSERT INTO messages (thread_id, id, offline_id, sender_id, text, timestamp, primary_sort,
			secondary_sort, sequence, from_me, local, attachment_ids, reply_to, reactions, unsent)
			VALUES (99, 'message', 'offline', 2, 'v4 text', 10, 10, 0, 1, 0, 0, '[]', '', 'null', 0)`,
	}
	for _, stmt := range statements {
		if _, err = db.Exec(stmt); err != nil {
			db.Close()
			t.Fatalf("populate v4 fixture: %v", err)
		}
	}
	db.Close()

	// Open the store - should migrate v4 → v5.
	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store == nil {
		t.Fatal("v4 database did not migrate")
	}
	defer cache.closeStore()

	// Verify schema version.
	var version int
	if err := cache.store.db.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != cacheStoreSchemaVersion {
		t.Fatalf("schema version = %d, want %d", version, cacheStoreSchemaVersion)
	}

	// Verify the v5 tables exist.
	for _, tableName := range []string{"catchup_markers", "message_xma"} {
		var count int
		if err := cache.store.db.QueryRow("SELECT count(*) FROM sqlite_master WHERE type='table' AND name=?", tableName).Scan(&count); err != nil || count != 1 {
			t.Fatalf("%s table not created by migration", tableName)
		}
	}
	// ... and that catchup_markers carries the pages_done column.
	rows, err := cache.store.db.Query("PRAGMA table_info(catchup_markers)")
	if err != nil {
		t.Fatal(err)
	}
	columns := make(map[string]bool)
	for rows.Next() {
		var position int
		var name, columnType string
		var notNull, primaryKey int
		var defaultValue any
		if err = rows.Scan(&position, &name, &columnType, &notNull, &defaultValue, &primaryKey); err != nil {
			rows.Close()
			t.Fatal(err)
		}
		columns[name] = true
	}
	if err = rows.Close(); err != nil {
		t.Fatal(err)
	}
	for _, column := range []string{"thread_id", "version", "next_before", "pages_done"} {
		if !columns[column] {
			t.Fatalf("migrated catchup_markers is missing the %q column", column)
		}
	}

	// Verify data preserved.
	snapshot := cache.snapshot()
	msg := snapshot.messages[messageRef{threadID: 99, id: "message"}]
	if msg.text != "v4 text" {
		t.Errorf("migrated message text = %q, want %q", msg.text, "v4 text")
	}
	if snapshot.contacts[2] != "Alice Example" {
		t.Errorf("migrated contact = %q, want %q", snapshot.contacts[2], "Alice Example")
	}
	if snapshot.sequence != 7 {
		t.Errorf("migrated sequence = %d, want 7", snapshot.sequence)
	}

	// Verify catchup markers can be written and read back.
	cache.setCatchupMarker(99, catchupMarker{version: 1, nextBefore: 12345, pagesDone: 3})
	cache.closeStore()

	// Reopen and verify persistence.
	cache2 := newMessageCache()
	cache2.reset(userID)
	cache2.openStore(userID)
	if cache2.store == nil {
		t.Fatal("reopen after migration failed")
	}
	defer cache2.closeStore()
	marker := cache2.catchupMarkerFor(99)
	if marker.version != 1 || marker.nextBefore != 12345 || marker.pagesDone != 3 {
		t.Errorf("persisted marker = %+v, want version=1 nextBefore=12345 pagesDone=3", marker)
	}
}

// D5: Migration must reject a corrupt or malformed v4 database and fall back
// to the in-memory cache without touching the original file.
func TestRequiredD5_RejectsCorruptV4Database(t *testing.T) {
	for _, test := range []struct {
		name    string
		prepare func(t *testing.T, db *sql.DB)
	}{
		{
			name: "missing dimensions",
			prepare: func(t *testing.T, db *sql.DB) {
				t.Helper()
				schema := strings.Replace(cacheStoreSchema, `
	width INTEGER NOT NULL DEFAULT 0,
	height INTEGER NOT NULL DEFAULT 0,`, "", 1)
				schema = deriveCacheSchemaBeforeV5(t, schema)
				if _, err := db.Exec(schema); err != nil {
					t.Fatalf("create corrupt v4 schema: %v", err)
				}
			},
		},
		{
			name: "already has v5 tables",
			prepare: func(t *testing.T, db *sql.DB) {
				t.Helper()
				if _, err := db.Exec(cacheStoreSchema); err != nil {
					t.Fatalf("create corrupt v4 schema: %v", err)
				}
			},
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			configDir := cacheStoreTempConfig(t)
			const userID = int64(1106)
			dbPath := cacheStorePath(configDir, userID)
			if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
				t.Fatal(err)
			}
			db, err := openSQLiteDB(dbPath)
			if err != nil {
				t.Fatal(err)
			}
			test.prepare(t, db)
			if _, err = db.Exec("PRAGMA user_version = 4"); err != nil {
				t.Fatalf("version corrupt schema: %v", err)
			}
			if _, err = db.Exec("INSERT INTO cache_meta (id, user_id, sequence) VALUES (1, ?, 1)", userID); err != nil {
				db.Close()
				t.Fatalf("populate corrupt fixture: %v", err)
			}
			if err = db.Close(); err != nil {
				t.Fatal(err)
			}
			before, err := os.ReadFile(dbPath)
			if err != nil {
				t.Fatal(err)
			}

			cache := newMessageCache()
			cache.reset(userID)
			cache.openStore(userID)
			defer cache.closeStore()
			if cache.store != nil {
				t.Fatal("corrupt v4 database was accepted")
			}
			if version := func() int {
				db, err := openSQLiteDB(dbPath)
				if err != nil {
					t.Fatalf("reopen corrupt database: %v", err)
				}
				defer db.Close()
				var version int
				if err := db.QueryRow("PRAGMA user_version").Scan(&version); err != nil {
					t.Fatalf("read version: %v", err)
				}
				return version
			}(); version != 4 {
				t.Fatalf("corrupt database version = %d, want it left at 4", version)
			}
			after, err := os.ReadFile(dbPath)
			if err != nil {
				t.Fatal(err)
			}
			if len(after) < len(before) {
				t.Fatalf("corrupt database shrank: %d -> %d bytes", len(before), len(after))
			}
		})
	}
}

// Helper to open a SQLite DB for test fixtures.
func openSQLiteDB(path string) (*sql.DB, error) {
	return sql.Open("sqlite3", encryptedSQLiteDSN(path))
}
