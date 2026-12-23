package main

import (
	"os"
	"reflect"
	"testing"

	"go.mau.fi/mautrix-meta/pkg/messagix/endpoints"
)

func regionTestEndpoints() map[string]string {
	return map[string]string{
		"host":           "www.facebook.com",
		"base_url":       "https://www.facebook.com",
		"messages":       "https://www.facebook.com/messages",
		"graphql":        "https://www.facebook.com/api/graphql/",
		"media_upload":   "https://www.facebook.com/ajax/mercury/upload.php?",
		"dgw_lightspeed": "https://gateway.facebook.com/ws/lightspeed",
		"e2ee_ws_url":    "wss://web-chat-e2ee.facebook.com/ws/chat",
		"icdc_register":  "https://reg-e2ee.facebook.com/v2/fb_register_v2",
	}
}

func TestRegionFacebookEndpointsPureCopy(t *testing.T) {
	source := regionTestEndpoints()
	original := regionTestEndpoints()
	got := facebookEndpointsForHost(source, webFacebookHost)

	want := regionTestEndpoints()
	want["host"] = webFacebookHost
	want["base_url"] = "https://web.facebook.com"
	want["messages"] = "https://web.facebook.com/messages"
	want["graphql"] = "https://web.facebook.com/api/graphql/"
	want["media_upload"] = "https://web.facebook.com/ajax/mercury/upload.php?"

	if !reflect.DeepEqual(got, want) {
		t.Fatalf("rewritten endpoints mismatch:\n got: %#v\nwant: %#v", got, want)
	}
	if !reflect.DeepEqual(source, original) {
		t.Fatalf("source endpoints were mutated:\n got: %#v\nwant: %#v", source, original)
	}

	got["messages"] = "changed"
	if source["messages"] == "changed" {
		t.Fatal("returned endpoints share storage with the source")
	}
}

func TestRegionFacebookEndpointsHostValidation(t *testing.T) {
	tests := []struct {
		name string
		host string
		want string
	}{
		{name: "exact www", host: "www.facebook.com", want: wwwFacebookHost},
		{name: "exact web", host: "web.facebook.com", want: webFacebookHost},
		{name: "empty defaults", host: "", want: defaultFacebookHost},
		{name: "case lookalike", host: "WEB.FACEBOOK.COM", want: defaultFacebookHost},
		{name: "leading space", host: " web.facebook.com", want: defaultFacebookHost},
		{name: "trailing space", host: "web.facebook.com ", want: defaultFacebookHost},
		{name: "scheme lookalike", host: "https://web.facebook.com", want: defaultFacebookHost},
		{name: "suffix lookalike", host: "web.facebook.com.evil.test", want: defaultFacebookHost},
		{name: "www suffix lookalike", host: "www.facebook.com.evil.test", want: defaultFacebookHost},
		{name: "port lookalike", host: "www.facebook.com:443", want: defaultFacebookHost},
		{name: "unrelated host", host: "example.test", want: defaultFacebookHost},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			source := regionTestEndpoints()
			original := regionTestEndpoints()
			got := facebookEndpointsForHost(source, test.host)
			wantOrigin := "https://" + test.want
			if got["host"] != test.want || got["base_url"] != wantOrigin || got["messages"] != wantOrigin+"/messages" {
				t.Fatalf("host %q produced endpoints %#v", test.host, got)
			}
			if !reflect.DeepEqual(source, original) {
				t.Fatalf("host %q mutated its source", test.host)
			}
		})
	}
}

func TestRegionFacebookEndpointsOriginBoundaries(t *testing.T) {
	source := map[string]string{
		"host":      "www.facebook.com",
		"exact":     "https://www.facebook.com",
		"path":      "https://www.facebook.com/messages",
		"query":     "https://www.facebook.com?next=/messages",
		"fragment":  "https://www.facebook.com#messages",
		"suffix":    "https://www.facebook.com.evil.test/messages",
		"port":      "https://www.facebook.com:443/messages",
		"userinfo":  "https://www.facebook.com@evil.test/messages",
		"http":      "http://www.facebook.com/messages",
		"otherHost": "https://web.facebook.com/messages",
		"embedded":  "prefix https://www.facebook.com/messages",
	}
	got := facebookEndpointsForHost(source, webFacebookHost)
	want := map[string]string{
		"host":      webFacebookHost,
		"exact":     "https://web.facebook.com",
		"path":      "https://web.facebook.com/messages",
		"query":     "https://web.facebook.com?next=/messages",
		"fragment":  "https://web.facebook.com#messages",
		"suffix":    source["suffix"],
		"port":      source["port"],
		"userinfo":  source["userinfo"],
		"http":      source["http"],
		"otherHost": source["otherHost"],
		"embedded":  source["embedded"],
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("origin boundary mismatch:\n got: %#v\nwant: %#v", got, want)
	}
}

func TestRegionConfigureFacebookEndpointsUsesEnvironment(t *testing.T) {
	original := endpoints.FacebookEndpoints
	t.Cleanup(func() { endpoints.FacebookEndpoints = original })
	endpoints.FacebookEndpoints = regionTestEndpoints()
	t.Setenv("M_TUI_FACEBOOK_HOST", webFacebookHost)

	configureFacebookEndpoints()

	if got := endpoints.FacebookEndpoints["host"]; got != webFacebookHost {
		t.Fatalf("configured host = %q, want %q", got, webFacebookHost)
	}
	if got := endpoints.FacebookEndpoints["messages"]; got != "https://web.facebook.com/messages" {
		t.Fatalf("configured messages endpoint = %q", got)
	}
	if got := endpoints.FacebookEndpoints["dgw_lightspeed"]; got != "https://gateway.facebook.com/ws/lightspeed" {
		t.Fatalf("gateway endpoint changed to %q", got)
	}
	if got := endpoints.FacebookEndpoints["icdc_register"]; got != "https://reg-e2ee.facebook.com/v2/fb_register_v2" {
		t.Fatalf("registration endpoint changed to %q", got)
	}
}

func TestRegionConfigureFacebookEndpointsDefaultsToWebWhenEnvironmentIsUnset(t *testing.T) {
	original := endpoints.FacebookEndpoints
	t.Cleanup(func() { endpoints.FacebookEndpoints = original })
	endpoints.FacebookEndpoints = regionTestEndpoints()
	previous, present := os.LookupEnv("M_TUI_FACEBOOK_HOST")
	t.Cleanup(func() {
		if present {
			_ = os.Setenv("M_TUI_FACEBOOK_HOST", previous)
		} else {
			_ = os.Unsetenv("M_TUI_FACEBOOK_HOST")
		}
	})
	if err := os.Unsetenv("M_TUI_FACEBOOK_HOST"); err != nil {
		t.Fatal(err)
	}

	configureFacebookEndpoints()

	if got := endpoints.FacebookEndpoints["host"]; got != webFacebookHost {
		t.Fatalf("configured host = %q, want %q", got, webFacebookHost)
	}
	if got := endpoints.FacebookEndpoints["messages"]; got != "https://web.facebook.com/messages" {
		t.Fatalf("configured messages endpoint = %q", got)
	}
}

func TestRegionConfigureFacebookEndpointsPreservesExplicitWWW(t *testing.T) {
	original := endpoints.FacebookEndpoints
	t.Cleanup(func() { endpoints.FacebookEndpoints = original })
	endpoints.FacebookEndpoints = regionTestEndpoints()
	t.Setenv("M_TUI_FACEBOOK_HOST", wwwFacebookHost)

	configureFacebookEndpoints()

	if got := endpoints.FacebookEndpoints["host"]; got != wwwFacebookHost {
		t.Fatalf("configured host = %q, want %q", got, wwwFacebookHost)
	}
	if got := endpoints.FacebookEndpoints["messages"]; got != "https://www.facebook.com/messages" {
		t.Fatalf("configured messages endpoint = %q", got)
	}
}
