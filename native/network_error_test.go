package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/httpclient"
)

func TestSafeNetworkErrorAuthMessagesAndDebugReasons(t *testing.T) {
	const secret = "fake-private-token-value"
	tests := []struct {
		name      string
		err       error
		want      string
		debugKind string
	}{
		{
			name:      "token invalidated",
			err:       httpclient.ErrTokenInvalidated,
			want:      "Facebook ended this sign-in. Quit and run 'm-tui login' to sign in again.",
			debugKind: "token_invalidated",
		},
		{
			name:      "challenge redirect",
			err:       httpclient.RedirectedError{Type: httpclient.ErrChallengeRequired, URL: "https://facebook.com/challenge?token=" + secret},
			want:      "Facebook wants you to confirm your identity. Open facebook.com in a browser, finish the check, then sign in again.",
			debugKind: "challenge_required",
		},
		{
			name:      "checkpoint redirect",
			err:       httpclient.RedirectedError{Type: httpclient.ErrCheckpointRequired, URL: "https://facebook.com/checkpoint?token=" + secret},
			want:      "Facebook wants you to complete a security check. Open facebook.com in a browser, finish the check, then sign in again.",
			debugKind: "checkpoint_required",
		},
		{
			name:      "consent",
			err:       httpclient.ErrConsentRequired,
			want:      "Facebook requires consent before this sign-in can continue. Review the request at facebook.com, then run 'm-tui login' to sign in again.",
			debugKind: "consent_required",
		},
		{
			name:      "suspended",
			err:       httpclient.ErrAccountSuspended,
			want:      "Facebook has suspended this account. Resolve the suspension at facebook.com, then run 'm-tui login' to sign in again.",
			debugKind: "account_suspended",
		},
	}
	seen := make(map[string]struct{}, len(tests))
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			logPath := filepath.Join(t.TempDir(), "debug.log")
			t.Setenv("M_TUI_DEBUG_LOG", logPath)
			got := safeNetworkError(test.err, "fallback must not be used")
			if got != test.want {
				t.Fatalf("unexpected safe error message: %q", got)
			}
			if _, duplicate := seen[got]; duplicate {
				t.Fatal("auth error messages are not distinct")
			}
			seen[got] = struct{}{}
			for _, forbidden := range []string{"http://", "https://", secret} {
				if strings.Contains(got, forbidden) {
					t.Fatal("safe error contains a URL or private value")
				}
			}
			logData, err := os.ReadFile(logPath)
			if err != nil {
				t.Fatal("auth debug reason was not written")
			}
			logText := string(logData)
			if !strings.Contains(logText, "kind=network") || !strings.Contains(logText, test.debugKind) {
				t.Fatal("auth debug reason has the wrong kind")
			}
			if strings.Contains(logText, secret) || strings.Contains(logText, "https://") {
				t.Fatal("auth debug reason leaked private content")
			}
			if test.name == "challenge redirect" || test.name == "checkpoint redirect" {
				if !strings.Contains(logText, "redirect") {
					t.Fatal("redirect detail was not recorded")
				}
			}
		})
	}
}

func TestSafeNetworkErrorDebugDetailsAreContentFree(t *testing.T) {
	t.Run("cookie deleted", func(t *testing.T) {
		logPath := filepath.Join(t.TempDir(), "debug.log")
		t.Setenv("M_TUI_DEBUG_LOG", logPath)
		const privateName = "fake-private-cookie-name"
		err := fmt.Errorf("wrapped: %w: %s cookie was deleted", httpclient.ErrTokenInvalidated, privateName)
		if got := safeNetworkError(err, "fallback"); got != "Facebook ended this sign-in. Quit and run 'm-tui login' to sign in again." {
			t.Fatal("cookie deletion did not use the token-invalidated message")
		}
		logData, readErr := os.ReadFile(logPath)
		if readErr != nil {
			t.Fatal("cookie deletion debug reason was not written")
		}
		if !strings.Contains(string(logData), "cookie_deleted") || strings.Contains(string(logData), privateName) {
			t.Fatal("cookie deletion debug reason is missing or leaks content")
		}
	})

	t.Run("user id zero", func(t *testing.T) {
		logPath := filepath.Join(t.TempDir(), "debug.log")
		t.Setenv("M_TUI_DEBUG_LOG", logPath)
		err := fmt.Errorf("wrapped: %w", httpclient.ErrUserIDIsZero)
		_ = safeNetworkError(err, "fallback")
		logData, readErr := os.ReadFile(logPath)
		if readErr != nil || !strings.Contains(string(logData), "user_id_zero") {
			t.Fatal("user-id-zero debug reason was not recorded")
		}
	})

	t.Run("token redirect", func(t *testing.T) {
		logPath := filepath.Join(t.TempDir(), "debug.log")
		t.Setenv("M_TUI_DEBUG_LOG", logPath)
		err := fmt.Errorf("%w to https://facebook.com/login?private=fake", httpclient.ErrTokenInvalidatedRedirect)
		_ = safeNetworkError(err, "fallback")
		logData, readErr := os.ReadFile(logPath)
		if readErr != nil || !strings.Contains(string(logData), "redirect") {
			t.Fatal("token redirect debug reason was not recorded")
		}
		if strings.Contains(string(logData), "private=fake") {
			t.Fatal("token redirect leaked its URL")
		}
	})
}

func TestNetworkErrorCodeFieldIsBackwardsCompatible(t *testing.T) {
	authErr := newSafeNetworkError(httpclient.ErrCheckpointRequired, "fallback")
	if got := errorCode(authErr); got != networkErrorCodeAuth {
		t.Fatalf("auth error code = %q", got)
	}
	encoded, err := json.Marshal(response{Error: authErr.Error(), Code: errorCode(authErr)})
	if err != nil || !strings.Contains(string(encoded), `"code":"auth"`) {
		t.Fatal("auth code is missing from the JSON response")
	}
	networkErr := newSafeNetworkError(errors.New("synthetic network failure"), "network fallback")
	if got := errorCode(networkErr); got != "" {
		t.Fatalf("network error unexpectedly has auth code %q", got)
	}
	encoded, err = json.Marshal(response{Error: networkErr.Error(), Code: errorCode(networkErr)})
	if err != nil || strings.Contains(string(encoded), `"code"`) {
		t.Fatal("empty code was not omitted for backwards compatibility")
	}
	cookieErr := withErrorCode(errors.New("synthetic cookie setup failure"), networkErrorCodeAuth)
	if got := errorCode(cookieErr); got != networkErrorCodeAuth {
		t.Fatal("cookie setup failure was not marked as auth")
	}
}

func TestAppAuthErrorDisablesCurrentCookieRefresher(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cookies.json")
	initial := refreshTestValues()
	writeRefreshTestFile(t, path, initial)
	before := readRefreshTestBytes(t, path)
	jar := newRefreshTestJar(initial)
	refresher := newCookieRefresher(path, jar, 12345)
	a := newApp()
	t.Cleanup(a.cancel)
	a.cookieRefresh.Store(refresher)
	jar.Set("xs", "fake-xs-after-rejection")
	_ = a.safeNetworkError(httpclient.ErrTokenInvalidated, "fallback")

	written, err := refresher.flush()
	if err != nil || written {
		t.Fatalf("app auth error did not disable refresh: written=%t err=%v", written, err)
	}
	if string(before) != string(readRefreshTestBytes(t, path)) {
		t.Fatal("app auth error changed the saved synthetic sign-in")
	}
}
