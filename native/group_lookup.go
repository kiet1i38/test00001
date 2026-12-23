package main

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	waTypes "go.mau.fi/whatsmeow/types"
)

const requestedGroupIDEnv = "M_TUI_GROUP_ID"

var (
	errRequestedGroupIdentity = errors.New("encrypted group lookup returned an unconfirmed group identity")
	errRequestedGroupTitle    = errors.New("encrypted group lookup returned an empty group title")
	errRequestedGroupConflict = errors.New("encrypted group lookup conflicts with an existing conversation identity")
)

type requestedGroupInfoQuery func(context.Context, *whatsmeow.Client, waTypes.JID) (*waTypes.GroupInfo, error)

var queryRequestedGroupInfo requestedGroupInfoQuery = func(ctx context.Context, client *whatsmeow.Client, jid waTypes.JID) (*waTypes.GroupInfo, error) {
	return client.GetGroupInfo(ctx, jid)
}

func parseRequestedGroup(raw string) (int64, waTypes.JID, error) {
	id, err := strconv.ParseInt(raw, 10, 64)
	if raw == "" || err != nil || id <= 0 || strconv.FormatInt(id, 10) != raw {
		return 0, waTypes.JID{}, errors.New("M_TUI_GROUP_ID must be a positive decimal integer")
	}
	return id, waTypes.NewJID(raw, waTypes.GroupServer), nil
}

func confirmRequestedGroup(id int64, requested waTypes.JID, info *waTypes.GroupInfo) (string, error) {
	expected := waTypes.NewJID(strconv.FormatInt(id, 10), waTypes.GroupServer)
	if id <= 0 || requested != expected || info == nil || info.JID != requested {
		return "", errRequestedGroupIdentity
	}
	title := strings.TrimSpace(info.Name)
	if title == "" {
		return "", errRequestedGroupTitle
	}
	return title, nil
}

func validateRequestedGroupClient(ec *encryptedClient, id int64, requested waTypes.JID) error {
	if ec == nil {
		return errRequestedGroupConflict
	}
	ec.threadsMu.RLock()
	defer ec.threadsMu.RUnlock()
	if _, conflict := ec.threadConflicts[id]; conflict {
		return errRequestedGroupConflict
	}
	if group, configured := ec.groupSettings[id]; configured && !group {
		return errRequestedGroupConflict
	}
	if learned, ok := ec.threads[id]; ok {
		normalized, err := normalizeEncryptedSendJID(learned)
		if err != nil || normalized != requested {
			return errRequestedGroupConflict
		}
	}
	return nil
}

func validateRequestedGroupCacheLocked(cache *messageCache, id int64) error {
	if _, aliased := cache.threadAliases[id]; aliased {
		return errRequestedGroupConflict
	}
	for _, mapped := range cache.threadAliases {
		if mapped == id {
			return errRequestedGroupConflict
		}
	}
	for key, thread := range cache.threads {
		if key != id && thread != nil && (thread.id == id || thread.lightspeedID == id) {
			return errRequestedGroupConflict
		}
	}
	if thread, exists := cache.threads[id]; exists {
		if thread == nil || thread.id != id || thread.lightspeedID != id ||
			!thread.encrypted || thread.threadType != table.ENCRYPTED_OVER_WA_GROUP {
			return errRequestedGroupConflict
		}
	}
	return nil
}

func cacheConfirmedRequestedGroup(cache *messageCache, ec *encryptedClient, id int64, requested waTypes.JID, title string) error {
	if cache == nil {
		return errors.New("encrypted group lookup requires a message cache")
	}
	err := func() error {
		cache.mu.Lock()
		defer cache.mu.Unlock()
		if err := validateRequestedGroupCacheLocked(cache, id); err != nil {
			return err
		}
		if err := validateRequestedGroupClient(ec, id, requested); err != nil {
			return err
		}

		var snippet, folder string
		var activity, snippetSender int64
		if existing := cache.threads[id]; existing != nil {
			snippet = existing.snippet
			folder = existing.folder
			activity = existing.activity
			snippetSender = existing.snippetSender
		}
		cache.upsertThreadLocked(id, title, snippet, folder, table.ENCRYPTED_OVER_WA_GROUP, activity, snippetSender)
		cache.boundThreadsLocked()
		thread := cache.threads[id]
		if thread == nil || thread.id != id || thread.lightspeedID != id || thread.name != title ||
			thread.threadType != table.ENCRYPTED_OVER_WA_GROUP || !thread.encrypted {
			return errors.New("encrypted group lookup could not cache the confirmed group")
		}
		ec.SetGroup(id, true)
		return nil
	}()
	if err != nil {
		return err
	}
	cache.flush()
	return nil
}

func (a *app) lookupRequestedGroup(ctx context.Context) error {
	raw := os.Getenv(requestedGroupIDEnv)
	if raw == "" {
		return a.lookupRequestedDirect(ctx)
	}
	id, requested, err := parseRequestedGroup(raw)
	if err != nil {
		return err
	}
	if a == nil {
		return errors.New("encrypted group lookup requires an active app")
	}
	a.mu.Lock()
	started := a.started
	transport := a.encrypted
	cache := a.cache
	a.mu.Unlock()
	if !started {
		return errors.New("native helper is not started; send a start request first")
	}
	ec, ok := transport.(*encryptedClient)
	if !ok || ec == nil {
		return errors.New("encrypted group lookup requires an active encrypted client")
	}

	opCtx, client, done, err := ec.beginOperation(ctx)
	if err != nil {
		return errors.New("encrypted group lookup is unavailable; restart the helper and retry")
	}
	defer done()
	info, err := queryRequestedGroupInfo(opCtx, client, requested)
	if err != nil {
		return errors.New(safeNetworkError(err, "encrypted group lookup failed; check the connection and retry"))
	}
	title, err := confirmRequestedGroup(id, requested, info)
	if err != nil {
		return err
	}
	return cacheConfirmedRequestedGroup(cache, ec, id, requested, title)
}
