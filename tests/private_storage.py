"""Check Unix permission bits or the equivalent effective Windows ACL."""
import os
import stat


def assert_private(path, mode):
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == mode
        return
    import win32api
    import win32con
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    user, _ = security.GetTokenInformation(token, security.TokenUser)
    sd = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION
    )
    acl = sd.GetSecurityDescriptorDacl()
    assert acl.GetAceCount() == 1
    header, _, sid = acl.GetAce(0)
    assert header[0] == security.ACCESS_ALLOWED_ACE_TYPE and sid == user
