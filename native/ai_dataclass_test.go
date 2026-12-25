package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"
	"unicode"

	"go.mau.fi/mautrix-meta/pkg/messagix/securehistory"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
	"go.mau.fi/whatsmeow/proto/waArmadilloXMA"
	"google.golang.org/protobuf/proto"
)

// aiTestJSON marshals a fixture document.
func aiTestJSON(t *testing.T, value any) string {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatalf("marshal ai fixture: %v", err)
	}
	return string(data)
}

func aiTestMarkdownPrimitive(text string) map[string]any {
	return map[string]any{"__typename": "GenAIMarkdownTextUXPrimitive", "text": text}
}

func aiTestSingleLayoutSection(primitive map[string]any) map[string]any {
	return map[string]any{"view_model": map[string]any{
		"__typename": "GenAISingleLayoutViewModel",
		"primitive":  primitive,
	}}
}

func aiTestMultiLayoutSection(primitives ...map[string]any) map[string]any {
	list := make([]any, 0, len(primitives))
	for _, primitive := range primitives {
		list = append(list, primitive)
	}
	return map[string]any{"view_model": map[string]any{
		"__typename": "GenAIVStackLayoutViewModel",
		"primitives": list,
	}}
}

func aiTestRichResponse(sections ...map[string]any) map[string]any {
	list := make([]any, 0, len(sections))
	for _, section := range sections {
		list = append(list, section)
	}
	return map[string]any{"sections": list}
}

// aiTestTextReply is a one-section rich response carrying one markdown text.
func aiTestTextReply(text string) map[string]any {
	return aiTestRichResponse(aiTestSingleLayoutSection(aiTestMarkdownPrimitive(text)))
}

func aiTestB64(raw string) string {
	return base64.StdEncoding.EncodeToString([]byte(raw))
}

func aiTestB64Gzip(t *testing.T, raw string) string {
	t.Helper()
	var buf bytes.Buffer
	writer := gzip.NewWriter(&buf)
	if _, err := writer.Write([]byte(raw)); err != nil {
		t.Fatalf("gzip fixture: %v", err)
	}
	if err := writer.Close(); err != nil {
		t.Fatalf("gzip fixture close: %v", err)
	}
	return base64.StdEncoding.EncodeToString(buf.Bytes())
}

// TestAIDataclassTextReplyFormats covers the encoding variants the dataclass
// string may use: plain JSON, nested wrappers, a JSON string inside JSON,
// base64 JSON and base64 gzip JSON, at the root and nested.
func TestAIDataclassTextReplyFormats(t *testing.T) {
	rrJSON := aiTestJSON(t, aiTestTextReply("Hello world"))

	t.Run("plain rich response at top level", func(t *testing.T) {
		if got := aiReplyTextFromDataclass(rrJSON); got != "Hello world" {
			t.Errorf("text = %q, want %q", got, "Hello world")
		}
	})

	t.Run("nested under several wrapper keys", func(t *testing.T) {
		doc := aiTestJSON(t, map[string]any{"outer": map[string]any{"inner": map[string]any{
			"payload": aiTestTextReply("Nested answer"),
		}}})
		if got := aiReplyTextFromDataclass(doc); got != "Nested answer" {
			t.Errorf("text = %q, want %q", got, "Nested answer")
		}
	})

	t.Run("first sections object in sorted key order wins", func(t *testing.T) {
		doc := aiTestJSON(t, map[string]any{
			"b": aiTestTextReply("Second key"),
			"a": aiTestTextReply("First key"),
		})
		if got := aiReplyTextFromDataclass(doc); got != "First key" {
			t.Errorf("text = %q, want %q", got, "First key")
		}
	})

	t.Run("sections object without text is skipped", func(t *testing.T) {
		doc := aiTestJSON(t, map[string]any{
			"a": map[string]any{"sections": []any{
				aiTestSingleLayoutSection(map[string]any{
					"__typename": "GenAIBotThinkingStatusPrimitive", "title": "Working",
				}),
			}},
			"b": aiTestTextReply("Real text"),
		})
		if got := aiReplyTextFromDataclass(doc); got != "Real text" {
			t.Errorf("text = %q, want %q", got, "Real text")
		}
	})

	t.Run("JSON string within JSON", func(t *testing.T) {
		doc := aiTestJSON(t, map[string]any{"payload": rrJSON})
		if got := aiReplyTextFromDataclass(doc); got != "Hello world" {
			t.Errorf("text = %q, want %q", got, "Hello world")
		}
	})

	t.Run("base64 JSON at the root", func(t *testing.T) {
		if got := aiReplyTextFromDataclass(aiTestB64(rrJSON)); got != "Hello world" {
			t.Errorf("text = %q, want %q", got, "Hello world")
		}
	})

	t.Run("base64 JSON nested, unpadded and URL alphabet", func(t *testing.T) {
		unpadded := strings.TrimRight(aiTestB64(rrJSON), "=")
		urlAlphabet := base64.URLEncoding.EncodeToString([]byte(rrJSON))
		for name, encoded := range map[string]string{"unpadded": unpadded, "url": urlAlphabet} {
			doc := aiTestJSON(t, map[string]any{"payload": encoded})
			if got := aiReplyTextFromDataclass(doc); got != "Hello world" {
				t.Errorf("%s: text = %q, want %q", name, got, "Hello world")
			}
		}
	})

	t.Run("base64 gzip JSON at the root and nested", func(t *testing.T) {
		encoded := aiTestB64Gzip(t, rrJSON)
		if got := aiReplyTextFromDataclass(encoded); got != "Hello world" {
			t.Errorf("root: text = %q, want %q", got, "Hello world")
		}
		doc := aiTestJSON(t, map[string]any{"payload": encoded})
		if got := aiReplyTextFromDataclass(doc); got != "Hello world" {
			t.Errorf("nested: text = %q, want %q", got, "Hello world")
		}
	})
}

// TestAIDataclassSectionsRendering covers multiple sections, tables, code
// blocks, repeated neighbouring blocks and Unicode text.
func TestAIDataclassSectionsRendering(t *testing.T) {
	tablePrimitive := map[string]any{
		"__typename": "GenATableUXPrimitive",
		"rows": []any{
			map[string]any{"cells": []string{"Name", "Value"}, "is_header": true},
			map[string]any{"cells": []string{"a", "b"}},
		},
	}
	codePrimitive := map[string]any{
		"__typename": "GenAICodeUXPrimitive",
		"language":   "go",
		"code_blocks": []any{
			map[string]any{"content": "fmt.Println()", "type": "DEFAULT"},
		},
	}

	t.Run("multiple sections with table and code", func(t *testing.T) {
		doc := aiTestJSON(t, aiTestRichResponse(
			aiTestMultiLayoutSection(aiTestMarkdownPrimitive("Line one"), codePrimitive, tablePrimitive),
			aiTestSingleLayoutSection(aiTestMarkdownPrimitive("Line two")),
		))
		want := "Line one\nfmt.Println()\nName | Value\na | b\n\nLine two"
		if got := aiReplyTextFromDataclass(doc); got != want {
			t.Errorf("text = %q, want %q", got, want)
		}
	})

	t.Run("repeated identical neighbouring block is skipped", func(t *testing.T) {
		doc := aiTestJSON(t, aiTestRichResponse(aiTestMultiLayoutSection(
			aiTestMarkdownPrimitive("Hello"),
			aiTestMarkdownPrimitive("Hello"),
			aiTestMarkdownPrimitive("World"),
		)))
		if got := aiReplyTextFromDataclass(doc); got != "Hello\nWorld" {
			t.Errorf("text = %q, want %q", got, "Hello\nWorld")
		}
	})

	t.Run("vietnamese diacritics and emoji survive", func(t *testing.T) {
		const want = "Xin chào! Đây là câu trả lời 🎉"
		doc := aiTestJSON(t, aiTestTextReply(want))
		if got := aiReplyTextFromDataclass(doc); got != want {
			t.Errorf("text = %q, want %q", got, want)
		}
	})

	t.Run("one bad section does not lose the rest", func(t *testing.T) {
		doc := aiTestJSON(t, map[string]any{"sections": []any{
			"not an object",
			aiTestSingleLayoutSection(aiTestMarkdownPrimitive("Surviving answer")),
		}})
		if got := aiReplyTextFromDataclass(doc); got != "Surviving answer" {
			t.Errorf("text = %q, want %q", got, "Surviving answer")
		}
	})
}

// TestAIDataclassNilAndUnknownPrimitives verifies that nil, missing and
// unknown primitives and view models never panic and never produce text.
func TestAIDataclassNilAndUnknownPrimitives(t *testing.T) {
	inputs := []string{
		`{"sections": null}`,
		`{"sections": {}}`,
		`{"sections": "not an array"}`,
		`{"sections": [null]}`,
		`{"sections": [{"view_model": null}]}`,
		`{"sections": [{"view_model": "not an object"}]}`,
		`{"sections": [{"view_model": {"__typename": "NoSuchViewModel"}}]}`,
		`{"sections": [{"view_model": {"__typename": "GenAISingleLayoutViewModel"}}]}`,
		`{"sections": [{"view_model": {"__typename": "GenAISingleLayoutViewModel", "primitive": null}}]}`,
		`{"sections": [{"view_model": {"__typename": "GenAISingleLayoutViewModel", "primitive": {"__typename": "NoSuchPrimitive"}}}]}`,
		`{"sections": [{"view_model": {"__typename": "GenAISingleLayoutViewModel", "primitive": {"__typename": "GenAIMarkdownTextUXPrimitive", "text": 123}}}]}`,
		`{"sections": [{"view_model": {"__typename": "GenAIVStackLayoutViewModel", "primitives": [null, {"__typename": "Nope"}]}}]}`,
		// A nil table row makes the library's own String method panic; the
		// renderer must recover and skip the block.
		`{"sections": [{"view_model": {"__typename": "GenAISingleLayoutViewModel", "primitive": {"__typename": "GenATableUXPrimitive", "rows": [null]}}}]}`,
	}
	for _, input := range inputs {
		if got := aiReplyTextFromDataclass(input); got != "" {
			t.Errorf("aiReplyTextFromDataclass(%s) = %q, want empty", input, got)
		}
		_ = aiDataclassShape(input)
	}
}

// TestAIDataclassStatusAndImageOnly replies: status primitives are progress,
// not answer; an image-only reply gets the fixed label.
func TestAIDataclassStatusAndImageOnly(t *testing.T) {
	t.Run("status only gives empty text", func(t *testing.T) {
		doc := aiTestJSON(t, aiTestRichResponse(aiTestMultiLayoutSection(
			map[string]any{"__typename": "GenAIBotThinkingStatusPrimitive", "title": "Thinking", "is_in_progress": true},
			map[string]any{"__typename": "GenAIBotProgressStatusPrimitive", "title": "Working"},
		)))
		if got := aiReplyTextFromDataclass(doc); got != "" {
			t.Errorf("text = %q, want empty", got)
		}
	})

	t.Run("image only gives the image label", func(t *testing.T) {
		for _, primitive := range []map[string]any{
			{"__typename": "GenAIImagePrimitive", "full_image": map[string]any{"url": "https://example.com/img.png"}},
			{"__typename": "GenAIImaginePrimitive", "imagine_type": "IMAGINE"},
		} {
			doc := aiTestJSON(t, aiTestRichResponse(aiTestSingleLayoutSection(primitive)))
			if got := aiReplyTextFromDataclass(doc); got != aiImageReplyLabel {
				t.Errorf("text = %q, want %q", got, aiImageReplyLabel)
			}
		}
	})

	t.Run("text wins over an image in another wrapper", func(t *testing.T) {
		doc := aiTestJSON(t, map[string]any{
			"a": aiTestRichResponse(aiTestSingleLayoutSection(map[string]any{"__typename": "GenAIImagePrimitive"})),
			"b": aiTestTextReply("Answer with image elsewhere"),
		})
		if got := aiReplyTextFromDataclass(doc); got != "Answer with image elsewhere" {
			t.Errorf("text = %q, want %q", got, "Answer with image elsewhere")
		}
	})
}

// TestAIDataclassFallbackKeys covers the plain-text fallback keys used when
// no sections object yields text.
func TestAIDataclassFallbackKeys(t *testing.T) {
	t.Run("nested message_text", func(t *testing.T) {
		doc := aiTestJSON(t, map[string]any{"wrapper": map[string]any{"message_text": "Plain fallback answer"}})
		if got := aiReplyTextFromDataclass(doc); got != "Plain fallback answer" {
			t.Errorf("text = %q, want %q", got, "Plain fallback answer")
		}
	})

	t.Run("misspelled key and markdown_text", func(t *testing.T) {
		for key, want := range map[string]string{
			"messasge_text_body": "Typo key answer",
			"markdown_text":      "Markdown fallback",
			"unified_response":   "Unified fallback",
		} {
			doc := aiTestJSON(t, map[string]any{key: want})
			if got := aiReplyTextFromDataclass(doc); got != want {
				t.Errorf("%s: text = %q, want %q", key, got, want)
			}
		}
	})

	t.Run("a value that is itself a document is not returned as text", func(t *testing.T) {
		// Long enough that its base64 form passes the 32-character minimum
		// for base64 detection.
		inner := aiTestJSON(t, map[string]any{"alpha": "one", "beta": "two", "gamma": "three"})
		doc := aiTestJSON(t, map[string]any{
			"unified_response": aiTestB64(inner),
			"message_text":     "Real fallback",
		})
		if got := aiReplyTextFromDataclass(doc); got != "Real fallback" {
			t.Errorf("text = %q, want %q", got, "Real fallback")
		}
	})
}

// TestAIDataclassLinks verifies inline link appending: usable URLs only, not
// already in the text, each URL once, at most five per reply.
func TestAIDataclassLinks(t *testing.T) {
	linkEntity := func(url string) map[string]any {
		return map[string]any{"key": "k", "metadata": map[string]any{
			"__typename": "GenAIInlineLinkItem", "url": url, "display_name": "link",
		}}
	}
	markdownWithLinks := func(text string, urls ...string) map[string]any {
		entities := make([]any, 0, len(urls))
		for _, url := range urls {
			entities = append(entities, linkEntity(url))
		}
		return map[string]any{
			"__typename": "GenAIMarkdownTextUXPrimitive", "text": text, "inline_entities": entities,
		}
	}

	t.Run("link appended on its own line", func(t *testing.T) {
		doc := aiTestJSON(t, aiTestRichResponse(aiTestSingleLayoutSection(
			markdownWithLinks("See details", "https://example.com/a"))))
		want := "See details\nhttps://example.com/a"
		if got := aiReplyTextFromDataclass(doc); got != want {
			t.Errorf("text = %q, want %q", got, want)
		}
	})

	t.Run("link already in the text is not appended", func(t *testing.T) {
		doc := aiTestJSON(t, aiTestRichResponse(aiTestSingleLayoutSection(
			markdownWithLinks("See https://example.com/a now", "https://example.com/a"))))
		want := "See https://example.com/a now"
		if got := aiReplyTextFromDataclass(doc); got != want {
			t.Errorf("text = %q, want %q", got, want)
		}
	})

	t.Run("each URL once and normalized", func(t *testing.T) {
		doc := aiTestJSON(t, aiTestRichResponse(aiTestMultiLayoutSection(
			markdownWithLinks("First", "https://example.com/a?fbclid=track&id=1", "https://example.com/a?fbclid=track&id=1"),
			markdownWithLinks("Second", "https://example.com/a?id=1"),
		)))
		want := "First\nhttps://example.com/a?id=1\nSecond"
		if got := aiReplyTextFromDataclass(doc); got != want {
			t.Errorf("text = %q, want %q", got, want)
		}
	})

	t.Run("unusable URLs are skipped", func(t *testing.T) {
		doc := aiTestJSON(t, aiTestRichResponse(aiTestSingleLayoutSection(
			markdownWithLinks("Text", "ftp://example.com/a", "not a url", "https://"))))
		if got := aiReplyTextFromDataclass(doc); got != "Text" {
			t.Errorf("text = %q, want %q", got, "Text")
		}
	})

	t.Run("at most five links per reply", func(t *testing.T) {
		urls := make([]string, 0, 8)
		for i := 0; i < 8; i++ {
			urls = append(urls, fmt.Sprintf("https://example.com/p%d", i))
		}
		doc := aiTestJSON(t, aiTestRichResponse(aiTestSingleLayoutSection(markdownWithLinks("Text", urls...))))
		got := aiReplyTextFromDataclass(doc)
		if count := strings.Count(got, "https://example.com/"); count != maxAiReplyLinks {
			t.Errorf("links in %q = %d, want %d", got, count, maxAiReplyLinks)
		}
	})
}

// TestAIDataclassMalformedInput covers empty, malformed, oversized and
// deeply nested input, none of which may panic or produce text.
func TestAIDataclassMalformedInput(t *testing.T) {
	rrJSON := aiTestJSON(t, aiTestTextReply("Deep answer"))

	deep := any(aiTestTextReply("Deep answer"))
	for i := 0; i < 15; i++ {
		deep = map[string]any{"a": deep}
	}

	wide := make([]any, 0, 25001)
	for i := 0; i < 25000; i++ {
		wide = append(wide, 0)
	}
	wide = append(wide, json.RawMessage(rrJSON))

	inputs := map[string]string{
		"empty":          "",
		"whitespace":     "   \n  ",
		"not json":       "this is not a document at all",
		"malformed json": "{not json",
		"huge":           strings.Repeat("x", maxAiDataclassBytes+1),
		"deeply nested":  aiTestJSON(t, deep),
		"node cap":       aiTestJSON(t, map[string]any{"items": wide}),
		"base64 garbage": aiTestB64(strings.Repeat("not json ", 10)),
	}
	for name, input := range inputs {
		if got := aiReplyTextFromDataclass(input); got != "" {
			t.Errorf("%s: text = %q, want empty", name, got)
		}
	}
}

// TestAIDataclassShape verifies the debug shape output: structure only,
// deterministic, and never any text, URL, ID or digit from the input.
func TestAIDataclassShape(t *testing.T) {
	innerDoc := aiTestJSON(t, map[string]any{"inner": map[string]any{"label": "SENTINEL_INNER_TEXT"}})
	doc := aiTestJSON(t, map[string]any{
		"content": map[string]any{
			"sections": []any{
				map[string]any{"view_model": map[string]any{
					"__typename": "GenAIVStackLayoutViewModel",
					"primitives": []any{
						map[string]any{"__typename": "GenAIMarkdownTextUXPrimitive", "text": "SENTINEL_ANSWER_TEXT"},
					},
				}},
			},
			"field2":      "SENTINEL_DIGIT_KEY",
			"record12345": "SENTINEL_ID_VALUE",
			"link":        "https://example.com/sentinel-path",
		},
		"payload": innerDoc,
	})

	shape := aiDataclassShape(doc)
	if shape != aiDataclassShape(doc) {
		t.Fatalf("shape is not deterministic:\n%s\n%s", shape, aiDataclassShape(doc))
	}
	for _, want := range []string{
		"json{", "content{}", "content.sections[]", "content.sections[].view_model{}",
		"__typename:GenAIVStackLayoutViewModel", "__typename:GenAIMarkdownTextUXPrimitive",
		"payload~json:string", "payload~json{}", "payload~json.inner{}",
	} {
		if !strings.Contains(shape, want) {
			t.Errorf("shape %q is missing %q", shape, want)
		}
	}
	for _, forbidden := range []string{
		"SENTINEL", "sentinel", "12345", "field2", "record12345", "example.com", " ", "\n", "\t",
	} {
		if strings.Contains(shape, forbidden) {
			t.Errorf("shape %q leaks %q", shape, forbidden)
		}
	}
	for _, r := range shape {
		if unicode.IsDigit(r) {
			t.Errorf("shape %q contains a digit %q", shape, string(r))
		}
	}
	if len(shape) > maxAiShapeBytes {
		t.Errorf("shape is %d bytes, cap is %d", len(shape), maxAiShapeBytes)
	}

	t.Run("non-JSON inputs", func(t *testing.T) {
		for input, want := range map[string]string{
			"":                              "empty",
			"   ":                           "empty",
			"hello world, this is not json": "not_json",
			aiTestB64("hello world hello world hello world"): "b64_unknown",
		} {
			if got := aiDataclassShape(input); got != want {
				t.Errorf("aiDataclassShape(%q) = %q, want %q", input, got, want)
			}
		}
	})

	t.Run("base64 roots are named by their encoding", func(t *testing.T) {
		rrJSON := aiTestJSON(t, aiTestTextReply("Shape answer"))
		if got := aiDataclassShape(aiTestB64(rrJSON)); !strings.HasPrefix(got, "b64json{") {
			t.Errorf("base64 shape = %q, want b64json prefix", got)
		}
		if got := aiDataclassShape(aiTestB64Gzip(t, rrJSON)); !strings.HasPrefix(got, "b64gzjson{") {
			t.Errorf("gzip shape = %q, want b64gzjson prefix", got)
		}
	})

	t.Run("nested base64 string carries a marker", func(t *testing.T) {
		rrJSON := aiTestJSON(t, aiTestTextReply("Marker answer"))
		doc := aiTestJSON(t, map[string]any{"payload": aiTestB64(rrJSON)})
		shape := aiDataclassShape(doc)
		if !strings.Contains(shape, "payload~b64json:string") || !strings.Contains(shape, "payload~b64json.sections[]") {
			t.Errorf("shape %q is missing the b64json marker paths", shape)
		}
		if strings.Contains(shape, "Marker answer") {
			t.Errorf("shape %q leaks text", shape)
		}
	})

	t.Run("output is capped", func(t *testing.T) {
		wide := make(map[string]any)
		for i := 0; i < 600; i++ {
			wide[fmt.Sprintf("k%c%c", 'a'+i/26, 'a'+i%26)] = "value"
		}
		shape := aiDataclassShape(aiTestJSON(t, wide))
		if len(shape) > maxAiShapeBytes {
			t.Errorf("shape is %d bytes, cap is %d", len(shape), maxAiShapeBytes)
		}
		if count := strings.Count(shape, ":string"); count > maxAiShapePaths {
			t.Errorf("shape has %d paths, cap is %d", count, maxAiShapePaths)
		}
		if !strings.HasSuffix(shape, "}") {
			t.Errorf("shape %q is not well formed", shape)
		}
	})
}

// TestAIDataclassEndToEndConversion runs a GEN_AI_RICH_RESPONSE XMA whose
// only readable content is the dataclass through the live converter, from
// Meta AI's own account and from a person's envelope.
func TestAIDataclassEndToEndConversion(t *testing.T) {
	dataclass := aiTestJSON(t, aiTestTextReply("Dataclass answer"))

	t.Run("from meta ai", func(t *testing.T) {
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t,
				metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
					func(content *waArmadilloXMA.ExtendedContentMessage) {
						content.XmaDataclass = proto.String(dataclass)
					})),
			metaAIMessengerID, "mid.$ai-dataclass", metaAITestBaseTime,
		)
		converted, _, err := convertEncryptedIncomingMessage(evt)
		if err != nil {
			t.Fatalf("conversion failed: %v", err)
		}
		if converted.text != "Dataclass answer" {
			t.Errorf("text = %q, want %q", converted.text, "Dataclass answer")
		}
	})

	t.Run("from a person envelope keeps the prefix", func(t *testing.T) {
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t,
				metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
					func(content *waArmadilloXMA.ExtendedContentMessage) {
						content.XmaDataclass = proto.String(dataclass)
					})),
			metaAITestPersonID, "mid.$ai-dataclass-person", metaAITestBaseTime,
		)
		converted, _, err := convertEncryptedIncomingMessage(evt)
		if err != nil {
			t.Fatalf("conversion failed: %v", err)
		}
		if converted.text != "Meta AI: Dataclass answer" {
			t.Errorf("text = %q, want %q", converted.text, "Meta AI: Dataclass answer")
		}
	})

	t.Run("cta link appended like the message text branch", func(t *testing.T) {
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t,
				metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
					func(content *waArmadilloXMA.ExtendedContentMessage) {
						content.XmaDataclass = proto.String(dataclass)
						content.Ctas = []*waArmadilloXMA.ExtendedContentMessage_CTA{
							{NativeURL: proto.String("https://example.com/cta")},
						}
					})),
			metaAIMessengerID, "mid.$ai-dataclass-cta", metaAITestBaseTime,
		)
		converted, _, err := convertEncryptedIncomingMessage(evt)
		if err != nil {
			t.Fatalf("conversion failed: %v", err)
		}
		want := "Dataclass answer\nhttps://example.com/cta"
		if converted.text != want {
			t.Errorf("text = %q, want %q", converted.text, want)
		}
	})

	t.Run("message text still wins over the dataclass", func(t *testing.T) {
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t,
				metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
					func(content *waArmadilloXMA.ExtendedContentMessage) {
						content.MessageText = proto.String("Plain message text")
						content.XmaDataclass = proto.String(dataclass)
					})),
			metaAIMessengerID, "mid.$ai-dataclass-both", metaAITestBaseTime,
		)
		converted, _, err := convertEncryptedIncomingMessage(evt)
		if err != nil {
			t.Fatalf("conversion failed: %v", err)
		}
		if converted.text != "Plain message text" {
			t.Errorf("text = %q, want %q", converted.text, "Plain message text")
		}
	})
}

// TestAIDataclassDebugLogLine verifies the opt-in ai_dataclass log line: it
// appears only when M_TUI_DEBUG_LOG is set, and carries structure without
// content.
func TestAIDataclassDebugLogLine(t *testing.T) {
	dataclass := aiTestJSON(t, aiTestTextReply("SENTINEL_LOG_ANSWER"))

	t.Run("enabled writes structure without content", func(t *testing.T) {
		logPath := t.TempDir() + "/debug.log"
		t.Setenv("M_TUI_DEBUG_LOG", logPath)
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t,
				metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
					func(content *waArmadilloXMA.ExtendedContentMessage) {
						content.XmaDataclass = proto.String(dataclass)
					})),
			metaAIMessengerID, "mid.$ai-dataclass-log", metaAITestBaseTime,
		)
		if _, _, err := convertEncryptedIncomingMessageWithSource(evt, "live"); err != nil {
			t.Fatalf("conversion failed: %v", err)
		}
		data, err := os.ReadFile(logPath)
		if err != nil {
			t.Fatalf("read debug log: %v", err)
		}
		logged := string(data)
		for _, want := range []string{"kind=ai_dataclass", "source=live", "text_found=true", "shape=", "sections[]"} {
			if !strings.Contains(logged, want) {
				t.Errorf("debug log is missing %q:\n%s", want, logged)
			}
		}
		if strings.Contains(logged, "SENTINEL_LOG_ANSWER") {
			t.Errorf("debug log leaks dataclass text:\n%s", logged)
		}
	})

	t.Run("unset writes nothing", func(t *testing.T) {
		metaAITestUnsetDebugLog(t)
		logPath := t.TempDir() + "/debug.log"
		evt := metaAITestLiveEvent(t,
			metaAITestArmadilloApplication(t,
				metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
					func(content *waArmadilloXMA.ExtendedContentMessage) {
						content.XmaDataclass = proto.String(dataclass)
					})),
			metaAIMessengerID, "mid.$ai-dataclass-log-quiet", metaAITestBaseTime,
		)
		if _, _, err := convertEncryptedIncomingMessageWithSource(evt, "history"); err != nil {
			t.Fatalf("conversion failed: %v", err)
		}
		if _, err := os.Stat(logPath); !os.IsNotExist(err) {
			t.Errorf("debug log %q was created while M_TUI_DEBUG_LOG was unset", logPath)
		}
	})
}

// TestAIPlaceholderUpgradeOnHistoryReRead verifies that a reply saved as the
// fallback label is upgraded when a history re-read delivers readable text,
// keeping its identity, reactions and reply target.
func TestAIPlaceholderUpgradeOnHistoryReRead(t *testing.T) {
	a, _ := metaAITestApp(t)
	const messageID = "mid.$ai-upgrade"

	first := metaAITestLiveEvent(t,
		metaAITestArmadilloApplication(t,
			metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE, nil)),
		metaAIMessengerID, messageID, metaAITestBaseTime,
	)
	if err := metaAITestDispatchHistory(t, a, first); err != nil {
		t.Fatalf("first history dispatch failed: %v", err)
	}
	if got := metaAITestMessage(t, a, messageID); got.Text != metaAIReplyFallbackLabel {
		t.Fatalf("seed text = %q, want %q", got.Text, metaAIReplyFallbackLabel)
	}

	// A reaction and a reply target must survive the upgrade.
	if !a.cache.applyEncryptedReaction(metaAITestThreadID, metaAITestPersonID, messageID, "👍", metaAITestBaseTime+10) {
		t.Fatal("reaction was not applied to the placeholder message")
	}

	dataclass := aiTestJSON(t, aiTestTextReply("Upgraded answer"))
	second := metaAITestLiveEvent(t,
		metaAITestArmadilloApplication(t,
			metaAITestXMAArmadillo(waArmadilloXMA.ExtendedContentMessage_GEN_AI_RICH_RESPONSE,
				func(content *waArmadilloXMA.ExtendedContentMessage) {
					content.XmaDataclass = proto.String(dataclass)
				})),
		metaAIMessengerID, messageID, metaAITestBaseTime,
	)
	if err := metaAITestDispatchHistory(t, a, second); err != nil {
		t.Fatalf("second history dispatch failed: %v", err)
	}

	got := metaAITestMessage(t, a, messageID)
	if got.Text != "Upgraded answer" {
		t.Errorf("text after re-read = %q, want %q", got.Text, "Upgraded answer")
	}
	if rows := metaAITestMessages(t, a); len(rows) != 1 {
		t.Fatalf("rows = %d, want 1 (the upgrade must not duplicate the message)", len(rows))
	}
	cached, ok := historyTestCachedMessage(a, metaAITestThreadID, messageID)
	if !ok {
		t.Fatal("upgraded message is not cached")
	}
	if len(cached.reactions) != 1 {
		t.Errorf("reactions after upgrade = %v, want the original reaction kept", cached.reactions)
	}

	// A third read with the same text changes nothing.
	if err := metaAITestDispatchHistory(t, a, second); err != nil {
		t.Fatalf("third history dispatch failed: %v", err)
	}
	if got = metaAITestMessage(t, a, messageID); got.Text != "Upgraded answer" {
		t.Errorf("text after third read = %q, want %q", got.Text, "Upgraded answer")
	}
}

// TestAIPlaceholderUpgradeUnit covers the narrow upgrade conditions in
// putEncryptedHistoryMessageWithReplyMode directly.
func TestAIPlaceholderUpgradeUnit(t *testing.T) {
	const threadID = metaAITestThreadID

	put := func(t *testing.T, a *app, senderID int64, id, text string, timestamp int64, replyTo string) bool {
		t.Helper()
		return a.cache.putEncryptedHistoryMessageWithReplyMode(threadID, senderID, id, text, timestamp, replyTo, false)
	}

	t.Run("placeholder replaced, identity kept", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		if !put(t, a, metaAIMessengerID, "m1", metaAIReplyFallbackLabel, 1000, "quoted-1") {
			t.Fatal("placeholder was not stored")
		}
		if !put(t, a, metaAIMessengerID, "m1", "Real answer", 1000, "") {
			t.Fatal("upgrade was not applied")
		}
		cached, ok := historyTestCachedMessage(a, threadID, "m1")
		if !ok || cached.text != "Real answer" {
			t.Fatalf("cached = %+v, want upgraded text", cached)
		}
		if cached.replyTo != "quoted-1" {
			t.Errorf("replyTo = %q, want %q kept", cached.replyTo, "quoted-1")
		}
		if snippet := metaAITestSnippet(t, a); snippet != "Real answer" {
			t.Errorf("snippet = %q, want the upgraded text", snippet)
		}
	})

	t.Run("unsupported label placeholder also upgrades", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		put(t, a, metaAIMessengerID, "m2", unsupportedMessageLabel, 1000, "")
		if !put(t, a, metaAIMessengerID, "m2", "Real answer", 1000, "") {
			t.Fatal("upgrade was not applied")
		}
		if cached, _ := historyTestCachedMessage(a, threadID, "m2"); cached.text != "Real answer" {
			t.Errorf("text = %q, want %q", cached.text, "Real answer")
		}
	})

	t.Run("normal text is never replaced", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		put(t, a, metaAIMessengerID, "m3", "Normal text", 1000, "")
		if put(t, a, metaAIMessengerID, "m3", "Other text", 1000, "") {
			t.Fatal("normal text was replaced")
		}
		if cached, _ := historyTestCachedMessage(a, threadID, "m3"); cached.text != "Normal text" {
			t.Errorf("text = %q, want %q untouched", cached.text, "Normal text")
		}
	})

	t.Run("another sender's message is not replaced", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		put(t, a, metaAIMessengerID, "m4", metaAIReplyFallbackLabel, 1000, "")
		if put(t, a, metaAITestPersonID, "m4", "Real answer", 1000, "") {
			t.Fatal("another sender's message was replaced")
		}
		if cached, _ := historyTestCachedMessage(a, threadID, "m4"); cached.text != metaAIReplyFallbackLabel {
			t.Errorf("text = %q, want the label untouched", cached.text)
		}
	})

	t.Run("unsent message is not replaced", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		put(t, a, metaAIMessengerID, "m5", metaAIReplyFallbackLabel, 1000, "")
		a.cache.mu.Lock()
		a.cache.messagesByThread[threadID]["m5"].unsent = true
		a.cache.mu.Unlock()
		if put(t, a, metaAIMessengerID, "m5", "Real answer", 1000, "") {
			t.Fatal("unsent message was replaced")
		}
		if cached, _ := historyTestCachedMessage(a, threadID, "m5"); cached.text != metaAIReplyFallbackLabel {
			t.Errorf("text = %q, want the label untouched", cached.text)
		}
	})

	t.Run("a label never replaces a label", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		put(t, a, metaAIMessengerID, "m6", metaAIReplyFallbackLabel, 1000, "")
		if put(t, a, metaAIMessengerID, "m6", unsupportedMessageLabel, 1000, "") {
			t.Fatal("a label replaced a label")
		}
		if cached, _ := historyTestCachedMessage(a, threadID, "m6"); cached.text != metaAIReplyFallbackLabel {
			t.Errorf("text = %q, want the original label", cached.text)
		}
	})

	t.Run("snippet of a newer message is kept", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		put(t, a, metaAIMessengerID, "m7", metaAIReplyFallbackLabel, 1000, "")
		put(t, a, metaAITestPersonID, "m8", "Newer message", 2000, "")
		if !put(t, a, metaAIMessengerID, "m7", "Real answer", 1000, "") {
			t.Fatal("upgrade was not applied")
		}
		if snippet := metaAITestSnippet(t, a); snippet != "Newer message" {
			t.Errorf("snippet = %q, want the newer message kept", snippet)
		}
	})

	t.Run("attachment logic still runs after an upgrade", func(t *testing.T) {
		a, _ := metaAITestApp(t)
		put(t, a, metaAIMessengerID, "m9", metaAIReplyFallbackLabel, 1000, "")
		ref := cacheStoreTestMediaRef()
		ref.objectID = "object-id-1"
		ref.serverMediaType = "application/octet-stream"
		if !a.cache.putEncryptedHistoryMessageWithReplyMode(threadID, metaAIMessengerID, "m9", "Real answer", 1000, "", false, ref) {
			t.Fatal("upgrade with media was not applied")
		}
		if cached, _ := historyTestCachedMessage(a, threadID, "m9"); cached.text != "Real answer" {
			t.Errorf("text = %q, want %q", cached.text, "Real answer")
		}
		key := encryptedAttachmentKey{threadID: threadID, messageID: "m9"}
		a.cache.mu.RLock()
		_, hasAttachment := a.cache.encryptedAttachments[key]
		a.cache.mu.RUnlock()
		if !hasAttachment {
			t.Error("attachment was not stored after the upgrade")
		}
	})
}

// TestAIPlaceholderUpgradeSurvivesStoreRoundTrip verifies the upgraded text
// persists through saving and reopening the store.
func TestAIPlaceholderUpgradeSurvivesStoreRoundTrip(t *testing.T) {
	cacheStoreTempConfig(t)
	const (
		userID   = int64(999)
		threadID = int64(12345)
	)
	const messageID = "mid.$store-upgrade"

	open := func(t *testing.T) *messageCache {
		t.Helper()
		cache := newMessageCache()
		cache.reset(userID)
		cache.openStore(userID)
		if cache.store == nil {
			t.Fatal("cache store did not open")
		}
		return cache
	}

	cache := open(t)
	cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: threadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})
	if !cache.putEncryptedHistoryMessageWithReplyMode(threadID, metaAIMessengerID, messageID, metaAIReplyFallbackLabel, 1000, "", false) {
		t.Fatal("placeholder was not stored")
	}
	cache.closeStore()

	// Reopen: the placeholder is still there and can be upgraded.
	cache = open(t)
	defer cache.closeStore()
	cached, ok := historyTestCachedMessage(&app{cache: cache}, threadID, messageID)
	if !ok || cached.text != metaAIReplyFallbackLabel {
		t.Fatalf("reopened message = %+v, want the placeholder", cached)
	}
	if !cache.putEncryptedHistoryMessageWithReplyMode(threadID, metaAIMessengerID, messageID, "Stored answer", 1000, "", false) {
		t.Fatal("upgrade after reopen was not applied")
	}
	cache.closeStore()

	// Reopen again: the upgraded text survived saving.
	cache = open(t)
	defer cache.closeStore()
	cached, ok = historyTestCachedMessage(&app{cache: cache}, threadID, messageID)
	if !ok || cached.text != "Stored answer" {
		t.Fatalf("reopened message = %+v, want the upgraded text to survive", cached)
	}
}

// aiDataclassStoreCatchupApp returns an app whose cache is backed by a real
// store in a temporary config directory, with the history scaffolding faked.
func aiDataclassStoreCatchupApp(t *testing.T, threadID int64, fetcher encryptedHistoryFetcher) (*app, threadSnapshot) {
	t.Helper()
	cacheStoreTempConfig(t)
	const userID = int64(999)
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache.reset(userID)
	a.cache.openStore(userID)
	if a.cache.store == nil {
		t.Fatal("cache store did not open")
	}
	t.Cleanup(a.cache.closeStore)
	a.cache.ingest(&table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
		ThreadKey: threadID, ThreadType: table.ENCRYPTED_OVER_WA_ONE_TO_ONE, FolderName: "inbox",
	}}})
	thread, ok := a.cache.thread(threadID)
	if !ok {
		t.Fatalf("test thread %d was not cached", threadID)
	}
	a.mu.Lock()
	a.started = true
	a.encrypted = &encryptedClient{}
	a.mu.Unlock()
	a.historyFetcher = func() encryptedHistoryFetcher { return fetcher }
	a.historyDeviceLoader = func(userID int64) (*securehistory.Device, error) {
		return &securehistory.Device{ID: "ai-dataclass-test-device"}, nil
	}
	a.catchupDeviceSaver = func(userID int64, device *securehistory.Device) error { return nil }
	return a, thread
}

// TestAICatchupMarkerVersionTwo covers the marker cases of the schema
// version bump: a completed marker of the previous version restarts, a
// half-finished marker of an older version loses its cursor on load and
// restarts from the newest page, and an in-progress marker of the current
// pass resumes.
func TestAICatchupMarkerVersionTwo(t *testing.T) {
	const threadID = int64(12345)

	seed := func(t *testing.T, a *app) {
		t.Helper()
		a.cache.putEncryptedMessage(threadID, 67890, "seed-old", "old message", 1000)
	}

	t.Run("completed previous version marker restarts", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := aiDataclassStoreCatchupApp(t, threadID, fetcher)
		seed(t, a)
		// A completed marker of the previous schema version.
		a.cache.setCatchupMarker(threadID, catchupMarker{version: catchupSchemaVersion - 1})
		a.cache.closeStore()
		a.cache.openStore(999)
		if marker := a.cache.catchupMarkerFor(threadID); marker.version != catchupSchemaVersion-1 ||
			marker.nextBefore != 0 || marker.pagesDone != 0 {
			t.Fatalf("marker after reload = %+v, want the completed previous-version marker", marker)
		}

		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			switch {
			case call.timestampMS > catchupTestArchivePageTimestampLimit:
				return catchupTestPage(t, 8000, true,
					catchupTestTextMessage(t, "mid.$v2-newest", 9000, "newest page message")), nil
			case call.timestampMS == 8000:
				return catchupTestPage(t, 5000, false,
					catchupTestTextMessage(t, "mid.$v2-restart", 7000, "restarted page message")), nil
			}
			return nil, fmt.Errorf("unexpected fetch at %d", call.timestampMS)
		})

		if err := a.readHistory(context.Background(), thread); err != nil {
			t.Fatalf("readHistory failed: %v", err)
		}
		marker := catchupTestWaitIdle(t, a, threadID)
		if marker.version != catchupSchemaVersion {
			t.Fatalf("marker version = %d, want %d", marker.version, catchupSchemaVersion)
		}
		calls := fetcher.snapshotCalls()
		if len(calls) != 2 || calls[1].timestampMS != 8000 {
			t.Fatalf("fetches = %v, want the newest page plus one restarted catch-up page", calls)
		}
		if _, ok := historyTestCachedMessage(a, threadID, "mid.$v2-restart"); !ok {
			t.Error("the restarted catch-up did not recover its page")
		}
	})

	t.Run("half-finished older marker restarts from the newest page", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := aiDataclassStoreCatchupApp(t, threadID, fetcher)
		seed(t, a)
		// A half-finished marker written by the previous release: version 0
		// with a cursor. It must not skip the newer pages.
		a.cache.setCatchupMarker(threadID, catchupMarker{version: 0, nextBefore: 5000, pagesDone: 2})
		a.cache.closeStore()
		a.cache.openStore(999)
		if marker := a.cache.catchupMarkerFor(threadID); marker.nextBefore != 0 || marker.pagesDone != 0 {
			t.Fatalf("marker after reload = %+v, want the stale cursor dropped", marker)
		}

		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			switch {
			case call.timestampMS > catchupTestArchivePageTimestampLimit:
				return catchupTestPage(t, 8000, true,
					catchupTestTextMessage(t, "mid.$v2b-newest", 9000, "newest page message")), nil
			case call.timestampMS == 8000:
				return catchupTestPage(t, 5000, false,
					catchupTestTextMessage(t, "mid.$v2b-page", 7000, "page two message")), nil
			}
			return nil, fmt.Errorf("unexpected fetch at %d", call.timestampMS)
		})

		if err := a.readHistory(context.Background(), thread); err != nil {
			t.Fatalf("readHistory failed: %v", err)
		}
		marker := catchupTestWaitIdle(t, a, threadID)
		if marker.version != catchupSchemaVersion {
			t.Fatalf("marker version = %d, want %d", marker.version, catchupSchemaVersion)
		}
		calls := fetcher.snapshotCalls()
		if len(calls) != 2 || calls[1].timestampMS != 8000 {
			t.Fatalf("fetches = %v, want a restart from the newest page, not the stale 5000 cursor", calls)
		}
		for _, call := range calls {
			if call.timestampMS == 5000 {
				t.Fatalf("fetches = %v, the stale cursor was resumed", calls)
			}
		}
	})

	t.Run("in-progress current marker resumes", func(t *testing.T) {
		fetcher := &catchupTestFetcher{}
		a, thread := aiDataclassStoreCatchupApp(t, threadID, fetcher)
		seed(t, a)
		// An in-progress marker of the current pass: the previous schema
		// version with a live cursor.
		a.cache.setCatchupMarker(threadID, catchupMarker{
			version: catchupSchemaVersion - 1, nextBefore: 8000, pagesDone: 1,
		})
		a.cache.closeStore()
		a.cache.openStore(999)
		if marker := a.cache.catchupMarkerFor(threadID); marker.nextBefore != 8000 || marker.pagesDone != 1 {
			t.Fatalf("marker after reload = %+v, want the in-progress cursor kept", marker)
		}

		fetcher.setHandler(func(ctx context.Context, call catchupTestFetchCall) (*securehistory.MessageRange, error) {
			switch {
			case call.timestampMS > catchupTestArchivePageTimestampLimit:
				return catchupTestPage(t, 9000, true,
					catchupTestTextMessage(t, "mid.$v2c-newest", 9500, "newest page message")), nil
			case call.timestampMS == 8000:
				return catchupTestPage(t, 5000, false,
					catchupTestTextMessage(t, "mid.$v2c-resumed", 7000, "resumed page message")), nil
			}
			return nil, fmt.Errorf("unexpected fetch at %d", call.timestampMS)
		})

		if err := a.readHistory(context.Background(), thread); err != nil {
			t.Fatalf("readHistory failed: %v", err)
		}
		marker := catchupTestWaitIdle(t, a, threadID)
		if marker.version != catchupSchemaVersion {
			t.Fatalf("marker version = %d, want %d", marker.version, catchupSchemaVersion)
		}
		calls := fetcher.snapshotCalls()
		if len(calls) != 2 || calls[1].timestampMS != 8000 {
			t.Fatalf("fetches = %v, want a resume from the persisted 8000 cursor", calls)
		}
		if _, ok := historyTestCachedMessage(a, threadID, "mid.$v2c-resumed"); !ok {
			t.Error("the resumed catch-up did not recover its page")
		}
	})
}
