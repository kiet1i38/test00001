package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
)

func armadilloTestWithAppData(appData *waArmadilloApplication.Armadillo_ApplicationData) *waArmadilloApplication.Armadillo {
	return &waArmadilloApplication.Armadillo{Payload: &waArmadilloApplication.Armadillo_Payload{
		Payload: &waArmadilloApplication.Armadillo_Payload_ApplicationData{ApplicationData: appData},
	}}
}

func armadilloTestWithSignal(signal *waArmadilloApplication.Armadillo_Signal) *waArmadilloApplication.Armadillo {
	return &waArmadilloApplication.Armadillo{Payload: &waArmadilloApplication.Armadillo_Payload{
		Payload: &waArmadilloApplication.Armadillo_Payload_Signal{Signal: signal},
	}}
}

func TestEncryptedIncomingEventKindArmadilloNoContent(t *testing.T) {
	tests := []struct {
		name    string
		message *waArmadilloApplication.Armadillo
		want    string
	}{
		{
			name:    "nil payload",
			message: &waArmadilloApplication.Armadillo{},
			want:    "armadillo_empty",
		},
		{
			name:    "empty payload message",
			message: &waArmadilloApplication.Armadillo{Payload: &waArmadilloApplication.Armadillo_Payload{}},
			want:    "armadillo_empty",
		},
		{
			name: "metadata sync notification",
			message: armadilloTestWithAppData(&waArmadilloApplication.Armadillo_ApplicationData{
				ApplicationData: &waArmadilloApplication.Armadillo_ApplicationData_MetadataSync{
					MetadataSync: &waArmadilloApplication.Armadillo_ApplicationData_MetadataSyncNotification{},
				},
			}),
			want: "armadillo_app_metadata_sync_notification",
		},
		{
			name: "message history document",
			message: armadilloTestWithAppData(&waArmadilloApplication.Armadillo_ApplicationData{
				ApplicationData: &waArmadilloApplication.Armadillo_ApplicationData_MessageHistoryDocumentMessage_{
					MessageHistoryDocumentMessage: &waArmadilloApplication.Armadillo_ApplicationData_MessageHistoryDocumentMessage{},
				},
			}),
			want: "armadillo_app_message_history_document",
		},
		{
			name: "ai bot response keeps its kind",
			message: armadilloTestWithAppData(&waArmadilloApplication.Armadillo_ApplicationData{
				ApplicationData: &waArmadilloApplication.Armadillo_ApplicationData_AiBotResponse{
					AiBotResponse: &waArmadilloApplication.Armadillo_ApplicationData_AIBotResponseMessage{},
				},
			}),
			want: "armadillo_ai_bot_response",
		},
		{
			name:    "application data with unset oneof",
			message: armadilloTestWithAppData(&waArmadilloApplication.Armadillo_ApplicationData{}),
			want:    "armadillo_app_other",
		},
		{
			name: "encrypted backups secrets signal",
			message: armadilloTestWithSignal(&waArmadilloApplication.Armadillo_Signal{
				Signal: &waArmadilloApplication.Armadillo_Signal_EncryptedBackupsSecrets_{
					EncryptedBackupsSecrets: &waArmadilloApplication.Armadillo_Signal_EncryptedBackupsSecrets{},
				},
			}),
			want: "armadillo_signal_encrypted_backups_secrets",
		},
		{
			name:    "signal with unset oneof",
			message: armadilloTestWithSignal(&waArmadilloApplication.Armadillo_Signal{}),
			want:    "armadillo_signal_other",
		},
		{
			name: "subprotocol",
			message: &waArmadilloApplication.Armadillo{Payload: &waArmadilloApplication.Armadillo_Payload{
				Payload: &waArmadilloApplication.Armadillo_Payload_SubProtocol{
					SubProtocol: &waArmadilloApplication.Armadillo_SubProtocolPayload{},
				},
			}},
			want: "armadillo_subprotocol",
		},
		{
			name: "empty content message keeps generic armadillo kind",
			message: &waArmadilloApplication.Armadillo{Payload: &waArmadilloApplication.Armadillo_Payload{
				Payload: &waArmadilloApplication.Armadillo_Payload_Content{
					Content: &waArmadilloApplication.Armadillo_Content{},
				},
			}},
			want: "armadillo",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := encryptedIncomingEventKind(encryptedTestEvent(test.message))
			if got != test.want {
				t.Fatalf("kind = %q, want %q", got, test.want)
			}
		})
	}
}

func TestArmadilloNoContentKindsRegisteredInDebugLog(t *testing.T) {
	kinds := []string{
		"armadillo_app_metadata_sync_notification",
		"armadillo_app_message_history_document",
		"armadillo_app_other",
		"armadillo_signal_encrypted_backups_secrets",
		"armadillo_signal_other",
		"armadillo_subprotocol",
		"armadillo_empty",
	}
	for _, kind := range kinds {
		if _, ok := encryptedDebugKinds[kind]; !ok {
			t.Errorf("kind %q missing from the debug log allow list", kind)
		}
	}

	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)
	writeEncryptedDebugLog("armadillo_empty", "message dropped: invalid payload")
	writeEncryptedDebugLog("armadillo_not_registered", "message dropped: invalid payload")
	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read debug log: %v", err)
	}
	log := string(data)
	if !strings.Contains(log, "kind=armadillo_empty ") {
		t.Fatalf("registered kind was not logged: %q", log)
	}
	if strings.Contains(log, "armadillo_not_registered") {
		t.Fatalf("unregistered kind was logged: %q", log)
	}
}
