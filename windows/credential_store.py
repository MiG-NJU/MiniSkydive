"""Windows companion settings with current-user DPAPI protection for API credentials."""
from __future__ import annotations

import base64
import ctypes
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

_FIELDS = ("token", "asr_api_key")
_LOCK = threading.Lock()
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _crypt(data: bytes, field: str, *, decrypt: bool) -> bytes:
    """Use the signed-in Windows account, never machine scope or a plaintext fallback."""
    if os.name != "nt":
        raise OSError("Windows DPAPI unavailable")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    blob_ptr = ctypes.POINTER(_Blob)
    operation.argtypes = [blob_ptr, ctypes.c_void_p, blob_ptr, ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_uint32, blob_ptr]
    operation.restype = ctypes.c_int
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p

    # Public, field-specific entropy prevents swapping the LLM and ASR blobs.
    context = f"MiniSkydive/v1/{field}".encode("ascii")
    source = _Blob(len(data), ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p))
    entropy = _Blob(len(context), ctypes.cast(ctypes.c_char_p(context), ctypes.c_void_p))
    result = _Blob()
    if not operation(ctypes.byref(source), None, ctypes.byref(entropy), None, None,
                     _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            free(result.data)


def _decode(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.startswith("v1:"):
        raise ValueError("Unrecognized protected credential")
    encrypted = base64.b64decode(value[3:], validate=True)
    return _crypt(encrypted, field, decrypt=True).decode("utf-8")


def _read(path: Path) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(record, dict):
        raise ValueError("Invalid settings")
    return record


def _write(path: Path, record: dict[str, Any]) -> None:
    # Protect all legacy fields before creating any on-disk copy.
    protected = record.copy()
    for key in _FIELDS:
        if key not in protected:
            continue
        value = protected.pop(key)
        if not isinstance(value, str):
            raise ValueError("Invalid credential type")
        if value:
            blob = _crypt(value.encode("utf-8"), key, decrypt=False)
            encoded = "v1:" + base64.b64encode(blob).decode("ascii")
            if _decode(encoded, key) != value:
                raise ValueError("Credential verification failed")
            protected[key + "_dpapi"] = encoded
        else:
            protected.pop(key + "_dpapi", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".settings-", delete=False) as tmp:
            temp_path = Path(tmp.name)
            json.dump(protected, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def load(path: Path) -> dict[str, Any]:
    with _LOCK:
        try:
            record = _read(path)
        except (OSError, ValueError):
            print("[WIN-SETTINGS] Cannot read settings. Original file retained.", flush=True)
            return {"_settings_error": True}

        unavailable = []
        if any(key in record for key in _FIELDS):
            try:
                _write(path, record)
                record = _read(path)
            except (OSError, ValueError, TypeError):
                print("[WIN-SETTINGS] Credential migration failed. Check the original settings.", flush=True)
                for key in _FIELDS:
                    if key in record:
                        record.pop(key)
                        unavailable.append(key)
        for key in _FIELDS:
            if key + "_dpapi" not in record:
                continue
            encoded = record.pop(key + "_dpapi")
            if key in unavailable:
                continue
            if encoded is None:
                record[key] = ""  # Explicit Clear must reach an offline backend on reconnect.
                continue
            try:
                record[key] = _decode(encoded, key)
            except (OSError, ValueError):
                unavailable.append(key)
        if unavailable:
            print("[WIN-SETTINGS] Some API keys are unavailable. Re-enter or clear them in Settings.", flush=True)
            record["_unavailable_secrets"] = unavailable
        return record


def save(path: Path, updates: dict[str, Any]) -> bool:
    with _LOCK:
        try:
            # Read the raw record: unrelated edits must not re-encrypt or discard opaque keys.
            record = _read(path)
            for key, value in updates.items():
                if value is None or key in ("_unavailable_secrets", "_settings_error", "token_dpapi", "asr_api_key_dpapi"):
                    continue
                if key in _FIELDS and value == "":
                    record.pop(key, None)
                    record[key + "_dpapi"] = None
                else:
                    record[key] = value
            _write(path, record)
            return True
        except (OSError, ValueError, TypeError):
            print("[WIN-SETTINGS] Could not save settings securely. Changes were not applied.", flush=True)
            return False
