package main

import (
	"strconv"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

// previewTestCache builds a cache with one direct thread whose stored snippet
// is blank, plus contacts for the self user and one other sender. All names
// and IDs are invented.
func previewTestCache(t *testing.T) (cache *messageCache, selfID, threadID, senderID int64) {
	t.Helper()
	selfID = 9101
	threadID = 9102
	senderID = 9103
	cache = newMessageCache()
	cache.setSelfID(selfID)
	cache.ingest(&table.LSTable{
		LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
			{Id: selfID, Name: "Sam Tester"},
			{Id: senderID, Name: "Alex Example"},
		},
		LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{
			{ThreadKey: threadID, ThreadType: table.ONE_TO_ONE, LastActivityTimestampMs: 1},
		},
	})
	return cache, selfID, threadID, senderID
}

func previewTestAddMessage(cache *messageCache, threadID int64, id string, senderID int64, text string, timestamp, primary int64) {
	cache.ingest(&table.LSTable{LSInsertMessage: []*table.LSInsertMessage{
		{ThreadKey: threadID, MessageId: id, SenderId: senderID, Text: text, TimestampMs: timestamp, PrimarySortKey: primary},
	}})
}

func previewTestConversation(t *testing.T, cache *messageCache, threadID int64) conversation {
	t.Helper()
	wantID := strconv.FormatInt(threadID, 10)
	for _, item := range cache.conversations() {
		if item.ID == wantID {
			return item
		}
	}
	t.Fatalf("conversation %d not found", threadID)
	return conversation{}
}

// previewTestThreadState snapshots the stored thread fields that preview
// derivation must never modify.
type previewTestThreadState struct {
	snippet       string
	snippetSender int64
	activity      int64
}

func previewTestSnapshot(t *testing.T, cache *messageCache, threadID int64) previewTestThreadState {
	t.Helper()
	cache.mu.RLock()
	defer cache.mu.RUnlock()
	thread := cache.threads[threadID]
	if thread == nil {
		t.Fatalf("thread %d not found", threadID)
	}
	return previewTestThreadState{snippet: thread.snippet, snippetSender: thread.snippetSender, activity: thread.activity}
}

func TestConversationsBlankSnippetDerivesPreviewFromNewestMessage(t *testing.T) {
	tests := []struct {
		name  string
		setup func(cache *messageCache, selfID, threadID, senderID int64)
		want  string
	}{
		{
			name:  "no messages stays blank",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {},
			want:  "",
		},
		{
			name: "newest message text wins",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				previewTestAddMessage(cache, threadID, "m1", senderID, "older", 10, 10)
				previewTestAddMessage(cache, threadID, "m2", senderID, "newest", 20, 20)
			},
			want: "Alex Example: newest",
		},
		{
			name: "own message prefixes You",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				previewTestAddMessage(cache, threadID, "m1", selfID, "mine", 10, 10)
			},
			want: "You: mine",
		},
		{
			name: "newest unsent message shows unsent label",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				previewTestAddMessage(cache, threadID, "m1", senderID, "older", 10, 10)
				cache.mu.Lock()
				cache.unsentMessageLockedMode(threadID, senderID, "m2", 20, true)
				cache.mu.Unlock()
			},
			want: "Alex Example: Message unsent",
		},
		{
			name: "newest with nothing to show falls back to next newest",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				previewTestAddMessage(cache, threadID, "m1", senderID, "older text", 10, 10)
				cache.mu.Lock()
				// Empty text and no attachments: nothing to show.
				cache.putMessageLocked(threadID, "m2", "", senderID, "", 20, 20, 0, false, false, false, true)
				cache.mu.Unlock()
			},
			want: "Alex Example: older text",
		},
		{
			name: "empty text with attachment uses the message list label",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				cache.ingest(&table.LSTable{
					LSInsertMessage: []*table.LSInsertMessage{
						{ThreadKey: threadID, MessageId: "m1", SenderId: senderID, Text: "", TimestampMs: 10, PrimarySortKey: 10},
					},
					LSInsertBlobAttachment: []*table.LSInsertBlobAttachment{
						{
							ThreadKey: threadID, MessageId: "m1", AttachmentFbid: "att-1", Filename: "photo.png",
							AttachmentType: table.AttachmentTypeImage, PlayableUrl: "https://scontent.xx.fbcdn.net/photo",
							PlayableUrlMimeType: "image/png",
						},
					},
				})
			},
			want: "Alex Example: Shared an image: photo.png",
		},
		{
			name: "timestamp tie broken by primary sort key",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				previewTestAddMessage(cache, threadID, "m1", senderID, "low primary", 10, 10)
				previewTestAddMessage(cache, threadID, "m2", senderID, "high primary", 10, 20)
			},
			want: "Alex Example: high primary",
		},
		{
			name: "full tie broken by ingest sequence like message ordering",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				previewTestAddMessage(cache, threadID, "m1", senderID, "ingested first", 10, 10)
				previewTestAddMessage(cache, threadID, "m2", senderID, "ingested second", 10, 10)
			},
			want: "Alex Example: ingested second",
		},
		{
			name: "stored snippet is not replaced by derivation",
			setup: func(cache *messageCache, selfID, threadID, senderID int64) {
				cache.ingest(&table.LSTable{LSUpdateThreadSnippet: []*table.LSUpdateThreadSnippet{
					{ThreadKey: threadID, Snippet: "server snippet", SnippetSenderContactId: senderID},
				}})
				previewTestAddMessage(cache, threadID, "m1", senderID, "cached message", 10, 10)
			},
			want: "Alex Example: server snippet",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			cache, selfID, threadID, senderID := previewTestCache(t)
			test.setup(cache, selfID, threadID, senderID)
			before := previewTestSnapshot(t, cache, threadID)
			item := previewTestConversation(t, cache, threadID)
			if item.Preview != test.want {
				t.Fatalf("preview = %q, want %q", item.Preview, test.want)
			}
			if after := previewTestSnapshot(t, cache, threadID); after != before {
				t.Fatalf("thread state modified by read: before %+v after %+v", before, after)
			}
		})
	}
}

func TestConversationsStripsDoubledSenderNameFromSnippet(t *testing.T) {
	tests := []struct {
		name        string
		contactName string
		nickname    string
		snippet     string
		snippetSelf bool
		wantPreview string
	}{
		{
			name:        "full name prefix is not doubled",
			contactName: "Alex Example",
			snippet:     "Alex Example: hello",
			wantPreview: "Alex Example: hello",
		},
		{
			name:        "leading word run of full name",
			contactName: "Alex Example",
			snippet:     "Alex: hello",
			wantPreview: "Alex Example: hello",
		},
		{
			name:        "trailing word run of full name given name last",
			contactName: "Bo Van Sample",
			snippet:     "Sample: hello",
			wantPreview: "Bo Van Sample: hello",
		},
		{
			name:        "multi word trailing run",
			contactName: "Bo Van Sample",
			snippet:     "Van Sample: hello",
			wantPreview: "Bo Van Sample: hello",
		},
		{
			name:        "multi word leading run",
			contactName: "Bo Van Sample",
			snippet:     "Bo Van: hello",
			wantPreview: "Bo Van Sample: hello",
		},
		{
			name:        "case insensitive match",
			contactName: "Alex Example",
			snippet:     "alex: hello",
			wantPreview: "Alex Example: hello",
		},
		{
			name:        "nickname in this chat",
			contactName: "Alex Example",
			nickname:    "Al",
			snippet:     "Al: hello",
			wantPreview: "Alex Example: hello",
		},
		{
			name:        "own message leading You",
			contactName: "Sam Tester",
			snippet:     "You: hello",
			snippetSelf: true,
			wantPreview: "You: hello",
		},
		{
			name:        "own message leading you lowercase",
			contactName: "Sam Tester",
			snippet:     "you: hello",
			snippetSelf: true,
			wantPreview: "You: hello",
		},
		{
			name:        "unrelated prefix stays",
			contactName: "Alex Example",
			snippet:     "Note: buy milk",
			wantPreview: "Alex Example: Note: buy milk",
		},
		{
			name:        "partial word is not a whole run",
			contactName: "Alex Example",
			snippet:     "Ale: hello",
			wantPreview: "Alex Example: Ale: hello",
		},
		{
			name:        "middle word is not a leading or trailing run",
			contactName: "Bo Van Sample",
			snippet:     "Van: hello",
			wantPreview: "Bo Van Sample: Van: hello",
		},
		{
			name:        "only one prefix removed",
			contactName: "Alex Example",
			snippet:     "Alex: Alex: hello",
			wantPreview: "Alex Example: Alex: hello",
		},
		{
			name:        "no colon keeps snippet",
			contactName: "Alex Example",
			snippet:     "hello there",
			wantPreview: "Alex Example: hello there",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			cache, selfID, threadID, senderID := previewTestCache(t)
			snippetSender := senderID
			if test.snippetSelf {
				snippetSender = selfID
			}
			rows := &table.LSTable{
				LSDeleteThenInsertContact: []*table.LSDeleteThenInsertContact{
					{Id: snippetSender, Name: test.contactName},
				},
				LSUpdateThreadSnippet: []*table.LSUpdateThreadSnippet{
					{ThreadKey: threadID, Snippet: test.snippet, SnippetSenderContactId: snippetSender},
				},
			}
			if test.nickname != "" {
				rows.LSAddParticipantIdToGroupThread = []*table.LSAddParticipantIdToGroupThread{
					{ThreadKey: threadID, ContactId: snippetSender, Nickname: test.nickname},
				}
			}
			cache.ingest(rows)
			item := previewTestConversation(t, cache, threadID)
			if item.Preview != test.wantPreview {
				t.Fatalf("preview = %q, want %q", item.Preview, test.wantPreview)
			}
			// The stored snippet must not change.
			cache.mu.RLock()
			stored := cache.threads[threadID].snippet
			cache.mu.RUnlock()
			if stored != test.snippet {
				t.Fatalf("stored snippet modified: %q, want %q", stored, test.snippet)
			}
		})
	}
}
