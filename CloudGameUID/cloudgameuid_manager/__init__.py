from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.subscribe import Subscribe, gs_subscribe
from gsuid_core.sv import SV

from .admin_api import CGMAdminController, register_cgm_admin_page_and_api
from .bindings import CGMBindingStore, CGMBoundAccount
from .client import CGMClientError, CloudGameManagerClient, close_cgm_http_clients
from .pins import CGMUserPinStore
from .schedules import (
    SUPPORTED_GAME_IDS,
    CGMGameScheduleStore,
    CGMSchemaCacheStore,
)
from .session import CGMSessionManager
from .user_web import (
    CGM_CONFIG_STORE,
    CGM_LOGIN_STORE,
    CGM_USER_ROUTE_PREFIX,
    UnifiedLoginWebController,
    UserTaskConfigWebController,
    build_config_link_message,
    register_cgm_user_routes,
    resolve_public_base_url,
)
from ..cloudgameuid_config.cg_config import (
    get_cgm_access_token,
    get_cgm_config_ttl,
    get_cgm_group_login_require_confirm,
    get_cgm_login_qr,
    get_cgm_login_ttl,
    get_cgm_poll_interval,
    get_cgm_public_url,
    get_cgm_request_timeout,
    get_cgm_server_url,
    is_cgm_enabled,
)
from ..utils.resource.RESOURCE_PATH import (
    CGM_BINDINGS_PATH,
    CGM_PINS_PATH,
    CGM_SCHEDULES_PATH,
    CGM_SCHEMA_CACHE_PATH,
    TEMP_PATH,
)
from ..utils.sender import (
    SendFunc,
    build_command_regex,
    is_bot_owner,
    make_session_sender,
    mask_user_id,
    migrate_auto_daily_subscribe,
    resolve_auto_daily_subscribe_sender,
    upsert_auto_daily_subscribe,
)

try:
    from gsuid_core.segment import MessageSegment
except ImportError:  # pragma: no cover
    MessageSegment = None  # type: ignore[assignment]

_BINDING_STORE = CGMBindingStore(CGM_BINDINGS_PATH)
_SCHEDULE_STORE = CGMGameScheduleStore(CGM_SCHEDULES_PATH)
_SCHEMA_CACHE = CGMSchemaCacheStore(CGM_SCHEMA_CACHE_PATH, ttl_seconds=300.0)
_PIN_STORE = CGMUserPinStore(CGM_PINS_PATH)

_AUTO_DAILY_SUB_PREFIX = "[云游戏CGM自动每日]"
_GAME_DAILY_LOCKS: dict[str, asyncio.Lock] = {}


def _build_client() -> CloudGameManagerClient:
    return CloudGameManagerClient(
        base_url=get_cgm_server_url(),
        access_token=get_cgm_access_token(),
        timeout=get_cgm_request_timeout(),
    )


def _auto_daily_sub_name(game_id: str, account_tag: str) -> str:
    return f"{_AUTO_DAILY_SUB_PREFIX}[{game_id}]{account_tag}"


def _job_id_for_game(game_id: str) -> str:
    return f"cloudgameuid_cgm_daily_{game_id.strip().lower()}"


async def _register_auto_daily_subscribe(ev: Event, game_id: str, account: CGMBoundAccount) -> str:
    gid = game_id.strip().lower()
    sub_name = _auto_daily_sub_name(gid, account.account_tag)
    return await upsert_auto_daily_subscribe(
        ev,
        sub_name=sub_name,
        uid=account.account_tag,
        extra_message=f"{gid}:{account.alias}",
        gs_subscribe=gs_subscribe,
        subscribe_model=Subscribe,
        logger_tag=f"CloudGameManager/{gid}",
    )


async def _migrate_auto_daily_subscribe(
    game_id: str,
    _user_id: str,
    old_tag: str,
    account: CGMBoundAccount,
) -> bool:
    gid = game_id.strip().lower()
    return await migrate_auto_daily_subscribe(
        old_sub_name=_auto_daily_sub_name(gid, old_tag),
        old_uid=old_tag,
        new_sub_name=_auto_daily_sub_name(gid, account.account_tag),
        new_uid=account.account_tag,
        extra_message=f"{gid}:{account.alias}",
        gs_subscribe=gs_subscribe,
        subscribe_model=Subscribe,
        logger_tag=f"CloudGameManager/{gid}",
    )


async def _remove_auto_daily_subscribe(ev: Event | None, game_id: str, account: CGMBoundAccount, user_id: str = "") -> None:
    sub_name = _auto_daily_sub_name(game_id, account.account_tag)
    with suppress(Exception):
        if ev is not None:
            await gs_subscribe.delete_subscribe("single", sub_name, ev, uid=account.account_tag)
        elif user_id:
            await Subscribe.delete_row(user_id=str(user_id), task_name=sub_name, uid=account.account_tag)


async def _resolve_auto_daily_sender(game_id: str, user_id: str, account: CGMBoundAccount) -> SendFunc | None:
    gid = game_id.strip().lower()
    sub_name = _auto_daily_sub_name(gid, account.account_tag)
    return await resolve_auto_daily_subscribe_sender(
        sub_name=sub_name,
        uid=account.account_tag,
        user_id=user_id,
        game_task_prefix=f"{_AUTO_DAILY_SUB_PREFIX}[{gid}]",
        gs_subscribe=gs_subscribe,
        subscribe_model=Subscribe,
        logger_tag=f"CloudGameManager/{gid}",
        account_alias=account.alias,
    )


_SESSION_MANAGER = CGMSessionManager(
    bindings=_BINDING_STORE,
    schedules=_SCHEDULE_STORE,
    login_store=CGM_LOGIN_STORE,
    schema_cache=_SCHEMA_CACHE,
    on_account_tag_rotated=_migrate_auto_daily_subscribe,
)


async def run_scheduled_auto_daily_for_game(game_id: str) -> list[str]:
    gid = game_id.strip().lower()
    if not is_cgm_enabled():
        return [f"ℹ️ 未配置 CloudGameManager，跳过 {gid} 自动每日。"]
    sched = _SCHEDULE_STORE.get(gid)
    lock = _GAME_DAILY_LOCKS.setdefault(gid, asyncio.Lock())
    if lock.locked():
        return [f"⚠️ [{sched.display_name}] 上一次自动每日入队尚未完成，跳过本次重入。"]
    async with lock:
        try:
            client = _build_client()
        except CGMClientError as exc:
            logger.warning(f"[CloudGameManager] 跳过 {gid} 定时自动每日: {exc.message}")
            return [f"❌ {exc.message}"]
        summaries = await _SESSION_MANAGER.enqueue_auto_daily_game(
            client,
            game_id=gid,
            cmd_prefix=sched.trigger,
            poll_interval=get_cgm_poll_interval(),
            send_resolver=_resolve_auto_daily_sender,
        )
        logger.info(f"[CloudGameManager] [{gid}] 定时自动每日入队结果: {' | '.join(summaries)}")
        return summaries


async def run_scheduled_auto_daily_all() -> list[str]:
    lines: list[str] = []
    for sched in _SCHEDULE_STORE.list_all():
        if not sched.auto_daily_enabled:
            continue
        summaries = await run_scheduled_auto_daily_for_game(sched.game_id)
        lines.append(f"【{sched.display_name}】")
        lines.extend(f"  {item}" for item in summaries)
    return lines or ["ℹ️ 当前没有启用自动每日调度的游戏。"]


def sync_game_schedule(game_id: str) -> None:
    """Create, hot-reschedule, or remove the APScheduler cron job for a game."""
    gid = game_id.strip().lower()
    sched = _SCHEDULE_STORE.get(gid)
    job_id = _job_id_for_game(gid)

    async def _job_runner(_gid: str = gid) -> None:
        if not _SCHEDULE_STORE.get(_gid).auto_daily_enabled:
            return
        try:
            await run_scheduled_auto_daily_for_game(_gid)
        except Exception as exc:
            logger.exception(f"[CloudGameManager] [{_gid}] 定时自动每日执行异常: {exc}")

    add_job = getattr(scheduler, "add_job", None)
    remove_job = getattr(scheduler, "remove_job", None)
    if not sched.auto_daily_enabled:
        if callable(remove_job):
            with suppress(Exception):
                remove_job(job_id)
        return

    if callable(add_job):
        with suppress(Exception):
            add_job(
                _job_runner,
                "cron",
                hour=sched.auto_daily_hour,
                minute=sched.auto_daily_minute,
                id=job_id,
                name=f"cloudgameuid_cgm_daily_{gid}_job",
                replace_existing=True,
                misfire_grace_time=300,
            )
            logger.info(
                f"[CloudGameManager] 已同步 [{sched.display_name}] 每日定时计划："
                f"每天 {sched.auto_daily_time}（超时 {sched.task_timeout_minutes} 分钟）"
            )


def sync_all_game_schedules() -> None:
    for sched in _SCHEDULE_STORE.list_all():
        sync_game_schedule(sched.game_id)


# ── Web Controllers & Route Registration ──

_LOGIN_CONTROLLER = UnifiedLoginWebController(CGM_LOGIN_STORE, pin_store=_PIN_STORE, bindings=_BINDING_STORE)
_CONFIG_CONTROLLER = UserTaskConfigWebController(
    store=CGM_CONFIG_STORE,
    bindings=_BINDING_STORE,
    schedules=_SCHEDULE_STORE,
    schema_cache=_SCHEMA_CACHE,
    client_factory=_build_client,
    pin_store=_PIN_STORE,
)
_ADMIN_CONTROLLER = CGMAdminController(
    schedules=_SCHEDULE_STORE,
    bindings=_BINDING_STORE,
    client_factory=_build_client,
    on_schedule_changed=sync_game_schedule,
    login_store=CGM_LOGIN_STORE,
    config_store=CGM_CONFIG_STORE,
)

register_cgm_user_routes(
    login_controller=_LOGIN_CONTROLLER,
    config_controller=_CONFIG_CONTROLLER,
)
register_cgm_admin_page_and_api(_ADMIN_CONTROLLER)
sync_all_game_schedules()


# ── Per-Game Command Parser & Handlers ──

_GAME_USER_SUBCOMMANDS: dict[str, str] = {
    "": "help",
    "帮助": "help",
    "help": "help",
    "重新登录": "relogin",
    "重登": "relogin",
    "网页登录": "relogin",
    "relogin": "relogin",
    "登录": "login",
    "绑定": "login",
    "login": "login",
    "bind": "login",
    "任务配置": "task_config_web",
    "每日配置": "task_config_web",
    "配置网页": "task_config_web",
    "配置": "task_config_web",
    "config": "task_config_web",
    "用户列表": "users",
    "已登录": "users",
    "账号列表": "users",
    "账号": "users",
    "users": "users",
    "切换用户": "switch",
    "切换账号": "switch",
    "切换": "switch",
    "switch": "switch",
    "删除账号": "unbind",
    "解绑": "unbind",
    "unbind": "unbind",
    "开启自动每日": "auto_daily_on",
    "打开自动每日": "auto_daily_on",
    "关闭自动每日": "auto_daily_off",
    "取消自动每日": "auto_daily_off",
    "开启钱包时长": "paid_time_on",
    "开启付费时长": "paid_time_on",
    "钱包时长": "paid_time_on",
    "付费时长": "paid_time_on",
    "优先钱包": "paid_time_on",
    "优先付费": "paid_time_on",
    "关闭钱包时长": "paid_time_off",
    "关闭付费时长": "paid_time_off",
    "免费时长": "paid_time_off",
    "优先免费": "paid_time_off",
    "自动每日列表": "auto_daily_list",
    "自动每日队列": "auto_daily_list",
    "自动每日": "auto_daily_list",
    "运行": "run",
    "日常": "run",
    "执行": "run",
    "run": "run",
    "单任务": "single",
    "single": "single",
    "状态": "status",
    "status": "status",
    "停止": "stop",
    "强停": "stop",
    "中断": "stop",
    "stop": "stop",
    "取消排队": "cancel_queue",
    "取消": "cancel_queue",
    "截图": "screenshot",
    "screenshot": "screenshot",
    "重置密码": "reset_pin",
    "重设密码": "reset_pin",
    "忘记密码": "reset_pin",
    "resetpin": "reset_pin",
}

_GAME_ADMIN_SUBCOMMANDS: dict[str, str] = {
    "立即自动每日": "auto_daily_now",
    "执行自动每日": "auto_daily_now",
    "日志": "logs",
    "logs": "logs",
}

_ALL_GAME_SUBCOMMANDS: dict[str, str] = {
    **_GAME_USER_SUBCOMMANDS,
    **_GAME_ADMIN_SUBCOMMANDS,
}


def parse_game_command(raw_text: str, trigger: str) -> tuple[bool, str, str]:
    text = raw_text.strip()
    trig = trigger.strip()
    if not text or not trig:
        return False, "", ""
    if not text.lower().startswith(trig.lower()):
        return False, "", ""

    remainder = text[len(trig) :]
    if trig.isascii() and remainder and remainder[0].isascii() and remainder[0].isalnum():
        return False, "", ""

    body = remainder.strip()
    if not body:
        return True, "help", ""

    parts = body.split(maxsplit=1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    action = _ALL_GAME_SUBCOMMANDS.get(first.lower()) or _ALL_GAME_SUBCOMMANDS.get(first)
    if action is not None:
        return True, action, rest

    for alias in sorted(_ALL_GAME_SUBCOMMANDS, key=len, reverse=True):
        if not alias:
            continue
        if body.lower().startswith(alias.lower()):
            tail = body[len(alias) :]
            if alias.isascii() and tail and tail[0].isascii() and tail[0].isalnum():
                continue
            return True, _ALL_GAME_SUBCOMMANDS[alias], tail.strip()
    return False, "", ""


def _extract_raw_text(ev: Event) -> str:
    regex_dict = getattr(ev, "regex_dict", None)
    if isinstance(regex_dict, dict):
        raw = str(regex_dict.get("raw") or "")
        if raw:
            return raw
    return str(getattr(ev, "raw_text", "") or getattr(ev, "text", "") or "")


def _is_group_event(ev: Event) -> bool:
    user_type = str(getattr(ev, "user_type", "") or "").lower()
    group_id = getattr(ev, "group_id", None)
    return user_type == "group" or bool(group_id)


def _format_game_help(game_id: str) -> str:
    sched = _SCHEDULE_STORE.get(game_id)
    cmd = sched.trigger
    daily_text = (
        f"每天 {sched.auto_daily_time}"
        if sched.auto_daily_enabled
        else f"已关闭（默认 {sched.auto_daily_time}）"
    )
    return "\n".join(
        [
            f"🎮 [{sched.display_name}] CloudGameManager 统一云游戏助手（触发词：{cmd}）",
            f"• {cmd}登录[别名] / {cmd}重新登录[别名]：获取一次性安全网页登录链接（支持群聊与私聊）",
            f"• {cmd}任务配置 / {cmd}配置：获取个人专属每日任务网页配置链接（独立配置你的任务与选项）",
            f"• {cmd}用户列表[全部] / {cmd}切换<序号/别名> / {cmd}解绑<序号/别名>：管理已绑定账号",
            f"• {cmd}运行[序号/别名] / {cmd}单任务<任务名>[ 别名]：按个人配置提交至全局共享队列执行",
            f"• {cmd}开启自动每日[别名] / {cmd}关闭自动每日[别名] / {cmd}自动每日列表：自动每日（{daily_text}，超时 {sched.task_timeout_minutes} 分钟）",
            f"• {cmd}钱包时长[别名] / {cmd}免费时长[别名]：切换优先使用钱包/付费时长或免费时长",
            f"• {cmd}状态 / {cmd}停止 / {cmd}取消排队 / {cmd}截图：查看队列、停止或查看实时画面",
            f"• {cmd}重置密码 / cg重置密码：无需验证直接重置你的 4 位网页安全密码",
            f"• [仅主人] {cmd}立即自动每日 / {cmd}日志[条数]：手动触发自动每日或查看日志",
        ]
    )


async def issue_user_config_link(bot: Bot, ev: Event, game_id: str = "") -> None:
    user_id = str(ev.user_id)
    is_group = _is_group_event(ev)
    public_url = resolve_public_base_url(get_cgm_public_url())
    if not public_url:
        await bot.send(
            "❌ 未配置对外 HTTPS 反代地址（CGMPublicUrl），无法生成个人任务配置网页链接。\n"
            "请管理员在插件配置或「云游戏管理控制台」中填写 HTTPS 地址。"
        )
        return

    user_games = _BINDING_STORE.list_user_games(user_id)
    if not user_games:
        await bot.send("📭 你还没有绑定任何云游戏账号，请先发送登录指令（如 okww登录 / cg登录 okww）完成绑定。")
        return

    target_gid = game_id.strip().lower()
    if target_gid and target_gid not in user_games:
        sched = _SCHEDULE_STORE.get(target_gid)
        await bot.send(f"📭 你还没有绑定 [{sched.display_name}] 账号，请先发送 {sched.trigger}登录 完成绑定。")
        return
    if not target_gid:
        target_gid = next(iter(user_games.keys()))

    ttl = get_cgm_config_ttl()
    sess = CGM_CONFIG_STORE.create(
        user_id=user_id,
        initial_game_id=target_gid,
        ttl_seconds=ttl,
        source_is_group=is_group,
    )
    config_url = f"{public_url}{CGM_USER_ROUTE_PREFIX}/config/{sess.token}"
    sched = _SCHEDULE_STORE.get(target_gid)
    msg = build_config_link_message(
        user_id=user_id,
        game_label=sched.display_name,
        config_url=config_url,
        ttl_seconds=ttl,
        is_group=is_group,
    )
    await bot.send(msg)


def reset_user_pin(user_id: str, cmd_hint: str = "cg") -> str:
    """Verification-free reset of a user's 4-digit web PIN and revocation of active web links."""
    uid = str(user_id)
    existed = _PIN_STORE.reset_pin(uid)
    revoked_login = CGM_LOGIN_STORE.revoke_for_user(uid)
    revoked_config = CGM_CONFIG_STORE.revoke_for_user(uid)
    revoked_total = revoked_login + revoked_config
    extra = f"（已自动作废 {revoked_total} 条进行中的旧网页链接）" if revoked_total else ""
    if existed:
        return (
            f"✅ 已重置你的 4 位网页安全密码{extra}。\n"
            f"请重新发送登录或任务配置指令（如 {cmd_hint}登录 / {cmd_hint}配置）打开新链接并设置新的 4 位数字密码。"
        )
    return (
        f"ℹ️ 你当前尚未设置 4 位网页安全密码{extra}。\n"
        f"发送登录或任务配置指令（如 {cmd_hint}登录 / {cmd_hint}配置）打开链接时即可直接设置新的 4 位数字密码。"
    )


def _pick_non_negative_int(*values: Any) -> int | None:
    for val in values:
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, int):
            if val >= 0:
                return val
            continue
        if isinstance(val, float):
            if val >= 0:
                return int(round(val))
            continue
        s = str(val).strip()
        if s.isdigit():
            return int(s)
    return None


def _format_duration_zh(seconds: int | float | None) -> str:
    if seconds is None:
        return ""
    sec = max(0, int(round(float(seconds))))
    if sec < 60:
        return f"{sec}秒"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}分{rem}秒" if rem else f"{mins}分钟"
    hours, mins = divmod(mins, 60)
    return f"{hours}小时{mins}分" if mins else f"{hours}小时"


def _format_cloud_queue_notice(
    game_label: str,
    cmd_trigger: str,
    cloud_status: dict[str, Any] | None,
    *,
    game_id: str = "",
) -> str:
    if not isinstance(cloud_status, dict) or not cloud_status:
        return ""
    gid = game_id.strip().lower()
    state = str(cloud_status.get("state") or "").strip().lower()
    qstatus = cloud_status.get("queue_status") if isinstance(cloud_status.get("queue_status"), dict) else {}
    raw_qinfo = cloud_status.get("queue_info") if isinstance(cloud_status.get("queue_info"), dict) else {}
    legacy_q = cloud_status.get("queue") if isinstance(cloud_status.get("queue"), dict) else {}
    nested_qinfo = raw_qinfo.get("queue_info") if isinstance(raw_qinfo.get("queue_info"), dict) else {}

    is_queuing = (
        bool(cloud_status.get("queuing"))
        or bool(qstatus.get("queuing"))
        or state in {"queuing", "in_queue", "queued", "queueing"}
    )
    if not is_queuing:
        if state == "connecting":
            return f"⏳ [{game_label}] 正在连接云游戏画面，请稍后再试。"
        return ""

    queue_type = str(
        qstatus.get("queue_type")
        or nested_qinfo.get("queue_type")
        or raw_qinfo.get("queue_type")
        or ""
    ).strip()
    preformatted = str(cloud_status.get("queue_message") or "").strip()
    if preformatted:
        if gid == "zzz" and queue_type != "coin" and "钱包时长" not in preformatted:
            preformatted += f"\n💡 如需加速排队，可发送 {cmd_trigger}钱包时长 切换钱包优先队列（下次生效）"
        return preformatted

    qlabel = str(
        qstatus.get("queue_type_label")
        or ("钱包优先队列" if queue_type == "coin" else ("免费队列" if gid == "zzz" else ""))
    ).strip()
    node_name = str(
        qstatus.get("node_name")
        or nested_qinfo.get("node_name")
        or raw_qinfo.get("node_name")
        or ""
    ).strip()
    meta_parts = [p for p in [qlabel, f"节点 {node_name}" if node_name else ""] if p]
    meta_suffix = f"（{' · '.join(meta_parts)}）" if meta_parts else ""
    lines = [f"⏳ [{game_label}] 正在云端排队中{meta_suffix}，暂未进入游戏画面"]

    position = _pick_non_negative_int(
        qstatus.get("position"),
        nested_qinfo.get("queue_rank"),
        nested_qinfo.get("queue_pos"),
        nested_qinfo.get("rank"),
        nested_qinfo.get("position"),
        raw_qinfo.get("queue_rank"),
        raw_qinfo.get("queue_pos"),
        raw_qinfo.get("rank"),
        raw_qinfo.get("position"),
        legacy_q.get("position"),
        legacy_q.get("rank"),
    )
    total = _pick_non_negative_int(
        qstatus.get("total"),
        nested_qinfo.get("queue_length"),
        nested_qinfo.get("queue_len"),
        nested_qinfo.get("total"),
        raw_qinfo.get("queue_length"),
        raw_qinfo.get("queue_len"),
        raw_qinfo.get("total"),
        legacy_q.get("total"),
    )
    branch_len = _pick_non_negative_int(
        qstatus.get("branch_queue_len"),
        nested_qinfo.get("branch_queue_len"),
        raw_qinfo.get("branch_queue_len"),
    )
    if (total is None or total <= 0) and branch_len is not None and branch_len > 0:
        total = branch_len

    pos_parts: list[str] = []
    if position is not None and total is not None and total > 0:
        pos_parts.append(f"当前排位：第 {position} 位 / 共 {total} 人")
    elif position is not None:
        pos_parts.append(f"当前排位：第 {position} 位")
    elif total is not None and total > 0:
        pos_parts.append(f"当前队列人数：{total} 人")
    if branch_len is not None and branch_len > 0 and branch_len != total:
        pos_parts.append(f"总队列：{branch_len} 人")
    if pos_parts:
        lines.append(" | ".join(pos_parts))

    time_parts: list[str] = []
    wait_min = _pick_non_negative_int(
        qstatus.get("wait_minutes"),
        nested_qinfo.get("waiting_time_min"),
        raw_qinfo.get("waiting_time_min"),
    )
    wait_sec = _pick_non_negative_int(
        qstatus.get("wait_seconds"),
        nested_qinfo.get("wait_time"),
        nested_qinfo.get("estimated_wait_time"),
        raw_qinfo.get("wait_time"),
        legacy_q.get("wait_seconds"),
    )
    wait_text = str(legacy_q.get("wait_text") or "").strip()
    if wait_min is not None:
        time_parts.append("预计等待：约 <1 分钟" if wait_min <= 0 else f"预计等待：约 {wait_min} 分钟")
    elif wait_sec is not None and wait_sec > 0:
        time_parts.append(f"预计等待：约 {_format_duration_zh(wait_sec)}")
    elif wait_text:
        time_parts.append(f"预计等待：{wait_text}")

    elapsed = _pick_non_negative_int(qstatus.get("elapsed_seconds"))
    if elapsed is not None:
        time_parts.append(f"已等待：{_format_duration_zh(elapsed)}")
    max_q = _pick_non_negative_int(qstatus.get("max_queue_time"))
    if max_q is not None and max_q > 0:
        time_parts.append(f"超时上限：{_format_duration_zh(max_q)}")
    if time_parts:
        lines.append(" | ".join(time_parts))

    if gid == "zzz" and queue_type != "coin":
        lines.append(f"💡 如需加速排队，可发送 {cmd_trigger}钱包时长 切换钱包优先队列（下次生效）")
    return "\n".join(lines)


def _find_local_queue_wait_notice(
    snap: dict[str, Any] | None,
    *,
    game_id: str,
    game_label: str,
    user_id: str,
    is_owner: bool,
) -> str:
    if not isinstance(snap, dict):
        return ""
    gid = game_id.strip().lower()
    cur = snap.get("current")
    if isinstance(cur, dict) and str(cur.get("game_id") or "").lower() == gid:
        req = cur.get("requester") if isinstance(cur.get("requester"), dict) else {}
        req_uid = str(req.get("user_id") or "")
        cur_status = str(cur.get("status") or "").strip().lower()
        if cur_status == "preparing" and (is_owner or req_uid == user_id):
            return f"⏳ [{game_label}] 任务正在准备启动环境，暂未进入云游戏画面，请稍后再试。"

    waiting = snap.get("waiting")
    if isinstance(waiting, list):
        for idx, item in enumerate(waiting, start=1):
            if not isinstance(item, dict):
                continue
            if str(item.get("game_id") or "").lower() != gid:
                continue
            req = item.get("requester") if isinstance(item.get("requester"), dict) else {}
            req_uid = str(req.get("user_id") or "")
            if not is_owner and req_uid != user_id:
                continue
            qid = str(item.get("queue_id") or item.get("id") or "").strip()
            qid_part = f"，队列号 #{qid}" if qid else ""
            return f"⏳ [{game_label}] 任务正在本地队列等待中（第 {idx} 位{qid_part}），轮到执行后即可查看画面。"
    return ""


async def handle_game_command(bot: Bot, ev: Event, game_id: str, action: str, rest: str) -> None:
    gid = game_id.strip().lower()
    sched = _SCHEDULE_STORE.get(gid)
    cmd = sched.trigger
    user_id = str(ev.user_id)
    user_pm = getattr(ev, "user_pm", 6)
    is_group = _is_group_event(ev)

    if action == "help":
        await bot.send(_format_game_help(gid))
        return

    if action == "reset_pin":
        await bot.send(reset_user_pin(user_id, cmd_hint=cmd))
        return

    if action == "task_config_web":
        await issue_user_config_link(bot, ev, gid)
        return

    if action == "users":
        show_all = rest.strip().lower() in {"全部", "all"}
        if show_all:
            if not is_bot_owner(user_pm):
                await bot.send("❌ 仅 Bot 主人可查看全部用户列表。")
                return
            all_b = _BINDING_STORE.all_bindings_for_game(gid)
            lines = [f"👥 [{sched.display_name}] 已绑定用户列表（全部）："]
            if not all_b:
                lines.append("（暂无绑定记录）")
            for qq, (accs, active_alias) in all_b.items():
                for acc in accs:
                    tag = " [当前]" if acc.alias == active_alias else ""
                    st = "有效" if acc.session_valid else "需重登"
                    daily = " | 自动每日开" if acc.auto_daily else ""
                    lines.append(f"• QQ {qq} | {acc.alias}{tag} ({acc.account_tag}) - {st}{daily}")
            await bot.send("\n".join(lines))
            return

        accounts, active_alias = _BINDING_STORE.list_accounts(gid, user_id)
        if not accounts:
            await bot.send(f"📭 你还没有绑定 [{sched.display_name}] 账号，请先发送 {cmd}登录。")
            return
        lines = [f"👥 你已绑定的 [{sched.display_name}] 账号列表："]
        for idx, acc in enumerate(accounts, start=1):
            star = " ⭐[当前]" if acc.alias == active_alias else ""
            st = "✅有效" if acc.session_valid else "⚠️需重登"
            daily = " | ⏰自动每日" if acc.auto_daily else ""
            paid_tag = " | 💳钱包优先" if acc.extra_options.get("use_paid_time") else ""
            tasks = _SESSION_MANAGER.format_tasks_label(gid, acc.tasks) if acc.tasks else "默认"
            custom = f" | 专属项:{len(acc.task_configs)}" if acc.task_configs else ""
            lines.append(f"{idx}. {acc.alias}{star} | {st}{daily}{paid_tag} | 任务:{tasks}{custom}")
        lines.append(f"💡 发送 {cmd}任务配置 打开网页自定义每日任务与参数，或 {cmd}运行 立即执行。")
        await bot.send("\n".join(lines))
        return

    if action == "switch":
        if not rest:
            await bot.send(f"用法：{cmd}切换<序号/别名>")
            return
        switched = _BINDING_STORE.switch_account(gid, user_id, rest)
        if switched is None:
            await bot.send(f"❌ 未找到已绑定账号「{rest}」。")
            return
        await bot.send(f"✅ 已切换当前 [{sched.display_name}] 账号为【{switched.alias}】。")
        return

    if action == "unbind":
        if not rest:
            await bot.send(f"用法：{cmd}解绑<序号/别名>")
            return
        removed = _BINDING_STORE.unbind_account(gid, user_id, rest)
        if removed is None:
            await bot.send(f"❌ 未找到已绑定账号「{rest}」。")
            return
        await _remove_auto_daily_subscribe(ev, gid, removed, user_id=user_id)
        await bot.send(f"✅ 已解绑 [{sched.display_name}] 账号【{removed.alias}】。")
        return

    if action == "auto_daily_on":
        acc, status_code = _BINDING_STORE.set_auto_daily(gid, user_id, rest or None, enabled=True)
        if acc is None or status_code == "not_found":
            await bot.send(f"❌ 未找到已绑定账号，请先发送 {cmd}登录。")
            return
        if status_code == "session_invalid":
            await bot.send(f"⚠️ 账号【{acc.alias}】登录态已失效，请先发送 {cmd}重新登录 {acc.alias}。")
            return
        push_target = await _register_auto_daily_subscribe(ev, gid, acc)
        await bot.send(
            f"✅ 已开启 [{sched.display_name}] 账号【{acc.alias}】的自动每日"
            f"（每天 {sched.auto_daily_time} 入队执行，推送位置：{push_target}）。"
        )
        return

    if action == "auto_daily_off":
        acc, status_code = _BINDING_STORE.set_auto_daily(gid, user_id, rest or None, enabled=False)
        if acc is None or status_code == "not_found":
            await bot.send("❌ 未找到已绑定账号。")
            return
        await _remove_auto_daily_subscribe(ev, gid, acc, user_id=user_id)
        await bot.send(f"✅ 已关闭 [{sched.display_name}] 账号【{acc.alias}】的自动每日。")
        return

    if action in ("paid_time_on", "paid_time_off"):
        use_paid = action == "paid_time_on"
        acc = _BINDING_STORE.set_use_paid_time(gid, user_id, rest or None, enabled=use_paid)
        if acc is None:
            await bot.send(f"❌ 未找到已绑定账号，请先发送 {cmd}登录。")
            return
        if use_paid:
            await bot.send(
                f"💳 已将 [{sched.display_name}] 账号【{acc.alias}】切换为：**优先使用钱包/付费时长**。\n"
                f"下次运行将优先走付费快捷通道（若钱包无可用付费时长则自动回退免费时长）；"
                f"如需切回免费时长，请发送 `{cmd}免费时长`。"
            )
        else:
            await bot.send(
                f"🆓 已将 [{sched.display_name}] 账号【{acc.alias}】切换回：**优先使用免费时长**。\n"
                f"如需切回钱包时长，请发送 `{cmd}钱包时长`。"
            )
        return

    if action == "auto_daily_list":
        queue = _BINDING_STORE.list_auto_daily_queue(gid, only_valid_session=False)
        if not queue:
            await bot.send(f"📭 当前 [{sched.display_name}] 自动每日队列为空（计划时间：每天 {sched.auto_daily_time}）。")
            return
        owner = is_bot_owner(user_pm)
        lines = [f"⏰ [{sched.display_name}] 自动每日队列（每天 {sched.auto_daily_time}，超时 {sched.task_timeout_minutes} 分）："]
        for idx, (qq, acc) in enumerate(queue, start=1):
            shown = qq if (owner or qq == user_id) else mask_user_id(qq)
            st = "✅有效" if acc.session_valid else "⚠️失效(跳过)"
            lines.append(f"{idx}. QQ {shown} | {acc.alias} | {st}")
        await bot.send("\n".join(lines))
        return

    # Actions requiring CloudGameManager connection
    try:
        client = _build_client()
    except CGMClientError as exc:
        await bot.send(f"❌ {exc.message}")
        return

    if action in ("login", "relogin"):
        sender = make_session_sender(bot, ev, logger_tag=sched.display_name)
        reply = await _SESSION_MANAGER.start_web_login(
            client,
            game_id=gid,
            user_id=user_id,
            requested_alias=rest or None,
            send=sender,
            cmd_prefix=cmd,
            public_base_url=resolve_public_base_url(get_cgm_public_url()),
            login_ttl=get_cgm_login_ttl(),
            is_group=is_group,
            require_chat_confirm=get_cgm_group_login_require_confirm(),
            use_qr=get_cgm_login_qr(),
            bot_id=str(getattr(ev, "bot_id", "") or ""),
            temp_dir=TEMP_PATH,
            poll_interval=min(3.0, get_cgm_poll_interval()),
            force_relogin=(action == "relogin"),
        )
        if reply is not None:
            await bot.send(reply)
        return

    if action == "run":
        sender = make_session_sender(bot, ev, logger_tag=sched.display_name)
        reply = await _SESSION_MANAGER.start_task(
            client,
            game_id=gid,
            user_id=user_id,
            selector=rest or None,
            send=sender,
            cmd_prefix=cmd,
            poll_interval=get_cgm_poll_interval(),
        )
        await bot.send(reply)
        return

    if action == "single":
        parts = rest.strip().split(maxsplit=1)
        if not parts or not parts[0]:
            await bot.send(f"用法：{cmd}单任务 <任务ID或中文名> [账号别名]")
            return
        task_name = parts[0]
        selector = parts[1].strip() if len(parts) > 1 else None
        sender = make_session_sender(bot, ev, logger_tag=sched.display_name)
        reply = await _SESSION_MANAGER.start_task(
            client,
            game_id=gid,
            user_id=user_id,
            selector=selector,
            send=sender,
            cmd_prefix=cmd,
            poll_interval=get_cgm_poll_interval(),
            single_task_name=task_name,
        )
        await bot.send(reply)
        return

    if action == "status":
        text = await _SESSION_MANAGER.format_queue_text(
            client,
            cmd_prefix=cmd,
            viewer_user_id=user_id,
            is_owner=is_bot_owner(user_pm),
        )
        await bot.send(text)
        return

    if action == "stop":
        msg = await _SESSION_MANAGER.stop_current(
            client,
            user_id=user_id,
            user_pm=user_pm,
            game_id=gid,
        )
        await bot.send(msg)
        return

    if action == "cancel_queue":
        msg = await _SESSION_MANAGER.cancel_queued(
            client,
            user_id=user_id,
            user_pm=user_pm,
            selector=rest or None,
            game_id=gid,
        )
        await bot.send(msg)
        return

    if action == "screenshot":
        owner = is_bot_owner(user_pm)
        snap: dict[str, Any] | None = None
        if not owner:
            # Allow if caller owns the active queue task for this game;
            # if caller's task is waiting in local queue, show their local queue position.
            try:
                snap = await client.get_queue_snapshot(history_limit=0)
                cur = snap.get("current") if isinstance(snap, dict) else None
                req = cur.get("requester") if isinstance(cur, dict) and isinstance(cur.get("requester"), dict) else {}
                owns_cur = (
                    isinstance(cur, dict)
                    and str(cur.get("game_id") or "").lower() == gid
                    and str(req.get("user_id") or "") == user_id
                )
                if not owns_cur:
                    local_wait = _find_local_queue_wait_notice(
                        snap,
                        game_id=gid,
                        game_label=sched.display_name,
                        user_id=user_id,
                        is_owner=False,
                    )
                    if local_wait:
                        await bot.send(local_wait)
                        return
                    await bot.send("⏳ 仅 Bot 主人或当前正在执行该游戏任务的用户可查看截图。")
                    return
            except CGMClientError as exc:
                await bot.send(f"❌ 校验权限失败：{exc.message}")
                return

        async def _build_unavailable_notice() -> str:
            cloud_status = await client.get_game_cloud_status(gid)
            cloud_notice = _format_cloud_queue_notice(
                sched.display_name,
                cmd,
                cloud_status,
                game_id=gid,
            )
            if cloud_notice:
                return cloud_notice
            local_snap = snap
            if local_snap is None:
                try:
                    local_snap = await client.get_queue_snapshot(history_limit=0)
                except CGMClientError:
                    local_snap = None
            return _find_local_queue_wait_notice(
                local_snap,
                game_id=gid,
                game_label=sched.display_name,
                user_id=user_id,
                is_owner=owner,
            )

        try:
            img_bytes, _ = await client.get_game_screenshot(gid)
            if not img_bytes:
                notice = await _build_unavailable_notice()
                await bot.send(notice or "ℹ️ 当前没有可用画面截图。")
                return
            await bot.send(img_bytes)
        except CGMClientError as exc:
            if exc.status_code == 503:
                notice = await _build_unavailable_notice()
                if notice:
                    await bot.send(notice)
                    return
            await bot.send(f"❌ 获取截图失败：{exc.message}")
        return

    if action == "auto_daily_now":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可手动触发自动每日。")
            return
        summaries = await run_scheduled_auto_daily_for_game(gid)
        await bot.send("\n".join([f"🌅 [{sched.display_name}] 自动每日入队结果：", *summaries]))
        return

    if action == "logs":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可查看后端日志。")
            return
        limit = 30
        if rest.strip().isdigit():
            limit = max(5, min(100, int(rest.strip())))
        try:
            entries = await client.get_game_logs(gid, limit=limit)
            if not entries:
                await bot.send("📭 暂无日志输出。")
                return
            lines = [f"📜 [{sched.display_name}] 最近 {len(entries)} 条日志："]
            for entry in entries[-limit:]:
                if isinstance(entry, dict):
                    lines.append(f"[{entry.get('level', 'INFO')}] {entry.get('message', '')}")
                else:
                    lines.append(str(entry))
            await bot.send("\n".join(lines))
        except CGMClientError as exc:
            await bot.send(f"❌ 获取日志失败：{exc.message}")
        return


# ── Unified `cg` Command Integration Helpers ──


async def handle_cg_unified_action(bot: Bot, ev: Event, action: str, rest: str, cmd: str) -> bool:
    """Handle CloudGameManager-backed unified `cg` commands; returns True if handled."""
    user_id = str(ev.user_id)
    user_pm = getattr(ev, "user_pm", 6)

    if action == "reset_pin":
        await bot.send(reset_user_pin(user_id, cmd_hint=cmd))
        return True

    if action == "confirm":
        code = rest.strip()
        if not code:
            await bot.send(f"用法：{cmd}确认 <4位确认码>")
            return True
        msg = await _SESSION_MANAGER.confirm_group_login(user_id, code)
        await bot.send(msg)
        return True

    if action == "config":
        gid = _SCHEDULE_STORE.resolve_game_id(rest) if rest.strip() else ""
        if rest.strip() and not gid:
            await bot.send(f"❌ 未识别的游戏「{rest.strip()}」，可选：okww / m7a / okef / oknte / bgi / zod。")
            return True
        await issue_user_config_link(bot, ev, gid or "")
        return True

    if action in ("login", "relogin", "run"):
        parts = rest.strip().split(maxsplit=1)
        if not parts or not parts[0]:
            await bot.send(f"用法：{cmd}{action} <游戏名(okww/m7a/okef/oknte/bgi/zod)> [账号别名]")
            return True
        gid = _SCHEDULE_STORE.resolve_game_id(parts[0])
        if not gid:
            await bot.send(f"❌ 未识别的游戏「{parts[0]}」，支持：okww(鸣潮) / m7a(星铁) / okef(终末地) / oknte(异环) / bgi(原神) / zod(绝区零)。")
            return True
        sub_rest = parts[1].strip() if len(parts) > 1 else ""
        await handle_game_command(bot, ev, gid, action, sub_rest)
        return True

    if action == "games":
        if not is_cgm_enabled():
            await bot.send("ℹ️ 尚未配置 CloudGameManager（CGMServerUrl）。")
            return True
        try:
            client = _build_client()
            catalog = await client.list_catalog()
        except CGMClientError as exc:
            await bot.send(f"❌ 获取 CloudGameManager 游戏列表失败：{exc.message}")
            return True
        lines = ["🎮 CloudGameManager 支持的云游戏列表："]
        for item in catalog:
            spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
            gid = str(spec.get("id") or "")
            sched = _SCHEDULE_STORE.get(gid)
            if item.get("installed"):
                proc = item.get("process") if isinstance(item.get("process"), dict) else {}
                st = "🟢运行中" if proc.get("running") else "🟡已安装(空闲)"
            else:
                st = "⚪未安装"
            lines.append(
                f"• {spec.get('game_name') or sched.display_name} ({gid}) | {st} | 触发词：{sched.trigger} | 每日：{sched.auto_daily_time} | 超时：{sched.task_timeout_minutes}分"
            )
        await bot.send("\n".join(lines))
        return True

    if not is_cgm_enabled():
        return False

    try:
        client = _build_client()
    except CGMClientError as exc:
        await bot.send(f"❌ {exc.message}")
        return True

    if action == "queue":
        await bot.send(
            await _SESSION_MANAGER.format_queue_text(
                client,
                cmd_prefix=cmd,
                viewer_user_id=user_id,
                is_owner=is_bot_owner(user_pm),
            )
        )
        return True

    if action == "stop":
        await bot.send(await _SESSION_MANAGER.stop_current(client, user_id=user_id, user_pm=user_pm))
        return True

    if action == "cancel":
        await bot.send(
            await _SESSION_MANAGER.cancel_queued(
                client,
                user_id=user_id,
                user_pm=user_pm,
                selector=rest or None,
            )
        )
        return True

    if action == "clear":
        await bot.send(await _SESSION_MANAGER.clear_queue(client, user_pm=user_pm, stop_active=False))
        return True

    if action == "stop_all":
        await bot.send(await _SESSION_MANAGER.clear_queue(client, user_pm=user_pm, stop_active=True))
        return True

    if action == "auto_daily_now":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可手动触发全部云游戏自动每日队列。")
            return True
        lines = await run_scheduled_auto_daily_all()
        await bot.send("\n".join(["🌅 已触发 CloudGameManager 全部启用游戏的自动每日入队：", *lines]))
        return True

    return False


# ── Register Per-Game SVs (okww / m7a / okef / oknte / bgi / zzz) ──


def _register_per_game_svs() -> None:
    for gid in SUPPORTED_GAME_IDS:
        sched = _SCHEDULE_STORE.get(gid)
        trig = sched.trigger
        sv_user = SV(f"云游戏CGM_{gid}", priority=4)
        sv_admin = SV(f"云游戏CGM_{gid}_管理", pm=1, priority=4)

        user_pattern = build_command_regex(
            (trig,),
            [k for k in _GAME_USER_SUBCOMMANDS if k],
            allow_bare_triggers=(trig,),
            exclude_subcommands=list(_GAME_ADMIN_SUBCOMMANDS.keys()),
        )
        admin_pattern = build_command_regex(
            (trig,),
            list(_GAME_ADMIN_SUBCOMMANDS.keys()),
            exclude_subcommands=[k for k in _GAME_USER_SUBCOMMANDS if k],
        )

        def _make_user_handler(_gid: str) -> Any:
            async def _handler(bot: Bot, ev: Event) -> None:
                if not is_cgm_enabled():
                    return
                current_trig = _SCHEDULE_STORE.get(_gid).trigger
                matched, action, rest = parse_game_command(_extract_raw_text(ev), current_trig)
                if not matched or action not in set(_GAME_USER_SUBCOMMANDS.values()):
                    return
                await handle_game_command(bot, ev, _gid, action, rest)

            _handler.__name__ = f"cgm_{_gid}_user_dispatch"
            return _handler

        def _make_admin_handler(_gid: str) -> Any:
            async def _handler(bot: Bot, ev: Event) -> None:
                if not is_cgm_enabled():
                    return
                current_trig = _SCHEDULE_STORE.get(_gid).trigger
                matched, action, rest = parse_game_command(_extract_raw_text(ev), current_trig)
                if not matched or action not in set(_GAME_ADMIN_SUBCOMMANDS.values()):
                    return
                await handle_game_command(bot, ev, _gid, action, rest)

            _handler.__name__ = f"cgm_{_gid}_admin_dispatch"
            return _handler

        sv_user.on_regex(user_pattern, block=False)(_make_user_handler(gid))
        sv_admin.on_regex(admin_pattern, block=False)(_make_admin_handler(gid))


_register_per_game_svs()


async def shutdown_cgm() -> None:
    await _SESSION_MANAGER.shutdown()
    CGM_LOGIN_STORE.clear()
    CGM_CONFIG_STORE.clear()
    await close_cgm_http_clients()
