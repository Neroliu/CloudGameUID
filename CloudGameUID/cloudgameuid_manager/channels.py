from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
from typing import Any

from gsuid_core.logger import logger

from .jsonstore import JsonStore

_CHANNEL_FIELDS = (
    "user_id",
    "user_type",
    "group_id",
    "bot_id",
    "bot_self_id",
    "msg_id",
    "WS_BOT_ID",
    "unified_msg_origin",
    "group_name",
)


class CGMUserChannelStore(JsonStore):
    """记录用户使用过指令的聊天渠道（群聊/私聊），供自动每日通知渠道选择。"""

    def __init__(self, path: Path, *, max_per_user: int = 20) -> None:
        super().__init__(path)
        self._max_per_user = max(1, int(max_per_user))

    def _empty_payload(self) -> dict[str, object]:
        return {"users": {}}

    def _normalize_payload(self, raw: object) -> dict[str, object] | None:
        if not isinstance(raw, dict) or not isinstance(raw.get("users"), dict):
            return None
        return {str(key): value for key, value in raw.items()}

    @staticmethod
    def _clean_source(source: Any) -> dict[str, str]:
        if not isinstance(source, dict):
            return {}
        data = {key: str(source.get(key) or "").strip() for key in _CHANNEL_FIELDS}
        return data

    @staticmethod
    def _channel_key(data: dict[str, str]) -> str:
        umo = data.get("unified_msg_origin", "")
        if umo:
            return umo
        group_id = data.get("group_id", "")
        if group_id:
            parts = [group_id]
            for field in ("bot_id", "bot_self_id", "WS_BOT_ID"):
                value = data.get(field, "")
                if value:
                    parts.append(value)
            return "group:" + ":".join(parts)
        if data.get("user_type", "").lower() == "direct":
            return f"direct:{data.get('user_id', '')}"
        if data.get("user_id", ""):
            return f"direct:{data.get('user_id', '')}"
        return ""

    @staticmethod
    def channel_key(source: Any) -> str:
        """Return the stable key used to persist and resolve a chat channel."""
        return CGMUserChannelStore._channel_key(CGMUserChannelStore._clean_source(source))

    @staticmethod
    def _same_channel_row(left: dict[str, object], right: dict[str, object]) -> bool:
        # msg_id 每条消息都会变化，忽略它才能让同一渠道的重复记录真正跳过写盘。
        left_stable = {key: value for key, value in left.items() if key != "msg_id"}
        right_stable = {key: value for key, value in right.items() if key != "msg_id"}
        return left_stable == right_stable

    def record(self, user_id: str, source: Any) -> None:
        """记录用户最近使用的聊天渠道；IO 异常只记日志，不打断指令处理。"""
        uid = str(user_id or "").strip()
        data = self._clean_source(source)
        if not uid:
            return
        if not data.get("user_type"):
            data["user_type"] = "group" if data.get("group_id") else "direct"
        key = self._channel_key(data)
        if not key:
            return
        entry = dict(data)
        entry["key"] = key
        try:
            with self._lock:
                payload = self._read_raw()
                users = payload.setdefault("users", {})
                existing = users.get(uid)
                rows = list(existing) if isinstance(existing, list) else []
                if rows and isinstance(rows[0], dict) and self._same_channel_row(rows[0], entry):
                    return
                rows = [row for row in rows if isinstance(row, dict) and row.get("key") != key]
                rows.insert(0, entry)
                users[uid] = rows[: self._max_per_user]
                self._write_raw(payload)
        except (OSError, ValueError) as exc:
            logger.warning(f"[CloudGameUID] 记录用户聊天渠道失败({uid}): {exc!r}")

    async def record_async(self, user_id: str, source: object) -> None:
        """在线程池里写盘，供 async 调用方使用（避免阻塞事件循环）。"""
        await asyncio.to_thread(self.record, user_id, source)

    def list_channels(self, user_id: str) -> list[dict[str, str]]:
        uid = str(user_id or "").strip()
        if not uid:
            return []
        with self._lock:
            payload = self._read_raw()
            rows = payload.get("users", {}).get(uid)
            if not isinstance(rows, list):
                return []
            return [deepcopy(row) for row in rows if isinstance(row, dict)]

    def resolve(self, user_id: str, key: str) -> dict[str, str] | None:
        wanted = str(key or "").strip()
        if not wanted:
            return None
        for row in self.list_channels(user_id):
            if str(row.get("key") or "") == wanted or str(row.get("unified_msg_origin") or "") == wanted:
                return row
        return None
