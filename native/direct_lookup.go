package main

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	waTypes "go.mau.fi/whatsmeow/types"
)

const requestedDirectIDEnv = "M_TUI_DIRECT_ID"

var (
	errRequestedDirectIdentity  = errors.New("encrypted direct lookup returned an unconfirmed contact identity")
	errRequestedDirectName      = errors.New("encrypted direct lookup returned an empty contact name")
	errRequestedDirectConflict  = errors.New("encrypted direct lookup conflicts with an existing conversation identity")
	errRequestedDirectNoContact = errors.New("encrypted direct lookup found no matching contact")
	errRequestedDirectNoMapping = errors.New("encrypted direct link could not be resolved to a recipient")
	errRequestedDirectNotReady  = errors.New("encrypted direct lookup transport is not ready; restart the helper and retry")

	requestedDirectMappingPollInterval = 25 * time.Millisecond
	requestedDirectMappingPollTimeout  = 5 * time.Second
)

type requestedDirectContactQuery func(context.Context, lightspeedAPI, int64) (*table.LSTable, error)

var queryRequestedDirectContact requestedDirectContactQuery = func(ctx context.Context, client lightspeedAPI, id int64) (*table.LSTable, error) {
	if err := client.WaitUntilCanSendMessages(ctx, sendWaitTimeout); err != nil {
		return nil, err
	}
	return client.ExecuteTasks(ctx, &socket.GetContactsFullTask{ContactID: id})
}

func requestedDirectAlias(cache *messageCache, threadKey int64) (int64, bool) {
	if cache == nil {
		return 0, false
	}
	cache.mu.RLock()
	defer cache.mu.RUnlock()
	jid, ok := cache.threadAliases[threadKey]
	return jid, ok
}

func pollRequestedDirectAlias(ctx context.Context, cache *messageCache, threadKey int64) (int64, bool, error) {
	if jid, ok := requestedDirectAlias(cache, threadKey); ok {
		return jid, true, nil
	}
	interval := requestedDirectMappingPollInterval
	if interval <= 0 {
		interval = time.Nanosecond
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	timer := time.NewTimer(requestedDirectMappingPollTimeout)
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return 0, false, ctx.Err()
		case <-timer.C:
			return 0, false, nil
		case <-ticker.C:
			if jid, ok := requestedDirectAlias(cache, threadKey); ok {
				return jid, true, nil
			}
		}
	}
}

func validateRequestedDirectThreadCacheLocked(cache *messageCache, threadKey, jid int64) error {
	if cache == nil || threadKey <= 0 || jid <= 0 {
		return errRequestedDirectConflict
	}
	mapped, ok := cache.threadAliases[threadKey]
	if !ok {
		return errRequestedDirectNoMapping
	}
	hybridMapped, hybrid := cache.hybridThreadAliases[threadKey]
	if mapped != jid || !hybrid || hybridMapped != jid {
		return errRequestedDirectConflict
	}
	for key, mappedID := range cache.threadAliases {
		// The legacy open chat may alias the recipient's own ID to itself.
		if (key == threadKey || key == jid) && mappedID == jid {
			continue
		}
		if key == threadKey || key == jid || mappedID == threadKey || mappedID == jid {
			return errRequestedDirectConflict
		}
	}
	for key, thread := range cache.threads {
		if key == jid {
			continue
		}
		if thread == nil {
			if key == threadKey {
				return errRequestedDirectConflict
			}
			continue
		}
		if key == threadKey || thread.id == threadKey || thread.lightspeedID == threadKey ||
			thread.id == jid || thread.lightspeedID == jid {
			return errRequestedDirectConflict
		}
	}
	if thread := cache.threads[jid]; thread != nil {
		if thread.id != jid || thread.lightspeedID != threadKey || !thread.encrypted || thread.groupHint {
			return errRequestedDirectConflict
		}
		if thread.threadType != table.UNKNOWN_THREAD_TYPE && !thread.threadType.IsOneToOne() {
			return errRequestedDirectConflict
		}
	}
	return nil
}

func validateRequestedDirectThreadCache(cache *messageCache, threadKey, jid int64) error {
	if cache == nil {
		return errRequestedDirectConflict
	}
	cache.mu.RLock()
	defer cache.mu.RUnlock()
	return validateRequestedDirectThreadCacheLocked(cache, threadKey, jid)
}

func cachedRequestedDirectName(cache *messageCache, id int64) string {
	if cache == nil {
		return ""
	}
	cache.mu.RLock()
	defer cache.mu.RUnlock()
	return strings.TrimSpace(cache.contacts[id])
}

func requestedDirectNetworkError(err error, apps []*app) error {
	const fallback = "encrypted direct lookup failed; check the connection and retry"
	if len(apps) > 0 && apps[0] != nil {
		return apps[0].newSafeNetworkError(err, fallback)
	}
	return errors.New(safeNetworkError(err, fallback))
}

func resolveRequestedDirectThreadName(ctx context.Context, client lightspeedAPI, cache *messageCache, jid int64, apps ...*app) (string, error) {
	if name := cachedRequestedDirectName(cache, jid); name != "" {
		return name, nil
	}
	tbl, err := queryRequestedDirectContact(ctx, client, jid)
	if err != nil {
		return "", requestedDirectNetworkError(err, apps)
	}
	if name := cachedRequestedDirectName(cache, jid); name != "" {
		return name, nil
	}
	name, err := confirmRequestedDirect(jid, tbl, cache)
	if errors.Is(err, errRequestedDirectNoContact) {
		return "", errRequestedDirectName
	}
	return name, err
}

func cacheConfirmedRequestedDirectThread(cache *messageCache, ec *encryptedClient, threadKey, jid int64, name string) error {
	if cache == nil {
		return errors.New("encrypted direct lookup requires a message cache")
	}
	name = strings.TrimSpace(name)
	if name == "" {
		return errRequestedDirectName
	}
	err := func() error {
		cache.mu.Lock()
		defer cache.mu.Unlock()
		if err := validateRequestedDirectThreadCacheLocked(cache, threadKey, jid); err != nil {
			return err
		}
		if err := validateRequestedDirectClient(ec, jid); err != nil {
			return err
		}

		var snippet, folder string
		var activity, snippetSender int64
		if existing := cache.threads[jid]; existing != nil {
			snippet = existing.snippet
			folder = existing.folder
			activity = existing.activity
			snippetSender = existing.snippetSender
		}
		cache.putContactLocked(jid, name)
		cache.upsertThreadLocked(threadKey, name, snippet, folder, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, activity, snippetSender)
		cache.boundThreadsLocked()
		thread := cache.threads[jid]
		if cache.threadAliases[threadKey] != jid || thread == nil || thread.id != jid ||
			thread.lightspeedID != threadKey || thread.name != name || thread.groupHint ||
			thread.threadType != table.ENCRYPTED_OVER_WA_ONE_TO_ONE || !thread.encrypted {
			return errors.New("encrypted direct lookup could not cache the confirmed thread")
		}
		ec.SetGroup(jid, false)
		return nil
	}()
	if err != nil {
		return err
	}
	cache.flush()
	return nil
}

func lookupRequestedDirectThreadKey(ctx context.Context, client lightspeedAPI, cache *messageCache, ec *encryptedClient, threadKey int64, apps ...*app) error {
	if cache == nil {
		return errors.New("encrypted direct lookup requires a message cache")
	}
	jid, mapped := requestedDirectAlias(cache, threadKey)
	if !mapped {
		for _, syncGroup := range []int{1, 95} {
			tbl, err := client.ExecuteTasks(ctx, &socket.CreateThreadTask{
				ThreadFBID:                threadKey,
				ForceUpsert:               0,
				UseOpenMessengerTransport: 0,
				SyncGroup:                 syncGroup,
				MetadataOnly:              0,
				PreviewOnly:               0,
			})
			if err != nil {
				return requestedDirectNetworkError(err, apps)
			}
			cache.ingest(tbl)
			jid, mapped, err = pollRequestedDirectAlias(ctx, cache, threadKey)
			if err != nil {
				return requestedDirectNetworkError(err, apps)
			}
			if mapped {
				break
			}
		}
	}
	if !mapped {
		return errRequestedDirectNoMapping
	}
	if err := validateRequestedDirectThreadCache(cache, threadKey, jid); err != nil {
		return err
	}
	if err := validateRequestedDirectClient(ec, jid); err != nil {
		return err
	}
	name, err := resolveRequestedDirectThreadName(ctx, client, cache, jid, apps...)
	if err != nil {
		return err
	}
	return cacheConfirmedRequestedDirectThread(cache, ec, threadKey, jid, name)
}

func parseRequestedDirect(raw string) (int64, error) {
	id, err := strconv.ParseInt(raw, 10, 64)
	if raw == "" || err != nil || id <= 0 || strconv.FormatInt(id, 10) != raw {
		return 0, errors.New("M_TUI_DIRECT_ID must be a positive decimal integer")
	}
	return id, nil
}

func confirmRequestedDirect(id int64, tbl *table.LSTable, cache *messageCache) (string, error) {
	if id <= 0 || tbl == nil {
		return "", errRequestedDirectNoContact
	}

	for _, contact := range tbl.LSDeleteThenInsertContact {
		if contact.Id == id {
			name := strings.TrimSpace(contact.Name)
			if name == "" {
				return "", errRequestedDirectName
			}
			return name, nil
		}
	}
	for _, contact := range tbl.LSVerifyContactRowExists {
		if contact.ContactId == id {
			name := strings.TrimSpace(contact.Name)
			if name == "" {
				return "", errRequestedDirectName
			}
			return name, nil
		}
	}
	for _, contact := range tbl.LSVerifyContactParticipantExist {
		if contact.ContactID == id {
			name := strings.TrimSpace(contact.Name)
			if name == "" {
				return "", errRequestedDirectName
			}
			return name, nil
		}
	}

	hasHybridMapping := false
	for _, mapping := range tbl.LSVerifyHybridThreadExists {
		if mapping.ThreadJID != id || mapping.IsGroupThread {
			continue
		}
		switch mapping.ThreadType {
		case table.ENCRYPTED_OVER_WA_ONE_TO_ONE, table.TINCAN_ONE_TO_ONE,
			table.TINCAN_ONE_TO_ONE_DISAPPEARING, table.ONE_TO_ONE:
			hasHybridMapping = true
		}
	}
	if !hasHybridMapping {
		return "", errRequestedDirectNoContact
	}

	if cache != nil {
		cache.mu.RLock()
		name := strings.TrimSpace(cache.contacts[id])
		cache.mu.RUnlock()
		if name != "" {
			return name, nil
		}
	}
	return "", errRequestedDirectName
}

func validateRequestedDirectClient(ec *encryptedClient, id int64) error {
	if ec == nil {
		return errRequestedDirectConflict
	}
	ec.threadsMu.RLock()
	defer ec.threadsMu.RUnlock()
	if _, conflict := ec.threadConflicts[id]; conflict {
		return errRequestedDirectConflict
	}
	if group, configured := ec.groupSettings[id]; configured && group {
		return errRequestedDirectConflict
	}
	if learned, ok := ec.threads[id]; ok {
		normalized, err := normalizeEncryptedSendJID(learned)
		if err != nil || normalized.Server == waTypes.GroupServer {
			return errRequestedDirectConflict
		}
	}
	return nil
}

func validateRequestedDirectCacheLocked(cache *messageCache, id int64) error {
	if _, aliased := cache.threadAliases[id]; aliased {
		return errRequestedDirectConflict
	}
	for _, mapped := range cache.threadAliases {
		if mapped == id {
			return errRequestedDirectConflict
		}
	}
	for key, thread := range cache.threads {
		if key != id && thread != nil && (thread.id == id || thread.lightspeedID == id) {
			return errRequestedDirectConflict
		}
	}
	if thread, exists := cache.threads[id]; exists {
		if thread == nil || thread.id != id || thread.lightspeedID != id ||
			!thread.encrypted || thread.threadType != table.ENCRYPTED_OVER_WA_ONE_TO_ONE {
			return errRequestedDirectConflict
		}
	}
	return nil
}

func cacheConfirmedRequestedDirect(cache *messageCache, ec *encryptedClient, id int64, name string) error {
	if cache == nil {
		return errors.New("encrypted direct lookup requires a message cache")
	}
	err := func() error {
		cache.mu.Lock()
		defer cache.mu.Unlock()
		if err := validateRequestedDirectCacheLocked(cache, id); err != nil {
			return err
		}
		if err := validateRequestedDirectClient(ec, id); err != nil {
			return err
		}

		cache.putContactLocked(id, name)

		var snippet, folder string
		var activity, snippetSender int64
		if existing := cache.threads[id]; existing != nil {
			snippet = existing.snippet
			folder = existing.folder
			activity = existing.activity
			snippetSender = existing.snippetSender
		}
		cache.upsertThreadLocked(id, name, snippet, folder, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, activity, snippetSender)
		cache.boundThreadsLocked()
		thread := cache.threads[id]
		if thread == nil || thread.id != id || thread.lightspeedID != id || thread.name != name ||
			thread.threadType != table.ENCRYPTED_OVER_WA_ONE_TO_ONE || !thread.encrypted {
			return errors.New("encrypted direct lookup could not cache the confirmed contact")
		}
		ec.SetGroup(id, false)
		return nil
	}()
	if err != nil {
		return err
	}
	cache.flush()
	return nil
}

func (a *app) lookupRequestedDirect(ctx context.Context) error {
	raw := os.Getenv(requestedDirectIDEnv)
	if raw == "" {
		return nil
	}
	id, err := parseRequestedDirect(raw)
	if err != nil {
		return err
	}
	if a == nil {
		return errors.New("encrypted direct lookup requires an active app")
	}
	apps := []*app{a}
	a.mu.Lock()
	started := a.started
	transport := a.encrypted
	lightspeed := a.lightspeed
	cache := a.cache
	a.mu.Unlock()
	if !started {
		return errors.New("native helper is not started; send a start request first")
	}
	ec, ok := transport.(*encryptedClient)
	if !ok || ec == nil {
		return errors.New("encrypted direct lookup requires an active encrypted client")
	}
	if lightspeed == nil {
		return errRequestedDirectNotReady
	}

	tbl, err := queryRequestedDirectContact(ctx, lightspeed, id)
	if err != nil {
		return requestedDirectNetworkError(err, apps)
	}
	name, err := confirmRequestedDirect(id, tbl, cache)
	if errors.Is(err, errRequestedDirectNoContact) {
		return lookupRequestedDirectThreadKey(ctx, lightspeed, cache, ec, id, a)
	}
	if err != nil {
		return err
	}
	return cacheConfirmedRequestedDirect(cache, ec, id, name)
}
