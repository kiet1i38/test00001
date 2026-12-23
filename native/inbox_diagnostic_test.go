package main

import (
	"context"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/endpoints"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

const (
	inboxDiagnosticStartTimeout  = 45 * time.Second
	inboxDiagnosticSearchTimeout = 15 * time.Second
)

type inboxDiagnosticSnapshot struct {
	regularThreads   int
	encryptedThreads int
	e2eeActive       bool
	lsActive         bool
	nameOnlyMatches  int
	raw              bool
	aliasKey         bool
	aliasValue       bool
	contact          bool
	aliasMapped      bool
	aliasTitleMatch  bool
	aliasDirect      bool
	aliasEncrypted   bool
}

func inboxDiagnosticTitleLocked(cache *messageCache, thread *cachedThread) string {
	title := strings.TrimSpace(thread.name)
	if thread.threadType.IsOneToOne() || thread.threadType == table.UNKNOWN_THREAD_TYPE {
		if contactName := cache.contacts[thread.id]; contactName != "" {
			title = contactName
		} else if contactName := cache.contacts[thread.lightspeedID]; contactName != "" {
			title = contactName
		}
	}
	return title
}

func readInboxDiagnosticSnapshot(a *app, requestedID int64, title string) (snapshot inboxDiagnosticSnapshot) {
	a.mu.Lock()
	started := a.started
	client := a.client
	encrypted := a.encrypted
	connectionErr := a.connectionErr
	encryptedErr := a.encryptedErr
	a.mu.Unlock()

	snapshot.lsActive = started && connectionErr == "" && client != nil && client.IsConnected()
	if started && encryptedErr == "" {
		if encryptedClient, ok := encrypted.(*encryptedClient); ok && encryptedClient != nil {
			encryptedClient.lifecycleMu.RLock()
			waClient := encryptedClient.client
			closed := encryptedClient.closed
			encryptedClient.lifecycleMu.RUnlock()
			snapshot.e2eeActive = !closed && waClient != nil && waClient.IsConnected() && waClient.IsLoggedIn()
		}
	}

	cache := a.cache
	cache.mu.RLock()
	defer cache.mu.RUnlock()
	for _, thread := range cache.threads {
		if thread == nil {
			continue
		}
		if thread.encrypted {
			snapshot.encryptedThreads++
		} else {
			snapshot.regularThreads++
		}
		if inboxDiagnosticTitleLocked(cache, thread) == title {
			snapshot.nameOnlyMatches++
		}
	}

	if thread, ok := cache.threads[requestedID]; ok && thread != nil {
		snapshot.raw = true
	}
	canonicalID := int64(0)
	if mapped, ok := cache.threadAliases[requestedID]; ok {
		snapshot.aliasKey = true
		if mapped != 0 {
			snapshot.aliasMapped = true
			canonicalID = mapped
		}
	}
	for _, mapped := range cache.threadAliases {
		if mapped == requestedID {
			snapshot.aliasValue = true
			break
		}
	}
	if !snapshot.aliasMapped && snapshot.aliasValue {
		snapshot.aliasMapped = true
		canonicalID = requestedID
	}
	_, snapshot.contact = cache.contacts[requestedID]

	if snapshot.aliasMapped {
		if thread := cache.threads[canonicalID]; thread != nil {
			snapshot.aliasTitleMatch = inboxDiagnosticTitleLocked(cache, thread) == title
			snapshot.aliasDirect = thread.threadType.IsOneToOne()
			snapshot.aliasEncrypted = thread.encrypted
		}
	}
	return snapshot
}

func logInboxDiagnosticSnapshot(t *testing.T, a *app, requestedID int64, title string, elapsed time.Duration) {
	t.Helper()
	snapshot := readInboxDiagnosticSnapshot(a, requestedID, title)
	seconds := int64(elapsed / time.Second)
	t.Logf("inbox sync seconds=%d regular_threads=%d encrypted_threads=%d e2ee_active=%t ls_active=%t name_only_matches=%d id_raw=%t id_alias_key=%t id_alias_value=%t id_contact=%t",
		seconds, snapshot.regularThreads, snapshot.encryptedThreads, snapshot.e2eeActive, snapshot.lsActive,
		snapshot.nameOnlyMatches, snapshot.raw, snapshot.aliasKey, snapshot.aliasValue, snapshot.contact)
	if snapshot.aliasMapped {
		t.Logf("inbox sync seconds=%d alias_title_match=%t alias_direct=%t alias_encrypted=%t",
			seconds, snapshot.aliasTitleMatch, snapshot.aliasDirect, snapshot.aliasEncrypted)
	}
}

func runInboxDiagnosticSearch(t *testing.T, a *app, rawID string, requestedID int64, title string) {
	t.Helper()
	a.mu.Lock()
	started := a.started
	client := a.client
	a.mu.Unlock()
	if !started || client == nil {
		t.Error("inbox search unavailable")
		return
	}

	ctx, cancel := context.WithTimeout(context.Background(), inboxDiagnosticSearchTimeout)
	defer cancel()
	task := &socket.SearchUserTask{
		Query: title,
		SupportedTypes: []table.SearchType{
			table.SearchTypeContact, table.SearchTypeGroup, table.SearchTypePage, table.SearchTypeNonContact,
			table.SearchTypeIGContactFollowing, table.SearchTypeIGContactNonFollowing,
			table.SearchTypeIGNonContactFollowing, table.SearchTypeIGNonContactNonFollowing,
			table.SearchTypeCommunityMessagingThread,
		},
		SurfaceType: 5,
		Secondary:   false,
	}
	response, err := client.ExecuteTasks(ctx, task)
	if err != nil {
		t.Error("inbox search request failed")
		return
	}
	if response == nil {
		t.Error("inbox search returned no response")
		return
	}

	exactNameMatches := 0
	var resultIDMatch, getFBIDMatch, otherUserIDMatch, direct bool
	for _, result := range response.LSInsertSearchResult {
		if result == nil || result.DisplayName != title {
			continue
		}
		exactNameMatches++
		resultMatch := result.ResultId == rawID
		fbidMatch := result.GetFBID() == requestedID
		otherUserMatch := result.OtherUserId == requestedID
		resultIDMatch = resultIDMatch || resultMatch
		getFBIDMatch = getFBIDMatch || fbidMatch
		otherUserIDMatch = otherUserIDMatch || otherUserMatch
		if resultMatch || fbidMatch || otherUserMatch {
			direct = direct || result.ThreadType.IsOneToOne()
		}
	}
	t.Logf("inbox search exact_name_matches=%d id_result_id=%t id_get_fbid=%t id_other_user_id=%t direct=%t",
		exactNameMatches, resultIDMatch, getFBIDMatch, otherUserIDMatch, direct)
}

func TestInboxSync(t *testing.T) {
	if os.Getenv("M_TUI_CHECK_INBOX") != "1" {
		t.Skip("opt-in inbox diagnostic is disabled")
	}
	rawID := os.Getenv("M_TUI_CHECK_ID")
	title := os.Getenv("M_TUI_CHECK_TITLE")
	if rawID == "" || title == "" {
		t.Fatal("M_TUI_CHECK_ID and M_TUI_CHECK_TITLE are required")
	}
	requestedID, err := strconv.ParseInt(rawID, 10, 64)
	if err != nil || requestedID <= 0 || strconv.FormatInt(requestedID, 10) != rawID {
		t.Fatal("M_TUI_CHECK_ID must be a positive decimal integer")
	}

	originalEndpoints := endpoints.FacebookEndpoints
	configureFacebookEndpoints()
	t.Cleanup(func() {
		endpoints.FacebookEndpoints = originalEndpoints
	})

	a := newApp()
	defer a.Close()
	startCtx, startCancel := context.WithTimeout(context.Background(), inboxDiagnosticStartTimeout)
	err = a.start(startCtx)
	startCancel()
	if err != nil {
		t.Fatal("inbox diagnostic start failed")
	}

	startedAt := time.Now()
	for _, elapsed := range []time.Duration{0, 4 * time.Second, 12 * time.Second} {
		if remaining := elapsed - time.Since(startedAt); remaining > 0 {
			time.Sleep(remaining)
		}
		logInboxDiagnosticSnapshot(t, a, requestedID, title, elapsed)
	}
	runInboxDiagnosticSearch(t, a, rawID, requestedID, title)
}
