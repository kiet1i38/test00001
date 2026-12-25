package main

import (
	"context"
	"errors"
	"runtime/debug"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/rs/zerolog"
	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/util/exhttp"
)

const (
	sendWaitTimeout = 10 * time.Second
	closeTimeout    = 3 * time.Second
)

var (
	errSendRejected    = errors.New("messenger rejected the send")
	errSendUnconfirmed = errors.New("messenger did not confirm the send")
)

type lightspeedAPI interface {
	ExecuteTasks(ctx context.Context, tasks ...socket.Task) (*table.LSTable, error)
	WaitUntilCanSendMessages(ctx context.Context, timeout time.Duration) error
	PostHandlePublishResponse(tbl *table.LSTable)
}

type encryptedTransport interface {
	Close()
}

type encryptedLegacyTextSender interface {
	Send(ctx context.Context, threadID int64, text string) error
}

type encryptedTextSender interface {
	SetGroup(threadID int64, group bool)
	SendText(ctx context.Context, threadID int64, text, summonToken string) (string, error)
}

type encryptedAttachmentChecker interface {
	HasAttachment(threadID int64, messageID string) bool
}

type app struct {
	ctx      context.Context
	cancel   context.CancelFunc
	cache    *messageCache
	viewOnce *viewOnceStore

	mu            sync.Mutex
	sessionCancel context.CancelFunc
	client        *messagix.Client
	lightspeed    lightspeedAPI
	encrypted     encryptedTransport
	started       bool
	encryptedErr  string
	connectionErr string
	historyOpened map[int64]bool
	closeOnce     sync.Once

	cookieRefresh       atomic.Pointer[cookieRefresher]
	cookieRefreshActive atomic.Bool

	historyStateMu        sync.Mutex
	historyLocks          map[int64]*sync.Mutex
	historyPositions      map[int64]historyPosition
	historyAttempts       map[int64]*regularHistoryAttempt
	historyWaiters        map[int64]map[uint64]chan regularHistoryNotification
	historyWaiterSequence uint64
	historyDeviceLoader   historyDeviceLoader
	historyFetcher        historyFetcherProvider
	historyRowTimeout     time.Duration
	catchupRunning        map[int64]bool
	catchupPageTimeout    time.Duration
	catchupDeviceSaver    encryptedHistoryDeviceSaver
	syncLastRun           map[int64]time.Time

	// aiRecovery holds the bounded, throttled newest-history recheck that
	// recovers a Meta AI reply the live socket never delivered.
	aiRecoveryMu       sync.Mutex
	aiRecovery         map[int64]*aiReplyRecoveryState
	aiRecoveryInterval time.Duration
	aiRecoveryTimeout  time.Duration

	// summonWG tracks the background Meta AI summons of encrypted prompts, so
	// shutdown can let them finish before the cache closes.
	summonWG sync.WaitGroup

	// notices holds the short, fixed texts the TUI has not read yet. They ride
	// on the next successful response instead of their own message.
	noticeMu sync.Mutex
	notices  []string

	restoreStateMu sync.Mutex
	restoreActive  *historyRestoreCall
	restorePrepare historyRestorePrepareFunc
}

func newApp() *app {
	ctx, cancel := context.WithCancel(context.Background())
	return &app{ctx: ctx, cancel: cancel, cache: newMessageCache(), viewOnce: newViewOnceStore()}
}

type encryptedOpenResult struct {
	client *encryptedClient
	err    error
}

func callOpenEncrypted(
	ctx context.Context,
	client *messagix.Client,
	userID int64,
	onMessage func(threadID, senderID int64, messageID, text string, timestampMS int64),
	onMessageWithMedia func(threadID, senderID int64, messageID, text string, timestampMS int64, media *mediaRef),
	handlers ...encryptedEventHandler,
) (result *encryptedClient, err error) {
	defer func() {
		if recover() != nil {
			result = nil
			err = errors.New("encrypted transport initialization panicked")
		}
	}()
	return openEncryptedWithMedia(ctx, client, userID, onMessage, onMessageWithMedia, handlers...)
}

func asEncryptedTransport(client *encryptedClient) encryptedTransport {
	if client == nil {
		return nil
	}
	return client
}

// claimHistoryOpen records a history load attempt for the thread and reports
// whether this is the first attempt for it in the current session. Attempts
// are tracked under the app lock and are never repeated automatically, even
// after a failure.
func (a *app) claimHistoryOpen(threadID int64) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.historyOpened == nil {
		a.historyOpened = make(map[int64]bool)
	}
	if a.historyOpened[threadID] {
		return false
	}
	a.historyOpened[threadID] = true
	return true
}

func (a *app) start(ctx context.Context) error {
	a.mu.Lock()
	if a.started {
		a.mu.Unlock()
		return nil
	}
	a.mu.Unlock()

	path, err := defaultCookiePath()
	if err != nil {
		return withErrorCode(err, networkErrorCodeAuth)
	}
	jar, err := loadCookies(path)
	if err != nil {
		return withErrorCode(err, networkErrorCodeAuth)
	}
	// Capture the on-disk baseline before messagix can refresh the jar.
	refresher := newCookieRefresher(path, jar, jar.GetUserID())
	a.cookieRefresh.Store(refresher)
	a.cookieRefreshActive.Store(false)
	startComplete := false
	defer func() {
		if !startComplete {
			a.cookieRefreshActive.Store(false)
			a.cookieRefresh.CompareAndSwap(refresher, nil)
		}
	}()
	logger := zerolog.Nop()
	client := messagix.NewClient(jar, logger, &messagix.Config{ClientSettings: exhttp.SensibleClientSettings})
	client.SetEventHandler(a.handleEvent(client))

	currentUser, initial, err := client.LoadMessagesPage(ctx)
	if err != nil {
		return a.newSafeNetworkError(err, "Messenger bootstrap failed; check the network and cookie validity, then retry start")
	}
	if initial == nil {
		return withErrorCode(errors.New("Messenger bootstrap returned no initial data; retry start with fresh cookies"), networkErrorCodeAuth)
	}
	userID := currentUser.GetFBID()
	if userID <= 0 {
		userID = jar.GetUserID()
	}
	refresher.setAccountID(userID)
	if userID <= 0 {
		client.Disconnect()
		return withErrorCode(errors.New("Messenger bootstrap did not identify the current user; run 'm-tui login'"), networkErrorCodeAuth)
	}

	a.getViewOnceStore().clear()
	a.cache.reset(userID)
	a.cache.openStore(userID)
	defer func() {
		if !startComplete {
			a.cache.closeStore()
		}
	}()
	a.cache.ingest(initial)
	sessionCtx, sessionCancel := context.WithCancel(a.ctx)
	openResult := make(chan encryptedOpenResult, 1)
	go func() {
		encrypted, err := callOpenEncrypted(sessionCtx, client, userID, a.putEncryptedMessage, a.putEncryptedMessageWithMedia, a.handleEncryptedEvent)
		openResult <- encryptedOpenResult{client: encrypted, err: err}
	}()
	var encrypted *encryptedClient
	var encryptedErr error
	select {
	case result := <-openResult:
		encrypted = result.client
		encryptedErr = result.err
	case <-ctx.Done():
		sessionCancel()
		client.Disconnect()
		go func() {
			result := <-openResult
			if result.client != nil {
				result.client.Close()
			}
		}()
		return a.newSafeNetworkError(ctx.Err(), "encrypted transport initialization timed out; retry start")
	}
	if encryptedErr != nil {
		encrypted = nil
	} else if encrypted == nil {
		encryptedErr = errors.New("encrypted transport returned no client")
	}
	if encrypted != nil {
		secureHistory := client.GetSecureHistoryClient()
		encrypted.resigner = secureHistoryResigner{client: secureHistory}
		encrypted.historyFetcher = secureHistory
		encrypted.historyDeviceLoader = a.historyDeviceLoader
		encrypted.userID = userID
		encrypted.cache = a.cache
		encrypted.onUndecryptable = func(threadID int64) {
			a.scheduleEncryptedHistorySync(threadID, 1500*time.Millisecond)
		}
		a.cache.restoreEncryptedAttachments(encrypted)
	}
	if err := ctx.Err(); err != nil {
		sessionCancel()
		if encrypted != nil {
			encrypted.Close()
		}
		client.Disconnect()
		return a.newSafeNetworkError(err, "Messenger initialization timed out; retry start")
	}
	if err := client.Connect(sessionCtx); err != nil {
		sessionCancel()
		if encrypted != nil {
			encrypted.Close()
		}
		client.Disconnect()
		return a.newSafeNetworkError(err, "could not open the Messenger Lightspeed socket; check the network and retry start")
	}

	encryptedErrorMessage := ""
	if encryptedErr != nil {
		encryptedErrorMessage = a.safeNetworkError(encryptedErr, "encrypted transport is unavailable; encrypted chats cannot be used until the helper is restarted")
	}
	a.mu.Lock()
	a.sessionCancel = sessionCancel
	a.client = client
	a.lightspeed = client
	a.encrypted = asEncryptedTransport(encrypted)
	a.started = true
	a.connectionErr = ""
	a.encryptedErr = encryptedErrorMessage
	a.historyOpened = make(map[int64]bool)
	a.mu.Unlock()
	if err := a.lookupRequestedGroup(ctx); err != nil {
		a.mu.Lock()
		a.sessionCancel = nil
		a.client = nil
		a.lightspeed = nil
		a.encrypted = nil
		a.started = false
		a.connectionErr = ""
		a.encryptedErr = ""
		a.mu.Unlock()
		sessionCancel()
		if encrypted != nil {
			encrypted.Close()
		}
		client.Disconnect()
		return err
	}
	a.historyStateMu.Lock()
	a.historyPositions = make(map[int64]historyPosition)
	a.historyAttempts = make(map[int64]*regularHistoryAttempt)
	a.historyStateMu.Unlock()
	a.cookieRefreshActive.Store(true)
	refresher.start(sessionCtx)
	go func() {
		a.backfill(sessionCtx, client)
		// Return temporary bootstrap/sync heap pages back to the OS.
		debug.FreeOSMemory()
	}()
	startComplete = true
	return nil
}

func (a *app) handleEvent(client lightspeedAPI) messagix.EventHandler {
	return func(ctx context.Context, event any) {
		switch event := event.(type) {
		case *table.LSTable:
			if event == nil {
				return
			}
			if threadID, ok := a.historyEventTarget(event); ok {
				a.cache.ingestHistoryPage(event, threadID)
			} else {
				a.cache.ingest(event)
			}
			client.PostHandlePublishResponse(event)
			a.notifyHistoryEvent(event)
			a.pruneViewOnceRefs()
		case *messagix.ConnectedEvent:
			a.mu.Lock()
			a.connectionErr = ""
			a.mu.Unlock()
		case *messagix.ReconnectedEvent:
			a.mu.Lock()
			a.connectionErr = ""
			a.mu.Unlock()
		case *messagix.PermanentErrorEvent:
			if event == nil {
				return
			}
			connectionErr := a.safeNetworkError(event.Err, "Messenger connection failed; restart the helper before sending")
			a.mu.Lock()
			a.connectionErr = connectionErr
			a.mu.Unlock()
		case *messagix.TransientDisconnectEvent:
			// The client reconnects automatically. Cached data remains readable.
		}
	}
}

func (a *app) putEncryptedMessage(threadID, senderID int64, messageID, text string, timestampMS int64) {
	a.putEncryptedMessageWithMedia(threadID, senderID, messageID, text, timestampMS, nil)
}

func (a *app) putEncryptedMessageWithMedia(threadID, senderID int64, messageID, text string, timestampMS int64, media *mediaRef) {
	a.cache.putEncryptedMessage(threadID, senderID, messageID, text, timestampMS, media)
}

func (a *app) handleEncryptedEvent(converted encryptedIncomingMessage, media *mediaRef) {
	if a == nil || a.cache == nil {
		return
	}
	converted = a.normalizeViewOnceIncoming(converted)
	defer a.pruneViewOnceRefs()
	switch converted.kind {
	case encryptedIncomingText:
		a.cache.putEncryptedMessageWithReply(
			converted.threadID,
			converted.senderID,
			converted.messageID,
			converted.text,
			converted.timestampMS,
			converted.replyTo,
			media,
		)
		if !converted.history {
			if _, ok := detectMetaAIPromptMention(converted.text); ok {
				a.scheduleEncryptedHistorySync(converted.threadID, 3500*time.Millisecond)
				a.scheduleEncryptedHistorySync(converted.threadID, 8500*time.Millisecond)
			}
		}
		key := viewOnceKey{threadID: converted.threadID, messageID: converted.messageID}
		if !converted.history {
			if converted.viewOnce != nil && converted.viewOnce.media != nil && !converted.fromMe {
				state := a.cache.viewOnceState(converted.threadID, converted.messageID)
				expected := viewOnceLabelPhoto
				if converted.viewOnce.video {
					expected = viewOnceLabelVideo
					if converted.viewOnce.replay {
						expected = viewOnceLabelReplayVideo
					}
				} else if converted.viewOnce.replay {
					expected = viewOnceLabelReplay
				}
				if state.exists && state.encrypted && !state.unsent && !state.fromMe &&
					state.senderID == converted.senderID && state.kind == expected {
					a.getViewOnceStore().putWithMedia(key, converted.senderID, converted.viewOnce.replay, converted.viewOnce.video, converted.viewOnce.media)
				}
			} else if converted.fromMe {
				a.getViewOnceStore().delete(key)
			} else if converted.viewOnce == nil {
				switch viewOnceLabelKindForText(converted.text) {
				case viewOnceLabelPhoto, viewOnceLabelReplay, viewOnceLabelVideo, viewOnceLabelReplayVideo:
					// A live label-only redelivery must not inherit an older
					// Raven ref for the same message ID.
					a.getViewOnceStore().delete(key)
				}
			}
		}
	case encryptedIncomingReaction:
		a.cache.applyEncryptedReaction(
			converted.threadID,
			converted.senderID,
			converted.actionTargetID,
			converted.actionEmoji,
			converted.actionTimestampMS,
		)
	case encryptedIncomingRevoke:
		if !a.cache.applyEncryptedRevoke(
			converted.threadID,
			converted.senderID,
			converted.actionTargetID,
			converted.actionTimestampMS,
		) {
			return
		}
		a.getViewOnceStore().delete(viewOnceKey{threadID: converted.threadID, messageID: converted.actionTargetID})
		a.mu.Lock()
		encrypted := a.encrypted
		a.mu.Unlock()
		if forgetter, ok := encrypted.(interface{ ForgetAttachment(int64, string) }); ok {
			forgetter.ForgetAttachment(converted.threadID, converted.actionTargetID)
		}
	case encryptedIncomingEdit:
		if a.cache.applyEncryptedEdit(
			converted.threadID,
			converted.senderID,
			converted.actionTargetID,
			converted.text,
			converted.actionTimestampMS,
		) {
			writeEncryptedDebugLog("edit", "edit applied")
		}
	case encryptedIncomingRavenNotif:
		a.handleViewOnceNotification(converted)
	}
}

func (a *app) conversations() ([]conversation, error) {
	items, _, _, err := a.conversationsIfChanged(0)
	return items, err
}

func (a *app) conversationsIfChanged(ifVersion uint64) ([]conversation, uint64, bool, error) {
	a.mu.Lock()
	started := a.started
	a.mu.Unlock()
	if !started {
		return nil, 0, false, errors.New("native helper is not started; send a start request first")
	}
	version := a.cache.version()
	if ifVersion != 0 && version == ifVersion {
		return nil, version, true, nil
	}
	items := a.cache.conversations()
	return items, a.cache.version(), false, nil
}

func (a *app) scheduleEncryptedHistorySync(threadID int64, delay time.Duration) {
	if a == nil || a.cache == nil || threadID <= 0 {
		return
	}
	ctx := a.ctx
	if ctx == nil || ctx.Err() != nil {
		return
	}
	go func() {
		if delay > 0 {
			timer := time.NewTimer(delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return
			case <-timer.C:
			}
		}
		thread, ok := a.cache.thread(threadID)
		if !ok || !thread.encrypted {
			return
		}
		a.mu.Lock()
		started := a.started
		opened := a.historyOpened[threadID]
		if a.syncLastRun == nil {
			a.syncLastRun = make(map[int64]time.Time)
		}
		if !started || !opened || time.Since(a.syncLastRun[threadID]) < 3*time.Second {
			a.mu.Unlock()
			return
		}
		a.syncLastRun[threadID] = time.Now()
		a.mu.Unlock()

		syncCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
		defer cancel()
		_ = a.readHistory(syncCtx, thread)
	}()
}

func (a *app) messages(ctx context.Context, threadID int64) ([]message, error) {
	items, _, _, err := a.messagesIfChangedWithRefresh(ctx, threadID, 0, false)
	return items, err
}

func (a *app) messagesIfChanged(ctx context.Context, threadID int64, ifVersion uint64) ([]message, uint64, bool, error) {
	return a.messagesIfChangedWithRefresh(ctx, threadID, ifVersion, false)
}

func (a *app) messagesIfChangedWithRefresh(ctx context.Context, threadID int64, ifVersion uint64, refresh bool) ([]message, uint64, bool, error) {
	if !refresh && ifVersion != 0 {
		thread, ok := a.cache.thread(threadID)
		if ok {
			a.mu.Lock()
			started := a.started
			opened := !thread.encrypted || a.historyOpened[threadID]
			a.mu.Unlock()
			if started && opened && a.cache.version() == ifVersion {
				if thread.encrypted {
					a.maybeRecoverAIReply(thread)
				}
				return nil, ifVersion, true, nil
			}
		}
	}
	items, err := a.messagesUndecoratedWithRefresh(ctx, threadID, refresh)
	if err != nil {
		return nil, 0, false, err
	}
	return a.decorateViewOnceMessages(threadID, items), a.cache.version(), false, nil
}

func (a *app) messagesUndecorated(ctx context.Context, threadID int64) ([]message, error) {
	return a.messagesUndecoratedWithRefresh(ctx, threadID, false)
}

func (a *app) messagesUndecoratedWithRefresh(ctx context.Context, threadID int64, refresh bool) ([]message, error) {
	thread, ok := a.cache.thread(threadID)
	if !ok {
		return nil, errors.New("unknown conversation id; use an id from the conversations response")
	}
	if thread.encrypted {
		a.mu.Lock()
		encryptedErr := a.encryptedErr
		encrypted := a.encrypted
		started := a.started
		a.mu.Unlock()
		if !started {
			return nil, errors.New("native helper is not started; send a start request first")
		}
		if encrypted == nil {
			if encryptedErr == "" {
				encryptedErr = "encrypted transport is unavailable; encrypted history cannot be loaded"
			}
			return nil, errors.New(encryptedErr)
		}
		if ec, ok := encrypted.(*encryptedClient); ok {
			if ec == nil {
				// A typed nil must not reach the transport methods.
				if encryptedErr == "" {
					encryptedErr = "encrypted transport is unavailable; encrypted history cannot be loaded"
				}
				return nil, errors.New(encryptedErr)
			}
			if a.claimHistoryOpen(threadID) || refresh {
				if err := a.readHistory(ctx, thread); err != nil && !a.cache.hasMessages(threadID) {
					return nil, errors.New(a.safeNetworkError(err, "could not load encrypted history; check the connection and retry"))
				}
				// The newest page was just read. Track an unanswered Meta AI
				// mention instead of reading it again, so a later poll can
				// recheck the archive once the answer exists.
				a.noteCachedAIMention(thread)
			} else {
				// This thread was opened earlier in the session. Retry a
				// background catch-up that failed or timed out without
				// re-running the newest-page read.
				a.maybeStartCatchup(thread)
				// Recover a Meta AI reply the live socket never delivered: the
				// answer is in the archive, so recheck its newest page.
				a.maybeRecoverAIReply(thread)
			}
		}
		checker, ok := encrypted.(encryptedAttachmentChecker)
		if !ok {
			return a.cache.messages(threadID), nil
		}
		return a.cache.messagesWithAttachmentChecker(threadID, func(messageID string) bool {
			return checker.HasAttachment(threadID, messageID)
		}), nil
	}

	a.mu.Lock()
	client := a.lightspeed
	started := a.started
	a.mu.Unlock()
	if !started || client == nil {
		return nil, errors.New("native helper is not started; send a start request first")
	}
	if a.claimHistoryOpen(threadID) {
		tbl, err := client.ExecuteTasks(ctx, &socket.CreateThreadTask{
			ThreadFBID: thread.lightspeedID,
			SyncGroup:  syncGroupFor(thread.threadType),
		})
		if err != nil {
			if !a.cache.hasMessages(threadID) {
				return nil, errors.New(a.safeNetworkError(err, "could not load Messenger history; check the connection and retry"))
			}
			return a.cache.messages(threadID), nil
		}
		if tbl != nil {
			a.cache.ingest(tbl)
			client.PostHandlePublishResponse(tbl)
		}
	}
	return a.cache.messages(threadID), nil
}

func syncGroupFor(threadType table.ThreadType) int {
	if threadType == table.COMMUNITY_GROUP {
		return 104
	}
	return 1
}

func regularSendTask(thread threadSnapshot, text string, otid int64) *socket.SendMessageTask {
	task := &socket.SendMessageTask{
		ThreadId:         thread.lightspeedID,
		Otid:             otid,
		Source:           table.MESSENGER_INBOX_IN_THREAD,
		InitiatingSource: table.FACEBOOK_INBOX,
		SendType:         table.TEXT,
		SyncGroup:        int64(syncGroupFor(thread.threadType)),
		Text:             text,
	}
	if thread.folder == "pending" {
		task.Source = table.MESSENGER_INBOX_PENDING_REQUESTS
	}
	if mention, ok := detectMetaAIPromptMention(text); ok {
		task.MentionData = metaAIPromptMentionData(mention)
	}
	return task
}

func (a *app) send(ctx context.Context, threadID int64, text string) error {
	thread, ok := a.cache.thread(threadID)
	if !ok {
		return errors.New("unknown recipient; use an id from the conversations response")
	}

	a.mu.Lock()
	started := a.started
	client := a.lightspeed
	encrypted := a.encrypted
	encryptedErr := a.encryptedErr
	connectionErr := a.connectionErr
	a.mu.Unlock()
	if !started {
		return errors.New("native helper is not started; send a start request first")
	}

	if thread.encrypted {
		if encrypted == nil {
			if encryptedErr == "" {
				encryptedErr = "encrypted transport is unavailable; the message was not sent"
			}
			return errors.New(encryptedErr)
		}
		if sender, ok := encrypted.(encryptedTextSender); ok {
			group, known := transferEncryptedGroup(thread)
			if !known || thread.id <= 0 {
				return errors.New("encrypted conversation type is unsupported; the message was not sent")
			}
			summonToken, err := a.metaAISummonTokenFor(text)
			if err != nil {
				return err
			}
			sender.SetGroup(thread.id, group)
			messageID, err := sender.SendText(ctx, thread.id, text, summonToken)
			if err != nil {
				return errors.New(a.safeNetworkError(err, "encrypted send failed and delivery is unconfirmed; check the conversation before retrying"))
			}
			if messageID == "" {
				return errors.New("encrypted send returned no confirmed message ID; delivery is unconfirmed, so check the conversation before retrying")
			}
			a.cache.addOutgoing(thread.id, messageID, "", text, a.cache.currentTimestamp(), false)
			a.summonMetaAI(thread, messageID, text, summonToken)
			return nil
		}
		legacy, ok := encrypted.(encryptedLegacyTextSender)
		if !ok {
			return errors.New("encrypted transport does not support text sending; the message was not sent")
		}
		if err := legacy.Send(ctx, thread.id, text); err != nil {
			return errors.New(a.safeNetworkError(err, "encrypted send failed and delivery is unconfirmed; check the conversation before retrying"))
		}
		otid := methods.GenerateEpochID()
		a.cache.addOutgoing(thread.id, "local-"+strconv.FormatInt(otid, 10), strconv.FormatInt(otid, 10), text, a.cache.currentTimestamp(), true)
		return nil
	}

	if client == nil {
		return errors.New("Messenger transport is unavailable; the message was not sent")
	}
	if connectionErr != "" {
		return errors.New(connectionErr)
	}
	if err := client.WaitUntilCanSendMessages(ctx, sendWaitTimeout); err != nil {
		return errors.New(a.safeNetworkError(err, "Messenger is not ready to send; delivery is unconfirmed, so check the conversation before retrying"))
	}
	otid := methods.GenerateEpochID()
	task := regularSendTask(thread, text, otid)
	tbl, err := client.ExecuteTasks(ctx, task)
	if err != nil {
		return errors.New(a.safeNetworkError(err, "Messenger send failed and delivery is unconfirmed; check the conversation before retrying"))
	}
	if tbl != nil {
		a.cache.ingest(tbl)
		client.PostHandlePublishResponse(tbl)
	}
	messageID, err := confirmedMessageID(tbl, otid)
	if errors.Is(err, errSendRejected) {
		return errors.New("Messenger rejected the message; it was not confirmed as sent")
	} else if err != nil {
		return errors.New("Messenger did not confirm the message ID; delivery is unconfirmed, so check the conversation before retrying")
	}
	timestamp := a.cache.currentTimestamp()
	if parsed, parseErr := methods.ParseMessageID(messageID); parseErr == nil {
		delta := timestamp - parsed
		if delta < 0 {
			delta = -delta
		}
		if delta <= time.Hour.Milliseconds() {
			timestamp = parsed
		}
	}
	a.cache.addOutgoing(thread.id, messageID, strconv.FormatInt(otid, 10), text, timestamp, false)
	return nil
}

func confirmedMessageID(tbl *table.LSTable, otid int64) (string, error) {
	if tbl == nil {
		return "", errSendUnconfirmed
	}
	offlineID := strconv.FormatInt(otid, 10)
	for _, replace := range tbl.LSReplaceOptimsiticMessage {
		if replace.OfflineThreadingId == offlineID && replace.MessageId != "" {
			return replace.MessageId, nil
		}
	}
	for _, failed := range tbl.LSMarkOptimisticMessageFailed {
		if failed.OTID == offlineID {
			return "", errSendRejected
		}
	}
	for _, failed := range tbl.LSHandleFailedTask {
		if failed.OTID == offlineID {
			return "", errSendUnconfirmed
		}
	}
	return "", errSendUnconfirmed
}

func (a *app) Close() {
	a.closeOnce.Do(func() {
		a.getViewOnceStore().clear()
		refresher := a.cookieRefresh.Load()
		refreshActive := a.cookieRefreshActive.Swap(false)
		a.cookieRefresh.Store(nil)
		a.mu.Lock()
		sessionCancel := a.sessionCancel
		client := a.client
		encrypted := a.encrypted
		a.sessionCancel = nil
		a.client = nil
		a.lightspeed = nil
		a.encrypted = nil
		a.started = false
		a.mu.Unlock()
		if refresher != nil {
			refresher.stop()
			if refreshActive {
				_ = refresher.Flush()
			}
		}
		if sessionCancel != nil {
			sessionCancel()
		}
		a.cancel()
		// The cancel aborts a summon still in flight; waiting lets it return
		// before the cache store closes under it.
		a.waitForSummons(closeTimeout)

		done := make(chan struct{})
		go func() {
			var wg sync.WaitGroup
			if encrypted != nil {
				wg.Add(1)
				go func() {
					defer wg.Done()
					encrypted.Close()
				}()
			}
			if client != nil {
				wg.Add(1)
				go func() {
					defer wg.Done()
					client.Disconnect()
				}()
			}
			wg.Wait()
			close(done)
		}()
		select {
		case <-done:
			a.cache.closeStore()
		case <-time.After(closeTimeout):
			go func() {
				<-done
				a.cache.closeStore()
			}()
		}
	})
}
