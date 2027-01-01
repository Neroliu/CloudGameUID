from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import threading
from typing import Any

PIN_REGEX = re.compile(r"^(?:\d{4}|\d{6})$")
_PBKDF2_ITERATIONS = 120_000
_SALT_BYTES = 16


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def is_valid_pin_format(pin: str) -> bool:
    return bool(PIN_REGEX.fullmatch(str(pin or "").strip()))


class CGMUserPinStore:
    """Thread-safe atomic JSON store for per-user salted PBKDF2-HMAC-SHA256 web PIN hashes.

    PIN 支持 4 位或 6 位纯数字；明文 PIN 永不落盘或进日志。
    错误计数按单次登录链接计（由 Web 控制器维护），本存储只负责密码哈希。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None
        self._cache_mtime_ns: int | None = None

    @staticmethod
    def _empty_payload() -> dict[str, Any]:
        return {"users": {}}

    def _read_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            self._cache = self._empty_payload()
            self._cache_mtime_ns = None
            return deepcopy(self._cache)
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            return self._empty_payload()
        if self._cache is not None and self._cache_mtime_ns == mtime_ns:
            return deepcopy(self._cache)
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty_payload()
        if not isinstance(payload, dict) or not isinstance(payload.get("users"), dict):
            return self._empty_payload()
        # 旧版本会写入用户级失败计数 failures，现已改为按链接计数，读取时忽略并丢弃
        payload.pop("failures", None)
        self._cache = deepcopy(payload)
        self._cache_mtime_ns = mtime_ns
        return payload

    def _write_raw(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f"{self.path.suffix}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self._cache = deepcopy(payload)
        try:
            self._cache_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._cache_mtime_ns = None

    @staticmethod
    def _derive(pin: str, salt_hex: str, iterations: int) -> str:
        salt = bytes.fromhex(salt_hex)
        dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iterations)
        return dk.hex()

    def has_pin(self, user_id: str) -> bool:
        uid = str(user_id or "").strip()
        if not uid:
            return False
        with self._lock:
            payload = self._read_raw()
            entry = payload["users"].get(uid)
            return bool(isinstance(entry, dict) and entry.get("salt") and entry.get("hash"))

    def set_pin(self, user_id: str, pin: str) -> None:
        uid = str(user_id or "").strip()
        if not uid:
            raise ValueError("user_id 不能为空")
        clean_pin = str(pin or "").strip()
        if not is_valid_pin_format(clean_pin):
            raise ValueError("安全密码必须为 4 位或 6 位纯数字（例如 1234 或 123456）")
        salt_hex = secrets.token_bytes(_SALT_BYTES).hex()
        digest_hex = self._derive(clean_pin, salt_hex, _PBKDF2_ITERATIONS)
        with self._lock:
            payload = self._read_raw()
            payload["users"][uid] = {
                "algo": "pbkdf2_hmac_sha256",
                "iterations": _PBKDF2_ITERATIONS,
                "salt": salt_hex,
                "hash": digest_hex,
                "updated_at": _now_iso(),
            }
            self._write_raw(payload)

    def verify_pin(self, user_id: str, pin: str) -> bool:
        """Verify a PIN against the stored hash; failure counting is per-link and lives in the web controller."""
        uid = str(user_id or "").strip()
        clean_pin = str(pin or "").strip()
        if not uid or not is_valid_pin_format(clean_pin):
            return False
        with self._lock:
            payload = self._read_raw()
            entry = payload["users"].get(uid)
            if not isinstance(entry, dict):
                return False
            try:
                salt_hex = str(entry.get("salt") or "")
                expected_hex = str(entry.get("hash") or "")
                iterations = max(10_000, int(entry.get("iterations") or _PBKDF2_ITERATIONS))
                if not salt_hex or not expected_hex:
                    return False
                actual_hex = self._derive(clean_pin, salt_hex, iterations)
            except (TypeError, ValueError):
                return False
            return hmac.compare_digest(actual_hex, expected_hex)

    def reset_pin(self, user_id: str) -> bool:
        """Delete the stored PIN hash for a user without requiring the old PIN."""
        uid = str(user_id or "").strip()
        if not uid:
            return False
        with self._lock:
            payload = self._read_raw()
            removed = payload["users"].pop(uid, None) is not None
            if removed:
                self._write_raw(payload)
            return removed
