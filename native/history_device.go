package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strconv"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/whatsmeow"
	"golang.org/x/term"
)

const (
	historyDeviceFilename = "history-device.json"
	maxHistoryDeviceSize  = 32 << 20
	historyAccountDirMode = 0o700
	historyDeviceFileMode = 0o600
)

var errInvalidHistoryPIN = errors.New("history PIN must contain exactly 6 digits")

// runRestore performs one explicitly requested local history enrollment.
func runRestore() error {
	a := newApp()
	defer a.Close()
	if err := a.start(a.ctx); err != nil {
		return errors.New("could not start Messenger for history restore; check the session and network")
	}

	a.mu.Lock()
	started := a.started
	client := a.client
	transport := a.encrypted
	a.mu.Unlock()
	encrypted, ok := transport.(*encryptedClient)
	if !started || client == nil || !ok || encrypted == nil {
		return errors.New("encrypted Messenger client is not active; restore was not attempted")
	}

	opCtx, waClient, done, err := encrypted.beginOperation(a.ctx)
	if err != nil {
		return errors.New("encrypted Messenger client is not active; restore was not attempted")
	}
	defer done()
	if err := encryptedConnectionReady(waClient); err != nil {
		return errors.New("encrypted Messenger client is not connected and authenticated; restore was not attempted")
	}
	if waClient.Store == nil || waClient.Store.IdentityKey == nil ||
		waClient.Store.IdentityKey.Priv == nil || waClient.Store.IdentityKey.Pub == nil {
		return errors.New("encrypted Messenger device identity is unavailable; restore was not attempted")
	}

	a.cache.mu.RLock()
	userID := a.cache.selfID
	a.cache.mu.RUnlock()
	if userID <= 0 || validateEncryptedDevice(waClient.Store, userID) != nil {
		return errors.New("encrypted Messenger device does not match the signed-in account; restore was not attempted")
	}
	history := client.GetSecureHistoryClient()
	if history == nil || history.RegistrationID == "" {
		return errors.New("Messenger history enrollment is not available for this session; restore was not attempted")
	}

	existing, err := loadHistoryDevice(userID)
	if err != nil {
		return errors.New("local history enrollment state could not be validated; restore was not attempted")
	}
	if existing != nil && existing.ID != "" {
		return errors.New("this account already has a confirmed history enrollment; refusing to replace it")
	}

	backup, err := history.GetBackup(opCtx)
	if err != nil || backup == nil || backup.ID == "" {
		return errors.New("no usable Messenger encrypted history backup was found; restore was not attempted")
	}

	if existing != nil {
		err = finishHistoryEnrollment(opCtx, history, backup, waClient, userID, &securehistory.Enrollment{
			Device: existing,
			Info:   existing.Enrollment,
		}, false)
	} else {
		pin, readErr := readHistoryPIN()
		if readErr != nil {
			if errors.Is(readErr, errInvalidHistoryPIN) {
				return errInvalidHistoryPIN
			}
			return errors.New("could not read the history PIN from an interactive terminal; restore was not attempted")
		}
		err = restoreNewHistoryEnrollment(opCtx, history, backup, waClient, userID, pin)
	}
	if err != nil {
		return err
	}
	fmt.Fprintln(os.Stderr, "Messenger encrypted history enrollment completed.")
	return nil
}

func restoreNewHistoryEnrollment(
	ctx context.Context,
	history *securehistory.Client,
	backup *securehistory.Backup,
	waClient *whatsmeow.Client,
	userID int64,
	pin string,
) error {
	recovery, err := history.RecoverPIN(ctx, backup, pin)
	if err != nil || recovery == nil {
		return errors.New("Messenger history recovery failed; no enrollment was created")
	}
	virtual, err := history.GetVirtualDevice(ctx, backup, userID, recovery.Code)
	if err != nil || virtual == nil {
		return errors.New("could not retrieve the Messenger history recovery device; no enrollment was created")
	}
	epochs, err := virtual.DeriveEpochs()
	if err != nil {
		return errors.New("could not derive Messenger history epochs; no enrollment was created")
	}
	enrollment, err := virtual.PrepareDevice(backup.ID, history.RegistrationID, waClient.Store.IdentityKey, epochs)
	if err != nil || enrollment == nil {
		return errors.New("could not prepare Messenger history enrollment; no enrollment was created")
	}
	return finishHistoryEnrollment(ctx, history, backup, waClient, userID, enrollment, true)
}

// finishHistoryEnrollment preserves the two-phase enrollment state used by Messagix.
func finishHistoryEnrollment(
	ctx context.Context,
	history *securehistory.Client,
	backup *securehistory.Backup,
	waClient *whatsmeow.Client,
	userID int64,
	enrollment *securehistory.Enrollment,
	savePending bool,
) error {
	if enrollment == nil || enrollment.Device == nil || enrollment.Info == nil {
		return errors.New("history enrollment is incomplete; no confirmation was attempted")
	}
	enrollment.Device.Enrollment = enrollment.Info
	if err := validatePendingHistoryDevice(enrollment.Device, backup, history, waClient, userID); err != nil {
		return errors.New("history enrollment does not match the active device or backup; no confirmation was attempted")
	}
	if savePending {
		if err := saveHistoryDevice(userID, enrollment.Device); err != nil {
			return errors.New("could not protect pending history enrollment locally; no confirmation was attempted")
		}
	}

	device, err := history.AddDevice(ctx, enrollment)
	if err != nil {
		var enrollmentErr *securehistory.EnrollmentError
		if errors.As(err, &enrollmentErr) {
			if removeErr := removePendingHistoryDevice(userID, enrollment.Device); removeErr != nil {
				return errors.New("Messenger rejected the history enrollment and pending local state could not be cleared")
			}
			return errors.New("Messenger rejected the history enrollment; pending local state was removed")
		}
		return errors.New("could not confirm Messenger history enrollment; pending local state was preserved")
	}
	if err := validateConfirmedHistoryDevice(device, enrollment.Device, backup); err != nil {
		return errors.New("Messenger returned an invalid history enrollment; pending local state was preserved")
	}
	if err := saveHistoryDevice(userID, device); err != nil {
		return errors.New("Messenger history enrollment succeeded remotely but local state could not be saved")
	}
	return nil
}

func readHistoryPIN() (string, error) {
	fd := int(os.Stdin.Fd())
	if !term.IsTerminal(fd) {
		return "", errors.New("interactive terminal required")
	}
	if _, err := fmt.Fprintln(os.Stderr, "Enroll this device in the existing Messenger encrypted history backup. This does not change or reset your PIN; the PIN is used once and is not saved."); err != nil {
		return "", err
	}
	if _, err := fmt.Fprint(os.Stderr, "Enter the existing 6-digit history PIN (input hidden): "); err != nil {
		return "", err
	}
	pin, err := term.ReadPassword(fd)
	_, writeErr := fmt.Fprintln(os.Stderr)
	if err == nil {
		err = writeErr
	}
	if err != nil {
		return "", err
	}
	defer func() {
		clear(pin)
	}()
	value := string(pin)
	if !validHistoryPIN(value) {
		return "", errInvalidHistoryPIN
	}
	return value, nil
}

func validHistoryPIN(pin string) bool {
	if len(pin) != 6 {
		return false
	}
	for i := 0; i < len(pin); i++ {
		if pin[i] < '0' || pin[i] > '9' {
			return false
		}
	}
	return true
}

func validatePendingHistoryDevice(
	device *securehistory.Device,
	backup *securehistory.Backup,
	history *securehistory.Client,
	waClient *whatsmeow.Client,
	userID int64,
) error {
	if err := validateHistoryDevice(device); err != nil {
		return err
	}
	if device.ID != "" || device.Enrollment == nil {
		return errors.New("history device is not a pending enrollment")
	}
	if backup == nil || backup.ID == "" || device.BackupID != backup.ID {
		return errors.New("history enrollment belongs to a different backup")
	}
	if history == nil || history.RegistrationID == "" || device.Enrollment.DeviceRegistrationID != history.RegistrationID {
		return errors.New("history enrollment belongs to a different Messenger session")
	}
	if device.Enrollment.BackupID != device.BackupID {
		return errors.New("history enrollment backup metadata does not match")
	}
	if len(device.StoragePublicKey) == 0 || len(device.StoragePrivateKey) == 0 {
		return errors.New("history enrollment has no storage identity")
	}
	if waClient == nil || waClient.Store == nil || waClient.Store.IdentityKey == nil ||
		waClient.Store.IdentityKey.Pub == nil || validateEncryptedDevice(waClient.Store, userID) != nil {
		return errors.New("active encrypted device identity is unavailable")
	}
	if !bytes.Equal(device.Enrollment.ArmadilloPublicKey, waClient.Store.IdentityKey.Pub[:]) {
		return errors.New("history enrollment belongs to a different encrypted device")
	}
	return nil
}

func validateConfirmedHistoryDevice(device, pending *securehistory.Device, backup *securehistory.Backup) error {
	if err := validateHistoryDevice(device); err != nil {
		return err
	}
	if device.ID == "" || device.Enrollment != nil {
		return errors.New("history device is not confirmed")
	}
	if backup == nil || backup.ID == "" || device.BackupID != backup.ID {
		return errors.New("confirmed history device belongs to a different backup")
	}
	if pending == nil || pending.ID != "" || pending.Enrollment == nil ||
		len(device.StoragePublicKey) == 0 || !sameHistoryDeviceIdentity(device, pending) {
		return errors.New("confirmed history device does not match the pending enrollment")
	}
	return nil
}

func validateHistoryDevice(device *securehistory.Device) error {
	if device == nil {
		return errors.New("history device is nil")
	}
	if device.BackupID == "" {
		return errors.New("history device has no backup ID")
	}
	if device.ID == "" && device.Enrollment == nil {
		return errors.New("history device is neither pending nor confirmed")
	}
	if device.Enrollment != nil && device.Enrollment.BackupID != device.BackupID {
		return errors.New("history device enrollment backup does not match")
	}
	return nil
}

func historyAccountDir(userID int64) (string, error) {
	if userID <= 0 {
		return "", errors.New("invalid history account ID")
	}
	configDir, err := os.UserConfigDir()
	if err != nil {
		return "", fmt.Errorf("find user config directory: %w", err)
	}
	return filepath.Join(configDir, "m-tui", "encrypted", strconv.FormatInt(userID, 10)), nil
}

func ensureHistoryAccountDir(userID int64) (string, error) {
	dir, err := historyAccountDir(userID)
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(dir, historyAccountDirMode); err != nil {
		return "", fmt.Errorf("create history account directory: %w", err)
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return "", fmt.Errorf("inspect history account directory: %w", err)
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return "", errors.New("history account path is not a real directory")
	}
	if err := os.Chmod(dir, historyAccountDirMode); err != nil {
		return "", fmt.Errorf("secure history account directory: %w", err)
	}
	return dir, nil
}

func loadHistoryDevice(userID int64) (*securehistory.Device, error) {
	dir, err := historyAccountDir(userID)
	if err != nil {
		return nil, err
	}
	dirInfo, err := os.Lstat(dir)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	} else if err != nil {
		return nil, fmt.Errorf("inspect history account directory: %w", err)
	}
	if !dirInfo.IsDir() || dirInfo.Mode()&os.ModeSymlink != 0 {
		return nil, errors.New("history account path is not a real directory")
	}

	path := filepath.Join(dir, historyDeviceFilename)
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	} else if err != nil {
		return nil, fmt.Errorf("inspect history device file: %w", err)
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("history device path is not a regular file")
	}
	if dirInfo.Mode().Perm() != historyAccountDirMode || info.Mode().Perm() != historyDeviceFileMode {
		return nil, errors.New("history device state has unsafe permissions")
	}
	if info.Size() > maxHistoryDeviceSize {
		return nil, errors.New("history device state is too large")
	}

	file, err := os.Open(path)
	if err != nil {
		return nil, fmt.Errorf("open history device state: %w", err)
	}
	data, readErr := io.ReadAll(io.LimitReader(file, maxHistoryDeviceSize+1))
	closeErr := file.Close()
	if readErr != nil {
		return nil, fmt.Errorf("read history device state: %w", readErr)
	}
	if closeErr != nil {
		return nil, fmt.Errorf("close history device state: %w", closeErr)
	}
	if len(data) > maxHistoryDeviceSize {
		return nil, errors.New("history device state is too large")
	}
	var device *securehistory.Device
	if err := json.Unmarshal(data, &device); err != nil {
		return nil, fmt.Errorf("decode history device state: %w", err)
	}
	if err := validateHistoryDevice(device); err != nil {
		return nil, fmt.Errorf("invalid history device state: %w", err)
	}
	return device, nil
}

func saveHistoryDevice(userID int64, device *securehistory.Device) error {
	if err := validateHistoryDevice(device); err != nil {
		return err
	}
	dir, err := ensureHistoryAccountDir(userID)
	if err != nil {
		return err
	}
	existing, err := loadHistoryDevice(userID)
	if err != nil {
		return err
	}
	if existing != nil && !historyDeviceReplacementAllowed(existing, device) {
		return errors.New("refusing to replace a different history enrollment")
	}
	data, err := json.Marshal(device)
	if err != nil {
		return fmt.Errorf("encode history device state: %w", err)
	}
	if err := writeHistoryDeviceAtomically(filepath.Join(dir, historyDeviceFilename), data); err != nil {
		return fmt.Errorf("save history device state: %w", err)
	}
	return nil
}

func historyDeviceReplacementAllowed(existing, replacement *securehistory.Device) bool {
	if existing.ID != "" {
		return replacement.ID != "" && existing.ID == replacement.ID &&
			existing.Enrollment == nil && replacement.Enrollment == nil &&
			sameHistoryDeviceIdentity(existing, replacement)
	}
	if replacement.ID != "" {
		return existing.Enrollment != nil && replacement.Enrollment == nil &&
			len(replacement.StoragePublicKey) > 0 && sameHistoryDeviceIdentity(existing, replacement)
	}
	return samePendingHistoryDevice(existing, replacement)
}

func sameHistoryDeviceIdentity(a, b *securehistory.Device) bool {
	return a != nil && b != nil && a.BackupID == b.BackupID &&
		bytes.Equal(a.StoragePublicKey, b.StoragePublicKey) &&
		bytes.Equal(a.StoragePrivateKey, b.StoragePrivateKey) &&
		bytes.Equal(a.MailboxRootKey, b.MailboxRootKey) &&
		bytes.Equal(a.OCMFClientState, b.OCMFClientState)
}

func samePendingHistoryDevice(a, b *securehistory.Device) bool {
	if a == nil || b == nil || a.ID != "" || b.ID != "" ||
		a.Enrollment == nil || b.Enrollment == nil || !sameHistoryDeviceIdentity(a, b) {
		return false
	}
	if a.Enrollment.TraceID != "" || b.Enrollment.TraceID != "" {
		return a.Enrollment.TraceID == b.Enrollment.TraceID &&
			a.Enrollment.DeviceRegistrationID == b.Enrollment.DeviceRegistrationID &&
			bytes.Equal(a.Enrollment.ArmadilloPublicKey, b.Enrollment.ArmadilloPublicKey) &&
			bytes.Equal(a.Enrollment.VirtualDeviceID, b.Enrollment.VirtualDeviceID)
	}
	return reflect.DeepEqual(a.Enrollment, b.Enrollment)
}

func removePendingHistoryDevice(userID int64, expected *securehistory.Device) error {
	if expected == nil || expected.ID != "" || expected.Enrollment == nil {
		return errors.New("invalid pending history enrollment")
	}
	existing, err := loadHistoryDevice(userID)
	if err != nil {
		return err
	}
	if existing == nil {
		return nil
	}
	if !samePendingHistoryDevice(existing, expected) {
		return errors.New("pending history enrollment changed before removal")
	}
	dir, err := historyAccountDir(userID)
	if err != nil {
		return err
	}
	if err := os.Remove(filepath.Join(dir, historyDeviceFilename)); err != nil && !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("remove pending history enrollment: %w", err)
	}
	return nil
}

func writeHistoryDeviceAtomically(path string, data []byte) error {
	dir := filepath.Dir(path)
	file, err := os.CreateTemp(dir, ".history-device-*.tmp")
	if err != nil {
		return err
	}
	tempPath := file.Name()
	closed := false
	keep := false
	defer func() {
		if !closed {
			_ = file.Close()
		}
		if !keep {
			_ = os.Remove(tempPath)
		}
	}()

	if err := file.Chmod(historyDeviceFileMode); err != nil {
		return err
	}
	for written := 0; written < len(data); {
		n, err := file.Write(data[written:])
		if err != nil {
			return err
		}
		if n <= 0 {
			return io.ErrShortWrite
		}
		written += n
	}
	if err := file.Sync(); err != nil {
		return err
	}
	closeErr := file.Close()
	closed = true
	if closeErr != nil {
		return closeErr
	}
	if info, err := os.Lstat(path); err == nil {
		if !info.Mode().IsRegular() {
			return errors.New("history device destination is not a regular file")
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err := os.Rename(tempPath, path); err != nil {
		return err
	}
	keep = true
	return os.Chmod(path, historyDeviceFileMode)
}
