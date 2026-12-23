package main

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	waTypes "go.mau.fi/whatsmeow/types"
)

type groupLookupTestTransport struct{}

func (groupLookupTestTransport) Close() {}

type groupLookupTestLightspeed struct {
	calls int
}

func (f *groupLookupTestLightspeed) ExecuteTasks(context.Context, ...socket.Task) (*table.LSTable, error) {
	f.calls++
	return nil, nil
}

func (f *groupLookupTestLightspeed) WaitUntilCanSendMessages(context.Context, time.Duration) error {
	f.calls++
	return nil
}

func (f *groupLookupTestLightspeed) PostHandlePublishResponse(*table.LSTable) {
	f.calls++
}

func newGroupLookupTestApp(t *testing.T) (*app, *encryptedClient) {
	t.Helper()
	runCtx, cancel := context.WithCancel(context.Background())
	ec := &encryptedClient{
		client:          &whatsmeow.Client{},
		cancel:          cancel,
		runCtx:          runCtx,
		threads:         make(map[int64]waTypes.JID),
		groupSettings:   make(map[int64]bool),
		threadConflicts: make(map[int64]struct{}),
	}
	a := newApp()
	a.started = true
	a.encrypted = ec
	t.Cleanup(func() {
		cancel()
		a.cancel()
	})
	return a, ec
}

func stubRequestedGroupInfo(t *testing.T, query requestedGroupInfoQuery) {
	t.Helper()
	previous := queryRequestedGroupInfo
	queryRequestedGroupInfo = query
	t.Cleanup(func() {
		queryRequestedGroupInfo = previous
	})
}

func requestedGroupTestInfo(jid waTypes.JID, title string) *waTypes.GroupInfo {
	return &waTypes.GroupInfo{JID: jid, GroupName: waTypes.GroupName{Name: title}}
}

func requireGroupNotConfigured(t *testing.T, ec *encryptedClient, id int64) {
	t.Helper()
	ec.threadsMu.RLock()
	_, configured := ec.groupSettings[id]
	ec.threadsMu.RUnlock()
	if configured {
		t.Fatal("SetGroup configured an unconfirmed or conflicting group")
	}
}

func TestLookupRequestedGroupAbsentEnvIsNoop(t *testing.T) {
	t.Setenv(requestedGroupIDEnv, "")
	t.Setenv(requestedDirectIDEnv, "")
	called := false
	stubRequestedGroupInfo(t, func(context.Context, *whatsmeow.Client, waTypes.JID) (*waTypes.GroupInfo, error) {
		called = true
		return nil, nil
	})
	a := &app{}
	if err := a.lookupRequestedGroup(context.Background()); err != nil {
		t.Fatalf("absent group ID returned error: %v", err)
	}
	if called {
		t.Fatal("absent group ID triggered a group info query")
	}
}

func TestParseRequestedGroupRejectsNonCanonicalIDs(t *testing.T) {
	validID, validJID, err := parseRequestedGroup("12345")
	if err != nil || validID != 12345 || validJID != waTypes.NewJID("12345", waTypes.GroupServer) {
		t.Fatalf("valid group ID parsed as %d, %#v, %v", validID, validJID, err)
	}
	for _, raw := range []string{"", "abc", "0", "-1", "+123", "00123", " 123", "123 ", "1.5", "9223372036854775808"} {
		t.Run(raw, func(t *testing.T) {
			if _, _, err := parseRequestedGroup(raw); err == nil {
				t.Fatalf("invalid group ID %q was accepted", raw)
			}
		})
	}
}

func TestConfirmRequestedGroupValidation(t *testing.T) {
	const id = int64(12345)
	requested := waTypes.NewJID("12345", waTypes.GroupServer)
	title, err := confirmRequestedGroup(id, requested, requestedGroupTestInfo(requested, "  Confirmed title  "))
	if err != nil || title != "Confirmed title" {
		t.Fatalf("valid confirmation returned %q, %v", title, err)
	}

	tests := []struct {
		name      string
		id        int64
		requested waTypes.JID
		info      *waTypes.GroupInfo
		want      error
	}{
		{name: "nil info", id: id, requested: requested, want: errRequestedGroupIdentity},
		{name: "wrong ID", id: id, requested: requested, info: requestedGroupTestInfo(waTypes.NewJID("99999", waTypes.GroupServer), "Sensitive"), want: errRequestedGroupIdentity},
		{name: "direct server", id: id, requested: requested, info: requestedGroupTestInfo(waTypes.NewJID("12345", waTypes.MessengerServer), "Sensitive"), want: errRequestedGroupIdentity},
		{name: "device alias", id: id, requested: requested, info: requestedGroupTestInfo(waTypes.JID{User: "12345", Server: waTypes.GroupServer, Device: 1}, "Sensitive"), want: errRequestedGroupIdentity},
		{name: "request mismatch", id: id, requested: waTypes.NewJID("99999", waTypes.GroupServer), info: requestedGroupTestInfo(waTypes.NewJID("99999", waTypes.GroupServer), "Sensitive"), want: errRequestedGroupIdentity},
		{name: "empty title", id: id, requested: requested, info: requestedGroupTestInfo(requested, ""), want: errRequestedGroupTitle},
		{name: "whitespace title", id: id, requested: requested, info: requestedGroupTestInfo(requested, " \t\n"), want: errRequestedGroupTitle},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			_, err := confirmRequestedGroup(test.id, test.requested, test.info)
			if !errors.Is(err, test.want) {
				t.Fatalf("confirmation error = %v, want %v", err, test.want)
			}
			if strings.Contains(err.Error(), "Sensitive") {
				t.Fatalf("confirmation error exposed response data: %v", err)
			}
		})
	}
}

func TestLookupRequestedGroupCachesOnlyConfirmedGroup(t *testing.T) {
	a, ec := newGroupLookupTestApp(t)
	t.Setenv(requestedGroupIDEnv, "12345")
	requested := waTypes.NewJID("12345", waTypes.GroupServer)
	calls := 0
	var queried waTypes.JID
	stubRequestedGroupInfo(t, func(_ context.Context, client *whatsmeow.Client, jid waTypes.JID) (*waTypes.GroupInfo, error) {
		calls++
		queried = jid
		if client == nil {
			t.Error("group info query received a nil client")
		}
		return requestedGroupTestInfo(jid, "  Confirmed title  "), nil
	})
	if err := a.lookupRequestedGroup(context.Background()); err != nil {
		t.Fatalf("confirmed group lookup returned error: %v", err)
	}
	if calls != 1 || queried != requested {
		t.Fatalf("group info queries = %d, JID = %#v; want one query for %#v", calls, queried, requested)
	}

	a.cache.mu.RLock()
	thread := a.cache.threads[12345]
	var got cachedThread
	if thread != nil {
		got = *thread
	}
	a.cache.mu.RUnlock()
	if thread == nil || got.id != 12345 || got.lightspeedID != 12345 || got.name != "Confirmed title" ||
		got.threadType != table.ENCRYPTED_OVER_WA_GROUP || !got.encrypted || got.snippet != "" || got.folder != "" || got.activity != 0 {
		t.Fatalf("unexpected cached group: %#v", got)
	}
	configured, err := ec.threadJID(12345)
	if err != nil || configured != requested {
		t.Fatalf("configured group JID = %#v, %v; want %#v", configured, err, requested)
	}
}

func TestLookupRequestedGroupRejectsUnconfirmedResponsesWithoutMutation(t *testing.T) {
	requested := waTypes.NewJID("12345", waTypes.GroupServer)
	tests := []struct {
		name string
		info *waTypes.GroupInfo
	}{
		{name: "nil"},
		{name: "wrong group", info: requestedGroupTestInfo(waTypes.NewJID("99999", waTypes.GroupServer), "Sensitive")},
		{name: "direct response", info: requestedGroupTestInfo(waTypes.NewJID("12345", waTypes.MessengerServer), "Sensitive")},
		{name: "empty title", info: requestedGroupTestInfo(requested, " ")},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a, ec := newGroupLookupTestApp(t)
			t.Setenv(requestedGroupIDEnv, "12345")
			stubRequestedGroupInfo(t, func(context.Context, *whatsmeow.Client, waTypes.JID) (*waTypes.GroupInfo, error) {
				return test.info, nil
			})
			err := a.lookupRequestedGroup(context.Background())
			if err == nil {
				t.Fatal("unconfirmed group response was accepted")
			}
			if strings.Contains(err.Error(), "Sensitive") {
				t.Fatalf("lookup error exposed response data: %v", err)
			}
			if _, ok := a.cache.thread(12345); ok {
				t.Fatal("unconfirmed group was inserted into the cache")
			}
			requireGroupNotConfigured(t, ec, 12345)
		})
	}
}

func TestLookupRequestedGroupRejectsCacheAliases(t *testing.T) {
	for _, test := range []struct {
		name   string
		key    int64
		mapped int64
	}{
		{name: "source", key: 12345, mapped: 99999},
		{name: "target", key: 99999, mapped: 12345},
	} {
		t.Run(test.name, func(t *testing.T) {
			a, ec := newGroupLookupTestApp(t)
			a.cache.threadAliases[test.key] = test.mapped
			t.Setenv(requestedGroupIDEnv, "12345")
			stubRequestedGroupInfo(t, func(_ context.Context, _ *whatsmeow.Client, jid waTypes.JID) (*waTypes.GroupInfo, error) {
				return requestedGroupTestInfo(jid, "Confirmed"), nil
			})
			if err := a.lookupRequestedGroup(context.Background()); !errors.Is(err, errRequestedGroupConflict) {
				t.Fatalf("aliased group lookup error = %v, want conflict", err)
			}
			if _, ok := a.cache.thread(12345); ok {
				t.Fatal("aliased group was inserted into the cache")
			}
			requireGroupNotConfigured(t, ec, 12345)
		})
	}
}

func TestLookupRequestedGroupRejectsExistingDirectThread(t *testing.T) {
	a, ec := newGroupLookupTestApp(t)
	a.cache.mu.Lock()
	a.cache.upsertThreadLocked(12345, "Direct", "keep", "inbox", table.ONE_TO_ONE, 10, 0)
	a.cache.mu.Unlock()
	t.Setenv(requestedGroupIDEnv, "12345")
	stubRequestedGroupInfo(t, func(_ context.Context, _ *whatsmeow.Client, jid waTypes.JID) (*waTypes.GroupInfo, error) {
		return requestedGroupTestInfo(jid, "Group"), nil
	})
	if err := a.lookupRequestedGroup(context.Background()); !errors.Is(err, errRequestedGroupConflict) {
		t.Fatalf("direct thread conflict error = %v, want conflict", err)
	}
	a.cache.mu.RLock()
	thread := a.cache.threads[12345]
	got := *thread
	a.cache.mu.RUnlock()
	if got.name != "Direct" || got.threadType != table.ONE_TO_ONE || got.snippet != "keep" {
		t.Fatalf("direct thread was overwritten: %#v", got)
	}
	requireGroupNotConfigured(t, ec, 12345)
}

func TestLookupRequestedGroupRejectsLearnedDirectJID(t *testing.T) {
	a, ec := newGroupLookupTestApp(t)
	direct := waTypes.NewJID("12345", waTypes.MessengerServer)
	ec.rememberEncryptedThread(direct)
	t.Setenv(requestedGroupIDEnv, "12345")
	stubRequestedGroupInfo(t, func(_ context.Context, _ *whatsmeow.Client, jid waTypes.JID) (*waTypes.GroupInfo, error) {
		return requestedGroupTestInfo(jid, "Group"), nil
	})
	if err := a.lookupRequestedGroup(context.Background()); !errors.Is(err, errRequestedGroupConflict) {
		t.Fatalf("learned direct JID conflict error = %v, want conflict", err)
	}
	if _, ok := a.cache.thread(12345); ok {
		t.Fatal("conflicting group was inserted into the cache")
	}
	learned, err := ec.threadJID(12345)
	if err != nil || learned != direct {
		t.Fatalf("learned direct JID changed to %#v, %v", learned, err)
	}
	requireGroupNotConfigured(t, ec, 12345)
}

func TestLookupRequestedGroupUpdatesOnlyConfirmedTitle(t *testing.T) {
	a, ec := newGroupLookupTestApp(t)
	a.cache.mu.Lock()
	a.cache.upsertThreadLocked(12345, "Old", "keep", "inbox", table.ENCRYPTED_OVER_WA_GROUP, 10, 7)
	a.cache.mu.Unlock()
	t.Setenv(requestedGroupIDEnv, "12345")
	stubRequestedGroupInfo(t, func(_ context.Context, _ *whatsmeow.Client, jid waTypes.JID) (*waTypes.GroupInfo, error) {
		return requestedGroupTestInfo(jid, "New title"), nil
	})
	if err := a.lookupRequestedGroup(context.Background()); err != nil {
		t.Fatalf("existing confirmed group lookup returned error: %v", err)
	}
	a.cache.mu.RLock()
	got := *a.cache.threads[12345]
	a.cache.mu.RUnlock()
	if got.name != "New title" || got.snippet != "keep" || got.folder != "inbox" || got.activity != 10 || got.snippetSender != 7 {
		t.Fatalf("confirmed update fabricated or cleared thread data: %#v", got)
	}
	configured, err := ec.threadJID(12345)
	if err != nil || configured.Server != waTypes.GroupServer {
		t.Fatalf("existing group was not configured: %#v, %v", configured, err)
	}
}

func TestLookupRequestedGroupQueryErrorIsSafeAndDoesNotMutate(t *testing.T) {
	a, ec := newGroupLookupTestApp(t)
	t.Setenv(requestedGroupIDEnv, "12345")
	const secret = "sensitive query detail"
	stubRequestedGroupInfo(t, func(context.Context, *whatsmeow.Client, waTypes.JID) (*waTypes.GroupInfo, error) {
		return nil, errors.New(secret)
	})
	err := a.lookupRequestedGroup(context.Background())
	if err == nil || strings.Contains(err.Error(), secret) {
		t.Fatalf("query error was not sanitized: %v", err)
	}
	if _, ok := a.cache.thread(12345); ok {
		t.Fatal("failed query inserted a group")
	}
	requireGroupNotConfigured(t, ec, 12345)
}

func TestLookupRequestedGroupRequiresConcreteClientAndNeverFallsBack(t *testing.T) {
	a, _ := newGroupLookupTestApp(t)
	lightspeed := &groupLookupTestLightspeed{}
	a.lightspeed = lightspeed
	a.encrypted = groupLookupTestTransport{}
	t.Setenv(requestedGroupIDEnv, "12345")
	called := false
	stubRequestedGroupInfo(t, func(context.Context, *whatsmeow.Client, waTypes.JID) (*waTypes.GroupInfo, error) {
		called = true
		return nil, nil
	})
	if err := a.lookupRequestedGroup(context.Background()); err == nil {
		t.Fatal("non-concrete encrypted transport was accepted")
	}
	if called || lightspeed.calls != 0 {
		t.Fatalf("lookup used a fallback: query=%t Lightspeed calls=%d", called, lightspeed.calls)
	}
}
