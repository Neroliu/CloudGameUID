from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
import re
import time

from gsuid_core.logger import logger

from .bindings import BoundAccount, SRABindingStore
from .client import SRAClient, SRAClientError, SRAQRCode, SRATaskStatus
from ..cloudgameuid_core.coordinator import (
    GLOBAL_COORDINATOR,
    CloudTaskContext,
    CloudTaskCoordinator,
    CloudTaskEntry,
)
from ..utils.sender import (
    SendFunc,
    format_duration,
    is_bot_owner,
    mask_user_id,
    safe_send,
    send_at_user,
)

QueueSendResolver = Callable[[str, BoundAccount], Awaitable[SendFunc | None]]

GAME_ID = "sra"
GAME_LABEL = "星铁 SRA"

_QR_TRIGGER_KEYWORDS = (
    "使用米游社 App 扫描二维码登录",
    "打开二维码登录界面",
    "二维码已更新",
)
_QR_SCANNED_KEYWORDS = ("扫码登录成功",)
_ALREADY_LOGGED_IN_KEYWORDS = ("检测到已登录状态",)
_COOKIE_SAVED_KEYWORDS = ("已保存账号",)
_LOGIN_REUSE_OK_KEYWORDS = ("已保存账号", "检测到已登录状态", "登录成功")
_RE_COOKIE_SAVED = re.compile(r"已保存账号\s+(\S+?)\s+的登录态")
_RE_COOKIE_RESTORED = re.compile(r"已恢复账号\s+(\S+?)\s+的登录态")
_COOKIE_MISSING_KEYWORDS = ("尚未保存登录态",)
_LOGIN_FAILURE_KEYWORDS = (
    "登录失败",
    "等待扫码登录超时",
    "打开二维码登录界面失败",
    "账号或密码未设置",
    "尚未保存登录态",
)
_SESSION_TYPE_LABELS = {
    "qr_login": "扫码登录",
    "login": "账号登录",
    "task": "每日任务",
    "single": "单项任务",
}
_STATUS_LABELS = {
    "idle": "空闲",
    "running": "运行中",
    "completed": "已完成",
    "failed": "执行失败",
    "stopped": "已停止",
}
_START_GRACE_SECONDS = 8.0
_MAX_QR_DURATION_SECONDS = 300.0
_MAX_TASK_DURATION_SECONDS = 1800.0
_MAX_CONSECUTIVE_POLL_ERRORS = 5


def extract_new_logs(baseline: list[str], latest: list[str]) -> list[str]:
    if not latest:
        return []
    if not baseline:
        return latest
    base_len = len(baseline)
    latest_len = len(latest)
    # Handle when `latest` fetched a larger window than `baseline` and still contains
    # the entire `baseline` slice (e.g. only 0..N new lines appended since baseline).
    if latest_len >= base_len:
        for start in range(latest_len - base_len, -1, -1):
            if latest[start : start + base_len] == baseline:
                return latest[start + base_len :]
    max_overlap = min(base_len, latest_len)
    for overlap in range(max_overlap, 0, -1):
        if baseline[-overlap:] == latest[:overlap]:
            return latest[overlap:]
    return latest


def format_status_text(
    status: SRATaskStatus,
    active_entry: CloudTaskEntry | None = None,
    pending_count: int = 0,
    *,
    viewer_user_id: str | None = None,
    is_owner: bool = False,
) -> str:
    state_label = _STATUS_LABELS.get(status.status, status.status)
    lines = [f"📊 SRA 当前状态：{state_label} ({status.status})"]
    if active_entry is not None:
        elapsed = format_duration(time.monotonic() - (active_entry.started_at or active_entry.queued_at))
        auto_tag = "[自动每日]" if active_entry.is_auto_daily else ""
        shown_qq = (
            active_entry.user_id
            if (is_owner or (viewer_user_id is not None and str(active_entry.user_id) == str(viewer_user_id)))
            else mask_user_id(active_entry.user_id)
        )
        lines.append(
            f"🎮 全局队列占用：[{active_entry.game_label}] {auto_tag}{active_entry.session_label}"
            f"（{active_entry.alias} / QQ {shown_qq}，已运行 {elapsed}）"
        )
    elif status.is_running:
        lines.append("👤 当前占用：SRA 服务端外部任务运行中")
    if pending_count > 0:
        lines.append(f"📋 共享队列等待中：{pending_count} 项")
    if status.configs:
        lines.append(f"📁 运行配置：{', '.join(status.configs)}")
    if status.unit:
        lines.append(f"⚙️ 当前单元：{status.unit}")
    if len(status.progress) == 2 and status.progress[1] > 0:
        lines.append(f"📈 执行进度：{status.progress[0]}/{status.progress[1]}")
    if status.error:
        lines.append(f"❌ 错误信息：{status.error}")
    return "\n".join(lines)


@dataclass(slots=True)
class ActiveSession:
    session_type: str
    user_id: str
    alias: str
    config_name: str
    send: SendFunc | None
    cmd_prefix: str
    started_at: float = field(default_factory=time.monotonic)
    task_name: str = ""
    baseline_qr_hash: str | None = None
    baseline_logs: list[str] = field(default_factory=list)
    baseline_session_id: str = ""
    last_sent_qr_hash: str | None = None
    qr_notified: bool = False
    qr_scanned_seen: bool = False
    qr_scanned_notified: bool = False
    cookie_saved: bool = False
    cookie_missing: bool = False
    cookie_contaminated: bool = False
    contamination_reason: str = ""
    login_fallback_notified: bool = False
    auto_login_retried: bool = False
    needs_relogin_reset: bool = False
    is_auto_daily: bool = False
    saw_running: bool = False
    terminal_handled: bool = False
    stop_reason: str = ""
    poll_interval: float = 10.0
    qr_poll_interval: float = 3.0
    max_duration: float | None = None

    @property
    def label(self) -> str:
        return _SESSION_TYPE_LABELS.get(self.session_type, self.session_type)


class SRASessionManager:
    """SRA execution manager backed by the global shared CloudTaskCoordinator."""

    def __init__(
        self,
        bindings: SRABindingStore,
        *,
        coordinator: CloudTaskCoordinator | None = None,
        max_qr_duration: float = _MAX_QR_DURATION_SECONDS,
        max_task_duration: float = _MAX_TASK_DURATION_SECONDS,
    ) -> None:
        self.bindings = bindings
        self.coordinator = coordinator or GLOBAL_COORDINATOR
        self._active: ActiveSession | None = None
        self._last_config_name: str = ""
        self._max_qr_duration = max_qr_duration
        self._max_task_duration = max_task_duration

    @property
    def active_session(self) -> ActiveSession | None:
        return self._active

    async def _reset_relogin_safely(self, client: SRAClient, session: ActiveSession) -> None:
        if not session.needs_relogin_reset or not session.config_name:
            return
        try:
            await client.set_config_relogin(session.config_name, False)
            session.needs_relogin_reset = False
        except SRAClientError as exc:
            logger.warning(f"[SRA] 恢复 relogin=False 失败({session.config_name}): {exc}")

    async def _exit_game_safely(self, client: SRAClient, *, context: str) -> bool:
        try:
            ok, msg = await client.exit_game()
            if not ok:
                logger.warning(f"[SRA] {context}退出游戏返回失败: {msg}")
            return ok
        except SRAClientError as exc:
            logger.warning(f"[SRA] {context}退出游戏失败: {exc.message}")
            return False

    async def _stop_server_and_exit(self, client: SRAClient, *, context: str) -> bool:
        with suppress(SRAClientError):
            await client.stop_task()
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            try:
                status = await client.get_task_status()
            except SRAClientError:
                break
            if not status.is_running:
                break
            await asyncio.sleep(0.5)
        return await self._exit_game_safely(client, context=context)

    async def _prepare_clean_browser(
        self,
        client: SRAClient,
        target_config: str | None,
        *,
        force_close: bool = False,
    ) -> None:
        """Close any idle pooled SRA browser before QR login or when switching accounts."""
        target = (target_config or "").strip()
        switching = bool(self._last_config_name and target and self._last_config_name != target)
        if force_close or switching:
            await self._exit_game_safely(client, context="切换账号/重登前清理浏览器")

    async def _capture_baseline(self, client: SRAClient) -> tuple[str | None, list[str]]:
        qr_hash: str | None = None
        logs: list[str] = []
        try:
            qr = await client.get_cloudgame_qrcode()
            if qr is not None:
                qr_hash = qr.sha256
        except SRAClientError:
            pass
        try:
            logs = await client.get_logs(25)
        except SRAClientError:
            pass
        return qr_hash, logs

    async def check_readonly_access(
        self,
        client: SRAClient,
        user_id: str,
        user_pm: int | None,
    ) -> tuple[bool, str, SRATaskStatus]:
        status = await client.get_task_status()
        blocked, deny_msg = self.coordinator.is_occupied_by_other(user_id, user_pm, game_id=GAME_ID)
        if blocked:
            return False, deny_msg, status
        if self._active is None and status.is_running and not is_bot_owner(user_pm):
            return False, "⏳ SRA 服务端当前正在执行外部任务，请等待完成后再试。", status
        return True, "", status

    def _build_abort_callback(
        self,
        client: SRAClient,
        session: ActiveSession,
    ) -> Callable[[str], Awaitable[str | None]]:
        async def _abort(reason: str) -> str | None:
            session.stop_reason = reason
            session.terminal_handled = True
            await self._sync_cookie_state_from_logs(session, client)
            await self._reset_relogin_safely(client, session)
            await self._stop_server_and_exit(client, context="中断任务")
            if session.session_type == "qr_login":
                if session.cookie_saved:
                    return "✅ 本次登录态 Cookie 已保存并绑定，后续可直接复用。"
                return f"⚠️ 停止时 SRA 尚未完成 Cookie 保存，下次仍需重新发送 {session.cmd_prefix}扫码登录{session.alias}。"
            return None

        return _abort

    async def start_qr_login(
        self,
        client: SRAClient,
        *,
        user_id: str,
        user_pm: int | None,
        requested_alias: str | None,
        template_config: str,
        send: SendFunc,
        cmd_prefix: str,
        qr_poll_interval: float,
    ) -> str:
        alias, config_name = self.bindings.allocate_alias_and_config(user_id, requested_alias)

        async def _execute(ctx: CloudTaskContext) -> None:
            status = await client.get_task_status()
            if status.is_running:
                if is_bot_owner(user_pm):
                    await self._stop_server_and_exit(client, context="清理外部任务")
                else:
                    await ctx.report_started("⏳ SRA 服务端当前正在执行外部任务，请稍后再试。")
                    return

            await self._prepare_clean_browser(client, config_name, force_close=True)
            await client.ensure_qr_account_config(
                config_name,
                template_name=template_config,
                relogin=True,
            )
            qr_hash, baseline_logs = await self._capture_baseline(client)
            ok, msg = await client.run_single_task("StartGameTask", config_name)
            if not ok:
                with suppress(SRAClientError):
                    await client.set_config_relogin(config_name, False)
                await ctx.report_started(f"❌ 启动云游戏扫码登录失败：{msg or '未知错误'}")
                return
            self._last_config_name = config_name

            session = ActiveSession(
                session_type="qr_login",
                user_id=str(user_id),
                alias=alias,
                config_name=config_name,
                send=send,
                cmd_prefix=cmd_prefix,
                task_name="StartGameTask",
                baseline_qr_hash=qr_hash,
                baseline_logs=baseline_logs,
                baseline_session_id=status.session_id,
                needs_relogin_reset=True,
                poll_interval=qr_poll_interval,
                qr_poll_interval=qr_poll_interval,
            )
            self._active = session
            ctx.set_abort(self._build_abort_callback(client, session))
            prefix = "▶️ 排队已轮到你！\n" if ctx.was_queued else ""
            await ctx.report_started(
                f"{prefix}🚀 已为账号【{alias}】发起云游戏扫码登录，正在获取二维码...\n"
                "扫码后请等待 SRA 完成登录态 Cookie 保存与自动进入游戏（完成前请勿停止）。\n"
                "⚠️ 风险提示：游戏自动化存在违反服务条款与封禁风险；登录态保存于 Bot 部署者自建 SRA 服务端而非官方服务器，请仅在信任的私人 Bot 使用。"
            )
            await self._poll_session(
                session,
                client,
                ctx,
                poll_interval=qr_poll_interval,
                qr_poll_interval=qr_poll_interval,
            )

        entry = CloudTaskEntry(
            game_id=GAME_ID,
            game_label=GAME_LABEL,
            session_type="qr_login",
            session_label="扫码登录",
            user_id=str(user_id),
            alias=alias,
            account_key=config_name,
            execute=_execute,
            send=send,
        )
        res = await self.coordinator.enqueue(entry)
        return str(res.reply or "")

    async def start_account_login(
        self,
        client: SRAClient,
        *,
        user_id: str,
        user_pm: int | None,
        selector: str | None,
        template_config: str,
        send: SendFunc,
        cmd_prefix: str,
        qr_poll_interval: float,
    ) -> str:
        account = self.bindings.resolve_account(user_id, selector)
        if account is None:
            if selector:
                return f"❌ 未找到已绑定的账号「{selector}」，请先发送 {cmd_prefix}用户列表 查看。"
            return f"❌ 你还没有扫码绑定过账号，请先发送 {cmd_prefix}扫码登录。"

        async def _execute(ctx: CloudTaskContext) -> None:
            status = await client.get_task_status()
            if status.is_running:
                if is_bot_owner(user_pm):
                    await self._stop_server_and_exit(client, context="清理外部任务")
                else:
                    await ctx.report_started("⏳ SRA 服务端当前正在执行外部任务，请稍后再试。")
                    return

            await self._prepare_clean_browser(client, account.config_name)
            await client.ensure_qr_account_config(
                account.config_name,
                template_name=template_config,
                relogin=False,
            )
            qr_hash, baseline_logs = await self._capture_baseline(client)
            ok, msg = await client.run_single_task("StartGameTask", account.config_name)
            if not ok:
                await ctx.report_started(
                    f"❌ 账号【{account.alias}】登录启动失败：{msg or '未知错误'}\n"
                    f"如登录态异常，可发送 {cmd_prefix}扫码登录{account.alias} 重新扫码。"
                )
                return
            self._last_config_name = account.config_name

            session = ActiveSession(
                session_type="login",
                user_id=str(user_id),
                alias=account.alias,
                config_name=account.config_name,
                send=send,
                cmd_prefix=cmd_prefix,
                task_name="StartGameTask",
                baseline_qr_hash=qr_hash,
                baseline_logs=baseline_logs,
                baseline_session_id=status.session_id,
                poll_interval=qr_poll_interval,
                qr_poll_interval=qr_poll_interval,
            )
            self._active = session
            ctx.set_abort(self._build_abort_callback(client, session))
            prefix = "▶️ 排队已轮到你！\n" if ctx.was_queued else ""
            await ctx.report_started(
                f"{prefix}🔑 正在使用已保存登录态登录账号【{account.alias}】...\n"
                "完成后将自动推送结果；若登录态失效会主动提醒并发送续期二维码。"
            )
            await self._poll_session(
                session,
                client,
                ctx,
                poll_interval=qr_poll_interval,
                qr_poll_interval=qr_poll_interval,
            )

        entry = CloudTaskEntry(
            game_id=GAME_ID,
            game_label=GAME_LABEL,
            session_type="login",
            session_label="账号登录",
            user_id=str(user_id),
            alias=account.alias,
            account_key=account.config_name,
            execute=_execute,
            send=send,
        )
        res = await self.coordinator.enqueue(entry)
        return str(res.reply or "")

    async def start_task(
        self,
        client: SRAClient,
        *,
        user_id: str,
        user_pm: int | None,
        selector: str | None,
        template_config: str,
        send: SendFunc,
        cmd_prefix: str,
        poll_interval: float,
        qr_poll_interval: float,
        single_task_name: str | None = None,
        task_timeout: float | None = None,
    ) -> str:
        account, config_name, display_alias, err = await self._resolve_target_config(
            client,
            user_id=user_id,
            user_pm=user_pm,
            selector=selector,
            cmd_prefix=cmd_prefix,
        )
        if err:
            return err

        session_type = "single" if single_task_name else "task"
        desc = f"单任务【{single_task_name}】" if single_task_name else "每日任务"
        timeout_limit = task_timeout if task_timeout is not None else self._max_task_duration

        async def _execute(ctx: CloudTaskContext) -> None:
            status = await client.get_task_status()
            if status.is_running:
                if is_bot_owner(user_pm):
                    await self._stop_server_and_exit(client, context="清理外部任务")
                else:
                    await ctx.report_started("⏳ SRA 服务端当前正在执行外部任务，请稍后再试。")
                    return

            await self._prepare_clean_browser(client, config_name)
            if account is not None and config_name:
                await client.ensure_qr_account_config(
                    config_name,
                    template_name=template_config,
                    relogin=False,
                )
            elif config_name:
                with suppress(SRAClientError):
                    await client.ensure_relogin_disabled_if_qr(config_name)

            qr_hash, baseline_logs = await self._capture_baseline(client)
            if single_task_name:
                ok, msg = await client.run_single_task(single_task_name, config_name)
            else:
                ok, msg = await client.run_task(config_name)

            if not ok:
                await ctx.report_started(f"❌ 启动 SRA {desc}失败：{msg or '未知错误'}")
                return
            if config_name:
                self._last_config_name = config_name

            session = ActiveSession(
                session_type=session_type,
                user_id=str(user_id),
                alias=display_alias,
                config_name=config_name or "",
                send=send,
                cmd_prefix=cmd_prefix,
                task_name=single_task_name or "",
                baseline_qr_hash=qr_hash,
                baseline_logs=baseline_logs,
                baseline_session_id=status.session_id,
                poll_interval=poll_interval,
                qr_poll_interval=qr_poll_interval,
                max_duration=task_timeout,
            )
            self._active = session
            ctx.set_abort(self._build_abort_callback(client, session))
            prefix = "▶️ 排队已轮到你！\n" if ctx.was_queued else ""
            await ctx.report_started(
                f"{prefix}🚀 已启动 SRA {desc}（账号/配置：{display_alias}）。\n"
                f"执行完成或登录失效时将主动通知你（单次上限 {format_duration(timeout_limit)}，超时自动结束并退出游戏）。"
            )
            await self._poll_session(
                session,
                client,
                ctx,
                poll_interval=poll_interval,
                qr_poll_interval=qr_poll_interval,
            )

        entry = CloudTaskEntry(
            game_id=GAME_ID,
            game_label=GAME_LABEL,
            session_type=session_type,
            session_label=desc,
            user_id=str(user_id),
            alias=display_alias,
            account_key=config_name or f"default:{user_id}:{single_task_name or 'daily'}",
            execute=_execute,
            send=send,
        )
        res = await self.coordinator.enqueue(entry)
        return str(res.reply or "")

    async def enqueue_auto_daily_queue(
        self,
        client: SRAClient,
        *,
        template_config: str,
        cmd_prefix: str,
        poll_interval: float,
        qr_poll_interval: float,
        send_resolver: QueueSendResolver,
        task_timeout: float | None = None,
    ) -> list[str]:
        queue = self.bindings.list_auto_daily_queue(only_valid_cookie=True)
        if not queue:
            return ["ℹ️ 当前没有已开启自动每日且 Cookie 可用的 SRA 账号。"]

        try:
            server_configs = set(await client.list_configs())
        except SRAClientError as exc:
            return [f"❌ SRA 自动每日入队失败：无法连接服务端（{exc.message}）"]

        summaries: list[str] = []
        total = len(queue)
        for idx, (user_id, account) in enumerate(queue, start=1):
            send = await send_resolver(user_id, account)
            if account.config_name not in server_configs:
                self.bindings.set_cookie_valid(user_id, account.config_name, False)
                msg = (
                    f"⚠️ [自动每日 {idx}/{total}] 账号【{account.alias}】在 SRA 服务端配置缺失，"
                    f"已跳过，请重新发送 {cmd_prefix}扫码登录{account.alias}。"
                )
                await send_at_user(send, user_id, msg, logger_tag="SRA")
                summaries.append(msg)
                continue

            async def _make_exec(
                _uid: str = user_id,
                _acc: BoundAccount = account,
                _send: SendFunc | None = send,
                _idx: int = idx,
            ) -> Callable[[CloudTaskContext], Awaitable[None]]:
                async def _execute(ctx: CloudTaskContext) -> None:
                    status = await client.get_task_status()
                    if status.is_running:
                        msg = f"⏳ [自动每日 {_idx}/{total}] 账号【{_acc.alias}】执行时 SRA 服务端正忙，已跳过本次执行。"
                        await send_at_user(_send, _uid, msg, logger_tag="SRA")
                        await ctx.report_started(None)
                        return

                    await self._prepare_clean_browser(client, _acc.config_name)
                    await client.ensure_qr_account_config(
                        _acc.config_name,
                        template_name=template_config,
                        relogin=False,
                    )
                    qr_hash, baseline_logs = await self._capture_baseline(client)
                    ok, start_msg = await client.run_task(_acc.config_name)
                    if not ok:
                        msg = (
                            f"❌ [自动每日 {_idx}/{total}] 账号【{_acc.alias}】启动失败："
                            f"{start_msg or '未知错误'}"
                        )
                        await send_at_user(_send, _uid, msg, logger_tag="SRA")
                        await ctx.report_started(None)
                        return
                    self._last_config_name = _acc.config_name

                    session = ActiveSession(
                        session_type="task",
                        user_id=_uid,
                        alias=_acc.alias,
                        config_name=_acc.config_name,
                        send=_send,
                        cmd_prefix=cmd_prefix,
                        baseline_qr_hash=qr_hash,
                        baseline_logs=baseline_logs,
                        baseline_session_id=status.session_id,
                        is_auto_daily=True,
                        poll_interval=poll_interval,
                        qr_poll_interval=qr_poll_interval,
                        max_duration=task_timeout,
                    )
                    self._active = session
                    ctx.set_abort(self._build_abort_callback(client, session))
                    await send_at_user(
                        _send,
                        _uid,
                        f"🌅 [自动每日 {_idx}/{total}] 已开始执行 SRA 账号【{_acc.alias}】的每日任务...",
                        logger_tag="SRA",
                    )
                    await ctx.report_started(None)
                    await self._poll_session(
                        session,
                        client,
                        ctx,
                        poll_interval=poll_interval,
                        qr_poll_interval=qr_poll_interval,
                    )

                return _execute

            exec_fn = await _make_exec()
            entry = CloudTaskEntry(
                game_id=GAME_ID,
                game_label=GAME_LABEL,
                session_type="task",
                session_label="每日任务",
                user_id=user_id,
                alias=account.alias,
                account_key=account.config_name,
                execute=exec_fn,
                send=send,
                is_auto_daily=True,
            )
            res = await self.coordinator.enqueue(entry, wait_startup=False)
            if res.accepted:
                pos_text = "立即开始" if res.status == "started" else f"共享队列第 {res.position} 位"
                summaries.append(f"• 账号【{account.alias}】(QQ {user_id}) 已入队（{pos_text}，任务 #{res.task_id}）")
            else:
                summaries.append(f"• 账号【{account.alias}】(QQ {user_id}) 跳过：{res.reply}")
        return summaries

    async def _resolve_target_config(
        self,
        client: SRAClient,
        *,
        user_id: str,
        user_pm: int | None,
        selector: str | None,
        cmd_prefix: str,
    ) -> tuple[BoundAccount | None, str | None, str, str]:
        owner = is_bot_owner(user_pm)
        if selector and selector.strip():
            account = self.bindings.resolve_account(user_id, selector)
            if account is not None:
                return account, account.config_name, account.alias, ""
            if owner:
                server_configs = await client.list_configs()
                if selector.strip() in server_configs:
                    return None, selector.strip(), selector.strip(), ""
                return None, None, "", f"❌ 未找到绑定账号或服务端配置「{selector.strip()}」。"
            return (
                None,
                None,
                "",
                f"❌ 未找到你绑定的账号「{selector.strip()}」，请先发送 {cmd_prefix}用户列表 查看。",
            )

        active_account = self.bindings.get_active_account(user_id)
        if active_account is not None:
            return active_account, active_account.config_name, active_account.alias, ""
        if owner:
            return None, None, "全部默认配置", ""
        return (
            None,
            None,
            "",
            f"❌ 你还没有扫码绑定过账号，请先发送 {cmd_prefix}扫码登录 进行绑定。",
        )

    async def stop_current(
        self,
        client: SRAClient,
        *,
        user_id: str,
        user_pm: int | None,
    ) -> str:
        owner = is_bot_owner(user_pm)
        active = self.coordinator.active_entry
        if active is not None:
            if active.game_id == GAME_ID:
                if owner or active.user_id == str(user_id):
                    _, msg = await self.coordinator.stop_current(
                        user_id=user_id,
                        user_pm=user_pm,
                        game_id=GAME_ID,
                    )
                    return msg
                cancelled, cancel_msg = await self.coordinator.cancel_queued(
                    user_id=user_id,
                    user_pm=user_pm,
                    game_id=GAME_ID,
                )
                if cancelled:
                    return cancel_msg
                return (
                    f"⏳ 当前正在执行其他用户的 [{active.game_label}] {active.session_label}，"
                    "仅本人或 Bot 主人可停止。"
                )

            cancelled, cancel_msg = await self.coordinator.cancel_queued(
                user_id=user_id,
                user_pm=user_pm,
                game_id=GAME_ID,
            )
            if cancelled:
                return cancel_msg
            if owner:
                status = await client.get_task_status()
                if status.is_running:
                    await self._stop_server_and_exit(client, context="停止外部任务")
                    return "⏹️ 已向 SRA 服务端发送停止信号并尝试退出游戏（未影响其它游戏任务）。"
            return (
                f"ℹ️ 当前没有正在运行的 {GAME_LABEL} 任务"
                f"（共享队列正由 [{active.game_label}] {active.session_label} 占用，未予停止）。\n"
                f"如需停止 [{active.game_label}]，请使用对应游戏停止指令或全局 cg强停。"
            )

        status = await client.get_task_status()
        if not status.is_running:
            return "ℹ️ 当前没有正在运行的 SRA 任务。"
        if not owner:
            return "⏳ SRA 服务端当前正在执行外部任务，仅 Bot 主人可强制停止。"
        await self._stop_server_and_exit(client, context="停止外部任务")
        return "⏹️ 已向 SRA 服务端发送停止信号并尝试退出游戏。"

    async def _poll_session(
        self,
        session: ActiveSession,
        client: SRAClient,
        ctx: CloudTaskContext,
        *,
        poll_interval: float,
        qr_poll_interval: float,
    ) -> None:
        max_duration = (
            session.max_duration
            if session.max_duration is not None
            else (
                self._max_qr_duration
                if session.session_type in {"qr_login", "login"}
                else self._max_task_duration
            )
        )
        consecutive_errors = 0
        last_unit = ""
        try:
            while not ctx.is_cancelled:
                in_login_stage = (
                    session.session_type in {"qr_login", "login"}
                    or not session.saw_running
                    or ("startgame" in last_unit.lower() or "启动游戏" in last_unit)
                )
                interval = qr_poll_interval if in_login_stage else poll_interval
                try:
                    await asyncio.wait_for(ctx.cancel_event.wait(), timeout=interval)
                    return
                except asyncio.TimeoutError:
                    pass

                if ctx.is_cancelled:
                    return

                if time.monotonic() - session.started_at > max_duration:
                    await self._handle_timeout(session, client, max_duration)
                    return

                try:
                    status = await client.get_task_status()
                    consecutive_errors = 0
                except SRAClientError as exc:
                    consecutive_errors += 1
                    logger.warning(f"[SRA] 轮询状态失败({consecutive_errors}): {exc}")
                    if consecutive_errors >= _MAX_CONSECUTIVE_POLL_ERRORS:
                        await self._reset_relogin_safely(client, session)
                        await send_at_user(
                            session.send,
                            session.user_id,
                            f"❌ 连续多次无法连接 SRA 服务端（{exc.message}），已停止本次监控并释放队列。",
                            logger_tag="SRA",
                        )
                        return
                    continue

                if status.is_running:
                    session.saw_running = True
                    last_unit = status.unit
                    aborted = await self._inspect_runtime_progress(session, client)
                    if aborted:
                        return
                    continue

                elapsed = time.monotonic() - session.started_at
                is_stale_prev = (
                    bool(session.baseline_session_id)
                    and status.session_id == session.baseline_session_id
                    and not session.saw_running
                )
                if (
                    (status.status == "idle" or is_stale_prev)
                    and not session.saw_running
                    and elapsed < _START_GRACE_SECONDS
                ):
                    continue

                should_continue = await self._handle_terminal_status(session, client, status)
                if should_continue:
                    last_unit = "StartGameTask"
                    continue
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"[SRA] 后台轮询异常: {exc}")
            await self._reset_relogin_safely(client, session)
            await send_at_user(
                session.send,
                session.user_id,
                f"❌ SRA {session.label}（{session.alias}）监控发生异常，已自动释放队列。",
                logger_tag="SRA",
            )
        finally:
            await self._reset_relogin_safely(client, session)
            if self._active is session:
                self._active = None

    async def _handle_timeout(
        self,
        session: ActiveSession,
        client: SRAClient,
        max_duration: float,
    ) -> None:
        session.stop_reason = "timeout"
        session.terminal_handled = True
        logger.warning(
            f"[SRA] 会话超时({max_duration:.0f}s)，自动停止任务并退出游戏: "
            f"type={session.session_type}, alias={session.alias}"
        )
        await self._sync_cookie_state_from_logs(session, client)
        await self._reset_relogin_safely(client, session)
        exited_game = await self._stop_server_and_exit(client, context="超时")

        prefix_tag = "[自动每日] " if session.is_auto_daily else ""
        exit_note = "并已退出游戏" if exited_game else "（退出游戏指令已尝试）"
        await send_at_user(
            session.send,
            session.user_id,
            f"⏰ {prefix_tag}SRA {session.label}（{session.alias}）已超过最长运行时间"
            f"（{format_duration(max_duration)}），已自动停止任务{exit_note}并释放队列。",
            logger_tag="SRA",
        )

    async def _handle_cookie_contamination(
        self,
        session: ActiveSession,
        client: SRAClient,
    ) -> None:
        session.stop_reason = "cookie_contamination"
        session.terminal_handled = True
        reason = session.contamination_reason or "检测到 SRA 服务端登录态与目标账号不匹配"
        logger.error(
            f"[SRA] 触发防串号中止: type={session.session_type}, user={session.user_id}, "
            f"config={session.config_name}, reason={reason}"
        )
        await self._reset_relogin_safely(client, session)
        await self._stop_server_and_exit(client, context="防串号中止")
        if session.config_name:
            self.bindings.set_cookie_valid(session.user_id, session.config_name, False)
        await send_at_user(
            session.send,
            session.user_id,
            f"🚨 为防止串号/串 Cookie，已自动中止账号【{session.alias}】的 {session.label}并退出浏览器！\n"
            f"📝 异常原因：{reason}\n"
            "🔧 建议：请 Bot 主人检查并修复 SRA 服务端的 Cookie 清理与多账号隔离逻辑（或清理服务端残留浏览器缓存）后，再重新扫码绑定。",
            logger_tag="SRA",
        )

    async def _sync_cookie_state_from_logs(
        self,
        session: ActiveSession,
        client: SRAClient,
    ) -> list[str]:
        logs: list[str] = []
        try:
            logs = await client.get_logs(25)
        except SRAClientError:
            return []
        new_logs = extract_new_logs(session.baseline_logs, logs)

        if any(any(kw in line for kw in _QR_SCANNED_KEYWORDS) for line in new_logs):
            session.qr_scanned_seen = True

        # Detect cross-account cookie restore/save mismatch in SRA server logs
        if session.config_name and not session.cookie_contaminated:
            for line in new_logs:
                m_restore = _RE_COOKIE_RESTORED.search(line)
                if m_restore and m_restore.group(1) != session.config_name:
                    session.cookie_contaminated = True
                    session.contamination_reason = (
                        f"SRA 服务端实际恢复了账号「{m_restore.group(1)}」的登录态，"
                        f"与目标账号「{session.config_name}」不一致"
                    )
                    break
                m_save = _RE_COOKIE_SAVED.search(line)
                if m_save and m_save.group(1) != session.config_name:
                    session.cookie_contaminated = True
                    session.contamination_reason = (
                        f"SRA 服务端保存到了账号「{m_save.group(1)}」的登录态，"
                        f"与目标账号「{session.config_name}」不一致"
                    )
                    break

        # During qr_login (relogin=True), hitting "检测到已登录状态" WITHOUT scanning a QR code
        # means SRA failed to clear the previous user's login session in Chrome.
        if (
            session.session_type == "qr_login"
            and not session.qr_scanned_seen
            and not session.cookie_contaminated
            and any(any(kw in line for kw in _ALREADY_LOGGED_IN_KEYWORDS) for line in new_logs)
        ):
            session.cookie_contaminated = True
            session.contamination_reason = (
                "发起扫码登录（已要求强制重登）后尚未扫码，SRA 服务端却直接检测到「已登录状态」，"
                "疑似残留了上一个用户的登录态 Cookie/localStorage"
            )

        if not session.cookie_contaminated:
            if session.session_type == "qr_login":
                saved_for_target = False
                if session.qr_scanned_seen:
                    for line in new_logs:
                        if any(kw in line for kw in _COOKIE_SAVED_KEYWORDS):
                            m_save = _RE_COOKIE_SAVED.search(line)
                            if not session.config_name or (m_save and m_save.group(1) == session.config_name):
                                saved_for_target = True
                                break
                should_mark_saved = saved_for_target
            else:
                should_mark_saved = any(
                    any(kw in line for kw in _LOGIN_REUSE_OK_KEYWORDS) for line in new_logs
                )

            if should_mark_saved and not session.cookie_saved:
                session.cookie_saved = True
                await self._reset_relogin_safely(client, session)
                if session.config_name:
                    if session.session_type == "qr_login":
                        self.bindings.bind_account(
                            session.user_id,
                            session.alias,
                            session.config_name,
                            set_active=True,
                            cookie_valid=True,
                        )
                    else:
                        self.bindings.touch_login(
                            session.user_id,
                            session.config_name,
                            cookie_valid=True,
                        )
        if any(any(kw in line for kw in _COOKIE_MISSING_KEYWORDS) for line in new_logs):
            session.cookie_missing = True
        return new_logs

    async def _inspect_runtime_progress(
        self,
        session: ActiveSession,
        client: SRAClient,
    ) -> bool:
        new_logs = await self._sync_cookie_state_from_logs(session, client)

        if session.cookie_contaminated:
            await self._handle_cookie_contamination(session, client)
            return True

        if (
            session.session_type == "qr_login"
            and session.qr_scanned_seen
            and not session.qr_scanned_notified
        ):
            session.qr_scanned_notified = True
            await safe_send(
                session.send,
                f"📲 账号【{session.alias}】已扫码确认！SRA 正在进入云游戏并保存登录态 Cookie，请稍候（完成前请勿停止）...",
                logger_tag="SRA",
            )

        if session.cookie_saved:
            return False

        qr_logged = any(
            any(keyword in line for keyword in _QR_TRIGGER_KEYWORDS)
            for line in new_logs
        )

        # For cookie-reuse sessions (task / single / login), NEVER claim login expired or push
        # a renewal QR unless SRA actually logged opening a QR screen in THIS session's new logs.
        if session.session_type != "qr_login" and not qr_logged and not session.qr_notified:
            return False

        qr: SRAQRCode | None = None
        try:
            qr = await client.get_cloudgame_qrcode()
        except SRAClientError:
            return False

        if qr is None:
            return False
        if qr.sha256 == session.last_sent_qr_hash:
            return False
        if session.session_type != "qr_login":
            # Never resend a stale QR PNG left on disk from an earlier session
            if session.baseline_qr_hash is not None and qr.sha256 == session.baseline_qr_hash:
                return False
        elif qr.sha256 == session.baseline_qr_hash and not qr_logged:
            return False

        is_refresh = session.qr_notified
        session.last_sent_qr_hash = qr.sha256
        session.qr_notified = True

        if session.session_type == "qr_login":
            if is_refresh:
                header = f"🔄 登录二维码已刷新，请扫描最新二维码（账号：{session.alias}）："
            else:
                header = f"📱 请使用米游社 App 扫描下方二维码登录（账号：{session.alias}）："
            await send_at_user(session.send, session.user_id, header, logger_tag="SRA")
            await safe_send(session.send, qr.image_bytes, logger_tag="SRA")
            return False

        if not session.login_fallback_notified:
            session.login_fallback_notified = True
            header = (
                f"⚠️ 账号【{session.alias}】已保存的登录态已失效（自动登录失败），"
                f"已自动为你获取续期二维码，请使用米游社 App 扫描继续；"
                f"如需取消请发送 {session.cmd_prefix}停止："
            )
        else:
            header = f"🔄 账号【{session.alias}】续期二维码已刷新，请扫描最新二维码："
        await send_at_user(session.send, session.user_id, header, logger_tag="SRA")
        await safe_send(session.send, qr.image_bytes, logger_tag="SRA")
        return False

    async def _handle_terminal_status(
        self,
        session: ActiveSession,
        client: SRAClient,
        status: SRATaskStatus,
    ) -> bool:
        if session.terminal_handled:
            return False
        session.terminal_handled = True
        logger.info(
            f"[SRA] 会话结束: type={session.session_type}, alias={session.alias}, status={status.status}"
        )
        await self._sync_cookie_state_from_logs(session, client)
        if session.cookie_contaminated:
            await self._handle_cookie_contamination(session, client)
            return False
        await self._reset_relogin_safely(client, session)
        elapsed_text = format_duration(time.monotonic() - session.started_at)

        if status.status == "stopped":
            if session.stop_reason in {"admin_interrupt", "owner_stop"}:
                return False
            await send_at_user(
                session.send,
                session.user_id,
                f"⚠️ SRA {session.label}（{session.alias}）已在服务端停止（耗时 {elapsed_text}）。",
                logger_tag="SRA",
            )
            if session.session_type == "task":
                await self._exit_game_safely(client, context="每日任务停止")
            return False

        if status.status == "failed":
            if (
                session.session_type == "qr_login"
                and session.cookie_saved
                and not session.auto_login_retried
                and session.config_name
            ):
                session.auto_login_retried = True
                qr_hash, baseline_logs = await self._capture_baseline(client)
                ok, _ = await client.run_single_task("StartGameTask", session.config_name)
                if ok:
                    session.session_type = "login"
                    session.baseline_qr_hash = qr_hash
                    session.baseline_logs = baseline_logs
                    session.baseline_session_id = status.session_id
                    session.saw_running = False
                    session.terminal_handled = False
                    await safe_send(
                        session.send,
                        f"🔄 账号【{session.alias}】扫码已成功并保存 Cookie，检测到停留在游戏登录界面，正在自动执行一次登录...",
                        logger_tag="SRA",
                    )
                    return True

            recent_logs = await self._fetch_recent_log_tail(client, session.baseline_logs, limit=6)
            login_failed = (
                session.session_type in {"qr_login", "login"}
                or session.login_fallback_notified
                or session.cookie_missing
                or any(any(kw in line for kw in _LOGIN_FAILURE_KEYWORDS) for line in recent_logs)
            )
            if login_failed and session.config_name and not session.cookie_saved:
                self.bindings.set_cookie_valid(session.user_id, session.config_name, False)

            reason = status.error or (recent_logs[-1] if recent_logs else "未知原因")
            prefix_tag = "[自动每日] " if session.is_auto_daily else ""
            lines = [
                f"❌ {prefix_tag}SRA {session.label}失败（账号/配置：{session.alias}，耗时 {elapsed_text}）",
                f"📝 失败原因：{reason}",
            ]
            if login_failed:
                lines.append(
                    f"🔑 提示：登录失败或登录态已过期，请发送 {session.cmd_prefix}扫码登录{session.alias} 重新扫码。"
                )
            if recent_logs:
                lines.append("📋 最近日志：\n" + "\n".join(recent_logs[-5:]))
            await send_at_user(session.send, session.user_id, "\n".join(lines), logger_tag="SRA")
            if session.session_type in {"task", "qr_login", "login"}:
                await self._exit_game_safely(client, context=f"{session.label}失败")
            return False

        # Completed
        if session.session_type == "qr_login":
            if not session.qr_scanned_seen:
                session.cookie_contaminated = True
                session.contamination_reason = (
                    "本次扫码登录未观测到「扫码登录成功」记录即直接完成，疑似复用了服务端残留的他人登录态"
                )
                await self._handle_cookie_contamination(session, client)
                return False
            self.bindings.bind_account(
                session.user_id,
                session.alias,
                session.config_name,
                set_active=True,
                cookie_valid=True,
            )
            await send_at_user(
                session.send,
                session.user_id,
                f"✅ 扫码登录成功并已进入游戏！已绑定账号【{session.alias}】并设为当前账号（耗时 {elapsed_text}）。\n"
                f"后续可直接发送 {session.cmd_prefix}登录、{session.cmd_prefix}运行 或 {session.cmd_prefix}开启自动每日。",
                logger_tag="SRA",
            )
            await self._exit_game_safely(client, context="扫码登录完成")
            return False

        if session.session_type == "login":
            if session.login_fallback_notified:
                with suppress(SRAClientError):
                    await client.set_config_relogin(session.config_name, False)
            self.bindings.touch_login(session.user_id, session.config_name, cookie_valid=True)
            await send_at_user(
                session.send,
                session.user_id,
                f"✅ 账号【{session.alias}】登录成功！（Cookie 已就绪，耗时 {elapsed_text}）\n"
                f"可继续发送 {session.cmd_prefix}运行 或 {session.cmd_prefix}开启自动每日。",
                logger_tag="SRA",
            )
            return False

        if session.config_name:
            self.bindings.touch_login(session.user_id, session.config_name, cookie_valid=True)
        prefix_tag = "[自动每日] " if session.is_auto_daily else ""
        desc = f"单任务【{session.task_name}】" if session.task_name else "每日任务"
        await send_at_user(
            session.send,
            session.user_id,
            f"✅ {prefix_tag}SRA {desc}执行完成！\n📌 账号/配置：{session.alias}\n⏱️ 耗时：{elapsed_text}",
            logger_tag="SRA",
        )
        if session.session_type == "task":
            await self._exit_game_safely(client, context="每日任务完成")
        return False

    async def _fetch_recent_log_tail(
        self,
        client: SRAClient,
        baseline_logs: list[str],
        *,
        limit: int = 6,
    ) -> list[str]:
        try:
            latest = await client.get_logs(20)
        except SRAClientError:
            return []
        new_logs = extract_new_logs(baseline_logs, latest)
        return (new_logs or latest)[-limit:]
