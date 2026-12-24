"""Restrict app-owned storage before creating sensitive files inside it."""

import os
import stat
from pathlib import Path


def private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("Expected a local directory")
    if os.name != "nt":
        os.chmod(path, 0o700)
        return

    restrict_windows_access(path, directory=True)


def restrict_windows_access(path: Path, *, directory: bool = False) -> None:
    import ntsecuritycon
    import win32api
    import win32con
    import win32security as security

    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("Refusing redirected storage directory")
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    user, _ = security.GetTokenInformation(token, security.TokenUser)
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
