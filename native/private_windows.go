package main

import (
	"errors"
	"os"
	"sync"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	winUserOnce sync.Once
	winUserSID  *windows.SID
	winUserErr  error

	winFileDACLOnce sync.Once
	winFileSD       *windows.SECURITY_DESCRIPTOR
	winFileDACL     *windows.ACL
	winFileDACLErr  error

	winDirDACLOnce sync.Once
	winDirSD       *windows.SECURITY_DESCRIPTOR
	winDirDACL     *windows.ACL
	winDirDACLErr  error
)

func currentWindowsUserSID() (*windows.SID, error) {
	winUserOnce.Do(func() {
		user, err := windows.GetCurrentProcessToken().GetTokenUser()
		if err != nil {
			winUserErr = err
			return
		}
		winUserSID, winUserErr = user.User.Sid.Copy()
	})
	return winUserSID, winUserErr
}

func cachedPrivateDACL(dir bool) (*windows.ACL, error) {
	sid, err := currentWindowsUserSID()
	if err != nil {
		return nil, err
	}
	if dir {
		winDirDACLOnce.Do(func() {
			sd, err := windows.SecurityDescriptorFromString("D:P(A;OICI;FA;;;" + sid.String() + ")")
			if err != nil {
				winDirDACLErr = err
				return
			}
			acl, _, err := sd.DACL()
			if err != nil {
				winDirDACLErr = err
				return
			}
			winDirSD = sd
			winDirDACL = acl
		})
		return winDirDACL, winDirDACLErr
	}
	winFileDACLOnce.Do(func() {
		sd, err := windows.SecurityDescriptorFromString("D:P(A;;FA;;;" + sid.String() + ")")
		if err != nil {
			winFileDACLErr = err
			return
		}
		acl, _, err := sd.DACL()
		if err != nil {
			winFileDACLErr = err
			return
		}
		winFileSD = sd
		winFileDACL = acl
	})
	return winFileDACL, winFileDACLErr
}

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
	acl, err := cachedPrivateDACL(mode == 0700)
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
	sid, err := currentWindowsUserSID()
	return err == nil && sid.Equals((*windows.SID)(unsafe.Pointer(&ace.SidStart)))
}

const cookiePermissionHint = "run 'm-tui login' to recreate the file with a private Windows ACL"

func restrictFile(path string, file interface{ Chmod(os.FileMode) error }) error {
	if _, ok := file.(*os.File); !ok {
		return file.Chmod(0600)
	}
	return restrictPath(path, 0600)
}
