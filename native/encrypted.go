package main

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"time"

	_ "github.com/mattn/go-sqlite3"
	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/methods"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/store/sqlstore"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
)

const (
	maxEncryptedAttachments         = 128
	maxHistoryEncryptedAttachments  = 5000
	encryptedConnectTimeout         = 15 * time.Second
	encryptedConnectionPollInterval = 25 * time.Millisecond
)

type encryptedAttachmentKey struct {
	threadID  int64
	messageID string
}

type encryptedClient struct {
	client             *whatsmeow.Client
	deviceStore        *sqlstore.Container
	onMessage          func(threadID, senderID int64, messageID, text string, timestampMS int64)
	onMessageWithMedia func(threadID, senderID int64, messageID, text string, timestampMS int64, media *mediaRef)
	onEvent            encryptedEventHandler
	onUndecryptable    func(threadID int64)
	suppressDebugLog   bool
	cancel             context.CancelFunc
	runCtx             context.Context

	// Re-sign dependencies for expired encrypted attachment paths.
	resigner            attachmentResigner
	historyDeviceLoader historyDeviceLoader
	historyFetcher      encryptedHistoryFetcher
	userID              int64
	cache               *messageCache
	downloadMedia       func(ctx context.Context, ref *mediaRef, client *whatsmeow.Client) ([]byte, error)
	recoverMediaRef     func(ctx context.Context, threadID int64, messageID string) (*mediaRef, error)

	lifecycleMu sync.RWMutex
	closed      bool
	operations  sync.WaitGroup
	closeOnce   sync.Once

	threadsMu       sync.RWMutex
	threads         map[int64]waTypes.JID
	groupSettings   map[int64]bool
	threadConflicts map[int64]struct{}

	attachmentsMu   sync.RWMutex
	attachments     map[encryptedAttachmentKey]*mediaRef
	attachmentOrder []encryptedAttachmentKey
	historyThreads  map[int64]bool
}

func openEncrypted(
	ctx context.Context,
	client *messagix.Client,
	userID int64,
	onMessage func(threadID, senderID int64, messageID, text string, timestampMS int64),
) (*encryptedClient, error) {
	return openEncryptedWithMedia(ctx, client, userID, onMessage, nil)
}

func openEncryptedWithMedia(
	ctx context.Context,
	client *messagix.Client,
	userID int64,
	onMessage func(threadID, senderID int64, messageID, text string, timestampMS int64),
	onMessageWithMedia func(threadID, senderID int64, messageID, text string, timestampMS int64, media *mediaRef),
	handlers ...encryptedEventHandler,
) (result *encryptedClient, retErr error) {
	if ctx == nil {
		return nil, errors.New("open encrypted client with nil context")
	}
	if client == nil {
		return nil, errors.New("open encrypted client with nil messagix client")
	}
	if userID <= 0 {
		return nil, errors.New("invalid encrypted account ID")
	}
	if len(handlers) > 1 {
		return nil, errors.New("open encrypted client with multiple event callbacks")
	}
	var onEvent encryptedEventHandler
	if len(handlers) == 1 {
		onEvent = handlers[0]
	}
	if onMessage == nil && onMessageWithMedia == nil && onEvent == nil {
		return nil, errors.New("open encrypted client with nil message callback")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	deviceStore, err := openEncryptedDeviceStore(ctx, userID)
	if err != nil {
		return nil, err
	}
	defer func() {
		if retErr != nil {
			_ = deviceStore.Close()
		}
	}()

	device, isNew, err := loadEncryptedDevice(ctx, deviceStore, client, userID)
	if err != nil {
		return nil, err
	}
	client.SetDevice(device)
	if isNew {
		if err = client.RegisterE2EE(ctx, userID); err != nil {
			return nil, fmt.Errorf("register encrypted device: %w", err)
		}
		if err = validateEncryptedDevice(device, userID); err != nil {
			return nil, err
		}
		if err = device.Save(ctx); err != nil {
			return nil, fmt.Errorf("save encrypted device: %w", err)
		}
	}

	waClient, err := client.PrepareE2EEClient()
	if err != nil {
		return nil, fmt.Errorf("prepare encrypted client: %w", err)
	}
	if waClient.Store == nil {
		return nil, errors.New("prepared encrypted client has no device session")
	}
	if err = validateEncryptedDevice(waClient.Store, userID); err != nil {
		return nil, fmt.Errorf("invalid prepared encrypted session: %w", err)
	}
	runCtx, cancel := context.WithCancel(context.WithoutCancel(ctx))
	defer func() {
		if retErr != nil {
			cancel()
			waClient.Disconnect()
		}
	}()

	result = &encryptedClient{
		client:             waClient,
		deviceStore:        deviceStore,
		onMessage:          onMessage,
		onMessageWithMedia: onMessageWithMedia,
		onEvent:            onEvent,
		cancel:             cancel,
		runCtx:             runCtx,
		threads:            make(map[int64]waTypes.JID),
		groupSettings:      make(map[int64]bool),
		threadConflicts:    make(map[int64]struct{}),
		attachments:        make(map[encryptedAttachmentKey]*mediaRef),
		historyThreads:     make(map[int64]bool),
	}
	waClient.AddEventHandler(result.handleEvent)
	stopBootstrapCancel := context.AfterFunc(ctx, cancel)
	err = waClient.ConnectContext(runCtx)
	if err == nil {
		err = waitEncryptedConnection(ctx, waClient)
	}
	if !stopBootstrapCancel() && err == nil {
		err = ctx.Err()
	}
	if err != nil {
		return nil, fmt.Errorf("connect encrypted client: %w", err)
	}
	return result, nil
}

func waitEncryptedConnection(ctx context.Context, client *whatsmeow.Client) error {
	if ctx == nil {
		return errors.New("wait for encrypted connection with nil context")
	}
	if client == nil {
		return errors.New("wait for encrypted connection with nil client")
	}
	timer := time.NewTimer(encryptedConnectTimeout)
	defer timer.Stop()
	ticker := time.NewTicker(encryptedConnectionPollInterval)
	defer ticker.Stop()
	for {
		if client.IsConnected() && client.IsLoggedIn() {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-timer.C:
			return errors.New("encrypted client did not connect and authenticate before the timeout")
		case <-ticker.C:
		}
	}
}

func encryptedConnectionReady(client *whatsmeow.Client) error {
	if client == nil {
		return errors.New("encrypted client is not initialized")
	}
	if !client.IsConnected() {
		return errors.New("encrypted client is not connected")
	}
	if !client.IsLoggedIn() {
		return errors.New("encrypted client session is not authenticated")
	}
	return nil
}

func openEncryptedDeviceStore(ctx context.Context, userID int64) (*sqlstore.Container, error) {
	configDir, err := configHome()
	if err != nil {
		return nil, fmt.Errorf("find user config directory: %w", err)
	}
	accountDir := filepath.Join(configDir, "m-tui", "encrypted", strconv.FormatInt(userID, 10))
	if err = os.MkdirAll(accountDir, 0o700); err != nil {
		return nil, fmt.Errorf("create encrypted store directory: %w", err)
	}
	info, err := os.Lstat(accountDir)
	if err != nil {
		return nil, fmt.Errorf("inspect encrypted store directory: %w", err)
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return nil, errors.New("encrypted store path is not a real directory")
	}
	if err = restrictPath(accountDir, 0o700); err != nil {
		return nil, fmt.Errorf("secure encrypted store directory: %w", err)
	}

	dbPath := filepath.Join(accountDir, "whatsmeow.db")
	if info, err = os.Lstat(dbPath); err == nil {
		if !info.Mode().IsRegular() {
			return nil, errors.New("encrypted store path is not a regular file")
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("inspect encrypted store file: %w", err)
	}

	container, err := sqlstore.New(ctx, "sqlite3", encryptedSQLiteDSN(dbPath), waLog.Noop)
	if err != nil {
		return nil, fmt.Errorf("open encrypted device store: %w", err)
	}
	if err = restrictPath(dbPath, 0o600); err != nil {
		_ = container.Close()
		return nil, fmt.Errorf("secure encrypted store file: %w", err)
	}
	return container, nil
}

func encryptedSQLiteDSN(dbPath string) string {
	path := filepath.ToSlash(dbPath)
	// A drive letter must be a path component, not the URI authority.
	if len(filepath.VolumeName(dbPath)) == 2 && filepath.IsAbs(dbPath) {
		path = "/" + path
	}
	dsn := &url.URL{Scheme: "file", Path: path}
	query := dsn.Query()
	query.Set("_foreign_keys", "on")
	query.Set("_busy_timeout", "5000")
	query.Set("_journal_mode", "WAL")
	dsn.RawQuery = query.Encode()
	return dsn.String()
}

func loadEncryptedDevice(
	ctx context.Context,
	deviceStore *sqlstore.Container,
	client *messagix.Client,
	userID int64,
) (*store.Device, bool, error) {
	devices, err := deviceStore.GetAllDevices(ctx)
	if err != nil {
		return nil, false, fmt.Errorf("load encrypted devices: %w", err)
	}
	if len(devices) == 0 {
		device := deviceStore.NewDevice()
		device.FacebookUUID = client.MessengerLite.GetSuggestedDeviceID()
		return device, true, nil
	}
	if len(devices) != 1 {
		return nil, false, errors.New("encrypted account store contains multiple devices")
	}
	if err = validateEncryptedDevice(devices[0], userID); err != nil {
		return nil, false, err
	}
	return devices[0], false, nil
}

func validateEncryptedDevice(device *store.Device, userID int64) error {
	if device == nil || device.ID == nil {
		return errors.New("encrypted device has no JID")
	}
	if device.ID.User != strconv.FormatInt(userID, 10) || device.ID.Server != waTypes.MessengerServer || device.ID.Device == 0 {
		return errors.New("persisted encrypted device does not match account")
	}
	return nil
}

func (ec *encryptedClient) beginOperation(ctx context.Context) (context.Context, *whatsmeow.Client, func(), error) {
	if ec == nil {
		return nil, nil, nil, errors.New("operation on nil encrypted client")
	}
	if ctx == nil {
		return nil, nil, nil, errors.New("encrypted operation with nil context")
	}
	ec.lifecycleMu.Lock()
	if ec.closed || ec.client == nil {
		ec.lifecycleMu.Unlock()
		return nil, nil, nil, errors.New("encrypted client is closed")
	}
	if ec.runCtx == nil {
		ec.lifecycleMu.Unlock()
		return nil, nil, nil, errors.New("encrypted client has no lifecycle context")
	}
	ec.operations.Add(1)
	client := ec.client
	runCtx := ec.runCtx
	ec.lifecycleMu.Unlock()

	opCtx, cancel := context.WithCancel(ctx)
	stopCancel := context.AfterFunc(runCtx, cancel)
	done := func() {
		stopCancel()
		cancel()
		ec.operations.Done()
	}
	return opCtx, client, done, nil
}

func (ec *encryptedClient) beginEvent() (func(), error) {
	if ec == nil {
		return nil, errors.New("event on nil encrypted client")
	}
	ec.lifecycleMu.Lock()
	if ec.closed {
		ec.lifecycleMu.Unlock()
		return nil, errors.New("encrypted client is closed")
	}
	ec.operations.Add(1)
	ec.lifecycleMu.Unlock()
	return ec.operations.Done, nil
}

func (ec *encryptedClient) isClosed() bool {
	if ec == nil {
		return true
	}
	ec.lifecycleMu.RLock()
	closed := ec.closed
	ec.lifecycleMu.RUnlock()
	return closed
}

func (ec *encryptedClient) Send(ctx context.Context, threadID int64, text string) error {
	_, err := ec.SendText(ctx, threadID, text, "")
	return err
}

// SendText sends one encrypted text message and returns its confirmed ID. The
// summon token is the app layer's token for a Meta AI prompt and empty
// otherwise; it only annotates the message, the text is sent as typed.
func (ec *encryptedClient) SendText(ctx context.Context, threadID int64, text, summonToken string) (string, error) {
	if ec == nil {
		return "", errors.New("send on nil encrypted client")
	}
	if ctx == nil {
		return "", errors.New("send encrypted message with nil context")
	}
	if text == "" {
		return "", errors.New("send empty encrypted message")
	}
	threadJID, err := ec.threadJID(threadID)
	if err != nil {
		return "", err
	}
	opCtx, client, done, err := ec.beginOperation(ctx)
	if err != nil {
		return "", err
	}
	defer done()
	if err = encryptedConnectionReady(client); err != nil {
		return "", err
	}
	messageID := makeEncryptedMessageID(methods.GenerateEpochID())
	resp, err := client.SendFBMessage(
		opCtx,
		threadJID,
		newEncryptedTextMessage(text, summonToken),
		&waMsgApplication.MessageApplication_Metadata{},
		whatsmeow.SendRequestExtra{ID: messageID},
	)
	if err != nil {
		return "", fmt.Errorf("send encrypted message: %w", err)
	}
	if resp.ID == "" {
		return "", errors.New("send encrypted message returned an empty message ID")
	}
	return string(resp.ID), nil
}

func (ec *encryptedClient) SendAttachment(ctx context.Context, threadID int64, path string, image bool) (string, error) {
	receipt, err := ec.sendAttachmentWithMedia(ctx, threadID, path, image)
	return receipt.messageID, err
}

func (ec *encryptedClient) sendAttachmentWithMedia(ctx context.Context, threadID int64, path string, image bool) (encryptedMediaSendReceipt, error) {
	if ec == nil {
		return encryptedMediaSendReceipt{}, errors.New("send attachment on nil encrypted client")
	}
	if ctx == nil {
		return encryptedMediaSendReceipt{}, errors.New("send encrypted attachment with nil context")
	}
	if path == "" {
		return encryptedMediaSendReceipt{}, errors.New("send encrypted attachment with empty path")
	}
	threadJID, err := ec.threadJID(threadID)
	if err != nil {
		return encryptedMediaSendReceipt{}, err
	}
	opCtx, client, done, err := ec.beginOperation(ctx)
	if err != nil {
		return encryptedMediaSendReceipt{}, err
	}
	defer done()
	if err = encryptedConnectionReady(client); err != nil {
		return encryptedMediaSendReceipt{}, err
	}
	receipt, err := sendEncryptedMediaWithRef(opCtx, client, threadJID, path, image)
	if err != nil {
		return encryptedMediaSendReceipt{}, fmt.Errorf("send encrypted attachment: %w", err)
	}
	if receipt.messageID == "" {
		return encryptedMediaSendReceipt{}, errors.New("send encrypted attachment returned an empty message ID")
	}
	return receipt, nil
}

func (ec *encryptedClient) HasAttachment(threadID int64, messageID string) bool {
	if ec == nil || threadID <= 0 || messageID == "" {
		return false
	}
	ec.attachmentsMu.RLock()
	_, ok := ec.attachments[encryptedAttachmentKey{threadID: threadID, messageID: messageID}]
	ec.attachmentsMu.RUnlock()
	return ok
}

func (ec *encryptedClient) ForgetAttachment(threadID int64, messageID string) {
	if ec == nil || threadID <= 0 || messageID == "" {
		return
	}
	key := encryptedAttachmentKey{threadID: threadID, messageID: messageID}
	ec.attachmentsMu.Lock()
	defer ec.attachmentsMu.Unlock()
	delete(ec.attachments, key)
	for i := 0; i < len(ec.attachmentOrder); i++ {
		if ec.attachmentOrder[i] == key {
			ec.attachmentOrder = append(ec.attachmentOrder[:i], ec.attachmentOrder[i+1:]...)
			i--
		}
	}
}

func (ec *encryptedClient) DownloadAttachment(ctx context.Context, threadID int64, messageID string) ([]byte, error) {
	if ec == nil {
		return nil, errors.New("download attachment on nil encrypted client")
	}
	if ctx == nil {
		return nil, errors.New("download encrypted attachment with nil context")
	}
	if threadID <= 0 || messageID == "" {
		return nil, errors.New("invalid encrypted attachment reference")
	}
	ec.attachmentsMu.RLock()
	ref := ec.attachments[encryptedAttachmentKey{threadID: threadID, messageID: messageID}]
	ec.attachmentsMu.RUnlock()
	if ref == nil {
		return nil, errors.New("unknown encrypted attachment")
	}
	opCtx, client, done, err := ec.beginOperation(ctx)
	if err != nil {
		return nil, err
	}
	defer done()
	if err = encryptedConnectionReady(client); err != nil {
		return nil, err
	}
	data, err := ec.downloadWithResign(opCtx, client, threadID, messageID, ref)
	if err != nil {
		return nil, fmt.Errorf("download encrypted attachment: %w", err)
	}
	return data, nil
}

func (ec *encryptedClient) SetGroup(threadID int64, group bool) {
	if ec == nil {
		return
	}
	desired, err := encryptedDirectJID(threadID)
	if err != nil {
		return
	}
	if group {
		desired.Server = waTypes.GroupServer
	}
	ec.threadsMu.Lock()
	defer ec.threadsMu.Unlock()
	ec.initializeThreadMapsLocked()
	ec.groupSettings[threadID] = group
	ec.reconcileEncryptedThreadLocked(threadID, desired)
}

func (ec *encryptedClient) threadJID(threadID int64) (waTypes.JID, error) {
	if threadID <= 0 {
		return waTypes.JID{}, errors.New("invalid encrypted thread ID")
	}
	ec.threadsMu.RLock()
	_, conflict := ec.threadConflicts[threadID]
	learned, ok := ec.threads[threadID]
	group, configured := ec.groupSettings[threadID]
	ec.threadsMu.RUnlock()
	if conflict {
		return waTypes.JID{}, fmt.Errorf("encrypted thread %d has conflicting direct and group JIDs", threadID)
	}
	if ok {
		return normalizeEncryptedSendJID(learned)
	}
	if configured {
		jid, err := encryptedDirectJID(threadID)
		if err == nil && group {
			jid.Server = waTypes.GroupServer
		}
		return jid, err
	}
	return encryptedDirectJID(threadID)
}

func encryptedSameThreadKind(a, b waTypes.JID) bool {
	return a.User == b.User && (a.Server == waTypes.GroupServer) == (b.Server == waTypes.GroupServer)
}

func (ec *encryptedClient) initializeThreadMapsLocked() {
	if ec.threads == nil {
		ec.threads = make(map[int64]waTypes.JID)
	}
	if ec.groupSettings == nil {
		ec.groupSettings = make(map[int64]bool)
	}
	if ec.threadConflicts == nil {
		ec.threadConflicts = make(map[int64]struct{})
	}
}

func (ec *encryptedClient) reconcileEncryptedThreadLocked(threadID int64, desired waTypes.JID) {
	if existing, ok := ec.threads[threadID]; ok {
		if !encryptedSameThreadKind(existing, desired) {
			ec.threadConflicts[threadID] = struct{}{}
		}
		return
	}
	ec.threads[threadID] = desired
}

func (ec *encryptedClient) handleEvent(rawEvent any) {
	if undecryptable, ok := rawEvent.(*events.UndecryptableMessage); ok && undecryptable != nil && ec != nil {
		if !ec.suppressDebugLog {
			writeUndecryptableDebugLog(undecryptable)
			if ec.onUndecryptable != nil {
				chatJID := undecryptable.Info.Chat
				if !undecryptable.Info.MsgMetaInfo.TargetChat.IsEmpty() {
					chatJID = undecryptable.Info.MsgMetaInfo.TargetChat
				}
				if threadID, err := encryptedNumericID(chatJID.User, "thread"); err == nil {
					ec.onUndecryptable(threadID)
				}
			}
		}
		return
	}
	evt, ok := rawEvent.(*events.FBMessage)
	if !ok || evt == nil || ec == nil {
		return
	}
	converted, media, err := ec.acceptEvent(evt)
	if err != nil {
		if !ec.suppressDebugLog {
			debugEncryptedConversionDrop(encryptedIncomingEventKind(evt))
		}
		return
	}
	if ec.isClosed() {
		if !ec.suppressDebugLog && converted.kind != encryptedIncomingText {
			writeEncryptedDebugLog(encryptedIncomingEventKind(evt), encryptedIncomingEventKind(evt)+" dropped: event not accepted")
		}
		return
	}
	if ec.onEvent != nil {
		ec.onEvent(converted, media)
		return
	}
	if converted.kind != encryptedIncomingText || (ec.onMessage == nil && ec.onMessageWithMedia == nil) {
		if !ec.suppressDebugLog && converted.kind != encryptedIncomingText {
			writeEncryptedDebugLog(encryptedIncomingEventKind(evt), encryptedIncomingEventKind(evt)+" dropped: no event handler")
		}
		return
	}
	if ec.onMessageWithMedia != nil {
		ec.onMessageWithMedia(
			converted.threadID,
			converted.senderID,
			converted.messageID,
			converted.text,
			converted.timestampMS,
			media,
		)
		return
	}
	ec.onMessage(
		converted.threadID,
		converted.senderID,
		converted.messageID,
		converted.text,
		converted.timestampMS,
	)
}

func (ec *encryptedClient) acceptEvent(evt *events.FBMessage) (encryptedIncomingMessage, *mediaRef, error) {
	done, err := ec.beginEvent()
	if err != nil {
		return encryptedIncomingMessage{}, nil, err
	}
	defer done()
	source := "live"
	if ec.suppressDebugLog {
		source = "history"
	}
	converted, media, err := convertEncryptedIncomingMessageWithSource(evt, source)
	if err != nil {
		return encryptedIncomingMessage{}, nil, err
	}
	ec.rememberEncryptedThread(encryptedEffectiveChatJID(evt, converted.senderID))
	if media != nil {
		ec.storeEncryptedAttachment(converted.threadID, converted.messageID, media)
	}
	return converted, media, nil
}

func (ec *encryptedClient) rememberEncryptedThread(chat waTypes.JID) {
	threadID, err := encryptedNumericID(chat.User, "thread")
	if err != nil {
		return
	}
	normalized, err := normalizeEncryptedSendJID(chat)
	if err != nil {
		return
	}
	ec.threadsMu.Lock()
	ec.initializeThreadMapsLocked()
	ec.reconcileEncryptedThreadLocked(threadID, normalized)
	ec.threadsMu.Unlock()
}

func (ec *encryptedClient) SetHistoryThread(threadID int64, enabled bool) {
	if ec == nil || threadID <= 0 {
		return
	}
	ec.attachmentsMu.Lock()
	if ec.historyThreads == nil {
		ec.historyThreads = make(map[int64]bool)
	}
	if enabled {
		ec.historyThreads[threadID] = true
	} else {
		delete(ec.historyThreads, threadID)
	}
	ec.boundEncryptedAttachmentsLocked()
	ec.attachmentsMu.Unlock()
}

func (ec *encryptedClient) boundEncryptedAttachmentsLocked() {
	for len(ec.attachmentOrder) > 0 {
		normalCount := 0
		historyCounts := make(map[int64]int)
		for key := range ec.attachments {
			if ec.historyThreads[key.threadID] {
				historyCounts[key.threadID]++
			} else {
				normalCount++
			}
		}
		evictNormal := normalCount > maxEncryptedAttachments
		var evictThread int64
		for threadID, count := range historyCounts {
			if count > maxHistoryEncryptedAttachments {
				evictThread = threadID
				break
			}
		}
		if !evictNormal && evictThread == 0 {
			return
		}
		evicted := false
		for i, key := range ec.attachmentOrder {
			eligible := evictNormal && !ec.historyThreads[key.threadID] || evictThread != 0 && key.threadID == evictThread
			if !eligible {
				continue
			}
			ec.attachmentOrder = append(ec.attachmentOrder[:i], ec.attachmentOrder[i+1:]...)
			delete(ec.attachments, key)
			evicted = true
			break
		}
		if !evicted {
			return
		}
	}
}

func (ec *encryptedClient) storeEncryptedAttachment(threadID int64, messageID string, ref *mediaRef) {
	if ec == nil || threadID <= 0 || messageID == "" || ref == nil {
		return
	}
	key := encryptedAttachmentKey{threadID: threadID, messageID: messageID}
	ec.attachmentsMu.Lock()
	defer ec.attachmentsMu.Unlock()
	if ec.attachments == nil {
		ec.attachments = make(map[encryptedAttachmentKey]*mediaRef)
	}
	cloned := *ref
	cloned.width, cloned.height = validatedAttachmentDimensions(cloned.width, cloned.height)
	if previous, exists := ec.attachments[key]; exists {
		cloned.width, cloned.height = mergeAttachmentDimensions(
			previous.width, previous.height, cloned.width, cloned.height,
		)
		if cloned.advertisedSize == 0 {
			cloned.advertisedSize = previous.advertisedSize
		}
	} else {
		ec.attachmentOrder = append(ec.attachmentOrder, key)
	}
	ec.attachments[key] = &cloned
	ec.boundEncryptedAttachmentsLocked()
}

func (ec *encryptedClient) Close() {
	if ec == nil {
		return
	}
	ec.closeOnce.Do(func() {
		ec.lifecycleMu.Lock()
		ec.closed = true
		cancel := ec.cancel
		client := ec.client
		deviceStore := ec.deviceStore
		ec.lifecycleMu.Unlock()

		if cancel != nil {
			cancel()
		}
		if client != nil {
			client.Disconnect()
		}
		ec.operations.Wait()
		if deviceStore != nil {
			_ = deviceStore.Close()
		}
		ec.attachmentsMu.Lock()
		ec.attachments = nil
		ec.attachmentOrder = nil
		ec.historyThreads = nil
		ec.attachmentsMu.Unlock()
	})
}
