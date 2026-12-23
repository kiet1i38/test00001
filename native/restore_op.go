package main

import (
	"context"
	"errors"

	"go.mau.fi/mautrix-meta/pkg/messagix/graphql"
	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory/opaque"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/util/keys"
)

const historyRecoveryLocked = "no attempts remaining"

func init() {
	for _, name := range []string{
		"useMWEncryptedBackupsFetchBackupIdsV2Query",
		"VestaServerGraphQLLoginProviderInitQuery",
		"VestaServerGraphQLLoginProviderBeginLoginMutation",
		"VestaServerGraphQLLoginProviderFinishLoginMutation",
		"EBAddDeviceGraphQLEBFetchVirtualDeviceInfoQuery",
		"EBAddDeviceMutation",
	} {
		doc := graphql.GraphQLDocs[name]
		doc.NoRetry = true
		graphql.GraphQLDocs[name] = doc
	}
}

var errHistoryAlreadyDone = errors.New("this account already has a confirmed history enrollment; refusing to replace it")

type historyVirtualDevice interface {
	DeriveEpochs() (map[string]securehistory.Epoch, error)
	PrepareDevice(backupID, registrationID string, armadillo *keys.KeyPair, epochs map[string]securehistory.Epoch) (*securehistory.Enrollment, error)
}

type historyEnrollmentClient interface {
	GetBackup(ctx context.Context) (*securehistory.Backup, error)
	RecoverPIN(ctx context.Context, backup *securehistory.Backup, pin string) (*securehistory.Recovery, error)
	GetVirtualDevice(ctx context.Context, backup *securehistory.Backup, userID int64, code []byte) (historyVirtualDevice, error)
	AddDevice(ctx context.Context, enrollment *securehistory.Enrollment) (*securehistory.Device, error)
	HistoryRegistrationID() string
}

type secureHistoryEnrollmentClient struct {
	client *securehistory.Client
}

func (c secureHistoryEnrollmentClient) GetBackup(ctx context.Context) (*securehistory.Backup, error) {
	return c.client.GetBackup(ctx)
}

func (c secureHistoryEnrollmentClient) RecoverPIN(ctx context.Context, backup *securehistory.Backup, pin string) (*securehistory.Recovery, error) {
	return c.client.RecoverPIN(ctx, backup, pin)
}

func (c secureHistoryEnrollmentClient) GetVirtualDevice(ctx context.Context, backup *securehistory.Backup, userID int64, code []byte) (historyVirtualDevice, error) {
	return c.client.GetVirtualDevice(ctx, backup, userID, code)
}

func (c secureHistoryEnrollmentClient) AddDevice(ctx context.Context, enrollment *securehistory.Enrollment) (*securehistory.Device, error) {
	return c.client.AddDevice(ctx, enrollment)
}

func (c secureHistoryEnrollmentClient) HistoryRegistrationID() string {
	if c.client == nil {
		return ""
	}
	return c.client.RegistrationID
}

type historyRestorePreparation struct {
	ctx      context.Context
	history  historyEnrollmentClient
	backup   *securehistory.Backup
	waClient *whatsmeow.Client
	userID   int64
	existing *securehistory.Device
	done     func()
}

type historyRestorePrepareFunc func(ctx context.Context) (*historyRestorePreparation, error)

type historyRestoreCall struct {
	done   chan struct{}
	result restoreResponse
}

func (a *app) prepareHistoryRestore(ctx context.Context) (*historyRestorePreparation, error) {
	a.mu.Lock()
	started := a.started
	client := a.client
	transport := a.encrypted
	a.mu.Unlock()
	encrypted, ok := transport.(*encryptedClient)
	if !started || client == nil || !ok || encrypted == nil {
		return nil, errors.New("encrypted Messenger client is not active; restore was not attempted")
	}

	opCtx, waClient, done, err := encrypted.beginOperation(ctx)
	if err != nil {
		return nil, errors.New("encrypted Messenger client is not active; restore was not attempted")
	}
	fail := func(err error) (*historyRestorePreparation, error) {
		done()
		return nil, err
	}
	if err := encryptedConnectionReady(waClient); err != nil {
		return fail(errors.New("encrypted Messenger client is not connected and authenticated; restore was not attempted"))
	}
	if waClient.Store == nil || waClient.Store.IdentityKey == nil ||
		waClient.Store.IdentityKey.Priv == nil || waClient.Store.IdentityKey.Pub == nil {
		return fail(errors.New("encrypted Messenger device identity is unavailable; restore was not attempted"))
	}

	a.cache.mu.RLock()
	userID := a.cache.selfID
	a.cache.mu.RUnlock()
	if userID <= 0 || validateEncryptedDevice(waClient.Store, userID) != nil {
		return fail(errors.New("encrypted Messenger device does not match the signed-in account; restore was not attempted"))
	}
	history := client.GetSecureHistoryClient()
	if history == nil || history.RegistrationID == "" {
		return fail(errors.New("Messenger history enrollment is not available for this session; restore was not attempted"))
	}
	existing, err := loadHistoryDevice(userID)
	if err != nil {
		return fail(errors.New("local history enrollment state could not be validated; restore was not attempted"))
	}
	return &historyRestorePreparation{
		ctx: opCtx, history: secureHistoryEnrollmentClient{client: history}, waClient: waClient,
		userID: userID, existing: existing, done: done,
	}, nil
}

func restorePreparedHistoryEnrollment(prep *historyRestorePreparation, pin *string) error {
	if prep == nil || prep.history == nil {
		return errors.New("Messenger history enrollment is not available for this session; restore was not attempted")
	}
	if prep.existing != nil && prep.existing.ID != "" {
		return errHistoryAlreadyDone
	}
	pending := prep.existing != nil && prep.existing.Enrollment != nil
	if !pending && (pin == nil || !validHistoryPIN(*pin)) {
		return errInvalidHistoryPIN
	}
	backup, err := prep.history.GetBackup(prep.ctx)
	if err != nil || backup == nil || backup.ID == "" {
		return errors.New("no usable Messenger encrypted history backup was found; restore was not attempted")
	}
	prep.backup = backup
	if pending {
		return finishHistoryEnrollment(prep.ctx, prep.history, backup, prep.waClient, prep.userID, &securehistory.Enrollment{
			Device: prep.existing,
			Info:   prep.existing.Enrollment,
		}, false)
	}
	return restoreNewHistoryEnrollment(prep.ctx, prep.history, backup, prep.waClient, prep.userID, *pin)
}

func (a *app) restoreHistory(ctx context.Context, pin *string) restoreResponse {
	a.restoreStateMu.Lock()
	if active := a.restoreActive; active != nil {
		a.restoreStateMu.Unlock()
		select {
		case <-active.done:
			return active.result
		case <-ctx.Done():
			return restoreResponse{Status: "unavailable", Reason: "history restore request was canceled"}
		}
	}
	active := &historyRestoreCall{done: make(chan struct{})}
	a.restoreActive = active
	a.restoreStateMu.Unlock()

	active.result = a.executeHistoryRestore(ctx, pin)
	a.restoreStateMu.Lock()
	a.restoreActive = nil
	close(active.done)
	a.restoreStateMu.Unlock()
	return active.result
}

func (a *app) executeHistoryRestore(ctx context.Context, pin *string) restoreResponse {
	if pin != nil && !validHistoryPIN(*pin) {
		return restoreResponse{Status: "invalid_pin"}
	}
	a.cache.mu.RLock()
	userID := a.cache.selfID
	a.cache.mu.RUnlock()
	if userID <= 0 {
		return restoreResponse{Status: "unavailable", Reason: "encrypted history account is unavailable"}
	}
	existing, err := loadHistoryDevice(userID)
	if err != nil {
		return restoreResponse{Status: "unavailable", Reason: "local history enrollment state could not be validated"}
	}
	if existing != nil && existing.ID != "" {
		return restoreResponse{Status: "already_done"}
	}
	pending := existing != nil && existing.Enrollment != nil
	if pending {
		pin = nil
	} else if pin == nil {
		return restoreResponse{Status: "invalid_pin"}
	}

	prepare := a.restorePrepare
	if prepare == nil {
		prepare = a.prepareHistoryRestore
	}
	prep, err := prepare(ctx)
	if err != nil {
		return restoreResponse{Status: "unavailable", Reason: "Messenger history enrollment is unavailable for this session"}
	}
	if prep == nil {
		return restoreResponse{Status: "unavailable", Reason: "Messenger history enrollment is unavailable for this session"}
	}
	if prep.done != nil {
		defer prep.done()
	}
	if prep.existing != nil && prep.existing.ID != "" {
		return restoreResponse{Status: "already_done"}
	}
	if prep.existing != nil && prep.existing.Enrollment != nil {
		pin = nil
	} else if pin == nil {
		return restoreResponse{Status: "invalid_pin"}
	}
	if err := restorePreparedHistoryEnrollment(prep, pin); err != nil {
		return classifyHistoryRestoreError(err)
	}
	return restoreResponse{Status: "done"}
}

func classifyHistoryRestoreError(err error) restoreResponse {
	if errors.Is(err, errInvalidHistoryPIN) {
		return restoreResponse{Status: "invalid_pin"}
	}
	if errors.Is(err, errHistoryAlreadyDone) {
		return restoreResponse{Status: "already_done"}
	}
	var recoveryErr *securehistory.RecoveryError
	if errors.As(err, &recoveryErr) {
		attempts := recoveryErr.AttemptsRemaining
		if attempts != nil && *attempts == 0 || recoveryErr.Code == historyRecoveryLocked {
			return restoreResponse{Status: "locked", AttemptsRemaining: attempts}
		}
		if recoveryErr.Code == opaque.ErrInvalidPIN.Error() {
			return restoreResponse{Status: "wrong_pin", AttemptsRemaining: attempts}
		}
		return restoreResponse{
			Status:            "unavailable",
			AttemptsRemaining: attempts,
			Reason:            "Messenger history enrollment could not be completed",
		}
	}
	return restoreResponse{
		Status: "unavailable",
		Reason: "Messenger history enrollment could not be completed",
	}
}
