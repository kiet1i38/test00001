package main

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

type transferTestGroupCall struct {
	threadID int64
	group    bool
}

type transferTestSendCall struct {
	threadID int64
	path     string
	image    bool
}

type transferTestDownloadCall struct {
	threadID  int64
	messageID string
}

type transferTestEncrypted struct {
	groupCalls    []transferTestGroupCall
	sendCalls     []transferTestSendCall
	hasCalls      []transferTestDownloadCall
	downloadCalls []transferTestDownloadCall
	textCalls     int
	sendID        string
	sendErr       error
	hasAttachment bool
	data          []byte
	downloadErr   error
}

func (m *transferTestEncrypted) SendText(_ context.Context, _ int64, _ string) (string, error) {
	m.textCalls++
	return "text-id", nil
}

func (m *transferTestEncrypted) Close() {}

type transferTestTextOnlyEncrypted struct {
	textCalls int
}

func (m *transferTestTextOnlyEncrypted) Send(_ context.Context, _ int64, _ string) error {
	m.textCalls++
	return nil
}

func (m *transferTestTextOnlyEncrypted) Close() {}

func (m *transferTestEncrypted) SetGroup(threadID int64, group bool) {
	m.groupCalls = append(m.groupCalls, transferTestGroupCall{threadID: threadID, group: group})
}

func (m *transferTestEncrypted) SendAttachment(_ context.Context, threadID int64, path string, image bool) (string, error) {
	m.sendCalls = append(m.sendCalls, transferTestSendCall{threadID: threadID, path: path, image: image})
	return m.sendID, m.sendErr
}

func (m *transferTestEncrypted) HasAttachment(threadID int64, messageID string) bool {
	m.hasCalls = append(m.hasCalls, transferTestDownloadCall{threadID: threadID, messageID: messageID})
	return m.hasAttachment
}

func (m *transferTestEncrypted) DownloadAttachment(_ context.Context, threadID int64, messageID string) ([]byte, error) {
	m.downloadCalls = append(m.downloadCalls, transferTestDownloadCall{threadID: threadID, messageID: messageID})
	return m.data, m.downloadErr
}

type transferTestFailWriteFile struct {
	*os.File
}

func (f *transferTestFailWriteFile) Write(data []byte) (int, error) {
	if len(data) == 0 {
		return 0, nil
	}
	n, _ := f.File.Write(data[:1])
	return n, errors.New("injected write failure")
}

func newTransferTestApp(t *testing.T) *app {
	t.Helper()
	a := newApp()
	t.Cleanup(a.cancel)
	a.started = true
	a.client = new(messagix.Client)
	a.cache.setSelfID(1)
	return a
}

func transferTestSetThread(a *app, id, lightspeedID int64, threadType table.ThreadType, folder string, encrypted bool) {
	a.cache.mu.Lock()
	a.cache.threads[id] = &cachedThread{
		id: id, lightspeedID: lightspeedID, threadType: threadType, folder: folder, encrypted: encrypted,
	}
	a.cache.mu.Unlock()
}

func transferTestUpload(t *testing.T, name string, data []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func transferTestSparseFile(t *testing.T, size int64) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "sparse.bin")
	file, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	if err = file.Truncate(size); err != nil {
		_ = file.Close()
		t.Fatal(err)
	}
	if err = file.Close(); err != nil {
		t.Fatal(err)
	}
	return path
}

func transferTestStubSender(t *testing.T, sender regularTransferSender) {
	t.Helper()
	previous := transferSendRegularMedia
	transferSendRegularMedia = sender
	t.Cleanup(func() { transferSendRegularMedia = previous })
}

func transferTestStubLookup(t *testing.T, lookup regularTransferLookup) {
	t.Helper()
	previous := transferRegularAttachment
	transferRegularAttachment = lookup
	t.Cleanup(func() { transferRegularAttachment = previous })
}

func transferTestStubDownloader(t *testing.T, downloader regularTransferDownloader) {
	t.Helper()
	previous := transferDownloadRegularAttachment
	transferDownloadRegularAttachment = downloader
	t.Cleanup(func() { transferDownloadRegularAttachment = previous })
}

func transferTestAssertFile(t *testing.T, path string, want []byte) {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(data, want) {
		t.Fatalf("file data = %q, want %q", data, want)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if !isPrivate(path, info, 0o600) {
		t.Fatalf("file mode = %o, want 600", info.Mode().Perm())
	}
}

func transferTestAssertNotExist(t *testing.T, path string) {
	t.Helper()
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("destination exists or returned the wrong error: %v", err)
	}
}

func TestTransferEncryptedGroupClassification(t *testing.T) {
	tests := []struct {
		name       string
		threadType table.ThreadType
		group      bool
		known      bool
	}{
		{name: "WhatsApp group", threadType: table.ENCRYPTED_OVER_WA_GROUP, group: true, known: true},
		{name: "Tincan group", threadType: table.TINCAN_GROUP_DISAPPEARING, group: true, known: true},
		{name: "hybrid group", threadType: table.GROUP_THREAD, group: true, known: true},
		{name: "WhatsApp direct", threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, known: true},
		{name: "Tincan direct", threadType: table.TINCAN_ONE_TO_ONE, known: true},
		{name: "Tincan disappearing direct", threadType: table.TINCAN_ONE_TO_ONE_DISAPPEARING, known: true},
		{name: "hybrid direct", threadType: table.ONE_TO_ONE, known: true},
		{name: "carrier group", threadType: table.CARRIER_MESSAGING_GROUP, group: true, known: true},
		{name: "unknown group", threadType: table.ThreadType(999999)},
		{name: "community", threadType: table.COMMUNITY_GROUP},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			group, known := transferEncryptedGroup(threadSnapshot{threadType: test.threadType, encrypted: true})
			if group != test.group || known != test.known {
				t.Fatalf("got group=%t known=%t, want group=%t known=%t", group, known, test.group, test.known)
			}
		})
	}
}

func TestAttachEncryptedUsesCanonicalIDAndGroup(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_GROUP, "inbox", true)
	encrypted := &transferTestEncrypted{sendID: "mid.$encrypted"}
	a.encrypted = encrypted
	regularCalls := 0
	transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
		regularCalls++
		return "", errors.New("unexpected regular send")
	})
	path := transferTestUpload(t, "photo.png", regularTestImage(t, "png"))

	if err := a.attach(context.Background(), 99, path, true); err != nil {
		t.Fatalf("attach: %v", err)
	}
	if len(encrypted.groupCalls) != 1 || encrypted.groupCalls[0] != (transferTestGroupCall{threadID: 99, group: true}) {
		t.Fatalf("unexpected group calls: %#v", encrypted.groupCalls)
	}
	if len(encrypted.sendCalls) != 1 || encrypted.sendCalls[0] != (transferTestSendCall{threadID: 99, path: path, image: true}) {
		t.Fatalf("unexpected encrypted sends: %#v", encrypted.sendCalls)
	}
	if regularCalls != 0 || encrypted.textCalls != 0 {
		t.Fatalf("attachment used another transport: regular=%d text=%d", regularCalls, encrypted.textCalls)
	}
	messages := a.cache.messages(99)
	if len(messages) != 1 || messages[0].Sender != "You" || messages[0].Text != "Shared an image: photo.png" {
		t.Fatalf("outgoing description missing: %#v", messages)
	}
	a.cache.mu.RLock()
	msg := a.cache.messagesByThread[99]["mid.$encrypted"]
	missing := msg == nil
	local := msg != nil && msg.local
	a.cache.mu.RUnlock()
	if missing || local {
		t.Fatal("confirmed encrypted attachment missing or incorrectly marked local")
	}
}

func TestAttachEncryptedOneToOneSetsDirectRecipient(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
	encrypted := &transferTestEncrypted{sendID: "direct-id"}
	a.encrypted = encrypted
	transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
		t.Fatal("encrypted attachment downgraded to regular send")
		return "", nil
	})

	if err := a.attach(context.Background(), 99, "unused.doc", false); err != nil {
		t.Fatalf("attach: %v", err)
	}
	if len(encrypted.groupCalls) != 1 || encrypted.groupCalls[0] != (transferTestGroupCall{threadID: 99, group: false}) {
		t.Fatalf("direct recipient was not explicit: %#v", encrypted.groupCalls)
	}
}

func TestAttachRegularUsesLightspeedIDAndConfirmedID(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 99, 55, table.ONE_TO_ONE, "inbox", false)
	path := transferTestUpload(t, "notes.txt", []byte("hello"))
	calls := 0
	var gotClient *messagix.Client
	var gotThreadID int64
	var gotPath string
	var gotImage bool
	transferTestStubSender(t, func(_ context.Context, client *messagix.Client, threadID int64, path string, image bool) (string, error) {
		calls++
		gotClient = client
		gotThreadID = threadID
		gotPath = path
		gotImage = image
		return "mid.$regular", nil
	})

	if err := a.attach(context.Background(), 99, path, false); err != nil {
		t.Fatalf("attach: %v", err)
	}
	if calls != 1 || gotClient != a.client || gotThreadID != 55 || gotPath != path || gotImage {
		t.Fatalf("unexpected regular send: calls=%d client=%p thread=%d path=%q image=%t", calls, gotClient, gotThreadID, gotPath, gotImage)
	}
	messages := a.cache.messages(99)
	if len(messages) != 1 || messages[0].Text != "Shared a file: notes.txt" {
		t.Fatalf("outgoing regular description missing: %#v", messages)
	}
	if messages := a.cache.messages(55); len(messages) != 0 {
		t.Fatalf("message cached under Lightspeed ID instead of canonical ID: %#v", messages)
	}
	a.cache.mu.RLock()
	msg := a.cache.messagesByThread[99]["mid.$regular"]
	missing := msg == nil
	local := msg != nil && msg.local
	a.cache.mu.RUnlock()
	if missing || local {
		t.Fatal("regular confirmed attachment missing or incorrectly marked local")
	}
}

func TestAttachRegularValidatesUploadBeforeSend(t *testing.T) {
	tests := []struct {
		name  string
		path  func(*testing.T) string
		image bool
		want  string
	}{
		{name: "empty", path: func(t *testing.T) string { return transferTestUpload(t, "empty.bin", nil) }, want: "empty"},
		{name: "oversized", path: func(t *testing.T) string { return transferTestSparseFile(t, regularMaxFileSize+1) }, want: "too large"},
		{name: "invalid image", path: func(t *testing.T) string { return transferTestUpload(t, "fake.png", []byte("not an image")) }, image: true, want: "JPEG or PNG"},
		{name: "directory", path: func(t *testing.T) string { return t.TempDir() }, want: "regular file"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newTransferTestApp(t)
			transferTestSetThread(a, 2, 2, table.ONE_TO_ONE, "inbox", false)
			calls := 0
			transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
				calls++
				return "unexpected", nil
			})
			err := a.attach(context.Background(), 2, test.path(t), test.image)
			if err == nil || !strings.Contains(err.Error(), test.want) {
				t.Fatalf("got error %v, want substring %q", err, test.want)
			}
			if calls != 0 {
				t.Fatalf("invalid upload reached sender %d times", calls)
			}
		})
	}
}

func TestValidateRegularTransferUploadAcceptsSizeLimit(t *testing.T) {
	path := transferTestSparseFile(t, regularMaxFileSize)
	if err := validateRegularTransferUpload(path, false); err != nil {
		t.Fatalf("file at the size limit was rejected: %v", err)
	}
}

func TestAttachRejectsUnsupportedRoutes(t *testing.T) {
	tests := []struct {
		name       string
		folder     string
		threadType table.ThreadType
		want       string
	}{
		{name: "pending", folder: "pending", threadType: table.GROUP_THREAD, want: "pending"},
		{name: "pending variant", folder: "pending_requests", threadType: table.ONE_TO_ONE, want: "pending"},
		{name: "community", folder: "inbox", threadType: table.COMMUNITY_GROUP, want: "community"},
		{name: "community unjoined", folder: "inbox", threadType: table.COMMUNITY_GROUP_UNJOINED, want: "community"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newTransferTestApp(t)
			transferTestSetThread(a, 2, 2, test.threadType, test.folder, false)
			calls := 0
			transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
				calls++
				return "unexpected", nil
			})
			path := transferTestUpload(t, "doc.txt", []byte("hello"))
			err := a.attach(context.Background(), 2, path, false)
			if err == nil || !strings.Contains(err.Error(), test.want) {
				t.Fatalf("got error %v, want substring %q", err, test.want)
			}
			if calls != 0 {
				t.Fatalf("unsupported route reached sender %d times", calls)
			}
		})
	}
}

func TestAttachChecksStateRecipientAndConnection(t *testing.T) {
	tests := []struct {
		name  string
		setup func(*app)
		want  string
	}{
		{name: "not started", setup: func(a *app) { a.started = false }, want: "not started"},
		{name: "unknown recipient", setup: func(a *app) { a.cache.reset(1) }, want: "unknown recipient"},
		{name: "connection failure", setup: func(a *app) { a.connectionErr = "safe connection failure" }, want: "safe connection failure"},
		{name: "missing client", setup: func(a *app) { a.client = nil }, want: "transport is unavailable"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newTransferTestApp(t)
			transferTestSetThread(a, 2, 2, table.ONE_TO_ONE, "inbox", false)
			test.setup(a)
			calls := 0
			transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
				calls++
				return "unexpected", nil
			})
			path := transferTestUpload(t, "doc.txt", []byte("hello"))
			err := a.attach(context.Background(), 2, path, false)
			if err == nil || !strings.Contains(err.Error(), test.want) {
				t.Fatalf("got error %v, want substring %q", err, test.want)
			}
			if calls != 0 {
				t.Fatalf("failed state check reached sender %d times", calls)
			}
		})
	}
}

func TestAttachEncryptedFailuresNeverDowngrade(t *testing.T) {
	t.Run("unavailable", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
		a.encryptedErr = "safe encrypted setup failure"
		regularCalls := 0
		transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
			regularCalls++
			return "downgrade", nil
		})
		err := a.attach(context.Background(), 99, "unused.doc", false)
		if err == nil || !strings.Contains(err.Error(), "safe encrypted setup failure") || regularCalls != 0 {
			t.Fatalf("error=%v regular calls=%d", err, regularCalls)
		}
	})

	t.Run("unknown recipient kind", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 99, 55, table.ThreadType(999999), "e2ee", true)
		encrypted := &transferTestEncrypted{sendID: "wrong"}
		a.encrypted = encrypted
		regularCalls := 0
		transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
			regularCalls++
			return "downgrade", nil
		})
		err := a.attach(context.Background(), 99, "unused.doc", false)
		if err == nil || !strings.Contains(err.Error(), "unsupported") || regularCalls != 0 || len(encrypted.groupCalls) != 0 || len(encrypted.sendCalls) != 0 {
			t.Fatalf("error=%v regular=%d groups=%#v sends=%#v", err, regularCalls, encrypted.groupCalls, encrypted.sendCalls)
		}
	})

	t.Run("empty confirmation", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
		a.encrypted = &transferTestEncrypted{sendID: " \t"}
		transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
			t.Fatal("encrypted attachment downgraded after empty confirmation")
			return "", nil
		})
		err := a.attach(context.Background(), 99, "unused.doc", false)
		if err == nil || !strings.Contains(err.Error(), "did not confirm") {
			t.Fatalf("expected unconfirmed send error, got %v", err)
		}
		if messages := a.cache.messages(99); len(messages) != 0 {
			t.Fatalf("unconfirmed attachment was cached: %#v", messages)
		}
	})

	t.Run("error sanitized", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
		a.encrypted = &transferTestEncrypted{sendErr: errors.New("raw secret /private/path")}
		transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
			t.Fatal("encrypted attachment downgraded after send failure")
			return "", nil
		})
		err := a.attach(context.Background(), 99, "unused.doc", false)
		if err == nil || strings.Contains(err.Error(), "raw secret") || strings.Contains(err.Error(), "/private") {
			t.Fatalf("unsanitized error: %v", err)
		}
	})
}

func TestDownloadEncryptedUsesThreadBoundMessageID(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_GROUP, "inbox", true)
	encrypted := &transferTestEncrypted{hasAttachment: true, data: []byte("payload")}
	a.encrypted = encrypted
	regularLookups := 0
	regularDownloads := 0
	transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
		regularLookups++
		return regularAttachment{}, false
	})
	transferTestStubDownloader(t, func(context.Context, regularAttachment) ([]byte, error) {
		regularDownloads++
		return nil, errors.New("unexpected regular download")
	})
	destination := filepath.Join(t.TempDir(), "out.bin")

	if err := a.download(context.Background(), 99, "message-1", destination); err != nil {
		t.Fatalf("download: %v", err)
	}
	wantCall := transferTestDownloadCall{threadID: 99, messageID: "message-1"}
	if len(encrypted.hasCalls) != 1 || encrypted.hasCalls[0] != wantCall || len(encrypted.downloadCalls) != 1 || encrypted.downloadCalls[0] != wantCall {
		t.Fatalf("unexpected encrypted download calls: has=%#v download=%#v", encrypted.hasCalls, encrypted.downloadCalls)
	}
	if regularLookups != 0 || regularDownloads != 0 || len(encrypted.groupCalls) != 0 {
		t.Fatalf("encrypted download used another route: lookups=%d downloads=%d groups=%#v", regularLookups, regularDownloads, encrypted.groupCalls)
	}
	transferTestAssertFile(t, destination, []byte("payload"))
}

func TestDownloadEncryptedFailuresNeverDowngrade(t *testing.T) {
	t.Run("unknown thread bound ID", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
		encrypted := &transferTestEncrypted{hasAttachment: false, data: []byte("wrong")}
		a.encrypted = encrypted
		regularLookups := 0
		transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
			regularLookups++
			return regularAttachment{}, false
		})
		destination := filepath.Join(t.TempDir(), "out.bin")
		err := a.download(context.Background(), 99, "other-thread-message", destination)
		if err == nil || !strings.Contains(err.Error(), "unknown attachment") || regularLookups != 0 || len(encrypted.downloadCalls) != 0 {
			t.Fatalf("error=%v regular lookups=%d downloads=%#v", err, regularLookups, encrypted.downloadCalls)
		}
		transferTestAssertNotExist(t, destination)
	})

	t.Run("unavailable", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
		a.encryptedErr = "safe encrypted setup failure"
		regularLookups := 0
		transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
			regularLookups++
			return regularAttachment{}, false
		})
		destination := filepath.Join(t.TempDir(), "out.bin")
		err := a.download(context.Background(), 99, "message-1", destination)
		if err == nil || !strings.Contains(err.Error(), "safe encrypted setup failure") || regularLookups != 0 {
			t.Fatalf("error=%v regular lookups=%d", err, regularLookups)
		}
		transferTestAssertNotExist(t, destination)
	})

	t.Run("error sanitized", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
		a.encrypted = &transferTestEncrypted{hasAttachment: true, downloadErr: errors.New("raw secret https://private.invalid")}
		transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
			t.Fatal("encrypted download downgraded after failure")
			return regularAttachment{}, false
		})
		destination := filepath.Join(t.TempDir(), "out.bin")
		err := a.download(context.Background(), 99, "message-1", destination)
		if err == nil || strings.Contains(err.Error(), "raw secret") || strings.Contains(err.Error(), "private.invalid") {
			t.Fatalf("unsanitized error: %v", err)
		}
		transferTestAssertNotExist(t, destination)
	})
}

func TestDownloadRegularUsesCacheBindingAndExclusiveSave(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 2, 2, table.ONE_TO_ONE, "inbox", false)
	lookups := 0
	downloads := 0
	transferTestStubLookup(t, func(cache *messageCache, threadID int64, attachmentID string) (regularAttachment, bool) {
		lookups++
		if cache != a.cache || threadID != 2 || attachmentID != "attachment-1" {
			t.Fatalf("unexpected lookup: cache=%p thread=%d attachment=%q", cache, threadID, attachmentID)
		}
		return regularAttachment{ThreadID: 2, MessageID: "message-1", Name: "file.txt"}, true
	})
	transferTestStubDownloader(t, func(_ context.Context, attachment regularAttachment) ([]byte, error) {
		downloads++
		if attachment.ThreadID != 2 || attachment.MessageID != "message-1" {
			t.Fatalf("unexpected attachment: %#v", attachment)
		}
		return []byte("payload"), nil
	})
	destination := filepath.Join(t.TempDir(), "out.txt")
	if err := a.download(context.Background(), 2, "attachment-1", destination); err != nil {
		t.Fatalf("download: %v", err)
	}
	transferTestAssertFile(t, destination, []byte("payload"))
	if lookups != 1 || downloads != 1 {
		t.Fatalf("unexpected call counts: lookups=%d downloads=%d", lookups, downloads)
	}

	existing := filepath.Join(t.TempDir(), "existing.txt")
	if err := os.WriteFile(existing, []byte("original"), 0o644); err != nil {
		t.Fatal(err)
	}
	err := a.download(context.Background(), 2, "attachment-1", existing)
	if err == nil || !strings.Contains(err.Error(), "already exists") {
		t.Fatalf("expected exclusive-create error, got %v", err)
	}
	data, readErr := os.ReadFile(existing)
	if readErr != nil || string(data) != "original" {
		t.Fatalf("existing destination was overwritten: data=%q err=%v", data, readErr)
	}
}

func TestDownloadRegularRejectsMissingOrCrossThreadAttachment(t *testing.T) {
	tests := []struct {
		name       string
		attachment regularAttachment
		ok         bool
	}{
		{name: "missing"},
		{name: "cross thread", attachment: regularAttachment{ThreadID: 3, MessageID: "message-3"}, ok: true},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newTransferTestApp(t)
			transferTestSetThread(a, 2, 2, table.ONE_TO_ONE, "inbox", false)
			transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
				return test.attachment, test.ok
			})
			downloads := 0
			transferTestStubDownloader(t, func(context.Context, regularAttachment) ([]byte, error) {
				downloads++
				return []byte("wrong"), nil
			})
			destination := filepath.Join(t.TempDir(), "out.bin")
			err := a.download(context.Background(), 2, "attachment-1", destination)
			if err == nil || !strings.Contains(err.Error(), "unknown attachment") || downloads != 0 {
				t.Fatalf("error=%v downloads=%d", err, downloads)
			}
			transferTestAssertNotExist(t, destination)
		})
	}
}

func TestDownloadChecksStateConnectionAndSanitizesErrors(t *testing.T) {
	t.Run("not started", func(t *testing.T) {
		a := newTransferTestApp(t)
		a.started = false
		transferTestSetThread(a, 2, 2, table.ONE_TO_ONE, "inbox", false)
		destination := filepath.Join(t.TempDir(), "out.bin")
		err := a.download(context.Background(), 2, "attachment-1", destination)
		if err == nil || !strings.Contains(err.Error(), "not started") {
			t.Fatalf("expected not-started error, got %v", err)
		}
		transferTestAssertNotExist(t, destination)
	})

	t.Run("unknown recipient", func(t *testing.T) {
		a := newTransferTestApp(t)
		destination := filepath.Join(t.TempDir(), "out.bin")
		err := a.download(context.Background(), 999, "attachment-1", destination)
		if err == nil || !strings.Contains(err.Error(), "unknown recipient") {
			t.Fatalf("expected unknown-recipient error, got %v", err)
		}
		transferTestAssertNotExist(t, destination)
	})

	t.Run("connection failure", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 2, 2, table.ONE_TO_ONE, "inbox", false)
		a.connectionErr = "safe connection failure"
		lookups := 0
		transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
			lookups++
			return regularAttachment{}, false
		})
		destination := filepath.Join(t.TempDir(), "out.bin")
		err := a.download(context.Background(), 2, "attachment-1", destination)
		if err == nil || !strings.Contains(err.Error(), "safe connection failure") || lookups != 0 {
			t.Fatalf("error=%v lookups=%d", err, lookups)
		}
		transferTestAssertNotExist(t, destination)
	})

	t.Run("download error sanitized", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, 2, 2, table.ONE_TO_ONE, "inbox", false)
		transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
			return regularAttachment{ThreadID: 2, MessageID: "message-1"}, true
		})
		transferTestStubDownloader(t, func(context.Context, regularAttachment) ([]byte, error) {
			return nil, errors.New("raw secret https://private.invalid")
		})
		destination := filepath.Join(t.TempDir(), "out.bin")
		err := a.download(context.Background(), 2, "attachment-1", destination)
		if err == nil || strings.Contains(err.Error(), "raw secret") || strings.Contains(err.Error(), "private.invalid") {
			t.Fatalf("unsanitized error: %v", err)
		}
		transferTestAssertNotExist(t, destination)
	})
}

func TestAttachEncryptedWithoutAttachmentInterfaceNeverDowngrades(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
	encrypted := &transferTestTextOnlyEncrypted{}
	a.encrypted = encrypted
	regularCalls := 0
	transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
		regularCalls++
		return "downgrade", nil
	})
	err := a.attach(context.Background(), 99, "unused.doc", false)
	if err == nil || !strings.Contains(err.Error(), "does not support") || regularCalls != 0 || encrypted.textCalls != 0 {
		t.Fatalf("error=%v regular calls=%d text calls=%d", err, regularCalls, encrypted.textCalls)
	}
}

func TestDownloadEncryptedWithoutAttachmentInterfaceNeverDowngrades(t *testing.T) {
	a := newTransferTestApp(t)
	transferTestSetThread(a, 99, 55, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
	a.encrypted = &transferTestTextOnlyEncrypted{}
	regularLookups := 0
	transferTestStubLookup(t, func(*messageCache, int64, string) (regularAttachment, bool) {
		regularLookups++
		return regularAttachment{}, false
	})
	destination := filepath.Join(t.TempDir(), "out.bin")
	err := a.download(context.Background(), 99, "message-1", destination)
	if err == nil || !strings.Contains(err.Error(), "does not support") || regularLookups != 0 {
		t.Fatalf("error=%v regular lookups=%d", err, regularLookups)
	}
	transferTestAssertNotExist(t, destination)
}

func TestFinishNewTransferFileRemovesPartialOnWriteError(t *testing.T) {
	path := filepath.Join(t.TempDir(), "partial.bin")
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	err = finishNewTransferFile(path, &transferTestFailWriteFile{File: file}, []byte("payload"))
	if err == nil || !strings.Contains(err.Error(), "could not write") {
		t.Fatalf("expected write error, got %v", err)
	}
	transferTestAssertNotExist(t, path)
}

func TestOutgoingAttachmentDescriptionDetectsVideoAndGIF(t *testing.T) {
	tests := []struct {
		name     string
		data     []byte
		image    bool
		wantText string
	}{
		{name: "clip.bin", data: mediaTestMP4("isom", 640, 360, 1000, 2500), wantText: "Shared a video: clip.bin"},
		{name: "animation.bin", data: regularTestImage(t, "gif"), wantText: "Shared a GIF: animation.bin"},
		{name: "photo.bin", data: regularTestImage(t, "jpeg"), image: true, wantText: "Shared an image: photo.bin"},
		{name: "notes.bin", data: []byte("hello"), wantText: "Shared a file: notes.bin"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			path := transferTestUpload(t, test.name, test.data)
			if got := outgoingAttachmentDescription(path, test.image); got != test.wantText {
				t.Fatalf("description = %q, want %q", got, test.wantText)
			}
		})
	}
}
