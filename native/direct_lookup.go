package main

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"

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
	errRequestedDirectNotReady  = errors.New("encrypted direct lookup transport is not ready; restart the helper and retry")
)

type requestedDirectContactQuery func(context.Context, lightspeedAPI, int64) (*table.LSTable, error)

var queryRequestedDirectContact requestedDirectContactQuery = func(ctx context.Context, client lightspeedAPI, id int64) (*table.LSTable, error) {
	if err := client.WaitUntilCanSendMessages(ctx, sendWaitTimeout); err != nil {
		return nil, err
	}
	return client.ExecuteTasks(ctx, &socket.GetContactsFullTask{ContactID: id})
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
		return errors.New(safeNetworkError(err, "encrypted direct lookup failed; check the connection and retry"))
	}
	name, err := confirmRequestedDirect(id, tbl, cache)
	if err != nil {
		return err
	}
	return cacheConfirmedRequestedDirect(cache, ec, id, name)
}
