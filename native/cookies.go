package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"

	"go.mau.fi/mautrix-meta/pkg/messagix/cookies"
	"go.mau.fi/mautrix-meta/pkg/messagix/types"
)

const maxCookieFileSize = 64 << 10

func defaultCookiePath() (string, error) {
	configDir, err := os.UserConfigDir()
	if err != nil {
		return "", errors.New("cannot determine the user config directory; set XDG_CONFIG_HOME and retry")
	}
	return configDir + string(os.PathSeparator) + "m-tui" + string(os.PathSeparator) + "cookies.json", nil
}

func loadCookies(path string) (*cookies.Cookies, error) {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("cookie file %s is missing; run 'm-tui login' first", path)
	} else if err != nil {
		return nil, fmt.Errorf("cannot inspect cookie file %s: %w", path, err)
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("cookie path %s is not a regular file; replace it with a private JSON file", path)
	}
	if info.Mode().Perm() != 0o600 {
		return nil, fmt.Errorf("cookie file %s has mode %04o; run 'chmod 600 %s' before starting", path, info.Mode().Perm(), path)
	}

	file, err := os.Open(path)
	if err != nil {
		return nil, fmt.Errorf("cannot open cookie file %s: %w", path, err)
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxCookieFileSize+1))
	if err != nil {
		return nil, fmt.Errorf("cannot read cookie file %s: %w", path, err)
	}
	if len(data) > maxCookieFileSize {
		return nil, fmt.Errorf("cookie file %s exceeds the %d-byte limit", path, maxCookieFileSize)
	}

	var values map[string]string
	if err := json.Unmarshal(data, &values); err != nil {
		return nil, errors.New("cookie file must contain one JSON object of string names and values; run 'm-tui login' again")
	}
	if values == nil {
		return nil, errors.New("cookie file must contain a JSON object, not null")
	}
	if err := validateCookieValues(values); err != nil {
		return nil, err
	}

	converted := make(map[cookies.MetaCookieName]string, len(values))
	for name, value := range values {
		converted[cookies.MetaCookieName(name)] = value
	}
	jar := &cookies.Cookies{Platform: types.Facebook}
	jar.UpdateValues(converted)
	return jar, nil
}

func validateCookieValues(values map[string]string) error {
	for name, value := range values {
		if name == "" || strings.ContainsAny(name, "=;,\r\n\t ") {
			return errors.New("cookie file contains an invalid cookie name; regenerate it with 'm-tui login'")
		}
		if strings.ContainsAny(value, ";\r\n\x00") {
			return fmt.Errorf("cookie %q contains unsupported control or separator characters", name)
		}
	}

	missing := make([]string, 0, 3)
	for _, name := range []string{"xs", "c_user", "datr"} {
		if strings.TrimSpace(values[name]) == "" {
			missing = append(missing, name)
		}
	}
	if len(missing) > 0 {
		return fmt.Errorf("cookie file is missing required cookie(s): %s; rerun 'm-tui login' with the full facebook.com cookie header", strings.Join(missing, ", "))
	}
	cUser := values["c_user"]
	userID, err := strconv.ParseInt(cUser, 10, 64)
	if err != nil || userID <= 0 || strings.Trim(cUser, "0123456789") != "" {
		return errors.New("cookie c_user must contain only digits and identify a positive user ID")
	}
	return nil
}
