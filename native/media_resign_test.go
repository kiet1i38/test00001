package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/httpclient"
	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"google.golang.org/protobuf/proto"
)

// --- Fakes ---

type fakeResigner struct {
	mu         sync.Mutex
	calls      int
	lastThread string
	lastMsgID  string
	lastObjID  string
	lastType   string
	path       string
	err        error
}

func (f *fakeResigner) ResignAttachmentPath(ctx context.Context, device *securehistory.Device, threadID, messageID, objectID, mediaType string, serverTS time.Time) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls++
	f.lastThread = threadID
	f.lastMsgID = messageID
	f.lastObjID = objectID
	f.lastType = mediaType
	return f.path, f.err
}

func (f *fakeResigner) callCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.calls
}

type fakeDownloader struct {
	mu            sync.Mutex
	calls         int
	requestedURLs []string
	responses     []fakeDownloadResponse
}

type fakeDownloadResponse struct {
	data []byte
	err  error
}

func (f *fakeDownloader) download(ctx context.Context, ref *mediaRef, client *whatsmeow.Client) ([]byte, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	idx := f.calls
	f.calls++
	path := ""
	if ref != nil && ref.integral != nil {
		path = ref.integral.GetDirectPath()
	}
	f.requestedURLs = append(f.requestedURLs, path)
	if idx < len(f.responses) {
		return f.responses[idx].data, f.responses[idx].err
	}
	return []byte("data"), nil
}

func (f *fakeDownloader) callCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.calls
}

func (f *fakeDownloader) urls() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.requestedURLs...)
}

// --- Helpers ---

func makeResignTestRef(directPath, objectID, serverMediaType string) *mediaRef {
	return &mediaRef{
		Name:  "photo.jpg",
		Image: true,
		integral: &waMediaTransport.WAMediaTransport_Integral{
			FileSHA256:    []byte("file-sha"),
			MediaKey:      []byte("media-key"),
			FileEncSHA256: []byte("enc-sha"),
			DirectPath:    proto.String(directPath),
		},
		mediaType:       whatsmeow.MediaImage,
		advertisedSize:  1024,
		objectID:        objectID,
		serverMediaType: serverMediaType,
	}
}

func futureOE() string {
	return fmt.Sprintf("%x", time.Now().Add(time.Hour).Unix())
}

func pastOE() string {
	return fmt.Sprintf("%x", time.Now().Add(-time.Hour).Unix())
}

func makeResignTestDevice() *securehistory.Device {
	return &securehistory.Device{
		ID:              "123456",
		BackupID:        "backup-id",
		MailboxRootKey:  []byte("mailbox-root-key"),
		OCMFClientState: []byte("ocmf-client-state"),
	}
}

func newResignTestClient() *encryptedClient {
	return &encryptedClient{
		attachments: make(map[encryptedAttachmentKey]*mediaRef),
		userID:      12345,
	}
}

func setupResignTestCache(ec *encryptedClient, ref *mediaRef) *messageCache {
	cache := newMessageCache()
	cache.reset(12345)
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", time.Now().UnixMilli(), ref)
	ec.cache = cache
	return cache
}

// --- directPathExpired tests ---

func TestDirectPathExpired(t *testing.T) {
	now := time.Now()
	future := fmt.Sprintf("%x", now.Add(time.Hour).Unix())
	past := fmt.Sprintf("%x", now.Add(-time.Hour).Unix())

	tests := []struct {
		name       string
		directPath string
		want       bool
	}{
		{"no oe", "/some/path?oh=abc", false},
		{"empty oe", "/some/path?oe=", false},
		{"short oe", "/some/path?oe=abc", false},
		{"long oe", "/some/path?oe=123456789", false},
		{"non-hex oe", "/some/path?oe=zzzzzzzz", false},
		{"future oe", "/some/path?oe=" + future, false},
		{"past oe", "/some/path?oe=" + past, true},
		{"future oe with other params", "/some/path?oh=abc&oe=" + future + "&x=1", false},
		{"past oe with other params", "/some/path?oh=abc&oe=" + past + "&x=1", true},
		{"past oe at end", "/some/path?oh=abc&oe=" + past, true},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			if got := directPathExpired(test.directPath, now); got != test.want {
				t.Errorf("directPathExpired(%q) = %v, want %v", test.directPath, got, test.want)
			}
		})
	}
}

// --- isResignableDownloadError tests ---

func TestIsResignableDownloadError(t *testing.T) {
	if !isResignableDownloadError(whatsmeow.ErrMediaDownloadFailedWith403) {
		t.Error("403 should be resignable")
	}
	if !isResignableDownloadError(whatsmeow.ErrMediaDownloadFailedWith404) {
		t.Error("404 should be resignable")
	}
	if !isResignableDownloadError(whatsmeow.ErrMediaDownloadFailedWith410) {
		t.Error("410 should be resignable")
	}
	if isResignableDownloadError(errors.New("some other error")) {
		t.Error("generic error should not be resignable")
	}
	if isResignableDownloadError(context.DeadlineExceeded) {
		t.Error("deadline exceeded should not be resignable")
	}
	if !isResignableDownloadError(fmt.Errorf("wrap: %w", whatsmeow.ErrMediaDownloadFailedWith403)) {
		t.Error("wrapped 403 should be resignable")
	}
}

// --- Error classification tests (finding 2) ---

func TestClassifyResignError(t *testing.T) {
	tests := []struct {
		name string
		err  error
		want error
	}{
		{"nil", nil, nil},
		{"context canceled", context.Canceled, context.Canceled},
		{"deadline exceeded", context.DeadlineExceeded, context.DeadlineExceeded},
		{"token invalidated", httpclient.ErrTokenInvalidated, httpclient.ErrTokenInvalidated},
		{"wrapped token", fmt.Errorf("wrap: %w", httpclient.ErrTokenInvalidated), httpclient.ErrTokenInvalidated},
		{"resign refusal", errors.New("failed to resign Messenger attachment: ATTACHMENT_EXPIRED some message"), errMediaNoLongerAvailable},
		{"generic error", errors.New("server refused"), errMediaRefreshFailed},
		{"empty path", errors.New(""), errMediaRefreshFailed},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := classifyResignError(test.err)
			if test.want == nil {
				if got != nil {
					t.Errorf("got %v, want nil", got)
				}
				return
			}
			if test.want == context.Canceled || test.want == context.DeadlineExceeded || test.want == httpclient.ErrTokenInvalidated {
				if !errors.Is(got, test.want) {
					t.Errorf("got %v, want errors.Is(_, %v)", got, test.want)
				}
				return
			}
			if !errors.Is(got, test.want) {
				t.Errorf("got %v, want %v", got, test.want)
			}
		})
	}
}

func TestClassifyFetchError(t *testing.T) {
	if got := classifyFetchError(nil); got != nil {
		t.Errorf("nil: got %v, want nil", got)
	}
	if got := classifyFetchError(context.Canceled); !errors.Is(got, context.Canceled) {
		t.Errorf("canceled: got %v, want context.Canceled", got)
	}
	if got := classifyFetchError(context.DeadlineExceeded); !errors.Is(got, context.DeadlineExceeded) {
		t.Errorf("deadline: got %v, want context.DeadlineExceeded", got)
	}
	if got := classifyFetchError(httpclient.ErrTokenInvalidated); !errors.Is(got, httpclient.ErrTokenInvalidated) {
		t.Errorf("token: got %v, want ErrTokenInvalidated", got)
	}
	if got := classifyFetchError(errors.New("some fetch error")); !errors.Is(got, errMediaRefreshFailed) {
		t.Errorf("generic: got %v, want errMediaRefreshFailed", got)
	}
}

func TestExtractResignExceptionEnum(t *testing.T) {
	tests := []struct {
		name string
		err  error
		want string
	}{
		{"nil", nil, ""},
		{"not a refusal", errors.New("some other error"), ""},
		{"refusal with enum", errors.New("failed to resign Messenger attachment: ATTACHMENT_EXPIRED detailed message here"), "ATTACHMENT_EXPIRED"},
		{"refusal no enum", errors.New("failed to resign Messenger attachment: "), "unknown"},
		{"refusal lowercase", errors.New("failed to resign Messenger attachment: expired some message"), "unknown"},
		{"refusal with special chars", errors.New("failed to resign Messenger attachment: EXP_IRED<>123 message"), "EXP_IRED123"},
		{"refusal too long", errors.New("failed to resign Messenger attachment: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA message"), "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := extractResignExceptionEnum(test.err)
			if got != test.want {
				t.Errorf("got %q, want %q", got, test.want)
			}
		})
	}
}

func TestSanitizeMediaDebugEnum(t *testing.T) {
	tests := []struct {
		input string
		want  string
	}{
		{"ATTACHMENT_EXPIRED", "ATTACHMENT_EXPIRED"},
		{"", "unknown"},
		{"lowercase", "unknown"},
		{"EXP<>IRED", "EXPIRED"},
		{"ABC123_DEF", "ABC123_DEF"},
		{"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},
		{"!!!", "unknown"},
	}
	for _, test := range tests {
		if got := sanitizeMediaDebugEnum(test.input); got != test.want {
			t.Errorf("sanitizeMediaDebugEnum(%q) = %q, want %q", test.input, got, test.want)
		}
	}
}

// --- downloadWithResign tests ---

func TestDownloadWithResign_ExpiredOE(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path?oe=" + futureOE()}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{data: []byte("payload")},
		},
	}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	data, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if string(data) != "payload" {
		t.Errorf("got data %q, want %q", string(data), "payload")
	}
	if resigner.callCount() != 1 {
		t.Errorf("resigner calls = %d, want 1", resigner.callCount())
	}
	if dl.callCount() != 1 {
		t.Errorf("download calls = %d, want 1 (first URL never requested)", dl.callCount())
	}
	urls := dl.urls()
	if len(urls) != 1 || !strings.Contains(urls[0], "new-path") {
		t.Errorf("downloaded URLs = %v, want only the refreshed path", urls)
	}
	if resigner.lastThread != "99" || resigner.lastMsgID != "msg-1" ||
		resigner.lastObjID != "obj-123" || resigner.lastType != "image" {
		t.Errorf("resigner args: thread=%q msg=%q obj=%q type=%q",
			resigner.lastThread, resigner.lastMsgID, resigner.lastObjID, resigner.lastType)
	}
}

func TestDownloadWithResign_ValidOEBut403(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+futureOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path?oe=" + futureOE()}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{err: whatsmeow.ErrMediaDownloadFailedWith403},
			{data: []byte("payload")},
		},
	}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	data, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if string(data) != "payload" {
		t.Errorf("got data %q, want %q", string(data), "payload")
	}
	if resigner.callCount() != 1 {
		t.Errorf("resigner calls = %d, want 1", resigner.callCount())
	}
	if dl.callCount() != 2 {
		t.Errorf("download calls = %d, want 2 (original + retry)", dl.callCount())
	}
}

func TestDownloadWithResign_ValidOENoResign(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+futureOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path"}
	ec.resigner = resigner

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{data: []byte("payload")},
		},
	}
	ec.downloadMedia = dl.download

	data, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if string(data) != "payload" {
		t.Errorf("got data %q, want %q", string(data), "payload")
	}
	if resigner.callCount() != 0 {
		t.Errorf("resigner calls = %d, want 0", resigner.callCount())
	}
	if dl.callCount() != 1 {
		t.Errorf("download calls = %d, want 1", dl.callCount())
	}
}

func TestDownloadWithResign_ResignRefused(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{err: errors.New("failed to resign Messenger attachment: ATTACHMENT_EXPIRED not found")}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if !errors.Is(err, errMediaNoLongerAvailable) {
		t.Errorf("got error %v, want errMediaNoLongerAvailable", err)
	}
	if resigner.callCount() != 1 {
		t.Errorf("resigner calls = %d, want exactly 1", resigner.callCount())
	}
	if dl.callCount() != 0 {
		t.Errorf("download calls = %d, want 0 (no retry after resign refusal)", dl.callCount())
	}
}

func TestDownloadWithResign_ResignGenericError(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{err: errors.New("server refused")}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if !errors.Is(err, errMediaRefreshFailed) {
		t.Errorf("got error %v, want errMediaRefreshFailed", err)
	}
	if err.Error() != "could not refresh the expired photo or video link; press o to retry" {
		t.Errorf("unexpected error message: %q", err.Error())
	}
	if resigner.callCount() != 1 {
		t.Errorf("resigner calls = %d, want exactly 1", resigner.callCount())
	}
	if dl.callCount() != 0 {
		t.Errorf("download calls = %d, want 0 (no retry after resign failure)", dl.callCount())
	}
}

func TestDownloadWithResign_ResignNetworkError(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{err: fmt.Errorf("wrap: %w", httpclient.ErrTokenInvalidated)}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if !errors.Is(err, httpclient.ErrTokenInvalidated) {
		t.Errorf("got error %v, want wrapped ErrTokenInvalidated", err)
	}
	if errors.Is(err, errMediaNoLongerAvailable) || errors.Is(err, errMediaRefreshFailed) {
		t.Errorf("network error should not be mapped to a sentinel: %v", err)
	}
}

func TestDownloadWithResign_Still403AfterResign(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path?oe=" + futureOE()}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{err: whatsmeow.ErrMediaDownloadFailedWith403},
		},
	}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if !errors.Is(err, errMediaNoLongerAvailable) {
		t.Errorf("got error %v, want errMediaNoLongerAvailable", err)
	}
	if resigner.callCount() != 1 {
		t.Errorf("resigner calls = %d, want exactly 1 (no loops)", resigner.callCount())
	}
	if dl.callCount() != 1 {
		t.Errorf("download calls = %d, want exactly 1 (no second retry)", dl.callCount())
	}
}

func TestDownloadWithResign_MissingDevice(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path"}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return nil, nil
	}

	dl := &fakeDownloader{}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if !errors.Is(err, errMediaLinkExpiredNoHistory) {
		t.Errorf("got error %v, want errMediaLinkExpiredNoHistory", err)
	}
	if err.Error() != "photo or video link expired; restore history with your PIN to load it" {
		t.Errorf("unexpected error message: %q", err.Error())
	}
	if resigner.callCount() != 0 {
		t.Errorf("resigner calls = %d, want 0", resigner.callCount())
	}
}

func TestDownloadWithResign_NonResignableError(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+futureOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path"}
	ec.resigner = resigner

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{err: errors.New("network timeout")},
		},
	}
	ec.downloadMedia = dl.download

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if err == nil || err.Error() != "network timeout" {
		t.Errorf("got error %v, want the original error passed through", err)
	}
	if resigner.callCount() != 0 {
		t.Errorf("resigner calls = %d, want 0", resigner.callCount())
	}
}

func TestDownloadWithResign_ContextCancel(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path"}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	_, err := ec.downloadWithResign(ctx, nil, 99, "msg-1", ref)
	if !errors.Is(err, context.Canceled) {
		t.Errorf("got error %v, want context.Canceled", err)
	}
}

// --- Missing objectID recovery tests ---

func TestDownloadWithResign_MissingObjectID(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "", "")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	recoveredRef := makeResignTestRef("/path?oe="+pastOE(), "recovered-obj", "image")
	var recoverCalls int32
	ec.recoverMediaRef = func(ctx context.Context, threadID int64, messageID string) (*mediaRef, error) {
		atomic.AddInt32(&recoverCalls, 1)
		if threadID != 99 || messageID != "msg-1" {
			t.Errorf("recover called with thread=%d msg=%q, want 99/msg-1", threadID, messageID)
		}
		return recoveredRef, nil
	}

	resigner := &fakeResigner{path: "/new-path?oe=" + futureOE()}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{data: []byte("payload")},
		},
	}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	data, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if string(data) != "payload" {
		t.Errorf("got data %q, want %q", string(data), "payload")
	}
	if atomic.LoadInt32(&recoverCalls) != 1 {
		t.Errorf("recover calls = %d, want 1", recoverCalls)
	}
	if resigner.callCount() != 1 {
		t.Errorf("resigner calls = %d, want 1", resigner.callCount())
	}
	if resigner.lastObjID != "recovered-obj" {
		t.Errorf("resigner objectID = %q, want %q", resigner.lastObjID, "recovered-obj")
	}
}

func TestDownloadWithResign_MissingObjectIDNotFound(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "", "")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	ec.recoverMediaRef = func(ctx context.Context, threadID int64, messageID string) (*mediaRef, error) {
		return nil, nil
	}

	resigner := &fakeResigner{path: "/new-path"}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if !errors.Is(err, errMediaNoLongerAvailable) {
		t.Errorf("got error %v, want errMediaNoLongerAvailable", err)
	}
	if resigner.callCount() != 0 {
		t.Errorf("resigner calls = %d, want 0", resigner.callCount())
	}
}

// --- recoverMediaRefFromHistory tests (finding 7) ---

// setupRecoverTestCache creates a cache with an encrypted thread of a known type
// and a message with an attachment, suitable for recoverMediaRefFromHistory tests.
func setupRecoverTestCache(t *testing.T, ec *encryptedClient, ref *mediaRef) *messageCache {
	t.Helper()
	cache := newMessageCache()
	cache.reset(12345)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: 99, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", time.Now().UnixMilli(), ref)
	ec.cache = cache
	return cache
}

func TestRecoverMediaRefFromHistory_FetchError(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "", "")
	setupRecoverTestCache(t, ec, ref)
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	fetcher := &historyTestFetcher{err: errors.New("fetch failed")}
	ec.historyFetcher = fetcher

	_, err := ec.recoverMediaRefFromHistory(context.Background(), 99, "msg-1")
	if !errors.Is(err, errMediaRefreshFailed) {
		t.Errorf("got error %v, want errMediaRefreshFailed", err)
	}
}

func TestRecoverMediaRefFromHistory_FetchNetworkError(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "", "")
	setupRecoverTestCache(t, ec, ref)
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	fetcher := &historyTestFetcher{err: context.DeadlineExceeded}
	ec.historyFetcher = fetcher

	_, err := ec.recoverMediaRefFromHistory(context.Background(), 99, "msg-1")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("got error %v, want context.DeadlineExceeded", err)
	}
}

func TestRecoverMediaRefFromHistory_NilPage(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "", "")
	setupRecoverTestCache(t, ec, ref)
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	fetcher := &historyTestFetcher{page: nil}
	ec.historyFetcher = fetcher

	result, err := ec.recoverMediaRefFromHistory(context.Background(), 99, "msg-1")
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != nil {
		t.Errorf("got result %v, want nil", result)
	}
}

func TestRecoverMediaRefFromHistory_MissingDevice(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "", "")
	setupRecoverTestCache(t, ec, ref)
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return nil, nil
	}
	ec.historyFetcher = &historyTestFetcher{}

	_, err := ec.recoverMediaRefFromHistory(context.Background(), 99, "msg-1")
	if !errors.Is(err, errMediaLinkExpiredNoHistory) {
		t.Errorf("got error %v, want errMediaLinkExpiredNoHistory", err)
	}
}

func TestRecoverMediaRefFromHistory_NoCache(t *testing.T) {
	ec := newResignTestClient()
	result, err := ec.recoverMediaRefFromHistory(context.Background(), 99, "msg-1")
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != nil {
		t.Errorf("got result %v, want nil", result)
	}
}

func TestRecoverMediaRefFromHistory_NoFetcher(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "", "")
	setupRecoverTestCache(t, ec, ref)

	result, err := ec.recoverMediaRefFromHistory(context.Background(), 99, "msg-1")
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != nil {
		t.Errorf("got result %v, want nil", result)
	}
}

// --- applyRecoveredMediaRefs tests (findings 4, 5, 7) ---

func TestApplyRecoveredMediaRefs_ExactMatch(t *testing.T) {
	ec := newResignTestClient()
	cache := newMessageCache()
	cache.reset(12345)

	// Store two messages with attachments lacking IDs
	oldRef1 := makeResignTestRef("/old-path-1?oe="+pastOE(), "", "")
	oldRef2 := makeResignTestRef("/old-path-2?oe="+pastOE(), "", "")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, oldRef1)
	cache.putEncryptedMessage(99, 1, "msg-2", "Shared an image: photo.jpg", 2000, oldRef2)
	ec.cache = cache

	thread := threadSnapshot{id: 99, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE}

	// Build decrypted messages for both
	consumer1 := makeTestDocumentMessage(t, "report.pdf", "application/pdf", 1024)
	consumer2 := makeTestDocumentMessage(t, "other.pdf", "application/pdf", 2048)
	decrypted1 := historyTestDecrypted(t, consumer1, "msg-1", "67890", 1000)
	decrypted2 := historyTestDecrypted(t, consumer2, "msg-2", "67890", 2000)

	messages := []*securehistory.DecryptedMessage{
		{ID: "archive-1", Message: decrypted1},
		{ID: "archive-2", Message: decrypted2},
	}

	// Request msg-1 specifically
	result, err := ec.applyRecoveredMediaRefs(context.Background(), thread, false, messages, 99, "msg-1")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result == nil {
		t.Fatal("expected a mediaRef for msg-1")
	}

	// Both attachments should have been updated (finding 4: update ALL on page)
	cache.mu.RLock()
	att1 := cache.encryptedAttachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	att2 := cache.encryptedAttachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-2"}]
	cache.mu.RUnlock()

	if att1.objectID == "" && att1.serverMediaType == "" {
		t.Error("msg-1 attachment was not updated with IDs")
	}
	if att2.objectID == "" && att2.serverMediaType == "" {
		t.Error("msg-2 attachment was not updated with IDs (batch update)")
	}
}

func TestApplyRecoveredMediaRefs_NoMatch(t *testing.T) {
	ec := newResignTestClient()
	cache := newMessageCache()
	cache.reset(12345)

	oldRef := makeResignTestRef("/old-path?oe="+pastOE(), "", "")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, oldRef)
	ec.cache = cache

	thread := threadSnapshot{id: 99, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE}

	// Build a decrypted message with a DIFFERENT message ID
	consumer := makeTestDocumentMessage(t, "report.pdf", "application/pdf", 1024)
	decrypted := historyTestDecrypted(t, consumer, "other-msg", "67890", 1000)
	messages := []*securehistory.DecryptedMessage{
		{ID: "archive-1", Message: decrypted},
	}

	// Request msg-1 but page has other-msg
	result, err := ec.applyRecoveredMediaRefs(context.Background(), thread, false, messages, 99, "msg-1")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result != nil {
		t.Errorf("got result %v, want nil (message not on page)", result)
	}
}

func TestApplyRecoveredMediaRefs_EmptyPage(t *testing.T) {
	ec := newResignTestClient()
	cache := newMessageCache()
	cache.reset(12345)
	ec.cache = cache

	thread := threadSnapshot{id: 99, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE}

	result, err := ec.applyRecoveredMediaRefs(context.Background(), thread, false, nil, 99, "msg-1")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result != nil {
		t.Errorf("got result %v, want nil", result)
	}
}

func TestApplyRecoveredMediaRefs_ContextCancel(t *testing.T) {
	ec := newResignTestClient()
	cache := newMessageCache()
	cache.reset(12345)
	ec.cache = cache

	thread := threadSnapshot{id: 99, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE}

	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	_, err := ec.applyRecoveredMediaRefs(ctx, thread, false, []*securehistory.DecryptedMessage{{ID: "x"}}, 99, "msg-1")
	if !errors.Is(err, context.Canceled) {
		t.Errorf("got error %v, want context.Canceled", err)
	}
}

// --- mergeRecoveredAttachment tests (findings 4, 5) ---

func TestMergeRecoveredAttachment_PreservesUnexpiredPath(t *testing.T) {
	cache := newMessageCache()
	cache.reset(12345)

	// Store an attachment with an unexpired path but no IDs
	oldRef := makeResignTestRef("/unexpired-path?oe="+futureOE(), "", "")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, oldRef)

	// Recovered ref has IDs but an expired path
	recoveredRef := makeResignTestRef("/expired-path?oe="+pastOE(), "new-obj", "image")

	merged := cache.mergeRecoveredAttachment(encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}, recoveredRef)
	if merged == nil {
		t.Fatal("expected a merged ref")
	}

	// IDs should come from the recovered ref
	if merged.objectID != "new-obj" || merged.serverMediaType != "image" {
		t.Errorf("merged IDs: objectID=%q type=%q, want new-obj/image", merged.objectID, merged.serverMediaType)
	}

	// DirectPath should be preserved from the stored (unexpired) ref
	path := merged.integral.GetDirectPath()
	if !strings.Contains(path, "unexpired-path") {
		t.Errorf("merged path = %q, want it to contain 'unexpired-path'", path)
	}
}

func TestMergeRecoveredAttachment_UsesRecoveredPathWhenStoredExpired(t *testing.T) {
	cache := newMessageCache()
	cache.reset(12345)

	// Store an attachment with an EXPIRED path and no IDs
	oldRef := makeResignTestRef("/expired-old?oe="+pastOE(), "", "")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, oldRef)

	// Recovered ref has IDs and an unexpired path
	recoveredRef := makeResignTestRef("/fresh-path?oe="+futureOE(), "new-obj", "image")

	merged := cache.mergeRecoveredAttachment(encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}, recoveredRef)
	if merged == nil {
		t.Fatal("expected a merged ref")
	}

	path := merged.integral.GetDirectPath()
	if !strings.Contains(path, "fresh-path") {
		t.Errorf("merged path = %q, want it to contain 'fresh-path'", path)
	}
}

func TestMergeRecoveredAttachment_SkipsCompleteAttachment(t *testing.T) {
	cache := newMessageCache()
	cache.reset(12345)

	// Store a complete attachment
	oldRef := makeResignTestRef("/path", "existing-obj", "image")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, oldRef)

	recoveredRef := makeResignTestRef("/new-path", "new-obj", "video")

	merged := cache.mergeRecoveredAttachment(encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}, recoveredRef)
	if merged != nil {
		t.Errorf("got merged %v, want nil (attachment already complete)", merged)
	}
}

func TestMergeRecoveredAttachment_SkipsUnknownMessage(t *testing.T) {
	cache := newMessageCache()
	cache.reset(12345)

	recoveredRef := makeResignTestRef("/path", "new-obj", "image")

	// No message exists for this key
	merged := cache.mergeRecoveredAttachment(encryptedAttachmentKey{threadID: 99, messageID: "nonexistent"}, recoveredRef)
	if merged != nil {
		t.Errorf("got merged %v, want nil (message not cached)", merged)
	}
}

// --- putEncryptedHistoryMessageWithReplyMode DirectPath preservation (finding 5) ---

func TestPutEncryptedHistoryMessage_PreservesUnexpiredPath(t *testing.T) {
	cache := newMessageCache()
	cache.reset(12345)

	// Store with unexpired path but no IDs
	oldRef := makeResignTestRef("/unexpired?oe="+futureOE(), "", "")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, oldRef)

	// Re-fetch with IDs but expired path
	newRef := makeResignTestRef("/expired?oe="+pastOE(), "new-obj", "image")
	updated := cache.putEncryptedHistoryMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, newRef)
	if !updated {
		t.Fatal("expected update")
	}

	cache.mu.RLock()
	att := cache.encryptedAttachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	cache.mu.RUnlock()

	if att.objectID != "new-obj" {
		t.Errorf("objectID = %q, want new-obj", att.objectID)
	}

	integral := &waMediaTransport.WAMediaTransport_Integral{}
	if err := proto.Unmarshal(att.integral, integral); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(integral.GetDirectPath(), "unexpired") {
		t.Errorf("path = %q, want it to preserve 'unexpired'", integral.GetDirectPath())
	}
}

func TestPutEncryptedHistoryMessageUpdatesAttachmentMissingObjectID(t *testing.T) {
	cache := newMessageCache()
	cache.reset(12345)

	oldRef := makeResignTestRef("/old-path", "", "")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, oldRef)

	cache.mu.RLock()
	existing := cache.encryptedAttachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	cache.mu.RUnlock()
	if existing.objectID != "" || existing.serverMediaType != "" {
		t.Fatalf("initial attachment should lack objectID/serverMediaType, got objectID=%q type=%q",
			existing.objectID, existing.serverMediaType)
	}

	newRef := makeResignTestRef("/new-path", "new-obj", "image")
	updated := cache.putEncryptedHistoryMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, newRef)
	if !updated {
		t.Fatal("expected putEncryptedHistoryMessage to return true when updating attachment")
	}

	cache.mu.RLock()
	updatedAtt := cache.encryptedAttachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	cache.mu.RUnlock()
	if updatedAtt.objectID != "new-obj" || updatedAtt.serverMediaType != "image" {
		t.Errorf("attachment not updated: objectID=%q serverMediaType=%q, want new-obj/image",
			updatedAtt.objectID, updatedAtt.serverMediaType)
	}

	anotherRef := makeResignTestRef("/another-path", "another-obj", "video")
	updated2 := cache.putEncryptedHistoryMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, anotherRef)
	if updated2 {
		t.Error("expected putEncryptedHistoryMessage to return false when attachment already has objectID")
	}

	cache.mu.RLock()
	final := cache.encryptedAttachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	cache.mu.RUnlock()
	if final.objectID != "new-obj" {
		t.Errorf("attachment was overwritten: objectID=%q, want new-obj", final.objectID)
	}
}

func TestPutEncryptedHistoryMessageKeepsCompleteAttachment(t *testing.T) {
	cache := newMessageCache()
	cache.reset(12345)

	ref := makeResignTestRef("/path", "obj-123", "image")
	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, ref)

	newRef := makeResignTestRef("/new-path", "new-obj", "video")
	updated := cache.putEncryptedHistoryMessage(99, 1, "msg-1", "Shared an image: photo.jpg", 1000, newRef)
	if updated {
		t.Error("expected false when attachment already has objectID/serverMediaType")
	}

	cache.mu.RLock()
	existing := cache.encryptedAttachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	cache.mu.RUnlock()
	if existing.objectID != "obj-123" {
		t.Errorf("attachment was overwritten: objectID=%q, want obj-123", existing.objectID)
	}
}

// --- Refreshed path persistence tests ---

func TestDownloadWithResign_RefreshedPathPersisted(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = int64(12345)
	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store == nil {
		t.Fatal("cache store did not open")
	}
	defer cache.closeStore()

	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+pastOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/refreshed-path?oe=" + futureOE()}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{data: []byte("payload")},
		},
	}
	ec.downloadMedia = dl.download

	cache.putEncryptedMessage(99, 1, "msg-1", "Shared an image: photo.jpg", time.Now().UnixMilli(), ref)
	ec.cache = cache
	ec.userID = userID

	_, err := ec.downloadWithResign(context.Background(), nil, 99, "msg-1", ref)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	cache.flush()
	snapshot := cache.snapshot()
	attachment, ok := snapshot.attachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	if !ok {
		t.Fatal("attachment not found in snapshot after resign")
	}
	integral := &waMediaTransport.WAMediaTransport_Integral{}
	if err := proto.Unmarshal(attachment.integral, integral); err != nil {
		t.Fatalf("failed to unmarshal integral: %v", err)
	}
	if !strings.Contains(integral.GetDirectPath(), "refreshed-path") {
		t.Errorf("persisted path = %q, want it to contain 'refreshed-path'", integral.GetDirectPath())
	}
	if attachment.objectID != "obj-123" || attachment.serverMediaType != "image" {
		t.Errorf("persisted objectID=%q serverMediaType=%q", attachment.objectID, attachment.serverMediaType)
	}

	cache.closeStore()
	cache2 := newMessageCache()
	cache2.reset(userID)
	cache2.openStore(userID)
	if cache2.store == nil {
		t.Fatal("cache store did not reopen")
	}
	defer cache2.closeStore()

	snapshot2 := cache2.snapshot()
	attachment2, ok := snapshot2.attachments[encryptedAttachmentKey{threadID: 99, messageID: "msg-1"}]
	if !ok {
		t.Fatal("attachment not found after reopening store")
	}
	integral2 := &waMediaTransport.WAMediaTransport_Integral{}
	if err := proto.Unmarshal(attachment2.integral, integral2); err != nil {
		t.Fatalf("failed to unmarshal integral after reopen: %v", err)
	}
	if !strings.Contains(integral2.GetDirectPath(), "refreshed-path") {
		t.Errorf("path after reopen = %q, want it to contain 'refreshed-path'", integral2.GetDirectPath())
	}
}

// --- Concurrent downloads test ---

func TestDownloadWithResign_Concurrent(t *testing.T) {
	ec := newResignTestClient()
	ref := makeResignTestRef("/path?oe="+futureOE(), "obj-123", "image")
	ec.storeEncryptedAttachment(99, "msg-1", ref)

	resigner := &fakeResigner{path: "/new-path"}
	ec.resigner = resigner
	ec.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return makeResignTestDevice(), nil
	}

	dl := &fakeDownloader{
		responses: []fakeDownloadResponse{
			{data: []byte("payload")},
		},
	}
	ec.downloadMedia = dl.download
	setupResignTestCache(ec, ref)

	const goroutines = 8
	var wg sync.WaitGroup
	errs := make([]error, goroutines)
	for i := 0; i < goroutines; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			localRef := makeResignTestRef("/path?oe="+futureOE(), "obj-123", "image")
			_, errs[idx] = ec.downloadWithResign(context.Background(), nil, 99, "msg-1", localRef)
		}(i)
	}
	wg.Wait()
	for i, err := range errs {
		if err != nil {
			t.Errorf("goroutine %d: unexpected error: %v", i, err)
		}
	}
}

// --- Migration v2->current test ---

func TestCacheStoreMigratesV2ToCurrent(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	const userID = int64(1104)
	dbPath := cacheStorePath(configDir, userID)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o700); err != nil {
		t.Fatal(err)
	}

	v2Schema := strings.Replace(cacheStoreSchema, `
	object_id TEXT NOT NULL DEFAULT '',
	server_media_type TEXT NOT NULL DEFAULT '',`, "", 1)
	v2Schema = strings.Replace(v2Schema, `
	width INTEGER NOT NULL DEFAULT 0,
	height INTEGER NOT NULL DEFAULT 0,`, "", 1)
	v2Schema = deriveCacheSchemaBeforeV5(t, v2Schema)

	db, err := sql.Open("sqlite3", encryptedSQLiteDSN(dbPath))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec(v2Schema); err != nil {
		db.Close()
		t.Fatalf("create v2 schema: %v", err)
	}

	ref := makeResignTestRef("/path?oe=abc", "obj-123", "image")
	attachment, ok := makeCachedEncryptedAttachment(ref)
	if !ok {
		db.Close()
		t.Fatal("could not create v2 attachment fixture")
	}
	attachment.objectID = ""
	attachment.serverMediaType = ""

	statements := []struct {
		query string
		args  []any
	}{
		{query: "PRAGMA user_version = 2"},
		{query: "INSERT INTO cache_meta (id, user_id, sequence) VALUES (1, ?, 7)", args: []any{userID}},
		{query: `INSERT INTO threads (id, lightspeed_id, name, snippet, snippet_sender, activity, folder,
			thread_type, encrypted, group_hint) VALUES (99, 55, 'Encrypted', 'snippet', 2, 10, 'inbox', 0, 1, 0)`},
		{query: `INSERT INTO messages (thread_id, id, offline_id, sender_id, text, timestamp, primary_sort,
			secondary_sort, sequence, from_me, local, attachment_ids, reply_to, reactions, unsent)
			VALUES (99, 'message', 'offline', 2, 'v2 text', 10, 10, 0, 1, 0, 0, '[]', '', 'null', 0)`},
		{query: `INSERT INTO encrypted_attachments (thread_id, message_id, name, image, media_type,
			advertised_size, integral, position) VALUES (99, 'message', ?, ?, ?, ?, ?, 0)`,
			args: []any{attachment.name, attachment.image, string(attachment.mediaType), attachment.advertisedSize, attachment.integral}},
	}
	for _, statement := range statements {
		if _, err = db.Exec(statement.query, statement.args...); err != nil {
			db.Close()
			t.Fatalf("populate v2 fixture: %v", err)
		}
	}
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}

	cache := newMessageCache()
	cache.reset(userID)
	cache.openStore(userID)
	if cache.store == nil {
		t.Fatal("real v2 database did not migrate")
	}
	defer cache.closeStore()

	var version int
	if err = cache.store.db.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != cacheStoreSchemaVersion {
		t.Fatalf("migrated schema version = %d, %v; want %d", version, err, cacheStoreSchemaVersion)
	}

	var objectID, serverMediaType string
	if err = cache.store.db.QueryRow(`SELECT object_id, server_media_type FROM encrypted_attachments
		WHERE thread_id = 99 AND message_id = 'message'`).Scan(&objectID, &serverMediaType); err != nil {
		t.Fatalf("failed to read migrated attachment: %v", err)
	}
	if objectID != "" || serverMediaType != "" {
		t.Errorf("migrated row: object_id=%q server_media_type=%q, want both empty", objectID, serverMediaType)
	}

	snapshot := cache.snapshot()
	att, ok := snapshot.attachments[encryptedAttachmentKey{threadID: 99, messageID: "message"}]
	if !ok {
		t.Fatal("migrated attachment not loaded into snapshot")
	}
	if att.objectID != "" || att.serverMediaType != "" {
		t.Errorf("loaded attachment: objectID=%q serverMediaType=%q, want both empty", att.objectID, att.serverMediaType)
	}
}

// --- Finding 1: sentinel errors pass through downloadEncrypted ---

// fakeSentinelDownloader implements encryptedAttachmentDownloader and returns a
// configurable error, used to test downloadEncrypted's error handling.
type fakeSentinelDownloader struct {
	err error
}

func (f *fakeSentinelDownloader) Close() {}

func (f *fakeSentinelDownloader) HasAttachment(threadID int64, messageID string) bool {
	return true
}

func (f *fakeSentinelDownloader) DownloadAttachment(ctx context.Context, threadID int64, messageID string) ([]byte, error) {
	return nil, f.err
}

func TestDownloadEncrypted_SentinelErrorsPassThrough(t *testing.T) {
	tests := []struct {
		name     string
		sentinel error
		wantText string
	}{
		{"link expired no history", errMediaLinkExpiredNoHistory, "photo or video link expired; restore history with your PIN to load it"},
		{"no longer available", errMediaNoLongerAvailable, "no longer available on Messenger"},
		{"refresh failed", errMediaRefreshFailed, "could not refresh the expired photo or video link; press o to retry"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a := newApp()
			defer a.cancel()

			downloader := &fakeSentinelDownloader{err: test.sentinel}
			state := transferAppState{
				thread:    threadSnapshot{id: 99, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE},
				encrypted: downloader,
			}

			_, err := a.downloadEncrypted(context.Background(), state, "msg-1")
			if err == nil {
				t.Fatal("expected an error")
			}
			if err.Error() != test.wantText {
				t.Errorf("got %q, want %q", err.Error(), test.wantText)
			}
		})
	}
}

func TestDownloadEncrypted_NonSentinelErrorUsesSafeNetwork(t *testing.T) {
	a := newApp()
	defer a.cancel()

	downloader := &fakeSentinelDownloader{err: errors.New("some internal error with secret data")}
	state := transferAppState{
		thread:    threadSnapshot{id: 99, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE},
		encrypted: downloader,
	}

	_, err := a.downloadEncrypted(context.Background(), state, "msg-1")
	if err == nil {
		t.Fatal("expected an error")
	}
	// Should be sanitized by safeNetworkError, not leak the internal error
	if err.Error() != "encrypted attachment download failed; check the connection and retry" {
		t.Errorf("got %q, want safe fallback", err.Error())
	}
	if strings.Contains(err.Error(), "secret") {
		t.Error("internal error text leaked")
	}
}

func TestDownloadEncrypted_ContextErrorUsesSafeNetwork(t *testing.T) {
	a := newApp()
	defer a.cancel()

	downloader := &fakeSentinelDownloader{err: context.DeadlineExceeded}
	state := transferAppState{
		thread:    threadSnapshot{id: 99, encrypted: true, threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE},
		encrypted: downloader,
	}

	_, err := a.downloadEncrypted(context.Background(), state, "msg-1")
	if err == nil {
		t.Fatal("expected an error")
	}
	if err.Error() != "Messenger request timed out; check the network and retry" {
		t.Errorf("got %q, want timeout message", err.Error())
	}
}

// --- Finding 6: debug log does not leak sensitive data ---

func TestDebugLog_NoSensitiveDataLeak(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)

	// Log all the media reasons that could potentially leak
	writeEncryptedDebugLog("media", "link expired")
	writeEncryptedDebugLog("media", "download http 403")
	writeEncryptedDebugLog("media", "download http 404")
	writeEncryptedDebugLog("media", "download http 410")
	writeEncryptedDebugLog("media", "ids recovered from archive")
	writeEncryptedDebugLog("media", "ids not found in archive")
	writeEncryptedDebugLog("media", "resign ok")
	writeEncryptedDebugLog("media", "resign failed: network")
	writeEncryptedDebugLog("media", "download after resign ok")
	writeEncryptedDebugLog("media", "download after resign failed")
	writeEncryptedDebugLog("media", mediaDebugResignRefusedPrefix+"ATTACHMENT_EXPIRED")

	// Try to inject sensitive data - these should be rejected
	writeEncryptedDebugLog("media", "/secret/path?oe=abc123&token=xyz")
	writeEncryptedDebugLog("media", "resign refused: /secret/path")
	writeEncryptedDebugLog("media", "message-id-12345")
	writeEncryptedDebugLog("media", "object-id-secret")
	writeEncryptedDebugLog("kind-that-does-not-exist", "link expired")

	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	content := string(data)

	// Verify the valid reasons are present
	for _, reason := range []string{
		"link expired", "download http 403", "download http 404", "download http 410",
		"ids recovered from archive", "ids not found in archive", "resign ok",
		"resign failed: network", "download after resign ok", "download after resign failed",
		"resign refused: ATTACHMENT_EXPIRED",
	} {
		if !strings.Contains(content, reason) {
			t.Errorf("missing expected reason %q in log", reason)
		}
	}

	// Verify sensitive data is NOT present
	for _, sensitive := range []string{
		"/secret/path", "oe=abc123", "token=xyz", "message-id-12345", "object-id-secret",
	} {
		if strings.Contains(content, sensitive) {
			t.Errorf("SENSITIVE DATA LEAKED: %q found in log", sensitive)
		}
	}
}

func TestDebugLog_ResignRefusedEnumSanitized(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)

	// These should be rejected because the enum is not properly sanitized
	writeEncryptedDebugLog("media", mediaDebugResignRefusedPrefix+"lowercase")
	writeEncryptedDebugLog("media", mediaDebugResignRefusedPrefix+"/path/to/secret")
	writeEncryptedDebugLog("media", mediaDebugResignRefusedPrefix+"enum with spaces")
	writeEncryptedDebugLog("media", mediaDebugResignRefusedPrefix+strings.Repeat("A", 50))

	// Also write one valid entry to ensure the file exists
	writeEncryptedDebugLog("media", "resign ok")

	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	content := string(data)

	// The valid entry should be present
	if !strings.Contains(content, "resign ok") {
		t.Error("valid reason missing from log")
	}

	// None of the unsanitized enums should appear
	if strings.Contains(content, "lowercase") {
		t.Error("unsanitized lowercase enum was logged")
	}
	if strings.Contains(content, "/path/to/secret") {
		t.Error("path was logged in enum")
	}
	if strings.Contains(content, "enum with spaces") {
		t.Error("enum with spaces was logged")
	}
	// The 50-char enum should have been rejected (exceeds 40 char limit after sanitization check)
	if strings.Contains(content, strings.Repeat("A", 41)) {
		t.Error("overlong enum was logged")
	}
}
