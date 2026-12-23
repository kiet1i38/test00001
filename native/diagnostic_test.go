package main

import (
	"context"
	"errors"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/rs/zerolog"
	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/endpoints"
	"go.mau.fi/mautrix-meta/pkg/messagix/httpclient"
	"go.mau.fi/util/exhttp"
)

const (
	sessionDiagnosticTimeout         = 35 * time.Second
	sessionDiagnosticWebFacebookHost = "web.facebook.com"
)

type sessionDiagnosticTransport struct {
	original http.RoundTripper
	t        *testing.T
}

func (d *sessionDiagnosticTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	cookiePresent := sessionDiagnosticCookiePresent(req)
	hostCategory := sessionDiagnosticHostCategory(req)
	pathCategory := sessionDiagnosticPathCategory(req)

	response, err := d.original.RoundTrip(req)
	if response != nil {
		d.t.Logf("session http summary: status=%d cookie_present=%t host=%s content_length=%d path=%s",
			response.StatusCode, cookiePresent, hostCategory, response.ContentLength, pathCategory)
	}
	return response, err
}

func sessionDiagnosticCookiePresent(req *http.Request) bool {
	if req == nil {
		return false
	}
	_, present := req.Header[http.CanonicalHeaderKey("Cookie")]
	return present
}

func sessionDiagnosticHostCategory(req *http.Request) string {
	if req == nil || req.URL == nil {
		return "other"
	}
	host := strings.ToLower(req.URL.Hostname())
	switch {
	case strings.HasPrefix(host, "www."):
		return "www"
	case strings.HasPrefix(host, "web."):
		return "web"
	default:
		return "other"
	}
}

func sessionDiagnosticPathCategory(req *http.Request) string {
	if req == nil || req.URL == nil {
		return "other"
	}
	path := strings.ToLower(req.URL.Path)
	switch {
	case path == "/messages" || strings.HasPrefix(path, "/messages/"):
		return "messages"
	case strings.Contains(path, "login"):
		return "login"
	case strings.Contains(path, "checkpoint"):
		return "checkpoint"
	default:
		return "other"
	}
}

func sessionDiagnosticErrorCategory(err error) string {
	switch {
	case errors.Is(err, httpclient.ErrUserIDIsZero):
		return "user_id_zero"
	case errors.Is(err, httpclient.ErrTokenInvalidatedRedirect):
		return "token_invalidated_redirect"
	case errors.Is(err, httpclient.ErrTokenInvalidated):
		return "token_invalidated"
	case errors.Is(err, httpclient.ErrChallengeRequired):
		return "challenge_required"
	case errors.Is(err, httpclient.ErrCheckpointRequired):
		return "checkpoint_required"
	case errors.Is(err, httpclient.ErrConsentRequired):
		return "consent_required"
	case errors.Is(err, httpclient.ErrAccountSuspended):
		return "account_suspended"
	case errors.Is(err, httpclient.ErrRateLimited):
		return "rate_limited"
	case errors.Is(err, httpclient.ErrPageInternalServerError):
		return "page_internal_server_error"
	case errors.Is(err, httpclient.ErrTooManyRedirects):
		return "too_many_redirects"
	case errors.Is(err, httpclient.ErrVersionIDNotFound):
		return "version_id_not_found"
	case errors.Is(err, httpclient.ErrResponseReadFailed):
		return "response_read_failed"
	case errors.Is(err, httpclient.ErrRequestFailed):
		return "request_failed"
	case errors.Is(err, httpclient.ErrUnexpectedError):
		return "unexpected_response"
	case errors.Is(err, httpclient.ErrMaxRetriesReached):
		return "max_retries_reached"
	case errors.Is(err, context.DeadlineExceeded):
		return "deadline_exceeded"
	case errors.Is(err, context.Canceled):
		return "canceled"
	default:
		return "unclassified"
	}
}

func configureSessionDiagnosticRegion(t *testing.T) {
	t.Helper()
	if os.Getenv("M_TUI_FACEBOOK_HOST") == "" {
		return
	}
	if os.Getenv("M_TUI_FACEBOOK_HOST") != sessionDiagnosticWebFacebookHost {
		t.Fatal("M_TUI_FACEBOOK_HOST must be web.facebook.com")
	}

	original := endpoints.FacebookEndpoints
	regional := make(map[string]string, len(original))
	for name, value := range original {
		regional[name] = strings.ReplaceAll(value, "www.facebook.com", sessionDiagnosticWebFacebookHost)
	}
	endpoints.FacebookEndpoints = regional
	t.Cleanup(func() {
		endpoints.FacebookEndpoints = original
	})
}

func TestSessionBootstrap(t *testing.T) {
	if os.Getenv("M_TUI_CHECK_SESSION") != "1" {
		t.Skip("opt-in session diagnostic is disabled")
	}
	configureSessionDiagnosticRegion(t)

	cookiePath, err := defaultCookiePath()
	if err != nil {
		t.Fatal("session diagnostic cookie path setup failed")
	}
	jar, err := loadCookies(cookiePath)
	if err != nil {
		t.Fatal("session diagnostic cookie load failed")
	}
	logger := zerolog.Nop()
	client := messagix.NewClient(jar, logger, &messagix.Config{ClientSettings: exhttp.SensibleClientSettings})

	httpClient := client.GetHTTP().GetHTTPClient()
	originalTransport := httpClient.Transport
	if originalTransport == nil {
		originalTransport = http.DefaultTransport
	}
	httpClient.Transport = &sessionDiagnosticTransport{original: originalTransport, t: t}

	ctx, cancel := context.WithTimeout(context.Background(), sessionDiagnosticTimeout)
	defer cancel()
	_, initial, err := client.LoadMessagesPage(ctx)
	if err != nil {
		t.Errorf("session bootstrap failed; error_category=%s", sessionDiagnosticErrorCategory(err))
		return
	}
	initialThreadsPresent := initial != nil && (len(initial.LSDeleteThenInsertThread) > 0 ||
		len(initial.LSUpdateOrInsertThread) > 0)
	t.Logf("session bootstrap succeeded; initial_threads_present=%t", initialThreadsPresent)
}
