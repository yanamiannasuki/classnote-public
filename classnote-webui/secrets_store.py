#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Per-Windows-user storage for the Web UI's DeepSeek API key.

The key is encrypted with Windows DPAPI for the current user and stored under
%LOCALAPPDATA%/classnote. Plaintext is returned only to the caller that needs
to build an authenticated request; this module never logs or prints it.
"""
import ctypes
import os
import tempfile
import threading
from ctypes import wintypes

_LOCK = threading.RLock()
_FILE_NAME = "deepseek-api-key.dpapi"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _path():
    if os.name != "nt":
        raise RuntimeError("API Key 的 DPAPI 存储仅支持 Windows")
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise RuntimeError("无法定位当前 Windows 用户的 LocalAppData 目录")
    return os.path.join(base, "classnote", _FILE_NAME)


def _crypt(data, protect):
    if os.name != "nt":
        raise RuntimeError("API Key 的 DPAPI 存储仅支持 Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    in_buffer = ctypes.create_string_buffer(data)
    input_blob = _DataBlob(len(data), ctypes.cast(in_buffer,
                                                ctypes.POINTER(ctypes.c_byte)))
    output_blob = _DataBlob()
    if protect:
        fn = crypt32.CryptProtectData
        fn.argtypes = [ctypes.POINTER(_DataBlob), wintypes.LPCWSTR,
                       ctypes.POINTER(_DataBlob), wintypes.LPVOID,
                       wintypes.LPVOID, wintypes.DWORD,
                       ctypes.POINTER(_DataBlob)]
        ok = fn(ctypes.byref(input_blob), "classnote DeepSeek API Key",
                None, None, None, 1, ctypes.byref(output_blob))
    else:
        fn = crypt32.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR),
                       ctypes.POINTER(_DataBlob), wintypes.LPVOID,
                       wintypes.LPVOID, wintypes.DWORD,
                       ctypes.POINTER(_DataBlob)]
        ok = fn(ctypes.byref(input_blob), None,
                None, None, None, 1, ctypes.byref(output_blob))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        kernel32.LocalFree(output_blob.pbData)


def load_api_key():
    """Return the decrypted key, or None if the user has not saved one."""
    path = _path()
    with _LOCK:
        try:
            with open(path, "rb") as fh:
                encrypted = fh.read()
        except FileNotFoundError:
            return None
        if not encrypted:
            raise RuntimeError("本机保存的 API Key 文件为空")
        try:
            return _crypt(encrypted, False).decode("utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            raise RuntimeError("无法解密本机保存的 API Key；可删除后重新保存") from exc


def save_api_key(value):
    """Encrypt and atomically replace the current user's API key."""
    if not isinstance(value, str):
        raise ValueError("API Key 格式无效")
    value = value.strip()
    if not 8 <= len(value) <= 512 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("API Key 长度或字符不合法")
    path = _path()
    encrypted = _crypt(value.encode("utf-8"), True)
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    with _LOCK:
        fd, temporary = tempfile.mkstemp(prefix=".deepseek-key-", suffix=".tmp",
                                         dir=folder)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(encrypted)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def delete_api_key():
    """Delete the encrypted key file; return whether it existed."""
    path = _path()
    with _LOCK:
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return False


def api_key_configured():
    """Check whether a decryptable UI-managed key is present without returning it."""
    try:
        return bool(load_api_key())
    except (OSError, RuntimeError):
        return False
