from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from contextlib import suppress
from ctypes import CDLL
from pathlib import Path
from uuid import uuid4

from benchbox.utils.dataset_generation import remember_serialized_manifest


def atomic_write_manifest(path: Path, payload: str) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        original = path.stat()
    except FileNotFoundError:
        original = None
    if original is not None and not stat.S_ISREG(original.st_mode):
        raise OSError(errno.EINVAL, "Manifest must be a regular file", path)

    staging = path.with_name(f".manifest-{uuid4().hex}.tmp")
    private_directory = None
    if original is not None and sys.platform != "win32":
        staging.mkdir(mode=0o700)
        private_directory = staging
        staging = private_directory / "manifest"

    created = False
    try:
        if private_directory is not None:
            if sys.platform == "darwin":
                _copy_macos_acl(None, private_directory)
            elif sys.platform == "linux":
                _reject_nfs4_acl(private_directory)
                private_directory.chmod(0o700)
            else:
                raise OSError(errno.ENOTSUP, "Manifest ACL preservation is unsupported", path)
        if original is not None and sys.platform == "win32":
            fd = _open_windows_staging_exclusively(staging)
        else:
            mode = 0o666 if original is None else 0o600
            fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        created = True
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if original is not None and sys.platform == "win32":
                _preserve_access(path, staging, original)
            stream.write(payload)
        if original is not None and private_directory is not None:
            _preserve_access(path, staging, original)
        os.replace(staging, path)
    except BaseException:
        if created:
            with suppress(OSError):
                if sys.platform == "win32":
                    staging.chmod(stat.S_IWRITE)
                staging.unlink()
        raise
    finally:
        if private_directory is not None:
            with suppress(OSError):
                private_directory.rmdir()
    remember_serialized_manifest(path, payload)


def _preserve_access(source: Path, target: Path, original: os.stat_result) -> None:
    mode = stat.S_IMODE(original.st_mode)
    if sys.platform == "win32":
        target.chmod(mode)
        _copy_windows_security(source, target)
        return

    current = target.stat()
    if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
        os.chown(target, original.st_uid, original.st_gid)
    target.chmod(mode)
    if sys.platform == "darwin":
        _copy_macos_acl(source, target)
    elif sys.platform == "linux":
        _copy_linux_acl(source, target)
    else:
        raise OSError(errno.ENOTSUP, "Manifest ACL preservation is unsupported", source)

    current = target.stat()
    if (current.st_uid, current.st_gid, stat.S_IMODE(current.st_mode)) != (original.st_uid, original.st_gid, mode):
        raise PermissionError(errno.EPERM, "Could not preserve manifest ownership and mode", source)


def _reject_nfs4_acl(path: Path) -> None:
    try:
        os.getxattr(path, "system.nfs4_acl")
    except OSError as error:
        if error.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
    else:
        raise OSError(errno.ENOTSUP, "Manifest NFSv4 ACL preservation is unsupported", path)


def _copy_linux_acl(source: Path, target: Path) -> None:
    _reject_nfs4_acl(source)
    name = "system.posix_acl_access"
    try:
        acl = os.getxattr(source, name)
    except OSError as error:
        if error.errno == errno.ENOTSUP:
            return
        if error.errno != errno.ENODATA:
            raise
        try:
            os.removexattr(target, name)
        except OSError as removal_error:
            if removal_error.errno != errno.ENODATA:
                raise
    else:
        os.setxattr(target, name, acl)


_ACL_TYPE_EXTENDED = 0x100


def _copy_macos_acl(source: Path | None, target: Path) -> None:
    libc = CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    libc.acl_get_file.argtypes = (ctypes.c_char_p, ctypes.c_int)
    libc.acl_get_file.restype = ctypes.c_void_p
    libc.acl_init.argtypes = (ctypes.c_int,)
    libc.acl_init.restype = ctypes.c_void_p
    libc.acl_set_file.argtypes = (ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
    libc.acl_free.argtypes = (ctypes.c_void_p,)

    acl = libc.acl_get_file(os.fsencode(source), _ACL_TYPE_EXTENDED) if source is not None else None
    if source is None or (not acl and ctypes.get_errno() == errno.ENOENT):
        acl = libc.acl_init(0)
    if not acl:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), source or target)
    try:
        if libc.acl_set_file(os.fsencode(target), _ACL_TYPE_EXTENDED, acl) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), target)
    finally:
        libc.acl_free(acl)


def _open_windows_staging_exclusively(path: Path) -> int:
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    generic_write = 0x40000000
    create_new = 1
    file_attribute_normal = 0x80
    handle = kernel.CreateFileW(str(path), generic_write, 0, None, create_new, file_attribute_normal, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError()
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        with suppress(OSError):
            path.unlink()
        raise


_OWNER_GROUP_DACL = 0x7
_DACL_PROTECTED = 0x1000
_PROTECTED_DACL_INFORMATION = 0x80000000
_UNPROTECTED_DACL_INFORMATION = 0x20000000
_ERROR_INSUFFICIENT_BUFFER = 122


def _copy_windows_security(source: Path, target: Path) -> None:
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.GetFileSecurityW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    )
    advapi.GetSecurityDescriptorControl.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint16),
        ctypes.POINTER(ctypes.c_uint32),
    )
    advapi.SetFileSecurityW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p)

    size = ctypes.c_uint32()
    advapi.GetFileSecurityW(str(source), _OWNER_GROUP_DACL, None, 0, ctypes.byref(size))
    if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER:
        raise ctypes.WinError()
    descriptor = ctypes.create_string_buffer(size.value)
    if not advapi.GetFileSecurityW(str(source), _OWNER_GROUP_DACL, descriptor, size, ctypes.byref(size)):
        raise ctypes.WinError()
    control = ctypes.c_uint16()
    revision = ctypes.c_uint32()
    if not advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
        raise ctypes.WinError()
    protection = _PROTECTED_DACL_INFORMATION if control.value & _DACL_PROTECTED else _UNPROTECTED_DACL_INFORMATION
    if not advapi.SetFileSecurityW(str(target), _OWNER_GROUP_DACL | protection, descriptor):
        raise ctypes.WinError()
