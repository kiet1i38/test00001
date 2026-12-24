package main

import (
	"context"
	"errors"
	"sync"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

const (
	regularHistoryRowTimeout        = 10 * time.Second
	maxEncryptedHistoryPagesPerCall = 6
)

type historyPosition struct {
	timestampMS int64
	messageID   string
	hasMore     bool
	initialized bool
}

type historyDeviceLoader func(userID int64) (*securehistory.Device, error)
type historyFetcherProvider func() encryptedHistoryFetcher

type regularHistoryNotification struct {
	insert *table.LSInsertNewMessageRange
	update *table.LSUpdateExistingMessageRange
}

type regularHistoryAttempt struct {
	before   map[string]struct{}
	pending  []regularHistoryNotification
	position historyPosition
}

func (a *app) historyLock(threadID int64) *sync.Mutex {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	if a.historyLocks == nil {
		a.historyLocks = make(map[int64]*sync.Mutex)
	}
	lock := a.historyLocks[threadID]
	if lock == nil {
		lock = &sync.Mutex{}
		a.historyLocks[threadID] = lock
	}
	return lock
}

func (a *app) historyPosition(threadID int64) (historyPosition, bool) {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	position, ok := a.historyPositions[threadID]
	return position, ok
}

func (a *app) setHistoryPosition(threadID int64, position historyPosition) {
	a.historyStateMu.Lock()
	if a.historyPositions == nil {
		a.historyPositions = make(map[int64]historyPosition)
	}
	a.historyPositions[threadID] = position
	a.historyStateMu.Unlock()
}

func (a *app) initialHistoryPosition(thread threadSnapshot) (historyPosition, error) {
	if position, ok := a.historyPosition(thread.id); ok {
		return position, nil
	}
	position := historyPosition{
		timestampMS: time.Now().Add(time.Minute).UnixMilli(),
		hasMore:     true,
		initialized: true,
	}
	if !thread.encrypted {
		if oldest, ok := a.cache.oldestMessage(thread.id); ok {
			position.timestampMS = oldest.timestamp
			position.messageID = oldest.id
		}
	}
	a.setHistoryPosition(thread.id, position)
	return position, nil
}

func (a *app) exhaustHistoryPosition(threadID int64) {
	a.historyStateMu.Lock()
	position := a.historyPositions[threadID]
	position.hasMore = false
	position.initialized = true
	if a.historyPositions == nil {
		a.historyPositions = make(map[int64]historyPosition)
	}
	a.historyPositions[threadID] = position
	a.historyStateMu.Unlock()
}

func (a *app) loadOlderHistory(ctx context.Context, threadID int64) (historyResponse, error) {
	if ctx == nil {
		return historyResponse{}, errors.New("load history with nil context")
	}
	lock := a.historyLock(threadID)
	lock.Lock()
	defer lock.Unlock()

	thread, ok := a.cache.thread(threadID)
	if !ok {
		return historyResponse{}, errors.New("unknown conversation id; use an id from the conversations response")
	}
	if position, ok := a.historyPosition(threadID); ok && position.initialized && !position.hasMore {
		return historyResponse{Status: "end"}, nil
	}
	if thread.encrypted {
		return a.loadOlderEncryptedHistory(ctx, thread)
	}
	return a.loadOlderRegularHistory(ctx, thread)
}

func (a *app) loadOlderEncryptedHistory(ctx context.Context, thread threadSnapshot) (historyResponse, error) {
	current, userID, ok := a.encryptedHistoryThread(thread)
	if !ok {
		return historyResponse{Status: "unavailable", Reason: "unsupported conversation type"}, nil
	}
	if userID <= 0 {
		return historyResponse{Status: "unavailable", Reason: "encrypted history account is unavailable"}, nil
	}

	a.mu.Lock()
	started := a.started
	client := a.client
	transport := a.encrypted
	a.mu.Unlock()
	encrypted, ok := transport.(*encryptedClient)
	if !started || !ok || encrypted == nil {
		return historyResponse{}, errors.New("encrypted transport is unavailable; history was not loaded")
	}

	loadDevice := a.historyDeviceLoader
	if loadDevice == nil {
		loadDevice = loadHistoryDevice
	}
	device, err := loadDevice(userID)
	if err != nil {
		return historyResponse{Status: "unavailable", Reason: "local history enrollment state could not be validated"}, nil
	}
	if device == nil {
		return historyResponse{Status: "pin_required"}, nil
	}
	if device.ID == "" && device.Enrollment != nil {
		return historyResponse{Status: "restore_pending"}, nil
	}
	if device.ID == "" {
		return historyResponse{Status: "unavailable", Reason: "history enrollment is incomplete"}, nil
	}

	position, err := a.initialHistoryPosition(current)
	if err != nil {
		return historyResponse{Status: "unavailable", Reason: err.Error()}, nil
	}
	var fetcher encryptedHistoryFetcher
	if a.historyFetcher != nil {
		fetcher = a.historyFetcher()
	} else if client != nil {
		fetcher = client.GetSecureHistoryClient()
	}
	if fetcher == nil {
		return historyResponse{Status: "unavailable", Reason: "encrypted history client is unavailable"}, nil
	}

	a.cache.markHistoryThread(current.id)
	encrypted.SetHistoryThread(current.id, true)
	for page := 0; page < maxEncryptedHistoryPagesPerCall; page++ {
		before := a.cache.messageIDSet(current.id)
		result, err := a.readHistoryPageInfo(
			ctx, current, fetcher, encrypted, device, position.timestampMS, saveHistoryDevice, false,
		)
		if err != nil {
			switch {
			case errors.Is(err, securehistory.ErrArchiveDeleted):
				return historyResponse{Status: "unavailable", Reason: "encrypted history backup is no longer available"}, nil
			case errors.Is(err, securehistory.ErrArchiveBackupMismatch):
				return historyResponse{Status: "unavailable", Reason: "encrypted history backup does not match this device"}, nil
			default:
				return historyResponse{}, errors.New(a.safeNetworkError(err, "could not load encrypted history; check the connection and retry"))
			}
		}
		if result.unavailableReason != "" {
			return historyResponse{Status: "unavailable", Reason: result.unavailableReason}, nil
		}
		added := a.cache.countNewMessages(current.id, before)
		advanced := result.before < position.timestampMS
		if result.hasMore && !advanced {
			a.exhaustHistoryPosition(current.id)
			return historyResponse{}, errors.New("encrypted history cursor did not move backwards; paging was stopped")
		}
		position = historyPosition{
			timestampMS: result.before,
			messageID:   position.messageID,
			hasMore:     result.hasMore,
			initialized: true,
		}
		a.setHistoryPosition(current.id, position)
		if !result.hasMore && result.archivedMessageCount == 0 {
			return historyResponse{Status: "end"}, nil
		}
		if added > 0 || !result.hasMore {
			return historyResponse{Status: "loaded", Added: added}, nil
		}
	}
	return historyResponse{Status: "loaded"}, nil
}

func (a *app) regularHistoryTimeout() time.Duration {
	if a.historyRowTimeout > 0 {
		return a.historyRowTimeout
	}
	return regularHistoryRowTimeout
}

func (a *app) saveRegularHistoryPosition(threadID int64, position historyPosition) historyPosition {
	if position.messageID == "" && position.hasMore {
		if oldest, ok := a.cache.oldestMessage(threadID); ok {
			position.timestampMS = oldest.timestamp
			position.messageID = oldest.id
			position.initialized = true
		}
	}
	a.setHistoryPosition(threadID, position)
	return position
}

func (a *app) beginRegularHistoryAttempt(threadID int64, before map[string]struct{}, position historyPosition) {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	if a.historyAttempts == nil {
		a.historyAttempts = make(map[int64]*regularHistoryAttempt)
	}
	attempt := a.historyAttempts[threadID]
	if attempt == nil {
		a.historyAttempts[threadID] = &regularHistoryAttempt{before: before, position: position}
	} else if len(attempt.pending) == 0 {
		attempt.before = before
		attempt.position = position
	}
}

func (a *app) popRegularHistoryNotification(threadID int64) (regularHistoryNotification, map[string]struct{}, historyPosition, bool) {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	attempt := a.historyAttempts[threadID]
	if attempt == nil || len(attempt.pending) == 0 {
		return regularHistoryNotification{}, nil, historyPosition{}, false
	}
	notification := attempt.pending[0]
	attempt.pending = attempt.pending[1:]
	return notification, attempt.before, attempt.position, true
}

func (a *app) completeRegularHistoryAttempt(threadID int64) {
	before := a.cache.messageIDSet(threadID)
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	attempt := a.historyAttempts[threadID]
	if attempt == nil {
		return
	}
	if len(attempt.pending) == 0 {
		delete(a.historyAttempts, threadID)
	} else {
		attempt.before = before
	}
}

func (a *app) cancelRegularHistoryAttempt(threadID int64) {
	a.historyStateMu.Lock()
	delete(a.historyAttempts, threadID)
	a.historyStateMu.Unlock()
}

func (a *app) loadOlderRegularHistory(ctx context.Context, thread threadSnapshot) (historyResponse, error) {
	a.mu.Lock()
	started := a.started
	client := a.lightspeed
	a.mu.Unlock()
	if !started || client == nil {
		return historyResponse{}, errors.New("native helper is not started; send a start request first")
	}
	position, err := a.initialHistoryPosition(thread)
	if err != nil {
		return historyResponse{Status: "unavailable", Reason: err.Error()}, nil
	}
	if notification, before, attemptPosition, ok := a.popRegularHistoryNotification(thread.id); ok {
		return a.applyRegularHistoryNotification(thread.id, attemptPosition, before, notification)
	}
	position = a.saveRegularHistoryPosition(thread.id, position)
	threadKey := thread.lightspeedID
	if threadKey <= 0 {
		threadKey = thread.id
	}
	syncGroup := int64(syncGroupFor(thread.threadType))
	createThread := position.messageID == ""
	var task socket.Task
	if createThread {
		task = &socket.CreateThreadTask{ThreadFBID: threadKey, SyncGroup: int(syncGroup)}
	} else {
		cursor := ""
		if cursorClient, ok := client.(interface{ GetCursor(int64) string }); ok {
			cursor = cursorClient.GetCursor(syncGroup)
		}
		task = &socket.FetchMessagesTask{
			ThreadKey:            threadKey,
			Direction:            0,
			ReferenceTimestampMs: position.timestampMS,
			ReferenceMessageId:   position.messageID,
			SyncGroup:            syncGroup,
			Cursor:               cursor,
		}
	}

	a.cache.markHistoryThread(thread.id)
	before := a.cache.messageIDSet(thread.id)
	a.beginRegularHistoryAttempt(thread.id, before, position)
	waiterID, waiter := a.registerHistoryWaiter(thread.id)
	defer func() {
		a.unregisterHistoryWaiter(thread.id, waiterID)
		a.retainRegularHistoryNotifications(thread.id, waiter)
	}()
	tbl, err := client.ExecuteTasks(ctx, task)
	if err != nil {
		return historyResponse{}, errors.New(a.safeNetworkError(err, "could not request older Messenger history; retry"))
	}
	if tbl != nil {
		a.cache.ingestHistoryPage(tbl, thread.id)
		client.PostHandlePublishResponse(tbl)
		a.notifyHistoryEvent(tbl)
	}

	timer := time.NewTimer(a.regularHistoryTimeout())
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return a.regularHistoryWaitTimeout(thread.id, position, before, waiter, createThread, ctx.Err())
		case <-timer.C:
			return a.regularHistoryWaitTimeout(thread.id, position, before, waiter, createThread, nil)
		case notification := <-waiter:
			return a.applyRegularHistoryNotification(thread.id, position, before, notification)
		}
	}
}

func (a *app) applyRegularHistoryNotification(threadID int64, position historyPosition, before map[string]struct{}, notification regularHistoryNotification) (historyResponse, error) {
	result, err := a.processRegularHistoryNotification(threadID, position, before, notification)
	if err != nil {
		a.cancelRegularHistoryAttempt(threadID)
	} else {
		a.completeRegularHistoryAttempt(threadID)
	}
	return result, err
}

func (a *app) regularHistoryWaitTimeout(threadID int64, position historyPosition, before map[string]struct{}, waiter chan regularHistoryNotification, createThread bool, ctxErr error) (historyResponse, error) {
	select {
	case notification := <-waiter:
		return a.applyRegularHistoryNotification(threadID, position, before, notification)
	default:
	}
	added := a.cache.countNewMessages(threadID, before)
	timedOut := ctxErr == nil || errors.Is(ctxErr, context.DeadlineExceeded)
	if createThread && timedOut && added > 0 {
		a.saveRegularHistoryPosition(threadID, position)
		return historyResponse{Status: "loaded", Added: added}, nil
	}
	if ctxErr != nil {
		return historyResponse{}, errors.New(a.safeNetworkError(ctxErr, "timed out waiting for Messenger history rows; retry"))
	}
	return historyResponse{}, errors.New("timed out waiting for Messenger history rows; retry")
}

func (a *app) processRegularHistoryNotification(threadID int64, position historyPosition, before map[string]struct{}, notification regularHistoryNotification) (historyResponse, error) {
	if notification.update != nil && notification.insert == nil {
		added := a.cache.countNewMessages(threadID, before)
		if added != 0 {
			return historyResponse{}, errors.New("Messenger history rows arrived without a paging range; retry")
		}
		next := position
		next.hasMore = false
		a.saveRegularHistoryPosition(threadID, next)
		return historyResponse{Status: "end"}, nil
	}
	if notification.insert == nil {
		return historyResponse{}, errors.New("Messenger history notification had no paging range")
	}
	rangeInfo := notification.insert
	added := a.cache.countNewMessages(threadID, before)
	hasMoreBefore := rangeInfo.HasMoreBefore
	if notification.update != nil {
		if added == 0 || notification.update.UnknownBool2 && !notification.update.UnknownBool3 {
			hasMoreBefore = false
		}
	}
	advanced := rangeInfo.MinTimestampMs < position.timestampMS ||
		(rangeInfo.MinTimestampMs == position.timestampMS && rangeInfo.MinMessageId != position.messageID)
	if hasMoreBefore && (!advanced || rangeInfo.MinMessageId == "") {
		a.exhaustHistoryPosition(threadID)
		return historyResponse{}, errors.New("Messenger history cursor did not move backwards; paging was stopped")
	}
	next := historyPosition{
		timestampMS: rangeInfo.MinTimestampMs,
		messageID:   rangeInfo.MinMessageId,
		hasMore:     hasMoreBefore,
		initialized: true,
	}
	a.saveRegularHistoryPosition(threadID, next)
	if !hasMoreBefore && !advanced && added == 0 {
		return historyResponse{Status: "end"}, nil
	}
	return historyResponse{Status: "loaded", Added: added}, nil
}

func (a *app) registerHistoryWaiter(threadID int64) (uint64, chan regularHistoryNotification) {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	a.historyWaiterSequence++
	id := a.historyWaiterSequence
	if a.historyWaiters == nil {
		a.historyWaiters = make(map[int64]map[uint64]chan regularHistoryNotification)
	}
	if a.historyWaiters[threadID] == nil {
		a.historyWaiters[threadID] = make(map[uint64]chan regularHistoryNotification)
	}
	ch := make(chan regularHistoryNotification, 16)
	a.historyWaiters[threadID][id] = ch
	return id, ch
}

func (a *app) unregisterHistoryWaiter(threadID int64, id uint64) {
	a.historyStateMu.Lock()
	delete(a.historyWaiters[threadID], id)
	if len(a.historyWaiters[threadID]) == 0 {
		delete(a.historyWaiters, threadID)
	}
	a.historyStateMu.Unlock()
}

func (a *app) retainRegularHistoryNotifications(threadID int64, waiter chan regularHistoryNotification) {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	attempt := a.historyAttempts[threadID]
	if attempt == nil {
		return
	}
	for len(attempt.pending) < 8 {
		select {
		case notification := <-waiter:
			attempt.pending = append(attempt.pending, notification)
		default:
			return
		}
	}
}

func (a *app) historyNotification(threadID int64, tbl *table.LSTable) (regularHistoryNotification, bool) {
	var notification regularHistoryNotification
	if tbl == nil {
		return notification, false
	}
	thread, _ := a.cache.thread(threadID)
	matches := func(candidate int64) bool {
		return candidate == threadID || (thread.lightspeedID > 0 && candidate == thread.lightspeedID)
	}
	for _, rangeInfo := range tbl.LSInsertNewMessageRange {
		if rangeInfo != nil && matches(rangeInfo.ThreadKey) {
			notification.insert = rangeInfo
		}
	}
	for _, rangeInfo := range tbl.LSUpdateExistingMessageRange {
		if rangeInfo != nil && matches(rangeInfo.ThreadKey) {
			notification.update = rangeInfo
		}
	}
	return notification, notification.insert != nil || notification.update != nil
}

func (a *app) notifyHistoryEvent(tbl *table.LSTable) {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	targets := make(map[int64]struct{}, len(a.historyWaiters)+len(a.historyAttempts))
	for threadID := range a.historyWaiters {
		targets[threadID] = struct{}{}
	}
	for threadID := range a.historyAttempts {
		targets[threadID] = struct{}{}
	}
	for threadID := range targets {
		notification, ok := a.historyNotification(threadID, tbl)
		if !ok {
			continue
		}
		delivered := false
		for _, waiter := range a.historyWaiters[threadID] {
			select {
			case waiter <- notification:
				delivered = true
			default:
			}
		}
		attempt := a.historyAttempts[threadID]
		if !delivered && attempt != nil && len(attempt.pending) < 8 {
			attempt.pending = append(attempt.pending, notification)
		}
	}
}

func historyTableHasThread(tbl *table.LSTable, thread threadSnapshot) bool {
	if tbl == nil {
		return false
	}
	matches := func(candidate int64) bool {
		return candidate == thread.id || thread.lightspeedID > 0 && candidate == thread.lightspeedID
	}
	for _, row := range tbl.LSUpsertMessage {
		if row != nil && matches(row.ThreadKey) {
			return true
		}
	}
	for _, row := range tbl.LSInsertMessage {
		if row != nil && matches(row.ThreadKey) {
			return true
		}
	}
	for _, row := range tbl.LSDeleteThenInsertMessage {
		if row != nil && matches(row.ThreadKey) {
			return true
		}
	}
	for _, row := range tbl.LSUpsertReaction {
		if row != nil && matches(row.ThreadKey) {
			return true
		}
	}
	for _, row := range tbl.LSDeleteReaction {
		if row != nil && matches(row.ThreadKey) {
			return true
		}
	}
	for _, row := range tbl.LSUpdateOrInsertThread {
		if row != nil && matches(row.ThreadKey) {
			return true
		}
	}
	for _, row := range tbl.LSDeleteThenInsertThread {
		if row != nil && matches(row.ThreadKey) {
			return true
		}
	}
	return false
}

func (a *app) historyEventTarget(tbl *table.LSTable) (int64, bool) {
	a.historyStateMu.Lock()
	defer a.historyStateMu.Unlock()
	targets := make(map[int64]struct{}, len(a.historyWaiters)+len(a.historyAttempts))
	for threadID := range a.historyWaiters {
		targets[threadID] = struct{}{}
	}
	for threadID := range a.historyAttempts {
		targets[threadID] = struct{}{}
	}
	for threadID := range targets {
		if _, ok := a.historyNotification(threadID, tbl); ok {
			return threadID, true
		}
		thread, _ := a.cache.thread(threadID)
		if historyTableHasThread(tbl, thread) {
			return threadID, true
		}
	}
	return 0, false
}
