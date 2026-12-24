package main

import (
	"context"
	"errors"
	"strings"

	"go.mau.fi/mautrix-meta/pkg/messagix/httpclient"
)

const (
	networkErrorCodeAuth = "auth"
)

type networkErrorInfo struct {
	message   string
	code      string
	debugKind string
	auth      bool
}

func classifyNetworkError(err error) networkErrorInfo {
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return networkErrorInfo{message: "Messenger request timed out; check the network and retry"}
	case errors.Is(err, context.Canceled):
		return networkErrorInfo{message: "Messenger request was canceled"}
	case errors.Is(err, httpclient.ErrChallengeRequired):
		return networkErrorInfo{
			message:   "Facebook wants you to confirm your identity. Open facebook.com in a browser, finish the check, then sign in again.",
			code:      networkErrorCodeAuth,
			debugKind: "challenge_required",
			auth:      true,
		}
	case errors.Is(err, httpclient.ErrCheckpointRequired):
		return networkErrorInfo{
			message:   "Facebook wants you to complete a security check. Open facebook.com in a browser, finish the check, then sign in again.",
			code:      networkErrorCodeAuth,
			debugKind: "checkpoint_required",
			auth:      true,
		}
	case errors.Is(err, httpclient.ErrConsentRequired):
		return networkErrorInfo{
			message:   "Facebook requires consent before this sign-in can continue. Review the request at facebook.com, then run 'm-tui login' to sign in again.",
			code:      networkErrorCodeAuth,
			debugKind: "consent_required",
			auth:      true,
		}
	case errors.Is(err, httpclient.ErrAccountSuspended):
		return networkErrorInfo{
			message:   "Facebook has suspended this account. Resolve the suspension at facebook.com, then run 'm-tui login' to sign in again.",
			code:      networkErrorCodeAuth,
			debugKind: "account_suspended",
			auth:      true,
		}
	case errors.Is(err, httpclient.ErrTokenInvalidated):
		return networkErrorInfo{
			message:   "Facebook ended this sign-in. Quit and run 'm-tui login' to sign in again.",
			code:      networkErrorCodeAuth,
			debugKind: "token_invalidated",
			auth:      true,
		}
	default:
		return networkErrorInfo{}
	}
}

func networkDebugDetails(err error) (redirected, cookieDeleted, userIDZero bool) {
	if err == nil {
		return false, false, false
	}
	var redirectedValue httpclient.RedirectedError
	var redirectedPointer *httpclient.RedirectedError
	redirected = errors.As(err, &redirectedValue) ||
		errors.As(err, &redirectedPointer) ||
		errors.Is(err, httpclient.ErrTokenInvalidatedRedirect)
	// These are fixed dependency phrases used only as booleans. Neither the
	// error text nor any cookie name/value is written to the debug log.
	cookieDeleted = strings.Contains(err.Error(), "cookie was deleted")
	userIDZero = errors.Is(err, httpclient.ErrUserIDIsZero) ||
		strings.Contains(err.Error(), "user id in initial data is zero")
	return redirected, cookieDeleted, userIDZero
}

func safeNetworkErrorMessage(err error, fallback string) (string, networkErrorInfo) {
	info := classifyNetworkError(err)
	if info.auth {
		redirected, cookieDeleted, userIDZero := networkDebugDetails(err)
		writeNetworkDebugLog(info.debugKind, redirected, cookieDeleted, userIDZero)
	}
	if info.message != "" {
		return info.message, info
	}
	return fallback, info
}

func safeNetworkError(err error, fallback string) string {
	message, _ := safeNetworkErrorMessage(err, fallback)
	return message
}

type codedError struct {
	cause   error
	message string
	code    string
}

func (e *codedError) Error() string {
	if e == nil {
		return ""
	}
	if e.message != "" {
		return e.message
	}
	if e.cause == nil {
		return ""
	}
	return e.cause.Error()
}

func (e *codedError) Unwrap() error {
	if e == nil {
		return nil
	}
	return e.cause
}

func (e *codedError) Code() string {
	if e == nil {
		return ""
	}
	return e.code
}

func newSafeNetworkError(err error, fallback string) error {
	message, info := safeNetworkErrorMessage(err, fallback)
	return &codedError{cause: err, message: message, code: info.code}
}

func withErrorCode(err error, code string) error {
	if err == nil || code == "" {
		return err
	}
	var existing interface{ Code() string }
	if errors.As(err, &existing) && existing.Code() != "" {
		return err
	}
	return &codedError{cause: err, code: code}
}

func errorCode(err error) string {
	var coded interface{ Code() string }
	if errors.As(err, &coded) && coded.Code() != "" {
		return coded.Code()
	}
	return classifyNetworkError(err).code
}

func isAuthNetworkError(err error) bool {
	return classifyNetworkError(err).auth
}

// noteAuthRejected marks the current session's refresher without holding the
// app lock, since error handling also runs from event callbacks.
func (a *app) noteAuthRejected(err error) {
	if a == nil || !isAuthNetworkError(err) {
		return
	}
	if refresher := a.cookieRefresh.Load(); refresher != nil {
		refresher.Reject()
	}
}

func (a *app) safeNetworkError(err error, fallback string) string {
	a.noteAuthRejected(err)
	return safeNetworkError(err, fallback)
}

func (a *app) newSafeNetworkError(err error, fallback string) error {
	a.noteAuthRejected(err)
	return newSafeNetworkError(err, fallback)
}
