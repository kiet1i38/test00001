"""Restrict app-owned storage before creating sensitive files inside it."""

import os
import stat
import threading
from pathlib import Path

_WIN32_LOCK = threading.Lock()
_WIN32_USER_SID = None
_VERIFIED_DIRS: set[str] = set()


def _win32_current_user_sid():
    global _WIN32_USER_SID
    sid = _WIN32_USER_SID
    if sid is not None:
        return sid
    import win32api
    import win32con
    import win32security as security

    with _WIN32_LOCK:
        if _WIN32_USER_SID is None:
            token = security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
            )
            _WIN32_USER_SID, _ = security.GetTokenInformation(token, security.TokenUser)
        return _WIN32_USER_SID


def private_directory(path: Path) -> None:
    if os.name == "nt":
        key = str(path)
        if key in _VERIFIED_DIRS:
            try:
                info = path.lstat()
                if (
                    stat.S_ISDIR(info.st_mode)
                    and not (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                ):
                    return
            except OSError:
                pass
            _VERIFIED_DIRS.discard(key)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("Expected a local directory")
    if os.name != "nt":
        os.chmod(path, 0o700)
        return

    restrict_windows_access(path, directory=True)
    _VERIFIED_DIRS.add(str(path))


def restrict_windows_access(path: Path, *, directory: bool = False) -> None:
    import ntsecuritycon
    import win32con
    import win32security as security

    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("Refusing redirected storage directory")
    user = _win32_current_user_sid()
    # Avoid resetting inherited permissions on every media cache lookup.
    current = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION
    )
    acl = current.GetSecurityDescriptorDacl()
    flags = (win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE) if directory else 0
    if acl is not None and acl.GetAceCount() == 1:
        header, mask, sid = acl.GetAce(0)
        if (header == (security.ACCESS_ALLOWED_ACE_TYPE, flags)
                and mask == ntsecuritycon.FILE_ALL_ACCESS and sid == user
                and current.GetSecurityDescriptorControl()[0] & security.SE_DACL_PROTECTED):
            return
    acl = security.ACL()
    acl.AddAccessAllowedAceEx(security.ACL_REVISION, flags, ntsecuritycon.FILE_ALL_ACCESS, user)
    security.SetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT,
        security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl, None,
    )
