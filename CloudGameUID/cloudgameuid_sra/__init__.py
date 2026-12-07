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

from .bindings import BoundAccount, SRABindingStore, build_config_name
from .client import LOCKED_TASK_OPTIONS, SRAClient, SRAClientError
from .session import GAME_ID, GAME_LABEL, SRASessionManager, format_status_text
from ..cloudgameuid_config.cg_config import (
    get_sra_access_token,
    get_sra_auto_daily_time,
    get_sra_poll_interval,
    get_sra_qr_poll_interval,
    get_sra_request_timeout,
    get_sra_server_url,
    get_sra_task_timeout_seconds,
    get_sra_template_config,
    get_sra_trigger,
)
from ..cloudgameuid_core.coordinator import GLOBAL_COORDINATOR
from ..cloudgameuid_core.registry import GLOBAL_GAME_REGISTRY, CloudGameAdapterInfo
from ..utils.resource.RESOURCE_PATH import SRA_BINDINGS_PATH
from ..utils.sender import (
    SendFunc,
    build_command_regex,
    is_bot_owner,
    make_session_sender,
    make_subscribe_sender,
    mask_user_id,
    sanitize_token,
)

sv_sra = SV("云游戏SRA助手", priority=5)
sv_sra_admin = SV("云游戏SRA管理", pm=1, priority=5)

_BINDING_STORE = SRABindingStore(SRA_BINDINGS_PATH)
_SESSION_MANAGER = SRASessionManager(_BINDING_STORE, coordinator=GLOBAL_COORDINATOR)
_AUTO_DAILY_SUB_PREFIX = "[云游戏SRA自动每日]"
_AUTO_DAILY_HOUR, _AUTO_DAILY_MINUTE = get_sra_auto_daily_time()

ALLOWED_SINGLE_TASK_ORDER: tuple[str, ...] = (
    "StartGameTask",
    "TrailblazePowerTask",
    "ReceiveRewardsTask",
    "CosmicStrifeTask",
    "MissionAccomplishTask",
)
ALLOWED_SINGLE_TASKS: frozenset[str] = frozenset(ALLOWED_SINGLE_TASK_ORDER)

SINGLE_TASK_ALIASES: dict[str, str] = {
    "启动游戏": "StartGameTask",
    "启动": "StartGameTask",
    "start": "StartGameTask",
    "startgametask": "StartGameTask",
    "清体力": "TrailblazePowerTask",
    "体力": "TrailblazePowerTask",
    "开拓力": "TrailblazePowerTask",
    "power": "TrailblazePowerTask",
    "trailblazepowertask": "TrailblazePowerTask",
    "领奖励": "ReceiveRewardsTask",
    "奖励": "ReceiveRewardsTask",
    "日常奖励": "ReceiveRewardsTask",
    "rewards": "ReceiveRewardsTask",
    "receiverewardstask": "ReceiveRewardsTask",
    "旷宇纷争": "CosmicStrifeTask",
    "货币战争": "CosmicStrifeTask",
    "差分宇宙": "CosmicStrifeTask",
    "strife": "CosmicStrifeTask",
    "cosmicstrifetask": "CosmicStrifeTask",
    "任务完成": "MissionAccomplishTask",
    "收尾": "MissionAccomplishTask",
    "退出": "MissionAccomplishTask",
    "finish": "MissionAccomplishTask",
    "missionaccomplishtask": "MissionAccomplishTask",
}

# (section, field_key, display_label, enable_parent_when_on)
TaskOptionSpec = tuple[str, str, str, bool]

TASK_OPTION_SPECS: dict[str, TaskOptionSpec] = {
    "启动游戏": ("startGame", "enabled", "启动游戏", False),
    "清体力": ("trailblazePower", "enabled", "清体力", False),
    "体力": ("trailblazePower", "enabled", "清体力", False),
    "开拓力": ("trailblazePower", "enabled", "清体力", False),
    "培养目标": ("trailblazePower", "useBuildTarget", "培养目标", True),
    "使用支援": ("trailblazePower", "useAssistant", "使用支援", True),
    "支援": ("trailblazePower", "useAssistant", "使用支援", True),
    "材料优先": ("trailblazePower", "materialPriority", "材料优先", True),
    "多倍活动": ("trailblazePower", "activity.enabled", "多倍活动优先", True),
    "补充体力": ("trailblazePower", "replenish.enabled", "自动补充体力", True),
    "补体力": ("trailblazePower", "replenish.enabled", "自动补充体力", True),
    "领奖励": ("receiveRewards", "enabled", "领取奖励", False),
    "奖励": ("receiveRewards", "enabled", "领取奖励", False),
    "派遣": ("receiveRewards", "rewards.assignments", "派遣奖励", True),
    "每日实训": ("receiveRewards", "rewards.dailyTraining", "每日实训", True),
    "实训": ("receiveRewards", "rewards.dailyTraining", "每日实训", True),
    "邮件": ("receiveRewards", "rewards.mail", "邮件奖励", True),
    "无名勋礼": ("receiveRewards", "rewards.namelessHonor", "无名勋礼", True),
    "大月卡": ("receiveRewards", "rewards.namelessHonor", "无名勋礼", True),
    "巡星之礼": ("receiveRewards", "rewards.giftOfOdyssey", "巡星之礼", True),
    "漫游签证": ("receiveRewards", "rewards.trailblazeProfile", "漫游签证", True),
    "签证": ("receiveRewards", "rewards.trailblazeProfile", "漫游签证", True),
    "兑换码": ("receiveRewards", "rewards.redeemCode", "兑换码兑换", True),
    "旷宇纷争": ("cosmicStrife", "enabled", "旷宇纷争", False),
    "货币战争": ("cosmicStrife", "currencyWars.enabled", "货币战争", True),
    "差分宇宙": ("cosmicStrife", "divergentUniverse.enabled", "差分宇宙", True),
    "周积分跳过": ("cosmicStrife", "pointRewards.enabled", "周积分满跳过", True),
    "积分跳过": ("cosmicStrife", "pointRewards.enabled", "周积分满跳过", True),
    "任务完成后": ("missionAccomplished", "enabled", "任务完成后操作", False),
    "完成后": ("missionAccomplished", "enabled", "任务完成后操作", False),
    "完成后退出": ("missionAccomplished", "exitGame", "完成后退出游戏", True),
    "退出游戏": ("missionAccomplished", "exitGame", "完成后退出游戏", True),
}

_ADMIN_SUBCOMMAND_ALIASES: dict[str, str] = {
    "立即自动每日": "auto_daily_now",
    "执行自动每日": "auto_daily_now",
    "配置列表": "configs",
    "配置": "configs",
    "configs": "configs",
    "日志": "logs",
    "logs": "logs",
    "测试": "test",
    "ping": "test",
    "test": "test",
}

_USER_SUBCOMMAND_ALIASES: dict[str, str] = {
    "": "help",
    "帮助": "help",
    "help": "help",
    "扫码登录": "qr_login",
    "扫码": "qr_login",
    "qr": "qr_login",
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
    "自动每日列表": "auto_daily_list",
    "自动每日队列": "auto_daily_list",
    "自动每日": "auto_daily_list",
    "取消排队": "cancel_queue",
    "取消": "cancel_queue",
    "任务配置": "task_config",
    "每日配置": "task_config",
    "任务开关": "task_config",
    "删除每日配置": "delete_config",
    "删除任务配置": "delete_config",
    "删除配置": "delete_config",
    "delconfig": "delete_config",
    "开启": "task_config_on",
    "关闭": "task_config_off",
    "登录": "login",
    "login": "login",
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
    "截图": "screenshot",
    "screenshot": "screenshot",
}

_SUBCOMMAND_ALIASES: dict[str, str] = {
    **_USER_SUBCOMMAND_ALIASES,
    **_ADMIN_SUBCOMMAND_ALIASES,
}

_ADMIN_ACTIONS: frozenset[str] = frozenset(_ADMIN_SUBCOMMAND_ALIASES.values())
_USER_ACTIONS: frozenset[str] = frozenset(_USER_SUBCOMMAND_ALIASES.values())


def parse_sra_command(raw_text: str, trigger: str) -> tuple[bool, str, str]:
    """Match configured trigger (case-insensitive) and split into (matched, subcommand, rest)."""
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
    action = _SUBCOMMAND_ALIASES.get(first.lower()) or _SUBCOMMAND_ALIASES.get(first)
    if action is not None:
        return True, action, rest

    # Support spaceless commands like `sra扫码登录大号`, `sra切换1`, `sra单任务清体力1`
    for alias in sorted(_SUBCOMMAND_ALIASES, key=len, reverse=True):
        if not alias:
            continue
        if body.lower().startswith(alias.lower()):
            tail = body[len(alias) :]
            if alias.isascii() and tail and tail[0].isascii() and tail[0].isalnum():
                continue
            return True, _SUBCOMMAND_ALIASES[alias], tail.strip()

    # Ignore natural chat text silently instead of replying with unknown-command errors
    return False, "", ""


def resolve_single_task_name(raw_name: str) -> str:
    key = raw_name.strip()
    resolved = SINGLE_TASK_ALIASES.get(key) or SINGLE_TASK_ALIASES.get(key.lower())
    if resolved is not None:
        return resolved
    for cls_name in ALLOWED_SINGLE_TASK_ORDER:
        if cls_name.lower() == key.lower():
            return cls_name
    return key


def resolve_allowed_single_task(raw_name: str) -> str | None:
    resolved = resolve_single_task_name(raw_name)
    return resolved if resolved in ALLOWED_SINGLE_TASKS else None


def parse_single_task_args(rest: str) -> tuple[str, str | None]:
    """Parse both spaceless (`清体力1`, `清体力大号`) and space-separated single-task args."""
    cleaned = rest.strip()
    if not cleaned:
        return "", None

    parts = cleaned.split(maxsplit=1)
    first = parts[0]
    if len(parts) > 1:
        return resolve_single_task_name(first), parts[1].strip() or None

    exact = SINGLE_TASK_ALIASES.get(first) or SINGLE_TASK_ALIASES.get(first.lower())
    if exact is not None:
        return exact, None

    for alias in sorted(SINGLE_TASK_ALIASES, key=len, reverse=True):
        if first.lower().startswith(alias.lower()):
            tail = first[len(alias) :]
            if alias.isascii() and tail and tail[0].isascii() and tail[0].isalnum():
                continue
            return SINGLE_TASK_ALIASES[alias], tail.strip() or None

    return first, None


def parse_task_option_args(rest: str) -> tuple[TaskOptionSpec | None, str | None]:
    """Parse both spaceless (`清体力1`, `货币战争大号`) and space-separated task option args."""
    cleaned = rest.strip()
    if not cleaned:
        return None, None

    parts = cleaned.split(maxsplit=1)
    first = parts[0]
    if len(parts) > 1:
        spec = TASK_OPTION_SPECS.get(first)
        if spec is not None:
            return spec, parts[1].strip() or None

    exact = TASK_OPTION_SPECS.get(cleaned)
    if exact is not None:
        return exact, None

    for alias in sorted(TASK_OPTION_SPECS, key=len, reverse=True):
        if cleaned.startswith(alias):
            tail = cleaned[len(alias) :].strip()
            return TASK_OPTION_SPECS[alias], tail or None

    return None, None


def format_task_config_text(display_name: str, config: dict[str, Any], cmd: str) -> str:
    def _flag(section: str, key: str) -> str:
        sec = config.get(section)
        return "✅" if isinstance(sec, dict) and bool(sec.get(key)) else "❌"

    raw_tp = config.get("trailblazePower")
    tp: dict[str, Any] = raw_tp if isinstance(raw_tp, dict) else {}
    raw_tasklist = tp.get("tasklist")
    tasklist: list[Any] = raw_tasklist if isinstance(raw_tasklist, list) else []
    raw_sg = config.get("startGame")
    sg: dict[str, Any] = raw_sg if isinstance(raw_sg, dict) else {}
    login_mode = "扫码登录" if sg.get("loginMethod") == 1 else "账号密码"

    lines = [
        f"⚙️ SRA 每日任务配置【{display_name}】",
        f"1. {_flag('startGame', 'enabled')} 启动游戏（{login_mode}）",
        (
            f"2. {_flag('trailblazePower', 'enabled')} 清体力"
            f"（培养目标{_flag('trailblazePower', 'useBuildTarget')}"
            f" / 支援{_flag('trailblazePower', 'useAssistant')}"
            f" / 多倍活动{_flag('trailblazePower', 'activity.enabled')}"
            f" / 补体力{_flag('trailblazePower', 'replenish.enabled')}"
            f" / 副本数:{len(tasklist)}）"
        ),
        (
            f"3. {_flag('receiveRewards', 'enabled')} 领奖励"
            f"（派遣{_flag('receiveRewards', 'rewards.assignments')}"
            f" / 实训{_flag('receiveRewards', 'rewards.dailyTraining')}"
            f" / 邮件{_flag('receiveRewards', 'rewards.mail')}"
            f" / 勋礼{_flag('receiveRewards', 'rewards.namelessHonor')}"
            f" / 巡星{_flag('receiveRewards', 'rewards.giftOfOdyssey')}"
            f" / 签证{_flag('receiveRewards', 'rewards.trailblazeProfile')}"
            f" / 兑换码{_flag('receiveRewards', 'rewards.redeemCode')}）"
        ),
        (
            f"4. {_flag('cosmicStrife', 'enabled')} 旷宇纷争"
            f"（货币战争{_flag('cosmicStrife', 'currencyWars.enabled')}"
            f" / 差分宇宙{_flag('cosmicStrife', 'divergentUniverse.enabled')}"
            f" / 周积分跳过{_flag('cosmicStrife', 'pointRewards.enabled')}）"
        ),
        (
            f"5. {_flag('missionAccomplished', 'enabled')} 任务完成后"
            f"（退出游戏{_flag('missionAccomplished', 'exitGame')} [默认锁定]）"
        ),
        f"💡 修改开关示例：{cmd}开启清体力 / {cmd}关闭货币战争 / {cmd}开启兑换码",
    ]
    return "\n".join(lines)


def _user_config_prefix(user_id: str) -> str:
    return f"sra_{sanitize_token(str(user_id), 'qq')}_"


def _auto_daily_sub_name(config_name: str) -> str:
    return f"{_AUTO_DAILY_SUB_PREFIX}{config_name}"


def _build_client() -> SRAClient:
    return SRAClient(
        base_url=get_sra_server_url(),
        access_token=get_sra_access_token(),
        timeout=get_sra_request_timeout(),
    )


def _cmd_prefix() -> str:
    return get_sra_trigger()


def _format_help(cmd: str) -> str:
    hour, minute = get_sra_auto_daily_time()
    return "\n".join(
        [
            f"🤖 StarRailAssistant (SRA) 助手指令（前缀：{cmd}，指令间无需空格，与其它云游戏共享排队）",
            f"• {cmd}扫码登录[别名]：获取云游戏二维码，扫码保存 Cookie 并绑定当前 QQ",
            f"• {cmd}用户列表[全部]：查看已绑定账号及 Cookie/自动每日状态（主人可查全部）",
            f"• {cmd}切换<序号/别名>：切换当前 QQ 使用的绑定账号（例：{cmd}切换1）",
            f"• {cmd}解绑<序号/别名>：解除绑定并同步删除 SRA 服务端对应配置（例：{cmd}解绑1）",
            f"• {cmd}删除配置[配置名/别名]：删除对应账号在 SRA 服务端的每日配置（存量用户可用）",
            f"• {cmd}登录[序号/别名]：复用 Cookie 登录账号（失效主动提醒并重发二维码）",
            f"• {cmd}运行[序号/别名]：执行每日任务，完成后自动 @ 推送结果",
            f"• {cmd}单任务<任务名>[序号/别名]：执行单项任务（开放：启动游戏 / 清体力 / 领奖励 / 旷宇纷争 / 任务完成）",
            f"• {cmd}任务配置[序号/别名]：查看当前账号每日运行的任务开关",
            f"• {cmd}开启<任务项>[序号/别名] / {cmd}关闭<任务项>[序号/别名]：开关清体力/领奖励/货币战争/差分宇宙等（完成后退出默认锁定）",
            f"• {cmd}开启自动每日[序号/别名]：开启每天 {hour:02d}:{minute:02d} 按共享队列自动每日（需有可用 Cookie）",
            f"• {cmd}关闭自动每日[序号/别名]：关闭自动每日 / {cmd}自动每日列表 查看队列",
            f"• {cmd}状态 / {cmd}停止 / {cmd}取消排队：查看状态、停止任务或取消排队（主人可跨游戏强停任意任务）",
            f"• {cmd}截图：查看当前游戏截图（仅主人或当前正在执行任务的用户可用）",
            f"• [仅主人] {cmd}日志[条数] / {cmd}配置 / {cmd}测试 / {cmd}立即自动每日：管理与调试指令",
        ]
    )


async def _register_auto_daily_subscribe(ev: Event, account: BoundAccount) -> None:
    sub_name = _auto_daily_sub_name(account.config_name)
    try:
        existing = await gs_subscribe.get_subscribe(sub_name, uid=account.config_name)
        if existing:
            await Subscribe.update_data_by_data(
                {"task_name": sub_name, "uid": account.config_name},
                {
                    "user_id": ev.user_id,
                    "bot_id": ev.bot_id,
                    "group_id": ev.group_id,
                    "bot_self_id": ev.bot_self_id,
                    "user_type": ev.user_type,
                    "WS_BOT_ID": getattr(ev, "WS_BOT_ID", None),
                },
            )
        else:
            await gs_subscribe.add_subscribe(
                "single",
                sub_name,
                ev,
                extra_message=account.alias,
                uid=account.config_name,
            )
    except Exception as exc:
        logger.warning(f"[SRA] 保存自动每日推送订阅失败({account.config_name}): {exc}")


async def _remove_auto_daily_subscribe(ev: Event, account: BoundAccount) -> None:
    sub_name = _auto_daily_sub_name(account.config_name)
    with suppress(Exception):
        await gs_subscribe.delete_subscribe("single", sub_name, ev, uid=account.config_name)


async def _remove_auto_daily_subscribe_for_owner(owner_user_id: str, account: BoundAccount) -> None:
    """Remove auto-daily Subscribe record belonging to another user (e.g. owner deleting their config)."""
    sub_name = _auto_daily_sub_name(account.config_name)
    with suppress(Exception):
        await Subscribe.delete_row(
            user_id=str(owner_user_id),
            task_name=sub_name,
            uid=account.config_name,
        )


async def _resolve_auto_daily_sender(_user_id: str, account: BoundAccount) -> SendFunc | None:
    sub_name = _auto_daily_sub_name(account.config_name)
    try:
        subs = await gs_subscribe.get_subscribe(sub_name, uid=account.config_name)
        if subs:
            return make_subscribe_sender(subs[0])
    except Exception as exc:
        logger.warning(f"[SRA] 读取自动每日推送订阅失败({account.config_name}): {exc}")
    return None


_SRA_AUTO_DAILY_JOB_ID = "cloudgameuid_sra_auto_daily"
_SCHEDULED_SRA_TIME: tuple[int, int] = (_AUTO_DAILY_HOUR, _AUTO_DAILY_MINUTE)
_AUTO_DAILY_LOCK = asyncio.Lock()


def sync_sra_auto_daily_schedule() -> tuple[int, int]:
    """Keep APScheduler trigger aligned with SRAAutoDailyTime in WebConsole config."""
    global _SCHEDULED_SRA_TIME
    hour, minute = get_sra_auto_daily_time()
    if (hour, minute) != _SCHEDULED_SRA_TIME:
        reschedule = getattr(scheduler, "reschedule_job", None)
        if callable(reschedule):
            with suppress(Exception):
                reschedule(_SRA_AUTO_DAILY_JOB_ID, trigger="cron", hour=hour, minute=minute)
                logger.info(
                    f"[SRA] 已同步更新自动每日定时计划为每天 {hour:02d}:{minute:02d}"
                )
        _SCHEDULED_SRA_TIME = (hour, minute)
    return hour, minute


async def run_scheduled_auto_daily() -> list[str]:
    logger.info("[SRA] 开始将定时自动每日账号推入全局共享队列")
    try:
        client = _build_client()
    except SRAClientError as exc:
        logger.warning(f"[SRA] 跳过定时自动每日: {exc.message}")
        return [f"❌ {exc.message}"]
    summaries = await _SESSION_MANAGER.enqueue_auto_daily_queue(
        client,
        template_config=get_sra_template_config(),
        cmd_prefix=_cmd_prefix(),
        poll_interval=get_sra_poll_interval(),
        qr_poll_interval=get_sra_qr_poll_interval(),
        send_resolver=_resolve_auto_daily_sender,
        task_timeout=get_sra_task_timeout_seconds(),
    )
    logger.info("[SRA] 定时自动每日入队结果: " + " | ".join(summaries))
    return summaries


@scheduler.scheduled_job(
    "cron",
    hour=_AUTO_DAILY_HOUR,
    minute=_AUTO_DAILY_MINUTE,
    id=_SRA_AUTO_DAILY_JOB_ID,
    name="cloudgameuid_sra_auto_daily_job",
    replace_existing=True,
    misfire_grace_time=300,
)
async def cloudgameuid_sra_auto_daily_job() -> None:
    if _AUTO_DAILY_LOCK.locked():
        logger.warning("[SRA] 上一次定时自动每日入队尚未完成，跳过本次重入")
        return
    async with _AUTO_DAILY_LOCK:
        try:
            await run_scheduled_auto_daily()
        except Exception as exc:
            logger.exception(f"[SRA] 定时自动每日任务执行异常: {exc}")


GLOBAL_GAME_REGISTRY.register(
    CloudGameAdapterInfo(
        game_id=GAME_ID,
        display_name=GAME_LABEL,
        trigger_getter=get_sra_trigger,
        description="崩坏：星穹铁道 StarRailAssistant 云游戏自动化",
        enqueue_auto_daily=run_scheduled_auto_daily,
    )
)


async def _resolve_config_for_edit(
    client: SRAClient,
    *,
    user_id: str,
    user_pm: int | None,
    selector: str | None,
    cmd: str,
) -> tuple[BoundAccount | None, str | None, str, str]:
    owner = is_bot_owner(user_pm)
    if selector and selector.strip():
        account = _BINDING_STORE.resolve_account(user_id, selector)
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
            f"❌ 未找到你绑定的账号「{selector.strip()}」，请先发送 {cmd}用户列表 查看。",
        )

    active_account = _BINDING_STORE.get_active_account(user_id)
    if active_account is not None:
        return active_account, active_account.config_name, active_account.alias, ""
    if owner:
        template = get_sra_template_config()
        server_configs = await client.list_configs()
        if template in server_configs:
            return None, template, template, ""
        if server_configs:
            return None, server_configs[0], server_configs[0], ""
        return None, None, "", "❌ SRA 服务端暂无可用配置。"
    return None, None, "", f"❌ 你还没有绑定账号，请先发送 {cmd}扫码登录。"


async def _handle_users(
    bot: Bot,
    ev: Event,
    client: SRAClient,
    rest: str,
    cmd: str,
) -> None:
    show_all = rest.strip().lower() in {"全部", "all"}
    server_configs: set[str] = set()
    server_error = ""
    try:
        server_configs = set(await client.list_configs())
    except SRAClientError as exc:
        server_error = exc.message

    if show_all:
        if not is_bot_owner(ev.user_pm):
            await bot.send("❌ 仅 Bot 主人可查看全部用户列表。")
            return
        all_bindings = _BINDING_STORE.all_bindings()
        lines = ["👥 SRA 服务端已登录/绑定用户（全部）："]
        if all_bindings:
            for qq, (accounts, active_alias) in all_bindings.items():
                for acc in accounts:
                    active_tag = " [当前]" if acc.alias == active_alias else ""
                    cookie_tag = "Cookie可用" if acc.cookie_valid else "需重扫"
                    daily_tag = " | 自动每日开" if acc.auto_daily else ""
                    state = (
                        "服务端正常"
                        if (not server_error and acc.config_name in server_configs)
                        else ("状态未知" if server_error else "服务端配置缺失")
                    )
                    lines.append(
                        f"• QQ {qq} | {acc.alias}{active_tag} ({acc.config_name}) - {state} / {cookie_tag}{daily_tag}"
                    )
        else:
            lines.append("（暂无 QQ 扫码绑定记录）")
        if server_configs:
            bound_configs = {
                acc.config_name
                for accounts, _ in all_bindings.values()
                for acc in accounts
            }
            unbound = sorted(server_configs - bound_configs)
            if unbound:
                lines.append(f"📁 服务端未绑定配置：{', '.join(unbound)}")
        if server_error:
            lines.append(f"⚠️ 服务端状态校验失败：{server_error}")
        await bot.send("\n".join(lines))
        return

    accounts, active_alias = _BINDING_STORE.list_accounts(ev.user_id)
    if not accounts:
        await bot.send(f"📭 你还没有扫码绑定过账号，请先发送 {cmd}扫码登录。")
        return

    lines = ["👥 你已绑定的 SRA 用户列表："]
    for idx, acc in enumerate(accounts, start=1):
        active_tag = " ⭐[当前]" if acc.alias == active_alias else ""
        if server_error:
            cfg_state = "服务端未知"
        elif acc.config_name in server_configs:
            cfg_state = "✅Cookie可用" if acc.cookie_valid else "⚠️Cookie需重扫"
        else:
            cfg_state = "⚠️服务端配置缺失"
        daily_tag = " | ⏰自动每日" if acc.auto_daily else ""
        last_time = acc.last_login_at or acc.bound_at or "未知"
        lines.append(f"{idx}. {acc.alias}{active_tag} | {cfg_state}{daily_tag} | 最近登录：{last_time}")
    lines.append(f"💡 发送 {cmd}切换1 切换账号，{cmd}登录 / {cmd}运行 / {cmd}开启自动每日。")
    if server_error:
        lines.append(f"⚠️ 无法校验服务端配置列表：{server_error}")
    await bot.send("\n".join(lines))


async def _handle_local_action(
    bot: Bot,
    ev: Event,
    action: str,
    rest: str,
    *,
    cmd: str,
    user_id: str,
    user_pm: int | None,
) -> bool:
    if action == "help":
        await bot.send(_format_help(cmd))
        return True

    if action == "cancel_queue":
        _, msg = await GLOBAL_COORDINATOR.cancel_queued(
            user_id=user_id,
            user_pm=user_pm,
            selector=rest or None,
            game_id=None if is_bot_owner(user_pm) else GAME_ID,
        )
        await bot.send(msg)
        return True

    if action == "switch":
        if not rest:
            await bot.send(f"用法：{cmd}切换<序号/别名>（例：{cmd}切换1）")
            return True
        switched = _BINDING_STORE.switch_account(user_id, rest)
        if switched is None:
            await bot.send(f"❌ 未找到已绑定账号「{rest}」，请先发送 {cmd}用户列表 查看。")
            return True
        await bot.send(f"✅ 已切换当前 SRA 账号为【{switched.alias}】（配置：{switched.config_name}）。")
        return True

    if action == "unbind":
        if not rest:
            await bot.send(f"用法：{cmd}解绑<序号/别名>（例：{cmd}解绑1）")
            return True
        removed = _BINDING_STORE.unbind_account(user_id, rest)
        if removed is None:
            await bot.send(f"❌ 未找到已绑定账号「{rest}」，请先发送 {cmd}用户列表 查看。")
            return True
        await _remove_auto_daily_subscribe(ev, removed)
        try:
            client = _build_client()
            deleted = await client.delete_config(removed.config_name)
        except SRAClientError as exc:
            await bot.send(
                f"✅ 已解绑账号【{removed.alias}】，⚠️ 但同步删除 SRA 服务端配置失败（{exc.message}）。\n"
                f"稍后可发送 {cmd}删除配置{removed.config_name} 手动清理。"
            )
            return True
        if deleted:
            await bot.send(
                f"✅ 已解绑账号【{removed.alias}】并同步删除 SRA 服务端配置（{removed.config_name}）。"
            )
        else:
            await bot.send(
                f"✅ 已解绑账号【{removed.alias}】（SRA 服务端无对应配置或已删除）。"
            )
        return True

    if action == "auto_daily_off":
        target, status_code = _BINDING_STORE.set_auto_daily(user_id, rest or None, enabled=False)
        if target is None or status_code == "not_found":
            await bot.send(f"❌ 未找到已绑定账号，请先发送 {cmd}用户列表 查看。")
            return True
        await _remove_auto_daily_subscribe(ev, target)
        await bot.send(f"✅ 已关闭账号【{target.alias}】的自动每日任务。")
        return True

    if action == "auto_daily_list":
        hour, minute = sync_sra_auto_daily_schedule()
        queue = _BINDING_STORE.list_auto_daily_queue(only_valid_cookie=False)
        if not queue:
            await bot.send(f"📭 当前 SRA 自动每日队列为空（每天 {hour:02d}:{minute:02d} 入队执行）。")
            return True
        owner = is_bot_owner(user_pm)
        lines = [f"⏰ SRA 自动每日队列（每天 {hour:02d}:{minute:02d} 推入全局共享队列）："]
        for idx, (qq, acc) in enumerate(queue, start=1):
            state = "✅Cookie可用" if acc.cookie_valid else "⚠️Cookie失效(将跳过)"
            shown_qq = qq if (owner or qq == user_id) else mask_user_id(qq)
            lines.append(f"{idx}. QQ {shown_qq} | {acc.alias} | {state}")
        await bot.send("\n".join(lines))
        return True

    return False


async def _handle_config_action(
    bot: Bot,
    ev: Event,
    client: SRAClient,
    action: str,
    rest: str,
    *,
    cmd: str,
    user_id: str,
    user_pm: int | None,
) -> bool:
    if action == "task_config":
        account, config_name, display_name, err = await _resolve_config_for_edit(
            client,
            user_id=user_id,
            user_pm=user_pm,
            selector=rest or None,
            cmd=cmd,
        )
        if err or not config_name:
            await bot.send(err or f"❌ 未找到可用配置，请先发送 {cmd}扫码登录。")
            return True
        if account is not None:
            await client.ensure_qr_account_config(
                config_name,
                template_name=get_sra_template_config(),
                relogin=False,
            )
        cfg = await client.get_config(config_name)
        await bot.send(format_task_config_text(display_name, cfg, cmd))
        return True

    if action == "delete_config":
        server_configs = await client.list_configs()
        user_prefix = _user_config_prefix(user_id)
        owner = is_bot_owner(user_pm)
        if not rest:
            accounts, _ = _BINDING_STORE.list_accounts(user_id)
            bound_set = {acc.config_name for acc in accounts}
            own_configs = [
                name
                for name in server_configs
                if name in bound_set or name.startswith(user_prefix)
            ]
            if not own_configs:
                await bot.send("📭 SRA 服务端中未找到属于你的每日任务配置。")
                return True
            lines = ["📁 SRA 服务端中属于你的每日任务配置："]
            for name in own_configs:
                tag = "已绑定" if name in bound_set else "存量未绑定"
                lines.append(f"• {name}（{tag}）")
            lines.append(f"💡 发送 {cmd}删除配置<配置名或别名> 可删除对应配置。")
            await bot.send("\n".join(lines))
            return True

        query = rest.strip()
        target_account = _BINDING_STORE.resolve_account(user_id, query)
        target_config: str | None = None
        if target_account is not None:
            target_config = target_account.config_name
        else:
            candidate = build_config_name(user_id, query)
            if query in server_configs and (owner or query.startswith(user_prefix)):
                target_config = query
            elif candidate in server_configs:
                target_config = candidate
            elif not owner and query in server_configs:
                await bot.send("❌ 仅允许删除属于自己账号的配置，不可删除他人或公共配置。")
                return True

        if target_config is None:
            await bot.send(
                f"❌ 未在 SRA 服务端找到可删除的配置「{query}」。\n"
                f"发送 {cmd}删除配置 可查看属于你的全部服务端配置名。"
            )
            return True

        deleted = await client.delete_config(target_config)
        if not deleted:
            await bot.send(f"ℹ️ SRA 服务端未找到配置（{target_config}），可能已被删除。")
            return True

        if target_account is not None:
            _BINDING_STORE.set_cookie_valid(user_id, target_config, False)
            _BINDING_STORE.set_auto_daily(user_id, target_account.alias, enabled=False)
            await _remove_auto_daily_subscribe(ev, target_account)
            await bot.send(
                f"✅ 已删除账号【{target_account.alias}】在 SRA 服务端的每日任务配置（{target_config}）。\n"
                f"如需同时移除本地账号绑定请发送 {cmd}解绑{target_account.alias}，或重新 {cmd}扫码登录{target_account.alias}。"
            )
            return True

        found_owner = _BINDING_STORE.find_owner_by_config(target_config)
        if found_owner is not None:
            owner_qq, owner_acc = found_owner
            _BINDING_STORE.set_cookie_valid(owner_qq, target_config, False)
            _BINDING_STORE.set_auto_daily(owner_qq, owner_acc.alias, enabled=False)
            await _remove_auto_daily_subscribe_for_owner(owner_qq, owner_acc)
        await bot.send(f"✅ 已删除 SRA 服务端每日任务配置（{target_config}）。")
        return True

    if action in {"task_config_on", "task_config_off"}:
        enabled = action == "task_config_on"
        verb = "开启" if enabled else "关闭"
        spec, selector = parse_task_option_args(rest)
        if spec is None:
            await bot.send(
                f"❌ 未识别的任务项「{rest or '空'}」。\n"
                f"支持：{cmd}{verb}清体力 / 培养目标 / 支援 / 材料优先 / 多倍活动 / 补体力 / "
                "领奖励 / 派遣 / 每日实训 / 邮件 / 无名勋礼 / 巡星之礼 / 签证 / 兑换码 / "
                "旷宇纷争 / 货币战争 / 差分宇宙 / 周积分跳过"
            )
            return True
        section, field_key, label, enable_parent = spec
        if (section, field_key) in LOCKED_TASK_OPTIONS:
            await bot.send("🔒 【完成后退出游戏】为默认强制开启项，不可更改。")
            return True
        account, config_name, display_name, err = await _resolve_config_for_edit(
            client,
            user_id=user_id,
            user_pm=user_pm,
            selector=selector,
            cmd=cmd,
        )
        if err or not config_name:
            await bot.send(err or f"❌ 未找到可用配置，请先发送 {cmd}扫码登录。")
            return True
        if account is not None:
            await client.ensure_qr_account_config(
                config_name,
                template_name=get_sra_template_config(),
                relogin=False,
            )
        await client.update_task_option(
            config_name,
            section,
            field_key,
            enabled,
            enable_parent=enable_parent,
        )
        extra = "（已同步开启所属任务总开关）" if enabled and enable_parent else ""
        await bot.send(
            f"✅ 已为账号【{display_name}】{verb}【{label}】{extra}。\n"
            f"发送 {cmd}任务配置 可查看完整每日任务开关。"
        )
        return True

    return False


async def _handle_admin_action(
    bot: Bot,
    client: SRAClient,
    action: str,
    rest: str,
    *,
    cmd: str,
    user_pm: int | None,
) -> bool:
    if action == "auto_daily_now":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可手动触发全部自动每日队列。")
            return True
        summaries = await run_scheduled_auto_daily()
        await bot.send("🌅 已将 SRA 自动每日账号加入全局共享队列：\n" + "\n".join(summaries))
        return True

    if action == "test":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可使用 SRA 服务端连通性测试。")
            return True
        ok, auth_msg = await client.check_auth()
        if not ok:
            await bot.send(f"❌ SRA 鉴权失败：{auth_msg}")
            return True
        info = await client.get_system_info()
        version = info.get("version") or "未知"
        os_ver = info.get("osVersion") or "未知"
        await bot.send(
            f"✅ SRA 服务端连接正常！\n"
            f"🌐 地址：{client.base_url}\n"
            f"📦 版本：{version}\n"
            f"💻 系统：{os_ver}"
        )
        return True

    if action == "configs":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可查看 SRA 服务端配置列表。")
            return True
        configs = await client.list_configs()
        if not configs:
            await bot.send("📁 SRA 服务端暂无配置。")
            return True
        await bot.send("📁 SRA 服务端配置列表：\n" + "\n".join(f"• {name}" for name in configs))
        return True

    if action == "logs":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可查看 SRA 服务端日志。")
            return True
        count = 15
        if rest:
            if rest.isdigit():
                count = max(1, min(int(rest), 50))
            else:
                await bot.send(f"用法：{cmd}日志[条数(1-50)]（例：{cmd}日志20）")
                return True
        logs = await client.get_logs(count)
        if not logs:
            await bot.send("📋 SRA 服务端暂无日志。")
            return True
        await bot.send(f"📋 SRA 最近 {len(logs)} 条日志：\n" + "\n".join(logs))
        return True

    return False


async def _handle_runtime_action(
    bot: Bot,
    ev: Event,
    client: SRAClient,
    action: str,
    rest: str,
    *,
    cmd: str,
    user_id: str,
    user_pm: int | None,
) -> None:
    if action == "auto_daily_on":
        account = _BINDING_STORE.resolve_account(user_id, rest or None)
        if account is None:
            if rest:
                await bot.send(f"❌ 未找到已绑定账号「{rest}」，请先发送 {cmd}用户列表 查看。")
            else:
                await bot.send(f"❌ 你还没有绑定账号，请先发送 {cmd}扫码登录 完成登录。")
            return
        if not account.cookie_valid:
            await bot.send(
                f"❌ 账号【{account.alias}】当前没有可用的登录态 Cookie，无法开启自动每日。\n"
                f"请先发送 {cmd}扫码登录{account.alias} 或 {cmd}登录{account.alias} 登录成功后再开启。"
            )
            return
        server_configs = set(await client.list_configs())
        if account.config_name not in server_configs:
            _BINDING_STORE.set_cookie_valid(user_id, account.config_name, False)
            await bot.send(
                f"❌ 账号【{account.alias}】在 SRA 服务端配置不存在，请先发送 {cmd}扫码登录{account.alias}。"
            )
            return
        target, _ = _BINDING_STORE.set_auto_daily(user_id, account.alias, enabled=True)
        if target is None:
            await bot.send("❌ 开启自动每日失败，请稍后重试。")
            return
        await _register_auto_daily_subscribe(ev, target)
        hour, minute = sync_sra_auto_daily_schedule()
        pos = next(
            (
                i
                for i, (qq, acc) in enumerate(
                    _BINDING_STORE.list_auto_daily_queue(only_valid_cookie=True), start=1
                )
                if qq == user_id and acc.config_name == target.config_name
            ),
            1,
        )
        await bot.send(
            f"✅ 已为账号【{target.alias}】开启 SRA 自动每日！\n"
            f"⏰ 入队时间：每天 {hour:02d}:{minute:02d}（当前 SRA 排队第 {pos} 位，按全局共享队列执行）\n"
            f"关闭请发送：{cmd}关闭自动每日{target.alias}"
        )
        return

    if action == "users":
        await _handle_users(bot, ev, client, rest, cmd)
        return

    if action == "status":
        status = await client.get_task_status()
        await bot.send(
            format_status_text(
                status,
                GLOBAL_COORDINATOR.active_entry,
                len(GLOBAL_COORDINATOR.pending_entries),
                viewer_user_id=user_id,
                is_owner=is_bot_owner(user_pm),
            )
        )
        return

    if action == "stop":
        reply = await _SESSION_MANAGER.stop_current(
            client,
            user_id=user_id,
            user_pm=user_pm,
        )
        await bot.send(reply)
        return

    if action == "screenshot":
        active_sess = _SESSION_MANAGER.active_session
        active_entry = GLOBAL_COORDINATOR.active_entry
        is_running_owner = (
            active_sess is not None
            and active_sess.user_id == user_id
            and active_sess.session_type in {"task", "single"}
        ) or (
            active_entry is not None
            and active_entry.game_id == GAME_ID
            and active_entry.user_id == user_id
            and active_entry.session_type in {"task", "single"}
        )
        if not is_bot_owner(user_pm) and not is_running_owner:
            await bot.send("❌ 仅 Bot 主人或当前正在执行任务的用户可使用 SRA 截图指令。")
            return
        image_bytes = await client.get_screenshot()
        await bot.send(image_bytes)
        return

    if action == "qr_login":
        reply = await _SESSION_MANAGER.start_qr_login(
            client,
            user_id=user_id,
            user_pm=user_pm,
            requested_alias=rest or None,
            template_config=get_sra_template_config(),
            send=make_session_sender(bot, ev, logger_tag="SRA"),
            cmd_prefix=cmd,
            qr_poll_interval=get_sra_qr_poll_interval(),
        )
        if reply:
            await bot.send(reply)
        return

    if action == "login":
        reply = await _SESSION_MANAGER.start_account_login(
            client,
            user_id=user_id,
            user_pm=user_pm,
            selector=rest or None,
            template_config=get_sra_template_config(),
            send=make_session_sender(bot, ev, logger_tag="SRA"),
            cmd_prefix=cmd,
            qr_poll_interval=get_sra_qr_poll_interval(),
        )
        if reply:
            await bot.send(reply)
        return

    if action == "run":
        reply = await _SESSION_MANAGER.start_task(
            client,
            user_id=user_id,
            user_pm=user_pm,
            selector=rest or None,
            template_config=get_sra_template_config(),
            send=make_session_sender(bot, ev, logger_tag="SRA"),
            cmd_prefix=cmd,
            poll_interval=get_sra_poll_interval(),
            qr_poll_interval=get_sra_qr_poll_interval(),
            task_timeout=get_sra_task_timeout_seconds(),
        )
        if reply:
            await bot.send(reply)
        return

    if action == "single":
        raw_task_name, selector = parse_single_task_args(rest)
        if not raw_task_name:
            await bot.send(
                f"用法：{cmd}单任务<任务名>[序号/别名]（例：{cmd}单任务清体力 / {cmd}单任务清体力1）\n"
                "支持任务：启动游戏 / 清体力 / 领奖励 / 旷宇纷争（货币战争/差分宇宙） / 任务完成"
            )
            return
        task_name = resolve_allowed_single_task(raw_task_name)
        if task_name is None:
            await bot.send(
                f"❌ 不支持的 SRA 单任务「{raw_task_name}」。\n"
                "仅开放以下任务：启动游戏(StartGameTask) / 清体力(TrailblazePowerTask) / "
                "领奖励(ReceiveRewardsTask) / 旷宇纷争(CosmicStrifeTask) / 任务完成(MissionAccomplishTask)"
            )
            return
        reply = await _SESSION_MANAGER.start_task(
            client,
            user_id=user_id,
            user_pm=user_pm,
            selector=selector,
            template_config=get_sra_template_config(),
            send=make_session_sender(bot, ev, logger_tag="SRA"),
            cmd_prefix=cmd,
            poll_interval=get_sra_poll_interval(),
            qr_poll_interval=get_sra_qr_poll_interval(),
            single_task_name=task_name,
            task_timeout=get_sra_task_timeout_seconds(),
        )
        if reply:
            await bot.send(reply)
        return


async def handle_sra_command(bot: Bot, ev: Event, action: str, rest: str) -> None:
    cmd = _cmd_prefix()
    user_id = str(ev.user_id)
    user_pm = getattr(ev, "user_pm", 6)

    if await _handle_local_action(
        bot, ev, action, rest, cmd=cmd, user_id=user_id, user_pm=user_pm
    ):
        return

    try:
        client = _build_client()
    except SRAClientError as exc:
        await bot.send(f"❌ {exc.message}")
        return

    try:
        if await _handle_config_action(
            bot, ev, client, action, rest, cmd=cmd, user_id=user_id, user_pm=user_pm
        ):
            return
        if await _handle_admin_action(bot, client, action, rest, cmd=cmd, user_pm=user_pm):
            return
        await _handle_runtime_action(
            bot, ev, client, action, rest, cmd=cmd, user_id=user_id, user_pm=user_pm
        )
    except SRAClientError as exc:
        logger.warning(f"[SRA] 指令 {action} 请求失败: {exc.message}")
        await bot.send(f"❌ {exc.message}")


def _extract_raw_text(ev: Event) -> str:
    regex_dict = getattr(ev, "regex_dict", None)
    if isinstance(regex_dict, dict):
        raw = str(regex_dict.get("raw") or "")
        if raw:
            return raw
    return str(getattr(ev, "raw_text", "") or getattr(ev, "text", "") or "")


_SRA_INITIAL_TRIGGER = get_sra_trigger()
_SRA_USER_PATTERN = build_command_regex(
    (_SRA_INITIAL_TRIGGER,),
    [k for k in _USER_SUBCOMMAND_ALIASES if k],
    allow_bare_triggers=(_SRA_INITIAL_TRIGGER,),
    exclude_subcommands=list(_ADMIN_SUBCOMMAND_ALIASES.keys()),
)
_SRA_ADMIN_PATTERN = build_command_regex(
    (_SRA_INITIAL_TRIGGER,),
    list(_ADMIN_SUBCOMMAND_ALIASES.keys()),
    exclude_subcommands=[k for k in _USER_SUBCOMMAND_ALIASES if k],
)


@sv_sra.on_regex(_SRA_USER_PATTERN, block=False)
async def sra_dispatch(bot: Bot, ev: Event) -> None:
    matched, action, rest = parse_sra_command(_extract_raw_text(ev), get_sra_trigger())
    if not matched or action not in _USER_ACTIONS:
        return
    await handle_sra_command(bot, ev, action, rest)


@sv_sra_admin.on_regex(_SRA_ADMIN_PATTERN, block=False)
async def sra_admin_dispatch(bot: Bot, ev: Event) -> None:
    matched, action, rest = parse_sra_command(_extract_raw_text(ev), get_sra_trigger())
    if not matched or action not in _ADMIN_ACTIONS:
        return
    await handle_sra_command(bot, ev, action, rest)
