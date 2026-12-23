package main

import (
	"os"
	"strings"

	"go.mau.fi/mautrix-meta/pkg/messagix/endpoints"
)

const (
	defaultFacebookHost = "web.facebook.com"
	webFacebookHost     = defaultFacebookHost
	wwwFacebookHost     = "www.facebook.com"
	wwwFacebookOrigin   = "https://" + wwwFacebookHost
)

func configureFacebookEndpoints() {
	endpoints.FacebookEndpoints = facebookEndpointsForHost(
		endpoints.FacebookEndpoints,
		os.Getenv("M_TUI_FACEBOOK_HOST"),
	)
}

func facebookEndpointsForHost(source map[string]string, host string) map[string]string {
	host = normalizeFacebookHost(host)
	copied := make(map[string]string, len(source)+1)
	for key, value := range source {
		copied[key] = replaceFacebookOrigin(value, host)
	}
	copied["host"] = host
	return copied
}

func normalizeFacebookHost(host string) string {
	switch host {
	case webFacebookHost, wwwFacebookHost:
		return host
	default:
		return defaultFacebookHost
	}
}

func replaceFacebookOrigin(value, host string) string {
	if !strings.HasPrefix(value, wwwFacebookOrigin) {
		return value
	}
	remainder := value[len(wwwFacebookOrigin):]
	if remainder != "" && remainder[0] != '/' && remainder[0] != '?' && remainder[0] != '#' {
		return value
	}
	return "https://" + host + remainder
}
