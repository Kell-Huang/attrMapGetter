"""
Encrypted local storage for the "Remember password" login option.

Uses the Windows Data Protection API (DPAPI, CryptProtectData /
CryptUnprotectData) with user scope: the encrypted blob can only be
decrypted by the same Windows user account on the same machine, and the
key material never touches the project files. An application-specific
entropy value binds the blob to attrMapGetter.

On disk (config/saved_login.json by default) only a base64-encoded
DPAPI ciphertext is stored; email and password are never written in
plaintext. No third-party dependency is required (ctypes only).

Other platforms are reported as unsupported instead of falling back to
weak obfuscation.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from ctypes import wintypes
from pathlib import Path

from .settings import section

_ENTROPY = b"attrMapGetter.saved-login.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_FORMAT_VERSION = 1
_PROTECTION = "windows-dpapi"


class SecretStoreError(Exception):
    """Raised when the saved login cannot be encrypted/decrypted/stored."""


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _load_dpapi():
    """Bind DPAPI functions lazily so importing works on any platform."""
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError) as exc:  # non-Windows
        raise SecretStoreError(
            "Saved password storage requires Windows DPAPI and is not "
            "available on this platform."
        ) from exc

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _dpapi_protect(plaintext: bytes) -> bytes:
    crypt32, kernel32 = _load_dpapi()
    in_blob, _in_keep = _blob(plaintext)
    entropy_blob, _entropy_keep = _blob(_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise SecretStoreError(f"Windows DPAPI encryption failed (error {err}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    crypt32, kernel32 = _load_dpapi()
    in_blob, _in_keep = _blob(ciphertext)
    entropy_blob, _entropy_keep = _blob(_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise SecretStoreError(f"Windows DPAPI decryption failed (error {err}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def is_supported() -> bool:
    """True when secure saved-password storage is available."""
    return sys.platform == "win32"


def saved_login_path() -> Path:
    """Path of the encrypted saved-login file (from settings)."""
    from .settings import resolve_path

    return resolve_path(str(section("paths")["saved_login_file"]))


def saved_login_exists(path: Path | str | None = None) -> bool:
    target = Path(path) if path is not None else saved_login_path()
    try:
        return target.exists() and target.stat().st_size > 0
    except OSError:
        return False


def save_saved_login(
    email: str,
    password: str,
    path: Path | str | None = None,
) -> Path:
    """Encrypt and atomically save email + password with DPAPI."""
    clean_email = (email or "").strip()
    if not clean_email:
        raise SecretStoreError("Cannot save login: email is empty.")
    if not password:
        raise SecretStoreError("Cannot save login: password is empty.")
    if not is_supported():
        raise SecretStoreError(
            "Saved password storage requires Windows DPAPI and is not "
            "available on this platform."
        )

    payload = json.dumps(
        {"email": clean_email, "password": password},
        ensure_ascii=False,
    ).encode("utf-8")
    ciphertext = _dpapi_protect(payload)
    record = {
        "version": _FORMAT_VERSION,
        "protection": _PROTECTION,
        "blob": base64.b64encode(ciphertext).decode("ascii"),
    }

    target = Path(path) if path is not None else saved_login_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.tmp")
        tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        try:
            target.with_name(f"{target.name}.tmp").unlink(missing_ok=True)
        except OSError:
            pass
        raise SecretStoreError(f"Cannot write {target}: {exc}") from exc
    return target


def load_saved_login(path: Path | str | None = None) -> tuple[str, str] | None:
    """Return (email, password), or None when no saved login exists."""
    target = Path(path) if path is not None else saved_login_path()
    if not target.exists():
        return None
    try:
        record = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SecretStoreError(f"Cannot read {target}: {exc}") from exc

    if not isinstance(record, dict) or record.get("protection") != _PROTECTION:
        raise SecretStoreError(f"{target} has an unsupported format.")
    if record.get("version") != _FORMAT_VERSION:
        raise SecretStoreError(
            f"{target}: unsupported saved-login version {record.get('version')!r}."
        )
    blob = record.get("blob")
    if not isinstance(blob, str) or not blob.strip():
        raise SecretStoreError(f"{target}: missing encrypted blob.")
    try:
        ciphertext = base64.b64decode(blob, validate=True)
    except ValueError as exc:
        raise SecretStoreError(f"{target}: invalid encrypted blob.") from exc

    plaintext = _dpapi_unprotect(ciphertext)
    try:
        data = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SecretStoreError("Saved login payload is corrupted.") from exc
    email = data.get("email") if isinstance(data, dict) else None
    password = data.get("password") if isinstance(data, dict) else None
    if not isinstance(email, str) or not isinstance(password, str):
        raise SecretStoreError("Saved login payload is incomplete.")
    return email, password


def clear_saved_login(path: Path | str | None = None) -> None:
    """Delete the saved-login file if present (best effort)."""
    target = Path(path) if path is not None else saved_login_path()
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass
