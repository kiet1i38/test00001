package main

import (
	"context"
	"errors"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	waTypes "go.mau.fi/whatsmeow/types"
)

type directLookupTestLightspeed struct {
	calls          int
	waitCalls      int
	executeCalls   int
	waitErr        error
	executeErr     error
	response       *table.LSTable
	responses      []*table.LSTable
	createResponse *table.LSTable
	lastContactID  int64
	contactIDs     []int64
	createTasks    []*socket.CreateThreadTask
	whatsAppCalls  int
}

func (f *directLookupTestLightspeed) ExecuteTasks(ctx context.Context, tasks ...socket.Task) (*table.LSTable, error) {
	f.calls++
	f.executeCalls++
	createThread := false
	for _, task := range tasks {
		switch task := task.(type) {
		case *socket.GetContactsFullTask:
			f.lastContactID = task.ContactID
			f.contactIDs = append(f.contactIDs, task.ContactID)
		case *socket.CreateThreadTask:
			createThread = true
			f.createTasks = append(f.createTasks, task)
		case *socket.CreateWhatsAppThreadTask:
			f.whatsAppCalls++
		}
	}
	if f.executeErr != nil {
		return nil, f.executeErr
	}
	if len(f.responses) > 0 {
		response := f.responses[0]
		f.responses = f.responses[1:]
		return response, nil
	}
	if createThread && f.createResponse != nil {
		return f.createResponse, nil
	}
	return f.response, nil
}

func (f *directLookupTestLightspeed) WaitUntilCanSendMessages(ctx context.Context, timeout time.Duration) error {
	f.calls++
	f.waitCalls++
	return f.waitErr
}

func (f *directLookupTestLightspeed) PostHandlePublishResponse(tbl *table.LSTable) {
	f.calls++
}

func newDirectLookupTestApp(t *testing.T) (*app, *encryptedClient, *directLookupTestLightspeed) {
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
	lightspeed := &directLookupTestLightspeed{}
	a := newApp()
	a.started = true
	a.encrypted = ec
	a.lightspeed = lightspeed
	t.Cleanup(func() {
		cancel()
		a.cancel()
	})
	return a, ec, lightspeed
}

func stubRequestedDirectContact(t *testing.T, query requestedDirectContactQuery) {
	t.Helper()
	previous := queryRequestedDirectContact
	queryRequestedDirectContact = query
	t.Cleanup(func() {
		queryRequestedDirectContact = previous
	})
}

func stubRequestedDirectPolling(t *testing.T, interval, timeout time.Duration) {
	t.Helper()
	previousInterval := requestedDirectMappingPollInterval
	previousTimeout := requestedDirectMappingPollTimeout
	requestedDirectMappingPollInterval = interval
	requestedDirectMappingPollTimeout = timeout
	t.Cleanup(func() {
		requestedDirectMappingPollInterval = previousInterval
		requestedDirectMappingPollTimeout = previousTimeout
	})
}

func directLookupTestContact(id int64, name string) *table.LSDeleteThenInsertContact {
	return &table.LSDeleteThenInsertContact{Id: id, Name: name}
}

func directLookupTestHybridMapping(threadJID int64, threadType table.ThreadType, isGroup bool) *table.LSVerifyHybridThreadExists {
	return &table.LSVerifyHybridThreadExists{
		ThreadKey:     99999,
		ThreadJID:     threadJID,
		ThreadType:    threadType,
		IsGroupThread: isGroup,
	}
}

func requireDirectNotConfigured(t *testing.T, ec *encryptedClient, id int64) {
	t.Helper()
	ec.threadsMu.RLock()
	_, configured := ec.groupSettings[id]
	ec.threadsMu.RUnlock()
	if configured {
		t.Fatal("SetGroup configured an unconfirmed or conflicting direct thread")
	}
}

func TestLookupRequestedDirectAbsentEnvIsNoop(t *testing.T) {
	t.Setenv(requestedDirectIDEnv, "")
	called := false
	stubRequestedDirectContact(t, func(context.Context, lightspeedAPI, int64) (*table.LSTable, error) {
		called = true
		return nil, nil
	})
	a := &app{}
	if err := a.lookupRequestedDirect(context.Background()); err != nil {
		t.Fatalf("absent direct ID returned error: %v", err)
	}
	if called {
		t.Fatal("absent direct ID triggered a contact query")
	}
}

func TestParseRequestedDirectRejectsNonCanonicalIDs(t *testing.T) {
	validID, err := parseRequestedDirect("12345")
	if err != nil || validID != 12345 {
		t.Fatalf("valid direct ID parsed as %d, %v", validID, err)
	}
	for _, raw := range []string{"", "abc", "0", "-1", "+123", "00123", " 123", "123 ", "1.5", "9223372036854775808"} {
		t.Run(raw, func(t *testing.T) {
			if _, err := parseRequestedDirect(raw); err == nil {
				t.Fatalf("invalid direct ID %q was accepted", raw)
			}
		})
	}
}

func TestConfirmRequestedDirectValidation(t *testing.T) {
	const id = int64(12345)
	cache := newMessageCache()

	name, err := confirmRequestedDirect(id, &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			directLookupTestContact(id, "  Confirmed Name  "),
		},
	}, cache)
	if err != nil || name != "Confirmed Name" {
		t.Fatalf("valid confirmation returned %q, %v", name, err)
	}

	tests := []struct {
		name  string
		id    int64
		tbl   *table.LSTable
		cache *messageCache
		want  error
	}{
		{name: "nil table", id: id, tbl: nil, cache: cache, want: errRequestedDirectNoContact},
		{name: "zero ID", id: 0, tbl: &table.LSTable{}, cache: cache, want: errRequestedDirectNoContact},
		{name: "wrong ID", id: id, tbl: &table.LSTable{
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
				directLookupTestContact(99999, "Sensitive"),
			},
		}, cache: cache, want: errRequestedDirectNoContact},
		{name: "empty name", id: id, tbl: &table.LSTable{
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
				directLookupTestContact(id, ""),
			},
		}, cache: cache, want: errRequestedDirectName},
		{name: "whitespace name", id: id, tbl: &table.LSTable{
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
				directLookupTestContact(id, " \t\n"),
			},
		}, cache: cache, want: errRequestedDirectName},
		{name: "hybrid group thread", id: id, tbl: &table.LSTable{
			LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{
				directLookupTestHybridMapping(id, table.ENCRYPTED_OVER_WA_GROUP, true),
			},
		}, cache: cache, want: errRequestedDirectNoContact},
		{name: "hybrid wrong JID", id: id, tbl: &table.LSTable{
			LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{
				directLookupTestHybridMapping(99999, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, false),
			},
		}, cache: cache, want: errRequestedDirectNoContact},
		{name: "hybrid no name anywhere", id: id, tbl: &table.LSTable{
			LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{
				directLookupTestHybridMapping(id, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, false),
			},
		}, cache: cache, want: errRequestedDirectName},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			_, err := confirmRequestedDirect(test.id, test.tbl, test.cache)
			if !errors.Is(err, test.want) {
				t.Fatalf("confirmation error = %v, want %v", err, test.want)
			}
			if strings.Contains(err.Error(), "Sensitive") {
				t.Fatalf("confirmation error exposed response data: %v", err)
			}
		})
	}
}

func TestConfirmRequestedDirectHybridMappingWithCachedName(t *testing.T) {
	const id = int64(12345)
	cache := newMessageCache()
	cache.mu.Lock()
	cache.putContactLocked(id, "Cached Name")
	cache.mu.Unlock()

	name, err := confirmRequestedDirect(id, &table.LSTable{
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{
			directLookupTestHybridMapping(id, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, false),
		},
	}, cache)
	if err != nil || name != "Cached Name" {
		t.Fatalf("hybrid mapping with cached name returned %q, %v", name, err)
	}
}

func TestConfirmRequestedDirectVerifyContactRowExists(t *testing.T) {
	const id = int64(12345)
	cache := newMessageCache()

	name, err := confirmRequestedDirect(id, &table.LSTable{
		LSVerifyContactRowExists: []*table.LSVerifyContactRowExists{
			{ContactId: id, Name: "Row Exists Name"},
		},
	}, cache)
	if err != nil || name != "Row Exists Name" {
		t.Fatalf("verify contact row returned %q, %v", name, err)
	}
}

func TestConfirmRequestedDirectVerifyContactParticipantExist(t *testing.T) {
	const id = int64(12345)
	cache := newMessageCache()

	name, err := confirmRequestedDirect(id, &table.LSTable{
		LSVerifyContactParticipantExist: []*table.LSVerifyContactParticipantExist{
			{ContactID: id, Name: "Participant Name"},
		},
	}, cache)
	if err != nil || name != "Participant Name" {
		t.Fatalf("verify participant returned %q, %v", name, err)
	}
}

func TestLookupRequestedDirectCachesOnlyConfirmedContact(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.response = &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			directLookupTestContact(12345, "  Confirmed Name  "),
		},
	}
	if err := a.lookupRequestedGroup(context.Background()); err != nil {
		t.Fatalf("confirmed direct lookup returned error: %v", err)
	}
	if lightspeed.waitCalls != 1 || lightspeed.executeCalls != 1 || lightspeed.lastContactID != 12345 {
		t.Fatalf("lightspeed calls: wait=%d execute=%d contactID=%d", lightspeed.waitCalls, lightspeed.executeCalls, lightspeed.lastContactID)
	}

	a.cache.mu.RLock()
	thread := a.cache.threads[12345]
	var got cachedThread
	if thread != nil {
		got = *thread
	}
	contactName := a.cache.contacts[12345]
	a.cache.mu.RUnlock()
	if thread == nil || got.id != 12345 || got.lightspeedID != 12345 || got.name != "Confirmed Name" ||
		got.threadType != table.ENCRYPTED_OVER_WA_ONE_TO_ONE || !got.encrypted || got.snippet != "" || got.folder != "" || got.activity != 0 {
		t.Fatalf("unexpected cached direct thread: %#v", got)
	}
	if contactName != "Confirmed Name" {
		t.Fatalf("cached contact name = %q, want %q", contactName, "Confirmed Name")
	}
	configured, err := ec.threadJID(12345)
	if err != nil || configured.Server == waTypes.GroupServer {
		t.Fatalf("configured direct JID = %#v, %v; want non-group server", configured, err)
	}
}

func TestLookupRequestedDirectRejectsUnconfirmedResponsesWithoutMutation(t *testing.T) {
	stubRequestedDirectPolling(t, time.Millisecond, 2*time.Millisecond)
	tests := []struct {
		name string
		tbl  *table.LSTable
	}{
		{name: "nil", tbl: nil},
		{name: "wrong contact", tbl: &table.LSTable{
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
				directLookupTestContact(99999, "Sensitive"),
			},
		}},
		{name: "empty name", tbl: &table.LSTable{
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
				directLookupTestContact(12345, " "),
			},
		}},
		{name: "hybrid group", tbl: &table.LSTable{
			LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{
				directLookupTestHybridMapping(12345, table.ENCRYPTED_OVER_WA_GROUP, true),
			},
		}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			a, ec, lightspeed := newDirectLookupTestApp(t)
			t.Setenv(requestedDirectIDEnv, "12345")
			t.Setenv(requestedGroupIDEnv, "")
			lightspeed.response = test.tbl
			lightspeed.createResponse = &table.LSTable{}
			err := a.lookupRequestedGroup(context.Background())
			if err == nil {
				t.Fatal("unconfirmed direct response was accepted")
			}
			if strings.Contains(err.Error(), "Sensitive") {
				t.Fatalf("lookup error exposed response data: %v", err)
			}
			if _, ok := a.cache.thread(12345); ok {
				t.Fatal("unconfirmed direct thread was inserted into the cache")
			}
			requireDirectNotConfigured(t, ec, 12345)
		})
	}
}

func TestLookupRequestedDirectRejectsCacheAliases(t *testing.T) {
	for _, test := range []struct {
		name   string
		key    int64
		mapped int64
	}{
		{name: "source", key: 12345, mapped: 99999},
		{name: "target", key: 99999, mapped: 12345},
	} {
		t.Run(test.name, func(t *testing.T) {
			a, ec, lightspeed := newDirectLookupTestApp(t)
			a.cache.threadAliases[test.key] = test.mapped
			t.Setenv(requestedDirectIDEnv, "12345")
			t.Setenv(requestedGroupIDEnv, "")
			lightspeed.response = &table.LSTable{
				LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
					directLookupTestContact(12345, "Confirmed"),
				},
			}
			if err := a.lookupRequestedGroup(context.Background()); !errors.Is(err, errRequestedDirectConflict) {
				t.Fatalf("aliased direct lookup error = %v, want conflict", err)
			}
			if _, ok := a.cache.thread(12345); ok {
				t.Fatal("aliased direct thread was inserted into the cache")
			}
			requireDirectNotConfigured(t, ec, 12345)
		})
	}
}

func TestLookupRequestedDirectRejectsExistingGroupThread(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	a.cache.mu.Lock()
	a.cache.upsertThreadLocked(12345, "Group", "keep", "inbox", table.ENCRYPTED_OVER_WA_GROUP, 10, 0)
	a.cache.mu.Unlock()
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.response = &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			directLookupTestContact(12345, "Direct"),
		},
	}
	if err := a.lookupRequestedGroup(context.Background()); !errors.Is(err, errRequestedDirectConflict) {
		t.Fatalf("group thread conflict error = %v, want conflict", err)
	}
	a.cache.mu.RLock()
	thread := a.cache.threads[12345]
	got := *thread
	a.cache.mu.RUnlock()
	if got.name != "Group" || got.threadType != table.ENCRYPTED_OVER_WA_GROUP || got.snippet != "keep" {
		t.Fatalf("group thread was overwritten: %#v", got)
	}
	requireDirectNotConfigured(t, ec, 12345)
}

func TestLookupRequestedDirectRejectsLearnedGroupJID(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	group := waTypes.NewJID("12345", waTypes.GroupServer)
	ec.rememberEncryptedThread(group)
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.response = &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			directLookupTestContact(12345, "Direct"),
		},
	}
	if err := a.lookupRequestedGroup(context.Background()); !errors.Is(err, errRequestedDirectConflict) {
		t.Fatalf("learned group JID conflict error = %v, want conflict", err)
	}
	if _, ok := a.cache.thread(12345); ok {
		t.Fatal("conflicting direct thread was inserted into the cache")
	}
	learned, err := ec.threadJID(12345)
	if err != nil || learned != group {
		t.Fatalf("learned group JID changed to %#v, %v", learned, err)
	}
	requireDirectNotConfigured(t, ec, 12345)
}

func TestLookupRequestedDirectUpdatesOnlyConfirmedName(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	a.cache.mu.Lock()
	a.cache.upsertThreadLocked(12345, "Old", "keep", "inbox", table.ENCRYPTED_OVER_WA_ONE_TO_ONE, 10, 7)
	a.cache.mu.Unlock()
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.response = &table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			directLookupTestContact(12345, "New name"),
		},
	}
	if err := a.lookupRequestedGroup(context.Background()); err != nil {
		t.Fatalf("existing confirmed direct lookup returned error: %v", err)
	}
	a.cache.mu.RLock()
	got := *a.cache.threads[12345]
	a.cache.mu.RUnlock()
	if got.name != "New name" || got.snippet != "keep" || got.folder != "inbox" || got.activity != 10 || got.snippetSender != 7 {
		t.Fatalf("confirmed update fabricated or cleared thread data: %#v", got)
	}
	configured, err := ec.threadJID(12345)
	if err != nil || configured.Server == waTypes.GroupServer {
		t.Fatalf("existing direct thread was not configured: %#v, %v", configured, err)
	}
}

func TestLookupRequestedDirectQueryErrorIsSafeAndDoesNotMutate(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	const secret = "sensitive query detail"
	lightspeed.executeErr = errors.New(secret)
	err := a.lookupRequestedGroup(context.Background())
	if err == nil || strings.Contains(err.Error(), secret) {
		t.Fatalf("query error was not sanitized: %v", err)
	}
	if _, ok := a.cache.thread(12345); ok {
		t.Fatal("failed query inserted a direct thread")
	}
	requireDirectNotConfigured(t, ec, 12345)
}

func TestLookupRequestedDirectWaitErrorIsSafeAndDoesNotMutate(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	const secret = "sensitive wait detail"
	lightspeed.waitErr = errors.New(secret)
	err := a.lookupRequestedGroup(context.Background())
	if err == nil || strings.Contains(err.Error(), secret) {
		t.Fatalf("wait error was not sanitized: %v", err)
	}
	if lightspeed.executeCalls != 0 {
		t.Fatal("execute was called despite wait failure")
	}
	if _, ok := a.cache.thread(12345); ok {
		t.Fatal("failed wait inserted a direct thread")
	}
	requireDirectNotConfigured(t, ec, 12345)
}

func TestLookupRequestedDirectRequiresConcreteClientAndNeverFallsBack(t *testing.T) {
	a, _, lightspeed := newDirectLookupTestApp(t)
	a.encrypted = groupLookupTestTransport{}
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	called := false
	stubRequestedDirectContact(t, func(context.Context, lightspeedAPI, int64) (*table.LSTable, error) {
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

func TestLookupRequestedDirectRequiresLightspeed(t *testing.T) {
	a, ec, _ := newDirectLookupTestApp(t)
	a.lightspeed = nil
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	err := a.lookupRequestedGroup(context.Background())
	if !errors.Is(err, errRequestedDirectNotReady) {
		t.Fatalf("nil lightspeed error = %v, want not ready", err)
	}
	if _, ok := a.cache.thread(12345); ok {
		t.Fatal("nil lightspeed inserted a direct thread")
	}
	requireDirectNotConfigured(t, ec, 12345)
}

func TestLookupRequestedDirectRequiresStarted(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	a.started = false
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	err := a.lookupRequestedGroup(context.Background())
	if err == nil {
		t.Fatal("unstarted app was accepted")
	}
	if lightspeed.calls != 0 {
		t.Fatal("unstarted app triggered lightspeed calls")
	}
	if _, ok := a.cache.thread(12345); ok {
		t.Fatal("unstarted app inserted a direct thread")
	}
	requireDirectNotConfigured(t, ec, 12345)
}

func TestLookupRequestedGroupPrefersGroupEnvOverDirect(t *testing.T) {
	a, _, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedGroupIDEnv, "12345")
	t.Setenv(requestedDirectIDEnv, "99999")
	groupCalled := false
	stubRequestedGroupInfo(t, func(context.Context, *whatsmeow.Client, waTypes.JID) (*waTypes.GroupInfo, error) {
		groupCalled = true
		return requestedGroupTestInfo(waTypes.NewJID("12345", waTypes.GroupServer), "Group"), nil
	})
	directCalled := false
	stubRequestedDirectContact(t, func(context.Context, lightspeedAPI, int64) (*table.LSTable, error) {
		directCalled = true
		return nil, nil
	})
	if err := a.lookupRequestedGroup(context.Background()); err != nil {
		t.Fatalf("group-preferred lookup returned error: %v", err)
	}
	if !groupCalled {
		t.Fatal("group lookup was not called when group env was set")
	}
	if directCalled {
		t.Fatal("direct lookup was called despite group env being set")
	}
	if lightspeed.calls != 0 {
		t.Fatal("lightspeed was called despite group env being set")
	}
}

func TestLookupRequestedDirectHybridMappingWithCachedName(t *testing.T) {
	a, ec, lightspeed := newDirectLookupTestApp(t)
	a.cache.mu.Lock()
	a.cache.putContactLocked(12345, "Cached Contact")
	a.cache.mu.Unlock()
	t.Setenv(requestedDirectIDEnv, "12345")
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.response = &table.LSTable{
		LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{
			directLookupTestHybridMapping(12345, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, false),
		},
	}
	if err := a.lookupRequestedGroup(context.Background()); err != nil {
		t.Fatalf("hybrid mapping lookup returned error: %v", err)
	}
	a.cache.mu.RLock()
	thread := a.cache.threads[12345]
	got := *thread
	a.cache.mu.RUnlock()
	if thread == nil || got.name != "Cached Contact" || got.threadType != table.ENCRYPTED_OVER_WA_ONE_TO_ONE || !got.encrypted {
		t.Fatalf("unexpected cached hybrid direct thread: %#v", got)
	}
	configured, err := ec.threadJID(12345)
	if err != nil || configured.Server == waTypes.GroupServer {
		t.Fatalf("configured hybrid direct JID = %#v, %v", configured, err)
	}
}

func directLookupTestThreadTable(threadKey, jid int64, name string) *table.LSTable {
	tbl := &table.LSTable{LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
		ThreadKey: threadKey, ThreadJID: jid, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
	}}, LSCreateOpenToE2EEThreadLink: []*table.LSCreateOpenToE2EEThreadLink{{OpenThreadID: jid, ArmadilloThreadID: jid}}}
	if name != "" {
		tbl.LSDeleteThenInsertContact = []*table.LSDeleteThenInsertContact{
			directLookupTestContact(jid, name),
		}
	}
	return tbl
}

func TestLookupRequestedDirectThreadKeyCachesConfirmedMapping(t *testing.T) {
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	a, ec, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.responses = []*table.LSTable{
		{},
		directLookupTestThreadTable(threadKey, recipient, "  Confirmed Recipient  "),
	}
	if err := a.lookupRequestedDirect(context.Background()); err != nil {
		t.Fatalf("thread-key lookup returned error: %v", err)
	}
	if len(lightspeed.createTasks) != 1 || lightspeed.whatsAppCalls != 0 {
		t.Fatalf("unexpected thread tasks: create=%d WhatsApp=%d", len(lightspeed.createTasks), lightspeed.whatsAppCalls)
	}
	task := lightspeed.createTasks[0]
	if task.ThreadFBID != threadKey || task.ForceUpsert != 0 || task.UseOpenMessengerTransport != 0 ||
		task.SyncGroup != 1 || task.MetadataOnly != 0 || task.PreviewOnly != 0 {
		t.Fatalf("unexpected create-thread task: %#v", task)
	}
	if len(lightspeed.contactIDs) != 1 || lightspeed.contactIDs[0] != threadKey {
		t.Fatalf("unexpected contact queries: %v", lightspeed.contactIDs)
	}

	a.cache.mu.RLock()
	alias := a.cache.threadAliases[threadKey]
	hybridAlias := a.cache.hybridThreadAliases[threadKey]
	thread := a.cache.threads[recipient]
	var got cachedThread
	if thread != nil {
		got = *thread
	}
	a.cache.mu.RUnlock()
	if alias != recipient || hybridAlias != recipient || thread == nil || got.id != recipient ||
		got.lightspeedID != threadKey || got.name != "Confirmed Recipient" || got.groupHint ||
		got.threadType != table.ENCRYPTED_OVER_WA_ONE_TO_ONE || !got.encrypted {
		t.Fatalf("unexpected cached thread-key result: alias=%d hybrid=%d thread=%#v", alias, hybridAlias, got)
	}
	conversations := a.cache.conversations()
	if len(conversations) != 1 || conversations[0].ID != strconv.FormatInt(recipient, 10) ||
		conversations[0].ThreadKey != strconv.FormatInt(threadKey, 10) || conversations[0].Title != "Confirmed Recipient" {
		t.Fatalf("unexpected thread-key conversations: %#v", conversations)
	}
	configured, err := ec.threadJID(recipient)
	if err != nil || configured.Server == waTypes.GroupServer {
		t.Fatalf("configured recipient JID = %#v, %v", configured, err)
	}
	ec.threadsMu.RLock()
	group, configuredGroup := ec.groupSettings[recipient]
	ec.threadsMu.RUnlock()
	if !configuredGroup || group {
		t.Fatalf("recipient group setting = %t, %t; want configured direct", group, configuredGroup)
	}
}

func TestLookupRequestedDirectThreadKeyRetriesAndQueriesRecipientName(t *testing.T) {
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	stubRequestedDirectPolling(t, time.Millisecond, 5*time.Millisecond)
	a, _, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.responses = []*table.LSTable{
		{},
		{},
		{LSUpdateThreadAuthorityAndMappingWithOTIDFromJID: []*table.LSUpdateThreadAuthorityAndMappingWithOTIDFromJID{{
			ThreadKey: threadKey, ThreadJID: recipient,
		}}},
		{LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			directLookupTestContact(recipient, "Queried Recipient"),
		}},
	}
	if err := a.lookupRequestedDirect(context.Background()); err != nil {
		t.Fatalf("retrying thread-key lookup returned error: %v", err)
	}
	if len(lightspeed.createTasks) != 2 || lightspeed.createTasks[0].SyncGroup != 1 || lightspeed.createTasks[1].SyncGroup != 95 {
		t.Fatalf("unexpected create-thread retries: %#v", lightspeed.createTasks)
	}
	if len(lightspeed.contactIDs) != 2 || lightspeed.contactIDs[0] != threadKey || lightspeed.contactIDs[1] != recipient {
		t.Fatalf("unexpected contact query sequence: %v", lightspeed.contactIDs)
	}
	if lightspeed.whatsAppCalls != 0 {
		t.Fatal("thread-key lookup attempted to create a WhatsApp thread")
	}
	a.cache.mu.RLock()
	alias := a.cache.threadAliases[threadKey]
	name := a.cache.contacts[recipient]
	thread := a.cache.threads[recipient]
	a.cache.mu.RUnlock()
	if alias != recipient || name != "Queried Recipient" || thread == nil || thread.lightspeedID != threadKey ||
		thread.threadType != table.ENCRYPTED_OVER_WA_ONE_TO_ONE {
		t.Fatalf("unexpected retried lookup cache: alias=%d name=%q thread=%#v", alias, name, thread)
	}
}

func TestLookupRequestedDirectThreadKeyUsesCachedAlias(t *testing.T) {
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	a, _, lightspeed := newDirectLookupTestApp(t)
	a.cache.ingest(directLookupTestThreadTable(threadKey, recipient, "Cached Recipient"))
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.response = &table.LSTable{}
	if err := a.lookupRequestedDirect(context.Background()); err != nil {
		t.Fatalf("cached thread-key lookup returned error: %v", err)
	}
	if len(lightspeed.createTasks) != 0 || len(lightspeed.contactIDs) != 1 {
		t.Fatalf("cached alias triggered requests: create=%d contacts=%v", len(lightspeed.createTasks), lightspeed.contactIDs)
	}
}

func TestLookupRequestedDirectThreadKeyPollsForAsyncMapping(t *testing.T) {
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	stubRequestedDirectPolling(t, time.Millisecond, 100*time.Millisecond)
	a, _, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.responses = []*table.LSTable{{}, {}}
	done := make(chan struct{})
	go func() {
		defer close(done)
		time.Sleep(5 * time.Millisecond)
		a.cache.ingest(directLookupTestThreadTable(threadKey, recipient, "Async Recipient"))
	}()
	err := a.lookupRequestedDirect(context.Background())
	<-done
	if err != nil {
		t.Fatalf("asynchronous thread-key lookup returned error: %v", err)
	}
	if len(lightspeed.createTasks) != 1 {
		t.Fatalf("asynchronous mapping caused %d create-thread requests, want 1", len(lightspeed.createTasks))
	}
}

func TestPollRequestedDirectAliasRespectsContext(t *testing.T) {
	stubRequestedDirectPolling(t, time.Hour, time.Hour)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, matched, err := pollRequestedDirectAlias(ctx, newMessageCache(), 1000001); !errors.Is(err, context.Canceled) || matched {
		t.Fatalf("canceled poll returned matched=%t, err=%v", matched, err)
	}
}

func TestLookupRequestedDirectThreadKeyNoMappingIsSanitized(t *testing.T) {
	const threadKey = int64(1000001)
	stubRequestedDirectPolling(t, time.Millisecond, 2*time.Millisecond)
	a, ec, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.responses = []*table.LSTable{{}, {}, {}}
	err := a.lookupRequestedDirect(context.Background())
	if !errors.Is(err, errRequestedDirectNoMapping) {
		t.Fatalf("no-mapping error = %v, want %v", err, errRequestedDirectNoMapping)
	}
	for _, sensitive := range []string{"1000001", "1000002", "Sensitive"} {
		if strings.Contains(err.Error(), sensitive) {
			t.Fatalf("no-mapping error exposed %q: %v", sensitive, err)
		}
	}
	if len(lightspeed.createTasks) != 2 || lightspeed.whatsAppCalls != 0 {
		t.Fatalf("unexpected no-mapping tasks: create=%d WhatsApp=%d", len(lightspeed.createTasks), lightspeed.whatsAppCalls)
	}
	requireDirectNotConfigured(t, ec, threadKey)
}

func TestLookupRequestedDirectThreadKeyRejectsGroupMapping(t *testing.T) {
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	a, ec, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.responses = []*table.LSTable{
		{},
		{
			LSVerifyHybridThreadExists: []*table.LSVerifyHybridThreadExists{{
				ThreadKey: threadKey, ThreadJID: recipient, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, IsGroupThread: true,
			}},
			LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{directLookupTestContact(recipient, "Sensitive")},
		},
	}
	err := a.lookupRequestedDirect(context.Background())
	if !errors.Is(err, errRequestedDirectConflict) || strings.Contains(err.Error(), "Sensitive") {
		t.Fatalf("group mapping error = %v, want sanitized conflict", err)
	}
	if len(lightspeed.contactIDs) != 1 {
		t.Fatalf("group mapping triggered recipient name query: %v", lightspeed.contactIDs)
	}
	requireDirectNotConfigured(t, ec, recipient)
}

func TestLookupRequestedDirectThreadKeyRejectsConflictingAliases(t *testing.T) {
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	const otherKey = int64(1000003)
	t.Run("other alias for recipient", func(t *testing.T) {
		a, ec, lightspeed := newDirectLookupTestApp(t)
		a.cache.threadAliases[otherKey] = recipient
		t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
		t.Setenv(requestedGroupIDEnv, "")
		lightspeed.responses = []*table.LSTable{{}, directLookupTestThreadTable(threadKey, recipient, "Sensitive")}
		if err := a.lookupRequestedDirect(context.Background()); !errors.Is(err, errRequestedDirectConflict) {
			t.Fatalf("conflicting alias error = %v, want conflict", err)
		}
		requireDirectNotConfigured(t, ec, recipient)
	})
	t.Run("non-hybrid alias", func(t *testing.T) {
		a, ec, lightspeed := newDirectLookupTestApp(t)
		a.cache.ingest(&table.LSTable{LSCreateOpenToE2EEThreadLink: []*table.LSCreateOpenToE2EEThreadLink{{
			OpenThreadID: threadKey, ArmadilloThreadID: recipient,
		}}})
		t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
		t.Setenv(requestedGroupIDEnv, "")
		lightspeed.response = &table.LSTable{}
		if err := a.lookupRequestedDirect(context.Background()); !errors.Is(err, errRequestedDirectConflict) {
			t.Fatalf("non-hybrid alias error = %v, want conflict", err)
		}
		if len(lightspeed.createTasks) != 0 {
			t.Fatal("non-hybrid alias triggered thread creation requests")
		}
		requireDirectNotConfigured(t, ec, recipient)
	})
}

func TestLookupRequestedDirectThreadKeyRequiresRecipientName(t *testing.T) {
	const threadKey = int64(1000001)
	const recipient = int64(1000002)
	a, ec, lightspeed := newDirectLookupTestApp(t)
	t.Setenv(requestedDirectIDEnv, strconv.FormatInt(threadKey, 10))
	t.Setenv(requestedGroupIDEnv, "")
	lightspeed.responses = []*table.LSTable{
		{},
		directLookupTestThreadTable(threadKey, recipient, ""),
		{},
	}
	if err := a.lookupRequestedDirect(context.Background()); !errors.Is(err, errRequestedDirectName) {
		t.Fatalf("missing recipient name error = %v, want %v", err, errRequestedDirectName)
	}
	requireDirectNotConfigured(t, ec, recipient)
}
