"""Keep programs sharing one data folder from overwriting each other's settings."""

import ctypes
from ctypes import wintypes
import errno
import os
from pathlib import Path
import sys
import time
from uuid import NAMESPACE_URL, UUID, uuid5

from nyaatriggers.paths import configured_directory, managed_directory, open_private_file

if os.name == "nt":
    import msvcrt

    _lock_file = ctypes.WinDLL("kernel32", use_last_error=True).LockFile
    _lock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                          wintypes.DWORD, wintypes.DWORD)
    _lock_file.restype = wintypes.BOOL


def _windows_local_app_data() -> Path:
    # Qt selects the shell folder using the process integrity level.
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.GetTokenInformation.argtypes = (
        wintypes.HANDLE, ctypes.c_uint, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.GetSidSubAuthorityCount.argtypes = (ctypes.c_void_p,)
    advapi.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi.GetSidSubAuthority.argtypes = (ctypes.c_void_p, wintypes.DWORD)
    advapi.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.SHGetKnownFolderPath.argtypes = (
        ctypes.c_char_p, wintypes.DWORD, wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_void_p),
    )
    shell.SHGetKnownFolderPath.restype = ctypes.c_long

    ole = ctypes.WinDLL("ole32", use_last_error=True)
    ole.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
    ole.CoTaskMemFree.restype = None

    token = wintypes.HANDLE(-4)  # GetCurrentProcessToken pseudo handle
    integrity_level = 25  # TokenIntegrityLevel
    size = wintypes.DWORD()
    advapi.GetTokenInformation(token, integrity_level, None, 0, ctypes.byref(size))
    folder = UUID("F1B32785-6FBA-4FCF-9D55-7B8E7F157091")  # LocalAppData
    if size.value:
        label = ctypes.create_string_buffer(size.value)
        if advapi.GetTokenInformation(token, integrity_level, label, size, ctypes.byref(size)):
            sid = ctypes.c_void_p.from_buffer(label)
            if sid.value:
                count_ptr = advapi.GetSidSubAuthorityCount(sid)
                if count_ptr and count_ptr[0]:
                    rid_ptr = advapi.GetSidSubAuthority(sid, count_ptr[0] - 1)
                    if rid_ptr and rid_ptr[0] < 0x2000:
                        folder = UUID("A520A1A4-1780-4FF6-BD18-167343C5AF16")  # LocalAppDataLow

    path = ctypes.c_void_p()
    try:
        result = shell.SHGetKnownFolderPath(
            folder.bytes_le, 0x4000, None, ctypes.byref(path))
        value = ctypes.wstring_at(path.value) if result == 0 and path.value else ""
        if result != 0 or not value:
            raise OSError("The local application data folder is unavailable")
        return Path(value)
    finally:
        if path.value:
            ole.CoTaskMemFree(path)


def instance_cache_root(*children: str) -> Path:
    if os.name == "nt":
        return managed_directory(_windows_local_app_data(), "cache", *children)
    if sys.platform == "darwin":
        return managed_directory(Path.home() / "Library" / "Caches", *children)
    return configured_directory("XDG_CACHE_HOME", Path.home() / ".cache", *children)


def _try_lock(fd):
    if os.name == "nt":
        if _lock_file(msvcrt.get_osfhandle(fd), 0, 0, 1, 0):
            return True
        error = ctypes.get_last_error()
        if error == 33:
            return False
        raise ctypes.WinError(error)
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        return False


class InstanceLock:
    def __init__(self, directory, cache=None):
        identity = os.path.normcase(str(Path(directory).resolve()))
        folders = ("NyaaTriggers", "instances")
        parent = instance_cache_root(*folders) if cache is None else Path(cache).joinpath(*folders)
        self.path = parent / (uuid5(NAMESPACE_URL, identity).hex + ".lock")
        self._fd = None

    def acquire(self, timeout=2.0):
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = open_private_file(self.path, os.O_CREAT | os.O_RDWR)
        deadline = time.monotonic() + timeout
        try:
            while True:
                if _try_lock(fd):
                    self._fd = fd
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(.05, remaining))
        finally:
            if self._fd != fd:
                os.close(fd)

    def close(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)
