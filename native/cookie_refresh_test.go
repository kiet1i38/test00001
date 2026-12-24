package main

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/cookies"
	"go.mau.fi/mautrix-meta/pkg/messagix/types"
)

func refreshTestValues() map[string]string {
	return map[string]string{
		"c_user": "12345",
		"xs":     "fake-xs-old",
		"datr":   "fake-datr-old",
		"fr":     "fake-fr-old",
		"sb":     "fake-sb-old",
	}
}

func writeRefreshTestFile(t *testing.T, path string, values map[string]string) {
	t.Helper()
	encoded, err := json.Marshal(values)
	if err != nil {
		t.Fatal("could not encode synthetic cookie fixture")
	}
	encoded = append(encoded, '\n')
	if err := os.WriteFile(path, encoded, 0o600); err != nil {
		t.Fatal("could not write synthetic cookie fixture")
	}
	if err := restrictPath(path, 0o600); err != nil {
		t.Fatal("could not set synthetic cookie fixture mode")
	}
}

func readRefreshTestBytes(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal("could not read synthetic cookie fixture")
	}
	return data
}

func readRefreshTestValues(t *testing.T, path string) map[string]string {
	t.Helper()
	var values map[string]string
	if err := json.Unmarshal(readRefreshTestBytes(t, path), &values); err != nil {
		t.Fatal("synthetic cookie fixture is not valid JSON")
	}
	return values
}

func newRefreshTestJar(values map[string]string) *cookies.Cookies {
	converted := make(map[cookies.MetaCookieName]string, len(values))
	for name, value := range values {
		converted[cookies.MetaCookieName(name)] = value
	}
	jar := &cookies.Cookies{Platform: types.Facebook}
	jar.UpdateValues(converted)
	return jar
}

func requireRefreshTestValues(t *testing.T, path string, want map[string]string) {
	t.Helper()
	if got := readRefreshTestValues(t, path); !reflect.DeepEqual(got, want) {
		t.Fatal("synthetic cookie file has unexpected names or values")
	}
}

func TestCookieRefresherWritesOnlyAllowedChangedValuesAtomically(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cookies.json")
	initial := refreshTestValues()
	initial["presence"] = "fake-not-allowed"
	writeRefreshTestFile(t, path, initial)
	jar := newRefreshTestJar(initial)
	refresher := newCookieRefresher(path, jar, 12345)
	jar.Set(cookies.FBCookieXS, "fake-xs-new")
	jar.Set(cookies.FBCookieFR, "")
	jar.Set(cookies.MetaCookieName("presence"), "fake-new-not-allowed")
	// Stat an open handle to capture the Windows file ID before replacement.
	beforeFile, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	beforeInfo, err := beforeFile.Stat()
	beforeFile.Close()
	if err != nil {
		t.Fatal("could not stat synthetic cookie fixture")
	}

	written, err := refresher.flush()
	if err != nil || !written {
		t.Fatalf("changed valid jar was not written: written=%t err=%v", written, err)
	}
	want := map[string]string{
		"c_user": "12345",
		"xs":     "fake-xs-new",
		"datr":   "fake-datr-old",
		"sb":     "fake-sb-old",
	}
	requireRefreshTestValues(t, path, want)
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal("could not stat replacement cookie file")
	}
	if !isPrivate(path, info, 0o600) {
		t.Fatal("replacement cookie file is not mode 0600")
	}
	if os.SameFile(beforeInfo, info) {
		t.Fatal("replacement did not use a new file")
	}
	entries, err := os.ReadDir(filepath.Dir(path))
	if err != nil || len(entries) != 1 || entries[0].Name() != "cookies.json" {
		t.Fatal("atomic replacement left a temporary file behind")
	}
	if data := readRefreshTestBytes(t, path); len(data) == 0 || data[len(data)-1] != '\n' || !json.Valid(data) {
		t.Fatal("replacement is not newline-terminated valid JSON")
	}
	if _, err := loadCookies(path); err != nil {
		t.Fatal("replacement is not accepted by loadCookies")
	}

	beforeNoOp := readRefreshTestBytes(t, path)
	written, err = refresher.flush()
	if err != nil || written {
		t.Fatalf("unchanged jar caused a write: written=%t err=%v", written, err)
	}
	if !reflect.DeepEqual(beforeNoOp, readRefreshTestBytes(t, path)) {
		t.Fatal("unchanged jar altered the cookie file")
	}
}

func TestCookieRefresherNoOpPreservesUnrecognizedNames(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cookies.json")
	initial := refreshTestValues()
	initial["presence"] = "fake-preserved-on-no-op"
	writeRefreshTestFile(t, path, initial)
	before := readRefreshTestBytes(t, path)
	refresher := newCookieRefresher(path, newRefreshTestJar(initial), 12345)

	written, err := refresher.flush()
	if err != nil || written {
		t.Fatalf("no-op flush wrote the file: written=%t err=%v", written, err)
	}
	if !reflect.DeepEqual(before, readRefreshTestBytes(t, path)) {
		t.Fatal("no-op flush removed or rewrote existing data")
	}
}

func TestCookieRefresherRefusesMissingRequiredCookies(t *testing.T) {
	for _, name := range []string{"c_user", "xs", "datr"} {
		t.Run(name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "cookies.json")
			initial := refreshTestValues()
			writeRefreshTestFile(t, path, initial)
			before := readRefreshTestBytes(t, path)
			jar := newRefreshTestJar(initial)
			refresher := newCookieRefresher(path, jar, 12345)
			jar.Set(cookies.MetaCookieName(name), "")

			written, err := refresher.flush()
			if err != nil || written {
				t.Fatalf("missing required cookie was written: written=%t err=%v", written, err)
			}
			if !reflect.DeepEqual(before, readRefreshTestBytes(t, path)) {
				t.Fatal("missing required cookie destroyed the saved sign-in")
			}
		})
	}
}

func TestCookieRefresherRefusesDifferentAccount(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cookies.json")
	initial := refreshTestValues()
	writeRefreshTestFile(t, path, initial)
	before := readRefreshTestBytes(t, path)
	jar := newRefreshTestJar(initial)
	refresher := newCookieRefresher(path, jar, 12345)
	jar.Set(cookies.FBCookieCUser, "67890")
	jar.Set(cookies.FBCookieXS, "fake-xs-new")

	written, err := refresher.flush()
	if err != nil || written {
		t.Fatalf("different account was written: written=%t err=%v", written, err)
	}
	if !reflect.DeepEqual(before, readRefreshTestBytes(t, path)) {
		t.Fatal("different account replaced the saved sign-in")
	}
}

func TestCookieRefresherRefusesWriteAfterAuthRejection(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cookies.json")
	initial := refreshTestValues()
	writeRefreshTestFile(t, path, initial)
	before := readRefreshTestBytes(t, path)
	jar := newRefreshTestJar(initial)
	refresher := newCookieRefresher(path, jar, 12345)
	refresher.Reject()
	jar.Set(cookies.FBCookieXS, "fake-xs-new")

	written, err := refresher.flush()
	if err != nil || written {
		t.Fatalf("auth-rejected jar was written: written=%t err=%v", written, err)
	}
	if !reflect.DeepEqual(before, readRefreshTestBytes(t, path)) {
		t.Fatal("auth rejection destroyed the saved sign-in")
	}
}

func TestCookieRefresherLeavesExternallyChangedFileAlone(t *testing.T) {
	t.Run("since load", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "cookies.json")
		initial := refreshTestValues()
		writeRefreshTestFile(t, path, initial)
		jar := newRefreshTestJar(initial)
		refresher := newCookieRefresher(path, jar, 12345)
		jar.Set(cookies.FBCookieXS, "fake-xs-from-helper")
		external := refreshTestValues()
		external["xs"] = "fake-xs-from-other-terminal"
		writeRefreshTestFile(t, path, external)

		written, err := refresher.flush()
		if written || !errors.Is(err, errCookieFileChanged) {
			t.Fatalf("external replacement was overwritten: written=%t err=%v", written, err)
		}
		requireRefreshTestValues(t, path, external)
	})

	t.Run("since last write", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "cookies.json")
		initial := refreshTestValues()
		writeRefreshTestFile(t, path, initial)
		jar := newRefreshTestJar(initial)
		refresher := newCookieRefresher(path, jar, 12345)
		jar.Set(cookies.FBCookieXS, "fake-xs-first-write")
		if written, err := refresher.flush(); err != nil || !written {
			t.Fatalf("initial refresh failed: written=%t err=%v", written, err)
		}
		external := refreshTestValues()
		external["xs"] = "fake-xs-external-after-write"
		writeRefreshTestFile(t, path, external)
		jar.Set(cookies.FBCookieXS, "fake-xs-second-helper-write")

		written, err := refresher.flush()
		if written || !errors.Is(err, errCookieFileChanged) {
			t.Fatalf("file changed after our write was overwritten: written=%t err=%v", written, err)
		}
		requireRefreshTestValues(t, path, external)
	})
}

func TestCookieRefresherHandlesSymlinksAndModesLikeLoad(t *testing.T) {
	t.Run("symlink", func(t *testing.T) {
		directory := t.TempDir()
		target := filepath.Join(directory, "target.json")
		link := filepath.Join(directory, "cookies.json")
		initial := refreshTestValues()
		writeRefreshTestFile(t, target, initial)
		before := readRefreshTestBytes(t, target)
		if err := os.Symlink(target, link); err != nil {
			if symlinkPrivilegeMissing(err) {
				t.Skip("Windows symlink privilege unavailable")
			}
			t.Fatal("could not create synthetic symlink")
		}
		jar := newRefreshTestJar(initial)
		refresher := newCookieRefresher(link, jar, 12345)
		jar.Set(cookies.FBCookieXS, "fake-xs-new")
		if written, err := refresher.flush(); err != nil || written {
			t.Fatalf("symlink was written: written=%t err=%v", written, err)
		}
		if !reflect.DeepEqual(before, readRefreshTestBytes(t, target)) {
			t.Fatal("symlink target was modified")
		}
		if info, err := os.Lstat(link); err != nil || info.Mode()&os.ModeSymlink == 0 {
			t.Fatal("symlink was replaced")
		}
	})

	t.Run("broad mode", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "cookies.json")
		initial := refreshTestValues()
		writeRefreshTestFile(t, path, initial)
		if err := setFixtureMode(path, 0o644); err != nil {
			t.Fatal("could not set synthetic broad mode")
		}
		before := readRefreshTestBytes(t, path)
		jar := newRefreshTestJar(initial)
		refresher := newCookieRefresher(path, jar, 12345)
		jar.Set(cookies.FBCookieXS, "fake-xs-new")
		if written, err := refresher.flush(); err != nil || written {
			t.Fatalf("broad-mode file was written: written=%t err=%v", written, err)
		}
		if !reflect.DeepEqual(before, readRefreshTestBytes(t, path)) {
			t.Fatal("broad-mode file was modified")
		}
		if info, err := os.Stat(path); err != nil || isPrivate(path, info, 0o600) {
			t.Fatal("refresher changed the existing file mode")
		}
	})
}

func TestCookieRefresherPeriodicAndCleanShutdownFlush(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cookies.json")
	initial := refreshTestValues()
	writeRefreshTestFile(t, path, initial)
	jar := newRefreshTestJar(initial)
	refresher := newCookieRefresher(path, jar, 12345)
	jar.Set(cookies.FBCookieXS, "fake-xs-at-start")
	refresher.startWithInterval(context.Background(), 5*time.Millisecond)
	defer refresher.Close()
	requireRefreshTestValues(t, path, map[string]string{
		"c_user": "12345", "xs": "fake-xs-at-start", "datr": "fake-datr-old",
		"fr": "fake-fr-old", "sb": "fake-sb-old",
	})

	jar.Set(cookies.FBCookieXS, "fake-xs-periodic")
	deadline := time.Now().Add(time.Second)
	for {
		values := readRefreshTestValues(t, path)
		if values["xs"] == "fake-xs-periodic" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("periodic cookie refresh did not run")
		}
		time.Sleep(5 * time.Millisecond)
	}
	jar.Set(cookies.FBCookieXS, "fake-xs-at-close")
	refresher.Close()
	values := readRefreshTestValues(t, path)
	if values["xs"] != "fake-xs-at-close" {
		t.Fatal("clean shutdown did not flush the latest synthetic value")
	}
}

func TestCookieRefresherUnavailableFileIsNonFatal(t *testing.T) {
	path := filepath.Join(t.TempDir(), "missing", "cookies.json")
	jar := newRefreshTestJar(refreshTestValues())
	refresher := newCookieRefresher(path, jar, 12345)
	jar.Set(cookies.FBCookieXS, "fake-xs-new")
	if written, err := refresher.flush(); err != nil || written {
		t.Fatalf("unavailable file escaped as a messaging failure: written=%t err=%v", written, err)
	}
	refresher.startWithInterval(context.Background(), time.Hour)
	refresher.Close()
}
