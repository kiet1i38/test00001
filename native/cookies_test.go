package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/types"
)

func setFixtureMode(path string, mode os.FileMode) error {
	if mode == 0600 {
		return restrictPath(path, mode)
	}
	return broadenFixture(path)
}

func writeCookieTestFile(t *testing.T, contents string, mode os.FileMode) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "cookies.json")
	if err := os.WriteFile(path, []byte(contents), mode); err != nil {
		t.Fatal(err)
	}
	if err := setFixtureMode(path, mode); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadCookiesValidPrivateJSONObject(t *testing.T) {
	path := writeCookieTestFile(t, `{"c_user":"12345","xs":"secret-xs","datr":"private-datr"}`, 0o600)
	jar, err := loadCookies(path)
	if err != nil {
		t.Fatalf("loadCookies returned error: %v", err)
	}
	if jar.Platform != types.Facebook || jar.GetUserID() != 12345 {
		t.Fatalf("unexpected cookie identity: platform %v user %d", jar.Platform, jar.GetUserID())
	}
}

func TestLoadCookiesRejectsBroadPermissionsWithoutLeakingSecrets(t *testing.T) {
	path := writeCookieTestFile(t, `{"c_user":"12345","xs":"do-not-print","datr":"also-private"}`, 0o644)
	_, err := loadCookies(path)
	if err == nil || !strings.Contains(err.Error(), cookiePermissionHint) {
		t.Fatalf("expected actionable permissions error, got %v", err)
	}
	if strings.Contains(err.Error(), "do-not-print") || strings.Contains(err.Error(), "also-private") {
		t.Fatalf("permission error leaked cookie values: %v", err)
	}
}

func TestLoadCookiesActionableErrorsDoNotEchoValues(t *testing.T) {
	tests := map[string]string{
		"missing datr":   `{"c_user":"12345","xs":"do-not-print"}`,
		"invalid c_user": `{"c_user":"invalid-secret","xs":"do-not-print","datr":"private-datr"}`,
		"wrong type":     `{"c_user":"12345","xs":123,"datr":"private-datr"}`,
		"malformed":      `{"c_user":"12345","xs":"do-not-print",`,
	}
	for name, contents := range tests {
		t.Run(name, func(t *testing.T) {
			path := writeCookieTestFile(t, contents, 0o600)
			_, err := loadCookies(path)
			if err == nil {
				t.Fatal("loadCookies unexpectedly succeeded")
			}
			for _, secret := range []string{"do-not-print", "invalid-secret", "private-datr"} {
				if strings.Contains(err.Error(), secret) {
					t.Fatalf("error leaked %q: %v", secret, err)
				}
			}
		})
	}
}

func TestLoadCookiesMissingFileIsActionable(t *testing.T) {
	path := filepath.Join(t.TempDir(), "missing.json")
	_, err := loadCookies(path)
	if err == nil || !strings.Contains(err.Error(), "m-tui login") {
		t.Fatalf("expected setup guidance, got %v", err)
	}
}
