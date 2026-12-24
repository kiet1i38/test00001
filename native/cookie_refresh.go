package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"sync"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/cookies"
)

const cookieRefreshInterval = time.Minute

var errCookieFileChanged = errors.New("cookie file changed; refresh skipped")

var allowedStoredCookieNames = map[string]struct{}{
	"c_user": {},
	"datr":   {},
	"fr":     {},
	"sb":     {},
	"xs":     {},
}

type cookieFileFingerprint struct {
	info   os.FileInfo
	digest [sha256.Size]byte
}

type cookieFileSnapshot struct {
	values      map[string]string
	fingerprint cookieFileFingerprint
}

func makeCookieFileFingerprint(info os.FileInfo, data []byte) cookieFileFingerprint {
	return cookieFileFingerprint{info: info, digest: sha256.Sum256(data)}
}

func (f cookieFileFingerprint) equal(other cookieFileFingerprint) bool {
	return f.info != nil && other.info != nil &&
		os.SameFile(f.info, other.info) &&
		f.info.Size() == other.info.Size() &&
		f.info.ModTime().Equal(other.info.ModTime()) &&
		f.digest == other.digest
}

// readCookieSnapshot applies the same final-path and permission checks as
// loadCookies. The digest also catches a replacement with identical metadata.
func readCookieSnapshot(path string) (cookieFileSnapshot, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return cookieFileSnapshot{}, err
	}
	if !info.Mode().IsRegular() || !isPrivate(path, info, 0o600) {
		return cookieFileSnapshot{}, errors.New("cookie file is not a private regular file")
	}
	file, err := os.Open(path)
	if err != nil {
		return cookieFileSnapshot{}, err
	}
	defer file.Close()
	openedInfo, err := file.Stat()
	if err != nil {
		return cookieFileSnapshot{}, err
	}
	if !openedInfo.Mode().IsRegular() || !os.SameFile(info, openedInfo) || !isPrivate(path, openedInfo, 0o600) {
		return cookieFileSnapshot{}, errors.New("cookie file is not a private regular file")
	}
	data, err := io.ReadAll(io.LimitReader(file, maxCookieFileSize+1))
	if err != nil {
		return cookieFileSnapshot{}, err
	}
	if len(data) > maxCookieFileSize {
		return cookieFileSnapshot{}, errors.New("cookie file is too large")
	}
	var values map[string]string
	if err := json.Unmarshal(data, &values); err != nil {
		return cookieFileSnapshot{}, err
	}
	if values == nil {
		return cookieFileSnapshot{}, errors.New("cookie file must contain a JSON object")
	}
	if err := validateCookieValues(values); err != nil {
		return cookieFileSnapshot{}, err
	}
	return cookieFileSnapshot{
		values:      values,
		fingerprint: makeCookieFileFingerprint(openedInfo, data),
	}, nil
}

func normalizedCookieValues(values map[string]string) map[string]string {
	normalized := make(map[string]string)
	for name, value := range values {
		if _, allowed := allowedStoredCookieNames[name]; allowed && value != "" {
			normalized[name] = value
		}
	}
	return normalized
}

func normalizedJarCookieValues(values map[cookies.MetaCookieName]string) map[string]string {
	normalized := make(map[string]string)
	for name, value := range values {
		stringName := string(name)
		if _, allowed := allowedStoredCookieNames[stringName]; allowed && value != "" {
			normalized[stringName] = value
		}
	}
	return normalized
}

type cookieRefresher struct {
	path      string
	jar       *cookies.Cookies
	accountID int64

	mu              sync.Mutex
	baseline        map[string]string
	fingerprint     cookieFileFingerprint
	authRejected    bool
	identityBlocked bool
	fileBlocked     bool

	lifeMu  sync.Mutex
	started bool
	stopped bool
	stopCh  chan struct{}
	doneCh  chan struct{}
}

// newCookieRefresher takes its baseline before the client can update the jar.
// A snapshot failure disables persistence without preventing messaging.
func newCookieRefresher(path string, jar *cookies.Cookies, accountID int64) *cookieRefresher {
	refresher := &cookieRefresher{
		path:      path,
		jar:       jar,
		accountID: accountID,
		stopCh:    make(chan struct{}),
	}
	snapshot, err := readCookieSnapshot(path)
	if err != nil {
		refresher.fileBlocked = true
		return refresher
	}
	refresher.baseline = normalizedCookieValues(snapshot.values)
	refresher.fingerprint = snapshot.fingerprint
	if jar == nil || !maps.Equal(refresher.baseline, normalizedJarCookieValues(jar.GetAll())) {
		// The file changed between loadCookies and this snapshot. Never
		// replace the newer file with the older in-memory jar.
		refresher.fileBlocked = true
	}
	return refresher
}

func (r *cookieRefresher) setAccountID(accountID int64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.accountID = accountID
	if accountID <= 0 || r.jar == nil || r.jar.GetUserID() != accountID {
		r.identityBlocked = true
	}
}

// Reject permanently disables writes for this session after an auth rejection.
func (r *cookieRefresher) Reject() {
	if r == nil {
		return
	}
	r.mu.Lock()
	r.authRejected = true
	r.mu.Unlock()
}

// flush writes only a changed, valid, same-account jar. It returns whether a
// replacement occurred; filesystem errors are returned for tests but ignored
// by the messaging path.
func (r *cookieRefresher) flush() (bool, error) {
	if r == nil {
		return false, nil
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.authRejected || r.identityBlocked || r.fileBlocked || r.jar == nil {
		return false, nil
	}

	desired := normalizedJarCookieValues(r.jar.GetAll())
	if maps.Equal(desired, r.baseline) {
		return false, nil
	}
	// Validation failures are a reason to skip, not to disturb messaging or
	// to replace a known-good file with an incomplete sign-in.
	if err := validateCookieValues(desired); err != nil {
		return false, nil
	}
	if r.accountID <= 0 || r.jar.GetUserID() != r.accountID {
		r.identityBlocked = true
		return false, nil
	}

	current, err := readCookieSnapshot(r.path)
	if err != nil {
		r.fileBlocked = true
		return false, err
	}
	if !r.fingerprint.equal(current.fingerprint) {
		r.fileBlocked = true
		return false, errCookieFileChanged
	}
	encoded, err := json.Marshal(desired)
	if err != nil {
		return false, err
	}
	encoded = append(encoded, '\n')
	fingerprint, err := writeCookieFileAtomic(r.path, encoded, r.fingerprint)
	if err != nil {
		if errors.Is(err, errCookieFileChanged) {
			r.fileBlocked = true
		}
		return false, err
	}
	r.baseline = desired
	r.fingerprint = fingerprint
	return true, nil
}

func (r *cookieRefresher) Flush() error {
	_, err := r.flush()
	return err
}

func writeCookieFileAtomic(path string, data []byte, expected cookieFileFingerprint) (cookieFileFingerprint, error) {
	directory := filepath.Dir(path)
	temporary, err := os.CreateTemp(directory, ".cookies-*.tmp")
	if err != nil {
		return cookieFileFingerprint{}, err
	}
	temporaryName := temporary.Name()
	closed := false
	renamed := false
	defer func() {
		if !closed {
			_ = temporary.Close()
		}
		if !renamed {
			_ = os.Remove(temporaryName)
		}
	}()
	if err := restrictFile(temporaryName, temporary); err != nil {
		return cookieFileFingerprint{}, err
	}
	if _, err := temporary.Write(data); err != nil {
		return cookieFileFingerprint{}, err
	}
	if err := temporary.Sync(); err != nil {
		return cookieFileFingerprint{}, err
	}
	if err := temporary.Close(); err != nil {
		closed = true
		return cookieFileFingerprint{}, err
	}
	closed = true

	// Check again after the temp file is durable, immediately before rename.
	current, err := readCookieSnapshot(path)
	if err != nil {
		return cookieFileFingerprint{}, err
	}
	if !expected.equal(current.fingerprint) {
		return cookieFileFingerprint{}, errCookieFileChanged
	}
	if err := os.Rename(temporaryName, path); err != nil {
		return cookieFileFingerprint{}, err
	}
	renamed = true
	// Directory fsync is best-effort on platforms that do not support it.
	if dir, err := os.Open(directory); err == nil {
		_ = dir.Sync()
		_ = dir.Close()
	}
	info, err := os.Lstat(path)
	if err != nil {
		return cookieFileFingerprint{}, err
	}
	if !info.Mode().IsRegular() || !isPrivate(path, info, 0o600) {
		return cookieFileFingerprint{}, errors.New("replacement cookie file is not private")
	}
	return makeCookieFileFingerprint(info, data), nil
}

func (r *cookieRefresher) start(ctx context.Context) {
	r.startWithInterval(ctx, cookieRefreshInterval)
}

func (r *cookieRefresher) startWithInterval(ctx context.Context, interval time.Duration) {
	if r == nil {
		return
	}
	r.lifeMu.Lock()
	defer r.lifeMu.Unlock()
	if r.started || r.stopped {
		return
	}
	// Finish the initial write before marking the lifecycle as started, so a
	// concurrent stop cannot leave an untracked goroutine or a late write.
	_, _ = r.flush()
	r.started = true
	r.doneCh = make(chan struct{})
	go r.run(ctx, interval, r.doneCh)
}

func (r *cookieRefresher) run(ctx context.Context, interval time.Duration, done chan<- struct{}) {
	defer close(done)
	if ctx == nil {
		ctx = context.Background()
	}
	if interval <= 0 {
		interval = cookieRefreshInterval
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-r.stopCh:
			return
		case <-ticker.C:
			_, _ = r.flush()
		}
	}
}

func (r *cookieRefresher) stop() {
	if r == nil {
		return
	}
	r.lifeMu.Lock()
	if !r.stopped {
		r.stopped = true
		close(r.stopCh)
	}
	started := r.started
	done := r.doneCh
	r.lifeMu.Unlock()
	if started && done != nil {
		<-done
	}
}

// Close stops periodic checks and makes one final best-effort write.
func (r *cookieRefresher) Close() {
	if r == nil {
		return
	}
	r.stop()
	_ = r.Flush()
}
