//go:build !windows

package main

import "os"

func symlinkPrivilegeMissing(err error) bool { return false }

func broadenFixture(path string) error { return os.Chmod(path, 0o644) }
