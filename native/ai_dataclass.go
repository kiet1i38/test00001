package main

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"io"
	"reflect"
	"regexp"
	"sort"
	"strings"

	"go.mau.fi/whatsmeow/types/richresponse"
)

const (
	// maxAiDataclassBytes bounds the raw dataclass string and any decompressed
	// document derived from it.
	maxAiDataclassBytes = 1 << 20
	// maxAiDataclassDepth and maxAiDataclassNodes bound the recursive search.
	maxAiDataclassDepth = 12
	maxAiDataclassNodes = 20000
	// maxAiReplyRunes caps the displayed reply text.
	maxAiReplyRunes = 20000
	// maxAiReplyLinks caps the inline links appended to one reply.
	maxAiReplyLinks = 5

	aiImageReplyLabel = "[Meta AI image: open in Messenger]"
)

// aiEmbeddedKind identifies how a string carries an encoded document.
type aiEmbeddedKind int

const (
	aiEmbeddedNone aiEmbeddedKind = iota
	aiEmbeddedJSON
	aiEmbeddedB64JSON
	aiEmbeddedB64GZJSON
)

// aiFallbackTextKeys are the exact keys searched for a plain-text fallback
// when no sections object yields text. The misspelled key is intentional: it
// is one of the keys the server actually uses.
var aiFallbackTextKeys = []string{"unified_response", "message_text", "messasge_text_body", "markdown_text"}

// aiIsBase64String reports whether s is long enough and alphabet-pure to be
// worth a base64 decode attempt. Both the standard and the URL alphabet are
// accepted, padded or not.
func aiIsBase64String(s string) bool {
	if len(s) < 32 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case c >= 'A' && c <= 'Z', c >= 'a' && c <= 'z', c >= '0' && c <= '9',
			c == '+', c == '/', c == '-', c == '_', c == '=':
		default:
			return false
		}
	}
	return true
}

// aiBase64Decode tries the standard and URL alphabets, padded and unpadded.
func aiBase64Decode(s string) ([]byte, error) {
	var err error
	for _, encoding := range []*base64.Encoding{
		base64.StdEncoding, base64.RawStdEncoding, base64.URLEncoding, base64.RawURLEncoding,
	} {
		var data []byte
		if data, err = encoding.DecodeString(s); err == nil {
			return data, nil
		}
	}
	return nil, err
}

// aiGunzipJSON decompresses gzip data, capping the output at
// maxAiDataclassBytes, and parses it as JSON.
func aiGunzipJSON(data []byte) (any, bool) {
	if len(data) < 2 || data[0] != 0x1f || data[1] != 0x8b {
		return nil, false
	}
	reader, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return nil, false
	}
	defer reader.Close()
	decompressed, err := io.ReadAll(io.LimitReader(reader, maxAiDataclassBytes+1))
	if err != nil || len(decompressed) > maxAiDataclassBytes {
		return nil, false
	}
	var value any
	if json.Unmarshal(decompressed, &value) != nil {
		return nil, false
	}
	return value, true
}

// aiDecodeEmbeddedDocument decodes a string that itself carries a document:
// JSON text (trimmed, starting with { or [), base64 of JSON, or base64 of
// gzip of JSON. Base64 is only attempted on strings that pass
// aiIsBase64String.
func aiDecodeEmbeddedDocument(raw string) (any, aiEmbeddedKind) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, aiEmbeddedNone
	}
	if trimmed[0] == '{' || trimmed[0] == '[' {
		var value any
		if json.Unmarshal([]byte(trimmed), &value) == nil {
			return value, aiEmbeddedJSON
		}
		return nil, aiEmbeddedNone
	}
	if !aiIsBase64String(trimmed) {
		return nil, aiEmbeddedNone
	}
	data, err := aiBase64Decode(trimmed)
	if err != nil {
		return nil, aiEmbeddedNone
	}
	var value any
	if json.Unmarshal(data, &value) == nil {
		return value, aiEmbeddedB64JSON
	}
	if doc, ok := aiGunzipJSON(data); ok {
		return doc, aiEmbeddedB64GZJSON
	}
	return nil, aiEmbeddedNone
}

// aiParseDataclassRoot parses the raw dataclass string itself. Unlike nested
// strings, the root may be any JSON value, and it may also be base64 (of JSON
// or of gzip of JSON).
func aiParseDataclassRoot(raw string) (any, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, false
	}
	var value any
	if json.Unmarshal([]byte(trimmed), &value) == nil {
		return value, true
	}
	doc, kind := aiDecodeEmbeddedDocument(trimmed)
	if kind == aiEmbeddedB64JSON || kind == aiEmbeddedB64GZJSON {
		return doc, true
	}
	return nil, false
}

func aiSortedKeys(object map[string]any) []string {
	keys := make([]string, 0, len(object))
	for key := range object {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

// aiPrimitiveNil reports whether a Primitive interface value is nil, including
// a typed nil pointer. The richresponse decoders can leave nil values in
// containers, and the library's own String methods panic on them.
func aiPrimitiveNil(primitive richresponse.Primitive) bool {
	if primitive == nil {
		return true
	}
	value := reflect.ValueOf(primitive)
	return value.Kind() == reflect.Ptr && value.IsNil()
}

// aiPrimitiveString calls String on a single primitive, never on a view model,
// and recovers from any panic inside the library's renderers (for example a
// nil table row).
func aiPrimitiveString(primitive richresponse.Primitive) (text string) {
	defer func() {
		if recover() != nil {
			text = ""
		}
	}()
	if aiPrimitiveNil(primitive) {
		return ""
	}
	return primitive.String()
}

// aiViewModelPrimitives returns the primitives of a view model, nil-checking
// the model itself and recovering from library panics.
func aiViewModelPrimitives(model richresponse.ViewModel) (primitives []richresponse.Primitive) {
	defer func() {
		if recover() != nil {
			primitives = nil
		}
	}()
	if model == nil {
		return nil
	}
	value := reflect.ValueOf(model)
	if value.Kind() == reflect.Ptr && value.IsNil() {
		return nil
	}
	return model.GetPrimitives()
}

// aiReplyRenderer accumulates the display blocks of one dataclass reply. It is
// shared across the whole recursive search so that link deduplication, the
// link cap and the repeated-block skip apply to the reply as a whole.
type aiReplyRenderer struct {
	sawImage   bool
	linksAdded map[string]struct{}
	linksCount int
	textSoFar  strings.Builder
	prevBlock  string
	havePrev   bool
	sections   [][]string
	current    []string
}

// renderSectionsObject renders an object that carries a "sections" array.
// The whole object is re-marshaled and unmarshaled into
// richresponse.RichResponse first; when that fails, each section is decoded
// on its own so one bad section does not lose the rest. It returns "" when
// the object has no usable sections array or nothing readable.
func (r *aiReplyRenderer) renderSectionsObject(object map[string]any) string {
	sectionsValue, ok := object["sections"]
	if !ok {
		return ""
	}
	sections, ok := sectionsValue.([]any)
	if !ok || len(sections) == 0 {
		return ""
	}
	if data, err := json.Marshal(object); err == nil {
		var response richresponse.RichResponse
		if json.Unmarshal(data, &response) == nil {
			r.renderContainers(response.Sections)
			return r.joinSections()
		}
	}
	for _, sectionRaw := range sections {
		sectionData, err := json.Marshal(sectionRaw)
		if err != nil {
			continue
		}
		var container richresponse.ViewModelContainer
		if json.Unmarshal(sectionData, &container) != nil {
			continue
		}
		r.beginSection()
		r.renderViewModel(container.Model)
		r.endSection()
	}
	return r.joinSections()
}

func (r *aiReplyRenderer) renderContainers(containers []richresponse.ViewModelContainer) {
	for _, container := range containers {
		r.beginSection()
		r.renderViewModel(container.Model)
		r.endSection()
	}
}

func (r *aiReplyRenderer) renderViewModel(model richresponse.ViewModel) {
	for _, primitive := range aiViewModelPrimitives(model) {
		r.addPrimitive(primitive)
	}
}

func (r *aiReplyRenderer) beginSection() {
	r.current = nil
}

func (r *aiReplyRenderer) endSection() {
	if len(r.current) > 0 {
		r.sections = append(r.sections, r.current)
	}
	r.current = nil
}

// joinSections joins blocks inside a section with a single newline and
// sections that both have text with a blank line.
func (r *aiReplyRenderer) joinSections() string {
	texts := make([]string, 0, len(r.sections))
	for _, blocks := range r.sections {
		if len(blocks) == 0 {
			continue
		}
		texts = append(texts, strings.Join(blocks, "\n"))
	}
	return strings.Join(texts, "\n\n")
}

// addPrimitive renders one primitive. Status primitives are skipped because
// they are progress, not answer; image primitives only mark that the reply
// contains an image.
func (r *aiReplyRenderer) addPrimitive(primitive richresponse.Primitive) {
	if aiPrimitiveNil(primitive) {
		return
	}
	switch typed := primitive.(type) {
	case *richresponse.GenAIBotThinkingStatusPrimitive:
		// Also covers the GenAIBotProgressStatusPrimitive alias.
		return
	case *richresponse.GenAIImaginePrimitive:
		r.sawImage = true
		return
	case *richresponse.GenAIImagePrimitive:
		r.sawImage = true
		return
	case *richresponse.GenAIMarkdownTextUXPrimitive:
		r.addMarkdownPrimitive(typed)
	default:
		r.addBlock(aiPrimitiveString(primitive))
	}
}

// addMarkdownPrimitive renders a markdown text primitive and appends usable
// inline link URLs that are not already present in the text.
func (r *aiReplyRenderer) addMarkdownPrimitive(primitive *richresponse.GenAIMarkdownTextUXPrimitive) {
	if primitive == nil {
		return
	}
	text := aiPrimitiveString(primitive)
	var links []string
	for _, entity := range primitive.InlineEntities {
		item, ok := entity.Metadata.(*richresponse.GenAIInlineLinkItem)
		if !ok || item == nil {
			continue
		}
		url := normalizeXMALink(item.URL)
		if url == "" {
			continue
		}
		if _, duplicate := r.linksAdded[url]; duplicate {
			continue
		}
		if r.linksCount+len(links) >= maxAiReplyLinks {
			break
		}
		if xmaURLInText(r.textSoFar.String(), url) || xmaURLInText(text, url) ||
			xmaURLInText(strings.Join(links, "\n"), url) {
			continue
		}
		links = append(links, url)
	}
	block := text
	for _, url := range links {
		block += "\n" + url
	}
	if r.addBlock(block) {
		for _, url := range links {
			r.linksAdded[url] = struct{}{}
			r.linksCount++
		}
	}
}

// addBlock sanitizes and keeps one block, skipping empty blocks and a block
// identical to its neighbour. It reports whether the block was kept.
func (r *aiReplyRenderer) addBlock(raw string) bool {
	text := strings.TrimSpace(sanitizeXMAText(raw))
	if text == "" {
		return false
	}
	if r.havePrev && text == r.prevBlock {
		return false
	}
	r.current = append(r.current, text)
	r.prevBlock = text
	r.havePrev = true
	if r.textSoFar.Len() > 0 {
		r.textSoFar.WriteString("\n")
	}
	r.textSoFar.WriteString(text)
	return true
}

// aiDataclassSearch walks a decoded dataclass document with a depth and node
// budget.
type aiDataclassSearch struct {
	nodes    int
	renderer *aiReplyRenderer
}

// findSectionsText returns the text of the first object (in deterministic
// sorted-key order) whose "sections" array renders non-empty text. Strings
// that themselves carry an encoded document are decoded and searched too.
func (s *aiDataclassSearch) findSectionsText(value any, depth int) string {
	if depth > maxAiDataclassDepth || s.nodes >= maxAiDataclassNodes {
		return ""
	}
	s.nodes++
	switch typed := value.(type) {
	case map[string]any:
		if text := s.renderer.renderSectionsObject(typed); text != "" {
			return text
		}
		for _, key := range aiSortedKeys(typed) {
			if text := s.findSectionsText(typed[key], depth+1); text != "" {
				return text
			}
		}
	case []any:
		for _, item := range typed {
			if text := s.findSectionsText(item, depth+1); text != "" {
				return text
			}
		}
	case string:
		if doc, kind := aiDecodeEmbeddedDocument(typed); kind != aiEmbeddedNone {
			return s.findSectionsText(doc, depth+1)
		}
	}
	return ""
}

// findFallbackText returns the first non-empty plain string under one of the
// exact fallback keys, searching recursively with the same caps. A value that
// is itself an encoded document is never returned as text, but the document
// inside it is still searched.
func (s *aiDataclassSearch) findFallbackText(value any, depth int) string {
	if depth > maxAiDataclassDepth || s.nodes >= maxAiDataclassNodes {
		return ""
	}
	s.nodes++
	switch typed := value.(type) {
	case map[string]any:
		for _, key := range aiFallbackTextKeys {
			str, ok := typed[key].(string)
			if !ok || strings.TrimSpace(str) == "" {
				continue
			}
			if _, kind := aiDecodeEmbeddedDocument(str); kind != aiEmbeddedNone {
				continue
			}
			return str
		}
		for _, key := range aiSortedKeys(typed) {
			if text := s.findFallbackText(typed[key], depth+1); text != "" {
				return text
			}
		}
	case []any:
		for _, item := range typed {
			if text := s.findFallbackText(item, depth+1); text != "" {
				return text
			}
		}
	case string:
		if doc, kind := aiDecodeEmbeddedDocument(typed); kind != aiEmbeddedNone {
			return s.findFallbackText(doc, depth+1)
		}
	}
	return ""
}

// aiReplyTextFromDataclass extracts display text from a raw XmaDataclass
// string of a Meta AI reply. It returns "" when nothing readable is found and
// never panics. The outer wrapper is unknown, so the decoded document is
// searched recursively for a richresponse "sections" object; when none yields
// text, a small set of exact plain-text keys is tried, and an image-only
// reply gets a fixed label.
func aiReplyTextFromDataclass(raw string) (result string) {
	defer func() {
		if recover() != nil {
			result = ""
		}
	}()
	if len(raw) > maxAiDataclassBytes {
		return ""
	}
	root, ok := aiParseDataclassRoot(raw)
	if !ok {
		return ""
	}

	renderer := &aiReplyRenderer{linksAdded: make(map[string]struct{})}
	search := &aiDataclassSearch{renderer: renderer}
	switch text := search.findSectionsText(root, 0); {
	case text != "":
		result = text
	case renderer.sawImage:
		result = aiImageReplyLabel
	default:
		// A fresh search with its own node budget for the fallback keys.
		fallback := &aiDataclassSearch{renderer: renderer}
		result = fallback.findFallbackText(root, 0)
	}

	result = strings.TrimSpace(sanitizeXMAText(result))
	runes := []rune(result)
	if len(runes) > maxAiReplyRunes {
		result = string(runes[:maxAiReplyRunes])
	}
	return result
}

const (
	maxAiShapePaths = 200
	maxAiShapeBytes = 6000
)

var (
	// aiShapeKeyPattern allows only digit-free identifier-like key names in
	// the shape output; anything else is written as "?".
	aiShapeKeyPattern = regexp.MustCompile(`^[A-Za-z_][A-Za-z_]{0,39}$`)
	// aiShapeTypeNamePattern is the only value ever written to the shape: the
	// value of a "__typename" key, and only when it is plain letters.
	aiShapeTypeNamePattern = regexp.MustCompile(`^[A-Za-z]{1,60}$`)
)

// aiShapeWriter collects unique shape entries under a path and byte budget.
type aiShapeWriter struct {
	entries []string
	seen    map[string]struct{}
	budget  int
	nodes   int
	full    bool
}

func (w *aiShapeWriter) emit(entry string) {
	if w.full || len(w.entries) >= maxAiShapePaths {
		w.full = true
		return
	}
	if _, duplicate := w.seen[entry]; duplicate {
		return
	}
	// Charge one extra byte for the separating comma so the assembled output
	// stays within maxAiShapeBytes including the root brackets.
	if len(entry)+1 > w.budget {
		w.full = true
		return
	}
	w.budget -= len(entry) + 1
	w.seen[entry] = struct{}{}
	w.entries = append(w.entries, entry)
}

// aiShapeChildPath appends one sanitized key segment to a path.
func aiShapeChildPath(path, key string) string {
	segment := "?"
	if aiShapeKeyPattern.MatchString(key) {
		segment = key
	}
	if path == "" {
		return segment
	}
	return path + "." + segment
}

// aiShapeTypeName returns the only value the shape ever writes: a __typename
// value made of plain letters, or "?".
func aiShapeTypeName(value string) string {
	if aiShapeTypeNamePattern.MatchString(value) {
		return value
	}
	return "?"
}

// walk emits the structure of value. The root container does not get its own
// entry (the caller wraps the entry list in the root's brackets); every other
// object, array and scalar does. Strings that carry an encoded document add a
// "~json", "~b64json" or "~b64gzjson" marker to their path and are walked
// into. No value, length, number or text is ever written.
func (w *aiShapeWriter) walk(value any, path string, depth int, isRoot bool) {
	if w.full || depth > maxAiDataclassDepth || w.nodes >= maxAiDataclassNodes {
		return
	}
	w.nodes++
	switch typed := value.(type) {
	case map[string]any:
		if !isRoot {
			w.emit(path + "{}")
		}
		for _, key := range aiSortedKeys(typed) {
			childPath := aiShapeChildPath(path, key)
			if key == "__typename" {
				if str, ok := typed[key].(string); ok {
					w.emit(childPath + ":" + aiShapeTypeName(str))
					continue
				}
			}
			w.walk(typed[key], childPath, depth+1, false)
		}
	case []any:
		if !isRoot {
			w.emit(path + "[]")
		}
		for _, item := range typed {
			w.walk(item, path+"[]", depth+1, false)
		}
	case string:
		if doc, kind := aiDecodeEmbeddedDocument(typed); kind != aiEmbeddedNone {
			marker := "~json"
			switch kind {
			case aiEmbeddedB64JSON:
				marker = "~b64json"
			case aiEmbeddedB64GZJSON:
				marker = "~b64gzjson"
			}
			w.emit(path + marker + ":string")
			w.walk(doc, path+marker, depth+1, false)
		} else {
			w.emit(path + ":string")
		}
	case float64:
		w.emit(path + ":number")
	case bool:
		w.emit(path + ":bool")
	case nil:
		w.emit(path + ":null")
	}
}

// aiDataclassShape reduces a raw dataclass string to its structure only, for
// the opt-in debug log: a deterministic comma-separated list of unique key
// paths with value kinds, wrapped in the root container's brackets, for
// example "json{content{},content.sections[],content.sections[].view_model{},text:string}".
// Key names are written only when they match aiShapeKeyPattern (no digits),
// otherwise "?"; the single exception is a "__typename" value made of plain
// letters. No other value, length, number, ID or text is ever written, and
// the output contains no spaces or newlines. Non-JSON input yields only
// "empty", "not_json" or "b64_unknown".
func aiDataclassShape(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "empty"
	}
	value, rootName, status := aiShapeRootDocument(trimmed)
	switch status {
	case aiShapeNotJSON:
		return "not_json"
	case aiShapeB64Unknown:
		return "b64_unknown"
	}

	switch typed := value.(type) {
	case map[string]any:
		writer := &aiShapeWriter{seen: make(map[string]struct{}), budget: maxAiShapeBytes - len(rootName) - 2}
		writer.walk(typed, "", 0, true)
		return rootName + "{" + strings.Join(writer.entries, ",") + "}"
	case []any:
		writer := &aiShapeWriter{seen: make(map[string]struct{}), budget: maxAiShapeBytes - len(rootName) - 2}
		writer.walk(typed, "", 0, true)
		return rootName + "[" + strings.Join(writer.entries, ",") + "]"
	default:
		return rootName + ":" + aiShapeScalarKind(value)
	}
}

type aiShapeStatus int

const (
	aiShapeOK aiShapeStatus = iota
	aiShapeNotJSON
	aiShapeB64Unknown
)

// aiShapeRootDocument parses the raw input for the shape log. The root name
// records the outer encoding: "json", "b64json" or "b64gzjson".
func aiShapeRootDocument(trimmed string) (any, string, aiShapeStatus) {
	var value any
	if json.Unmarshal([]byte(trimmed), &value) == nil {
		return value, "json", aiShapeOK
	}
	if !aiIsBase64String(trimmed) {
		return nil, "", aiShapeNotJSON
	}
	data, err := aiBase64Decode(trimmed)
	if err != nil {
		return nil, "", aiShapeB64Unknown
	}
	if json.Unmarshal(data, &value) == nil {
		return value, "b64json", aiShapeOK
	}
	if doc, ok := aiGunzipJSON(data); ok {
		return doc, "b64gzjson", aiShapeOK
	}
	return nil, "", aiShapeB64Unknown
}

// aiShapeScalarKind names the kind of a scalar root value.
func aiShapeScalarKind(value any) string {
	switch value.(type) {
	case string:
		return "string"
	case float64:
		return "number"
	case bool:
		return "bool"
	case nil:
		return "null"
	}
	return "?"
}
