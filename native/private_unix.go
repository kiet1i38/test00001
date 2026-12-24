//go:build !windows

package main

import "os"

func configHome() (string, error)                      { return os.UserConfigDir() }
func restrictPath(path string, mode os.FileMode) error { return os.Chmod(path, mode) }
func isPrivate(path string, info os.FileInfo, mode os.FileMode) bool {
	return info.Mode().Perm() == mode
}

const cookiePermissionHint = "run chmod 600 on the cookie file before starting"

func restrictFile(path string, file interface{ Chmod(os.FileMode) error }) error {
	return file.Chmod(0600)
}
