from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
from pathlib import Path
from typing import Any

from .jsonstore import JsonStore
from .schedules import (
    DEFAULT_GAME_METADATA,
    filter_allowed_task_configs,
    filter_allowed_tasks,
)
from ..utils.sender import sanitize_token


def normalize_notify_channel_pref(raw: Any) -> str:
    """规范化通知渠道偏好；channel:<umo> 里的群标识保留原始大小写。"""
    value = str(raw or "auto").strip()
    lower = value.lower()
    if lower in ("auto", "private", "none"):
        return lower
    if lower.startswith("channel:"):
        return "channel:" + value[len("channel:"):]
    return "auto"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _quota_business_fields(quota: dict[str, object] | None) -> dict[str, object]:
    """Extract quota business fields while ignoring the volatile updated_at timestamp."""
    if not isinstance(quota, dict):
        return {}
    return {key: value for key, value in quota.items() if key != "updated_at"}


def build_account_tag(game_id: str, user_id: str, alias: str) -> str:
    safe_game = sanitize_token(str(game_id).lower(), "cgm", max_len=16)
    safe_uid = sanitize_token(str(user_id), "qq", max_len=32)
    safe_alias = sanitize_token(alias, "default", max_len=24)
    return f"{safe_game}_{safe_uid}_{safe_alias}"


def enforce_locked_task_configs(
    game_id: str,
    task_configs: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Enforce mandatory safety fields (e.g. Exit After Task = True) on per-user task overrides."""
    gid = str(game_id or "").strip().lower()
    meta = DEFAULT_GAME_METADATA.get(gid) or {}
    locked: dict[str, Any] = dict(meta.get("locked_task_fields") or {})
    cleaned: dict[str, dict[str, Any]] = {}
    for task_id, cfg in (task_configs or {}).items():
        tid = str(task_id or "").strip()
        if not tid or not isinstance(cfg, dict):
            continue
        item = deepcopy(cfg)
        for lock_key, lock_val in locked.items():
            if lock_key in item:
                item[lock_key] = lock_val
        cleaned[tid] = item
    return cleaned


@dataclass(slots=True)
class CGMBoundAccount:
    """A single bound cloud-game account belonging to a user, including per-user task config."""

    game_id: str
    alias: str
    account_tag: str
    bound_at: str
    last_login_at: str
    session_valid: bool = False
    auto_daily: bool = False
    auto_daily_order: int = 0
    tasks: list[str] = field(default_factory=list)
    task_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    regular_tasks: list[str] = field(default_factory=list)
    regular_task_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    extra_options: dict[str, Any] = field(default_factory=dict)
    last_cloud_quota: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, game_id: str, raw: dict[str, Any]) -> CGMBoundAccount | None:
        alias = str(raw.get("alias") or "").strip()
        account_tag = str(raw.get("account_tag") or "").strip()
        if not alias or not account_tag:
            return None
        gid = str(raw.get("game_id") or game_id or "").strip().lower()
        bound_at = str(raw.get("bound_at") or "")
        last_login_at = str(raw.get("last_login_at") or bound_at)
        raw_valid = raw.get("session_valid")
        session_valid = bool(raw_valid) if isinstance(raw_valid, bool) else bool(last_login_at)
        auto_daily = bool(raw.get("auto_daily", False))
        raw_order = raw.get("auto_daily_order", 0)
        auto_daily_order = int(raw_order) if isinstance(raw_order, int) else 0
        raw_tasks = raw.get("tasks")
        if isinstance(raw_tasks, list):
            cleaned_raw_tasks = [str(t).strip() for t in raw_tasks if str(t).strip()]
            tasks = filter_allowed_tasks(gid, cleaned_raw_tasks)
            if cleaned_raw_tasks and not tasks:
                meta = DEFAULT_GAME_METADATA.get(gid) or {}
                tasks = list(meta.get("default_tasks") or [])
        else:
            tasks = []
        raw_task_configs = raw.get("task_configs")
        task_configs: dict[str, dict[str, Any]] = {}
        if isinstance(raw_task_configs, dict):
            for tid, cfg in raw_task_configs.items():
                if str(tid).strip() and isinstance(cfg, dict):
                    task_configs[str(tid).strip()] = cfg
        task_configs = filter_allowed_task_configs(gid, task_configs)
        raw_regular_tasks = raw.get("regular_tasks")
        if isinstance(raw_regular_tasks, list):
            cleaned_regular_tasks = [str(t).strip() for t in raw_regular_tasks if str(t).strip()]
            regular_tasks = filter_allowed_tasks(gid, cleaned_regular_tasks)
            if cleaned_regular_tasks and not regular_tasks:
                meta = DEFAULT_GAME_METADATA.get(gid) or {}
                regular_tasks = list(meta.get("default_tasks") or [])
        else:
            regular_tasks = []
        raw_regular_configs = raw.get("regular_task_configs")
        regular_task_configs: dict[str, dict[str, Any]] = {}
        if isinstance(raw_regular_configs, dict):
            for tid, cfg in raw_regular_configs.items():
                if str(tid).strip() and isinstance(cfg, dict):
                    regular_task_configs[str(tid).strip()] = cfg
        regular_task_configs = filter_allowed_task_configs(gid, regular_task_configs)
        raw_extra = raw.get("extra_options")
        extra_options = deepcopy(raw_extra) if isinstance(raw_extra, dict) else {}
        raw_quota = raw.get("last_cloud_quota")
        last_cloud_quota = deepcopy(raw_quota) if isinstance(raw_quota, dict) else {}
        return cls(
            game_id=gid,
            alias=alias,
            account_tag=account_tag,
            bound_at=bound_at,
            last_login_at=last_login_at,
            session_valid=session_valid,
            auto_daily=auto_daily,
            auto_daily_order=auto_daily_order,
            tasks=tasks,
            task_configs=enforce_locked_task_configs(gid, task_configs),
            regular_tasks=regular_tasks,
            regular_task_configs=enforce_locked_task_configs(gid, regular_task_configs),
            extra_options=extra_options,
            last_cloud_quota=last_cloud_quota,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CGMBindingStore(JsonStore):
    """Thread-safe atomic JSON store mapping (game_id, user_id) to accounts & per-user task configs."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self._sanitized_migrated: bool = False
        # F31 延迟迁移会破坏测试（构造后立即检查磁盘已清洗），因此保留构造期迁移。
        if self.path.is_file():
            self.migrate_sanitized_configs()

    def _empty_payload(self) -> dict[str, object]:
        return {
            "games": {},
            "queue_seq": 0,
            "tag_seq": 0,
            "retired_tags": [],
        }

    def _normalize_payload(self, raw: object) -> dict[str, object] | None:
        if not isinstance(raw, dict) or not isinstance(raw.get("games"), dict):
            return None
        payload = {str(key): value for key, value in raw.items()}
        if not isinstance(payload.get("queue_seq"), int):
            payload["queue_seq"] = 0
        if not isinstance(payload.get("tag_seq"), int):
            payload["tag_seq"] = 0
        if not isinstance(payload.get("retired_tags"), list):
            payload["retired_tags"] = []
        return payload

    def _migrate_payload(self, payload: dict[str, object]) -> bool:
        migrated = self._sanitize_payload_locked(payload)
        self._sanitized_migrated = True
        return migrated > 0

    def _sanitize_payload_locked(self, payload: dict[str, Any]) -> int:
        """Sanitize all bound accounts in-place and return the count of modified accounts."""
        migrated = 0
        games = payload.get("games")
        if not isinstance(games, dict):
            return 0
        for raw_gid, bucket in games.items():
            gid = str(raw_gid or "").strip().lower()
            if not gid or not isinstance(bucket, dict):
                continue
            users = bucket.get("users")
            if not isinstance(users, dict):
                continue
            for uid, entry in list(users.items()):
                if not isinstance(entry, dict):
                    continue
                raw_accounts = entry.get("accounts")
                if not isinstance(raw_accounts, list):
                    continue
                user_changed = False
                sanitized_accounts: list[CGMBoundAccount] = []
                for item in raw_accounts:
                    if not isinstance(item, dict):
                        continue
                    acc = CGMBoundAccount.from_dict(gid, item)
                    if acc is None:
                        continue
                    raw_tasks = item.get("tasks") if isinstance(item.get("tasks"), list) else []
                    raw_cfgs = item.get("task_configs") if isinstance(item.get("task_configs"), dict) else {}
                    if raw_tasks != acc.tasks or raw_cfgs != acc.task_configs:
                        user_changed = True
                        migrated += 1
                    sanitized_accounts.append(acc)
                if user_changed:
                    active_alias = str(entry.get("active_alias") or "").strip()
                    aliases = {a.alias for a in sanitized_accounts}
                    if active_alias not in aliases:
                        active_alias = sanitized_accounts[0].alias if sanitized_accounts else ""
                    users[uid] = {
                        "active_alias": active_alias,
                        "accounts": [a.to_dict() for a in sanitized_accounts],
                    }
        return migrated

    def migrate_sanitized_configs(self) -> int:
        """Persist sanitized tasks/task_configs (e.g. stripping disallowed tasks & hidden fields) to disk."""
        with self._lock:
            if not self.path.is_file():
                return 0
            payload = self._read_raw(run_migration=False)
            migrated = self._sanitize_payload_locked(payload)
            self._sanitized_migrated = True
            if migrated > 0:
                self._write_raw(payload)
            return migrated

    @staticmethod
    def _parse_user_entry(game_id: str, entry: Any) -> tuple[list[CGMBoundAccount], str]:
        if not isinstance(entry, dict):
            return [], ""
        raw_accounts = entry.get("accounts")
        accounts: list[CGMBoundAccount] = []
        if isinstance(raw_accounts, list):
            for item in raw_accounts:
                if isinstance(item, dict):
                    acc = CGMBoundAccount.from_dict(game_id, item)
                    if acc is not None:
                        accounts.append(acc)
        active_alias = str(entry.get("active_alias") or "").strip()
        aliases = {acc.alias for acc in accounts}
        if active_alias not in aliases:
            active_alias = accounts[0].alias if accounts else ""
        return accounts, active_alias

    @staticmethod
    def _resolve_in_accounts(
        accounts: list[CGMBoundAccount],
        active_alias: str,
        selector: str | None = None,
    ) -> CGMBoundAccount | None:
        if not accounts:
            return None
        if selector is None or not selector.strip():
            for acc in accounts:
                if acc.alias == active_alias:
                    return acc
            return accounts[0]
        query = selector.strip()
        if query.isdigit():
            idx = int(query) - 1
            if 0 <= idx < len(accounts):
                return accounts[idx]
        low = query.lower()
        for acc in accounts:
            if acc.alias.lower() == low or acc.account_tag.lower() == low:
                return acc
        return None

    def _game_users_locked(self, payload: dict[str, Any], game_id: str) -> dict[str, Any]:
        gid = str(game_id or "").strip().lower()
        games = payload.setdefault("games", {})
        game_bucket = games.setdefault(gid, {})
        if not isinstance(game_bucket, dict):
            game_bucket = {}
            games[gid] = game_bucket
        users = game_bucket.setdefault("users", {})
        if not isinstance(users, dict):
            users = {}
            game_bucket["users"] = users
        return users

    def list_accounts(self, game_id: str, user_id: str) -> tuple[list[CGMBoundAccount], str]:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            return self._parse_user_entry(gid, users.get(uid))

    def list_user_games(self, user_id: str) -> dict[str, tuple[list[CGMBoundAccount], str]]:
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            result: dict[str, tuple[list[CGMBoundAccount], str]] = {}
            for gid, bucket in payload.get("games", {}).items():
                if not isinstance(bucket, dict):
                    continue
                users = bucket.get("users")
                if not isinstance(users, dict) or uid not in users:
                    continue
                accounts, active_alias = self._parse_user_entry(str(gid), users.get(uid))
                if accounts:
                    result[str(gid)] = (accounts, active_alias)
            return result

    def get_active_account(self, game_id: str, user_id: str) -> CGMBoundAccount | None:
        accounts, active_alias = self.list_accounts(game_id, user_id)
        return self._resolve_in_accounts(accounts, active_alias, None)

    def resolve_account(
        self,
        game_id: str,
        user_id: str,
        selector: str | None = None,
    ) -> CGMBoundAccount | None:
        accounts, active_alias = self.list_accounts(game_id, user_id)
        return self._resolve_in_accounts(accounts, active_alias, selector)

    def _allocate_fresh_tag_locked(
        self,
        payload: dict[str, Any],
        game_id: str,
        user_id: str,
        alias: str,
    ) -> str:
        gid = str(game_id or "").strip().lower()
        base_tag = build_account_tag(gid, user_id, alias)
        retired = {str(t).lower() for t in payload.get("retired_tags", [])}
        in_use: set[str] = set()
        for g_key, bucket in payload.get("games", {}).items():
            if not isinstance(bucket, dict):
                continue
            for entry in (bucket.get("users") or {}).values():
                accs, _ = self._parse_user_entry(str(g_key), entry)
                for acc in accs:
                    in_use.add(acc.account_tag.lower())

        taken = retired | in_use
        if base_tag.lower() not in taken:
            return base_tag

        seq = int(payload.get("tag_seq", 0))
        while True:
            seq += 1
            candidate = f"{base_tag}_{seq}"
            if candidate.lower() not in taken:
                payload["tag_seq"] = seq
                return candidate

    def allocate_alias_and_tag(
        self,
        game_id: str,
        user_id: str,
        requested_alias: str | None = None,
        *,
        force_new_tag: bool = False,
    ) -> tuple[str, str]:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            existing_by_lower = {acc.alias.lower(): acc for acc in accounts}

            if requested_alias and requested_alias.strip():
                cleaned = sanitize_token(requested_alias, "账号", max_len=24)
                if cleaned.lower() in existing_by_lower:
                    existing = existing_by_lower[cleaned.lower()]
                    if not force_new_tag:
                        return existing.alias, existing.account_tag
                    retired_list = payload.setdefault("retired_tags", [])
                    if existing.account_tag not in retired_list:
                        retired_list.append(existing.account_tag)
                    new_tag = self._allocate_fresh_tag_locked(payload, gid, uid, existing.alias)
                    self._write_raw(payload)
                    return existing.alias, new_tag
                new_tag = self._allocate_fresh_tag_locked(payload, gid, uid, cleaned)
                if new_tag != build_account_tag(gid, uid, cleaned):
                    self._write_raw(payload)
                return cleaned, new_tag

            if force_new_tag and accounts:
                active = self._resolve_in_accounts(accounts, active_alias, None)
                if active is not None:
                    retired_list = payload.setdefault("retired_tags", [])
                    if active.account_tag not in retired_list:
                        retired_list.append(active.account_tag)
                    new_tag = self._allocate_fresh_tag_locked(payload, gid, uid, active.alias)
                    self._write_raw(payload)
                    return active.alias, new_tag

            index = 1
            while f"账号{index}".lower() in existing_by_lower:
                index += 1
            alias = f"账号{index}"
            new_tag = self._allocate_fresh_tag_locked(payload, gid, uid, alias)
            if new_tag != build_account_tag(gid, uid, alias):
                self._write_raw(payload)
            return alias, new_tag

    def bind_account(
        self,
        game_id: str,
        user_id: str,
        alias: str,
        account_tag: str,
        *,
        set_active: bool = True,
        session_valid: bool = True,
    ) -> CGMBoundAccount:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        now = _now_iso()
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            updated: CGMBoundAccount | None = None
            for idx, existing in enumerate(accounts):
                if (
                    existing.alias.lower() == alias.lower()
                    or existing.account_tag.lower() == account_tag.lower()
                ):
                    updated = CGMBoundAccount(
                        game_id=gid,
                        alias=alias,
                        account_tag=account_tag,
                        bound_at=existing.bound_at or now,
                        last_login_at=now,
                        session_valid=session_valid,
                        auto_daily=existing.auto_daily,
                        auto_daily_order=existing.auto_daily_order,
                        tasks=list(existing.tasks),
                        task_configs=deepcopy(existing.task_configs),
                        regular_tasks=list(existing.regular_tasks),
                        regular_task_configs=deepcopy(existing.regular_task_configs),
                        extra_options=deepcopy(existing.extra_options),
                        last_cloud_quota=deepcopy(existing.last_cloud_quota),
                    )
                    accounts[idx] = updated
                    break
            if updated is None:
                updated = CGMBoundAccount(
                    game_id=gid,
                    alias=alias,
                    account_tag=account_tag,
                    bound_at=now,
                    last_login_at=now,
                    session_valid=session_valid,
                )
                accounts.append(updated)

            new_active = updated.alias if set_active or not active_alias else active_alias
            users[uid] = {
                "active_alias": new_active,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return updated

    def set_session_valid(self, game_id: str, user_id: str, account_tag: str, valid: bool) -> None:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            changed = False
            for acc in accounts:
                if acc.account_tag == account_tag:
                    acc.session_valid = bool(valid)
                    if valid:
                        acc.last_login_at = _now_iso()
                    changed = True
                    break
            if changed:
                users[uid] = {
                    "active_alias": active_alias,
                    "accounts": [acc.to_dict() for acc in accounts],
                }
                self._write_raw(payload)

    def set_auto_daily(
        self,
        game_id: str,
        user_id: str,
        selector: str | None,
        *,
        enabled: bool,
    ) -> tuple[CGMBoundAccount | None, str]:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None, "not_found"
            if enabled and not target.session_valid:
                return target, "session_invalid"

            target.auto_daily = bool(enabled)
            if enabled:
                if target.auto_daily_order <= 0:
                    next_seq = int(payload.get("queue_seq", 0)) + 1
                    payload["queue_seq"] = next_seq
                    target.auto_daily_order = next_seq
            else:
                target.auto_daily_order = 0

            users[uid] = {
                "active_alias": active_alias,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return target, "ok"

    def set_auto_daily_notify_channel(
        self,
        game_id: str,
        user_id: str,
        account_tag: str,
        channel: str,
    ) -> CGMBoundAccount | None:
        """记录账号已绑定的自动每日通知渠道（auto / private / none / channel:<key>）。"""
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        tag = str(account_tag or "").strip()
        clean = normalize_notify_channel_pref(channel)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target: CGMBoundAccount | None = None
            for acc in accounts:
                if acc.account_tag == tag:
                    target = acc
                    break
            if target is None:
                return None
            extra = dict(target.extra_options or {})
            extra["auto_daily_notify_channel"] = clean
            target.extra_options = extra
            users[uid] = {
                "active_alias": active_alias,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return target

    def update_task_profile(
        self,
        game_id: str,
        user_id: str,
        selector: str | None,
        *,
        tasks: list[str] | None = None,
        task_configs: dict[str, dict[str, Any]] | None = None,
        regular_tasks: list[str] | None = None,
        regular_task_configs: dict[str, dict[str, Any]] | None = None,
        extra_options: dict[str, Any] | None = None,
        auto_daily: bool | None = None,
    ) -> tuple[CGMBoundAccount | None, str]:
        """Atomically update a user's daily/regular task profiles and auto_daily."""
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None, "not_found"

            if auto_daily is not None:
                if auto_daily and not target.session_valid:
                    return target, "session_invalid"
                target.auto_daily = bool(auto_daily)
                if auto_daily:
                    if target.auto_daily_order <= 0:
                        next_seq = int(payload.get("queue_seq", 0)) + 1
                        payload["queue_seq"] = next_seq
                        target.auto_daily_order = next_seq
                else:
                    target.auto_daily_order = 0

            if tasks is not None:
                cleaned_tasks = [str(t).strip() for t in tasks if str(t).strip()]
                filtered_tasks = filter_allowed_tasks(gid, cleaned_tasks)
                if cleaned_tasks and not filtered_tasks:
                    meta = DEFAULT_GAME_METADATA.get(gid) or {}
                    filtered_tasks = list(meta.get("default_tasks") or [])
                target.tasks = filtered_tasks

            if task_configs is not None:
                target.task_configs = enforce_locked_task_configs(
                    gid,
                    filter_allowed_task_configs(gid, task_configs),
                )

            if regular_tasks is not None:
                cleaned_regular_tasks = [str(t).strip() for t in regular_tasks if str(t).strip()]
                filtered_regular_tasks = filter_allowed_tasks(gid, cleaned_regular_tasks)
                if cleaned_regular_tasks and not filtered_regular_tasks:
                    meta = DEFAULT_GAME_METADATA.get(gid) or {}
                    filtered_regular_tasks = list(meta.get("default_tasks") or [])
                target.regular_tasks = filtered_regular_tasks

            if regular_task_configs is not None:
                target.regular_task_configs = enforce_locked_task_configs(
                    gid,
                    filter_allowed_task_configs(gid, regular_task_configs),
                )

            if extra_options is not None:
                cleaned_extra: dict[str, Any] = {}
                for key in ("workflow_name", "workflow_step_path", "one_dragon_config", "plan_id"):
                    val = extra_options.get(key)
                    if isinstance(val, str) and val.strip():
                        cleaned_extra[key] = val.strip()
                if "use_paid_time" in extra_options and extra_options.get("use_paid_time") is not None:
                    cleaned_extra["use_paid_time"] = bool(extra_options["use_paid_time"])
                elif "use_paid_time" in (target.extra_options or {}):
                    cleaned_extra["use_paid_time"] = bool(target.extra_options["use_paid_time"])
                if "auto_daily_notify_channel" in extra_options:
                    cleaned_extra["auto_daily_notify_channel"] = normalize_notify_channel_pref(
                        extra_options.get("auto_daily_notify_channel")
                    )
                elif "auto_daily_notify_channel" in (target.extra_options or {}):
                    cleaned_extra["auto_daily_notify_channel"] = normalize_notify_channel_pref(
                        target.extra_options.get("auto_daily_notify_channel")
                    )
                target.extra_options = cleaned_extra

            users[uid] = {
                "active_alias": active_alias,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return target, "ok"

    def set_use_paid_time(
        self,
        game_id: str,
        user_id: str,
        selector: str | None,
        *,
        enabled: bool,
    ) -> CGMBoundAccount | None:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None
            target.extra_options["use_paid_time"] = bool(enabled)
            users[uid] = {
                "active_alias": active_alias,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return target

    def reset_task_profile(
        self,
        game_id: str,
        user_id: str,
        selector: str | None,
        *,
        task_id: str | None = None,
        profile: str | None = None,
    ) -> CGMBoundAccount | None:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None
            profile_key = str(profile or "").strip().lower()
            if task_id and task_id.strip():
                tid = task_id.strip()
                if profile_key == "regular":
                    target.regular_task_configs.pop(tid, None)
                elif profile_key == "daily":
                    target.task_configs.pop(tid, None)
                else:
                    target.task_configs.pop(tid, None)
                    target.regular_task_configs.pop(tid, None)
            else:
                target.tasks = []
                target.task_configs = {}
                target.regular_tasks = []
                target.regular_task_configs = {}
                target.extra_options = {}
            users[uid] = {
                "active_alias": active_alias,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return target

    def update_cloud_quota(
        self,
        game_id: str,
        user_id: str,
        alias: str | None,
        quota: dict[str, Any] | None,
    ) -> CGMBoundAccount | None:
        """Persist latest checked cloud-game pass/playtime quota snapshot for a bound account."""
        if not isinstance(quota, dict) or not quota.get("checked"):
            return None
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target = self._resolve_in_accounts(accounts, active_alias, alias)
            if target is None:
                return None
            saved_quota = deepcopy(quota)
            saved_quota.setdefault("updated_at", _now_iso())
            if _quota_business_fields(target.last_cloud_quota) == _quota_business_fields(saved_quota):
                # 业务字段未变化时跳过写盘，避免轮询把整份绑定库反复重写。
                return target
            target.last_cloud_quota = saved_quota
            users[uid] = {
                "active_alias": active_alias,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return target

    def switch_account(self, game_id: str, user_id: str, selector: str) -> CGMBoundAccount | None:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None
            users[uid] = {
                "active_alias": target.alias,
                "accounts": [acc.to_dict() for acc in accounts],
            }
            self._write_raw(payload)
            return target

    def unbind_account(self, game_id: str, user_id: str, selector: str) -> CGMBoundAccount | None:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None
            retired_list = payload.setdefault("retired_tags", [])
            if target.account_tag not in retired_list:
                retired_list.append(target.account_tag)
            remaining = [acc for acc in accounts if acc.account_tag != target.account_tag]
            if remaining:
                new_active = (
                    active_alias
                    if any(acc.alias == active_alias for acc in remaining)
                    else remaining[0].alias
                )
                users[uid] = {
                    "active_alias": new_active,
                    "accounts": [acc.to_dict() for acc in remaining],
                }
            else:
                users.pop(uid, None)
            self._write_raw(payload)
            return target

    def all_bindings_for_game(self, game_id: str) -> dict[str, tuple[list[CGMBoundAccount], str]]:
        gid = str(game_id or "").strip().lower()
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            result: dict[str, tuple[list[CGMBoundAccount], str]] = {}
            for uid, entry in users.items():
                accounts, active_alias = self._parse_user_entry(gid, entry)
                if accounts:
                    result[str(uid)] = (accounts, active_alias)
            return result

    def list_all_accounts(
        self,
        game_id: str | None = None,
        *,
        only_auto_daily: bool = False,
    ) -> list[dict[str, Any]]:
        target_gid = str(game_id or "").strip().lower()
        with self._lock:
            payload = self._read_raw()
            items: list[dict[str, Any]] = []
            for raw_gid, bucket in payload.get("games", {}).items():
                gid = str(raw_gid or "").strip().lower()
                if not gid or not isinstance(bucket, dict):
                    continue
                if target_gid and gid != target_gid:
                    continue
                users = bucket.get("users")
                if not isinstance(users, dict):
                    continue
                for raw_uid, entry in users.items():
                    uid = str(raw_uid)
                    accounts, active_alias = self._parse_user_entry(gid, entry)
                    for acc in accounts:
                        if only_auto_daily and not acc.auto_daily:
                            continue
                        items.append(
                            {
                                "game_id": gid,
                                "user_id": uid,
                                "alias": acc.alias,
                                "account_tag": acc.account_tag,
                                "is_active": acc.alias == active_alias,
                                "auto_daily": acc.auto_daily,
                                "auto_daily_order": acc.auto_daily_order,
                                "session_valid": acc.session_valid,
                                "tasks": list(acc.tasks),
                                "bound_at": acc.bound_at,
                                "last_login_at": acc.last_login_at,
                                "updated_at": acc.last_login_at or acc.bound_at,
                                "last_cloud_quota": deepcopy(acc.last_cloud_quota),
                            }
                        )
            items.sort(key=lambda row: (row["game_id"], row["user_id"], row["alias"]))
            return items

    def has_any_auto_daily(self, game_id: str, user_id: str) -> bool:
        accounts, _ = self.list_accounts(game_id, user_id)
        return any(acc.auto_daily for acc in accounts)

    def disable_all_auto_daily(self, game_id: str, user_id: str) -> list[CGMBoundAccount]:
        gid = str(game_id or "").strip().lower()
        uid = str(user_id)
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, gid)
            accounts, active_alias = self._parse_user_entry(gid, users.get(uid))
            if not accounts:
                return []
            disabled: list[CGMBoundAccount] = []
            for acc in accounts:
                if acc.auto_daily or acc.auto_daily_order:
                    acc.auto_daily = False
                    acc.auto_daily_order = 0
                    disabled.append(acc)
            if disabled:
                users[uid] = {
                    "active_alias": active_alias,
                    "accounts": [acc.to_dict() for acc in accounts],
                }
                self._write_raw(payload)
            return disabled

    def list_auto_daily_queue(
        self,
        game_id: str,
        *,
        only_valid_session: bool = True,
    ) -> list[tuple[str, CGMBoundAccount]]:
        items: list[tuple[int, str, CGMBoundAccount]] = []
        for uid, (accounts, _) in self.all_bindings_for_game(game_id).items():
            for acc in accounts:
                if not acc.auto_daily:
                    continue
                if only_valid_session and not acc.session_valid:
                    continue
                items.append((acc.auto_daily_order, uid, acc))
        items.sort(key=lambda entry: (entry[0] or 10**9, entry[1], entry[2].alias))
        return [(uid, acc) for _, uid, acc in items]

    def summary_stats(self) -> dict[str, dict[str, int]]:
        with self._lock:
            payload = self._read_raw()
            stats: dict[str, dict[str, int]] = {}
            for gid, bucket in payload.get("games", {}).items():
                if not isinstance(bucket, dict):
                    continue
                users = bucket.get("users")
                if not isinstance(users, dict):
                    continue
                user_count = 0
                acc_count = 0
                daily_count = 0
                for entry in users.values():
                    accs, _ = self._parse_user_entry(str(gid), entry)
                    if not accs:
                        continue
                    user_count += 1
                    acc_count += len(accs)
                    daily_count += sum(1 for a in accs if a.auto_daily and a.session_valid)
                stats[str(gid)] = {
                    "users": user_count,
                    "accounts": acc_count,
                    "auto_daily": daily_count,
                }
            return stats

    def migrate_from_legacy_okww(self, legacy_path: Path) -> dict[str, int]:
        """Idempotently migrate accounts from legacy okww_bindings.json into cgm_bindings.json (okww)."""
        if not legacy_path.is_file():
            return {"imported": 0, "skipped": 0}
        try:
            legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"imported": 0, "skipped": 0}
        legacy_users = legacy.get("users") if isinstance(legacy, dict) else None
        if not isinstance(legacy_users, dict):
            return {"imported": 0, "skipped": 0}

        imported = 0
        skipped = 0
        with self._lock:
            payload = self._read_raw()
            users = self._game_users_locked(payload, "okww")
            for uid, entry in legacy_users.items():
                if not isinstance(entry, dict):
                    continue
                raw_accs = entry.get("accounts")
                if not isinstance(raw_accs, list):
                    continue
                existing_accs, active_alias = self._parse_user_entry("okww", users.get(str(uid)))
                existing_tags = {a.account_tag.lower() for a in existing_accs}
                existing_aliases = {a.alias.lower() for a in existing_accs}
                changed = False
                for item in raw_accs:
                    if not isinstance(item, dict):
                        continue
                    acc = CGMBoundAccount.from_dict("okww", item)
                    if acc is None:
                        continue
                    if acc.account_tag.lower() in existing_tags or acc.alias.lower() in existing_aliases:
                        skipped += 1
                        continue
                    if acc.auto_daily and acc.auto_daily_order <= 0:
                        next_seq = int(payload.get("queue_seq", 0)) + 1
                        payload["queue_seq"] = next_seq
                        acc.auto_daily_order = next_seq
                    existing_accs.append(acc)
                    existing_tags.add(acc.account_tag.lower())
                    existing_aliases.add(acc.alias.lower())
                    imported += 1
                    changed = True
                if changed:
                    preferred_active = str(entry.get("active_alias") or "").strip()
                    new_active = (
                        active_alias
                        if active_alias and any(a.alias == active_alias for a in existing_accs)
                        else (
                            preferred_active
                            if preferred_active and any(a.alias == preferred_active for a in existing_accs)
                            else existing_accs[0].alias
                        )
                    )
                    users[str(uid)] = {
                        "active_alias": new_active,
                        "accounts": [a.to_dict() for a in existing_accs],
                    }
            if imported > 0:
                self._write_raw(payload)
        return {"imported": imported, "skipped": skipped}
