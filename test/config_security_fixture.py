"""Filesystem security assertions shared by isolated configuration tests."""
import os
import stat
import struct
import sys


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes

    _security = ctypes.WinDLL('advapi32', use_last_error=True)
    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _security.GetNamedSecurityInfoW.argtypes = (
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p))
    _security.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _security.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
    _security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
    _security.SetFileSecurityW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    _security.SetSecurityDescriptorControl.argtypes = (ctypes.c_void_p, wintypes.WORD, wintypes.WORD)
    _kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    _kernel.LocalFree.restype = ctypes.c_void_p


def snapshot(path):
    if os.name == 'nt':
        descriptor, text = ctypes.c_void_p(), ctypes.c_void_p()
        error = _security.GetNamedSecurityInfoW(str(path), 1, 7, None, None, None, None,
                                                ctypes.byref(descriptor))
        if error:
            raise ctypes.WinError(error)
        try:
            # Auto-inheritance completion/request flags are bookkeeping, not
            # access grants. Compare owner, group, ACEs and protection exactly.
            if not _security.SetSecurityDescriptorControl(descriptor, 0x500, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            if not _security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    descriptor, 1, 7, ctypes.byref(text), None):
                raise ctypes.WinError(ctypes.get_last_error())
            return ctypes.wstring_at(text)
        finally:
            _kernel.LocalFree(text)
            _kernel.LocalFree(descriptor)
    info = path.stat()
    acl = None
    if sys.platform.startswith('linux'):
        import errno
        try:
            acl = os.getxattr(path, 'system.posix_acl_access')
        except OSError as error:
            if error.errno not in (errno.ENODATA, errno.EOPNOTSUPP):
                raise
    return stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, acl


def private_acl(path, protected=True):
    if os.name != 'nt':
        path.chmod(0o600)
        return
    # Keep the owner and service principals; explicitly deny Everyone writes.
    descriptor = ctypes.c_void_p()
    dacl = 'D:' + ('P' if protected else '') + '(D;;0x2;;;WD)(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)'
    if not _security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            dacl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        information = 4 | (0x80000000 if protected else 0x20000000)
        if not _security.SetFileSecurityW(str(path), information, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel.LocalFree(descriptor)


def named_acl(path, default=False):
    # Linux's stable xattr format avoids depending on the setfacl CLI/libacl.
    assert sys.platform.startswith('linux')
    entries = ((1, 6, 0xffffffff), (2, 4, 65534), (4, 0, 0xffffffff),
               (16, 4, 0xffffffff), (32, 0, 0xffffffff))
    acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
    os.setxattr(path, 'system.posix_acl_' + ('default' if default else 'access'), acl)


def assert_security(paths, expected):
    actual = tuple(snapshot(path) for path in paths)
    assert actual == expected, 'configuration security changed: %r != %r' % (actual, expected)
