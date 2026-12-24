package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/util/keys"
	waLog "go.mau.fi/whatsmeow/util/log"
)

func TestHistoryPINValidation(t *testing.T) {
	tests := []struct {
		pin  string
		want bool
	}{
		{pin: "000000", want: true},
		{pin: "123456", want: true},
		{pin: "", want: false},
		{pin: "12345", want: false},
		{pin: "1234567", want: false},
		{pin: "12345a", want: false},
		{pin: " 123456", want: false},
		{pin: "123456\n", want: false},
		{pin: "１２３４５６", want: false},
	}
	for i, test := range tests {
		if got := validHistoryPIN(test.pin); got != test.want {
			t.Errorf("validHistoryPIN case %d = %v, want %v", i, got, test.want)
		}
	}
}

func TestHistoryDeviceValidation(t *testing.T) {
	validConfirmed := historyTestDevice("device-id")
	validPending := historyTestDevice("")
	validPending.Enrollment = &securehistory.DeviceInfo{BackupID: validPending.BackupID, TraceID: "trace"}
	tests := []struct {
		name   string
		device *securehistory.Device
		wantOK bool
	}{
		{name: "nil", device: nil, wantOK: false},
		{name: "missing backup", device: &securehistory.Device{ID: "device-id"}, wantOK: false},
		{name: "neither pending nor confirmed", device: &securehistory.Device{BackupID: "backup-id"}, wantOK: false},
		{name: "mismatched enrollment backup", device: &securehistory.Device{
			BackupID: "backup-id", Enrollment: &securehistory.DeviceInfo{BackupID: "other-backup"},
		}, wantOK: false},
		{name: "confirmed", device: validConfirmed, wantOK: true},
		{name: "pending", device: validPending, wantOK: true},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			err := validateHistoryDevice(test.device)
			if (err == nil) != test.wantOK {
				t.Fatalf("validateHistoryDevice() error = %v, wantOK %v", err, test.wantOK)
			}
		})
	}
}

func TestHistoryDevicePersistenceAndReplacementGuard(t *testing.T) {
	configDir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", configDir)
	const userID int64 = 12345

	if device, err := loadHistoryDevice(userID); err != nil || device != nil {
		t.Fatalf("absent load = %#v, %v; want nil, nil", device, err)
	}
	device := historyTestDevice("device-id")
	if err := saveHistoryDevice(userID, device); err != nil {
		t.Fatalf("saveHistoryDevice() error: %v", err)
	}
	loaded, err := loadHistoryDevice(userID)
	if err != nil {
		t.Fatalf("loadHistoryDevice() error: %v", err)
	}
	if !reflect.DeepEqual(loaded, device) {
		t.Fatalf("round trip = %#v, want %#v", loaded, device)
	}

	path := filepath.Join(configDir, "m-tui", "encrypted", "12345", historyDeviceFilename)
	info, err := os.Lstat(path)
	if err != nil {
		t.Fatalf("stat saved state: %v", err)
	}
	if !isPrivate(path, info, historyDeviceFileMode) {
		t.Fatalf("state mode = %04o, want %04o", info.Mode().Perm(), historyDeviceFileMode)
	}
	dirInfo, err := os.Lstat(filepath.Dir(path))
	if err != nil {
		t.Fatalf("stat account directory: %v", err)
	}
	if !isPrivate(filepath.Dir(path), dirInfo, historyAccountDirMode) {
		t.Fatalf("account directory mode = %04o, want %04o", dirInfo.Mode().Perm(), historyAccountDirMode)
	}
	entries, err := os.ReadDir(filepath.Dir(path))
	if err != nil {
		t.Fatalf("read account directory: %v", err)
	}
	if len(entries) != 1 || entries[0].Name() != historyDeviceFilename {
		t.Fatalf("temporary files remain after atomic save: %#v", entries)
	}

	updated := *loaded
	updated.Epochs = map[string]securehistory.Epoch{
		"new-epoch": {ID: "new-epoch", AnonID: []byte("2"), RootKey: []byte{9}},
	}
	if err := saveHistoryDevice(userID, &updated); err != nil {
		t.Fatalf("same-device update error: %v", err)
	}
	if err := saveHistoryDevice(userID, historyTestDevice("different-device")); err == nil {
		t.Fatal("different confirmed enrollment replaced the existing enrollment")
	}
	after, err := loadHistoryDevice(userID)
	if err != nil {
		t.Fatalf("load after rejected replacement: %v", err)
	}
	if after.ID != device.ID || !reflect.DeepEqual(after.Epochs, updated.Epochs) {
		t.Fatalf("rejected replacement changed state: %#v", after)
	}
	changedIdentity := *after
	changedIdentity.StoragePrivateKey = []byte{99}
	if err := saveHistoryDevice(userID, &changedIdentity); err == nil {
		t.Fatal("same-ID replacement changed the enrolled device identity")
	}
}

func TestHistoryDevicePendingTransitionAndRemovalGuard(t *testing.T) {
	configDir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", configDir)
	const userID int64 = 67890

	pending := historyTestDevice("")
	pending.Enrollment = &securehistory.DeviceInfo{BackupID: pending.BackupID, TraceID: "trace"}
	if err := saveHistoryDevice(userID, pending); err != nil {
		t.Fatalf("save pending enrollment: %v", err)
	}
	loaded, err := loadHistoryDevice(userID)
	if err != nil || loaded.ID != "" || loaded.Enrollment == nil {
		t.Fatalf("pending round trip = %#v, %v", loaded, err)
	}

	confirmed := historyTestDevice("confirmed-device")
	confirmed.StoragePublicKey = append([]byte(nil), pending.StoragePublicKey...)
	if err := saveHistoryDevice(userID, confirmed); err != nil {
		t.Fatalf("confirm pending enrollment: %v", err)
	}
	if err := removePendingHistoryDevice(userID, pending); err == nil {
		t.Fatal("pending removal deleted or accepted a confirmed enrollment")
	}
	after, err := loadHistoryDevice(userID)
	if err != nil || after.ID != confirmed.ID || after.Enrollment != nil {
		t.Fatalf("confirmed state after removal guard = %#v, %v", after, err)
	}
}

func TestHistoryPendingDeviceBinding(t *testing.T) {
	const userID int64 = 12345
	identity := keys.NewKeyPair()
	waClient := whatsmeow.NewClient(&store.Device{
		ID:          &waTypes.JID{User: "12345", Server: waTypes.MessengerServer, Device: 1},
		IdentityKey: identity,
	}, waLog.Noop)
	history := &securehistory.Client{RegistrationID: "registration-id"}
	backup := &securehistory.Backup{ID: "backup-id"}
	pending := historyTestDevice("")
	pending.Enrollment = &securehistory.DeviceInfo{
		BackupID:             pending.BackupID,
		DeviceRegistrationID: history.RegistrationID,
		ArmadilloPublicKey:   identity.Pub[:],
		TraceID:              "trace",
	}
	if err := validatePendingHistoryDevice(pending, backup, history, waClient, userID); err != nil {
		t.Fatalf("matching pending device was rejected: %v", err)
	}
	pending.Enrollment.ArmadilloPublicKey = []byte{0}
	if err := validatePendingHistoryDevice(pending, backup, history, waClient, userID); err == nil {
		t.Fatal("pending device with a different encrypted identity was accepted")
	}
}

func TestHistoryDevicePendingRemovalAfterRoundTrip(t *testing.T) {
	configDir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", configDir)
	const userID int64 = 13579

	pending := historyTestDevice("")
	pending.Enrollment = &securehistory.DeviceInfo{BackupID: pending.BackupID, TraceID: "trace"}
	if err := saveHistoryDevice(userID, pending); err != nil {
		t.Fatalf("save pending enrollment: %v", err)
	}
	if _, err := loadHistoryDevice(userID); err != nil {
		t.Fatalf("load pending enrollment: %v", err)
	}
	if err := removePendingHistoryDevice(userID, pending); err != nil {
		t.Fatalf("remove pending enrollment after JSON round trip: %v", err)
	}
	if device, err := loadHistoryDevice(userID); err != nil || device != nil {
		t.Fatalf("load after pending removal = %#v, %v; want nil, nil", device, err)
	}
}

func TestHistoryDeviceRejectsInvalidStateAndIDs(t *testing.T) {
	configDir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", configDir)
	const userID int64 = 24680
	if _, err := loadHistoryDevice(0); err == nil {
		t.Fatal("zero account ID was accepted")
	}
	if err := saveHistoryDevice(-1, historyTestDevice("device-id")); err == nil {
		t.Fatal("negative account ID was accepted")
	}
	if err := saveHistoryDevice(userID, nil); err == nil {
		t.Fatal("nil device was accepted")
	}

	dir := filepath.Join(configDir, "m-tui", "encrypted", "24680")
	if err := os.MkdirAll(dir, historyAccountDirMode); err != nil {
		t.Fatalf("create account directory: %v", err)
	}
	if err := restrictPath(dir, historyAccountDirMode); err != nil {
		t.Fatalf("secure account directory: %v", err)
	}
	path := filepath.Join(dir, historyDeviceFilename)
	if err := os.WriteFile(path, []byte("not json"), historyDeviceFileMode); err != nil {
		t.Fatalf("write malformed state: %v", err)
	}
	if err := restrictPath(path, historyDeviceFileMode); err != nil {
		t.Fatalf("secure malformed state: %v", err)
	}
	if _, err := loadHistoryDevice(userID); err == nil {
		t.Fatal("malformed JSON was accepted")
	}
	validJSON, err := json.Marshal(historyTestDevice("device-id"))
	if err != nil {
		t.Fatalf("marshal valid state: %v", err)
	}
	if err := os.WriteFile(path, validJSON, historyDeviceFileMode); err != nil {
		t.Fatalf("replace malformed state: %v", err)
	}
	if err := setFixtureMode(path, 0o644); err != nil {
		t.Fatalf("loosen state permissions: %v", err)
	}
	if _, err := loadHistoryDevice(userID); err == nil {
		t.Fatal("state with unsafe permissions was accepted")
	}
}

func historyTestDevice(id string) *securehistory.Device {
	return &securehistory.Device{
		ID:                id,
		BackupID:          "backup-id",
		StoragePublicKey:  []byte{1, 2, 3},
		StoragePrivateKey: []byte{4, 5, 6},
		MailboxRootKey:    []byte{7, 8},
		OCMFClientState:   []byte{9, 10},
		Epochs: map[string]securehistory.Epoch{
			"epoch-id": {ID: "epoch-id", AnonID: []byte("1"), RootKey: []byte{11, 12}},
		},
	}
}
