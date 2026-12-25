package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

const viewOnceOpenSenderID = int64(555111)

type viewOnceOpenGroupCall struct {
	threadID int64
	group    bool
}

type viewOnceOpenFakeTransport struct {
	mu              sync.Mutex
	data            []byte
	aliasData       bool
	downloadErr     error
	noticeID        string
	noticeErr       error
	downloads       int
	notices         int
	events          []string
	targets         []encryptedMessageTarget
	groupCalls      []viewOnceOpenGroupCall
	noticeMessages  []*waArmadilloApplication.Armadillo
	group           bool
	downloadStarted chan struct{}
	downloadRelease chan struct{}
	startOnce       sync.Once
}

func (f *viewOnceOpenFakeTransport) Close() {}

func (f *viewOnceOpenFakeTransport) SetGroup(threadID int64, group bool) {
	f.mu.Lock()
	f.group = group
	f.groupCalls = append(f.groupCalls, viewOnceOpenGroupCall{threadID: threadID, group: group})
	f.mu.Unlock()
}

func (f *viewOnceOpenFakeTransport) DownloadViewOnce(ctx context.Context, ref *mediaRef) ([]byte, error) {
	f.mu.Lock()
	f.downloads++
	f.events = append(f.events, "download")
	err := f.downloadErr
	data := f.data
	alias := f.aliasData
	started := f.downloadStarted
	release := f.downloadRelease
	if !validViewOnceMediaRef(ref) && err == nil {
		err = errors.New("invalid fake view-once ref")
	}
	if !alias {
		data = append([]byte(nil), data...)
	}
	f.mu.Unlock()
	if started != nil {
		f.startOnce.Do(func() { close(started) })
	}
	if release != nil {
		select {
		case <-release:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	if err != nil {
		return data, err
	}
	return data, nil
}

func (f *viewOnceOpenFakeTransport) SendViewOncePlayed(
	_ context.Context,
	threadID int64,
	target encryptedMessageTarget,
) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.notices++
	f.events = append(f.events, "notice")
	f.targets = append(f.targets, target)
	chat, err := encryptedDirectJID(threadID)
	if err == nil && f.group {
		chat.Server = waTypes.GroupServer
	}
	if err == nil {
		var message *waArmadilloApplication.Armadillo
		message, err = makeEncryptedViewOncePlayedMessage(chat, target, 1700000000999)
		if err == nil {
			f.noticeMessages = append(f.noticeMessages, message)
		}
	}
	if f.noticeErr != nil {
		return "", f.noticeErr
	}
	if err != nil {
		return "", err
	}
	return f.noticeID, nil
}

func (f *viewOnceOpenFakeTransport) counts() (int, int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.downloads, f.notices
}

func viewOnceOpenTestImage() []byte {
	return append([]byte(pngHeader), []byte("invented-image-payload")...)
}

type viewOnceOpenHarness struct {
	app       *app
	fake      *viewOnceOpenFakeTransport
	messageID string
	key       viewOnceKey
	group     bool
}

func newViewOnceOpenAppWithCache(
	t *testing.T,
	threadType table.ThreadType,
	cache *messageCache,
) (*app, *viewOnceOpenFakeTransport) {
	t.Helper()
	a := newApp()
	t.Cleanup(a.Close)
	if cache != nil {
		a.cache = cache
	}
	a.started = true
	a.cache.setSelfID(viewOnceTestSelfID)
	a.cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: viewOnceTestThreadID, ThreadType: threadType, FolderName: "inbox",
	}}})
	fake := &viewOnceOpenFakeTransport{data: viewOnceOpenTestImage(), noticeID: "invented-confirmed-notice"}
	a.encrypted = fake
	return a, fake
}

func newViewOnceOpenHarness(
	t *testing.T,
	threadType table.ThreadType,
	ephemeral *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType,
	media string,
) *viewOnceOpenHarness {
	t.Helper()
	a, fake := newViewOnceOpenAppWithCache(t, threadType, nil)
	h := &viewOnceOpenHarness{
		app: a, fake: fake, messageID: "invented-view-once-message",
		key:   viewOnceKey{threadID: viewOnceTestThreadID, messageID: "invented-view-once-message"},
		group: threadType == table.ENCRYPTED_OVER_WA_GROUP,
	}
	h.deliverRaven(t, ephemeral, media, viewOnceCompleteFixture(media))
	return h
}

func (h *viewOnceOpenHarness) ravenEvent(
	t *testing.T,
	ephemeral *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType,
	media string,
	fixture viewOnceMediaFixture,
) *events.FBMessage {
	t.Helper()
	raven := viewOnceRavenMedia(t, media, fixture)
	raven.EphemeralType = ephemeral
	evt := viewOnceEvent(
		viewOnceArmadilloApplication(viewOnceRavenContent(raven, false)),
		h.messageID,
		viewOnceTestClockMS,
	)
	if h.group {
		evt.Info.Chat.Server = waTypes.GroupServer
		evt.Info.IsGroup = true
	}
	return evt
}

func (h *viewOnceOpenHarness) deliver(evt *events.FBMessage) {
	client := &encryptedClient{onEvent: h.app.handleEncryptedEvent}
	client.handleEvent(evt)
}

func (h *viewOnceOpenHarness) deliverRaven(
	t *testing.T,
	ephemeral *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType,
	media string,
	fixture viewOnceMediaFixture,
) {
	t.Helper()
	h.deliver(h.ravenEvent(t, ephemeral, media, fixture))
}

func (h *viewOnceOpenHarness) open() (viewOnceOpenResult, error) {
	return h.app.openViewOnce(context.Background(), viewOnceTestThreadID, h.messageID)
}

func (h *viewOnceOpenHarness) state() viewOnceCacheState {
	return h.app.cache.viewOnceState(viewOnceTestThreadID, h.messageID)
}

func viewOnceOpenEnum(value waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType) *waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType {
	return &value
}

func TestViewOnceOpenStrictOrderAndProtocolJSON(t *testing.T) {
	h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
	if !h.app.getViewOnceStore().has(h.key) {
		t.Fatal("live Raven photo did not retain a separate ref")
	}
	if h.app.cache.viewOnceState(viewOnceTestThreadID, h.messageID).kind != viewOnceLabelPhoto {
		t.Fatal("live Raven photo label changed")
	}
	h.app.cache.mu.RLock()
	_, cachedAttachment := h.app.cache.encryptedAttachments[encryptedAttachmentKey{threadID: viewOnceTestThreadID, messageID: h.messageID}]
	h.app.cache.mu.RUnlock()
	if cachedAttachment {
		t.Fatal("view-once ref entered the message cache attachment table")
	}
	messages, err := h.app.messages(context.Background(), viewOnceTestThreadID)
	if err != nil || len(messages) != 1 || messages[0].ViewOnce != "available" {
		t.Fatalf("available message JSON state = %#v, %v", messages, err)
	}

	resp := h.app.handleRequest(context.Background(), request{
		Op: "open_view_once", ID: strconv.FormatInt(viewOnceTestThreadID, 10), MessageID: h.messageID,
	})
	if resp.Error != "" {
		t.Fatalf("open_view_once failed: %s", resp.Error)
	}
	encoded, err := json.Marshal(resp)
	if err != nil {
		t.Fatal(err)
	}
	wantImage := base64.StdEncoding.EncodeToString(viewOnceOpenTestImage())
	want := fmt.Sprintf(`{"image":%q,"mime":"image/png","replays_left":0}`, wantImage)
	if string(encoded) != want {
		t.Fatalf("open JSON = %s, want %s", encoded, want)
	}
	downloads, notices := h.fake.counts()
	if downloads != 1 || notices != 1 {
		t.Fatalf("downloads/notices = %d/%d, want 1/1", downloads, notices)
	}
	h.fake.mu.Lock()
	events := append([]string(nil), h.fake.events...)
	h.fake.mu.Unlock()
	if len(events) != 2 || events[0] != "download" || events[1] != "notice" {
		t.Fatalf("operation order = %#v", events)
	}
	if got := h.state().kind; got != viewOnceLabelPhotoOpened {
		t.Fatalf("opened label kind = %v", got)
	}
	if h.app.getViewOnceStore().has(h.key) {
		t.Fatal("opened photo retained its ref")
	}
	if _, err = h.open(); !errors.Is(err, errViewOnceAlreadyOpened) {
		t.Fatalf("second open error = %v, want Already opened", err)
	}
	downloads, notices = h.fake.counts()
	if downloads != 1 || notices != 1 {
		t.Fatalf("second open repeated I/O: %d/%d", downloads, notices)
	}
	messages, err = h.app.messages(context.Background(), viewOnceTestThreadID)
	if err != nil || messages[0].ViewOnce != "opened" || messages[0].Text != viewOncePhotoOpenedLabel {
		t.Fatalf("opened message JSON = %#v, %v", messages, err)
	}
}

func TestViewOnceOpenTwentyParallelRequestsClaimOnce(t *testing.T) {
	h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
	h.fake.downloadStarted = make(chan struct{})
	h.fake.downloadRelease = make(chan struct{})
	type outcome struct {
		result viewOnceOpenResult
		err    error
	}
	first := make(chan outcome, 1)
	go func() {
		result, err := h.open()
		first <- outcome{result: result, err: err}
	}()
	<-h.fake.downloadStarted

	var wg sync.WaitGroup
	others := make(chan outcome, 19)
	for i := 0; i < 19; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			result, err := h.open()
			others <- outcome{result: result, err: err}
		}()
	}
	wg.Wait()
	close(h.fake.downloadRelease)
	firstResult := <-first
	close(others)
	successes := 0
	if firstResult.err == nil && firstResult.result.image != "" {
		successes++
	}
	for result := range others {
		if result.err == nil {
			successes++
		}
		if result.result.image != "" {
			t.Error("parallel loser received picture bytes")
		}
	}
	if successes != 1 {
		t.Fatalf("successful parallel opens = %d, want 1", successes)
	}
	downloads, notices := h.fake.counts()
	if downloads != 1 || notices != 1 {
		t.Fatalf("parallel I/O = %d downloads/%d notices, want 1/1", downloads, notices)
	}
}

func TestViewOnceAllowReplayOpensExactlyTwice(t *testing.T) {
	h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
		viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY), "image")
	first, err := h.open()
	if err != nil || first.replaysLeft != 1 || first.image == "" {
		t.Fatalf("first replay = %#v, %v", first, err)
	}
	if h.state().kind != viewOnceLabelReplay || !h.app.getViewOnceStore().has(h.key) {
		t.Fatal("first replay did not leave one available opening")
	}
	second, err := h.open()
	if err != nil || second.replaysLeft != 0 || second.image == "" {
		t.Fatalf("second replay = %#v, %v", second, err)
	}
	if h.state().kind != viewOnceLabelReplayOpened || h.app.getViewOnceStore().has(h.key) {
		t.Fatal("second replay did not close the photo")
	}
	if _, err = h.open(); !errors.Is(err, errViewOnceAlreadyOpened) {
		t.Fatalf("third replay error = %v", err)
	}
	downloads, notices := h.fake.counts()
	if downloads != 2 || notices != 2 {
		t.Fatalf("replay I/O = %d/%d, want 2/2", downloads, notices)
	}
}

func TestViewOnceDownloadFailureCanRetryAndRejectsNonPhoto(t *testing.T) {
	t.Run("download error", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		h.fake.downloadErr = errors.New("invented download failure")
		if result, err := h.open(); !errors.Is(err, errViewOnceDownloadFailed) || result.image != "" {
			t.Fatalf("failed download = %#v, %v", result, err)
		}
		if _, notices := h.fake.counts(); notices != 0 {
			t.Fatal("download failure sent a notice")
		}
		if !h.app.getViewOnceStore().has(h.key) {
			t.Fatal("download failure consumed the ref")
		}
		h.fake.downloadErr = nil
		if result, err := h.open(); err != nil || result.image == "" {
			t.Fatalf("retry after download failure = %#v, %v", result, err)
		}
	})
	t.Run("content type", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		h.fake.data = []byte("GIF89a-invented-not-a-photo")
		if _, err := h.open(); !errors.Is(err, errViewOnceDownloadFailed) {
			t.Fatalf("non-photo error = %v", err)
		}
		if _, notices := h.fake.counts(); notices != 0 {
			t.Fatal("non-photo content sent a notice")
		}
		h.fake.data = viewOnceOpenTestImage()
		if _, err := h.open(); err != nil {
			t.Fatalf("valid retry after content failure: %v", err)
		}
	})
}

func TestViewOnceNoticeFailureReleasesAndUnconfirmedConsumes(t *testing.T) {
	t.Run("definite failure", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		h.fake.noticeErr = errors.New("invented definite notice failure")
		h.fake.aliasData = true
		result, err := h.open()
		if !errors.Is(err, errViewOnceNoticeFailed) || result.image != "" {
			t.Fatalf("notice failure = %#v, %v", result, err)
		}
		for _, value := range h.fake.data {
			if value != 0 {
				t.Fatal("notice failure did not wipe the picture bytes")
			}
		}
		if !h.app.getViewOnceStore().has(h.key) || h.state().kind != viewOnceLabelPhoto {
			t.Fatal("definite notice failure did not release the claim")
		}
		h.fake.noticeErr = nil
		h.fake.data = viewOnceOpenTestImage()
		if result, err = h.open(); err != nil || result.image == "" {
			t.Fatalf("retry after notice failure = %#v, %v", result, err)
		}
	})
	t.Run("unconfirmed", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		h.fake.noticeID = ""
		h.fake.aliasData = true
		result, err := h.open()
		if !errors.Is(err, errViewOnceNoticeUnconfirmed) || result.image != "" {
			t.Fatalf("unconfirmed notice = %#v, %v", result, err)
		}
		for _, value := range h.fake.data {
			if value != 0 {
				t.Fatal("unconfirmed notice did not wipe the picture bytes")
			}
		}
		if h.app.getViewOnceStore().has(h.key) || h.state().kind != viewOnceLabelPhotoOpened {
			t.Fatal("unconfirmed notice did not count as opened")
		}
		if _, err = h.open(); !errors.Is(err, errViewOnceAlreadyOpened) {
			t.Fatalf("open after unconfirmed notice = %v", err)
		}
	})
}

func TestViewOnceOpenRejectsIneligibleSourcesAndMedia(t *testing.T) {
	assertNotOpenable := func(t *testing.T, h *viewOnceOpenHarness) {
		t.Helper()
		if h.app.getViewOnceStore().count() != 0 {
			t.Fatal("ineligible message retained a ref")
		}
		if result, err := h.open(); err == nil || result.image != "" {
			t.Fatalf("ineligible open = %#v, %v", result, err)
		}
		downloads, notices := h.fake.counts()
		if downloads != 0 || notices != 0 {
			t.Fatalf("ineligible open reached transport: %d/%d", downloads, notices)
		}
	}
	t.Run("history", func(t *testing.T) {
		a, fake := newViewOnceOpenAppWithCache(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, nil)
		h := &viewOnceOpenHarness{app: a, fake: fake, messageID: "invented-history-message", key: viewOnceKey{threadID: viewOnceTestThreadID, messageID: "invented-history-message"}}
		evt := h.ravenEvent(t, viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image", viewOnceCompleteFixture("image"))
		converted, media, err := convertEncryptedIncomingMessageWithSource(evt, "history")
		if err != nil {
			t.Fatal(err)
		}
		a.handleEncryptedEvent(converted, media)
		assertNotOpenable(t, h)
	})
	t.Run("own message", func(t *testing.T) {
		a, fake := newViewOnceOpenAppWithCache(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, nil)
		h := &viewOnceOpenHarness{app: a, fake: fake, messageID: "invented-own-message", key: viewOnceKey{threadID: viewOnceTestThreadID, messageID: "invented-own-message"}}
		evt := h.ravenEvent(t, viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image", viewOnceCompleteFixture("image"))
		evt.Info.IsFromMe = true
		evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
		h.deliver(evt)
		assertNotOpenable(t, h)
	})
	t.Run("video", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "video")
		h.fake.data = mediaTestMP4("isom", 320, 240, 1000, 1500)
		msgs, err := h.app.messages(context.Background(), viewOnceTestThreadID)
		if err != nil || len(msgs) != 1 || msgs[0].ViewOnce != "available" {
			t.Fatalf("live view-once video messages = %+v, err=%v; want available", msgs, err)
		}
		resp := h.app.handleRequest(context.Background(), request{
			Op: "open_view_once", ID: strconv.FormatInt(viewOnceTestThreadID, 10), MessageID: h.messageID,
		})
		if resp.Error != "" {
			t.Fatalf("open_view_once video failed: %s", resp.Error)
		}
		if resp.Mime != "video/mp4" {
			t.Fatalf("open_view_once video mime = %q, want video/mp4", resp.Mime)
		}
		if resp.ReplaysLeft == nil || *resp.ReplaysLeft != 0 {
			t.Fatalf("open_view_once video replays_left = %v, want 0", resp.ReplaysLeft)
		}
		msgs, err = h.app.messages(context.Background(), viewOnceTestThreadID)
		if err != nil || len(msgs) != 1 || msgs[0].Text != viewOnceVideoOpenedLabel || msgs[0].ViewOnce != "opened" {
			t.Fatalf("opened view-once video = %+v, err=%v; want %q/opened", msgs, err, viewOnceVideoOpenedLabel)
		}
	})
	t.Run("consumer view once", func(t *testing.T) {
		a, fake := newViewOnceOpenAppWithCache(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, nil)
		h := &viewOnceOpenHarness{app: a, fake: fake, messageID: "invented-consumer-message", key: viewOnceKey{threadID: viewOnceTestThreadID, messageID: "invented-consumer-message"}}
		h.deliver(viewOnceEvent(consumerViewOnceApplication(t, "image", ""), h.messageID, viewOnceTestClockMS))
		assertNotOpenable(t, h)
	})
	t.Run("missing path", func(t *testing.T) {
		a, fake := newViewOnceOpenAppWithCache(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, nil)
		h := &viewOnceOpenHarness{app: a, fake: fake, messageID: "invented-no-path", key: viewOnceKey{threadID: viewOnceTestThreadID, messageID: "invented-no-path"}}
		fixture := viewOnceCompleteFixture("image")
		fixture.directPath = ""
		h.deliverRaven(t, viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image", fixture)
		assertNotOpenable(t, h)
	})
	t.Run("missing key", func(t *testing.T) {
		a, fake := newViewOnceOpenAppWithCache(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, nil)
		h := &viewOnceOpenHarness{app: a, fake: fake, messageID: "invented-no-key", key: viewOnceKey{threadID: viewOnceTestThreadID, messageID: "invented-no-key"}}
		fixture := viewOnceCompleteFixture("image")
		fixture.mediaKey = nil
		h.deliverRaven(t, viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image", fixture)
		assertNotOpenable(t, h)
	})
	t.Run("unknown ephemeral", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType(99)), "image")
		assertNotOpenable(t, h)
	})
}

func TestViewOnceNoticeKeysDirectAndGroup(t *testing.T) {
	for _, test := range []struct {
		name       string
		threadType table.ThreadType
		group      bool
	}{
		{name: "direct", threadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE},
		{name: "group", threadType: table.ENCRYPTED_OVER_WA_GROUP, group: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			h := newViewOnceOpenHarness(t, test.threadType,
				viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
			if _, err := h.open(); err != nil {
				t.Fatal(err)
			}
			h.fake.mu.Lock()
			defer h.fake.mu.Unlock()
			if len(h.fake.noticeMessages) != 1 || len(h.fake.targets) != 1 {
				t.Fatalf("notice messages/targets = %d/%d", len(h.fake.noticeMessages), len(h.fake.targets))
			}
			target := h.fake.targets[0]
			if target.messageID != h.messageID || target.senderID != viewOnceOpenSenderID || target.fromMe {
				t.Fatalf("notice target = %#v", target)
			}
			notif := h.fake.noticeMessages[0].GetPayload().GetContent().GetRavenActionNotifMessage()
			if notif == nil || notif.GetActionType() != waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_PLAYED || notif.GetActionTimestamp() != 1700000000999 {
				t.Fatalf("notice payload = %#v", notif)
			}
			key := notif.GetKey()
			if key.GetID() != h.messageID || key.GetFromMe() {
				t.Fatalf("notice key = %#v", key)
			}
			if test.group {
				wantRemote := strconv.FormatInt(viewOnceTestThreadID, 10) + "@g.us"
				wantParticipant := strconv.FormatInt(viewOnceOpenSenderID, 10) + "@msgr"
				if key.GetRemoteJID() != wantRemote || key.GetParticipant() != wantParticipant {
					t.Fatalf("group notice key = %#v, want remote %q participant %q", key, wantRemote, wantParticipant)
				}
			} else if key.RemoteJID != nil || key.FromMe != nil || key.Participant != nil {
				t.Fatalf("direct notice key has fields beyond ID: %#v", key)
			}
		})
	}
}

func viewOnceOpenNotification(
	t *testing.T,
	chat waTypes.JID,
	target encryptedMessageTarget,
	sender string,
	fromMe bool,
) *events.FBMessage {
	t.Helper()
	message, err := makeEncryptedViewOncePlayedMessage(chat, target, 1700000001000)
	if err != nil {
		t.Fatal(err)
	}
	evt := viewOnceEvent(message, "invented-played-notification", viewOnceTestClockMS+1)
	evt.Info.Chat = chat
	evt.Info.Sender = waTypes.NewJID(sender, waTypes.MessengerServer)
	evt.Info.IsFromMe = fromMe
	return evt
}

func TestViewOnceOwnDevicePlayedAndForgedNotifications(t *testing.T) {
	t.Run("own device", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		chat, _ := encryptedDirectJID(viewOnceTestThreadID)
		h.deliver(viewOnceOpenNotification(t, chat, encryptedMessageTarget{messageID: h.messageID, senderID: viewOnceOpenSenderID},
			strconv.FormatInt(viewOnceTestSelfID, 10), true))
		if h.state().kind != viewOnceLabelPhotoOpened || h.app.getViewOnceStore().has(h.key) {
			t.Fatal("own-device PLAYED did not open and forget the photo")
		}
	})
	t.Run("own device from history", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		chat, _ := encryptedDirectJID(viewOnceTestThreadID)
		evt := viewOnceOpenNotification(t, chat, encryptedMessageTarget{messageID: h.messageID, senderID: viewOnceOpenSenderID},
			strconv.FormatInt(viewOnceTestSelfID, 10), true)
		if err := h.app.dispatchEncryptedHistoryEvent(&encryptedClient{}, evt); err != nil {
			t.Fatal(err)
		}
		if h.state().kind != viewOnceLabelPhotoOpened || h.app.getViewOnceStore().has(h.key) {
			t.Fatal("historical own-device PLAYED did not open and forget the photo")
		}
	})
	t.Run("own device group ID only from history", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_GROUP,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		chat := viewOnceOpenFormChat(true)
		evt := viewOnceOpenNotification(t, chat, encryptedMessageTarget{messageID: h.messageID, senderID: viewOnceOpenSenderID},
			strconv.FormatInt(viewOnceTestSelfID, 10), true)
		key := evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage().GetKey()
		key.RemoteJID = nil
		key.FromMe = nil
		key.Participant = nil
		if err := h.app.dispatchEncryptedHistoryEvent(&encryptedClient{}, evt); err != nil {
			t.Fatal(err)
		}
		if h.state().kind != viewOnceLabelPhotoOpened || h.app.getViewOnceStore().has(h.key) {
			t.Fatal("historical group ID-only PLAYED did not open and forget the photo")
		}
	})
	t.Run("forged from another person", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		chat, _ := encryptedDirectJID(viewOnceTestThreadID)
		evt := viewOnceOpenNotification(t, chat, encryptedMessageTarget{messageID: h.messageID, senderID: viewOnceOpenSenderID}, "777777", false)
		evt.Info.IsFromMe = true // A forged flag must not replace sender validation.
		h.deliver(evt)
		if h.state().kind != viewOnceLabelPhoto || !h.app.getViewOnceStore().has(h.key) {
			t.Fatal("forged PLAYED changed the photo")
		}
	})
	t.Run("third message", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		chat, _ := encryptedDirectJID(viewOnceTestThreadID)
		h.deliver(viewOnceOpenNotification(t, chat, encryptedMessageTarget{messageID: "invented-third-message", senderID: viewOnceOpenSenderID},
			strconv.FormatInt(viewOnceTestSelfID, 10), true))
		if h.state().kind != viewOnceLabelPhoto || !h.app.getViewOnceStore().has(h.key) {
			t.Fatal("notification for a third message changed the photo")
		}
	})
	t.Run("wrong chat", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		otherChat, _ := encryptedDirectJID(viewOnceTestThreadID + 1)
		evt := viewOnceOpenNotification(t, otherChat, encryptedMessageTarget{messageID: h.messageID, senderID: viewOnceOpenSenderID},
			strconv.FormatInt(viewOnceTestSelfID, 10), true)
		evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage().Key.RemoteJID = proto.String(viewOnceOpenFormChat(false).String())
		h.deliver(evt)
		if h.state().kind != viewOnceLabelPhoto || !h.app.getViewOnceStore().has(h.key) {
			t.Fatal("wrong-chat PLAYED changed the photo")
		}
	})
}

func TestViewOnceRevokeThreadRemovalAndShutdownForgetRefs(t *testing.T) {
	t.Run("revoke", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		chat, _ := encryptedDirectJID(viewOnceTestThreadID)
		revoke, err := makeEncryptedRevokeMessage(chat, encryptedMessageTarget{messageID: h.messageID, senderID: viewOnceOpenSenderID, fromMe: true})
		if err != nil {
			t.Fatal(err)
		}
		evt := viewOnceEvent(revoke, "invented-revoke", viewOnceTestClockMS+1)
		evt.Info.Chat = chat
		evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceOpenSenderID, 10), waTypes.MessengerServer)
		h.deliver(evt)
		if h.app.getViewOnceStore().has(h.key) {
			t.Fatal("revoke retained the view-once ref")
		}
	})
	t.Run("thread removal", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		h.app.handleEvent(&routerTestLightspeed{})(context.Background(), &table.LSTable{
			LSDeleteThread: []*table.LSDeleteThread{{ThreadKey: viewOnceTestThreadID}},
		})
		if h.app.getViewOnceStore().has(h.key) {
			t.Fatal("thread removal retained the view-once ref")
		}
	})
	t.Run("shutdown", func(t *testing.T) {
		h := newViewOnceOpenHarness(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE,
			viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image")
		store := h.app.getViewOnceStore()
		store.mu.Lock()
		entry := store.entries[h.key]
		store.mu.Unlock()
		h.app.Close()
		if store.count() != 0 || entry == nil || entry.ref != nil {
			t.Fatal("shutdown did not delete and wipe the ref")
		}
	})
}

func TestViewOnceStoreLimitAndExpiry(t *testing.T) {
	store := newViewOnceStore()
	now := time.Unix(1700000000, 0)
	store.now = func() time.Time { return now }
	raven := viewOnceRavenMedia(t, "image", viewOnceCompleteFixture("image"))
	transport, err := raven.DecodeImageMessage()
	if err != nil {
		t.Fatal(err)
	}
	ref := mediaRefFromImageTransport(transport)
	for i := 0; i < maxViewOnceRefs; i++ {
		key := viewOnceKey{threadID: int64(i + 1), messageID: fmt.Sprintf("invented-%d", i)}
		if !store.put(key, viewOnceOpenSenderID, false, ref) {
			t.Fatalf("put %d failed", i)
		}
	}
	if store.count() != maxViewOnceRefs {
		t.Fatalf("store count = %d", store.count())
	}
	firstKey := viewOnceKey{threadID: 1, messageID: "invented-0"}
	lastKey := viewOnceKey{threadID: maxViewOnceRefs + 1, messageID: fmt.Sprintf("invented-%d", maxViewOnceRefs)}
	store.put(lastKey, viewOnceOpenSenderID, false, ref)
	if store.count() != maxViewOnceRefs || store.has(firstKey) || !store.has(lastKey) {
		t.Fatal("store did not evict the oldest ref at its limit")
	}

	expiryStore := newViewOnceStore()
	expiryStore.now = func() time.Time { return now }
	expiringKey := viewOnceKey{threadID: 9999, messageID: "invented-expiring"}
	expiryStore.put(expiringKey, viewOnceOpenSenderID, false, ref)
	expiryStore.mu.Lock()
	entry := expiryStore.entries[expiringKey]
	expiryStore.mu.Unlock()
	now = now.Add(viewOnceRefTTL)
	if expiryStore.has(expiringKey) || expiryStore.count() != 0 {
		t.Fatal("expired ref remained available")
	}
	if entry == nil || entry.ref != nil {
		t.Fatal("expired ref was not wiped")
	}
}

func TestViewOnceOpenedSurvivesRestartAndDuplicateHistory(t *testing.T) {
	cacheStoreTempConfig(t)
	const userID = viewOnceTestSelfID
	cache := newCacheStoreTestCache(t, userID)
	cache.setSelfID(userID)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: viewOnceTestThreadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})
	const messageID = "invented-restart-message"
	cache.putEncryptedMessage(viewOnceTestThreadID, viewOnceOpenSenderID, messageID, viewOncePhotoLabel, 1000)
	if !cache.markViewOnceOpened(viewOnceTestThreadID, messageID, viewOnceOpenSenderID, false) {
		t.Fatal("markViewOnceOpened rejected the matching label")
	}
	cache.putEncryptedHistoryMessageWithReplyMode(viewOnceTestThreadID, viewOnceOpenSenderID, messageID, viewOncePhotoLabel, 2000, "", false)
	cache.putEncryptedMessageWithReply(viewOnceTestThreadID, viewOnceOpenSenderID, messageID, viewOncePhotoLabel, 3000, "")
	cache.mu.RLock()
	msg := cache.messagesByThread[viewOnceTestThreadID][messageID]
	snippet := cache.threads[viewOnceTestThreadID].snippet
	cache.mu.RUnlock()
	if msg == nil || msg.text != viewOncePhotoOpenedLabel || snippet != viewOncePhotoOpenedLabel {
		t.Fatalf("duplicate reopened the label: msg=%#v snippet=%q", msg, snippet)
	}

	cache = restartCacheStoreTestCache(t, cache, userID)
	cache.putEncryptedHistoryMessageWithReplyMode(viewOnceTestThreadID, viewOnceOpenSenderID, messageID, viewOncePhotoLabel, 4000, "", false)
	messages := cache.messages(viewOnceTestThreadID)
	if len(messages) != 1 || messages[0].Text != viewOncePhotoOpenedLabel || messages[0].ViewOnce != "opened" {
		t.Fatalf("restart/history messages = %#v", messages)
	}
	a := newApp()
	t.Cleanup(a.Close)
	a.cache = cache
	if a.getViewOnceStore().count() != 0 {
		t.Fatal("restart reconstructed an in-memory ref")
	}
}

func TestViewOnceOpenLeavesNoSecretsInTestFilesOrDebugLog(t *testing.T) {
	configDir := t.TempDir()
	cacheDir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", configDir)
	t.Setenv("XDG_CACHE_HOME", cacheDir)
	logPath := filepath.Join(configDir, "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)

	cache := newMessageCache()
	cache.reset(viewOnceTestSelfID)
	cache.openStore(viewOnceTestSelfID)
	if cache.store == nil {
		t.Fatal("test cache store did not open")
	}
	a, fake := newViewOnceOpenAppWithCache(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, cache)
	picture := append([]byte(pngHeader), []byte("sentinel-picture-body")...)
	pictureSecret := append([]byte(nil), picture...)
	path := "/sentinel-view-once-path"
	keyBytes := []byte("sentinel-view-once-key")
	fake.data = picture
	fake.aliasData = true
	h := &viewOnceOpenHarness{app: a, fake: fake, messageID: "invented-secret-message", key: viewOnceKey{threadID: viewOnceTestThreadID, messageID: "invented-secret-message"}}
	fixture := viewOnceCompleteFixture("image")
	fixture.directPath = path
	fixture.mediaKey = keyBytes
	fixture.fileLength = uint64(len(picture))
	h.deliverRaven(t, viewOnceOpenEnum(waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE), "image", fixture)
	store := a.getViewOnceStore()
	store.mu.Lock()
	entry := store.entries[h.key]
	storedRef := entry.ref
	store.mu.Unlock()
	if result, err := h.open(); err != nil || result.image == "" {
		t.Fatalf("secret-test open = %#v, %v", result, err)
	}
	if entry == nil || entry.ref != nil || storedRef == nil || storedRef.integral != nil {
		t.Fatal("opened store ref was not wiped")
	}
	for _, value := range fake.data {
		if value != 0 {
			t.Fatal("downloaded picture bytes were not wiped")
		}
	}

	secrets := [][]byte{
		pictureSecret, keyBytes, []byte(path),
		[]byte(base64.StdEncoding.EncodeToString(keyBytes)), []byte(hex.EncodeToString(keyBytes)),
		[]byte(base64.StdEncoding.EncodeToString(pictureSecret)),
	}
	for _, root := range []string{configDir, cacheDir} {
		err := filepath.WalkDir(root, func(path string, item os.DirEntry, err error) error {
			if err != nil {
				return err
			}
			if item.IsDir() {
				return nil
			}
			info, err := item.Info()
			if err != nil {
				return err
			}
			if !info.Mode().IsRegular() {
				return nil
			}
			data, err := os.ReadFile(path)
			if err != nil {
				return err
			}
			for _, secret := range secrets {
				if len(secret) > 0 && bytes.Contains(data, secret) {
					t.Errorf("secret found in %s", path)
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	logData, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	for _, line := range strings.Split(string(logData), "\n") {
		if !strings.Contains(line, "kind=view_once_open") {
			continue
		}
		if !strings.Contains(line, "reason=result=") || strings.Contains(line, "path=") || strings.Contains(line, "key=") {
			t.Errorf("non-fixed view_once_open log line: %q", line)
		}
	}
}

func viewOnceOpenFormLines(t *testing.T, path string) []string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var forms []string
	for _, line := range strings.Split(string(data), "\n") {
		if index := strings.Index(line, "kind=raven_notif_form"); index >= 0 {
			forms = append(forms, line[index:])
		}
	}
	return forms
}

func viewOnceOpenFormExpectation(
	action, timestamp string,
	keyRemote, keySameChat, keyFromMe, keyParticipant, keyID, senderSelf, group bool,
	source, metadata, metadataFields string,
) string {
	return fmt.Sprintf(
		`kind=raven_notif_form reason="action=%s ts=%s key_remote=%t key_remote_same_chat=%t key_from_me=%t key_participant=%t key_id=%t sender_self=%t group=%t source=%s metadata=%s" metadata_fields=%s`,
		action, timestamp, keyRemote, keySameChat, keyFromMe, keyParticipant, keyID,
		senderSelf, group, source, metadata, metadataFields,
	)
}

func viewOnceOpenFormChat(group bool) waTypes.JID {
	chat, _ := encryptedDirectJID(viewOnceTestThreadID)
	if group {
		chat.Server = waTypes.GroupServer
	}
	return chat
}

func TestRavenNotifFormDebugLogDirectAndGroup(t *testing.T) {
	for _, test := range []struct {
		name       string
		group      bool
		senderSelf bool
		metadata   *waMsgApplication.MessageApplication_Metadata
		wantMeta   string
	}{
		{name: "direct", senderSelf: true, wantMeta: "none"},
		{name: "group", group: true, metadata: &waMsgApplication.MessageApplication_Metadata{}, wantMeta: "empty"},
	} {
		t.Run(test.name+"/incoming", func(t *testing.T) {
			logPath := filepath.Join(t.TempDir(), "debug.log")
			t.Setenv("M_TUI_DEBUG_LOG", logPath)
			chat := viewOnceOpenFormChat(test.group)
			sender := "777777"
			if test.senderSelf {
				sender = strconv.FormatInt(viewOnceTestSelfID, 10)
			}
			evt := viewOnceOpenNotification(t, chat, encryptedMessageTarget{
				messageID: "invented-form-message", senderID: viewOnceOpenSenderID,
			}, sender, test.senderSelf)
			evt.Info.IsGroup = test.group
			if test.metadata != nil {
				evt.FBApplication = &waMsgApplication.MessageApplication{Metadata: test.metadata}
			}
			if _, _, err := convertEncryptedIncomingMessageWithSource(evt, "live"); err != nil {
				t.Fatal(err)
			}
			want := viewOnceOpenFormExpectation(
				"played", "ms", test.group, test.group, false, test.group, true,
				test.senderSelf, test.group, "live", test.wantMeta, "none",
			)
			if lines := viewOnceOpenFormLines(t, logPath); len(lines) != 1 || lines[0] != want {
				t.Fatalf("form lines = %#v, want %q", lines, want)
			}
		})
		t.Run(test.name+"/outgoing", func(t *testing.T) {
			logPath := filepath.Join(t.TempDir(), "debug.log")
			t.Setenv("M_TUI_DEBUG_LOG", logPath)
			chat := viewOnceOpenFormChat(test.group)
			client := &encryptedClient{
				client: &whatsmeow.Client{}, runCtx: context.Background(),
				threads: map[int64]waTypes.JID{viewOnceTestThreadID: chat},
			}
			if _, err := client.SendViewOncePlayed(context.Background(), viewOnceTestThreadID, encryptedMessageTarget{
				messageID: "invented-form-message", senderID: viewOnceOpenSenderID,
			}); err == nil {
				t.Fatal("disconnected client unexpectedly sent the notice")
			}
			want := viewOnceOpenFormExpectation(
				"played", "ms", test.group, test.group, false, test.group, true,
				true, test.group, "out", "empty", "none",
			)
			if lines := viewOnceOpenFormLines(t, logPath); len(lines) != 1 || lines[0] != want {
				t.Fatalf("form lines = %#v, want %q", lines, want)
			}
		})
	}
}

func TestRavenNotifFormDebugLogBeforeRejection(t *testing.T) {
	t.Run("invalid action and chat", func(t *testing.T) {
		logPath := filepath.Join(t.TempDir(), "debug.log")
		t.Setenv("M_TUI_DEBUG_LOG", logPath)
		chat := viewOnceOpenFormChat(false)
		evt := viewOnceOpenNotification(t, chat, encryptedMessageTarget{
			messageID: "invented-rejected-message", senderID: viewOnceOpenSenderID,
		}, "777777", false)
		notif := evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage()
		notif.ActionType = waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage_SCREENSHOT.Enum()
		notif.ActionTimestamp = proto.Int64(1700000000)
		notif.Key.RemoteJID = proto.String("999999@g.us")
		if _, _, err := convertEncryptedIncomingMessageWithSource(evt, "live"); err == nil {
			t.Fatal("invalid notification unexpectedly accepted")
		}
		want := viewOnceOpenFormExpectation(
			"screenshot", "s", true, false, false, false, true,
			false, false, "live", "none", "none",
		)
		if lines := viewOnceOpenFormLines(t, logPath); len(lines) != 1 || lines[0] != want {
			t.Fatalf("form lines = %#v, want %q", lines, want)
		}
	})
	t.Run("nil notification", func(t *testing.T) {
		logPath := filepath.Join(t.TempDir(), "debug.log")
		t.Setenv("M_TUI_DEBUG_LOG", logPath)
		evt := viewOnceOpenNotification(t, viewOnceOpenFormChat(false), encryptedMessageTarget{
			messageID: "invented-nil-message", senderID: viewOnceOpenSenderID,
		}, "777777", false)
		if _, _, err := convertRavenActionNotifIncomingMessage(encryptedIncomingMessage{}, evt, nil, "history"); err == nil {
			t.Fatal("nil notification unexpectedly accepted")
		}
		want := viewOnceOpenFormExpectation(
			"unset", "unset", false, false, false, false, false,
			false, false, "history", "none", "none",
		)
		if lines := viewOnceOpenFormLines(t, logPath); len(lines) != 1 || lines[0] != want {
			t.Fatalf("form lines = %#v, want %q", lines, want)
		}
	})
}

func TestRavenNotifFormDebugLogDisabled(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)
	evt := viewOnceOpenNotification(t, viewOnceOpenFormChat(false), encryptedMessageTarget{
		messageID: "invented-disabled-message", senderID: viewOnceOpenSenderID,
	}, "777777", false)
	if _, _, err := convertEncryptedIncomingMessageWithSource(evt, "live"); err != nil {
		t.Fatal(err)
	}
	before, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("M_TUI_DEBUG_LOG", "")
	_, _, _ = convertEncryptedIncomingMessageWithSource(evt, "live")
	after, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(before) {
		t.Fatalf("disabled debug log changed the file: before %q, after %q", before, after)
	}
}

func TestRavenNotifTimestampFormUsesMagnitudeOnly(t *testing.T) {
	for _, test := range []struct {
		name  string
		value int64
		want  string
	}{
		{name: "seconds", value: 1700000000, want: "s"},
		{name: "milliseconds", value: 1700000001000, want: "ms"},
		{name: "microseconds", value: 1700000001000000, want: "us"},
		{name: "negative seconds", value: -1700000000, want: "s"},
		{name: "zero", value: 0, want: "zero"},
		{name: "other", value: 123, want: "other"},
	} {
		t.Run(test.name, func(t *testing.T) {
			notif := &waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage{ActionTimestamp: proto.Int64(test.value)}
			if got := ravenNotifTimestampForm(notif); got != test.want {
				t.Fatalf("timestamp form = %q, want %q", got, test.want)
			}
		})
	}
	if got := ravenNotifTimestampForm(&waArmadilloApplication.Armadillo_Content_RavenActionNotifMessage{}); got != "unset" {
		t.Fatalf("unset timestamp form = %q", got)
	}
}

func TestRavenNotifFormDebugLogMetadataNamesAndSecrecy(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)
	chat := waTypes.JID{User: "998877665544", Server: waTypes.MessengerServer}
	evt := viewOnceOpenNotification(t, chat, encryptedMessageTarget{
		messageID: "sentinel-key-id", senderID: viewOnceOpenSenderID,
	}, "776655443322", false)
	evt.Info.ID = "sentinel-envelope-id"
	notif := evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage()
	notif.ActionTimestamp = proto.Int64(1700000001000)
	evt.FBApplication = &waMsgApplication.MessageApplication{Metadata: &waMsgApplication.MessageApplication_Metadata{
		GroupID:         proto.String("sentinel-group-value"),
		BotResponseID:   proto.String("sentinel-bot-value"),
		IsForwarded:     proto.Bool(false),
		FrankingKey:     []byte("sentinel-franking-value"),
		FrankingVersion: proto.Int32(2147483647),
	}}
	if _, _, err := convertEncryptedIncomingMessageWithSource(evt, "live"); err != nil {
		t.Fatal(err)
	}
	want := viewOnceOpenFormExpectation(
		"played", "ms", false, false, false, false, true,
		false, false, "live", "set", "botResponseID+frankingKey+frankingVersion+groupID+isForwarded",
	)
	lines := viewOnceOpenFormLines(t, logPath)
	if len(lines) != 1 || lines[0] != want {
		t.Fatalf("form lines = %#v, want %q", lines, want)
	}
	line := lines[0]
	for _, secret := range []string{
		"sentinel", "998877665544", "776655443322", chat.String(),
		"1700000001000", "2147483647", strconv.FormatInt(viewOnceOpenSenderID, 10),
	} {
		if strings.Contains(line, secret) {
			t.Errorf("form line leaked input %q: %q", secret, line)
		}
	}
}
