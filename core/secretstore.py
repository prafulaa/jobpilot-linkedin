"""Credential storage shared by all sites.

Passwords are encrypted with Windows DPAPI (scoped to the current Windows
user on this machine) and stored base64-encoded in the site's YAML file.
On non-Windows, or if DPAPI is unavailable, we fall back to plain text and
say so in the file header -- same behaviour as before this module existed.

Readers accept both forms, so an old plain-text secrets file keeps working
and is upgraded to encrypted the next time credentials are saved.
"""
import base64
import ctypes
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Optional

import yaml

from core.files import write_text_atomically


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _crypt32():
    if sys.platform != "win32":
        return None
    try:
        return ctypes.WinDLL("crypt32", use_last_error=True)
    except OSError:
        return None


def dpapi_available() -> bool:
    return _crypt32() is not None


def _dpapi_protect(data: bytes) -> Optional[bytes]:
    dll = _crypt32()
    if dll is None:
        return None
    buf = ctypes.create_string_buffer(data, len(data))
    inp = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _DATA_BLOB()
    ok = dll.CryptProtectData(ctypes.byref(inp), None, None, None, None,
                              0, ctypes.byref(out))
    if not ok:
        return None
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def _dpapi_unprotect(data: bytes) -> Optional[bytes]:
    dll = _crypt32()
    if dll is None:
        return None
    buf = ctypes.create_string_buffer(data, len(data))
    inp = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _DATA_BLOB()
    ok = dll.CryptUnprotectData(ctypes.byref(inp), None, None, None, None,
                                0, ctypes.byref(out))
    if not ok:
        return None
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def _read_yaml(path: Path) -> dict:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def load_secrets(path: Path, user_key: str, pass_key: str) -> Optional[dict]:
    """Return {user_key: ..., password: ...} or None.

    Accepts an encrypted `<pass_key>_enc` blob or a legacy plain-text
    `<pass_key>` value. The encrypted form wins when both are present.
    """
    if not path.exists():
        return None
    d = _read_yaml(path)
    user = str(d.get(user_key) or "") if user_key else ""
    if user_key and not user:
        return None
    enc = d.get(f"{pass_key}_enc")
    if enc:
        try:
            plain = _dpapi_unprotect(base64.b64decode(str(enc)))
        except Exception:
            plain = None
        if plain is not None:
            out = {"password": plain.decode("utf-8")}
            if user_key:
                out[user_key] = user
            return out
    plain_val = d.get(pass_key)
    if plain_val:
        out = {"password": str(plain_val)}
        if user_key:
            out[user_key] = user
        return out
    return None


def save_secrets(path: Path, user_key: str, pass_key: str,
                 user: str, password: str, note: str = ""):
    """Write credentials, DPAPI-encrypting the password when possible."""
    data: dict = {}
    if user_key:
        data[user_key] = user.strip()
    enc = _dpapi_protect(password.encode("utf-8"))
    if enc is not None:
        data[f"{pass_key}_enc"] = base64.b64encode(enc).decode("ascii")
        header = ("# Auto-login credentials. The password is encrypted with\n"
                  "# Windows DPAPI for this user account and can only be\n"
                  "# decrypted on this PC. Delete this file to disable\n"
                  "# auto-login.\n")
    else:
        # refuse to silently persist a cleartext password to disk; the
        # caller surfaces this instead of a fake "saved" (legacy
        # plaintext files still LOAD for migration)
        raise RuntimeError(
            "Windows DPAPI is unavailable on this system -- refusing to "
            "save the password in plain text")
    if note:
        header += f"# {note}\n"
    write_text_atomically(
        path, header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


def clear_secrets(path: Path):
    path.unlink(missing_ok=True)


def masked_user(path: Path, user_key: str, pass_key: str) -> str:
    d = load_secrets(path, user_key, pass_key) or {}
    u = str(d.get(user_key) or "")
    if not u:
        return ""
    at = u.find("@")
    if at > 1:
        return u[0] + "***" + u[at:]
    return (u[:2] + "***") if len(u) > 2 else u
