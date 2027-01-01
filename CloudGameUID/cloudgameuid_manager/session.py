from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import time
import traceback
from typing import Any

from gsuid_core.logger import logger

from .bindings import CGMBindingStore, CGMBoundAccount, enforce_locked_task_configs
from .client import CGMClientError, CGMMaintenanceError, CloudGameManagerClient
from .profile_usage import record_profile_use
from .schedules import (
    DEFAULT_GAME_METADATA,
    PERSONAL_TASK_WHITELIST,
    CGMGameScheduleStore,
    CGMSchemaCacheStore,
    apply_required_task_config_defaults,
    filter_allowed_task_configs,
    filter_allowed_tasks,
)
from .user_web import (
    CGM_LOGIN_STORE,
    CGM_USER_ROUTE_PREFIX,
    UnifiedLoginSession,
    UnifiedLoginSessionStore,
    build_login_link_message,
    format_tasks_display_label,
    resolve_task_key_alias,
)
from ..utils.sender import (
    SendFunc,
    format_duration,
    is_bot_owner,
    mask_user_id,
    safe_send,
    send_at_user,
)

QueueSendResolver = Callable[[str, str, CGMBoundAccount], Awaitable[SendFunc | None]]
AccountTagRotatedCallback = Callable[[str, str, str, CGMBoundAccount], Awaitable[Any]]

_TERMINAL_QUEUE_STATES = frozenset({"completed", "failed", "timeout", "cancelled"})
# CloudGameManager statuses meaning the task left the queue and is executing (browser lease + game run).
_EXECUTING_QUEUE_STATES = frozenset({"preparing", "running"})
EXIT_MAINTENANCE = 20
EXIT_LOGIN_REQUIRED = 21
_MAX_COMPLETION_WARNING_LEN = 200
DEFAULT_QUOTA_GRACE_SECONDS = 12.0
_LOGIN_QUEUE_GRACE_SECONDS = 120.0
_LOGIN_QUEUE_ERROR_LIMIT = 3
_LOGIN_QUEUE_EMPTY_STATUS_LIMIT = 5
_QUOTA_PERSIST_MIN_INTERVAL_SECONDS = 30.0


def _format_minutes_zh(total_minutes: int) -> str:
    mins = max(0, int(total_minutes))
    hours, rem = divmod(mins, 60)
    if hours > 0 and rem > 0:
        return f"{hours}小时{rem}分钟"
    if hours > 0:
        return f"{hours}小时"
    return f"{rem}分钟"


def format_cloud_quota_summary(quota: dict[str, Any] | None) -> str:
    """Format a checked cloud_quota dict into a concise pass + remaining playtime line."""
    if not isinstance(quota, dict) or not quota.get("checked"):
        return ""
    parts: list[str] = []
    pass_name = str(quota.get("pass_name") or "").strip() or "畅玩卡"
    has_pass = quota.get("has_pass")
    pass_days = quota.get("pass_days_left")
    pass_expire = str(quota.get("pass_expire_text") or "").strip()
    if has_pass is True:
        if isinstance(pass_days, (int, float)) and not isinstance(pass_days, bool) and pass_days >= 0:
            parts.append(f"🎫 {pass_name}：剩余 {int(pass_days)} 天")
        elif pass_expire:
            parts.append(f"🎫 {pass_name}：{pass_expire}")
        else:
            parts.append(f"🎫 {pass_name}：有效")
    elif has_pass is False:
        parts.append(f"🎫 {pass_name}：未开通")

    rem_text = str(quota.get("remaining_text") or "").strip()
    rem_min = quota.get("remaining_minutes")
    if rem_text:
        parts.append(f"⏱️ 可用时长：{rem_text}")
    elif isinstance(rem_min, (int, float)) and not isinstance(rem_min, bool) and rem_min >= 0:
        parts.append(f"⏱️ 可用时长：{_format_minutes_zh(int(rem_min))}")

    return " | ".join(parts)


def _extract_cloud_quota(task: dict[str, Any]) -> dict[str, Any] | None:
    res = task.get("result")
    if isinstance(res, dict) and isinstance(res.get("cloud_quota"), dict):
        return dict(res["cloud_quota"])
    top = task.get("cloud_quota")
    if isinstance(top, dict):
        return dict(top)
    return None


def _quota_signature(quota: dict[str, object] | None) -> str:
    """Stable signature of a quota snapshot, ignoring the volatile updated_at timestamp."""
    if not isinstance(quota, dict):
        return ""
    return json.dumps(
        {key: value for key, value in quota.items() if key != "updated_at"},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )


def _is_no_playtime_result(task: dict[str, Any]) -> bool:
    res = task.get("result")
    if isinstance(res, dict):
        stop_reason = str(res.get("stop_reason") or "").strip().lower()
        if stop_reason == "no_playtime":
            return True
        last_result = str(res.get("last_result") or "").strip().lower()
        if last_result in ("no_playtime", "zero_duration"):
            return True
        quota = res.get("cloud_quota")
        if isinstance(quota, dict) and quota.get("exhausted") is True:
            return True
    quota_top = task.get("cloud_quota")
    if isinstance(quota_top, dict) and quota_top.get("exhausted") is True:
        return True
    return False


def _is_login_required_result(task: dict[str, Any]) -> bool:
    err = str(task.get("error") or "").lower()
    res = task.get("result")
    res_str = ""
    if isinstance(res, dict):
        last_result = str(res.get("last_result") or "").lower()
        exit_code = res.get("last_exit_code")
        if last_result == "maintenance" or exit_code == EXIT_MAINTENANCE:
            return False
        if last_result == "login_required" or exit_code == EXIT_LOGIN_REQUIRED:
            return True
        res_str = str(res.get("last_error") or res.get("error") or "").lower()
    if "maintenance" in err or "维护" in err:
        return False
    combined = f"{err} {res_str}"
    return any(k in combined for k in ("login_required", "登录态", "未登录", "重新登录", "need_login"))


def _extract_completion_warning(task: dict[str, Any], *, max_len: int = _MAX_COMPLETION_WARNING_LEN) -> str:
    """Extract and sanitize a non-fatal completion warning from ``task['result']``."""
    res = task.get("result")
    if not isinstance(res, dict):
        return ""
    raw = ""
    for key in ("warning", "last_warning"):
        val = res.get(key)
        if val is None:
            continue
        if isinstance(val, (list, tuple)):
            text = "；".join(part for item in val if (part := " ".join(str(item).split())))
        else:
            text = " ".join(str(val).split())
        if text:
            raw = text
            break
    if not raw:
        return ""
    if len(raw) > max_len:
        return raw[: max(1, max_len - 1)].rstrip() + "…"
    return raw


def _parse_iso_timestamp(value: Any) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        logger.debug(f"[CloudGameUID] 忽略无法解析的时间戳 {raw!r}: {exc}")
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def compute_task_elapsed(task: dict[str, Any], tracked: TrackedCGMTask) -> float | None:
    """Single-task execution seconds (queue-wait excluded), or None when it is unknown.

    Prefers CloudGameManager's own ``started_at`` / ``finished_at`` (set when the task leaves the queue and
    when it terminates); falls back to the moment this watcher first observed the task executing.
    """
    started = _parse_iso_timestamp(task.get("started_at"))
    finished = _parse_iso_timestamp(task.get("finished_at"))
    if started is not None and finished is not None and finished >= started:
        return finished - started
    if tracked.running_since is not None:
        return max(0.0, time.monotonic() - tracked.running_since)
    return None


@dataclass(slots=True)
class TrackedCGMTask:
    cgm_task_id: str
    game_id: str
    game_label: str
    kind: str  # "login_session" | "run_tasks" | "single_task"
    user_id: str
    alias: str
    account_tag: str
    send: SendFunc | None
    cmd_prefix: str
    is_auto_daily: bool = False
    tasks_label: str = ""
    started_at: float = field(default_factory=time.monotonic)  # submit time (includes queue wait)
    running_since: float | None = None  # monotonic time execution was first observed (excludes queue wait)
    start_notified: bool = False
    login_token: str = ""
    inline_request_id: str = ""
    source_channel: dict[str, str] = field(default_factory=dict)
    client: CloudGameManagerClient | None = None
    bg_task: asyncio.Task[None] | None = None


class CGMSessionManager:
    """Unified CloudGameManager session & queue tracker for login, manual runs, and auto-daily."""

    def __init__(
        self,
        *,
        bindings: CGMBindingStore,
        schedules: CGMGameScheduleStore,
        login_store: UnifiedLoginSessionStore | None = None,
        schema_cache: CGMSchemaCacheStore | None = None,
        quota_grace_seconds: float = DEFAULT_QUOTA_GRACE_SECONDS,
        on_account_tag_rotated: AccountTagRotatedCallback | None = None,
        on_login_channel_bound: Callable[[str, str, CGMBoundAccount, dict[str, str]], Awaitable[None]] | None = None,
    ) -> None:
        self.bindings = bindings
        self.schedules = schedules
        self.login_store = login_store or CGM_LOGIN_STORE
        self.schema_cache = schema_cache
        self.quota_grace_seconds = max(0.0, float(quota_grace_seconds))
        self.on_account_tag_rotated = on_account_tag_rotated
        self.on_login_channel_bound = on_login_channel_bound
        self._tracked: dict[str, TrackedCGMTask] = {}
        self._submitting_run_keys: set[tuple[str, str]] = set()
        self._inline_login_results: dict[str, dict[str, Any]] = {}
        self._inline_login_owners: dict[str, str] = {}
        # 锁延迟到首次使用时按当前事件循环创建，避免热重载后复用绑定在旧 loop 上的锁。
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _set_inline_login_result(self, request_id: str, result: dict[str, Any]) -> None:
        if not request_id:
            return
        self._inline_login_results[request_id] = dict(result)
        if len(self._inline_login_results) > 64:
            for key in list(self._inline_login_results.keys())[:-64]:
                self._inline_login_results.pop(key, None)

    def get_inline_login_result(
        self, request_id: str, user_id: str = ""
    ) -> dict[str, Any] | None:
        rid = str(request_id or "")
        if user_id and not self._inline_request_owned_by(rid, user_id):
            return None
        result = self._inline_login_results.get(rid)
        return dict(result) if isinstance(result, dict) else None

    def _inline_request_owned_by(self, request_id: str, user_id: str) -> bool:
        rid = str(request_id or "").strip()
        owner = self._inline_login_owners.get(rid)
        if owner is None:
            return True
        return owner == str(user_id or "").strip()

    async def start_inline_login(
        self,
        client: CloudGameManagerClient,
        *,
        game_id: str,
        user_id: str,
        requested_alias: str | None = None,
        login_ttl: float = 300.0,
        is_group: bool = False,
        require_chat_confirm: bool = False,
        poll_interval: float = 3.0,
        source_channel: dict[str, str] | None = None,
        force_relogin: bool = False,
    ) -> dict[str, Any]:
        """为网页面板内登录创建登录会话；不发送 QQ 链接，结果由轮询获取。"""
        request_id = secrets.token_urlsafe(12)

        async def _noop_send(_msg: Any) -> None:
            return None

        await self.start_web_login(
            client,
            game_id=game_id,
            user_id=user_id,
            requested_alias=requested_alias,
            send=_noop_send,
            cmd_prefix="cg",
            public_base_url="http://127.0.0.1",
            login_ttl=login_ttl,
            is_group=is_group,
            require_chat_confirm=require_chat_confirm,
            use_qr=False,
            bot_id="",
            temp_dir=None,
            poll_interval=poll_interval,
            # 默认复用已有登录态；只有显式要求重新登录/换号时才轮换 account_tag。
            force_relogin=force_relogin,
            inline_request_id=request_id,
            source_channel=source_channel,
        )
        result = self.get_inline_login_result(request_id)
        self._inline_login_owners[request_id] = str(user_id or "").strip()
        while len(self._inline_login_owners) > 128:
            self._inline_login_owners.pop(next(iter(self._inline_login_owners)), None)
        if result is not None:
            return result
        return {"ok": True, "queued": True, "request_id": request_id}

    async def cancel_inline_login(
        self,
        *,
        request_id: str = "",
        login_token: str = "",
        user_id: str = "",
    ) -> bool:
        """取消网页面板内尚未完成的登录会话，释放共享队列。"""
        rid = str(request_id or "").strip()
        tok = str(login_token or "").strip()
        async with self._get_lock():
            targets = [
                tracked
                for tracked in self._tracked.values()
                if tracked.kind == "login_session"
                and (
                    (rid and tracked.inline_request_id == rid)
                    or (tok and tracked.login_token == tok)
                )
                and (not user_id or str(tracked.user_id) == str(user_id))
            ]
        if not targets:
            return False
        for tracked in targets:
            if tracked.client is not None:
                try:
                    await tracked.client.cancel_task(tracked.cgm_task_id, reason="web_modal_closed")
                except CGMClientError as exc:
                    logger.debug(f"[CloudGameUID] 取消登录任务 #{tracked.cgm_task_id} 失败: {exc.message}")
            if tracked.login_token:
                self.login_store.revoke(tracked.login_token)
            if tracked.inline_request_id:
                self._set_inline_login_result(
                    tracked.inline_request_id,
                    {"ok": False, "message": "登录已取消。"},
                )
        return True

    @staticmethod
    def _log_bg_task_exception(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            logger.error(f"[CloudGameUID] 后台任务异常: {exc!r}\n{detail}")

    def _create_tracked_task(
        self,
        tracked: TrackedCGMTask,
        coro: Coroutine[object, object, None],
    ) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        task.add_done_callback(self._log_bg_task_exception)
        tracked.bg_task = task
        return task

    async def _save_cloud_quota(
        self,
        game_id: str,
        user_id: str,
        account_tag: str,
        quota: dict[str, object] | None,
    ) -> None:
        """在线程池里保存配额快照；写盘失败只记日志，不打断任务通知流程。"""
        if not isinstance(quota, dict) or not quota.get("checked"):
            return
        try:
            await asyncio.to_thread(
                self.bindings.update_cloud_quota,
                game_id,
                user_id,
                account_tag,
                quota,
            )
        except OSError as exc:
            logger.warning(f"[CloudGameUID] 保存 [{game_id}] 账号【{account_tag}】云游戏配额失败: {exc!r}")

    async def _persist_cloud_quota(self, tracked: TrackedCGMTask, quota: dict[str, object] | None) -> None:
        await self._save_cloud_quota(tracked.game_id, tracked.user_id, tracked.account_tag, quota)

    async def cleanup_orphan_login_tasks(self, client: CloudGameManagerClient) -> int:
        """清理上次插件实例遗留的 CloudGameUID 登录会话，释放登录队列。"""
        try:
            snap = await client.get_queue_snapshot(history_limit=0)
        except CGMClientError as exc:
            logger.warning(f"[CloudGameUID] 清理遗留登录会话失败: {exc.message}")
            return 0
        items: list[dict[str, Any]] = []
        for key in ("login_current",):
            cur = snap.get(key)
            if isinstance(cur, dict):
                items.append(cur)
        waiting = snap.get("login_waiting")
        if isinstance(waiting, list):
            items.extend(item for item in waiting if isinstance(item, dict))
        cancelled = 0
        for item in items:
            if str(item.get("kind") or "").lower() != "login_session":
                continue
            if str(item.get("source") or "").lower() != "cloudgameuid":
                continue
            tid = str(item.get("task_id") or "").strip()
            if not tid:
                continue
            try:
                await client.cancel_task(tid, reason="plugin_startup_cleanup")
                cancelled += 1
            except CGMClientError as exc:
                logger.warning(f"[CloudGameUID] 清理遗留登录会话 #{tid} 失败: {exc.message}")
        if cancelled:
            logger.info(f"[CloudGameUID] 已清理 {cancelled} 个遗留登录会话")
        return cancelled

    async def _bind_account_with_tag_migration(
        self,
        game_id: str,
        user_id: str,
        alias: str,
        account_tag: str,
        *,
        set_active: bool = True,
        session_valid: bool = True,
    ) -> CGMBoundAccount:
        accounts, _ = await asyncio.to_thread(self.bindings.list_accounts, game_id, user_id)
        prev = next(
            (
                acc
                for acc in accounts
                if acc.alias.lower() == alias.lower()
                or acc.account_tag.lower() == account_tag.lower()
            ),
            None,
        )
        old_tag = prev.account_tag if prev is not None else ""
        was_auto_daily = bool(prev.auto_daily) if prev is not None else False
        bound = await asyncio.to_thread(
            self.bindings.bind_account,
            game_id,
            user_id,
            alias,
            account_tag,
            set_active=set_active,
            session_valid=session_valid,
        )
        if (
            old_tag
            and old_tag != bound.account_tag
            and (was_auto_daily or bound.auto_daily)
            and self.on_account_tag_rotated is not None
        ):
            try:
                await self.on_account_tag_rotated(game_id, str(user_id), old_tag, bound)
            except Exception as exc:
                logger.warning(
                    f"[CloudGameUID] 账号标签轮换迁移回调失败({game_id}/{old_tag}->{bound.account_tag}): {exc}"
                )
        return bound

    def resolve_single_task_key(
        self,
        game_id: str,
        raw_task_name: str,
        *,
        account: CGMBoundAccount | None = None,
        catalog_tasks: Any = None,
    ) -> str:
        """Resolve a user-supplied single_task name or Chinese display label to its canonical task key."""
        gid = str(game_id or "").strip().lower()
        raw = str(raw_task_name or "").strip()
        if not raw:
            return ""
        cached_schema = (
            self.schema_cache.get(gid, allow_stale=True)
            if self.schema_cache is not None
            else None
        )
        known_keys = (
            list(account.task_configs.keys())
            if (account is not None and account.task_configs)
            else None
        )
        return resolve_task_key_alias(
            gid,
            raw,
            catalog_tasks=catalog_tasks,
            schema=cached_schema,
            known_keys=known_keys,
        )

    def format_tasks_label(
        self,
        game_id: str,
        task_ids: list[str] | tuple[str, ...],
        *,
        catalog_tasks: Any = None,
    ) -> str:
        """Format task keys into localized Chinese display names for chat replies & notifications."""
        gid = str(game_id or "").strip().lower()
        cached_schema = (
            self.schema_cache.get(gid, allow_stale=True)
            if self.schema_cache is not None
            else None
        )
        return format_tasks_display_label(
            gid,
            task_ids,
            catalog_tasks=catalog_tasks,
            schema=cached_schema,
        )

    def build_task_payload(
        self,
        game_id: str,
        account: CGMBoundAccount | None,
        *,
        default_tasks: list[str],
        single_task_name: str | None = None,
        catalog_tasks: Any = None,
        task_profile: str = "regular",
    ) -> tuple[str, dict[str, Any], str]:
        """Build CloudGameManager /api/queue/tasks payload including per-user task_config_overrides."""
        gid = game_id.strip().lower()
        profile_key = str(task_profile or "regular").strip().lower()
        if account is not None:
            if profile_key == "daily":
                profile_tasks = account.tasks
                profile_configs = account.task_configs
            elif account.regular_tasks:
                profile_tasks = account.regular_tasks
                profile_configs = account.regular_task_configs
            else:
                profile_tasks = account.tasks
                profile_configs = account.task_configs
        else:
            profile_tasks = []
            profile_configs = {}
        user_overrides = (
            enforce_locked_task_configs(gid, filter_allowed_task_configs(gid, profile_configs))
            if profile_configs
            else {}
        )
        overrides = deepcopy(user_overrides)
        extra = dict(account.extra_options) if (account is not None and account.extra_options) else {}

        if single_task_name:
            kind = "single_task"
            resolved_task = self.resolve_single_task_key(
                gid,
                single_task_name,
                account=account,
                catalog_tasks=catalog_tasks,
            )
            overrides = apply_required_task_config_defaults(gid, [resolved_task], overrides)
            overrides = enforce_locked_task_configs(gid, overrides)
            payload: dict[str, Any] = {
                "task": resolved_task,
                "exit_browser_after": True,
                "notify": False,
            }
            if resolved_task in overrides:
                payload["task_config_overrides"] = {resolved_task: overrides[resolved_task]}
            elif overrides:
                payload["task_config_overrides"] = overrides
            task_zh = self.format_tasks_label(gid, [resolved_task], catalog_tasks=catalog_tasks) or resolved_task
            desc = f"单任务【{task_zh}】"
        else:
            kind = "run_tasks"
            sanitized_user_tasks = (
                filter_allowed_tasks(gid, profile_tasks) if profile_tasks else []
            )
            allowed_defaults = filter_allowed_tasks(gid, default_tasks) or list(default_tasks)
            tasks_to_run = sanitized_user_tasks if sanitized_user_tasks else allowed_defaults
            overrides = apply_required_task_config_defaults(gid, tasks_to_run, overrides)
            overrides = enforce_locked_task_configs(gid, overrides)
            payload = {
                "tasks": tasks_to_run,
                "exit_browser_after": True,
                "notify": False,
            }
            if overrides:
                payload["task_config_overrides"] = overrides
            desc = "每日任务"

        for key in ("workflow_name", "workflow_step_path", "one_dragon_config", "plan_id"):
            if extra.get(key):
                payload[key] = extra[key]
        if "use_paid_time" in extra and extra.get("use_paid_time") is not None:
            payload["use_paid_time"] = bool(extra["use_paid_time"])
        return kind, payload, desc

    async def start_web_login(
        self,
        client: CloudGameManagerClient,
        *,
        game_id: str,
        user_id: str,
        requested_alias: str | None,
        send: SendFunc,
        cmd_prefix: str,
        public_base_url: str,
        login_ttl: float,
        is_group: bool,
        require_chat_confirm: bool = False,
        use_qr: bool = False,
        bot_id: str = "",
        temp_dir: Path | None = None,
        poll_interval: float = 3.0,
        force_relogin: bool = False,
        inline_request_id: str = "",
        source_channel: dict[str, str] | None = None,
    ) -> Any:
        gid = game_id.strip().lower()
        clean_base = public_base_url.strip().rstrip("/")
        if not clean_base:
            msg = (
                "❌ 未配置对外 HTTPS 反代地址（CGMPublicUrl），为保障账号安全拒绝回退明文 HTTP。\n"
                "请管理员在插件配置或「云游戏管理控制台」中填写 HTTPS 反代地址（如 https://bot.example.com）。"
            )
            if inline_request_id:
                self._set_inline_login_result(inline_request_id, {"ok": False, "message": msg})
                return None
            return msg

        sched = self.schedules.get(gid)
        game_label = sched.display_name
        meta = DEFAULT_GAME_METADATA.get(gid) or {}
        login_modes = list(meta.get("login_modes") or ["phone_sms", "captcha"])

        existing = (
            await asyncio.to_thread(self.bindings.resolve_account, gid, user_id, requested_alias)
            if (requested_alias and requested_alias.strip())
            else None
        )
        if requested_alias and requested_alias.strip():
            alias, account_tag = await asyncio.to_thread(
                self.bindings.allocate_alias_and_tag,
                gid,
                user_id,
                requested_alias,
                force_new_tag=force_relogin,
            )
        elif force_relogin:
            alias, account_tag = await asyncio.to_thread(
                self.bindings.allocate_alias_and_tag,
                gid,
                user_id,
                None,
                force_new_tag=True,
            )
            if existing is None:
                existing = await asyncio.to_thread(self.bindings.get_active_account, gid, user_id)
        else:
            # 未指定别名且未要求重新登录：默认复用当前账号的别名与标签，避免额外生成账号/Profile。
            active = await asyncio.to_thread(self.bindings.get_active_account, gid, user_id)
            if active is not None:
                existing = active
                alias, account_tag = active.alias, active.account_tag
            else:
                alias, account_tag = await asyncio.to_thread(
                    self.bindings.allocate_alias_and_tag,
                    gid,
                    user_id,
                    None,
                    force_new_tag=False,
                )

        allow_reuse_saved = (
            (not force_relogin)
            and (existing is not None)
            and existing.session_valid
            and existing.account_tag == account_tag
        )

        # Submit exclusive login_session into CloudGameManager global queue
        try:
            enq = await client.submit_task(
                game_id=gid,
                kind="login_session",
                account_tag=account_tag,
                payload={"alias": alias},
                source="cloudgameuid",
                requester={"user_id": str(user_id), "alias": alias},
                priority=10,
                timeout_sec=int(login_ttl) + 60,
            )
            record_profile_use(gid, account_tag)
        except CGMClientError as exc:
            msg = f"❌ 向 CloudGameManager 提交 [{game_label}] 登录会话失败：{exc.message}"
            if inline_request_id:
                self._set_inline_login_result(inline_request_id, {"ok": False, "message": msg})
                return None
            return msg

        task_obj = enq.get("task") if isinstance(enq.get("task"), dict) else {}
        cgm_task_id = str(task_obj.get("task_id") or "").strip()
        if not cgm_task_id:
            msg = f"❌ CloudGameManager 未返回有效的登录任务 ID（{game_label}）。"
            if inline_request_id:
                self._set_inline_login_result(inline_request_id, {"ok": False, "message": msg})
                return None
            return msg

        # Wait briefly (up to 12s) for queue to transition to running; if queued behind another task, monitor in background
        ready_task, is_running_now = await self._wait_until_running(client, cgm_task_id, max_wait=12.0)
        if ready_task and str(ready_task.get("status") or "") in _TERMINAL_QUEUE_STATES:
            err = str(ready_task.get("error") or "任务提前结束")
            msg = f"❌ [{game_label}] 登录会话启动失败：{err}"
            if inline_request_id:
                self._set_inline_login_result(inline_request_id, {"ok": False, "message": msg})
                return None
            return msg

        tracked = TrackedCGMTask(
            cgm_task_id=cgm_task_id,
            game_id=gid,
            game_label=game_label,
            kind="login_session",
            user_id=str(user_id),
            alias=alias,
            account_tag=account_tag,
            send=send,
            cmd_prefix=cmd_prefix,
            client=client,
            inline_request_id=inline_request_id,
            source_channel=dict(source_channel or {}),
        )
        async with self._get_lock():
            self._tracked[cgm_task_id] = tracked

        if is_running_now:
            immediate_payload = await self._prepare_and_start_login_session(
                client=client,
                tracked=tracked,
                clean_base=clean_base,
                login_modes=login_modes,
                login_ttl=login_ttl,
                is_group=is_group,
                require_chat_confirm=require_chat_confirm,
                use_qr=use_qr,
                bot_id=bot_id,
                temp_dir=temp_dir,
                poll_interval=poll_interval,
                allow_reuse_saved=allow_reuse_saved,
                was_queued=False,
                inline_request_id=inline_request_id,
            )
            return immediate_payload

        pos = int(enq.get("position") or 1)
        self._create_tracked_task(
            tracked,
            self._wait_and_run_queued_login(
                client=client,
                tracked=tracked,
                clean_base=clean_base,
                login_modes=login_modes,
                login_ttl=login_ttl,
                is_group=is_group,
                require_chat_confirm=require_chat_confirm,
                use_qr=use_qr,
                bot_id=bot_id,
                temp_dir=temp_dir,
                poll_interval=poll_interval,
                allow_reuse_saved=allow_reuse_saved,
                inline_request_id=inline_request_id,
            )
        )
        return (
            f"⏳ CloudGameManager 共享队列正忙，你的 [{game_label}] 网页登录（{alias}）"
            f"已加入优先排队（当前第 {pos} 位，任务 #{cgm_task_id}），轮到时将自动发送一次性登录链接。"
        )

    async def _wait_until_running(
        self,
        client: CloudGameManagerClient,
        task_id: str,
        *,
        max_wait: float,
    ) -> tuple[dict[str, Any] | None, bool]:
        deadline = time.monotonic() + max_wait
        last: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            try:
                last = await client.get_task(task_id)
            except CGMClientError:
                return last, False
            st = str(last.get("status") or "")
            if st == "running":
                return last, True
            if st in _TERMINAL_QUEUE_STATES:
                return last, False
            await asyncio.sleep(0.5)
        return last, False

    async def _notify_login_wait_failure(self, tracked: TrackedCGMTask, message: str) -> None:
        if tracked.inline_request_id:
            self._set_inline_login_result(tracked.inline_request_id, {"ok": False, "message": message})
        await send_at_user(tracked.send, tracked.user_id, message, logger_tag=tracked.game_label)

    async def _wait_and_run_queued_login(
        self,
        *,
        client: CloudGameManagerClient,
        tracked: TrackedCGMTask,
        clean_base: str,
        login_modes: list[str],
        login_ttl: float,
        is_group: bool,
        require_chat_confirm: bool,
        use_qr: bool,
        bot_id: str,
        temp_dir: Path | None,
        poll_interval: float,
        allow_reuse_saved: bool,
        inline_request_id: str = "",
    ) -> None:
        wait_budget = max(60.0, float(login_ttl) + _LOGIN_QUEUE_GRACE_SECONDS)
        deadline = time.monotonic() + wait_budget
        consecutive_errors = 0
        empty_status_count = 0
        try:
            while True:
                if time.monotonic() >= deadline:
                    logger.warning(f"[CloudGameUID] 登录任务 #{tracked.cgm_task_id} 排队超时，取消并退出等待")
                    try:
                        await client.cancel_task(tracked.cgm_task_id, reason="login_queue_timeout")
                    except CGMClientError as exc:
                        logger.warning(f"[CloudGameUID] 取消超时排队登录任务 #{tracked.cgm_task_id} 失败: {exc.message}")
                    await self._notify_login_wait_failure(
                        tracked,
                        f"⏰ [{tracked.game_label}] 登录排队超时（超过 {format_duration(wait_budget)}），已取消本次登录，请稍后重试。",
                    )
                    return
                await asyncio.sleep(2.0)
                try:
                    task = await client.get_task(tracked.cgm_task_id)
                except CGMClientError as exc:
                    consecutive_errors += 1
                    logger.warning(
                        f"[CloudGameUID] 查询 [{tracked.game_label}] 登录排队状态失败({consecutive_errors}): {exc.message}"
                    )
                    if consecutive_errors < _LOGIN_QUEUE_ERROR_LIMIT:
                        continue
                    await self._notify_login_wait_failure(
                        tracked,
                        f"❌ 查询 [{tracked.game_label}] 登录排队状态失败：{exc.message}",
                    )
                    return
                st = str(task.get("status") or "")
                if not st:
                    empty_status_count += 1
                    logger.warning(
                        f"[CloudGameUID] 查询登录任务 #{tracked.cgm_task_id} 返回缺少状态({empty_status_count})"
                    )
                    if empty_status_count >= _LOGIN_QUEUE_EMPTY_STATUS_LIMIT:
                        try:
                            await client.cancel_task(tracked.cgm_task_id, reason="login_status_unknown")
                        except CGMClientError as exc:
                            logger.warning(
                                f"[CloudGameUID] 取消状态异常登录任务 #{tracked.cgm_task_id} 失败: {exc.message}"
                            )
                        await self._notify_login_wait_failure(
                            tracked,
                            f"❌ [{tracked.game_label}] 登录任务状态连续异常，已取消本次登录，请稍后重试。",
                        )
                        return
                    continue
                consecutive_errors = 0
                empty_status_count = 0
                if st == "running":
                    record_profile_use(tracked.game_id, tracked.account_tag)
                    logger.info(
                        f"[CloudGameUID] 登录任务 #{tracked.cgm_task_id} 已排到执行，正在生成登录链接"
                    )
                    payload = await self._prepare_and_start_login_session(
                        client=client,
                        tracked=tracked,
                        clean_base=clean_base,
                        login_modes=login_modes,
                        login_ttl=login_ttl,
                        is_group=is_group,
                        require_chat_confirm=require_chat_confirm,
                        use_qr=use_qr,
                        bot_id=bot_id,
                        temp_dir=temp_dir,
                        poll_interval=poll_interval,
                        allow_reuse_saved=allow_reuse_saved,
                        was_queued=True,
                        inline_request_id=inline_request_id,
                    )
                    if payload is not None:
                        await safe_send(tracked.send, payload, logger_tag=tracked.game_label)
                        logger.info(
                            f"[CloudGameUID] 已发送 [{tracked.game_label}] 登录链接（任务 #{tracked.cgm_task_id}）"
                        )
                    return
                if st in _TERMINAL_QUEUE_STATES:
                    reason = str(task.get("error") or st)
                    await self._notify_login_wait_failure(
                        tracked,
                        f"⚠️ [{tracked.game_label}] 排队的登录会话已结束（{reason}）。",
                    )
                    return
        except asyncio.CancelledError:
            raise
        finally:
            if tracked.bg_task is asyncio.current_task():
                async with self._get_lock():
                    if self._tracked.get(tracked.cgm_task_id) is tracked:
                        self._tracked.pop(tracked.cgm_task_id, None)

    async def _prepare_and_start_login_session(
        self,
        *,
        client: CloudGameManagerClient,
        tracked: TrackedCGMTask,
        clean_base: str,
        login_modes: list[str],
        login_ttl: float,
        is_group: bool,
        require_chat_confirm: bool,
        use_qr: bool,
        bot_id: str,
        temp_dir: Path | None,
        poll_interval: float,
        allow_reuse_saved: bool,
        was_queued: bool,
        inline_request_id: str = "",
    ) -> Any:
        gid = tracked.game_id
        try:
            await client.cloudgame_start(gid, account_tag=tracked.account_tag, purpose="login")
            st_resp = await client.login_status(gid)
        except CGMMaintenanceError as err:
            try:
                await client.cancel_task(tracked.cgm_task_id, reason="maintenance")
            except CGMClientError as cancel_exc:
                logger.debug(f"[CloudGameUID] 取消维护中的登录任务 #{tracked.cgm_task_id} 失败: {cancel_exc.message}")
            async with self._get_lock():
                if self._tracked.get(tracked.cgm_task_id) is tracked:
                    self._tracked.pop(tracked.cgm_task_id, None)
            if inline_request_id:
                self._set_inline_login_result(
                    inline_request_id,
                    {"ok": False, "message": f"🚧 [{tracked.game_label}] 服务器维护中，无法登录：{err.detail}"},
                )
                return None
            return f"🚧 [{tracked.game_label}] 服务器维护中，无法登录：{err.detail}"
        except CGMClientError as err:
            try:
                await client.cancel_task(tracked.cgm_task_id, reason="start_failed")
            except CGMClientError as cancel_exc:
                logger.debug(f"[CloudGameUID] 取消启动失败的登录任务 #{tracked.cgm_task_id} 失败: {cancel_exc.message}")
            async with self._get_lock():
                if self._tracked.get(tracked.cgm_task_id) is tracked:
                    self._tracked.pop(tracked.cgm_task_id, None)
            if inline_request_id:
                self._set_inline_login_result(
                    inline_request_id,
                    {"ok": False, "message": f"❌ 启动 [{tracked.game_label}] 云游戏登录环境失败：{err.message}"},
                )
                return None
            return f"❌ 启动 [{tracked.game_label}] 云游戏登录环境失败：{err.message}"

        st_data = st_resp.get("data") if isinstance(st_resp.get("data"), dict) else {}
        initial_logged_in = bool(st_data.get("logged_in", False))
        initial_quota = st_data.get("cloud_quota") if isinstance(st_data.get("cloud_quota"), dict) else None

        if allow_reuse_saved and initial_logged_in:
            await self._bind_account_with_tag_migration(
                gid,
                tracked.user_id,
                tracked.alias,
                tracked.account_tag,
                set_active=True,
                session_valid=True,
            )
            if initial_quota and initial_quota.get("checked"):
                await self._persist_cloud_quota(tracked, initial_quota)
            try:
                await client.complete_login_session(tracked.cgm_task_id, result={"reused": True})
            except CGMClientError as exc:
                logger.debug(f"[CloudGameUID] 标记复用登录会话完成失败 #{tracked.cgm_task_id}: {exc.message}")
            async with self._get_lock():
                if self._tracked.get(tracked.cgm_task_id) is tracked:
                    self._tracked.pop(tracked.cgm_task_id, None)
            msg = (
                f"✅ 检测到 [{tracked.game_label}] 账号【{tracked.alias}】已有有效登录态！\n"
                f"已绑定并设为当前账号，可直接发送 {tracked.cmd_prefix}运行 或 {tracked.cmd_prefix}个人中心。\n"
                f"如需换号重登，请发送 {tracked.cmd_prefix}个人中心 打开网页重新添加账号。"
            )
            if inline_request_id:
                self._set_inline_login_result(
                    inline_request_id,
                    {
                        "ok": True,
                        "queued": False,
                        "reused": True,
                        "message": msg,
                        "game_id": gid,
                        "game_label": tracked.game_label,
                        "alias": tracked.alias,
                        "account_tag": tracked.account_tag,
                        "login_modes": list(login_modes),
                    },
                )
            if was_queued:
                await send_at_user(tracked.send, tracked.user_id, msg, logger_tag=tracked.game_label)
                return None
            return msg

        if not initial_logged_in and set(login_modes) != {"wanmei_sms"}:
            try:
                await client.login_open(
                    gid,
                    force=not allow_reuse_saved,
                    account_tag=tracked.account_tag,
                )
            except CGMClientError as exc:
                logger.debug(f"[CloudGameUID] 打开 [{tracked.game_label}] 登录界面失败: {exc.message}")

        login_sess = self.login_store.create(
            game_id=gid,
            game_label=tracked.game_label,
            user_id=tracked.user_id,
            alias=tracked.alias,
            account_tag=tracked.account_tag,
            cgm_task_id=tracked.cgm_task_id,
            client=client,
            login_modes=login_modes,
            ttl_seconds=login_ttl,
            source_is_group=is_group,
            source_channel=dict(tracked.source_channel or {}),
            require_chat_confirm=require_chat_confirm,
            initial_logged_in=initial_logged_in,
        )
        tracked.login_token = login_sess.token
        if initial_quota and initial_quota.get("checked"):
            login_sess.last_cloud_quota = dict(initial_quota)

        if inline_request_id:
            self._set_inline_login_result(
                inline_request_id,
                {
                    "ok": True,
                    "queued": False,
                    "login_token": login_sess.token,
                    "game_id": gid,
                    "game_label": tracked.game_label,
                    "alias": tracked.alias,
                    "account_tag": tracked.account_tag,
                    "login_modes": list(login_modes),
                    "expires_at_ms": int(login_sess.expires_at * 1000),
                    "require_chat_confirm": bool(login_sess.require_chat_confirm),
                },
            )
            self._create_tracked_task(
                tracked,
                self._watch_login_session(client, tracked, login_sess, poll_interval=poll_interval),
            )
            return None

        login_url = f"{clean_base}{CGM_USER_ROUTE_PREFIX}/login/{login_sess.token}"
        payload = await build_login_link_message(
            user_id=tracked.user_id,
            game_label=tracked.game_label,
            alias=tracked.alias,
            login_url=login_url,
            ttl_seconds=login_ttl,
            is_group=is_group,
            require_chat_confirm=require_chat_confirm,
            use_qr=use_qr,
            bot_id=bot_id,
            temp_dir=temp_dir,
            cmd_prefix="cg",
        )

        # Spawn background watcher to bind account & release CloudGameManager lease on completion/timeout
        self._create_tracked_task(
            tracked,
            self._watch_login_session(client, tracked, login_sess, poll_interval=poll_interval)
        )
        return payload

    async def _watch_login_session(
        self,
        client: CloudGameManagerClient,
        tracked: TrackedCGMTask,
        login_sess: UnifiedLoginSession,
        *,
        poll_interval: float,
    ) -> None:
        last_quota_key = ""
        last_quota_write_at = 0.0
        try:
            while True:
                await asyncio.sleep(max(1.5, poll_interval))
                if login_sess.done:
                    await self._finalize_login_success(client, tracked, login_sess)
                    return
                if login_sess.maintenance_detail:
                    await self._finalize_login_abort(
                        client,
                        tracked,
                        login_sess,
                        f"🚧 [{tracked.game_label}] 服务器维护中（{login_sess.maintenance_detail}），本次登录已取消。",
                    )
                    return
                if login_sess.is_expired:
                    await self._finalize_login_abort(
                        client,
                        tracked,
                        login_sess,
                        f"⏰ [{tracked.game_label}] 账号【{tracked.alias}】网页登录链接已超时失效，已释放云游戏浏览器。",
                    )
                    return
                # Check if CloudGameManager cancelled/timed out the login_session externally
                try:
                    task = await client.get_task(tracked.cgm_task_id)
                except CGMClientError:
                    continue
                st = str(task.get("status") or "")
                if st in _TERMINAL_QUEUE_STATES:
                    self.login_store.revoke(login_sess.token)
                    if not login_sess.done:
                        reason = str(task.get("error") or st)
                        await send_at_user(
                            tracked.send,
                            tracked.user_id,
                            f"⚠️ [{tracked.game_label}] 登录会话已中止（{reason}）。",
                            logger_tag=tracked.game_label,
                        )
                    return
                # Also probe backend login status in case user scanned QR without clicking manual check
                if not login_sess.pending_chat_confirm and login_sess.pin_verified:
                    try:
                        resp = await client.login_status(tracked.game_id)
                    except CGMClientError as exc:
                        logger.debug(f"[CloudGameUID] 探测 [{tracked.game_label}] 登录状态失败: {exc.message}")
                        continue
                    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                    raw_quota = data.get("cloud_quota")
                    if isinstance(raw_quota, dict) and raw_quota.get("checked"):
                        login_sess.last_cloud_quota = dict(raw_quota)
                        quota_key = _quota_signature(raw_quota)
                        now = time.monotonic()
                        if quota_key != last_quota_key and (
                            last_quota_write_at == 0.0
                            or now - last_quota_write_at >= _QUOTA_PERSIST_MIN_INTERVAL_SECONDS
                        ):
                            last_quota_key = quota_key
                            last_quota_write_at = now
                            await self._persist_cloud_quota(tracked, raw_quota)
                    has_logged_in = "logged_in" in data
                    logged_in = bool(data.get("logged_in", False))
                    if has_logged_in and not logged_in:
                        login_sess.saw_not_logged_in = True
                    elif logged_in and login_sess.saw_not_logged_in:
                        if login_sess.require_chat_confirm:
                            self.login_store.mark_pending_chat_confirm(login_sess.token)
                        else:
                            self.login_store.mark_done(login_sess.token)
                            await self._finalize_login_success(client, tracked, login_sess)
                            return
        except asyncio.CancelledError:
            raise
        finally:
            if tracked.login_token:
                self.login_store.revoke(tracked.login_token)
            async with self._get_lock():
                if self._tracked.get(tracked.cgm_task_id) is tracked:
                    self._tracked.pop(tracked.cgm_task_id, None)

    async def _finalize_login_success(
        self,
        client: CloudGameManagerClient,
        tracked: TrackedCGMTask,
        login_sess: UnifiedLoginSession,
    ) -> None:
        self.login_store.mark_done(login_sess.token)
        bound = await self._bind_account_with_tag_migration(
            tracked.game_id,
            tracked.user_id,
            tracked.alias,
            tracked.account_tag,
            set_active=True,
            session_valid=True,
        )
        if tracked.source_channel and self.on_login_channel_bound is not None:
            try:
                await self.on_login_channel_bound(
                    tracked.game_id,
                    tracked.user_id,
                    bound,
                    dict(tracked.source_channel),
                )
            except Exception as exc:
                logger.warning(
                    f"[CloudGameUID] 绑定登录来源通知渠道失败({tracked.game_id}/{bound.account_tag}): {exc}"
                )
        if login_sess.last_cloud_quota.get("checked"):
            await self._persist_cloud_quota(tracked, login_sess.last_cloud_quota)
        try:
            await client.complete_login_session(
                tracked.cgm_task_id,
                result={"user_id": tracked.user_id, "alias": tracked.alias},
            )
        except CGMClientError as exc:
            logger.debug(f"[CloudGameUID] 标记登录会话完成失败 #{tracked.cgm_task_id}: {exc.message}")
        elapsed = format_duration(time.monotonic() - tracked.started_at)
        await send_at_user(
            tracked.send,
            tracked.user_id,
            f"✅ [{tracked.game_label}] 账号【{tracked.alias}】网页登录成功并已绑定！（耗时 {elapsed}）\n"
            f"接下来可发送 {tracked.cmd_prefix}个人中心 自定义你的专属每日任务，或发送 {tracked.cmd_prefix}运行 立即执行。",
            logger_tag=tracked.game_label,
        )

    async def _finalize_login_abort(
        self,
        client: CloudGameManagerClient,
        tracked: TrackedCGMTask,
        login_sess: UnifiedLoginSession,
        message: str,
    ) -> None:
        self.login_store.revoke(login_sess.token)
        try:
            await client.cancel_task(tracked.cgm_task_id, reason="login_aborted_or_expired")
        except CGMClientError as exc:
            logger.debug(f"[CloudGameUID] 取消中止的登录任务 #{tracked.cgm_task_id} 失败: {exc.message}")
        await send_at_user(tracked.send, tracked.user_id, message, logger_tag=tracked.game_label)

    async def confirm_group_login(self, user_id: str, code: str) -> str:
        """Complete a group login waiting on the optional 4-digit confirmation code."""
        sess = self.login_store.verify_chat_confirm_code(user_id, code)
        if sess is None:
            pending = self.login_store.find_pending_confirm_for_user(user_id)
            if pending is None:
                return "ℹ️ 当前没有待确认的群聊登录会话。"
            return "❌ 确认码不正确，请核对浏览器页面显示的 4 位确认码后重试。"

        await self._bind_account_with_tag_migration(
            sess.game_id,
            sess.user_id,
            sess.alias,
            sess.account_tag,
            set_active=True,
            session_valid=True,
        )
        if sess.last_cloud_quota.get("checked"):
            await self._save_cloud_quota(sess.game_id, sess.user_id, sess.account_tag, sess.last_cloud_quota)
        try:
            await sess.client.complete_login_session(
                sess.cgm_task_id,
                result={"user_id": sess.user_id, "alias": sess.alias, "chat_confirmed": True},
            )
        except CGMClientError as exc:
            logger.debug(f"[CloudGameUID] 标记群聊确认登录完成失败 #{sess.cgm_task_id}: {exc.message}")
        return f"✅ 群聊二次确认通过！[{sess.game_label}] 账号【{sess.alias}】已成功绑定并保存。"

    # ── Task Execution & Auto-Daily Queueing ──

    @staticmethod
    def _find_duplicate_in_queue_snapshot(
        snap: dict[str, Any],
        *,
        game_id: str,
        user_id: str,
        account_tag: str = "",
        match_account_only: bool = False,
    ) -> tuple[str, dict[str, Any], int] | None:
        """Return (state, task_dict, position) if a matching active execution task is in queue snapshot."""
        gid = game_id.strip().lower()
        uid = str(user_id).strip()
        tag = str(account_tag or "").strip().lower()

        def _matches(item: Any) -> bool:
            if not isinstance(item, dict):
                return False
            if str(item.get("kind") or "").strip().lower() == "login_session":
                return False
            st = str(item.get("status") or "").strip().lower()
            if st and st in _TERMINAL_QUEUE_STATES:
                return False
            if str(item.get("game_id") or "").strip().lower() != gid:
                return False
            item_tag = str(item.get("account_tag") or "").strip().lower()
            if match_account_only:
                return bool(tag and item_tag and item_tag == tag)
            req = item.get("requester") if isinstance(item.get("requester"), dict) else {}
            item_uid = str(req.get("user_id") or "").strip()
            if uid and item_uid and item_uid == uid:
                return True
            if tag and item_tag and item_tag == tag:
                return True
            return False

        cur = snap.get("current")
        if _matches(cur):
            return ("running", cur, 0)

        waiting = snap.get("waiting")
        if isinstance(waiting, list):
            for idx, item in enumerate(waiting, start=1):
                if _matches(item):
                    return ("waiting", item, idx)
        return None

    async def _find_existing_execution_task(
        self,
        client: CloudGameManagerClient,
        *,
        game_id: str,
        user_id: str,
        account_tag: str = "",
        match_account_only: bool = False,
    ) -> tuple[str, dict[str, Any], int] | None:
        get_snap = getattr(client, "get_queue_snapshot", None)
        if not callable(get_snap):
            return None
        try:
            snap = await get_snap(history_limit=0)
        except CGMClientError:
            snap = None
        if isinstance(snap, dict):
            return self._find_duplicate_in_queue_snapshot(
                snap,
                game_id=game_id,
                user_id=user_id,
                account_tag=account_tag,
                match_account_only=match_account_only,
            )

        # Transient error querying CloudGameManager queue -> fall back to local active tracked tasks
        gid = game_id.strip().lower()
        uid = str(user_id).strip()
        tag = str(account_tag or "").strip().lower()
        async with self._get_lock():
            for tracked in self._tracked.values():
                if tracked.kind == "login_session":
                    continue
                if tracked.bg_task is not None and tracked.bg_task.done():
                    continue
                if tracked.game_id.lower() != gid:
                    continue
                if match_account_only:
                    if not (tag and tracked.account_tag.lower() == tag):
                        continue
                elif tracked.user_id != uid and not (tag and tracked.account_tag.lower() == tag):
                    continue
                state = "running" if tracked.running_since is not None else "waiting"
                return (
                    state,
                    {
                        "task_id": tracked.cgm_task_id,
                        "game_id": tracked.game_id,
                        "kind": tracked.kind,
                        "account_tag": tracked.account_tag,
                        "requester": {
                            "user_id": tracked.user_id,
                            "alias": tracked.alias,
                            "auto_daily": tracked.is_auto_daily,
                        },
                    },
                    0,
                )
        return None

    @staticmethod
    def _format_duplicate_queue_reply(
        *,
        game_label: str,
        cmd_prefix: str,
        state: str,
        existing: dict[str, Any],
        position: int,
    ) -> str:
        tid = str(existing.get("task_id") or "").strip()
        req = existing.get("requester") if isinstance(existing.get("requester"), dict) else {}
        alias = str(req.get("alias") or existing.get("account_tag") or "").strip()
        auto_tag = "[自动每日] " if req.get("auto_daily") else ""
        kind_label = {"single_task": "单任务", "run_tasks": "每日任务"}.get(
            str(existing.get("kind") or "").strip().lower(), "任务"
        )
        parts: list[str] = []
        if alias:
            parts.append(f"账号：{alias}")
        if state == "waiting" and position > 0:
            parts.append(f"排队第 {position} 位")
        if tid:
            parts.append(f"队列号：#{tid}")
        meta = f"（{' | '.join(parts)}）" if parts else ""
        if state == "running":
            return (
                f"⏳ 你的 {auto_tag}[{game_label}] {kind_label}正在执行中{meta}，"
                f"请等待本次任务完成后再试，不再重复加入队列。"
            )
        cancel_hint = f"\n💡 如需取消排队可发送 {cmd_prefix}取消 #{tid}。" if tid else ""
        return (
            f"⏳ 你的 {auto_tag}[{game_label}] {kind_label}已在等待队列中{meta}，"
            f"无需重复加入队列。{cancel_hint}"
        )

    async def start_task(
        self,
        client: CloudGameManagerClient,
        *,
        game_id: str,
        user_id: str,
        selector: str | None,
        send: SendFunc,
        cmd_prefix: str,
        poll_interval: float,
        single_task_name: str | None = None,
    ) -> str:
        gid = game_id.strip().lower()
        sched = await asyncio.to_thread(self.schedules.get, gid)
        account = await asyncio.to_thread(self.bindings.resolve_account, gid, user_id, selector)
        if account is None:
            return f"❌ 你还没有绑定 [{sched.display_name}] 账号，请先发送 {cmd_prefix}登录。"
        if not account.session_valid:
            return (
                f"⚠️ 账号【{account.alias}】的 [{sched.display_name}] 登录态已失效，"
                f"请先发送 {cmd_prefix}个人中心 打开网页重新登录。"
            )

        dedup_key = (gid, str(user_id))
        async with self._get_lock():
            if dedup_key in self._submitting_run_keys:
                return f"⏳ 你的 [{sched.display_name}] 任务正在提交入队中，请勿重复发送。"
            self._submitting_run_keys.add(dedup_key)

        try:
            existing_hit = await self._find_existing_execution_task(
                client,
                game_id=gid,
                user_id=str(user_id),
                account_tag=account.account_tag,
                match_account_only=False,
            )
            if existing_hit is not None:
                dup_state, dup_task, dup_pos = existing_hit
                return self._format_duplicate_queue_reply(
                    game_label=sched.display_name,
                    cmd_prefix=cmd_prefix,
                    state=dup_state,
                    existing=dup_task,
                    position=dup_pos,
                )

            catalog_tasks: Any = None
            if single_task_name:
                raw_single = single_task_name.strip()
                local_resolved = self.resolve_single_task_key(gid, raw_single, account=account)
                known_local = (
                    local_resolved != raw_single
                    or raw_single in (PERSONAL_TASK_WHITELIST.get(gid) or ())
                    or raw_single in (account.task_configs or {})
                )
                if not known_local and hasattr(client, "list_game_tasks"):
                    try:
                        catalog_tasks = await client.list_game_tasks(gid, auto_wake=False)
                    except Exception as exc:
                        logger.debug(f"[CloudGameUID] 读取 [{sched.display_name}] 任务目录失败，使用本地任务名: {exc!r}")

            kind, payload, desc = self.build_task_payload(
                gid,
                account,
                default_tasks=sched.default_tasks,
                single_task_name=single_task_name,
                catalog_tasks=catalog_tasks,
                task_profile="regular",
            )
            timeout_sec = sched.task_timeout_seconds
            if sched.queue_timeout_seconds > 0:
                payload["max_queue_time"] = sched.queue_timeout_seconds
                payload["queue_timeout"] = sched.queue_timeout_seconds

            try:
                enq = await client.submit_task(
                    game_id=gid,
                    kind=kind,
                    account_tag=account.account_tag,
                    payload=payload,
                    source="cloudgameuid",
                    requester={"user_id": str(user_id), "alias": account.alias},
                    timeout_sec=timeout_sec,
                )
                record_profile_use(gid, account.account_tag)
            except CGMClientError as exc:
                return f"❌ 提交 [{sched.display_name}] {desc}失败：{exc.message}"

            task_obj = enq.get("task") if isinstance(enq.get("task"), dict) else {}
            cgm_task_id = str(task_obj.get("task_id") or "").strip()
            pos = int(enq.get("position") or 0)

            task_keys = list(payload.get("tasks") or ([payload["task"]] if "task" in payload else []))
            tasks_label = self.format_tasks_label(gid, task_keys, catalog_tasks=catalog_tasks)
            tracked = TrackedCGMTask(
                cgm_task_id=cgm_task_id,
                game_id=gid,
                game_label=sched.display_name,
                kind=kind,
                user_id=str(user_id),
                alias=account.alias,
                account_tag=account.account_tag,
                send=send,
                cmd_prefix=cmd_prefix,
                is_auto_daily=False,
                tasks_label=tasks_label or desc,
            )
            async with self._get_lock():
                self._tracked[cgm_task_id] = tracked
                self._create_tracked_task(
                    tracked,
                    self._watch_execution_task(client, tracked, poll_interval=poll_interval),
                )
        finally:
            async with self._get_lock():
                self._submitting_run_keys.discard(dedup_key)

        has_user_overrides = bool(filter_allowed_task_configs(gid, account.task_configs))
        override_note = "（已应用你的个人专属配置）" if has_user_overrides else ""
        return (
            f"🚀 已提交 [{sched.display_name}] {desc}{override_note}\n"
            f"账号：{account.alias} | 任务：{tracked.tasks_label} | 队列号：#{cgm_task_id}"
            + (f"（排队第 {pos} 位）" if pos > 1 else "")
            + f"\n开始执行与执行完成时将自动 @ 通知你（单次上限 {format_duration(timeout_sec)}）。"
        )

    async def probe_auto_daily_queue(
        self,
        client: CloudGameManagerClient,
    ) -> tuple[bool, dict[str, object] | None, str]:
        """执行一次健康检查与队列快照，供同一轮多个游戏的自动每日入队复用。"""
        try:
            await client.health()
        except CGMClientError as exc:
            return False, None, exc.message
        snap: dict[str, object] | None = None
        get_snap = getattr(client, "get_queue_snapshot", None)
        if callable(get_snap):
            try:
                raw_snap = await get_snap(history_limit=0)
                if isinstance(raw_snap, dict):
                    snap = {str(key): value for key, value in raw_snap.items()}
            except CGMClientError as exc:
                logger.warning(f"[CloudGameUID] 自动每日查询队列快照失败，本轮跳过重复入队检查: {exc.message}")
        return True, snap, ""

    async def enqueue_auto_daily_game(
        self,
        client: CloudGameManagerClient,
        *,
        game_id: str,
        cmd_prefix: str,
        poll_interval: float,
        send_resolver: QueueSendResolver,
        precheck: tuple[bool, dict[str, object] | None, str] | None = None,
    ) -> list[str]:
        gid = game_id.strip().lower()
        sched = await asyncio.to_thread(self.schedules.get, gid)
        queue = await asyncio.to_thread(self.bindings.list_auto_daily_queue, gid, only_valid_session=True)
        if not queue:
            return [f"ℹ️ [{sched.display_name}] 当前没有已开启自动每日且登录态有效的账号。"]

        if precheck is None:
            healthy, existing_snap, health_error = await self.probe_auto_daily_queue(client)
        else:
            healthy, existing_snap, health_error = precheck
        if not healthy:
            return [f"❌ [{sched.display_name}] 自动每日入队失败：无法连接 CloudGameManager（{health_error}）"]

        summaries: list[str] = []
        timeout_sec = sched.task_timeout_seconds
        for uid, account in queue:
            if existing_snap is not None:
                dup = self._find_duplicate_in_queue_snapshot(
                    existing_snap,
                    game_id=gid,
                    user_id=uid,
                    account_tag=account.account_tag,
                    match_account_only=True,
                )
                if dup is not None:
                    dup_state, dup_task, _ = dup
                    dup_tid = str(dup_task.get("task_id") or "")
                    state_zh = "正在执行" if dup_state == "running" else "已在队列"
                    summaries.append(f"⏭️ {account.alias} {state_zh} (#{dup_tid})，跳过重复入队")
                    continue

            send = await send_resolver(gid, uid, account)
            kind, payload, desc = self.build_task_payload(
                gid,
                account,
                default_tasks=sched.default_tasks,
                task_profile="daily",
            )
            if sched.queue_timeout_seconds > 0:
                payload["max_queue_time"] = sched.queue_timeout_seconds
                payload["queue_timeout"] = sched.queue_timeout_seconds
            try:
                enq = await client.submit_task(
                    game_id=gid,
                    kind=kind,
                    account_tag=account.account_tag,
                    payload=payload,
                    source="scheduler",
                    requester={"user_id": str(uid), "alias": account.alias, "auto_daily": True},
                    timeout_sec=timeout_sec,
                )
                record_profile_use(gid, account.account_tag)
            except CGMClientError as exc:
                summaries.append(f"❌ {account.alias}({mask_user_id(uid)}): {exc.message}")
                continue

            task_obj = enq.get("task") if isinstance(enq.get("task"), dict) else {}
            cgm_task_id = str(task_obj.get("task_id") or "").strip()
            auto_task_keys = list(payload.get("tasks") or ([payload["task"]] if "task" in payload else []))
            tracked = TrackedCGMTask(
                cgm_task_id=cgm_task_id,
                game_id=gid,
                game_label=sched.display_name,
                kind=kind,
                user_id=str(uid),
                alias=account.alias,
                account_tag=account.account_tag,
                send=send,
                cmd_prefix=cmd_prefix,
                is_auto_daily=True,
                tasks_label=self.format_tasks_label(gid, auto_task_keys) or desc,
            )
            async with self._get_lock():
                self._tracked[cgm_task_id] = tracked
                self._create_tracked_task(
                    tracked,
                    self._watch_execution_task(client, tracked, poll_interval=poll_interval),
                )
            summaries.append(f"✅ {account.alias} -> #{cgm_task_id}")
        return summaries

    async def _notify_task_started(
        self,
        tracked: TrackedCGMTask,
        *,
        cloud_quota: dict[str, Any] | None = None,
    ) -> None:
        """Send exactly one @user notice when the task leaves the queue and begins executing."""
        if tracked.start_notified:
            return
        tracked.start_notified = True
        if tracked.running_since is None:
            tracked.running_since = time.monotonic()
        auto_tag = "[自动每日] " if tracked.is_auto_daily else ""
        raw_label = str(tracked.tasks_label or "").strip()
        if raw_label:
            parts = [p.strip() for p in raw_label.replace("，", ",").replace("、", ",").split(",") if p.strip()]
            display_tasks = self.format_tasks_label(tracked.game_id, parts) or raw_label
        else:
            display_tasks = raw_label
        lines = [
            f"▶️ {auto_tag}[{tracked.game_label}] 账号【{tracked.alias}】任务开始执行",
            f"任务：{display_tasks} | 队列号：#{tracked.cgm_task_id}",
        ]
        quota_line = format_cloud_quota_summary(cloud_quota)
        if quota_line:
            lines.append(quota_line)
        await send_at_user(
            tracked.send,
            tracked.user_id,
            "\n".join(lines),
            logger_tag=tracked.game_label,
        )

    async def _get_cached_cloud_quota(self, tracked: TrackedCGMTask) -> dict[str, Any] | None:
        account = await asyncio.to_thread(
            self.bindings.resolve_account,
            tracked.game_id,
            tracked.user_id,
            tracked.account_tag,
        )
        if account is not None and account.last_cloud_quota.get("checked"):
            return dict(account.last_cloud_quota)
        return None

    async def _watch_execution_task(
        self,
        client: CloudGameManagerClient,
        tracked: TrackedCGMTask,
        *,
        poll_interval: float,
        quota_grace_seconds: float | None = None,
    ) -> None:
        consecutive_errors = 0
        last_quota_key = ""
        last_quota_write_at = 0.0
        grace_sec = self.quota_grace_seconds if quota_grace_seconds is None else max(0.0, float(quota_grace_seconds))
        try:
            while True:
                await asyncio.sleep(max(2.0, poll_interval))
                try:
                    task = await client.get_task(tracked.cgm_task_id)
                    consecutive_errors = 0
                except CGMClientError as exc:
                    consecutive_errors += 1
                    logger.warning(f"[CloudGameUID] 轮询任务 #{tracked.cgm_task_id} 失败({consecutive_errors}): {exc.message}")
                    if consecutive_errors >= 10:
                        await send_at_user(
                            tracked.send,
                            tracked.user_id,
                            f"❌ [{tracked.game_label}] 账号【{tracked.alias}】任务 #{tracked.cgm_task_id} 连续轮询失联：{exc.message}",
                            logger_tag=tracked.game_label,
                        )
                        return
                    continue

                st = str(task.get("status") or "")
                live_quota = _extract_cloud_quota(task)
                has_checked_live = bool(live_quota and live_quota.get("checked"))
                if has_checked_live and live_quota is not None:
                    quota_key = _quota_signature(live_quota)
                    now = time.monotonic()
                    if quota_key != last_quota_key and (
                        last_quota_write_at == 0.0
                        or now - last_quota_write_at >= _QUOTA_PERSIST_MIN_INTERVAL_SECONDS
                    ):
                        last_quota_key = quota_key
                        last_quota_write_at = now
                        await self._persist_cloud_quota(tracked, live_quota)

                if st in _EXECUTING_QUEUE_STATES:
                    if tracked.running_since is None:
                        tracked.running_since = time.monotonic()
                    if not tracked.start_notified:
                        if has_checked_live and live_quota is not None:
                            if live_quota.get("exhausted") is True and (time.monotonic() - tracked.running_since) < grace_sec:
                                continue
                            await self._notify_task_started(tracked, cloud_quota=live_quota)
                        elif (time.monotonic() - tracked.running_since) >= grace_sec:
                            await self._notify_task_started(
                                tracked,
                                cloud_quota=await self._get_cached_cloud_quota(tracked),
                            )
                    continue
                if st not in _TERMINAL_QUEUE_STATES:
                    continue

                is_no_playtime = st == "failed" and _is_no_playtime_result(task)
                if tracked.running_since is not None and not tracked.start_notified and not is_no_playtime:
                    start_quota = live_quota if has_checked_live else await self._get_cached_cloud_quota(tracked)
                    await self._notify_task_started(tracked, cloud_quota=start_quota)

                elapsed_sec = compute_task_elapsed(task, tracked)
                elapsed = format_duration(elapsed_sec) if elapsed_sec is not None else "未知"
                auto_tag = "[自动每日] " if tracked.is_auto_daily else ""
                if st == "completed":
                    msg = f"✅ {auto_tag}[{tracked.game_label}] 账号【{tracked.alias}】任务执行完成！（耗时 {elapsed}）"
                    warning = _extract_completion_warning(task)
                    if warning:
                        msg += f"\n⚠️ 部分非致命步骤提示：{warning}"
                elif st == "timeout":
                    msg = (
                        f"⏰ {auto_tag}[{tracked.game_label}] 账号【{tracked.alias}】执行超时已自动中止"
                        f"（耗时 {elapsed}）：{task.get('error') or '达到超时上限'}"
                    )
                elif st == "cancelled":
                    msg = (
                        f"⏹️ {auto_tag}[{tracked.game_label}] 账号【{tracked.alias}】任务已取消"
                        f"（{task.get('error') or '已中止'}）。"
                    )
                elif is_no_playtime:
                    msg = (
                        f"⏹️ {auto_tag}[{tracked.game_label}] 账号【{tracked.alias}】已自动停止："
                        "当前无畅玩卡且无可用游戏时长，请补充时长后再试。"
                    )
                    quota_line = format_cloud_quota_summary(live_quota)
                    if quota_line:
                        msg += f"\n{quota_line}"
                elif _is_login_required_result(task):
                    await asyncio.to_thread(
                        self.bindings.set_session_valid,
                        tracked.game_id,
                        tracked.user_id,
                        tracked.account_tag,
                        False,
                    )
                    msg = (
                        f"🔐 {auto_tag}[{tracked.game_label}] 账号【{tracked.alias}】登录态已过期，"
                        f"请发送 {tracked.cmd_prefix}个人中心 打开网页重新登录。"
                    )
                else:
                    msg = (
                        f"❌ {auto_tag}[{tracked.game_label}] 账号【{tracked.alias}】执行失败"
                        f"（耗时 {elapsed}）：{task.get('error') or '未知错误'}"
                    )
                await send_at_user(tracked.send, tracked.user_id, msg, logger_tag=tracked.game_label)
                return
        except asyncio.CancelledError:
            raise
        finally:
            async with self._get_lock():
                if self._tracked.get(tracked.cgm_task_id) is tracked:
                    self._tracked.pop(tracked.cgm_task_id, None)

    async def format_queue_text(
        self,
        client: CloudGameManagerClient,
        *,
        cmd_prefix: str = "cg",
        viewer_user_id: str | None = None,
        is_owner: bool = False,
    ) -> str:
        try:
            snap = await client.get_queue_snapshot(history_limit=5)
        except CGMClientError as exc:
            return f"❌ 无法获取 CloudGameManager 队列状态：{exc.message}"

        def _fmt_item(t: dict[str, Any]) -> str:
            req = t.get("requester") if isinstance(t.get("requester"), dict) else {}
            uid = str(req.get("user_id") or "")
            alias = str(req.get("alias") or t.get("account_tag") or "")
            gid = str(t.get("game_id") or "")
            label = self.schedules.get(gid).display_name if gid else gid
            kind_label = {"login_session": "网页登录", "single_task": "单任务", "run_tasks": "每日任务"}.get(
                str(t.get("kind") or ""), str(t.get("kind") or "")
            )
            qq_part = ""
            if uid:
                shown = uid if (is_owner or (viewer_user_id and str(viewer_user_id) == uid)) else mask_user_id(uid)
                qq_part = f" | QQ {shown}"
            return f"#{t.get('task_id')} [{label}] {kind_label} | 账号：{alias}{qq_part}"

        has_dual = (
            "login_current" in snap
            or "login_waiting" in snap
            or (isinstance(snap.get("queues"), dict) and "login" in snap["queues"])
        )
        login_cur = snap.get("login_current")
        login_waiting = snap.get("login_waiting") if isinstance(snap.get("login_waiting"), list) else []
        if not login_cur and isinstance(snap.get("queues"), dict):
            login_q = snap["queues"].get("login")
            if isinstance(login_q, dict):
                login_cur = login_q.get("current")
                if not login_waiting and isinstance(login_q.get("waiting"), list):
                    login_waiting = login_q["waiting"]

        lines = ["🎮 CloudGameManager 全局共享队列状态"]
        cur = snap.get("current")
        waiting = snap.get("waiting") if isinstance(snap.get("waiting"), list) else []

        if has_dual:
            lines.append("── 📋 任务队列 ──")
        if isinstance(cur, dict):
            lines.append(f"▶️ 正在执行：{_fmt_item(cur)} ({cur.get('status')})")
        else:
            lines.append("🟢 任务队列：空闲（无运行中任务）" if has_dual else "🟢 当前状态：空闲（无运行中任务）")

        if waiting:
            lines.append(f"📋 等待任务（共 {len(waiting)} 项）：")
            for idx, item in enumerate(waiting, start=1):
                if isinstance(item, dict):
                    lines.append(f"{idx}. {_fmt_item(item)}")
        else:
            lines.append("📋 等待任务：空" if has_dual else "📋 等待队列：空")

        if has_dual:
            lines.append("── 🔐 登录队列（独立共享浏览器） ──")
            if isinstance(login_cur, dict):
                lines.append(f"🔑 正在登录：{_fmt_item(login_cur)} ({login_cur.get('status')})")
            else:
                lines.append("🟢 登录队列：空闲")
            if login_waiting:
                lines.append(f"⏳ 等待登录（共 {len(login_waiting)} 项）：")
                for idx, item in enumerate(login_waiting, start=1):
                    if isinstance(item, dict):
                        lines.append(f"{idx}. {_fmt_item(item)}")
            else:
                lines.append("⏳ 等待登录：空")

        if waiting or login_waiting:
            lines.append(f"💡 发送 {cmd_prefix}任务 取消[序号/#ID] 可取消排队，管理员发送 {cmd_prefix}任务 清空 / {cmd_prefix}任务 强停全部 可管理队列。")
        return "\n".join(lines)

    async def stop_current(
        self,
        client: CloudGameManagerClient,
        *,
        user_id: str,
        user_pm: int | None,
        game_id: str | None = None,
    ) -> str:
        owner = is_bot_owner(user_pm)
        try:
            snap = await client.get_queue_snapshot(history_limit=0)
        except CGMClientError as exc:
            return f"❌ 无法获取队列状态：{exc.message}"

        candidates: list[tuple[str, dict[str, Any]]] = []
        if isinstance(snap.get("current"), dict):
            candidates.append(("task", snap["current"]))
        if isinstance(snap.get("login_current"), dict):
            candidates.append(("login", snap["login_current"]))
        if not candidates:
            return "ℹ️ 当前 CloudGameManager 队列中没有正在执行的任务。"

        # Prefer matching game_id & caller ownership across task and login pools
        uid_str = str(user_id)
        chosen: tuple[str, dict[str, Any]] | None = None
        for pool, item in candidates:
            if game_id and str(item.get("game_id") or "").lower() != game_id.lower():
                continue
            req = item.get("requester") if isinstance(item.get("requester"), dict) else {}
            if str(req.get("user_id") or "") == uid_str:
                chosen = (pool, item)
                break
        if chosen is None and owner:
            for pool, item in candidates:
                if game_id and str(item.get("game_id") or "").lower() != game_id.lower():
                    continue
                chosen = (pool, item)
                break

        if chosen is None:
            if game_id and all(str(it.get("game_id") or "").lower() != game_id.lower() for _, it in candidates):
                running_games = " / ".join(str(it.get("game_id") or "") for _, it in candidates)
                return f"ℹ️ 当前运行的是 [{running_games}]，非当前游戏，未予停止。跨游戏强停请使用 cg强停。"
            return "⏳ 当前正在执行其他用户的云游戏任务，仅本人或管理员可停止。"

        pool, cur = chosen
        try:
            await client.stop_current_queue_task(pool=pool)
        except CGMClientError as exc:
            return f"❌ 停止任务失败：{exc.message}"
        pool_label = "登录会话" if pool == "login" else "任务"
        return f"⏹️ 已请求停止{pool_label} #{cur.get('task_id')} [{cur.get('game_id')}]。"

    async def cancel_queued(
        self,
        client: CloudGameManagerClient,
        *,
        user_id: str,
        user_pm: int | None,
        selector: str | None = None,
        game_id: str | None = None,
    ) -> str:
        owner = is_bot_owner(user_pm)
        try:
            snap = await client.get_queue_snapshot(history_limit=0)
        except CGMClientError as exc:
            return f"❌ 无法获取队列状态：{exc.message}"
        task_waiting = [w for w in (snap.get("waiting") or []) if isinstance(w, dict)]
        login_waiting = [w for w in (snap.get("login_waiting") or []) if isinstance(w, dict)]
        waiting = [*task_waiting, *login_waiting]
        active: list[dict[str, Any]] = []
        for key in ("current", "login_current"):
            item = snap.get(key)
            if isinstance(item, dict):
                active.append(item)
        if not waiting and not active:
            return "📭 当前等待队列与正在执行的任务均为空。"

        query = (selector or "").strip()
        targets: list[dict[str, Any]] = []
        if query:
            tid_query = query[1:] if query.startswith("#") else query
            chosen: dict[str, Any] | None = None
            if query.isdigit() and not query.startswith("#"):
                idx = int(query) - 1
                if 0 <= idx < len(waiting):
                    chosen = waiting[idx]
            if chosen is None:
                for item in waiting:
                    if str(item.get("task_id") or "") == tid_query:
                        chosen = item
                        break
            if chosen is None:
                for item in active:
                    if str(item.get("task_id") or "") == tid_query:
                        chosen = item
                        break
            if chosen is None:
                return f"❌ 未在等待队列或正在执行的任务中找到任务「{query}」。"
            if game_id and str(chosen.get("game_id") or "").lower() != game_id.lower():
                return f"❌ 任务 #{chosen.get('task_id')} 不属于 {game_id}。"
            req = chosen.get("requester") if isinstance(chosen.get("requester"), dict) else {}
            if str(req.get("user_id") or "") != str(user_id) and not owner:
                return "❌ 仅允许取消自己的排队任务，或由管理员取消。"
            targets.append(chosen)
        else:
            for item in waiting:
                req = item.get("requester") if isinstance(item.get("requester"), dict) else {}
                match_user = str(req.get("user_id") or "") == str(user_id)
                match_game = (game_id is None) or (str(item.get("game_id") or "").lower() == game_id.lower())
                if match_user and match_game:
                    targets.append(item)
            for item in active:
                if str(item.get("kind") or "").lower() != "login_session":
                    continue
                req = item.get("requester") if isinstance(item.get("requester"), dict) else {}
                match_user = str(req.get("user_id") or "") == str(user_id)
                match_game = (game_id is None) or (str(item.get("game_id") or "").lower() == game_id.lower())
                if (match_user or owner) and match_game:
                    targets.append(item)

        if not targets:
            return "📭 等待队列中没有属于你的任务。"

        cancelled_ids: list[str] = []
        failed: list[str] = []
        for item in targets:
            tid = str(item.get("task_id") or "")
            if not tid:
                continue
            try:
                await client.cancel_task(tid, reason="cancelled by user")
                cancelled_ids.append(f"#{tid}")
            except CGMClientError as exc:
                failed.append(f"#{tid}（{exc.message}）")
        if not cancelled_ids:
            return f"❌ 取消失败：{', '.join(failed) or '未知错误'}"
        msg = f"✅ 已取消排队任务或登录会话：{', '.join(cancelled_ids)}"
        if failed:
            msg += f"\n⚠️ 部分取消失败：{', '.join(failed)}"
        return msg

    async def clear_queue(
        self,
        client: CloudGameManagerClient,
        *,
        user_pm: int | None,
        stop_active: bool = False,
    ) -> str:
        if not is_bot_owner(user_pm):
            return "❌ 仅管理员可清空共享队列。"
        parts: list[str] = []
        try:
            res = await client.clear_waiting_queue(pool="all")
            cleared = int(res.get("cleared") or 0)
            parts.append(f"🧹 已清空任务与登录等待队列中共 {cleared} 个任务。")
            if stop_active:
                await client.stop_current_queue_task(pool="all")
                parts.append("⚡ 已请求强制中断当前运行中的任务与登录会话。")
        except CGMClientError as exc:
            return f"❌ 清空队列失败：{exc.message}"
        return "\n".join(parts)

    async def shutdown(self) -> None:
        async with self._get_lock():
            tracked = list(self._tracked.values())
            self._tracked.clear()
        for item in tracked:
            if item.login_token:
                self.login_store.revoke(item.login_token)
            if item.bg_task is not None and not item.bg_task.done():
                item.bg_task.cancel()
                try:
                    await item.bg_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.warning(f"[CloudGameUID] 等待后台任务退出失败 #{item.cgm_task_id}: {exc!r}")
            if item.kind == "login_session" and item.client is not None:
                try:
                    await item.client.cancel_task(
                        item.cgm_task_id,
                        reason="plugin_shutdown",
                    )
                except CGMClientError as exc:
                    logger.debug(f"[CloudGameUID] 关闭时取消登录任务 #{item.cgm_task_id} 失败: {exc.message}")
