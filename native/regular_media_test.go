package main

import (
	"bytes"
	"context"
	"image"
	"image/color"
	"image/gif"
	"image/jpeg"
	"image/png"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"

	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

type regularRoundTripFunc func(*http.Request) (*http.Response, error)

func (fn regularRoundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return fn(req)
}

func regularTestImage(t *testing.T, format string) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, 2, 2))
	img.Set(0, 0, color.RGBA{R: 0xff, A: 0xff})
	var encoded bytes.Buffer
	var err error
	switch format {
	case "jpeg":
		err = jpeg.Encode(&encoded, img, nil)
	case "png":
		err = png.Encode(&encoded, img)
	case "gif":
		err = gif.Encode(&encoded, img, nil)
	default:
		t.Fatalf("unknown test image format %q", format)
	}
	if err != nil {
		t.Fatalf("encode %s: %v", format, err)
	}
	return encoded.Bytes()
}

func regularTestResponse(req *http.Request, status int, body string, contentLength int64) *http.Response {
	return &http.Response{
		StatusCode:    status,
		Header:        make(http.Header),
		Body:          io.NopCloser(strings.NewReader(body)),
		ContentLength: contentLength,
		Request:       req,
	}
}

func TestRegularImageMIME(t *testing.T) {
	for _, format := range []string{"jpeg", "png"} {
		t.Run(format, func(t *testing.T) {
			mimeType, err := regularImageMIME(regularTestImage(t, format))
			if err != nil {
				t.Fatalf("regularImageMIME: %v", err)
			}
			if mimeType != "image/"+format {
				t.Fatalf("got MIME %q, want image/%s", mimeType, format)
			}
		})
	}
	if _, err := regularImageMIME(regularTestImage(t, "gif")); err == nil {
		t.Fatal("expected GIF to be rejected")
	}
	truncated := regularTestImage(t, "png")[:20]
	if _, err := regularImageMIME(truncated); err == nil {
		t.Fatal("expected truncated PNG to be rejected")
	}
}

func TestRegularValidateDownloadedImage(t *testing.T) {
	for _, format := range []string{"jpeg", "png", "gif"} {
		if err := regularValidateDownloadedImage(regularTestImage(t, format)); err != nil {
			t.Errorf("valid %s was rejected: %v", format, err)
		}
	}
	if err := regularValidateDownloadedImage([]byte("not an image")); err == nil {
		t.Fatal("malformed image was accepted")
	}
}

func TestRegularReadUpload(t *testing.T) {
	t.Run("arbitrary document", func(t *testing.T) {
		filePath := filepath.Join(t.TempDir(), "report.txt")
		want := []byte("hello\x00world")
		if err := os.WriteFile(filePath, want, 0o600); err != nil {
			t.Fatal(err)
		}
		name, mimeType, data, err := regularReadUpload(filePath, false)
		if err != nil {
			t.Fatalf("regularReadUpload: %v", err)
		}
		if name != "report.txt" || mimeType == "" || !bytes.Equal(data, want) {
			t.Fatalf("unexpected upload metadata: name=%q MIME=%q data=%q", name, mimeType, data)
		}
	})
	t.Run("PNG image", func(t *testing.T) {
		filePath := filepath.Join(t.TempDir(), "image.png")
		want := regularTestImage(t, "png")
		if err := os.WriteFile(filePath, want, 0o600); err != nil {
			t.Fatal(err)
		}
		_, mimeType, data, err := regularReadUpload(filePath, true)
		if err != nil {
			t.Fatalf("regularReadUpload: %v", err)
		}
		if mimeType != "image/png" || !bytes.Equal(data, want) {
			t.Fatalf("unexpected image upload: MIME=%q", mimeType)
		}
	})
	t.Run("GIF rejected as image", func(t *testing.T) {
		filePath := filepath.Join(t.TempDir(), "image.gif")
		if err := os.WriteFile(filePath, regularTestImage(t, "gif"), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, _, _, err := regularReadUpload(filePath, true); err == nil {
			t.Fatal("expected GIF to be rejected")
		}
	})
	t.Run("directory rejected", func(t *testing.T) {
		if _, _, _, err := regularReadUpload(t.TempDir(), false); err == nil {
			t.Fatal("expected directory to be rejected")
		}
	})
	t.Run("oversized sparse file rejected", func(t *testing.T) {
		filePath := filepath.Join(t.TempDir(), "large.bin")
		file, err := os.Create(filePath)
		if err != nil {
			t.Fatal(err)
		}
		if err = file.Truncate(regularMaxFileSize + 1); err != nil {
			_ = file.Close()
			t.Fatal(err)
		}
		if err = file.Close(); err != nil {
			t.Fatal(err)
		}
		if _, _, _, err = regularReadUpload(filePath, false); err == nil {
			t.Fatal("expected oversized file to be rejected")
		}
	})
}

func TestRegularReadBounded(t *testing.T) {
	data, err := regularReadBounded(strings.NewReader("abc"), 3)
	if err != nil || string(data) != "abc" {
		t.Fatalf("bounded read at limit: data=%q err=%v", data, err)
	}
	if _, err = regularReadBounded(strings.NewReader("abcd"), 3); err == nil {
		t.Fatal("expected read over the limit to fail")
	}
}

func TestRegularSafeFilename(t *testing.T) {
	tests := []struct {
		input string
		want  string
	}{
		{input: "normal.txt", want: "normal.txt"},
		{input: "../etc/passwd", want: "passwd"},
		{input: `..\..\windows\report.pdf`, want: "report.pdf"},
		{input: "...hidden", want: "hidden"},
		{input: "bad\"\r\nname.txt", want: "bad___name.txt"},
		{input: "CON.txt", want: "_CON.txt"},
		{input: "", want: ""},
		{input: "..", want: ""},
	}
	for _, test := range tests {
		if got := regularSafeFilename(test.input); got != test.want {
			t.Errorf("regularSafeFilename(%q)=%q, want %q", test.input, got, test.want)
		}
	}
	longName := regularSafeFilename(strings.Repeat("é", 200))
	if len(longName) > regularMaxFilenameBytes || !utf8.ValidString(longName) {
		t.Fatalf("unsafe long filename: %d bytes, valid UTF-8=%v", len(longName), utf8.ValidString(longName))
	}
}

func TestRegularValidateMediaURL(t *testing.T) {
	tests := []struct {
		rawURL string
		wantOK bool
	}{
		{rawURL: "https://scontent.xx.fbcdn.net/v/image?sig=abc", wantOK: true},
		{rawURL: "https://fbcdn.net:443/document", wantOK: true},
		{rawURL: "https://www.facebook.com/document", wantOK: true},
		{rawURL: "https://www.messenger.com/document", wantOK: true},
		{rawURL: "http://scontent.xx.fbcdn.net/image", wantOK: false},
		{rawURL: "https://example.com/image", wantOK: false},
		{rawURL: "https://fbcdn.net.evil.example/image", wantOK: false},
		{rawURL: "https://user@scontent.xx.fbcdn.net/image", wantOK: false},
		{rawURL: "https://scontent.xx.fbcdn.net:8443/image", wantOK: false},
		{rawURL: "/relative/image", wantOK: false},
	}
	for _, test := range tests {
		parsed, err := url.Parse(test.rawURL)
		if err == nil {
			err = regularValidateMediaURL(parsed)
		}
		if test.wantOK && err != nil {
			t.Errorf("expected %q to be accepted: %v", test.rawURL, err)
		} else if !test.wantOK && err == nil {
			t.Errorf("expected %q to be rejected", test.rawURL)
		}
	}
}

func TestRegularCheckRedirect(t *testing.T) {
	trusted, _ := url.Parse("https://scontent.xx.fbcdn.net/final")
	if err := regularCheckRedirect(&http.Request{URL: trusted}, nil); err != nil {
		t.Fatalf("trusted redirect rejected: %v", err)
	}
	untrusted, _ := url.Parse("https://evil.example/final")
	if err := regularCheckRedirect(&http.Request{URL: untrusted}, nil); err == nil {
		t.Fatal("expected untrusted redirect to be rejected")
	}
	if err := regularCheckRedirect(&http.Request{URL: trusted}, make([]*http.Request, regularMaxRedirects)); err == nil {
		t.Fatal("expected redirect limit to be enforced")
	}
}

func TestRegularConfirmedMessageID(t *testing.T) {
	const otid = int64(42)
	tbl := &table.LSTable{LSReplaceOptimsiticMessage: []*table.LSReplaceOptimsiticMessage{
		{OfflineThreadingId: "41", MessageId: "mid.$wrong"},
		{OfflineThreadingId: "42", MessageId: "mid.$confirmed"},
	}}
	messageID, err := regularConfirmedMessageID(tbl, otid)
	if err != nil || messageID != "mid.$confirmed" {
		t.Fatalf("got message ID %q, err=%v", messageID, err)
	}
	if _, err = regularConfirmedMessageID(&table.LSTable{}, otid); err == nil {
		t.Fatal("expected missing confirmation to fail")
	}
	failed := &table.LSTable{LSMarkOptimisticMessageFailed: []*table.LSMarkOptimisticMessageFailed{
		{OTID: "42", Message: "rejected"},
	}}
	if _, err = regularConfirmedMessageID(failed, otid); err == nil || !strings.Contains(err.Error(), "rejected") {
		t.Fatalf("expected server rejection, got %v", err)
	}
	if _, err = regularConfirmedMessageID(nil, otid); err == nil {
		t.Fatal("expected nil response to fail")
	}
}

func TestRegularAttachments(t *testing.T) {
	blobImage := &table.LSInsertBlobAttachment{
		ThreadKey:           101,
		MessageId:           "m1",
		AttachmentFbid:      "blob-image",
		Filename:            "../photo.png",
		AttachmentType:      table.AttachmentTypeImage,
		PlayableUrl:         "https://scontent.xx.fbcdn.net/image",
		PlayableUrlMimeType: "image/png",
	}
	tbl := &table.LSTable{
		LSInsertBlobAttachment: []*table.LSInsertBlobAttachment{
			blobImage,
			{
				ThreadKey:      101,
				MessageId:      "m1",
				AttachmentFbid: "blob-image",
				Filename:       "../photo.png",
				AttachmentType: table.AttachmentTypeImage,
				PlayableUrl:    "https://scontent.xx.fbcdn.net/image",
			},
			{
				ThreadKey:      101,
				MessageId:      "m-video",
				AttachmentFbid: "video",
				AttachmentType: table.AttachmentTypeVideo,
				PlayableUrl:    "https://video.xx.fbcdn.net/video",
			},
			{
				ThreadKey:      101,
				MessageId:      "m-untrusted",
				AttachmentFbid: "untrusted",
				AttachmentType: table.AttachmentTypeFile,
				PlayableUrl:    "https://evil.example/file",
			},
		},
		LSInsertAttachment: []*table.LSInsertAttachment{
			{
				ThreadKey:      101,
				MessageId:      "m2",
				AttachmentFbid: "legacy-file",
				Filename:       `..\report.txt`,
				AttachmentType: table.AttachmentTypeFile,
				PlayableUrl:    "https://cdn.facebook.com/report",
			},
			{
				ThreadKey:      101,
				MessageId:      "m-encrypted",
				AttachmentFbid: "encrypted",
				AttachmentType: table.AttachmentTypeImage,
				DecryptionKey:  "secret",
				PlayableUrl:    "https://scontent.xx.fbcdn.net/encrypted",
			},
			{
				ThreadKey:        101,
				MessageId:        "m3",
				AttachmentFbid:   "legacy-image",
				AttachmentType:   table.AttachmentTypeImage,
				ImageUrl:         "https://scontent.xx.fbcdn.net/legacy-image",
				ImageUrlMimeType: "image/jpeg",
			},
			{
				ThreadKey:      101,
				MessageId:      "m-gif",
				AttachmentFbid: "gif",
				AttachmentType: table.AttachmentTypeAnimatedImage,
				PlayableUrl:    "https://scontent.xx.fbcdn.net/gif",
			},
		},
	}
	attachments := regularAttachments(tbl)
	if len(attachments) != 5 {
		t.Fatalf("got %d attachments, want 5: %+v", len(attachments), attachments)
	}
	if attachments[0].ThreadID != 101 || attachments[0].MessageID != "m1" ||
		attachments[0].Name != "photo.png" || !attachments[0].Image || attachments[0].Kind != "image" {
		t.Errorf("unexpected blob image conversion: %+v", attachments[0])
	}
	if attachments[1].MessageID != "m-video" || attachments[1].Kind != "video" {
		t.Errorf("unexpected video conversion: %+v", attachments[1])
	}
	if attachments[2].MessageID != "m2" || attachments[2].Name != "report.txt" || attachments[2].Image || attachments[2].Kind != "file" {
		t.Errorf("unexpected document conversion: %+v", attachments[2])
	}
	if attachments[3].MessageID != "m3" || attachments[3].Name != "image.jpg" || !attachments[3].Image || attachments[3].Kind != "image" {
		t.Errorf("unexpected legacy image conversion: %+v", attachments[3])
	}
	if attachments[4].MessageID != "m-gif" || attachments[4].Kind != "image" {
		t.Errorf("unexpected animated image conversion: %+v", attachments[4])
	}
	if regularAttachments(nil) != nil {
		t.Fatal("expected nil table to produce nil attachments")
	}
}

func TestRegularDownloadURL(t *testing.T) {
	t.Run("success", func(t *testing.T) {
		client := &http.Client{Transport: regularRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			return regularTestResponse(req, http.StatusOK, "abc", 3), nil
		})}
		data, err := regularDownloadURL(context.Background(), client, "https://scontent.xx.fbcdn.net/file", 3)
		if err != nil || string(data) != "abc" {
			t.Fatalf("download: data=%q err=%v", data, err)
		}
	})
	t.Run("declared size limit", func(t *testing.T) {
		client := &http.Client{Transport: regularRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			return regularTestResponse(req, http.StatusOK, "abcd", 4), nil
		})}
		if _, err := regularDownloadURL(context.Background(), client, "https://scontent.xx.fbcdn.net/file", 3); err == nil {
			t.Fatal("expected declared oversized response to fail")
		}
	})
	t.Run("streamed size limit", func(t *testing.T) {
		client := &http.Client{Transport: regularRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			return regularTestResponse(req, http.StatusOK, "abcd", -1), nil
		})}
		if _, err := regularDownloadURL(context.Background(), client, "https://scontent.xx.fbcdn.net/file", 3); err == nil {
			t.Fatal("expected streamed oversized response to fail")
		}
	})
	t.Run("HTTP status", func(t *testing.T) {
		client := &http.Client{Transport: regularRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			return regularTestResponse(req, http.StatusForbidden, "no", 2), nil
		})}
		if _, err := regularDownloadURL(context.Background(), client, "https://scontent.xx.fbcdn.net/file", 3); err == nil {
			t.Fatal("expected HTTP error status to fail")
		}
	})
	t.Run("untrusted initial URL", func(t *testing.T) {
		calls := 0
		client := &http.Client{Transport: regularRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			calls++
			return regularTestResponse(req, http.StatusOK, "no", 2), nil
		})}
		if _, err := regularDownloadURL(context.Background(), client, "https://evil.example/file", 3); err == nil {
			t.Fatal("expected untrusted URL to fail")
		}
		if calls != 0 {
			t.Fatalf("transport called %d times for untrusted URL", calls)
		}
	})
	t.Run("untrusted redirect", func(t *testing.T) {
		calls := 0
		client := &http.Client{
			CheckRedirect: regularCheckRedirect,
			Transport: regularRoundTripFunc(func(req *http.Request) (*http.Response, error) {
				calls++
				resp := regularTestResponse(req, http.StatusFound, "", 0)
				resp.Header.Set("Location", "https://evil.example/final")
				return resp, nil
			}),
		}
		if _, err := regularDownloadURL(context.Background(), client, "https://scontent.xx.fbcdn.net/start", 3); err == nil {
			t.Fatal("expected untrusted redirect to fail")
		}
		if calls != 1 {
			t.Fatalf("transport called %d times, want 1", calls)
		}
	})
	t.Run("trusted redirect", func(t *testing.T) {
		calls := 0
		client := &http.Client{
			CheckRedirect: regularCheckRedirect,
			Transport: regularRoundTripFunc(func(req *http.Request) (*http.Response, error) {
				calls++
				if req.URL.Path == "/start" {
					resp := regularTestResponse(req, http.StatusFound, "", 0)
					resp.Header.Set("Location", "https://scontent.xx.fbcdn.net/final")
					return resp, nil
				}
				return regularTestResponse(req, http.StatusOK, "ok", 2), nil
			}),
		}
		data, err := regularDownloadURL(context.Background(), client, "https://scontent.xx.fbcdn.net/start", 2)
		if err != nil || string(data) != "ok" || calls != 2 {
			t.Fatalf("trusted redirect: data=%q calls=%d err=%v", data, calls, err)
		}
	})
}
