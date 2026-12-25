package main

import (
	"context"
	"errors"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

func encryptedActionTestTarget() encryptedMessageTarget {
	return encryptedMessageTarget{messageID: "mid.$target", senderID: 67890}
}

func TestEncryptedActionReplyMetadata(t *testing.T) {
	target := encryptedActionTestTarget()
	metadata, err := makeEncryptedReplyMetadata(target)
	if err != nil {
		t.Fatalf("makeEncryptedReplyMetadata returned error: %v", err)
	}
	want := &waMsgApplication.MessageApplication_Metadata{
		QuotedMessage: &waMsgApplication.MessageApplication_Metadata_QuotedMessage{
			StanzaID:    proto.String(target.messageID),
			Participant: proto.String("67890@msgr"),
			Payload:     nil,
		},
	}
	if !proto.Equal(metadata, want) {
		t.Fatalf("reply metadata = %v; want %v", metadata, want)
	}
	if metadata.QuotedMessage.RemoteJID != nil {
		t.Fatal("reply metadata unexpectedly set RemoteJID")
	}
}

func TestEncryptedActionMessageKeys(t *testing.T) {
	target := encryptedActionTestTarget()
	tests := []struct {
		name            string
		chat            waTypes.JID
		fromMe          bool
		wantFromMe      bool
		wantParticipant string
	}{
		{
			name: "messenger direct",
			chat: waTypes.JID{User: "12345", Server: waTypes.MessengerServer},
		},
		{
			name:       "default direct own",
			chat:       waTypes.JID{User: "12345", Server: waTypes.DefaultUserServer},
			fromMe:     true,
			wantFromMe: true,
		},
		{
			name:            "group",
			chat:            waTypes.JID{User: "54321", Server: waTypes.GroupServer},
			wantParticipant: "67890@msgr",
		},
		{
			name:            "group own",
			chat:            waTypes.JID{User: "54321", Server: waTypes.GroupServer},
			fromMe:          true,
			wantFromMe:      true,
			wantParticipant: "67890@msgr",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			target.fromMe = test.fromMe
			key, err := makeEncryptedMessageKey(test.chat, target)
			if err != nil {
				t.Fatalf("makeEncryptedMessageKey returned error: %v", err)
			}
			if key.GetRemoteJID() != test.chat.String() || key.GetID() != target.messageID {
				t.Fatalf("unexpected key identity: %v", key)
			}
			if test.wantFromMe {
				if key.FromMe == nil || !key.GetFromMe() {
					t.Fatal("own message key did not set FromMe=true")
				}
			} else if key.FromMe != nil {
				t.Fatal("other message key unexpectedly set FromMe")
			}
			if test.wantParticipant == "" {
				if key.Participant != nil {
					t.Fatalf("direct key unexpectedly set Participant=%q", key.GetParticipant())
				}
			} else if key.GetParticipant() != test.wantParticipant {
				t.Fatalf("Participant = %q; want %q", key.GetParticipant(), test.wantParticipant)
			}
		})
	}
}

func TestEncryptedActionReactionAddAndRemove(t *testing.T) {
	chat := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}
	for _, emoji := range []string{"👍", ""} {
		t.Run("reaction "+emoji, func(t *testing.T) {
			message, err := makeEncryptedReactionMessage(chat, encryptedActionTestTarget(), emoji, 1700000000123)
			if err != nil {
				t.Fatalf("makeEncryptedReactionMessage returned error: %v", err)
			}
			reaction := message.GetPayload().GetContent().GetReactionMessage()
			if reaction == nil {
				t.Fatal("reaction payload was not wrapped as consumer content")
			}
			if reaction.Text == nil || reaction.GetText() != emoji {
				t.Fatalf("reaction text = %v; want pointer to %q", reaction.Text, emoji)
			}
			if reaction.SenderTimestampMS == nil || reaction.GetSenderTimestampMS() != 1700000000123 {
				t.Fatalf("reaction timestamp = %v; want 1700000000123", reaction.SenderTimestampMS)
			}
			if reaction.GetKey().GetID() != encryptedActionTestTarget().messageID {
				t.Fatalf("reaction key = %v; want target ID", reaction.GetKey())
			}
			if message.GetPayload().GetApplicationData() != nil {
				t.Fatal("reaction was incorrectly wrapped as application data")
			}
		})
	}
}

func TestEncryptedActionRevoke(t *testing.T) {
	chat := waTypes.JID{User: "54321", Server: waTypes.GroupServer}
	target := encryptedActionTestTarget()
	target.fromMe = true
	message, err := makeEncryptedRevokeMessage(chat, target)
	if err != nil {
		t.Fatalf("makeEncryptedRevokeMessage returned error: %v", err)
	}
	revoke := message.GetPayload().GetApplicationData().GetRevoke()
	if revoke == nil {
		t.Fatal("revoke payload was not wrapped as application data")
	}
	if revoke.GetKey().GetRemoteJID() != chat.String() || revoke.GetKey().GetID() != target.messageID ||
		!revoke.GetKey().GetFromMe() || revoke.GetKey().GetParticipant() != "67890@msgr" {
		t.Fatalf("unexpected revoke key: %v", revoke.GetKey())
	}
	if message.GetPayload().GetContent() != nil {
		t.Fatal("revoke was incorrectly wrapped as consumer content")
	}

	target.fromMe = false
	if message, err = makeEncryptedRevokeMessage(chat, target); !errors.Is(err, errEncryptedRevokeNotOwn) || message != nil {
		t.Fatalf("revoking another sender = message %v, error %v; want rejection", message, err)
	}
}

func TestEncryptedActionRejectsInvalidTargetsAndReactions(t *testing.T) {
	chat := waTypes.JID{User: "12345", Server: waTypes.MessengerServer}
	invalidTargets := []encryptedMessageTarget{
		{senderID: 67890},
		{messageID: "mid.$target"},
		{messageID: "mid.$target", senderID: -1},
	}
	for _, target := range invalidTargets {
		if _, err := makeEncryptedReplyMetadata(target); err == nil {
			t.Fatalf("invalid target %#v unexpectedly accepted for reply", target)
		}
		if _, err := makeEncryptedMessageKey(chat, target); err == nil {
			t.Fatalf("invalid target %#v unexpectedly accepted for key", target)
		}
	}

	validTarget := encryptedActionTestTarget()
	for _, emoji := range []string{strings.Repeat("a", maxEncryptedReactionBytes+1), "bad\nemoji", "bad\x00emoji", "bad\u0085emoji"} {
		if _, err := makeEncryptedReactionMessage(chat, validTarget, emoji, 1); err == nil {
			t.Fatalf("invalid reaction %q unexpectedly accepted", emoji)
		}
	}
	if _, err := makeEncryptedReactionMessage(chat, validTarget, strings.Repeat("a", maxEncryptedReactionBytes), 1); err != nil {
		t.Fatalf("64-byte reaction was rejected: %v", err)
	}
	if _, err := makeEncryptedReactionMessage(chat, validTarget, "👩\u200d💻", 1); err != nil {
		t.Fatalf("emoji ZWJ sequence was rejected: %v", err)
	}
}

func TestEncryptedActionMethodsValidateBeforeSending(t *testing.T) {
	ec := &encryptedClient{}
	target := encryptedActionTestTarget()
	if _, err := ec.SendReply(context.Background(), 1, "", target, ""); err == nil {
		t.Fatal("empty reply unexpectedly accepted")
	}
	if _, err := ec.SendReaction(context.Background(), 1, "bad\nemoji", target); err == nil {
		t.Fatal("control-character reaction unexpectedly accepted")
	}
	target.fromMe = false
	if _, err := ec.SendRevoke(context.Background(), 1, target); !errors.Is(err, errEncryptedRevokeNotOwn) {
		t.Fatalf("SendRevoke error = %v; want own-message rejection before lifecycle/send", err)
	}
}
