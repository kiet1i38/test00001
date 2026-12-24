package main

import (
	"errors"
	"os"
	"unsafe"

	"golang.org/x/sys/windows"
)

func configHome() (string, error) {
	if path := os.Getenv("XDG_CONFIG_HOME"); path != "" {
		return path, nil
	}
	if path := os.Getenv("LOCALAPPDATA"); path != "" {
		return path, nil
	}
	return "", errors.New("LOCALAPPDATA is missing")
}

// Windows file modes only reflect the read-only attribute. Protect the
// directory and let newly created children inherit the current user's ACL.
func restrictPath(path string, mode os.FileMode) error {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return err
	}
	flags := ""
	if mode == 0700 {
		flags = "OICI"
	}
	sd, err := windows.SecurityDescriptorFromString("D:P(A;" + flags + ";FA;;;" + user.User.Sid.String() + ")")
	if err != nil {
		return err
	}
	acl, _, err := sd.DACL()
	if err != nil {
		return err
	}
	return windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, acl, nil)
}

func isPrivate(path string, info os.FileInfo, mode os.FileMode) bool {
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		return false
	}
	acl, _, err := sd.DACL()
	if err != nil || acl == nil || acl.AceCount != 1 {
		return false
	}
	var ace *windows.ACCESS_ALLOWED_ACE
	if windows.GetAce(acl, 0, &ace) != nil || ace.Header.AceType != windows.ACCESS_ALLOWED_ACE_TYPE {
		return false
	}
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	return err == nil && user.User.Sid.Equals((*windows.SID)(unsafe.Pointer(&ace.SidStart)))
}

const cookiePermissionHint = "run 'm-tui login' to recreate the file with a private Windows ACL"

func restrictFile(path string, file interface{ Chmod(os.FileMode) error }) error {
	if _, ok := file.(*os.File); !ok {
		return file.Chmod(0600)
	}
	return restrictPath(path, 0600)
}
