"""记录浏览器身份最近使用时间（按游戏 + 清洗后的 account_tag 存储）。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import threading

from gsuid_core.logger import logger

from ..utils.resource.RESOURCE_PATH import CGM_PROFILE_USAGE_PATH

_LOCK = threading.Lock()


def normalize_profile_tag(value: str) -> str:
    """与 CloudGameManager 目录名一致的 account_tag 清洗规则。"""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip()).strip("_")
    return cleaned or "default"


def _usage_key(game_id: str, account_tag: str) -> str:
    gid = str(game_id or "").strip().lower()
    return f"{gid}|{normalize_profile_tag(account_tag)}"


class ProfileUsageStore:
    """简单的本地 JSON 映射：`game|normalized_tag` -> 最近使用时间 ISO 字符串。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, str]:
        try:
            if not self.path.is_file():
                return {}
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning(f"[CloudGameUID] 读取浏览器身份使用记录失败: {exc}")
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}

    def _write(self, data: dict[str, str]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning(f"[CloudGameUID] 保存浏览器身份使用记录失败: {exc}")

    def record(self, game_id: str, account_tag: str, when: str | None = None) -> None:
        key = _usage_key(game_id, account_tag)
        stamp = when or datetime.now().astimezone().isoformat(timespec="seconds")
        with _LOCK:
            data = self._read()
            data[key] = stamp
            self._write(data)

    def snapshot(self) -> dict[str, str]:
        with _LOCK:
            return self._read()


_PROFILE_USAGE_STORE = ProfileUsageStore(CGM_PROFILE_USAGE_PATH)


def record_profile_use(game_id: str, account_tag: str) -> None:
    _PROFILE_USAGE_STORE.record(game_id, account_tag)


def get_profile_usage_map() -> dict[str, str]:
    return _PROFILE_USAGE_STORE.snapshot()


__all__ = [
    "ProfileUsageStore",
    "get_profile_usage_map",
    "normalize_profile_tag",
    "record_profile_use",
]
