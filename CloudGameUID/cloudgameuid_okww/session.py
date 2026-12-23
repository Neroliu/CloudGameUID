from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any

from gsuid_core.logger import logger

from .bindings import OKWWBindingStore, OKWWBoundAccount
from .client import (
    EXIT_LOGIN_REQUIRED,
    EXIT_MAINTENANCE,
    OKWWClient,
    OKWWClientError,
    OKWWCloudStatus,
    OKWWLoginStatus,
    OKWWMaintenanceError,
    OKWWTaskStatus,
)
from .login_web import (
    OKWW_LOGIN_STORE,
    OKWW_WEB_ROUTE_PREFIX,
    OKWWLoginSession,
    OKWWLoginSessionStore,
    build_login_link_payload,
)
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
    send_at_user,
)

QueueSendResolver = Callable[[str, OKWWBoundAccount], Awaitable[SendFunc | None]]
AccountTagRotatedCallback = Callable[[str, str, OKWWBoundAccount], Awaitable[Any]]

GAME_ID = "okww"
GAME_LABEL = "鸣潮 OK-WW"

_CLOUD_STATE_LABELS = {
    "stopped": "浏览器未启动",
    "need_login": "等待登录",
    "logged_in_lobby": "已登录大厅",
    "in_queue": "云游戏排队中",
    "in_game": "游戏中",
    "disconnected": "连接断开",
    "maintenance": "服务器维护中",
    "unknown": "状态未知",
}
_TASK_RESULT_LABELS = {
    "success": "已完成",
    "error": "执行失败",
    "login_required": "登录态过期",
    "maintenance": "服务器维护中",
}
_SESSION_TYPE_LABELS = {
    "web_login": "网页登录",
    "task": "每日任务",
    "single": "单项任务",
}
_START_GRACE_SECONDS = 8.0
_MAX_TASK_DURATION_SECONDS = 1800.0
_MAX_CONSECUTIVE_POLL_ERRORS = 5


def format_status_text(
    task_status: OKWWTaskStatus,
    cloud_status: OKWWCloudStatus | None = None,
    active_entry: CloudTaskEntry | None = None,
    pending_count: int = 0,
    *,
    viewer_user_id: str | None = None,
    is_owner: bool = False,
) -> str:
    running_label = task_status.current_task_name or task_status.current_task or "准备中"
    task_state = (
        f"运行中（{running_label}）"
        if task_status.is_running
        else _TASK_RESULT_LABELS.get(task_status.last_result, "空闲")
    )
    lines = [f"📊 OK-WW 当前状态：{task_state}"]
    if cloud_status is not None:
        cloud_label = _CLOUD_STATE_LABELS.get(cloud_status.state, cloud_status.state)
        lines.append(f"☁️ 云·鸣潮页面：{cloud_label} ({cloud_status.state})")
        if cloud_status.queue_info:
            lines.append(f"🕒 云游戏排队：{cloud_status.queue_info}")
        if cloud_status.maintenance:
            detail = cloud_status.maintenance.get("detail") or "维护中"
            lines.append(f"🚧 维护提示：{detail}")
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
    elif task_status.is_running:
        lines.append("👤 当前占用：OK-WW 服务端外部任务运行中")
    if pending_count > 0:
        lines.append(f"📋 共享队列等待中：{pending_count} 项")
    if task_status.queue:
        lines.append(f"📌 服务端任务队列：{', '.join(task_status.queue)}")
    if task_status.last_error:
        lines.append(f"❌ 最近错误：{task_status.last_error}")
    return "\n".join(lines)


@dataclass(slots=True)
class OKWWActiveSession:
    session_type: str
    user_id: str
    alias: str
    account_tag: str
    send: SendFunc | None
    cmd_prefix: str
    started_at: float = field(default_factory=time.monotonic)
    tasks: list[str] = field(default_factory=list)
    is_auto_daily: bool = False
    login_token: str = ""
    saw_running: bool = False
    terminal_handled: bool = False
    stop_reason: str = ""
    max_duration: float | None = None

    @property
    def label(self) -> str:
        return _SESSION_TYPE_LABELS.get(self.session_type, self.session_type)


class OKWWSessionManager:
    """OK-WW execution & web-login session manager backed by CloudTaskCoordinator."""

    def __init__(
        self,
        bindings: OKWWBindingStore,
        *,
        coordinator: CloudTaskCoordinator | None = None,
        login_store: OKWWLoginSessionStore | None = None,
        max_task_duration: float = _MAX_TASK_DURATION_SECONDS,
        on_account_tag_rotated: AccountTagRotatedCallback | None = None,
    ) -> None:
        self.bindings = bindings
        self.coordinator = coordinator or GLOBAL_COORDINATOR
        self.login_store = login_store or OKWW_LOGIN_STORE
        self._active: OKWWActiveSession | None = None
        self._max_task_duration = max_task_duration
        self.on_account_tag_rotated = on_account_tag_rotated

    async def _bind_account_with_tag_migration(
        self,
        user_id: str,
        alias: str,
        account_tag: str,
        *,
        set_active: bool = True,
        session_valid: bool = True,
    ) -> OKWWBoundAccount:
        accounts, _ = self.bindings.list_accounts(user_id)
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
        bound = self.bindings.bind_account(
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
                await self.on_account_tag_rotated(str(user_id), old_tag, bound)
            except Exception as exc:
                logger.warning(
                    f"[OK-WW] 账号标签轮换迁移回调失败({old_tag}->{bound.account_tag}): {exc}"
                )
        return bound

    @property
    def active_session(self) -> OKWWActiveSession | None:
        return self._active

    async def _stop_backend_safely(self, client: OKWWClient, *, context: str) -> bool:
        try:
            await client.stop_backend()
            return True
        except OKWWClientError as exc:
            logger.warning(f"[OK-WW] {context}停止任务并关闭浏览器失败: {exc.message}")
            return False

    async def _close_browser_for_profile_switch(self, client: OKWWClient) -> None:
        """Ensure any leftover browser session is closed so the target account_tag profile loads cleanly."""
        with suppress(OKWWClientError):
            st = await client.get_cloud_status(inspect=False)
            if st.connected:
                await client.stop_browser()

    async def _ensure_tasks_policy_safely(self, client: OKWWClient, tasks: list[str]) -> None:
        if not hasattr(client, "ensure_task_config_policy"):
            return
        customized = self.bindings.is_daily_additional_customized()
        seen: set[str] = set()
        for task_id in tasks:
            tid = str(task_id or "").strip()
            if not tid or tid in seen:
                continue
            seen.add(tid)
            try:
                try:
                    detail = await client.ensure_task_config_policy(
                        tid,
                        allow_default_additional_upgrade=not customized,
                    )
                except TypeError:
                    detail = await client.ensure_task_config_policy(tid)
                if tid == "DailyTask" and isinstance(detail, dict):
                    fields = {
                        str(f.get("key") or ""): f.get("value")
                        for f in (detail.get("fields") or [])
                        if isinstance(f, dict)
                    }
                    logger.info(
                        f"[OK-WW] 任务策略同步完成(DailyTask): "
                        f"exit_after={fields.get('Exit After Task')}, "
                        f"additional={fields.get('Additional Tasks to Run After Daily Task')}"
                    )
            except OKWWClientError as exc:
                logger.warning(f"[OK-WW] 同步任务策略配置({tid})失败: {exc.message}")

    async def _probe_strict_login(self, client: OKWWClient) -> OKWWLoginStatus:
        """Query strict /api/cloudgame/login/status (falls back to /api/cloudgame/status only on 404)."""
        try:
            return await client.get_login_status()
        except OKWWClientError as err:
            if err.status_code != 404:
                raise
        cloud = await client.get_cloud_status(inspect=True)
        return OKWWLoginStatus(
            ok=True,
            connected=cloud.connected,
            logged_in=bool(cloud.logged_in) if cloud.logged_in is not None else cloud.is_logged_in,
            stage="logged_in" if cloud.is_logged_in else "need_login",
            state=cloud.state,
            message="当前已处于登录状态" if cloud.is_logged_in else "当前未登录",
        )

    async def check_readonly_access(
        self,
        client: OKWWClient,
        user_id: str,
        user_pm: int | None,
    ) -> tuple[bool, str, OKWWTaskStatus]:
        status = await client.get_task_status()
        blocked, deny_msg = self.coordinator.is_occupied_by_other(user_id, user_pm, game_id=GAME_ID)
        if blocked:
            return False, deny_msg, status
        if self._active is None and status.is_running and not is_bot_owner(user_pm):
            return False, "⏳ OK-WW 服务端当前正在执行外部任务，请等待完成后再试。", status
        return True, "", status

    def _build_abort_callback(
        self,
        client: OKWWClient,
        session: OKWWActiveSession,
    ) -> Callable[[str], Awaitable[str | None]]:
        async def _abort(reason: str) -> str | None:
            session.stop_reason = reason
            session.terminal_handled = True
            if session.login_token:
                self.login_store.revoke(session.login_token)
                session.login_token = ""
            await self._stop_backend_safely(client, context="中断任务")
            return None

        return _abort

    async def start_web_login(
        self,
        client: OKWWClient,
        *,
        user_id: str,
        user_pm: int | None,
        requested_alias: str | None,
        send: SendFunc,
        cmd_prefix: str,
        login_base_url: str,
        login_ttl: float,
        forward: bool = True,
        use_qr: bool = False,
        is_group: bool = False,
        bot_id: str = "",
        temp_dir: Path | None = None,
        poll_interval: float = 3.0,
        force_web_login: bool = False,
    ) -> Any:
        if is_group:
            return (
                f"🔒 为防止一次性登录链接在群聊泄露或被他人劫持，请私聊机器人发送 {cmd_prefix}登录。"
            )
        clean_base_url = login_base_url.strip().rstrip("/")
        if not clean_base_url:
            return (
                "❌ 未配置 OK-WW 网页登录域名（OKWWLoginUrl），为保障手机号与验证码传输安全，"
                "已拒绝回退明文 HTTP。请管理员在插件配置中填写 HTTPS 反向代理地址（如 https://bot.example.com）。"
            )
        existing_account = (
            self.bindings.resolve_account(user_id, requested_alias)
            if (requested_alias and requested_alias.strip())
            else None
        )
        alias, account_tag = self.bindings.allocate_alias_and_tag(
            user_id,
            requested_alias,
            force_new_tag=force_web_login,
        )
        if existing_account is None and requested_alias is None and force_web_login:
            existing_account = self.bindings.get_active_account(user_id)

        # New/re-bound accounts (e.g. after deleting an old account) or explicit relogin MUST open web login
        allow_reuse_saved_session = (
            (not force_web_login)
            and (existing_account is not None)
            and existing_account.session_valid
            and existing_account.account_tag == account_tag
        )

        async def _execute(ctx: CloudTaskContext) -> None:
            task_status = await client.get_task_status()
            if task_status.is_running:
                if is_bot_owner(user_pm):
                    await self._stop_backend_safely(client, context="清理外部任务")
                else:
                    await ctx.report_started("⏳ OK-WW 服务端当前正在执行外部任务，请稍后再试。")
                    return

            await self._close_browser_for_profile_switch(client)
            try:
                cloud_status = await client.start_browser(account_tag=account_tag)
            except OKWWMaintenanceError as err:
                await ctx.report_started(f"🚧 云·鸣潮服务器维护中，无法登录：{err.detail}")
                return
            except OKWWClientError as err:
                await ctx.report_started(f"❌ 启动 OK-WW 无头浏览器失败：{err.message}")
                return

            if cloud_status.is_maintenance:
                detail = str((cloud_status.maintenance or {}).get("detail") or "服务器维护中")
                await self._stop_backend_safely(client, context="维护退出")
                await ctx.report_started(f"🚧 云·鸣潮服务器维护中，无法登录：{detail}")
                return

            try:
                login_status = await self._probe_strict_login(client)
            except OKWWMaintenanceError as err:
                await self._stop_backend_safely(client, context="维护退出")
                await ctx.report_started(f"🚧 云·鸣潮服务器维护中，无法登录：{err.detail}")
                return
            except OKWWClientError as err:
                await self._stop_backend_safely(client, context="登录态检测失败")
                await ctx.report_started(f"❌ 检测云·鸣潮登录状态失败：{err.message}")
                return

            if login_status.is_maintenance:
                detail = login_status.error_message or login_status.message or "服务器维护中"
                await self._stop_backend_safely(client, context="维护退出")
                await ctx.report_started(f"🚧 云·鸣潮服务器维护中，无法登录：{detail}")
                return

            logger.info(
                f"[OK-WW] 登录态探针: tag={account_tag}, allow_reuse={allow_reuse_saved_session}, "
                f"cloud_state={cloud_status.state}, cloud_logged_in={cloud_status.logged_in}, "
                f"login_stage={login_status.stage}, login_logged_in={login_status.logged_in}, "
                f"has_sdk_token={login_status.has_sdk_token}, cuid={login_status.cuid or '-'}, "
                f"dialog={login_status.login_dialog_visible}"
            )

            if allow_reuse_saved_session and login_status.is_logged_in:
                await self._bind_account_with_tag_migration(
                    user_id,
                    alias,
                    account_tag,
                    set_active=True,
                    session_valid=True,
                )
                await self._stop_backend_safely(client, context="复用登录态完成")
                msg = (
                    f"✅ 检测到账号【{alias}】已有有效的云·鸣潮持久化登录态！\n"
                    f"已完成绑定并设为当前账号，可直接发送 {cmd_prefix}运行 或 {cmd_prefix}开启自动每日。\n"
                    f"如需切换其他手机号重新登录，请发送 {cmd_prefix}重新登录{alias}。"
                )
                if ctx.was_queued:
                    await ctx.report_started(None)
                    await send_at_user(send, user_id, msg, logger_tag="OK-WW")
                else:
                    await ctx.report_started(msg)
                return

            # Proactively open the Kuro H5 SDK login dialog so #anchor-phone is ready immediately
            initial_logged_in = login_status.is_logged_in
            if not login_status.login_dialog_visible and not login_status.h5_sdk_phone_visible:
                with suppress(OKWWClientError):
                    try:
                        _, _, open_data = await client.login_open(
                            force=not allow_reuse_saved_session,
                            timeout=8.0,
                        )
                    except TypeError:
                        _, _, open_data = await client.login_open(timeout=8.0)
                    if isinstance(open_data, dict) and isinstance(open_data.get("logged_in"), bool):
                        initial_logged_in = bool(open_data["logged_in"])

            login_sess: OKWWLoginSession = self.login_store.create(
                user_id=user_id,
                alias=alias,
                account_tag=account_tag,
                client=client,
                ttl_seconds=login_ttl,
                initial_logged_in=initial_logged_in,
            )
            session = OKWWActiveSession(
                session_type="web_login",
                user_id=str(user_id),
                alias=alias,
                account_tag=account_tag,
                send=send,
                cmd_prefix=cmd_prefix,
                login_token=login_sess.token,
                max_duration=login_ttl,
            )
            self._active = session
            ctx.set_abort(self._build_abort_callback(client, session))

            login_url = f"{clean_base_url}{OKWW_WEB_ROUTE_PREFIX}/i/{login_sess.token}"
            payload = await build_login_link_payload(
                user_id=str(user_id),
                alias=alias,
                login_url=login_url,
                ttl_seconds=login_ttl,
                forward=forward,
                use_qr=use_qr,
                is_group=False,
                bot_id=bot_id,
                temp_dir=temp_dir,
            )
            if ctx.was_queued:
                await send_at_user(
                    send,
                    user_id,
                    f"▶️ 排队已轮到你！正在发送云·鸣潮账号【{alias}】的一次性安全登录链接...",
                    logger_tag="OK-WW",
                )
            await ctx.report_started(payload)
            await self._poll_web_login(
                session,
                login_sess,
                client,
                ctx,
                poll_interval=poll_interval,
                initial_logged_in=initial_logged_in,
            )

        entry = CloudTaskEntry(
            game_id=GAME_ID,
            game_label=GAME_LABEL,
            session_type="web_login",
            session_label="网页登录",
            user_id=str(user_id),
            alias=alias,
            account_key=account_tag,
            execute=_execute,
            send=send,
        )
        res = await self.coordinator.enqueue(entry, startup_timeout=75.0)
        return res.reply

    async def _poll_web_login(
        self,
        session: OKWWActiveSession,
        login_sess: OKWWLoginSession,
        client: OKWWClient,
        ctx: CloudTaskContext,
        *,
        poll_interval: float,
        initial_logged_in: bool = False,
    ) -> None:
        consecutive_errors = 0
        saw_not_logged_in = not initial_logged_in
        try:
            while not ctx.is_cancelled:
                try:
                    await asyncio.wait_for(ctx.cancel_event.wait(), timeout=poll_interval)
                    return
                except asyncio.TimeoutError:
                    pass

                if ctx.is_cancelled:
                    return

                if login_sess.done:
                    await self._finish_web_login_success(session, client)
                    return

                if login_sess.maintenance_detail:
                    await self._finish_web_login_maintenance(session, client, login_sess.maintenance_detail)
                    return

                if login_sess.is_expired:
                    await self._finish_web_login_timeout(session, client)
                    return

                try:
                    login_st = await self._probe_strict_login(client)
                    consecutive_errors = 0
                except OKWWMaintenanceError as err:
                    await self._finish_web_login_maintenance(session, client, err.detail)
                    return
                except OKWWClientError as exc:
                    consecutive_errors += 1
                    logger.warning(f"[OK-WW] 轮询登录态失败({consecutive_errors}): {exc.message}")
                    if consecutive_errors >= _MAX_CONSECUTIVE_POLL_ERRORS:
                        await send_at_user(
                            session.send,
                            session.user_id,
                            f"❌ 连续多次无法连接 OK-WW 服务端（{exc.message}），本次登录已取消并释放队列。",
                            logger_tag="OK-WW",
                        )
                        return
                    continue

                if not login_st.is_logged_in:
                    saw_not_logged_in = True
                elif saw_not_logged_in:
                    await self._finish_web_login_success(session, client)
                    return
                if login_st.is_maintenance:
                    detail = login_st.error_message or login_st.message or "服务器维护中"
                    await self._finish_web_login_maintenance(session, client, detail)
                    return
        except asyncio.CancelledError:
            raise
        finally:
            if session.login_token:
                self.login_store.revoke(session.login_token)
                session.login_token = ""
            if self._active is session:
                self._active = None

    async def _finish_web_login_success(
        self,
        session: OKWWActiveSession,
        client: OKWWClient,
    ) -> None:
        if session.terminal_handled:
            return
        session.terminal_handled = True
        if session.login_token:
            self.login_store.mark_done(session.login_token)
            self.login_store.revoke(session.login_token)
            session.login_token = ""
        await self._bind_account_with_tag_migration(
            session.user_id,
            session.alias,
            session.account_tag,
            set_active=True,
            session_valid=True,
        )
        await self._stop_backend_safely(client, context="登录完成保存会话")
        elapsed = format_duration(time.monotonic() - session.started_at)
        await send_at_user(
            session.send,
            session.user_id,
            f"✅ 云·鸣潮账号【{session.alias}】网页登录成功并已绑定！（耗时 {elapsed}）\n"
            f"登录态已持久化保存，后续可直接发送 {session.cmd_prefix}运行 或 {session.cmd_prefix}开启自动每日。",
            logger_tag="OK-WW",
        )

    async def _finish_web_login_maintenance(
        self,
        session: OKWWActiveSession,
        client: OKWWClient,
        detail: str,
    ) -> None:
        if session.terminal_handled:
            return
        session.terminal_handled = True
        if session.login_token:
            self.login_store.revoke(session.login_token)
            session.login_token = ""
        await self._stop_backend_safely(client, context="登录期间维护")
        await send_at_user(
            session.send,
            session.user_id,
            f"🚧 云·鸣潮服务器维护中（{detail}），已自动取消本次登录并释放队列。",
            logger_tag="OK-WW",
        )

    async def _finish_web_login_timeout(
        self,
        session: OKWWActiveSession,
        client: OKWWClient,
    ) -> None:
        if session.terminal_handled:
            return
        session.terminal_handled = True
        if session.login_token:
            self.login_store.revoke(session.login_token)
            session.login_token = ""
        await self._stop_backend_safely(client, context="登录超时")
        await send_at_user(
            session.send,
            session.user_id,
            f"⏰ 云·鸣潮账号【{session.alias}】网页登录链接已过期，已自动关闭浏览器并释放队列。\n"
            f"如需继续请重新发送 {session.cmd_prefix}登录{session.alias}。",
            logger_tag="OK-WW",
        )

    async def confirm_web_login(
        self,
        client: OKWWClient,
        *,
        user_id: str,
        user_pm: int | None,
    ) -> str:
        active = self._active
        if active is None or active.session_type != "web_login":
            return "ℹ️ 当前没有正在进行的 OK-WW 网页登录会话。"
        if active.user_id != str(user_id) and not is_bot_owner(user_pm):
            return "⏳ 当前正在进行其他用户的 OK-WW 网页登录。"
        login_st = await self._probe_strict_login(client)
        if login_st.is_logged_in:
            if active.login_token:
                self.login_store.mark_done(active.login_token)
            return f"✅ 已检测到账号【{active.alias}】完成登录，正在保存绑定并释放队列..."
        detail = login_st.error_message or login_st.message or login_st.stage
        return f"⏳ 尚未确认登录成功（状态：{login_st.state} / {detail}），请在网页登录页完成验证与登录。"

    async def start_task(
        self,
        client: OKWWClient,
        *,
        user_id: str,
        user_pm: int | None,
        selector: str | None,
        default_tasks: list[str],
        send: SendFunc,
        cmd_prefix: str,
        poll_interval: float,
        single_task_name: str | None = None,
        task_timeout: float | None = None,
    ) -> str:
        account, account_tag, display_alias, err = self._resolve_target_account(
            user_id=user_id,
            user_pm=user_pm,
            selector=selector,
            cmd_prefix=cmd_prefix,
        )
        if err:
            return err

        if single_task_name:
            tasks_to_run = [single_task_name]
            session_type = "single"
            desc = f"单任务【{single_task_name}】"
        else:
            tasks_to_run = (account.tasks if (account and account.tasks) else list(default_tasks)) or ["DailyTask"]
            session_type = "task"
            desc = "每日任务"

        timeout_limit = task_timeout if task_timeout is not None else self._max_task_duration

        async def _execute(ctx: CloudTaskContext) -> None:
            task_status = await client.get_task_status()
            if task_status.is_running:
                if is_bot_owner(user_pm):
                    await self._stop_backend_safely(client, context="清理外部任务")
                else:
                    await ctx.report_started("⏳ OK-WW 服务端当前正在执行外部任务，请稍后再试。")
                    return

            await self._close_browser_for_profile_switch(client)
            await self._ensure_tasks_policy_safely(client, tasks_to_run)
            try:
                if single_task_name:
                    ok, msg = await client.run_single_task(
                        single_task_name,
                        account_tag=account_tag,
                        exit_browser_after=True,
                        notify=False,
                    )
                else:
                    ok, msg = await client.run_tasks(
                        tasks_to_run,
                        account_tag=account_tag,
                        exit_browser_after=True,
                        notify=False,
                    )
            except OKWWMaintenanceError as err:
                await ctx.report_started(f"🚧 云·鸣潮服务器维护中，已中止启动：{err.detail}")
                return
            except OKWWClientError as err:
                await ctx.report_started(f"❌ 启动 OK-WW {desc}失败：{err.message}")
                return

            if not ok:
                await ctx.report_started(f"❌ 启动 OK-WW {desc}失败：{msg or '未知错误'}")
                return

            session = OKWWActiveSession(
                session_type=session_type,
                user_id=str(user_id),
                alias=display_alias,
                account_tag=account_tag,
                send=send,
                cmd_prefix=cmd_prefix,
                tasks=tasks_to_run,
                max_duration=task_timeout,
            )
            self._active = session
            ctx.set_abort(self._build_abort_callback(client, session))
            prefix = "▶️ 排队已轮到你！\n" if ctx.was_queued else ""
            await ctx.report_started(
                f"{prefix}🚀 已启动 OK-WW {desc}（账号：{display_alias}，任务：{', '.join(tasks_to_run)}）。\n"
                f"执行完成后将自动 @ 通知你（单次上限 {format_duration(timeout_limit)}，超时自动停止并关闭浏览器）。"
            )
            await self._poll_task_session(
                session,
                client,
                ctx,
                poll_interval=poll_interval,
            )

        entry = CloudTaskEntry(
            game_id=GAME_ID,
            game_label=GAME_LABEL,
            session_type=session_type,
            session_label=desc,
            user_id=str(user_id),
            alias=display_alias,
            account_key=account_tag,
            execute=_execute,
            send=send,
        )
        res = await self.coordinator.enqueue(entry)
        return str(res.reply or "")

    async def enqueue_auto_daily_queue(
        self,
        client: OKWWClient,
        *,
        default_tasks: list[str],
        cmd_prefix: str,
        poll_interval: float,
        send_resolver: QueueSendResolver,
        task_timeout: float | None = None,
    ) -> list[str]:
        queue = self.bindings.list_auto_daily_queue(only_valid_session=True)
        if not queue:
            return ["ℹ️ 当前没有已开启自动每日且登录态有效的 OK-WW 账号。"]

        try:
            await client.check_health()
        except OKWWClientError as exc:
            return [f"❌ OK-WW 自动每日入队失败：无法连接服务端（{exc.message}）"]

        summaries: list[str] = []
        total = len(queue)
        for idx, (user_id, account) in enumerate(queue, start=1):
            send = await send_resolver(user_id, account)
            tasks_to_run = (account.tasks if account.tasks else list(default_tasks)) or ["DailyTask"]

            async def _make_exec(
                _uid: str = user_id,
                _acc: OKWWBoundAccount = account,
                _tasks: list[str] = tasks_to_run,
                _send: SendFunc | None = send,
                _idx: int = idx,
            ) -> Callable[[CloudTaskContext], Awaitable[None]]:
                async def _execute(ctx: CloudTaskContext) -> None:
                    task_status = await client.get_task_status()
                    if task_status.is_running:
                        msg = f"⏳ [自动每日 {_idx}/{total}] OK-WW 账号【{_acc.alias}】执行时服务端正忙，已跳过。"
                        await send_at_user(_send, _uid, msg, logger_tag="OK-WW")
                        await ctx.report_started(None)
                        return

                    await self._close_browser_for_profile_switch(client)
                    await self._ensure_tasks_policy_safely(client, _tasks)
                    try:
                        ok, start_msg = await client.run_tasks(
                            _tasks,
                            account_tag=_acc.account_tag,
                            exit_browser_after=True,
                            notify=False,
                        )
                    except OKWWMaintenanceError as err:
                        await send_at_user(
                            _send,
                            _uid,
                            f"🚧 [自动每日 {_idx}/{total}] 云·鸣潮服务器维护中（{err.detail}），已跳过。",
                            logger_tag="OK-WW",
                        )
                        await ctx.skip_game_auto_daily(err.detail)
                        await ctx.report_started(None)
                        return
                    except OKWWClientError as err:
                        await send_at_user(
                            _send,
                            _uid,
                            f"❌ [自动每日 {_idx}/{total}] OK-WW 账号【{_acc.alias}】启动失败：{err.message}",
                            logger_tag="OK-WW",
                        )
                        await ctx.report_started(None)
                        return

                    if not ok:
                        await send_at_user(
                            _send,
                            _uid,
                            f"❌ [自动每日 {_idx}/{total}] OK-WW 账号【{_acc.alias}】启动失败：{start_msg or '未知错误'}",
                            logger_tag="OK-WW",
                        )
                        await ctx.report_started(None)
                        return

                    session = OKWWActiveSession(
                        session_type="task",
                        user_id=_uid,
                        alias=_acc.alias,
                        account_tag=_acc.account_tag,
                        send=_send,
                        cmd_prefix=cmd_prefix,
                        tasks=_tasks,
                        is_auto_daily=True,
                        max_duration=task_timeout,
                    )
                    self._active = session
                    ctx.set_abort(self._build_abort_callback(client, session))
                    await send_at_user(
                        _send,
                        _uid,
                        f"🌅 [自动每日 {_idx}/{total}] 已开始执行 OK-WW 账号【{_acc.alias}】的每日任务（{', '.join(_tasks)}）...",
                        logger_tag="OK-WW",
                    )
                    await ctx.report_started(None)
                    await self._poll_task_session(
                        session,
                        client,
                        ctx,
                        poll_interval=poll_interval,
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
                account_key=account.account_tag,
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

    def _resolve_target_account(
        self,
        *,
        user_id: str,
        user_pm: int | None,
        selector: str | None,
        cmd_prefix: str,
    ) -> tuple[OKWWBoundAccount | None, str, str, str]:
        owner = is_bot_owner(user_pm)
        if selector and selector.strip():
            account = self.bindings.resolve_account(user_id, selector)
            if account is not None:
                return account, account.account_tag, account.alias, ""
            if owner:
                tag = selector.strip()
                return None, tag, tag, ""
            return (
                None,
                "",
                "",
                f"❌ 未找到你绑定的 OK-WW 账号「{selector.strip()}」，请先发送 {cmd_prefix}用户列表 查看。",
            )

        active = self.bindings.get_active_account(user_id)
        if active is not None:
            return active, active.account_tag, active.alias, ""
        if owner:
            return None, "default", "default", ""
        return (
            None,
            "",
            "",
            f"❌ 你还没有绑定云·鸣潮账号，请先发送 {cmd_prefix}登录 获取安全网页链接完成登录。",
        )

    async def stop_current(
        self,
        client: OKWWClient,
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
                cloud = await client.get_cloud_status(inspect=False)
                if status.is_running or cloud.connected:
                    await self._stop_backend_safely(client, context="停止外部任务")
                    return "⏹️ 已停止 OK-WW 服务端外部任务并关闭无头浏览器（未影响其它游戏任务）。"
            return (
                f"ℹ️ 当前没有正在运行的 {GAME_LABEL} 任务"
                f"（共享队列正由 [{active.game_label}] {active.session_label} 占用，未予停止）。\n"
                f"如需停止 [{active.game_label}]，请使用对应游戏停止指令或全局 cg强停。"
            )

        status = await client.get_task_status()
        cloud = await client.get_cloud_status(inspect=False)
        if not status.is_running and not cloud.connected:
            return "ℹ️ 当前没有正在运行的 OK-WW 任务或无头浏览器。"
        if not owner:
            return "⏳ OK-WW 服务端当前正在执行外部任务，仅 Bot 主人可强制停止。"
        await self._stop_backend_safely(client, context="停止外部任务")
        return "⏹️ 已停止 OK-WW 服务端任务并关闭无头浏览器。"

    async def _poll_task_session(
        self,
        session: OKWWActiveSession,
        client: OKWWClient,
        ctx: CloudTaskContext,
        *,
        poll_interval: float,
    ) -> None:
        max_duration = (
            session.max_duration if session.max_duration is not None else self._max_task_duration
        )
        consecutive_errors = 0
        try:
            while not ctx.is_cancelled:
                try:
                    await asyncio.wait_for(ctx.cancel_event.wait(), timeout=poll_interval)
                    return
                except asyncio.TimeoutError:
                    pass

                if ctx.is_cancelled:
                    return

                if time.monotonic() - session.started_at > max_duration:
                    await self._handle_task_timeout(session, client, max_duration)
                    return

                try:
                    status = await client.get_task_status()
                    consecutive_errors = 0
                except OKWWClientError as exc:
                    consecutive_errors += 1
                    logger.warning(f"[OK-WW] 轮询任务状态失败({consecutive_errors}): {exc.message}")
                    if consecutive_errors >= _MAX_CONSECUTIVE_POLL_ERRORS:
                        await send_at_user(
                            session.send,
                            session.user_id,
                            f"❌ 连续多次无法连接 OK-WW 服务端（{exc.message}），已停止监控并释放队列。",
                            logger_tag="OK-WW",
                        )
                        return
                    continue

                if status.is_running:
                    session.saw_running = True
                    continue

                elapsed = time.monotonic() - session.started_at
                if (not session.saw_running) and (not status.last_result) and elapsed < _START_GRACE_SECONDS:
                    continue

                await self._handle_task_terminal(session, client, ctx, status)
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"[OK-WW] 后台任务轮询异常: {exc}")
            await send_at_user(
                session.send,
                session.user_id,
                f"❌ OK-WW {session.label}（{session.alias}）监控发生异常，已自动释放队列。",
                logger_tag="OK-WW",
            )
        finally:
            if self._active is session:
                self._active = None

    async def _handle_task_timeout(
        self,
        session: OKWWActiveSession,
        client: OKWWClient,
        max_duration: float,
    ) -> None:
        session.stop_reason = "timeout"
        session.terminal_handled = True
        stopped = await self._stop_backend_safely(client, context="任务超时")
        prefix_tag = "[自动每日] " if session.is_auto_daily else ""
        close_note = "并已关闭浏览器" if stopped else "（关闭浏览器指令已尝试）"
        await send_at_user(
            session.send,
            session.user_id,
            f"⏰ {prefix_tag}OK-WW {session.label}（{session.alias}）已超过最长运行时间"
            f"（{format_duration(max_duration)}），已自动停止任务{close_note}并释放队列。",
            logger_tag="OK-WW",
        )

    async def _handle_task_terminal(
        self,
        session: OKWWActiveSession,
        client: OKWWClient,
        ctx: CloudTaskContext,
        status: OKWWTaskStatus,
    ) -> None:
        if session.terminal_handled:
            return
        session.terminal_handled = True
        elapsed_text = format_duration(time.monotonic() - session.started_at)
        prefix_tag = "[自动每日] " if session.is_auto_daily else ""
        task_desc = (
            f"单任务【{session.tasks[0]}】"
            if session.session_type == "single" and session.tasks
            else "每日任务"
        )

        if status.last_result == "maintenance" or status.last_exit_code == EXIT_MAINTENANCE:
            detail = status.last_error or "云·鸣潮服务器维护中"
            await send_at_user(
                session.send,
                session.user_id,
                f"🚧 {prefix_tag}OK-WW {task_desc}因服务器维护中止（账号：{session.alias}，耗时 {elapsed_text}）\n"
                f"📝 维护详情：{detail}",
                logger_tag="OK-WW",
            )
            if session.is_auto_daily:
                await ctx.skip_game_auto_daily(detail)
            return

        if status.last_result == "login_required" or status.last_exit_code == EXIT_LOGIN_REQUIRED:
            self.bindings.set_session_valid(session.user_id, session.account_tag, False)
            await send_at_user(
                session.send,
                session.user_id,
                f"🔑 {prefix_tag}OK-WW 账号【{session.alias}】云·鸣潮登录态已过期，无法执行{task_desc}。\n"
                f"请发送 {session.cmd_prefix}登录{session.alias} 获取安全网页链接重新登录。",
                logger_tag="OK-WW",
            )
            return

        if status.last_result == "error":
            recent_logs: list[str] = []
            with suppress(OKWWClientError):
                recent_logs = (await client.get_logs(10))[-5:]
            reason = status.last_error or (recent_logs[-1] if recent_logs else "未知原因")
            lines = [
                f"❌ {prefix_tag}OK-WW {task_desc}执行失败（账号：{session.alias}，耗时 {elapsed_text}）",
                f"📝 失败原因：{reason}",
            ]
            if recent_logs:
                lines.append("📋 最近日志：\n" + "\n".join(recent_logs))
            await send_at_user(session.send, session.user_id, "\n".join(lines), logger_tag="OK-WW")
            return

        # Success
        self.bindings.touch_login(session.user_id, session.account_tag, session_valid=True)
        await send_at_user(
            session.send,
            session.user_id,
            f"✅ {prefix_tag}OK-WW {task_desc}执行完成！\n"
            f"📌 账号：{session.alias}\n"
            f"🎯 任务：{', '.join(session.tasks)}\n"
            f"⏱️ 耗时：{elapsed_text}",
            logger_tag="OK-WW",
        )
