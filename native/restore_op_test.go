package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"strings"
	"sync"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/graphql"
	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/util/keys"
	waLog "go.mau.fi/whatsmeow/util/log"
)

type restoreFakeVirtual struct {
	enrollment *securehistory.Enrollment
}

func (f *restoreFakeVirtual) DeriveEpochs() (map[string]securehistory.Epoch, error) {
	return map[string]securehistory.Epoch{}, nil
}

func (f *restoreFakeVirtual) PrepareDevice(
	_, _ string,
	_ *keys.KeyPair,
	_ map[string]securehistory.Epoch,
) (*securehistory.Enrollment, error) {
	return f.enrollment, nil
}

type restoreFakeHistory struct {
	mu             sync.Mutex
	recoveryErr    error
	recoverCalls   int
	backupCalls    int
	virtualCalls   int
	addCalls       int
	pins           []string
	enrollment     *securehistory.Enrollment
	recoverStarted chan struct{}
	recoverRelease chan struct{}
	startOnce      sync.Once
}

func (f *restoreFakeHistory) GetBackup(context.Context) (*securehistory.Backup, error) {
	f.mu.Lock()
	f.backupCalls++
	f.mu.Unlock()
	return &securehistory.Backup{ID: "backup-id"}, nil
}

func (f *restoreFakeHistory) RecoverPIN(_ context.Context, _ *securehistory.Backup, pin string) (*securehistory.Recovery, error) {
	f.mu.Lock()
	f.recoverCalls++
	f.pins = append(f.pins, pin)
	f.mu.Unlock()
	if f.recoverStarted != nil {
		f.startOnce.Do(func() { close(f.recoverStarted) })
	}
	if f.recoverRelease != nil {
		<-f.recoverRelease
	}
	if f.recoveryErr != nil {
		return nil, f.recoveryErr
	}
	return &securehistory.Recovery{Code: []byte("recovery-code")}, nil
}

func (f *restoreFakeHistory) GetVirtualDevice(context.Context, *securehistory.Backup, int64, []byte) (historyVirtualDevice, error) {
	f.mu.Lock()
	f.virtualCalls++
	f.mu.Unlock()
	return &restoreFakeVirtual{enrollment: f.enrollment}, nil
}

func (f *restoreFakeHistory) AddDevice(_ context.Context, enrollment *securehistory.Enrollment) (*securehistory.Device, error) {
	f.mu.Lock()
	f.addCalls++
	f.mu.Unlock()
	device := *enrollment.Device
	device.ID = "confirmed-device"
	device.Enrollment = nil
	return &device, nil
}

func (f *restoreFakeHistory) HistoryRegistrationID() string { return "registration-id" }

func (f *restoreFakeHistory) counts() (int, int, int, int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.recoverCalls, f.backupCalls, f.virtualCalls, f.addCalls
}

func newRestoreOpApp(t *testing.T, userID int64) *app {
	t.Helper()
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache.setSelfID(userID)
	a.started = true
	return a
}

func restoreOpPreparation(t *testing.T, ctx context.Context, userID int64, history *restoreFakeHistory, existing *securehistory.Device) *historyRestorePreparation {
	t.Helper()
	identity := keys.NewKeyPair()
	waClient := whatsmeow.NewClient(&store.Device{
		ID:          &waTypes.JID{User: fmt.Sprintf("%d", userID), Server: waTypes.MessengerServer, Device: 1},
		IdentityKey: identity,
	}, waLog.Noop)
	if history.enrollment == nil && existing == nil {
		pending := historyTestDevice("")
		pending.Enrollment = &securehistory.DeviceInfo{
			BackupID:             pending.BackupID,
			DeviceRegistrationID: history.HistoryRegistrationID(),
			ArmadilloPublicKey:   identity.Pub[:],
			TraceID:              "trace",
		}
		history.enrollment = &securehistory.Enrollment{Device: pending, Info: pending.Enrollment}
	}
	return &historyRestorePreparation{
		ctx: ctx, history: history, waClient: waClient, userID: userID, existing: existing,
		done: func() {},
	}
}

func restoreOpPIN(value string) *string { return &value }

func TestRestoreQueriesDisableHTTPRetries(t *testing.T) {
	for _, name := range []string{
		"useMWEncryptedBackupsFetchBackupIdsV2Query",
		"VestaServerGraphQLLoginProviderInitQuery",
		"VestaServerGraphQLLoginProviderBeginLoginMutation",
		"VestaServerGraphQLLoginProviderFinishLoginMutation",
		"EBAddDeviceGraphQLEBFetchVirtualDeviceInfoQuery",
		"EBAddDeviceMutation",
	} {
		if !graphql.GraphQLDocs[name].NoRetry {
			t.Errorf("%s allows automatic retries", name)
		}
	}
}

func TestRestoreOpSuccessAndPINNotRetained(t *testing.T) {
	const userID = int64(12345)
	a := newRestoreOpApp(t, userID)
	history := &restoreFakeHistory{}
	prepareCalls := 0
	a.restorePrepare = func(ctx context.Context) (*historyRestorePreparation, error) {
		prepareCalls++
		return restoreOpPreparation(t, ctx, userID, history, nil), nil
	}
	pin := restoreOpPIN("123456")
	resp := a.handleRequest(context.Background(), request{Op: "restore", PIN: pin})
	if resp.Error != "" || resp.Restore == nil || resp.Restore.Status != "done" {
		t.Fatalf("restore response = %#v", resp)
	}
	if *pin != "" {
		t.Fatal("request PIN was not cleared")
	}
	if prepareCalls != 1 {
		t.Fatalf("prepare calls = %d, want 1", prepareCalls)
	}
	recoverCalls, _, virtualCalls, addCalls := history.counts()
	if recoverCalls != 1 || virtualCalls != 1 || addCalls != 1 {
		t.Fatalf("restore calls: recover=%d virtual=%d add=%d", recoverCalls, virtualCalls, addCalls)
	}
	encoded, err := json.Marshal(resp)
	if err != nil || bytes.Contains(encoded, []byte("123456")) {
		t.Fatalf("PIN appeared in response: %s, %v", encoded, err)
	}
	if device, err := loadHistoryDevice(userID); err != nil || device == nil || device.ID != "confirmed-device" {
		t.Fatalf("confirmed state = %#v, %v", device, err)
	}
}

func TestRestoreOpRecoveryErrorStatuses(t *testing.T) {
	attempts := 2
	zero := 0
	for _, test := range []struct {
		name         string
		err          error
		wantStatus   string
		wantAttempts *int
	}{
		{name: "wrong PIN", err: &securehistory.RecoveryError{Code: "incorrect recovery PIN", AttemptsRemaining: &attempts}, wantStatus: "wrong_pin", wantAttempts: &attempts},
		{name: "wrong PIN exhausts attempts", err: &securehistory.RecoveryError{Code: "incorrect recovery PIN", AttemptsRemaining: &zero}, wantStatus: "locked", wantAttempts: &zero},
		{name: "locked", err: &securehistory.RecoveryError{Code: "no attempts remaining", AttemptsRemaining: &zero}, wantStatus: "locked", wantAttempts: &zero},
		{name: "locked unknown code", err: &securehistory.RecoveryError{Code: "future server code", AttemptsRemaining: &zero}, wantStatus: "locked", wantAttempts: &zero},
		{name: "unrelated recovery failure", err: &securehistory.RecoveryError{Code: "server failure", AttemptsRemaining: &attempts}, wantStatus: "unavailable", wantAttempts: &attempts},
		{name: "unrelated error containing PIN", err: errors.New("failed for 123456"), wantStatus: "unavailable"},
	} {
		t.Run(test.name, func(t *testing.T) {
			const userID = int64(12345)
			a := newRestoreOpApp(t, userID)
			history := &restoreFakeHistory{recoveryErr: test.err}
			a.restorePrepare = func(ctx context.Context) (*historyRestorePreparation, error) {
				return restoreOpPreparation(t, ctx, userID, history, nil), nil
			}
			resp := a.handleRequest(context.Background(), request{Op: "restore", PIN: restoreOpPIN("123456")})
			if resp.Error != "" || resp.Restore == nil || resp.Restore.Status != test.wantStatus {
				t.Fatalf("response = %#v, want %s", resp, test.wantStatus)
			}
			if test.wantAttempts == nil {
				if resp.Restore.AttemptsRemaining != nil {
					t.Fatalf("unexpected attempts: %d", *resp.Restore.AttemptsRemaining)
				}
			} else if resp.Restore.AttemptsRemaining == nil || *resp.Restore.AttemptsRemaining != *test.wantAttempts {
				t.Fatalf("attempts = %v, want %d", resp.Restore.AttemptsRemaining, *test.wantAttempts)
			}
			encoded, _ := json.Marshal(resp)
			if bytes.Contains(encoded, []byte("123456")) {
				t.Fatalf("PIN appeared in response: %s", encoded)
			}
		})
	}
}

func TestClassifyHistoryRestoreErrorDoesNotExposeServerCode(t *testing.T) {
	attempts := 3
	resp := classifyHistoryRestoreError(&securehistory.RecoveryError{Code: "raw-server-code", AttemptsRemaining: &attempts})
	encoded, err := json.Marshal(resp)
	if err != nil {
		t.Fatal(err)
	}
	if resp.Status != "unavailable" || resp.AttemptsRemaining == nil || *resp.AttemptsRemaining != attempts {
		t.Fatalf("unavailable recovery response = %#v", resp)
	}
	if bytes.Contains(encoded, []byte("raw-server-code")) {
		t.Fatalf("raw server code leaked: %s", encoded)
	}
	zero := 0
	resp = classifyHistoryRestoreError(&securehistory.RecoveryError{Code: "raw-server-code", AttemptsRemaining: &zero})
	if resp.Status != "locked" || resp.AttemptsRemaining == nil || *resp.AttemptsRemaining != 0 {
		t.Fatalf("zero-attempt unknown-code response = %#v", resp)
	}
}

func TestRestoreOpInvalidPINMakesZeroCalls(t *testing.T) {
	a := newRestoreOpApp(t, 12345)
	history := &restoreFakeHistory{}
	prepareCalls := 0
	a.restorePrepare = func(ctx context.Context) (*historyRestorePreparation, error) {
		prepareCalls++
		return restoreOpPreparation(t, ctx, 12345, history, nil), nil
	}
	for _, pin := range []string{"12345", "1234567", "12345a", ""} {
		resp := a.handleRequest(context.Background(), request{Op: "restore", PIN: restoreOpPIN(pin)})
		if resp.Restore == nil || resp.Restore.Status != "invalid_pin" {
			t.Fatalf("PIN length %d response = %#v", len(pin), resp)
		}
	}
	resp := a.handleRequest(context.Background(), request{Op: "restore"})
	if resp.Restore == nil || resp.Restore.Status != "invalid_pin" {
		t.Fatalf("missing PIN response = %#v", resp)
	}
	if prepareCalls != 0 {
		t.Fatalf("prepare calls = %d, want 0", prepareCalls)
	}
	if recoverCalls, backupCalls, virtualCalls, addCalls := history.counts(); recoverCalls+backupCalls+virtualCalls+addCalls != 0 {
		t.Fatalf("invalid PIN reached fake client: %d %d %d %d", recoverCalls, backupCalls, virtualCalls, addCalls)
	}
}

func TestRestoreOpPendingResumeNeedsNoPIN(t *testing.T) {
	const userID = int64(12345)
	a := newRestoreOpApp(t, userID)
	history := &restoreFakeHistory{}
	prep := restoreOpPreparation(t, context.Background(), userID, history, nil)
	pending := prep.history.(*restoreFakeHistory).enrollment.Device
	if err := saveHistoryDevice(userID, pending); err != nil {
		t.Fatal(err)
	}
	a.restorePrepare = func(ctx context.Context) (*historyRestorePreparation, error) {
		prep.ctx = ctx
		prep.existing = pending
		return prep, nil
	}
	resp := a.handleRequest(context.Background(), request{Op: "restore"})
	if resp.Error != "" || resp.Restore == nil || resp.Restore.Status != "done" {
		t.Fatalf("pending resume response = %#v", resp)
	}
	recoverCalls, _, virtualCalls, addCalls := history.counts()
	if recoverCalls != 0 || virtualCalls != 0 || addCalls != 1 {
		t.Fatalf("pending resume calls: recover=%d virtual=%d add=%d", recoverCalls, virtualCalls, addCalls)
	}
}

func TestRestoreOpAlreadyDoneMakesNoPrepareCall(t *testing.T) {
	const userID = int64(12345)
	a := newRestoreOpApp(t, userID)
	if err := saveHistoryDevice(userID, historyTestDevice("confirmed-device")); err != nil {
		t.Fatal(err)
	}
	a.restorePrepare = func(context.Context) (*historyRestorePreparation, error) {
		t.Fatal("prepare called for confirmed enrollment")
		return nil, nil
	}
	resp := a.handleRequest(context.Background(), request{Op: "restore", PIN: restoreOpPIN("123456")})
	if resp.Restore == nil || resp.Restore.Status != "already_done" {
		t.Fatalf("response = %#v", resp)
	}
}

func TestRestoreOpConcurrentDuplicateSubmitsPINOnce(t *testing.T) {
	const userID = int64(12345)
	a := newRestoreOpApp(t, userID)
	history := &restoreFakeHistory{
		recoverStarted: make(chan struct{}),
		recoverRelease: make(chan struct{}),
	}
	a.restorePrepare = func(ctx context.Context) (*historyRestorePreparation, error) {
		return restoreOpPreparation(t, ctx, userID, history, nil), nil
	}
	results := make(chan restoreResponse, 2)
	go func() { results <- a.restoreHistory(context.Background(), restoreOpPIN("123456")) }()
	<-history.recoverStarted
	secondStarted := make(chan struct{})
	go func() {
		close(secondStarted)
		results <- a.restoreHistory(context.Background(), restoreOpPIN("123456"))
	}()
	<-secondStarted
	time.Sleep(50 * time.Millisecond)
	close(history.recoverRelease)
	for i := 0; i < 2; i++ {
		if result := <-results; result.Status != "done" {
			t.Fatalf("concurrent result = %#v", result)
		}
	}
	if recoverCalls, _, _, addCalls := history.counts(); recoverCalls != 1 || addCalls != 1 {
		t.Fatalf("concurrent duplicate calls: recover=%d add=%d", recoverCalls, addCalls)
	}
}

func TestRestoreOpMalformedJSONAndLogsDoNotContainPIN(t *testing.T) {
	a := newRestoreOpApp(t, 12345)
	var logs bytes.Buffer
	previousWriter := log.Writer()
	log.SetOutput(&logs)
	defer log.SetOutput(previousWriter)
	input := "{\"op\":\"restore\",\"pin\":\"123456\",\n" +
		"{\"op\":\"restore\",\"pin\":123456}\n"
	var output bytes.Buffer
	if err := serve(context.Background(), a, strings.NewReader(input), &output); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(output.String(), "123456") || strings.Contains(logs.String(), "123456") {
		t.Fatalf("PIN leaked: output=%q logs=%q", output.String(), logs.String())
	}
	lines := strings.Split(strings.TrimSpace(output.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("responses = %q", output.String())
	}
	for _, line := range lines {
		var resp response
		if err := json.Unmarshal([]byte(line), &resp); err != nil || resp.Error != "invalid JSON request" {
			t.Fatalf("malformed response = %q, %v", line, err)
		}
	}
}

func TestRestoreOpMainStillRejectsUnknownArgsWithoutPIN(t *testing.T) {
	var stderr bytes.Buffer
	if code := runMain([]string{"--pin", "123456"}, &stderr); code != 2 {
		t.Fatalf("exit code = %d", code)
	}
	if strings.Contains(stderr.String(), "123456") || stderr.String() != "usage: m-tui-protocol [--restore]\n" {
		t.Fatalf("stderr = %q", stderr.String())
	}
}

func TestRestoreOpUnavailablePreparationHasSafeReason(t *testing.T) {
	a := newRestoreOpApp(t, 12345)
	a.restorePrepare = func(context.Context) (*historyRestorePreparation, error) {
		return nil, errors.New("sensitive 123456")
	}
	resp := a.handleRequest(context.Background(), request{Op: "restore", PIN: restoreOpPIN("123456")})
	encoded, _ := json.Marshal(resp)
	if resp.Restore == nil || resp.Restore.Status != "unavailable" || resp.Restore.Reason == "" || bytes.Contains(encoded, []byte("123456")) {
		t.Fatalf("response = %s", encoded)
	}
}
