package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"sync"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"google.golang.org/protobuf/proto"
)

const cacheStoreSchemaVersion = 3

type cachedThreadAlias struct {
	threadID int64
	hybrid   bool
}

type cachedParticipantNickname struct {
	nickname string
	position int
}

type cachedEncryptedAttachment struct {
	name            string
	image           bool
	mediaType       whatsmeow.MediaType
	advertisedSize  uint64
	integral        []byte
	objectID        string
	serverMediaType string
}

type cachedEncryptedAttachmentSnapshot struct {
	cachedEncryptedAttachment
	position int
}

type cacheSnapshot struct {
	userID      int64
	sequence    uint64
	contacts    map[int64]string
	threads     map[int64]cachedThread
	aliases     map[int64]cachedThreadAlias
	nicknames   map[cachedParticipantNicknameKey]cachedParticipantNickname
	messages    map[messageRef]cachedMessage
	attachments map[encryptedAttachmentKey]cachedEncryptedAttachmentSnapshot
}

func newCacheSnapshot(userID int64) cacheSnapshot {
	return cacheSnapshot{
		userID:      userID,
		contacts:    make(map[int64]string),
		threads:     make(map[int64]cachedThread),
		aliases:     make(map[int64]cachedThreadAlias),
		nicknames:   make(map[cachedParticipantNicknameKey]cachedParticipantNickname),
		messages:    make(map[messageRef]cachedMessage),
		attachments: make(map[encryptedAttachmentKey]cachedEncryptedAttachmentSnapshot),
	}
}

func (s cacheSnapshot) clone() cacheSnapshot {
	cloned := newCacheSnapshot(s.userID)
	cloned.sequence = s.sequence
	for id, name := range s.contacts {
		cloned.contacts[id] = name
	}
	for id, thread := range s.threads {
		cloned.threads[id] = thread
	}
	for id, alias := range s.aliases {
		cloned.aliases[id] = alias
	}
	for key, nickname := range s.nicknames {
		cloned.nicknames[key] = nickname
	}
	for key, msg := range s.messages {
		cloned.messages[key] = cloneCachedMessage(msg)
	}
	for key, attachment := range s.attachments {
		attachment.integral = append([]byte(nil), attachment.integral...)
		cloned.attachments[key] = attachment
	}
	return cloned
}

type cacheStore struct {
	mu     sync.Mutex
	db     *sql.DB
	dbPath string
	userID int64
	last   cacheSnapshot
	loaded *cacheSnapshot
	closed bool
}

func cacheStorePath(configDir string, userID int64) string {
	return filepath.Join(configDir, "m-tui", "encrypted", strconv.FormatInt(userID, 10), "messages.db")
}

func secureCacheStoreDirectory(configDir string, userID int64) (string, error) {
	if userID <= 0 {
		return "", errors.New("invalid cache account")
	}
	current := configDir
	for _, part := range []string{"m-tui", "encrypted", strconv.FormatInt(userID, 10)} {
		current = filepath.Join(current, part)
		info, err := os.Lstat(current)
		if errors.Is(err, os.ErrNotExist) {
			if err = os.Mkdir(current, 0o700); err != nil && !errors.Is(err, os.ErrExist) {
				return "", errors.New("could not create cache directory")
			}
			info, err = os.Lstat(current)
		}
		if err != nil {
			return "", errors.New("could not inspect cache directory")
		}
		if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
			return "", errors.New("cache directory is not a real directory")
		}
		if err = restrictPath(current, 0o700); err != nil {
			return "", errors.New("could not secure cache directory")
		}
	}
	return current, nil
}

func inspectCacheStoreFile(path string) (bool, error) {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, errors.New("could not inspect cache file")
	}
	if !info.Mode().IsRegular() || info.Mode()&os.ModeSymlink != 0 {
		return false, errors.New("cache file is not a regular file")
	}
	return true, nil
}

func secureCacheStoreFile(path string) error {
	exists, err := inspectCacheStoreFile(path)
	if err != nil || !exists {
		return err
	}
	if err = restrictPath(path, 0o600); err != nil {
		return errors.New("could not secure cache file")
	}
	return nil
}

func checkCacheStoreFiles(dbPath string, secure bool) error {
	for _, path := range []string{dbPath, dbPath + "-wal", dbPath + "-shm"} {
		var err error
		if secure {
			err = secureCacheStoreFile(path)
		} else {
			_, err = inspectCacheStoreFile(path)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

func secureCacheStoreFiles(dbPath string) error {
	return checkCacheStoreFiles(dbPath, true)
}

func finishCacheRows(rows *sql.Rows) error {
	if err := rows.Err(); err != nil {
		_ = rows.Close()
		return err
	}
	return rows.Close()
}

func checkCacheStoreIntegrity(db *sql.DB) error {
	rows, err := db.Query("PRAGMA integrity_check")
	if err != nil {
		return errors.New("could not check cache database")
	}
	defer rows.Close()
	ok := false
	for rows.Next() {
		var result string
		if err = rows.Scan(&result); err != nil {
			return errors.New("could not read cache integrity result")
		}
		if result == "ok" {
			ok = true
		} else {
			return errors.New("cache database failed its integrity check")
		}
	}
	if err = rows.Err(); err != nil || !ok {
		return errors.New("cache database failed its integrity check")
	}
	return nil
}

const cacheStoreSchema = `
CREATE TABLE IF NOT EXISTS cache_meta (
	id INTEGER PRIMARY KEY CHECK (id = 1),
	user_id INTEGER NOT NULL,
	sequence INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
	id INTEGER PRIMARY KEY,
	name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS threads (
	id INTEGER PRIMARY KEY,
	lightspeed_id INTEGER NOT NULL,
	name TEXT NOT NULL,
	snippet TEXT NOT NULL,
	snippet_sender INTEGER NOT NULL,
	activity INTEGER NOT NULL,
	folder TEXT NOT NULL,
	thread_type INTEGER NOT NULL,
	encrypted INTEGER NOT NULL,
	group_hint INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS thread_aliases (
	lightspeed_id INTEGER PRIMARY KEY,
	thread_id INTEGER NOT NULL,
	hybrid INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS participant_nicknames (
	thread_id INTEGER NOT NULL,
	contact_id INTEGER NOT NULL,
	nickname TEXT NOT NULL,
	position INTEGER NOT NULL,
	PRIMARY KEY (thread_id, contact_id)
);
CREATE TABLE IF NOT EXISTS messages (
	thread_id INTEGER NOT NULL,
	id TEXT NOT NULL,
	offline_id TEXT NOT NULL,
	sender_id INTEGER NOT NULL,
	text TEXT NOT NULL,
	timestamp INTEGER NOT NULL,
	primary_sort INTEGER NOT NULL,
	secondary_sort INTEGER NOT NULL,
	sequence INTEGER NOT NULL,
	from_me INTEGER NOT NULL,
	local INTEGER NOT NULL,
	attachment_ids TEXT NOT NULL,
	reply_to TEXT NOT NULL DEFAULT '',
	reactions TEXT NOT NULL DEFAULT 'null',
	unsent INTEGER NOT NULL DEFAULT 0,
	PRIMARY KEY (thread_id, id)
);
CREATE TABLE IF NOT EXISTS encrypted_attachments (
	thread_id INTEGER NOT NULL,
	message_id TEXT NOT NULL,
	name TEXT NOT NULL,
	image INTEGER NOT NULL,
	media_type TEXT NOT NULL,
	advertised_size INTEGER NOT NULL,
	integral BLOB NOT NULL,
	position INTEGER NOT NULL,
	object_id TEXT NOT NULL DEFAULT '',
	server_media_type TEXT NOT NULL DEFAULT '',
	PRIMARY KEY (thread_id, message_id)
);
`

func validateCacheStoreV1Schema(db *sql.DB) error {
	for _, table := range []string{
		"cache_meta", "contacts", "threads", "thread_aliases", "participant_nicknames", "messages", "encrypted_attachments",
	} {
		var count int
		if err := db.QueryRow("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = ?", table).Scan(&count); err != nil || count != 1 {
			return errors.New("invalid version 1 cache schema")
		}
	}
	rows, err := db.Query("PRAGMA table_info(messages)")
	if err != nil {
		return errors.New("invalid version 1 cache schema")
	}
	columns := make(map[string]bool)
	for rows.Next() {
		var position int
		var name, columnType string
		var notNull, primaryKey int
		var defaultValue any
		if err = rows.Scan(&position, &name, &columnType, &notNull, &defaultValue, &primaryKey); err != nil {
			rows.Close()
			return errors.New("invalid version 1 cache schema")
		}
		columns[name] = true
	}
	if err = finishCacheRows(rows); err != nil {
		return errors.New("invalid version 1 cache schema")
	}
	for _, column := range []string{
		"thread_id", "id", "offline_id", "sender_id", "text", "timestamp", "primary_sort",
		"secondary_sort", "sequence", "from_me", "local", "attachment_ids",
	} {
		if !columns[column] {
			return errors.New("invalid version 1 cache schema")
		}
	}
	return nil
}

func validateCacheStoreV2Schema(db *sql.DB) error {
	for _, table := range []string{
		"cache_meta", "contacts", "threads", "thread_aliases", "participant_nicknames", "messages", "encrypted_attachments",
	} {
		var count int
		if err := db.QueryRow("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = ?", table).Scan(&count); err != nil || count != 1 {
			return errors.New("invalid version 2 cache schema")
		}
	}
	rows, err := db.Query("PRAGMA table_info(encrypted_attachments)")
	if err != nil {
		return errors.New("invalid version 2 cache schema")
	}
	columns := make(map[string]bool)
	for rows.Next() {
		var position int
		var name, columnType string
		var notNull, primaryKey int
		var defaultValue any
		if err = rows.Scan(&position, &name, &columnType, &notNull, &defaultValue, &primaryKey); err != nil {
			rows.Close()
			return errors.New("invalid version 2 cache schema")
		}
		columns[name] = true
	}
	if err = finishCacheRows(rows); err != nil {
		return errors.New("invalid version 2 cache schema")
	}
	for _, column := range []string{
		"thread_id", "message_id", "name", "image", "media_type", "advertised_size", "integral", "position",
	} {
		if !columns[column] {
			return errors.New("invalid version 2 cache schema")
		}
	}
	if columns["object_id"] || columns["server_media_type"] {
		return errors.New("invalid version 2 cache schema")
	}
	return nil
}

func migrateCacheStoreV2ToV3(db *sql.DB) error {
	if err := validateCacheStoreV2Schema(db); err != nil {
		return err
	}
	tx, err := db.Begin()
	if err != nil {
		return errors.New("could not begin cache migration")
	}
	defer tx.Rollback()
	var version int
	if err = tx.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != 2 {
		return errors.New("cache schema changed during migration")
	}
	rows, err := tx.Query("PRAGMA table_info(encrypted_attachments)")
	if err != nil {
		return errors.New("could not inspect cache migration")
	}
	columns := make(map[string]bool)
	for rows.Next() {
		var position int
		var name, columnType string
		var notNull, primaryKey int
		var defaultValue any
		if err = rows.Scan(&position, &name, &columnType, &notNull, &defaultValue, &primaryKey); err != nil {
			rows.Close()
			return errors.New("could not inspect cache migration")
		}
		columns[name] = true
	}
	if err = finishCacheRows(rows); err != nil {
		return errors.New("could not inspect cache migration")
	}
	for _, migration := range []struct {
		name       string
		definition string
	}{
		{name: "object_id", definition: "TEXT NOT NULL DEFAULT ''"},
		{name: "server_media_type", definition: "TEXT NOT NULL DEFAULT ''"},
	} {
		if columns[migration.name] {
			continue
		}
		if _, err = tx.Exec("ALTER TABLE encrypted_attachments ADD COLUMN " + migration.name + " " + migration.definition); err != nil {
			return errors.New("could not migrate cache attachments")
		}
	}
	if _, err = tx.Exec(fmt.Sprintf("PRAGMA user_version = %d", cacheStoreSchemaVersion)); err != nil {
		return errors.New("could not version migrated cache schema")
	}
	if err = tx.Commit(); err != nil {
		return errors.New("could not commit cache migration")
	}
	return nil
}

func migrateCacheStoreV1ToV2(db *sql.DB) error {
	if err := validateCacheStoreV1Schema(db); err != nil {
		return err
	}
	tx, err := db.Begin()
	if err != nil {
		return errors.New("could not begin cache migration")
	}
	defer tx.Rollback()
	var version int
	if err = tx.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != 1 {
		return errors.New("cache schema changed during migration")
	}
	rows, err := tx.Query("PRAGMA table_info(messages)")
	if err != nil {
		return errors.New("could not inspect cache migration")
	}
	columns := make(map[string]bool)
	for rows.Next() {
		var position int
		var name, columnType string
		var notNull, primaryKey int
		var defaultValue any
		if err = rows.Scan(&position, &name, &columnType, &notNull, &defaultValue, &primaryKey); err != nil {
			rows.Close()
			return errors.New("could not inspect cache migration")
		}
		columns[name] = true
	}
	if err = finishCacheRows(rows); err != nil {
		return errors.New("could not inspect cache migration")
	}
	for _, migration := range []struct {
		name       string
		definition string
	}{
		{name: "reply_to", definition: "TEXT NOT NULL DEFAULT ''"},
		{name: "reactions", definition: "TEXT NOT NULL DEFAULT 'null'"},
		{name: "unsent", definition: "INTEGER NOT NULL DEFAULT 0"},
	} {
		if columns[migration.name] {
			continue
		}
		if _, err = tx.Exec("ALTER TABLE messages ADD COLUMN " + migration.name + " " + migration.definition); err != nil {
			return errors.New("could not migrate cache messages")
		}
	}
	if _, err = tx.Exec("PRAGMA user_version = 2"); err != nil {
		return errors.New("could not version migrated cache schema")
	}
	if err = tx.Commit(); err != nil {
		return errors.New("could not commit cache migration")
	}
	return nil
}

func initializeCacheStoreSchema(db *sql.DB, userID int64) error {
	tx, err := db.Begin()
	if err != nil {
		return errors.New("could not begin cache initialization")
	}
	defer tx.Rollback()
	if _, err = tx.Exec(cacheStoreSchema); err != nil {
		return errors.New("could not initialize cache schema")
	}
	if _, err = tx.Exec(fmt.Sprintf("PRAGMA user_version = %d", cacheStoreSchemaVersion)); err != nil {
		return errors.New("could not version cache schema")
	}
	if _, err = tx.Exec("INSERT INTO cache_meta (id, user_id, sequence) VALUES (1, ?, 0)", userID); err != nil {
		return errors.New("could not initialize cache metadata")
	}
	if err = tx.Commit(); err != nil {
		return errors.New("could not commit cache initialization")
	}
	return nil
}

func openCacheStore(userID int64) (*cacheStore, error) {
	configDir, err := configHome()
	if err != nil {
		return nil, errors.New("could not find user config directory")
	}
	accountDir, err := secureCacheStoreDirectory(configDir, userID)
	if err != nil {
		return nil, err
	}
	dbPath := filepath.Join(accountDir, "messages.db")
	if err = checkCacheStoreFiles(dbPath, false); err != nil {
		return nil, err
	}

	db, err := sql.Open("sqlite3", encryptedSQLiteDSN(dbPath))
	if err != nil {
		return nil, errors.New("could not open cache database")
	}
	db.SetMaxOpenConns(1)
	closeWithError := func(err error) (*cacheStore, error) {
		_ = db.Close()
		return nil, err
	}
	if err = db.Ping(); err != nil {
		return closeWithError(errors.New("could not open cache database"))
	}
	var version int
	if err = db.QueryRow("PRAGMA user_version").Scan(&version); err != nil {
		return closeWithError(errors.New("could not read cache schema version"))
	}
	if version != 0 && version != 1 && version != 2 && version != cacheStoreSchemaVersion {
		return closeWithError(errors.New("unsupported cache schema version"))
	}
	var tableCount int
	if err = db.QueryRow("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").Scan(&tableCount); err != nil {
		return closeWithError(errors.New("could not inspect cache schema"))
	}
	if version == 0 && tableCount != 0 {
		return closeWithError(errors.New("unversioned cache database is not empty"))
	}
	switch version {
	case 0:
		if err = initializeCacheStoreSchema(db, userID); err != nil {
			return closeWithError(err)
		}
	case 1:
		if err = checkCacheStoreIntegrity(db); err != nil {
			return closeWithError(err)
		}
		if err = migrateCacheStoreV1ToV2(db); err != nil {
			return closeWithError(err)
		}
		if err = migrateCacheStoreV2ToV3(db); err != nil {
			return closeWithError(err)
		}
	case 2:
		if err = checkCacheStoreIntegrity(db); err != nil {
			return closeWithError(err)
		}
		if err = migrateCacheStoreV2ToV3(db); err != nil {
			return closeWithError(err)
		}
	default:
		if err = checkCacheStoreIntegrity(db); err != nil {
			return closeWithError(err)
		}
	}
	if err = checkCacheStoreIntegrity(db); err != nil {
		return closeWithError(err)
	}
	store := &cacheStore{db: db, dbPath: dbPath, userID: userID}
	if _, err = store.load(); err != nil {
		return closeWithError(errors.New("could not load cache database"))
	}
	if err = secureCacheStoreFiles(dbPath); err != nil {
		return closeWithError(err)
	}
	return store, nil
}

func cacheUint64(value uint64) (int64, error) {
	if value > math.MaxInt64 {
		return 0, errors.New("cache integer is too large")
	}
	return int64(value), nil
}

func (s *cacheStore) load() (cacheSnapshot, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed || s.db == nil {
		return cacheSnapshot{}, errors.New("cache store is closed")
	}
	if s.loaded != nil {
		return s.loaded.clone(), nil
	}
	snapshot := newCacheSnapshot(s.userID)
	var storedUserID int64
	var sequence int64
	if err := s.db.QueryRow("SELECT user_id, sequence FROM cache_meta WHERE id = 1").Scan(&storedUserID, &sequence); err != nil {
		return cacheSnapshot{}, errors.New("could not load cache metadata")
	}
	if storedUserID != s.userID || sequence < 0 {
		return cacheSnapshot{}, errors.New("cache account metadata is invalid")
	}
	snapshot.sequence = uint64(sequence)

	rows, err := s.db.Query("SELECT id, name FROM contacts")
	if err != nil {
		return cacheSnapshot{}, errors.New("could not load cache contacts")
	}
	for rows.Next() {
		var id int64
		var name string
		if err = rows.Scan(&id, &name); err != nil || id <= 0 || name == "" {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached contact")
		}
		snapshot.contacts[id] = name
	}
	if err = finishCacheRows(rows); err != nil {
		return cacheSnapshot{}, errors.New("could not finish loading contacts")
	}

	rows, err = s.db.Query(`SELECT id, lightspeed_id, name, snippet, snippet_sender, activity, folder,
		thread_type, encrypted, group_hint FROM threads`)
	if err != nil {
		return cacheSnapshot{}, errors.New("could not load cached threads")
	}
	for rows.Next() {
		var thread cachedThread
		var threadType int64
		if err = rows.Scan(&thread.id, &thread.lightspeedID, &thread.name, &thread.snippet,
			&thread.snippetSender, &thread.activity, &thread.folder, &threadType,
			&thread.encrypted, &thread.groupHint); err != nil || thread.id == 0 {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached thread")
		}
		thread.threadType = table.ThreadType(threadType)
		snapshot.threads[thread.id] = thread
	}
	if err = finishCacheRows(rows); err != nil {
		return cacheSnapshot{}, errors.New("could not finish loading threads")
	}

	rows, err = s.db.Query("SELECT lightspeed_id, thread_id, hybrid FROM thread_aliases")
	if err != nil {
		return cacheSnapshot{}, errors.New("could not load cached aliases")
	}
	for rows.Next() {
		var lightspeedID int64
		var alias cachedThreadAlias
		if err = rows.Scan(&lightspeedID, &alias.threadID, &alias.hybrid); err != nil || lightspeedID <= 0 || alias.threadID <= 0 {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached alias")
		}
		snapshot.aliases[lightspeedID] = alias
	}
	if err = finishCacheRows(rows); err != nil {
		return cacheSnapshot{}, errors.New("could not finish loading aliases")
	}

	rows, err = s.db.Query("SELECT thread_id, contact_id, nickname, position FROM participant_nicknames")
	if err != nil {
		return cacheSnapshot{}, errors.New("could not load cached nicknames")
	}
	for rows.Next() {
		var key cachedParticipantNicknameKey
		var nickname cachedParticipantNickname
		if err = rows.Scan(&key.threadID, &key.contactID, &nickname.nickname, &nickname.position); err != nil ||
			key.threadID <= 0 || key.contactID <= 0 || nickname.nickname == "" || nickname.position < 0 {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached nickname")
		}
		snapshot.nicknames[key] = nickname
	}
	if err = finishCacheRows(rows); err != nil {
		return cacheSnapshot{}, errors.New("could not finish loading nicknames")
	}

	rows, err = s.db.Query(`SELECT thread_id, id, offline_id, sender_id, text, timestamp, primary_sort,
		secondary_sort, sequence, from_me, local, attachment_ids, reply_to, reactions, unsent FROM messages`)
	if err != nil {
		return cacheSnapshot{}, errors.New("could not load cached messages")
	}
	for rows.Next() {
		var key messageRef
		var msg cachedMessage
		var msgSequence int64
		var attachmentJSON, reactionJSON []byte
		if err = rows.Scan(&key.threadID, &msg.id, &msg.offlineID, &msg.senderID, &msg.text,
			&msg.timestamp, &msg.primary, &msg.secondary, &msgSequence, &msg.fromMe, &msg.local,
			&attachmentJSON, &msg.replyTo, &reactionJSON, &msg.unsent); err != nil {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached message")
		}
		key.id = msg.id
		msg.threadID = key.threadID
		if key.threadID == 0 || msg.id == "" || msgSequence < 0 {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached message")
		}
		msg.attachmentIDs, msg.attachmentMetadata, err = unmarshalCachedAttachmentIDs(attachmentJSON)
		if err != nil {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached message attachments")
		}
		msg.reactions, err = unmarshalCachedReactions(reactionJSON)
		if err != nil {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached message reactions")
		}
		msg.sequence = uint64(msgSequence)
		snapshot.messages[key] = msg
	}
	if err = finishCacheRows(rows); err != nil {
		return cacheSnapshot{}, errors.New("could not finish loading messages")
	}

	rows, err = s.db.Query(`SELECT thread_id, message_id, name, image, media_type, advertised_size,
		integral, position, object_id, server_media_type FROM encrypted_attachments`)
	if err != nil {
		return cacheSnapshot{}, errors.New("could not load cached attachments")
	}
	for rows.Next() {
		var key encryptedAttachmentKey
		var attachment cachedEncryptedAttachmentSnapshot
		var mediaType string
		var advertisedSize int64
		if err = rows.Scan(&key.threadID, &key.messageID, &attachment.name, &attachment.image,
			&mediaType, &advertisedSize, &attachment.integral, &attachment.position,
			&attachment.objectID, &attachment.serverMediaType); err != nil {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached attachment")
		}
		attachment.mediaType = whatsmeow.MediaType(mediaType)
		integral := &waMediaTransport.WAMediaTransport_Integral{}
		if key.threadID <= 0 || key.messageID == "" || mediaType == "" || advertisedSize < 0 ||
			uint64(advertisedSize) > uint64(maxMediaSize) || attachment.position < 0 || len(attachment.integral) == 0 ||
			proto.Unmarshal(attachment.integral, integral) != nil {
			rows.Close()
			return cacheSnapshot{}, errors.New("invalid cached attachment")
		}
		attachment.advertisedSize = uint64(advertisedSize)
		snapshot.attachments[key] = attachment
	}
	if err = finishCacheRows(rows); err != nil {
		return cacheSnapshot{}, errors.New("could not finish loading attachments")
	}
	s.last = snapshot.clone()
	loaded := snapshot.clone()
	s.loaded = &loaded
	return snapshot, nil
}

type cachedAttachmentIDsPayload struct {
	IDs      []string                            `json:"ids"`
	Metadata map[string]cachedAttachmentMetadata `json:"metadata,omitempty"`
}

func marshalCachedAttachmentIDs(msg cachedMessage) ([]byte, error) {
	if len(msg.attachmentMetadata) == 0 {
		return json.Marshal(msg.attachmentIDs)
	}
	return json.Marshal(cachedAttachmentIDsPayload{IDs: msg.attachmentIDs, Metadata: msg.attachmentMetadata})
}

func unmarshalCachedAttachmentIDs(data []byte) ([]string, map[string]cachedAttachmentMetadata, error) {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) > 0 && trimmed[0] == '[' {
		var ids []string
		if err := json.Unmarshal(trimmed, &ids); err != nil {
			return nil, nil, err
		}
		return ids, nil, nil
	}
	var payload cachedAttachmentIDsPayload
	if err := json.Unmarshal(trimmed, &payload); err != nil {
		return nil, nil, err
	}
	ids := make(map[string]struct{}, len(payload.IDs))
	for _, id := range payload.IDs {
		ids[id] = struct{}{}
	}
	for id, metadata := range payload.Metadata {
		if _, ok := ids[id]; !ok || id == "" || metadata.Size < 0 || normalizeAttachmentKind(metadata.Kind) != metadata.Kind {
			return nil, nil, errors.New("invalid cached attachment metadata")
		}
	}
	if len(payload.Metadata) == 0 {
		payload.Metadata = nil
	}
	return payload.IDs, payload.Metadata, nil
}

type cachedReactionRow struct {
	SenderID  int64  `json:"sender_id"`
	Emoji     string `json:"emoji"`
	Timestamp int64  `json:"timestamp"`
}

func marshalCachedReactions(reactions map[int64]cachedReaction) ([]byte, error) {
	if reactions == nil {
		return []byte("null"), nil
	}
	rows := make([]cachedReactionRow, 0, len(reactions))
	for senderID, reaction := range reactions {
		if senderID <= 0 || reaction.timestamp < 0 {
			return nil, errors.New("invalid cached reaction")
		}
		rows = append(rows, cachedReactionRow{SenderID: senderID, Emoji: reaction.emoji, Timestamp: reaction.timestamp})
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].SenderID < rows[j].SenderID })
	return json.Marshal(rows)
}

func unmarshalCachedReactions(data []byte) (map[int64]cachedReaction, error) {
	var rows []cachedReactionRow
	if err := json.Unmarshal(data, &rows); err != nil {
		return nil, err
	}
	if rows == nil {
		return nil, nil
	}
	reactions := make(map[int64]cachedReaction, len(rows))
	for _, row := range rows {
		if row.SenderID <= 0 || row.Timestamp < 0 {
			return nil, errors.New("invalid cached reaction")
		}
		if _, exists := reactions[row.SenderID]; exists {
			return nil, errors.New("duplicate cached reaction sender")
		}
		reactions[row.SenderID] = cachedReaction{emoji: row.Emoji, timestamp: row.Timestamp}
	}
	return reactions, nil
}

func cachedMessagesEqual(a, b cachedMessage) bool {
	if a.id != b.id || a.offlineID != b.offlineID || a.threadID != b.threadID ||
		a.senderID != b.senderID || a.text != b.text || a.timestamp != b.timestamp ||
		a.primary != b.primary || a.secondary != b.secondary || a.sequence != b.sequence ||
		a.fromMe != b.fromMe || a.local != b.local || a.replyTo != b.replyTo || a.unsent != b.unsent ||
		len(a.attachmentIDs) != len(b.attachmentIDs) || !cachedAttachmentMetadataEqual(a.attachmentMetadata, b.attachmentMetadata) ||
		!cachedReactionsEqual(a.reactions, b.reactions) {
		return false
	}
	for i := range a.attachmentIDs {
		if a.attachmentIDs[i] != b.attachmentIDs[i] {
			return false
		}
	}
	return (a.attachmentIDs == nil) == (b.attachmentIDs == nil)
}

func cachedAttachmentsEqual(a, b cachedEncryptedAttachmentSnapshot) bool {
	if a.name != b.name || a.image != b.image || a.mediaType != b.mediaType ||
		a.advertisedSize != b.advertisedSize || a.position != b.position || len(a.integral) != len(b.integral) ||
		a.objectID != b.objectID || a.serverMediaType != b.serverMediaType {
		return false
	}
	for i := range a.integral {
		if a.integral[i] != b.integral[i] {
			return false
		}
	}
	return true
}

func (s *cacheStore) apply(snapshot cacheSnapshot) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed || s.db == nil {
		return errors.New("cache store is closed")
	}
	if snapshot.userID != s.userID {
		return errors.New("cache account changed")
	}
	if err := checkCacheStoreFiles(s.dbPath, false); err != nil {
		return err
	}
	sequence, err := cacheUint64(snapshot.sequence)
	if err != nil {
		return err
	}
	tx, err := s.db.Begin()
	if err != nil {
		return errors.New("could not begin cache transaction")
	}
	defer tx.Rollback()
	if s.last.userID != snapshot.userID || s.last.sequence != snapshot.sequence {
		if _, err = tx.Exec("UPDATE cache_meta SET user_id = ?, sequence = ? WHERE id = 1", snapshot.userID, sequence); err != nil {
			return errors.New("could not save cache metadata")
		}
	}
	for id := range s.last.contacts {
		if _, ok := snapshot.contacts[id]; !ok {
			if _, err = tx.Exec("DELETE FROM contacts WHERE id = ?", id); err != nil {
				return errors.New("could not delete cached contact")
			}
		}
	}
	for id, name := range snapshot.contacts {
		if previous, ok := s.last.contacts[id]; !ok || previous != name {
			if _, err = tx.Exec(`INSERT INTO contacts (id, name) VALUES (?, ?)
				ON CONFLICT(id) DO UPDATE SET name = excluded.name`, id, name); err != nil {
				return errors.New("could not save cached contact")
			}
		}
	}
	for id := range s.last.threads {
		if _, ok := snapshot.threads[id]; !ok {
			if _, err = tx.Exec("DELETE FROM threads WHERE id = ?", id); err != nil {
				return errors.New("could not delete cached thread")
			}
		}
	}
	for id, thread := range snapshot.threads {
		if previous, ok := s.last.threads[id]; !ok || previous != thread {
			if _, err = tx.Exec(`INSERT INTO threads (id, lightspeed_id, name, snippet, snippet_sender,
				activity, folder, thread_type, encrypted, group_hint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(id) DO UPDATE SET lightspeed_id = excluded.lightspeed_id, name = excluded.name,
				snippet = excluded.snippet, snippet_sender = excluded.snippet_sender, activity = excluded.activity,
				folder = excluded.folder, thread_type = excluded.thread_type, encrypted = excluded.encrypted,
				group_hint = excluded.group_hint`, thread.id, thread.lightspeedID, thread.name, thread.snippet,
				thread.snippetSender, thread.activity, thread.folder, int64(thread.threadType), thread.encrypted, thread.groupHint); err != nil {
				return errors.New("could not save cached thread")
			}
		}
	}
	for id := range s.last.aliases {
		if _, ok := snapshot.aliases[id]; !ok {
			if _, err = tx.Exec("DELETE FROM thread_aliases WHERE lightspeed_id = ?", id); err != nil {
				return errors.New("could not delete cached alias")
			}
		}
	}
	for id, alias := range snapshot.aliases {
		if previous, ok := s.last.aliases[id]; !ok || previous != alias {
			if _, err = tx.Exec(`INSERT INTO thread_aliases (lightspeed_id, thread_id, hybrid) VALUES (?, ?, ?)
				ON CONFLICT(lightspeed_id) DO UPDATE SET thread_id = excluded.thread_id, hybrid = excluded.hybrid`,
				id, alias.threadID, alias.hybrid); err != nil {
				return errors.New("could not save cached alias")
			}
		}
	}
	for key := range s.last.nicknames {
		if _, ok := snapshot.nicknames[key]; !ok {
			if _, err = tx.Exec("DELETE FROM participant_nicknames WHERE thread_id = ? AND contact_id = ?", key.threadID, key.contactID); err != nil {
				return errors.New("could not delete cached nickname")
			}
		}
	}
	for key, nickname := range snapshot.nicknames {
		if previous, ok := s.last.nicknames[key]; !ok || previous != nickname {
			if _, err = tx.Exec(`INSERT INTO participant_nicknames (thread_id, contact_id, nickname, position)
				VALUES (?, ?, ?, ?) ON CONFLICT(thread_id, contact_id) DO UPDATE SET
				nickname = excluded.nickname, position = excluded.position`, key.threadID, key.contactID,
				nickname.nickname, nickname.position); err != nil {
				return errors.New("could not save cached nickname")
			}
		}
	}
	for key := range s.last.messages {
		if _, ok := snapshot.messages[key]; !ok {
			if _, err = tx.Exec("DELETE FROM messages WHERE thread_id = ? AND id = ?", key.threadID, key.id); err != nil {
				return errors.New("could not delete cached message")
			}
		}
	}
	for key, msg := range snapshot.messages {
		previous, exists := s.last.messages[key]
		if exists && cachedMessagesEqual(previous, msg) {
			continue
		}
		msgSequence, sequenceErr := cacheUint64(msg.sequence)
		if sequenceErr != nil {
			return sequenceErr
		}
		attachmentJSON, marshalErr := marshalCachedAttachmentIDs(msg)
		if marshalErr != nil {
			return errors.New("could not encode cached attachment IDs")
		}
		reactionJSON, marshalErr := marshalCachedReactions(msg.reactions)
		if marshalErr != nil {
			return errors.New("could not encode cached reactions")
		}
		if _, err = tx.Exec(`INSERT INTO messages (thread_id, id, offline_id, sender_id, text, timestamp,
			primary_sort, secondary_sort, sequence, from_me, local, attachment_ids, reply_to, reactions, unsent)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(thread_id, id) DO UPDATE SET offline_id = excluded.offline_id, sender_id = excluded.sender_id,
			text = excluded.text, timestamp = excluded.timestamp, primary_sort = excluded.primary_sort,
			secondary_sort = excluded.secondary_sort, sequence = excluded.sequence, from_me = excluded.from_me,
			local = excluded.local, attachment_ids = excluded.attachment_ids, reply_to = excluded.reply_to,
			reactions = excluded.reactions, unsent = excluded.unsent`, key.threadID, msg.id, msg.offlineID,
			msg.senderID, msg.text, msg.timestamp, msg.primary, msg.secondary, msgSequence, msg.fromMe, msg.local,
			string(attachmentJSON), msg.replyTo, string(reactionJSON), msg.unsent); err != nil {
			return errors.New("could not save cached message")
		}
	}
	for key := range s.last.attachments {
		if _, ok := snapshot.attachments[key]; !ok {
			if _, err = tx.Exec("DELETE FROM encrypted_attachments WHERE thread_id = ? AND message_id = ?", key.threadID, key.messageID); err != nil {
				return errors.New("could not delete cached attachment")
			}
		}
	}
	for key, attachment := range snapshot.attachments {
		previous, exists := s.last.attachments[key]
		if exists && cachedAttachmentsEqual(previous, attachment) {
			continue
		}
		advertisedSize, sizeErr := cacheUint64(attachment.advertisedSize)
		if sizeErr != nil || attachment.mediaType == "" || len(attachment.integral) == 0 {
			return errors.New("invalid encrypted attachment snapshot")
		}
		if _, err = tx.Exec(`INSERT INTO encrypted_attachments (thread_id, message_id, name, image, media_type,
			advertised_size, integral, position, object_id, server_media_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(thread_id, message_id) DO UPDATE SET name = excluded.name, image = excluded.image,
			media_type = excluded.media_type, advertised_size = excluded.advertised_size,
			integral = excluded.integral, position = excluded.position,
			object_id = excluded.object_id, server_media_type = excluded.server_media_type`, key.threadID, key.messageID, attachment.name,
			attachment.image, string(attachment.mediaType), advertisedSize, attachment.integral, attachment.position,
			attachment.objectID, attachment.serverMediaType); err != nil {
			return errors.New("could not save cached attachment")
		}
	}
	if err = tx.Commit(); err != nil {
		return errors.New("could not commit cache transaction")
	}
	s.last = snapshot.clone()
	s.loaded = nil
	return secureCacheStoreFiles(s.dbPath)
}

func (s *cacheStore) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil
	}
	s.closed = true
	s.loaded = nil
	if s.db == nil {
		return nil
	}
	err := s.db.Close()
	s.db = nil
	return err
}

func (c *messageCache) snapshot() cacheSnapshot {
	c.mu.RLock()
	defer c.mu.RUnlock()
	snapshot := newCacheSnapshot(c.selfID)
	snapshot.sequence = c.sequence
	for id, name := range c.contacts {
		snapshot.contacts[id] = name
	}
	for id, thread := range c.threads {
		if thread != nil {
			snapshot.threads[id] = *thread
		}
	}
	for id, threadID := range c.threadAliases {
		_, hybrid := c.hybridThreadAliases[id]
		snapshot.aliases[id] = cachedThreadAlias{threadID: threadID, hybrid: hybrid}
	}
	orderedNicknames := make([]cachedParticipantNicknameKey, 0, len(c.participantNicknames))
	seenNicknames := make(map[cachedParticipantNicknameKey]struct{}, len(c.participantNicknames))
	for _, key := range c.participantNicknameOrder {
		if _, ok := c.participantNicknames[key]; !ok {
			continue
		}
		if _, duplicate := seenNicknames[key]; duplicate {
			continue
		}
		seenNicknames[key] = struct{}{}
		orderedNicknames = append(orderedNicknames, key)
	}
	remainingNicknames := make([]cachedParticipantNicknameKey, 0)
	for key := range c.participantNicknames {
		if _, ok := seenNicknames[key]; !ok {
			remainingNicknames = append(remainingNicknames, key)
		}
	}
	sort.Slice(remainingNicknames, func(i, j int) bool {
		if remainingNicknames[i].threadID != remainingNicknames[j].threadID {
			return remainingNicknames[i].threadID < remainingNicknames[j].threadID
		}
		return remainingNicknames[i].contactID < remainingNicknames[j].contactID
	})
	orderedNicknames = append(orderedNicknames, remainingNicknames...)
	for position, key := range orderedNicknames {
		snapshot.nicknames[key] = cachedParticipantNickname{nickname: c.participantNicknames[key], position: position}
	}
	for threadID := range c.messagesByThread {
		ordered := c.sortedMessagesLocked(threadID)
		if c.historyThreads[threadID] && len(ordered) > maxStoredHistoryMessages {
			ordered = ordered[len(ordered)-maxStoredHistoryMessages:]
		}
		for _, msg := range ordered {
			if msg == nil {
				continue
			}
			cloned := cloneCachedMessage(*msg)
			snapshot.messages[messageRef{threadID: threadID, id: msg.id}] = cloned
		}
	}
	orderedAttachments := make([]encryptedAttachmentKey, 0, len(c.encryptedAttachments))
	seenAttachments := make(map[encryptedAttachmentKey]struct{}, len(c.encryptedAttachments))
	for _, key := range c.encryptedAttachmentOrder {
		if _, ok := c.encryptedAttachments[key]; !ok {
			continue
		}
		if _, duplicate := seenAttachments[key]; duplicate {
			continue
		}
		seenAttachments[key] = struct{}{}
		orderedAttachments = append(orderedAttachments, key)
	}
	remainingAttachments := make([]encryptedAttachmentKey, 0)
	for key := range c.encryptedAttachments {
		if _, ok := seenAttachments[key]; !ok {
			remainingAttachments = append(remainingAttachments, key)
		}
	}
	sort.Slice(remainingAttachments, func(i, j int) bool {
		if remainingAttachments[i].threadID != remainingAttachments[j].threadID {
			return remainingAttachments[i].threadID < remainingAttachments[j].threadID
		}
		return remainingAttachments[i].messageID < remainingAttachments[j].messageID
	})
	orderedAttachments = append(orderedAttachments, remainingAttachments...)
	for _, key := range orderedAttachments {
		if _, persisted := snapshot.messages[messageRef{threadID: key.threadID, id: key.messageID}]; !persisted {
			continue
		}
		attachment := c.encryptedAttachments[key]
		attachment.integral = append([]byte(nil), attachment.integral...)
		snapshot.attachments[key] = cachedEncryptedAttachmentSnapshot{
			cachedEncryptedAttachment: attachment,
			position:                  len(snapshot.attachments),
		}
	}
	return snapshot
}

func (c *messageCache) boundRestoredRegularAttachmentIDsLocked() {
	normalTotal := 0
	historyTotals := make(map[int64]int)
	ordered := make([]*cachedMessage, 0)
	for threadID, messages := range c.messagesByThread {
		for _, msg := range messages {
			if c.historyThreads[threadID] {
				historyTotals[threadID] += len(msg.attachmentIDs)
			} else {
				normalTotal += len(msg.attachmentIDs)
			}
			ordered = append(ordered, msg)
		}
	}
	normalExcess := max(normalTotal-maxCachedAttachments, 0)
	historyExcess := make(map[int64]int)
	for threadID, total := range historyTotals {
		if excess := total - maxHistoryCachedAttachments; excess > 0 {
			historyExcess[threadID] = excess
		}
	}
	if normalExcess == 0 && len(historyExcess) == 0 {
		return
	}
	sort.Slice(ordered, func(i, j int) bool { return messageLess(ordered[i], ordered[j]) })
	for _, msg := range ordered {
		excess := historyExcess[msg.threadID]
		if !c.historyThreads[msg.threadID] {
			excess = normalExcess
		}
		hadAttachments := len(msg.attachmentIDs) > 0
		for len(msg.attachmentIDs) > 0 && excess > 0 {
			removedID := msg.attachmentIDs[0]
			msg.attachmentIDs = msg.attachmentIDs[1:]
			delete(msg.attachmentMetadata, removedID)
			excess--
			if c.historyThreads[msg.threadID] {
				historyExcess[msg.threadID]--
			} else {
				normalExcess--
			}
		}
		if hadAttachments && msg.text == "" && len(msg.attachmentIDs) == 0 {
			c.removeMessageLocked(msg.threadID, msg.id)
		}
	}
}

func (c *messageCache) restoreSnapshotLocked(snapshot cacheSnapshot) {
	c.selfID = snapshot.userID
	c.historyThreads = make(map[int64]bool)
	c.activeHistoryIngest = nil
	c.pendingReactions = make(map[pendingReactionKey]pendingReaction)
	c.pendingReactionOrder = nil
	c.contacts = make(map[int64]string, len(snapshot.contacts))
	for id, name := range snapshot.contacts {
		c.contacts[id] = name
	}
	c.threads = make(map[int64]*cachedThread, len(snapshot.threads))
	for id, thread := range snapshot.threads {
		cloned := thread
		c.threads[id] = &cloned
	}
	c.threadAliases = make(map[int64]int64, len(snapshot.aliases))
	c.hybridThreadAliases = make(map[int64]int64)
	for id, alias := range snapshot.aliases {
		c.threadAliases[id] = alias.threadID
		if alias.hybrid {
			c.hybridThreadAliases[id] = alias.threadID
		}
	}
	c.messagesByThread = make(map[int64]map[string]*cachedMessage)
	orderedMessages := make([]cachedMessage, 0, len(snapshot.messages))
	for _, msg := range snapshot.messages {
		orderedMessages = append(orderedMessages, msg)
	}
	sort.Slice(orderedMessages, func(i, j int) bool {
		if orderedMessages[i].sequence != orderedMessages[j].sequence {
			return orderedMessages[i].sequence < orderedMessages[j].sequence
		}
		if orderedMessages[i].threadID != orderedMessages[j].threadID {
			return orderedMessages[i].threadID < orderedMessages[j].threadID
		}
		return orderedMessages[i].id < orderedMessages[j].id
	})
	var maxSequence uint64
	for _, msg := range orderedMessages {
		cloned := cloneCachedMessage(msg)
		if c.messagesByThread[cloned.threadID] == nil {
			c.messagesByThread[cloned.threadID] = make(map[string]*cachedMessage)
		}
		c.messagesByThread[cloned.threadID][cloned.id] = &cloned
		if cloned.sequence > maxSequence {
			maxSequence = cloned.sequence
		}
	}
	restoredMessageCounts := make(map[int64]int)
	for key := range snapshot.messages {
		restoredMessageCounts[key.threadID]++
	}
	for threadID, count := range restoredMessageCounts {
		if count > maxCachedMessages {
			c.historyThreads[threadID] = true
		}
	}
	for threadID := range c.messagesByThread {
		c.boundMessagesLocked(threadID)
	}
	c.boundRestoredRegularAttachmentIDsLocked()
	c.messageThreads = make(map[string]int64)
	c.offlineMessages = make(map[string]messageRef)
	for _, restored := range orderedMessages {
		msg := c.messagesByThread[restored.threadID][restored.id]
		if msg == nil {
			continue
		}
		c.messageThreads[msg.id] = msg.threadID
		if msg.offlineID != "" {
			c.offlineMessages[msg.offlineID] = messageRef{threadID: msg.threadID, id: msg.id}
		}
	}
	c.participantNicknames = make(map[cachedParticipantNicknameKey]string, len(snapshot.nicknames))
	c.participantNicknameOrder = nil
	orderedNicknames := make([]cachedParticipantNicknameKey, 0, len(snapshot.nicknames))
	for key := range snapshot.nicknames {
		orderedNicknames = append(orderedNicknames, key)
	}
	sort.Slice(orderedNicknames, func(i, j int) bool {
		a, b := snapshot.nicknames[orderedNicknames[i]], snapshot.nicknames[orderedNicknames[j]]
		if a.position != b.position {
			return a.position < b.position
		}
		if orderedNicknames[i].threadID != orderedNicknames[j].threadID {
			return orderedNicknames[i].threadID < orderedNicknames[j].threadID
		}
		return orderedNicknames[i].contactID < orderedNicknames[j].contactID
	})
	for _, key := range orderedNicknames {
		nickname := snapshot.nicknames[key]
		c.participantNicknames[key] = nickname.nickname
		c.participantNicknameOrder = append(c.participantNicknameOrder, key)
	}
	c.boundParticipantNicknamesLocked()
	c.encryptedAttachments = make(map[encryptedAttachmentKey]cachedEncryptedAttachment, len(snapshot.attachments))
	c.encryptedAttachmentOrder = nil
	orderedAttachments := make([]encryptedAttachmentKey, 0, len(snapshot.attachments))
	for key := range snapshot.attachments {
		orderedAttachments = append(orderedAttachments, key)
	}
	sort.Slice(orderedAttachments, func(i, j int) bool {
		a, b := snapshot.attachments[orderedAttachments[i]], snapshot.attachments[orderedAttachments[j]]
		if a.position != b.position {
			return a.position < b.position
		}
		if orderedAttachments[i].threadID != orderedAttachments[j].threadID {
			return orderedAttachments[i].threadID < orderedAttachments[j].threadID
		}
		return orderedAttachments[i].messageID < orderedAttachments[j].messageID
	})
	for _, key := range orderedAttachments {
		attachment := snapshot.attachments[key].cachedEncryptedAttachment
		attachment.integral = append([]byte(nil), attachment.integral...)
		c.encryptedAttachments[key] = attachment
		c.encryptedAttachmentOrder = append(c.encryptedAttachmentOrder, key)
	}
	c.boundEncryptedAttachmentsLocked()
	c.boundThreadsLocked()
	c.sequence = snapshot.sequence
	if c.sequence < maxSequence {
		c.sequence = maxSequence
	}
}

func (c *messageCache) warnCache() {
	c.warnOnce.Do(func() {
		log.Print("m-tui: local message cache unavailable; continuing in memory")
	})
}

func (c *messageCache) openStore(userID int64) {
	c.persistMu.Lock()
	defer c.persistMu.Unlock()
	store, err := openCacheStore(userID)
	if err != nil {
		c.warnCache()
		return
	}
	snapshot, err := store.load()
	if err != nil {
		_ = store.Close()
		c.warnCache()
		return
	}
	c.mu.Lock()
	c.restoreSnapshotLocked(snapshot)
	c.mu.Unlock()
	c.store = store
}

func (c *messageCache) flushLocked() {
	if c.store == nil {
		return
	}
	snapshot := c.snapshot()
	if err := c.store.apply(snapshot); err != nil {
		c.warnCache()
	}
}

func (c *messageCache) flush() {
	if c == nil {
		return
	}
	c.persistMu.Lock()
	defer c.persistMu.Unlock()
	c.flushLocked()
}

func (c *messageCache) closeStore() {
	if c == nil {
		return
	}
	c.persistMu.Lock()
	defer c.persistMu.Unlock()
	if c.store == nil {
		return
	}
	c.flushLocked()
	if err := c.store.Close(); err != nil {
		c.warnCache()
	}
	c.store = nil
}

func makeCachedEncryptedAttachment(ref *mediaRef) (cachedEncryptedAttachment, bool) {
	if ref == nil || ref.integral == nil || ref.mediaType == "" || ref.advertisedSize > uint64(maxMediaSize) {
		return cachedEncryptedAttachment{}, false
	}
	integral, err := proto.Marshal(ref.integral)
	if err != nil || len(integral) == 0 {
		return cachedEncryptedAttachment{}, false
	}
	return cachedEncryptedAttachment{
		name: ref.Name, image: ref.Image, mediaType: ref.mediaType,
		advertisedSize: ref.advertisedSize, integral: integral,
		objectID: ref.objectID, serverMediaType: ref.serverMediaType,
	}, true
}

func (c *messageCache) restoreEncryptedAttachments(ec *encryptedClient) {
	if c == nil || ec == nil {
		return
	}
	for _, threadID := range c.historyThreadIDs() {
		ec.SetHistoryThread(threadID, true)
	}
	c.mu.RLock()
	keys := append([]encryptedAttachmentKey(nil), c.encryptedAttachmentOrder...)
	attachments := make(map[encryptedAttachmentKey]cachedEncryptedAttachment, len(c.encryptedAttachments))
	for key, attachment := range c.encryptedAttachments {
		attachment.integral = append([]byte(nil), attachment.integral...)
		attachments[key] = attachment
	}
	c.mu.RUnlock()
	for _, key := range keys {
		attachment, ok := attachments[key]
		if !ok {
			continue
		}
		integral := &waMediaTransport.WAMediaTransport_Integral{}
		if proto.Unmarshal(attachment.integral, integral) != nil {
			continue
		}
		ec.storeEncryptedAttachment(key.threadID, key.messageID, &mediaRef{
			Name: attachment.name, Image: attachment.image, integral: integral,
			mediaType: attachment.mediaType, advertisedSize: attachment.advertisedSize,
			objectID: attachment.objectID, serverMediaType: attachment.serverMediaType,
		})
	}
}
