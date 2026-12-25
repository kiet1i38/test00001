package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow"
	armadillo "go.mau.fi/whatsmeow/proto"
	"go.mau.fi/whatsmeow/proto/waArmadilloApplication"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waConsumerApplication"
	"go.mau.fi/whatsmeow/proto/waMediaTransport"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	waTypes "go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

type viewOnceSendTestUpload struct {
	data      []byte
	mediaType whatsmeow.MediaType
}

type viewOnceSendTestCall struct {
	to       waTypes.JID
	message  armadillo.RealMessageApplicationSub
	metadata *waMsgApplication.MessageApplication_Metadata
	extra    []whatsmeow.SendRequestExtra
}

type viewOnceSendTestClient struct {
	uploads        []viewOnceSendTestUpload
	sends          []viewOnceSendTestCall
	uploadResponse whatsmeow.UploadResponse
	uploadErr      error
	sendResponse   whatsmeow.SendResponse
	sendErr        error
}

func newViewOnceSendTestClient() *viewOnceSendTestClient {
	return &viewOnceSendTestClient{
		uploadResponse: whatsmeow.UploadResponse{
			DirectPath:       "/invented/view-once-upload-path",
			ObjectID:         "invented-view-once-object",
			MediaKey:         []byte("invented-view-once-media-key"),
			FileSHA256:       []byte("invented-view-once-file-sha"),
			FileEncSHA256:    []byte("invented-view-once-encrypted-sha"),
			StreamingSidecar: []byte("invented-view-once-sidecar"),
		},
		sendResponse: whatsmeow.SendResponse{ID: "invented-confirmed-message"},
	}
}

func (f *viewOnceSendTestClient) Upload(_ context.Context, data []byte, mediaType whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
	f.uploads = append(f.uploads, viewOnceSendTestUpload{data: append([]byte(nil), data...), mediaType: mediaType})
	if f.uploadErr != nil {
		return whatsmeow.UploadResponse{}, f.uploadErr
	}
	return f.uploadResponse, nil
}

func (f *viewOnceSendTestClient) SendFBMessage(
	_ context.Context,
	to waTypes.JID,
	message armadillo.RealMessageApplicationSub,
	metadata *waMsgApplication.MessageApplication_Metadata,
	extra ...whatsmeow.SendRequestExtra,
) (whatsmeow.SendResponse, error) {
	f.sends = append(f.sends, viewOnceSendTestCall{
		to: to, message: message, metadata: metadata, extra: append([]whatsmeow.SendRequestExtra(nil), extra...),
	})
	if f.sendErr != nil {
		return whatsmeow.SendResponse{}, f.sendErr
	}
	return f.sendResponse, nil
}

type viewOnceSendTestTransport struct {
	client         *viewOnceSendTestClient
	group          bool
	groupCalls     []bool
	ordinaryCalls  int
	viewOnceErr    error
	thumbnailCalls int
}

func (f *viewOnceSendTestTransport) Close() {}

func (f *viewOnceSendTestTransport) SetGroup(_ int64, group bool) {
	f.group = group
	f.groupCalls = append(f.groupCalls, group)
}

func (f *viewOnceSendTestTransport) SendAttachment(_ context.Context, _ int64, _ string, _ bool) (string, error) {
	f.ordinaryCalls++
	return "invented-ordinary-fallback", nil
}

func (f *viewOnceSendTestTransport) SendViewOnceAttachment(
	ctx context.Context,
	threadID int64,
	path string,
	image bool,
	mode string,
) (viewOnceSendReceipt, error) {
	if f.viewOnceErr != nil {
		return viewOnceSendReceipt{}, f.viewOnceErr
	}
	jid, err := encryptedDirectJID(threadID)
	if err != nil {
		return viewOnceSendReceipt{}, err
	}
	if f.group {
		jid.Server = waTypes.GroupServer
	}
	return sendViewOnceAttachmentWithClientAndThumbnail(
		ctx, f.client, jid, path, image, mode,
		func(context.Context, encryptedMediaUploadClient, []byte) *waMediaTransport.WAMediaTransport_Ancillary_Thumbnail {
			f.thumbnailCalls++
			return nil
		},
	)
}

func newViewOnceSendTestApp(t *testing.T, threadType table.ThreadType) (*app, *viewOnceSendTestClient, *viewOnceSendTestTransport) {
	t.Helper()
	a := newTransferTestApp(t)
	a.cache.setSelfID(viewOnceTestSelfID)
	transferTestSetThread(a, viewOnceTestThreadID, viewOnceTestThreadID, threadType, "inbox", true)
	client := newViewOnceSendTestClient()
	transport := &viewOnceSendTestTransport{client: client}
	a.encrypted = transport
	return a, client, transport
}

func viewOnceSendTestFile(t *testing.T, name string, data []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestViewOnceSendRavenWireForms(t *testing.T) {
	for _, test := range []struct {
		name      string
		mode      string
		video     bool
		data      func(*testing.T) []byte
		imageFlag bool
		ephemeral waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType
	}{
		{name: "photo once", mode: "once", data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, imageFlag: true, ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE},
		{name: "photo replay", mode: "replay", data: func(t *testing.T) []byte { return regularTestImage(t, "jpeg") }, imageFlag: true, ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY},
		{name: "video once", mode: "once", video: true, data: func(t *testing.T) []byte { return mediaTestMP4("isom", 640, 360, 1000, 2500) }, ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE},
		{name: "video replay", mode: "replay", video: true, data: func(t *testing.T) []byte { return mediaTestMP4("isom", 320, 240, 1000, 1500) }, ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY},
	} {
		t.Run(test.name, func(t *testing.T) {
			a, client, transport := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
			path := viewOnceSendTestFile(t, "invented-wire-media.bin", test.data(t))
			if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, test.imageFlag, test.mode); err != nil {
				t.Fatal(err)
			}
			if len(client.uploads) != 1 || len(client.sends) != 1 || transport.ordinaryCalls != 0 {
				t.Fatalf("uploads/sends/ordinary = %d/%d/%d", len(client.uploads), len(client.sends), transport.ordinaryCalls)
			}
			call := client.sends[0]
			message, ok := call.message.(*waArmadilloApplication.Armadillo)
			if !ok {
				t.Fatalf("sent message type = %T", call.message)
			}
			content := message.GetPayload().GetContent()
			msgr, ok := content.GetContent().(*waArmadilloApplication.Armadillo_Content_RavenMessageMsgr)
			if !ok || msgr.RavenMessageMsgr == nil || content.GetRavenMessage() != nil {
				t.Fatalf("content is not RavenMessageMsgr: %#v", content.GetContent())
			}
			raven := msgr.RavenMessageMsgr
			if raven.GetEphemeralType() != test.ephemeral {
				t.Fatalf("ephemeral type = %v, want %v", raven.GetEphemeralType(), test.ephemeral)
			}
			if call.metadata == nil || !proto.Equal(call.metadata, &waMsgApplication.MessageApplication_Metadata{}) ||
				len(call.extra) != 1 || call.extra[0].ID == "" {
				t.Fatalf("metadata/extra = %#v / %#v", call.metadata, call.extra)
			}
			if _, err := strconv.ParseInt(string(call.extra[0].ID), 10, 64); err != nil {
				t.Fatalf("message ID does not use the ordinary numeric scheme: %q", call.extra[0].ID)
			}

			info, err := inspectMediaWithOptions(client.uploads[0].data, test.imageFlag, true)
			if err != nil {
				t.Fatal(err)
			}
			if test.video {
				ravenTransport, decodeErr := raven.DecodeVideoMessage()
				if decodeErr != nil {
					t.Fatal(decodeErr)
				}
				ordinary, buildErr := buildEncryptedMediaContent(info, filepath.Base(path), ravenTransport.GetIntegral().GetTransport(), client.uploadResponse)
				if buildErr != nil {
					t.Fatal(buildErr)
				}
				ordinaryTransport, decodeErr := ordinary.GetVideoMessage().Decode()
				if decodeErr != nil {
					t.Fatal(decodeErr)
				}
				if !proto.Equal(ravenTransport, ordinaryTransport) {
					t.Fatal("Raven and ordinary video transports differ")
				}
				if ravenTransport.GetAncillary().GetGifPlayback() || ravenTransport.GetIntegral().GetTransport().GetAncillary().GetMimetype() != "video/mp4" {
					t.Fatalf("unexpected Raven video transport: %#v", ravenTransport)
				}
			} else {
				ravenTransport, decodeErr := raven.DecodeImageMessage()
				if decodeErr != nil {
					t.Fatal(decodeErr)
				}
				ordinary, buildErr := buildEncryptedMediaContent(info, filepath.Base(path), ravenTransport.GetIntegral().GetTransport(), client.uploadResponse)
				if buildErr != nil {
					t.Fatal(buildErr)
				}
				ordinaryTransport, decodeErr := ordinary.GetImageMessage().Decode()
				if decodeErr != nil {
					t.Fatal(decodeErr)
				}
				if !proto.Equal(ravenTransport, ordinaryTransport) {
					t.Fatal("Raven and ordinary image transports differ")
				}
			}

			evt := viewOnceEvent(message, "invented-wire-decode", viewOnceTestClockMS)
			converted, media, err := convertEncryptedIncomingMessageWithSource(evt, "history")
			if err != nil {
				t.Fatal(err)
			}
			wantReceived := viewOnceReceivedLabel(test.mode == "replay", test.video)
			if converted.text != wantReceived || media != nil {
				t.Fatalf("received decode = %q/%#v, want %q/nil", converted.text, media, wantReceived)
			}
			evt.Info.IsFromMe = true
			evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
			converted, media, err = convertEncryptedIncomingMessageWithSource(evt, "history")
			if err != nil {
				t.Fatal(err)
			}
			wantSent := viewOnceSentLabel(test.mode == "replay", test.video)
			if converted.text != wantSent || media != nil {
				t.Fatalf("own decode = %q/%#v, want %q/nil", converted.text, media, wantSent)
			}

			messages := a.cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(string) bool { return true })
			if len(messages) != 1 || messages[0].Text != wantSent || messages[0].AttachmentID != "" {
				t.Fatalf("local record = %#v, want one text-only %q row", messages, wantSent)
			}
		})
	}
}

func TestViewOnceSendRefusalsHappenBeforeUpload(t *testing.T) {
	for _, test := range []struct {
		name      string
		mode      string
		image     bool
		data      func(*testing.T) []byte
		wantError string
	}{
		{name: "invalid mode", mode: "sometimes", image: true, data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, wantError: errViewOnceSendMode.Error()},
		{name: "GIF", mode: "once", image: true, data: func(t *testing.T) []byte { return regularTestImage(t, "gif") }, wantError: errViewOnceSendMediaType.Error()},
		{name: "document", mode: "once", data: func(t *testing.T) []byte { return []byte("invented document") }, wantError: errViewOnceSendMediaType.Error()},
		{name: "HEIC", mode: "once", data: func(t *testing.T) []byte { return mediaTestMP4("heic", 640, 360, 1000, 2500) }, wantError: errViewOnceSendMediaType.Error()},
		{name: "photo as document", mode: "replay", data: func(t *testing.T) []byte { return regularTestImage(t, "png") }, wantError: errViewOnceSendMediaType.Error()},
		{name: "invalid WebP", mode: "once", image: true, data: func(t *testing.T) []byte { return []byte("RIFF\x00\x00\x00\x00WEBPVP8L") }, wantError: errViewOnceSendMediaType.Error()},
	} {
		t.Run(test.name, func(t *testing.T) {
			a, client, transport := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
			path := viewOnceSendTestFile(t, "invented-refused-media.bin", test.data(t))
			err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, test.image, test.mode)
			if err == nil || err.Error() != test.wantError {
				t.Fatalf("error = %v, want %q", err, test.wantError)
			}
			if len(client.uploads) != 0 || len(client.sends) != 0 || transport.ordinaryCalls != 0 {
				t.Fatalf("refusal reached upload/send/fallback: %d/%d/%d", len(client.uploads), len(client.sends), transport.ordinaryCalls)
			}
			if messages := a.cache.messages(viewOnceTestThreadID); len(messages) != 0 {
				t.Fatalf("refusal created a local row: %#v", messages)
			}
		})
	}
}

func TestViewOnceSendRejectsUnencryptedAndNeverFallsBack(t *testing.T) {
	t.Run("unencrypted", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, viewOnceTestThreadID, viewOnceTestThreadID, table.ONE_TO_ONE, "inbox", false)
		client := newViewOnceSendTestClient()
		transport := &viewOnceSendTestTransport{client: client}
		a.encrypted = transport
		regularCalls := 0
		transferTestStubSender(t, func(context.Context, *messagix.Client, int64, string, bool) (string, error) {
			regularCalls++
			return "invented-regular-fallback", nil
		})
		path := viewOnceSendTestFile(t, "invented-unencrypted.png", regularTestImage(t, "png"))
		err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, "once")
		if err == nil || err.Error() != errViewOnceSendUnencrypted.Error() {
			t.Fatalf("error = %v", err)
		}
		if regularCalls != 0 || transport.ordinaryCalls != 0 || len(client.uploads) != 0 || len(client.sends) != 0 {
			t.Fatalf("unencrypted refusal used another path: regular=%d ordinary=%d uploads=%d sends=%d", regularCalls, transport.ordinaryCalls, len(client.uploads), len(client.sends))
		}
	})

	t.Run("send failure", func(t *testing.T) {
		a, client, transport := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
		client.sendErr = errors.New("invented send failure")
		path := viewOnceSendTestFile(t, "invented-send-failure.png", regularTestImage(t, "png"))
		if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, "once"); err == nil {
			t.Fatal("send failure unexpectedly succeeded")
		}
		if len(client.uploads) != 1 || len(client.sends) != 1 || transport.ordinaryCalls != 0 {
			t.Fatalf("failure used fallback: uploads=%d sends=%d ordinary=%d", len(client.uploads), len(client.sends), transport.ordinaryCalls)
		}
		if messages := a.cache.messages(viewOnceTestThreadID); len(messages) != 0 {
			t.Fatalf("failed send created a local row: %#v", messages)
		}
	})

	t.Run("transport without view once support", func(t *testing.T) {
		a := newTransferTestApp(t)
		transferTestSetThread(a, viewOnceTestThreadID, viewOnceTestThreadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
		ordinary := &transferTestEncrypted{sendID: "invented-ordinary"}
		a.encrypted = ordinary
		path := viewOnceSendTestFile(t, "invented-no-support.png", regularTestImage(t, "png"))
		if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, "once"); err == nil {
			t.Fatal("unsupported transport unexpectedly succeeded")
		}
		if len(ordinary.sendCalls) != 0 {
			t.Fatalf("unsupported view-once transport used ordinary send: %#v", ordinary.sendCalls)
		}
	})
}

func TestViewOnceSendWebPAndOrdinaryInspectorUnchanged(t *testing.T) {
	data := viewOnceSendTestWebPVP8L(7, 5)
	if got := detectMediaKind(data); got != mediaKindDocument {
		t.Fatalf("ordinary inspector accepted WebP: %v", got)
	}
	a, client, _ := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	path := viewOnceSendTestFile(t, "invented-image.webp", data)
	if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, "once"); err != nil {
		t.Fatal(err)
	}
	message := client.sends[0].message.(*waArmadilloApplication.Armadillo)
	raven := message.GetPayload().GetContent().GetRavenMessageMsgr()
	transport, err := raven.DecodeImageMessage()
	if err != nil {
		t.Fatal(err)
	}
	if transport.GetAncillary().GetWidth() != 7 || transport.GetAncillary().GetHeight() != 5 ||
		transport.GetIntegral().GetTransport().GetAncillary().GetMimetype() != "image/webp" {
		t.Fatalf("unexpected WebP transport: %#v", transport)
	}
}

func viewOnceSendTestWebPChunk(kind string, payload []byte) []byte {
	chunk := make([]byte, 8+len(payload)+len(payload)%2)
	copy(chunk[:4], kind)
	binary.LittleEndian.PutUint32(chunk[4:8], uint32(len(payload)))
	copy(chunk[8:], payload)
	return chunk
}

func viewOnceSendTestWebP(chunks ...[]byte) []byte {
	body := bytes.Join(chunks, nil)
	data := make([]byte, 12+len(body))
	copy(data[:4], "RIFF")
	binary.LittleEndian.PutUint32(data[4:8], uint32(4+len(body)))
	copy(data[8:12], "WEBP")
	copy(data[12:], body)
	return data
}

func viewOnceSendTestWebPVP8LPayload(width, height int) []byte {
	payload := make([]byte, 5)
	payload[0] = 0x2f
	packed := uint32(width-1) | uint32(height-1)<<14
	binary.LittleEndian.PutUint32(payload[1:5], packed)
	return payload
}

func viewOnceSendTestWebPVP8L(width, height int) []byte {
	return viewOnceSendTestWebP(viewOnceSendTestWebPChunk("VP8L", viewOnceSendTestWebPVP8LPayload(width, height)))
}

func TestViewOnceSendWebPConfigurations(t *testing.T) {
	lossy := make([]byte, 10)
	lossy[3], lossy[4], lossy[5] = 0x9d, 0x01, 0x2a
	binary.LittleEndian.PutUint16(lossy[6:8], 11)
	binary.LittleEndian.PutUint16(lossy[8:10], 13)
	width, height, err := parseWebPConfiguration(viewOnceSendTestWebP(viewOnceSendTestWebPChunk("VP8 ", lossy)))
	if err != nil || width != 11 || height != 13 {
		t.Fatalf("lossy WebP = %d/%d, %v", width, height, err)
	}
	extended := make([]byte, 10)
	extended[4], extended[5], extended[6] = 6, 0, 0
	extended[7], extended[8], extended[9] = 4, 0, 0
	data := viewOnceSendTestWebP(
		viewOnceSendTestWebPChunk("VP8X", extended),
		viewOnceSendTestWebPChunk("VP8L", viewOnceSendTestWebPVP8LPayload(2, 3)),
	)
	width, height, err = parseWebPConfiguration(data)
	if err != nil || width != 7 || height != 5 {
		t.Fatalf("extended WebP = %d/%d, %v", width, height, err)
	}
	valid := viewOnceSendTestWebPVP8L(7, 5)
	for length := 0; length < len(valid); length++ {
		_, _, _ = parseWebPConfiguration(valid[:length])
	}
}

func TestViewOnceSendOrdinaryMediaStructureUnchanged(t *testing.T) {
	client := newViewOnceSendTestClient()
	path := viewOnceSendTestFile(t, "invented-ordinary.png", regularTestImage(t, "png"))
	jid, _ := encryptedDirectJID(viewOnceTestThreadID)
	if _, err := sendEncryptedMedia(context.Background(), client, jid, path, true); err != nil {
		t.Fatal(err)
	}
	if len(client.sends) != 1 {
		t.Fatalf("send calls = %d", len(client.sends))
	}
	consumer, ok := client.sends[0].message.(*waConsumerApplication.ConsumerApplication)
	if !ok {
		t.Fatalf("ordinary message type = %T", client.sends[0].message)
	}
	actualImage := consumer.GetPayload().GetContent().GetImageMessage()
	if actualImage == nil {
		t.Fatal("ordinary image content changed")
	}
	decoded, err := actualImage.Decode()
	if err != nil {
		t.Fatal(err)
	}
	expectedImage := &waConsumerApplication.ConsumerApplication_ImageMessage{Caption: &waCommon.MessageText{}}
	if err = expectedImage.Set(&waMediaTransport.ImageTransport{
		Integral: &waMediaTransport.ImageTransport_Integral{Transport: decoded.GetIntegral().GetTransport()},
		Ancillary: &waMediaTransport.ImageTransport_Ancillary{
			Height: proto.Uint32(decoded.GetAncillary().GetHeight()),
			Width:  proto.Uint32(decoded.GetAncillary().GetWidth()),
		},
	}); err != nil {
		t.Fatal(err)
	}
	expected := &waConsumerApplication.ConsumerApplication{
		Payload: &waConsumerApplication.ConsumerApplication_Payload{
			Payload: &waConsumerApplication.ConsumerApplication_Payload_Content{
				Content: &waConsumerApplication.ConsumerApplication_Content{
					Content: &waConsumerApplication.ConsumerApplication_Content_ImageMessage{ImageMessage: expectedImage},
				},
			},
		},
		Metadata: nil,
	}
	actualBytes, err := proto.MarshalOptions{Deterministic: true}.Marshal(consumer)
	if err != nil {
		t.Fatal(err)
	}
	expectedBytes, err := proto.MarshalOptions{Deterministic: true}.Marshal(expected)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(actualBytes, expectedBytes) {
		t.Fatal("ordinary ConsumerApplication bytes changed")
	}
}

func TestViewOnceSendRequestModeJSON(t *testing.T) {
	for _, test := range []struct {
		name string
		json string
		want string
	}{
		{name: "absent", json: `{"op":"attach","id":"99","path":"/tmp/invented","image":true}`, want: ""},
		{name: "empty", json: `{"op":"attach","id":"99","path":"/tmp/invented","image":true,"view_once":""}`, want: ""},
		{name: "once", json: `{"op":"attach","id":"99","path":"/tmp/invented","image":true,"view_once":"once"}`, want: "once"},
		{name: "replay", json: `{"op":"attach","id":"99","path":"/tmp/invented","image":true,"view_once":"replay"}`, want: "replay"},
	} {
		t.Run(test.name, func(t *testing.T) {
			var req request
			if err := json.Unmarshal([]byte(test.json), &req); err != nil {
				t.Fatal(err)
			}
			if req.ViewOnce != test.want {
				t.Fatalf("view_once = %q, want %q", req.ViewOnce, test.want)
			}
		})
	}
	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)
	a := newApp()
	t.Cleanup(a.cancel)
	resp := a.handleRequest(context.Background(), request{Op: "attach", ID: "99", ViewOnce: "invalid"})
	if resp.Error != errViewOnceSendMode.Error() {
		t.Fatalf("invalid mode response = %#v", resp)
	}
	if lines := viewOnceSendTestLogLines(t, logPath); len(lines) != 1 || lines[0] != "kind=view_once_send reason=result=refused" {
		t.Fatalf("invalid mode log = %#v", lines)
	}
}

func viewOnceSendTestDeliver(t *testing.T, a *app, evt *events.FBMessage, history bool) error {
	t.Helper()
	if history {
		return a.dispatchEncryptedHistoryEvent(&encryptedClient{}, evt)
	}
	converted, media, err := convertEncryptedIncomingMessageWithSource(evt, "live")
	if err != nil {
		return err
	}
	a.handleEncryptedEvent(converted, media)
	return nil
}

func TestViewOnceSendEchoHistoryAndRekeyKeepOneTextRow(t *testing.T) {
	a, client, _ := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	path := viewOnceSendTestFile(t, "invented-echo.png", regularTestImage(t, "png"))
	if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, "once"); err != nil {
		t.Fatal(err)
	}
	message := client.sends[0].message
	evt := viewOnceEvent(message, "invented-confirmed-message", a.cache.currentTimestamp()+1)
	chat, _ := encryptedDirectJID(viewOnceTestThreadID)
	evt.Info.Chat = chat
	evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
	evt.Info.IsFromMe = true
	if err := viewOnceSendTestDeliver(t, a, evt, false); err != nil {
		t.Fatal(err)
	}
	if err := viewOnceSendTestDeliver(t, a, evt, true); err != nil {
		t.Fatal(err)
	}
	a.cache.putEncryptedHistoryMessageWithReplyMode(
		viewOnceTestThreadID, viewOnceTestSelfID, "invented-confirmed-message", viewOncePhotoLabel, viewOnceTestClockMS+1, "", false,
	)
	a.cache.putEncryptedMessageWithReply(
		viewOnceTestThreadID, viewOnceTestSelfID, "invented-confirmed-message", viewOncePhotoLabel, a.cache.currentTimestamp()+2, "",
	)
	messages := a.cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(string) bool { return true })
	if len(messages) != 1 || messages[0].Text != viewOncePhotoSentLabel || messages[0].AttachmentID != "" {
		t.Fatalf("echo/history produced duplicate or attachment rows: %#v", messages)
	}
	if !a.cache.markViewOnceSentOpened(viewOnceTestThreadID, "invented-confirmed-message", viewOnceTestSelfID) {
		t.Fatal("could not mark the sent photo opened")
	}
	if err := viewOnceSendTestDeliver(t, a, evt, false); err != nil {
		t.Fatal(err)
	}
	if err := viewOnceSendTestDeliver(t, a, evt, true); err != nil {
		t.Fatal(err)
	}
	messages = a.cache.messages(viewOnceTestThreadID)
	if len(messages) != 1 || messages[0].Text != viewOncePhotoSentOpenedLabel {
		t.Fatalf("re-read reopened the sent label: %#v", messages)
	}
	a.cache.mu.RLock()
	snippet := a.cache.threads[viewOnceTestThreadID].snippet
	a.cache.mu.RUnlock()
	if snippet != viewOncePhotoSentOpenedLabel {
		t.Fatalf("snippet = %q", snippet)
	}

	for _, test := range []struct {
		name         string
		localText    string
		incomingText string
		wantText     string
	}{
		{name: "sent", localText: viewOncePhotoSentLabel, wantText: viewOncePhotoSentLabel},
		{name: "already opened", localText: viewOncePhotoSentOpenedLabel, wantText: viewOncePhotoSentOpenedLabel},
		{name: "old received label", localText: viewOncePhotoSentLabel, incomingText: viewOncePhotoLabel, wantText: viewOncePhotoSentLabel},
	} {
		t.Run("rekey "+test.name, func(t *testing.T) {
			a, _, _ := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
			now := a.cache.currentTimestamp()
			a.cache.addOutgoing(viewOnceTestThreadID, "invented-local-id", "invented-offline-id", test.localText, now-100, true)
			incomingText := test.incomingText
			if incomingText == "" {
				incomingText = viewOncePhotoSentLabel
			}
			a.cache.putEncryptedMessageWithReply(
				viewOnceTestThreadID, viewOnceTestSelfID, "invented-confirmed-message", incomingText, now, "",
			)
			messages := a.cache.messages(viewOnceTestThreadID)
			if len(messages) != 1 || messages[0].ID != "invented-confirmed-message" || messages[0].Text != test.wantText {
				t.Fatalf("rekey produced %#v", messages)
			}
			a.cache.mu.RLock()
			localExists := a.cache.messagesByThread[viewOnceTestThreadID]["invented-local-id"] != nil
			stored := a.cache.messagesByThread[viewOnceTestThreadID]["invented-confirmed-message"]
			a.cache.mu.RUnlock()
			if localExists || stored == nil || stored.local {
				t.Fatalf("local row was not rekeyed: localExists=%t stored=%#v", localExists, stored)
			}
		})
	}
}

func TestViewOnceSendOwnPhoneRavenLabels(t *testing.T) {
	for _, test := range []struct {
		name      string
		ephemeral waArmadilloApplication.Armadillo_Content_RavenMessage_EphemeralType
		media     string
		want      string
	}{
		{name: "photo once", ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE, media: "image", want: viewOncePhotoSentLabel},
		{name: "video once", ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_VIEW_ONCE, media: "video", want: viewOnceVideoSentLabel},
		{name: "photo replay", ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY, media: "image", want: replayPhotoSentLabel},
		{name: "video replay", ephemeral: waArmadilloApplication.Armadillo_Content_RavenMessage_ALLOW_REPLAY, media: "video", want: replayVideoSentLabel},
	} {
		t.Run(test.name, func(t *testing.T) {
			a, _, _ := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
			raven := viewOnceRavenMedia(t, test.media, viewOnceCompleteFixture(test.media))
			raven.EphemeralType = test.ephemeral.Enum()
			message := viewOnceArmadilloApplication(viewOnceRavenContent(raven, true))
			evt := viewOnceEvent(message, "invented-phone-message", viewOnceTestClockMS)
			evt.Info.IsFromMe = true
			evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
			if err := viewOnceSendTestDeliver(t, a, evt, false); err != nil {
				t.Fatal(err)
			}
			messages := a.cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(string) bool { return true })
			if len(messages) != 1 || messages[0].Text != test.want || messages[0].AttachmentID != "" {
				t.Fatalf("own phone record = %#v, want %q", messages, test.want)
			}
		})
	}
}

func viewOnceSendTestPlayedEvent(t *testing.T, group bool, targetID string) *events.FBMessage {
	t.Helper()
	chat := viewOnceOpenFormChat(group)
	message, err := makeEncryptedViewOncePlayedMessage(chat, encryptedMessageTarget{
		messageID: targetID, senderID: viewOnceTestSelfID,
	}, viewOnceTestClockMS+1)
	if err != nil {
		t.Fatal(err)
	}
	evt := viewOnceEvent(message, "invented-played-notice", viewOnceTestClockMS+2)
	evt.Info.Chat = chat
	evt.Info.IsGroup = group
	sender := strconv.FormatInt(viewOnceTestThreadID, 10)
	if group {
		sender = "777777"
	}
	evt.Info.Sender = waTypes.NewJID(sender, waTypes.MessengerServer)
	return evt
}

func TestViewOnceSendPlayedNoticeMarksOpened(t *testing.T) {
	for _, test := range []struct {
		name   string
		group  bool
		idOnly bool
		label  string
		want   string
	}{
		{name: "direct photo", label: viewOncePhotoSentLabel, want: viewOncePhotoSentOpenedLabel},
		{name: "direct video", label: viewOnceVideoSentLabel, want: viewOnceVideoSentOpenedLabel},
		{name: "direct replay", label: replayPhotoSentLabel, want: replayPhotoSentOpenedLabel},
		{name: "direct replay video", label: replayVideoSentLabel, want: replayVideoSentOpenedLabel},
		{name: "group photo ID only", group: true, idOnly: true, label: viewOncePhotoSentLabel, want: viewOncePhotoSentOpenedLabel},
		{name: "group replay video", group: true, label: replayVideoSentLabel, want: replayVideoSentOpenedLabel},
	} {
		for _, history := range []bool{false, true} {
			source := "live"
			if history {
				source = "history"
			}
			t.Run(test.name+"/"+source, func(t *testing.T) {
				threadType := table.ENCRYPTED_OVER_WA_ONE_TO_ONE
				if test.group {
					threadType = table.ENCRYPTED_OVER_WA_GROUP
				}
				a, _, _ := newViewOnceSendTestApp(t, threadType)
				a.cache.addOutgoing(viewOnceTestThreadID, "invented-confirmed-message", "", test.label, a.cache.currentTimestamp(), false)
				evt := viewOnceSendTestPlayedEvent(t, test.group, "invented-confirmed-message")
				key := evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage().GetKey()
				if test.idOnly {
					key.RemoteJID = nil
					key.FromMe = nil
					key.Participant = nil
				}
				if !test.group || test.idOnly {
					if key.RemoteJID != nil || key.FromMe != nil || key.Participant != nil {
						t.Fatalf("PLAYED key has fields beyond ID: %#v", key)
					}
				}
				if err := viewOnceSendTestDeliver(t, a, evt, history); err != nil {
					t.Fatal(err)
				}
				messages := a.cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(string) bool { return true })
				if len(messages) != 1 || messages[0].Text != test.want || messages[0].AttachmentID != "" {
					t.Fatalf("opened record = %#v, want %q", messages, test.want)
				}
			})
		}
	}
}

func TestViewOnceSendPlayedNoticeRejectsForgedChanges(t *testing.T) {
	for _, test := range []struct {
		name           string
		group          bool
		targetID       string
		mutate         func(*events.FBMessage)
		wantConvertErr bool
	}{
		{name: "direct participant", targetID: "invented-confirmed-message", wantConvertErr: true, mutate: func(evt *events.FBMessage) {
			evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage().Key.Participant = proto.String("777777@msgr")
		}},
		{name: "key from me", targetID: "invented-confirmed-message", mutate: func(evt *events.FBMessage) {
			evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage().Key.FromMe = proto.Bool(true)
		}},
		{name: "forged event from me", targetID: "invented-confirmed-message", mutate: func(evt *events.FBMessage) {
			evt.Info.IsFromMe = true
		}},
		{name: "direct third sender", targetID: "invented-confirmed-message", mutate: func(evt *events.FBMessage) {
			evt.Info.Sender = waTypes.NewJID("777777", waTypes.MessengerServer)
		}},
		{name: "group wrong participant", group: true, targetID: "invented-confirmed-message", mutate: func(evt *events.FBMessage) {
			evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage().Key.Participant = proto.String("777777@msgr")
		}},
		{name: "self notice", targetID: "invented-confirmed-message", mutate: func(evt *events.FBMessage) {
			evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
			evt.Info.IsFromMe = true
		}},
		{name: "third message", targetID: "invented-third-message"},
		{name: "wrong chat", targetID: "invented-confirmed-message", wantConvertErr: true, mutate: func(evt *events.FBMessage) {
			other, _ := encryptedDirectJID(viewOnceTestThreadID + 1)
			evt.Info.Chat = other
			evt.Message.(*waArmadilloApplication.Armadillo).GetPayload().GetContent().GetRavenActionNotifMessage().Key.RemoteJID = proto.String(viewOnceOpenFormChat(false).String())
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			threadType := table.ENCRYPTED_OVER_WA_ONE_TO_ONE
			if test.group {
				threadType = table.ENCRYPTED_OVER_WA_GROUP
			}
			a, _, _ := newViewOnceSendTestApp(t, threadType)
			a.cache.addOutgoing(viewOnceTestThreadID, "invented-confirmed-message", "", viewOncePhotoSentLabel, a.cache.currentTimestamp(), false)
			targetID := test.targetID
			if targetID == "" {
				targetID = "invented-confirmed-message"
			}
			evt := viewOnceSendTestPlayedEvent(t, test.group, targetID)
			if test.mutate != nil {
				test.mutate(evt)
			}
			err := viewOnceSendTestDeliver(t, a, evt, false)
			if test.wantConvertErr && err == nil {
				t.Fatal("forged notification unexpectedly converted")
			}
			if !test.wantConvertErr && err != nil {
				t.Fatal(err)
			}
			messages := a.cache.messages(viewOnceTestThreadID)
			if len(messages) != 1 || messages[0].Text != viewOncePhotoSentLabel {
				t.Fatalf("forged notification changed the row: %#v", messages)
			}
		})
	}

	t.Run("another persons message", func(t *testing.T) {
		a, _, _ := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
		a.cache.putEncryptedMessage(viewOnceTestThreadID, viewOnceOpenSenderID, "invented-confirmed-message", viewOncePhotoLabel, viewOnceTestClockMS)
		evt := viewOnceSendTestPlayedEvent(t, false, "invented-confirmed-message")
		if err := viewOnceSendTestDeliver(t, a, evt, false); err != nil {
			t.Fatal(err)
		}
		messages := a.cache.messages(viewOnceTestThreadID)
		if len(messages) != 1 || messages[0].Text != viewOncePhotoLabel {
			t.Fatalf("third person changed another sender's row: %#v", messages)
		}
	})
}

func TestViewOnceSendDebugResults(t *testing.T) {
	for _, test := range []struct {
		name      string
		mode      string
		setup     func(*viewOnceSendTestClient)
		want      string
		wantError bool
	}{
		{name: "sent", mode: "once", want: "sent"},
		{name: "failed", mode: "once", setup: func(client *viewOnceSendTestClient) { client.sendErr = whatsmeow.ErrServerReturnedError }, want: "failed", wantError: true},
		{name: "unconfirmed", mode: "once", setup: func(client *viewOnceSendTestClient) { client.sendErr = errors.New("invented network failure") }, want: "unconfirmed", wantError: true},
		{name: "empty confirmation", mode: "once", setup: func(client *viewOnceSendTestClient) { client.sendResponse.ID = "" }, want: "unconfirmed", wantError: true},
		{name: "refused", mode: "invalid", want: "refused", wantError: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			logPath := filepath.Join(t.TempDir(), "debug.log")
			t.Setenv("M_TUI_DEBUG_LOG", logPath)
			a, client, _ := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
			if test.setup != nil {
				test.setup(client)
			}
			path := viewOnceSendTestFile(t, "invented-debug.png", regularTestImage(t, "png"))
			err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, test.mode)
			if (err != nil) != test.wantError {
				t.Fatalf("error = %v, wantError=%t", err, test.wantError)
			}
			lines := viewOnceSendTestLogLines(t, logPath)
			want := "kind=view_once_send reason=result=" + test.want
			if len(lines) != 1 || lines[0] != want {
				t.Fatalf("log lines = %#v, want %q", lines, want)
			}
		})
	}
}

func TestViewOnceSendOrdinaryAttachHasNoSendDebugLine(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)
	a, _, transport := newViewOnceSendTestApp(t, table.ENCRYPTED_OVER_WA_ONE_TO_ONE)
	path := viewOnceSendTestFile(t, "invented-ordinary.png", regularTestImage(t, "png"))
	if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, ""); err != nil {
		t.Fatal(err)
	}
	if transport.ordinaryCalls != 1 {
		t.Fatalf("ordinary calls = %d", transport.ordinaryCalls)
	}
	if lines := viewOnceSendTestLogLines(t, logPath); len(lines) != 0 {
		t.Fatalf("ordinary attach wrote view-once logs: %#v", lines)
	}
}

func TestViewOnceSendSecretsStayOutOfCacheAndLogs(t *testing.T) {
	configDir := cacheStoreTempConfig(t)
	cacheDir := t.TempDir()
	t.Setenv("XDG_CACHE_HOME", cacheDir)
	logPath := filepath.Join(cacheDir, "debug.log")
	t.Setenv("M_TUI_DEBUG_LOG", logPath)
	cache := newCacheStoreTestCache(t, viewOnceTestSelfID)
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache = cache
	a.started = true
	transferTestSetThread(a, viewOnceTestThreadID, viewOnceTestThreadID, table.ENCRYPTED_OVER_WA_ONE_TO_ONE, "inbox", true)
	client := newViewOnceSendTestClient()
	transport := &viewOnceSendTestTransport{client: client}
	a.encrypted = transport

	const fileName = "invented-secret-photo.jpeg"
	payloadSecret := []byte("invented-payload-secret-trailer")
	payload := append(regularTestImage(t, "jpeg"), payloadSecret...)
	path := viewOnceSendTestFile(t, fileName, payload)
	if err := a.attachWithViewOnce(context.Background(), viewOnceTestThreadID, path, true, "replay"); err != nil {
		t.Fatal(err)
	}
	message := client.sends[0].message
	evt := viewOnceEvent(message, "invented-confirmed-message", a.cache.currentTimestamp()+1)
	evt.Info.Sender = waTypes.NewJID(strconv.FormatInt(viewOnceTestSelfID, 10), waTypes.MessengerServer)
	evt.Info.IsFromMe = true
	if err := viewOnceSendTestDeliver(t, a, evt, false); err != nil {
		t.Fatal(err)
	}
	if err := viewOnceSendTestDeliver(t, a, evt, true); err != nil {
		t.Fatal(err)
	}
	played := viewOnceSendTestPlayedEvent(t, false, "invented-confirmed-message")
	if err := viewOnceSendTestDeliver(t, a, played, false); err != nil {
		t.Fatal(err)
	}
	messages := a.cache.messagesWithAttachmentChecker(viewOnceTestThreadID, func(string) bool { return true })
	if len(messages) != 1 || messages[0].Text != replayPhotoSentOpenedLabel || messages[0].AttachmentID != "" {
		t.Fatalf("unexpected persistent record: %#v", messages)
	}
	upload := client.uploadResponse
	cache.updateEncryptedAttachment(viewOnceTestThreadID, "invented-confirmed-message", &mediaRef{
		Name: fileName, Image: true, mediaType: whatsmeow.MediaImage, advertisedSize: uint64(len(payload)),
		integral: &waMediaTransport.WAMediaTransport_Integral{
			DirectPath: proto.String(upload.DirectPath), MediaKey: upload.MediaKey,
		},
	})
	cache.mu.RLock()
	attachmentCount := len(cache.encryptedAttachments)
	cache.mu.RUnlock()
	if attachmentCount != 0 {
		t.Fatalf("cached encrypted attachments = %d", attachmentCount)
	}
	cache.closeStore()

	secrets := [][]byte{
		[]byte(fileName), []byte(path), payload, payloadSecret,
		[]byte(upload.DirectPath), []byte(upload.ObjectID), upload.MediaKey,
		upload.FileSHA256, upload.FileEncSHA256, upload.StreamingSidecar,
		[]byte(base64.StdEncoding.EncodeToString(upload.MediaKey)),
		[]byte(hex.EncodeToString(upload.MediaKey)),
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
					t.Errorf("view-once secret found in %s", path)
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	lines := viewOnceSendTestLogLines(t, logPath)
	if len(lines) != 1 || lines[0] != "kind=view_once_send reason=result=sent" {
		t.Fatalf("unexpected send debug lines: %#v", lines)
	}
}

func viewOnceSendTestLogLines(t *testing.T, path string) []string {
	t.Helper()
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		t.Fatal(err)
	}
	var lines []string
	for _, line := range strings.Split(string(data), "\n") {
		if index := strings.Index(line, "kind=view_once_send"); index >= 0 {
			lines = append(lines, line[index:])
		}
	}
	return lines
}
