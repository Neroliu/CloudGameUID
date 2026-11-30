from __future__ import annotations

from contextlib import suppress
import json
import re

from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.subscribe import Subscribe, gs_subscribe
from gsuid_core.sv import SV

from ..cloudgameuid_config.cg_config import (
    get_okww_access_token,
    get_okww_auto_daily_time,
    get_okww_default_tasks,
    get_okww_login_forward,
    get_okww_login_qr,
    get_okww_login_ttl,
    get_okww_login_url,
    get_okww_poll_interval,
    get_okww_request_timeout,
    get_okww_server_url,
    get_okww_task_timeout_seconds,
    get_okww_tencent_word,
    get_okww_trigger,
)
from ..cloudgameuid_core.coordinator import GLOBAL_COORDINATOR
from ..cloudgameuid_core.registry import GLOBAL_GAME_REGISTRY, CloudGameAdapterInfo
from ..utils.resource.RESOURCE_PATH import MAIN_PATH, TEMP_PATH
from ..utils.sender import (
    SendFunc,
    is_bot_owner,
    make_session_sender,
    make_subscribe_sender,
)
from .bindings import OKWWBindingStore, OKWWBoundAccount
from .client import OKWWClient, OKWWClientError, OKWWMaintenanceError
from .login_web import OKWW_LOGIN_STORE, register_okww_login_routes, resolve_login_base_url
from .session import GAME_ID, GAME_LABEL, OKWWSessionManager, format_status_text

register_okww_login_routes()

sv_okww = SV("云游戏OKWW助手", priority=5)

_BINDING_STORE = OKWWBindingStore(MAIN_PATH / "okww_bindings.json")
_SESSION_MANAGER = OKWWSessionManager(
    _BINDING_STORE,
    coordinator=GLOBAL_COORDINATOR,
    login_store=OKWW_LOGIN_STORE,
)
_AUTO_DAILY_SUB_PREFIX = "[云游戏OKWW自动每日]"
_AUTO_DAILY_HOUR, _AUTO_DAILY_MINUTE = get_okww_auto_daily_time()

TASK_DISPLAY_NAMES_ZH: dict[str, str] = {
    "DailyTask": "日常一条龙",
    "GalGameTask": "3.8 剧情活动 (GalGame)",
    "RahaiBlocksTask": "拉海洛方块·逆转",
    "FarmEchoTask": "刷4C(大世界/副本)",
    "NightmareNestTask": "梦魇巢穴",
    "TacetTask": "无音区",
    "ForgeryTask": "凝素领域",
    "SimulationTask": "模拟领域",
    "CultivationTask": "刷共鸣者材料",
    "MultiAccountDailyTask": "多账号一条龙",
    "MultiAccountConfigTask": "多账号配置执行",
    "MergeEchoTask": "融合已弃置声骸",
    "EnhanceEchoTask": "批量强化声骸",
    "ChangeEchoTask": "批量修改声骸主属性",
    "GardenTask": "自动周常乐园",
    "DiagnosisTask": "诊断问题",
    "FarmMapTask": "星路大世界锄地",
    "FiveToOneTask": "数据坞五合一",
    "AutoCombatTask": "自动战斗",
    "AutoPickTask": "自动拾取",
    "AutoLoginTask": "自动登录游戏",
    "AutoDialogTask": "任务跳过对话",
    "SkipDialogTask": "任务跳过对话",
    "FastTravelTask": "快速旅行",
    "MouseResetTask": "防止鸣潮游戏移动鼠标",
}

TASK_KIND_LABELS_ZH: dict[str, str] = {
    "onetime": "单次",
    "trigger": "触发",
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

SINGLE_TASK_ALIASES: dict[str, str] = {
    "日常": "DailyTask",
    "每日": "DailyTask",
    "每日任务": "DailyTask",
    "日常一条龙": "DailyTask",
    "daily": "DailyTask",
    "刷声骸": "FarmEchoTask",
    "刷4c": "FarmEchoTask",
    "刷4C": "FarmEchoTask",
    "声骸": "FarmEchoTask",
    "echo": "FarmEchoTask",
    "梦魇": "NightmareNestTask",
    "梦魇巢穴": "NightmareNestTask",
    "梦魇残象": "NightmareNestTask",
    "无音区": "TacetTask",
    "tacet": "TacetTask",
    "凝素": "ForgeryTask",
    "凝素领域": "ForgeryTask",
    "forgery": "ForgeryTask",
    "模拟": "SimulationTask",
    "模拟领域": "SimulationTask",
    "sim": "SimulationTask",
    "养成": "CultivationTask",
    "培养": "CultivationTask",
    "刷共鸣者材料": "CultivationTask",
    "共鸣者材料": "CultivationTask",
    "多账号一条龙": "MultiAccountDailyTask",
    "多账号配置执行": "MultiAccountConfigTask",
    "合成声骸": "MergeEchoTask",
    "声骸合成": "MergeEchoTask",
    "融合已弃置声骸": "MergeEchoTask",
    "融合声骸": "MergeEchoTask",
    "强化声骸": "EnhanceEchoTask",
    "声骸强化": "EnhanceEchoTask",
    "批量强化声骸": "EnhanceEchoTask",
    "换声骸": "ChangeEchoTask",
    "批量修改声骸主属性": "ChangeEchoTask",
    "修改声骸主属性": "ChangeEchoTask",
    "家园": "GardenTask",
    "周常乐园": "GardenTask",
    "自动周常乐园": "GardenTask",
    "剧情": "GalGameTask",
    "拉海洛方块": "RahaiBlocksTask",
    "拉海洛方块·逆转": "RahaiBlocksTask",
    "数据坞五合一": "FiveToOneTask",
    "自动战斗": "AutoCombatTask",
    "自动拾取": "AutoPickTask",
    "自动登录": "AutoLoginTask",
    "自动登录游戏": "AutoLoginTask",
    "跳过对话": "AutoDialogTask",
    "任务跳过对话": "AutoDialogTask",
    "快速旅行": "FastTravelTask",
    "防止移动鼠标": "MouseResetTask",
    "诊断问题": "DiagnosisTask",
}

_SUBCOMMAND_ALIASES: dict[str, str] = {
    "": "help",
    "帮助": "help",
    "help": "help",
    "登录": "login",
    "绑定": "login",
    "网页登录": "login",
    "login": "login",
    "bind": "login",
    "确认登录": "confirm_login",
    "校验登录": "confirm_login",
    "confirm": "confirm_login",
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
    "设置任务": "set_tasks",
    "任务设置": "set_tasks",
    "开启自动每日": "auto_daily_on",
    "打开自动每日": "auto_daily_on",
    "关闭自动每日": "auto_daily_off",
    "取消自动每日": "auto_daily_off",
    "自动每日列表": "auto_daily_list",
    "自动每日队列": "auto_daily_list",
    "自动每日": "auto_daily_list",
    "立即自动每日": "auto_daily_now",
    "执行自动每日": "auto_daily_now",
    "取消排队": "cancel_queue",
    "取消": "cancel_queue",
    "任务列表": "tasks",
    "tasks": "tasks",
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
    "进入游戏": "enter_game",
    "进游戏": "enter_game",
    "enter": "enter_game",
    "重启浏览器": "restart_browser",
    "重启": "restart_browser",
    "关闭浏览器": "stop_browser",
    "关浏览器": "stop_browser",
    "配置列表": "configs",
    "配置": "configs",
    "configs": "configs",
    "截图": "screenshot",
    "screenshot": "screenshot",
    "日志": "logs",
    "logs": "logs",
    "测试": "test",
    "ping": "test",
    "test": "test",
}


def parse_okww_command(raw_text: str, trigger: str) -> tuple[bool, str, str]:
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

    for alias in sorted(_SUBCOMMAND_ALIASES, key=len, reverse=True):
        if not alias:
            continue
        if body.lower().startswith(alias.lower()):
            tail = body[len(alias) :]
            if alias.isascii() and tail and tail[0].isascii() and tail[0].isalnum():
                continue
            return True, _SUBCOMMAND_ALIASES[alias], tail.strip()

    return True, "unknown", body


def resolve_single_task_name(raw_name: str) -> str:
    key = raw_name.strip()
    return SINGLE_TASK_ALIASES.get(key) or SINGLE_TASK_ALIASES.get(key.lower()) or key


def get_task_display_name(item: dict[str, object] | str) -> tuple[str, str]:
    """Return (zh_display_name, class_name) for an OK-WW task entry."""
    if isinstance(item, str):
        cls_name = item.strip()
        return TASK_DISPLAY_NAMES_ZH.get(cls_name, cls_name), cls_name

    cls_name = str(item.get("class_name") or item.get("name") or "Unknown").strip()
    for field in ("name_zh", "display_name"):
        val = str(item.get(field) or "").strip()
        if val:
            return val, cls_name

    raw_name = str(item.get("name") or "").strip()
    if raw_name and _CJK_RE.search(raw_name):
        return raw_name, cls_name

    zh_name = TASK_DISPLAY_NAMES_ZH.get(cls_name)
    if zh_name:
        return zh_name, cls_name
    return raw_name or cls_name, cls_name


def format_task_label(task_name: str) -> str:
    zh, cls_name = get_task_display_name(task_name)
    if zh and zh != cls_name:
        return f"{zh}({cls_name})"
    return cls_name


def format_tasks_list_text(tasks: list[dict[str, object]], cmd: str) -> str:
    lines = ["📋 OK-WW 服务端可用任务列表："]
    for item in tasks:
        zh_name, cls_name = get_task_display_name(item)
        raw_kind = str(item.get("kind") or "onetime").strip().lower()
        kind_label = TASK_KIND_LABELS_ZH.get(raw_kind, raw_kind)
        if zh_name and zh_name != cls_name:
            lines.append(f"• [{kind_label}] {zh_name} ({cls_name})")
        else:
            lines.append(f"• [{kind_label}] {cls_name}")
    lines.append(f"💡 可直接使用中文名或类名：{cmd}单任务无音区 / {cmd}设置任务日常,无音区")
    return "\n".join(lines)


def parse_single_task_args(rest: str) -> tuple[str, str | None]:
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


def _auto_daily_sub_name(account_tag: str) -> str:
    return f"{_AUTO_DAILY_SUB_PREFIX}{account_tag}"


def _build_client() -> OKWWClient:
    return OKWWClient(
        base_url=get_okww_server_url(),
        access_token=get_okww_access_token(),
        timeout=get_okww_request_timeout(),
    )


def _cmd_prefix() -> str:
    return get_okww_trigger()


def _format_help(cmd: str) -> str:
    hour, minute = get_okww_auto_daily_time()
    return "\n".join(
        [
            f"🌊 OK-WW 云·鸣潮助手指令（前缀：{cmd}，可在后台配置修改，与其它云游戏共享排队）",
            f"• {cmd}登录[别名] / {cmd}绑定[别名]：校验登录态或通过合并转发发送一次性安全网页登录链接",
            f"• {cmd}确认登录：手动同步校验当前网页登录状态（兜底指令）",
            f"• {cmd}用户列表[全部]：查看已绑定账号、登录态、任务与自动每日状态（主人可查全部）",
            f"• {cmd}切换<序号/别名> / {cmd}解绑<序号/别名>：切换当前账号或解除绑定",
            f"• {cmd}运行[序号/别名]：执行每日任务，完成后自动 @ 推送结果",
            f"• {cmd}单任务<任务名>[序号/别名]：执行单个任务（例：{cmd}单任务无音区 / {cmd}单任务DailyTask）",
            f"• {cmd}任务列表：查看 OK-WW 服务端可用任务列表",
            f"• {cmd}设置任务<任务1,任务2>[ 别名]：自定义账号日常运行任务（传 默认 恢复全局配置）",
            f"• {cmd}开启自动每日[序号/别名]：开启每天 {hour:02d}:{minute:02d} 按共享队列自动每日",
            f"• {cmd}关闭自动每日[序号/别名] / {cmd}自动每日列表：关闭或查看自动每日队列",
            f"• {cmd}状态 / {cmd}停止 / {cmd}取消排队：查看状态、停止任务或取消排队（主人可跨游戏强停任意任务）",
            f"• {cmd}进入游戏 / {cmd}重启浏览器 / {cmd}关闭浏览器：云游戏浏览器控制",
            f"• {cmd}截图 / {cmd}日志[条数] / {cmd}配置[名] / {cmd}测试：实时画面、日志、配置或连通性测试",
        ]
    )


async def _register_auto_daily_subscribe(ev: Event, account: OKWWBoundAccount) -> None:
    sub_name = _auto_daily_sub_name(account.account_tag)
    try:
        existing = await gs_subscribe.get_subscribe(sub_name, uid=account.account_tag)
        if existing:
            await Subscribe.update_data_by_data(
                {"task_name": sub_name, "uid": account.account_tag},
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
                uid=account.account_tag,
            )
    except Exception as exc:
        logger.warning(f"[OK-WW] 保存自动每日推送订阅失败({account.account_tag}): {exc}")


async def _remove_auto_daily_subscribe(ev: Event, account: OKWWBoundAccount) -> None:
    sub_name = _auto_daily_sub_name(account.account_tag)
    with suppress(Exception):
        await gs_subscribe.delete_subscribe("single", sub_name, ev, uid=account.account_tag)


async def _resolve_auto_daily_sender(_user_id: str, account: OKWWBoundAccount) -> SendFunc | None:
    sub_name = _auto_daily_sub_name(account.account_tag)
    try:
        subs = await gs_subscribe.get_subscribe(sub_name, uid=account.account_tag)
        if subs:
            return make_subscribe_sender(subs[0])
    except Exception as exc:
        logger.warning(f"[OK-WW] 读取自动每日推送订阅失败({account.account_tag}): {exc}")
    return None


async def run_scheduled_auto_daily() -> list[str]:
    logger.info("[OK-WW] 开始将定时自动每日账号推入全局共享队列")
    try:
        client = _build_client()
    except OKWWClientError as exc:
        logger.warning(f"[OK-WW] 跳过定时自动每日: {exc.message}")
        return [f"❌ {exc.message}"]
    return await _SESSION_MANAGER.enqueue_auto_daily_queue(
        client,
        default_tasks=get_okww_default_tasks(),
        cmd_prefix=_cmd_prefix(),
        poll_interval=get_okww_poll_interval(),
        send_resolver=_resolve_auto_daily_sender,
        task_timeout=get_okww_task_timeout_seconds(),
    )


@scheduler.scheduled_job("cron", hour=_AUTO_DAILY_HOUR, minute=_AUTO_DAILY_MINUTE)
async def okww_auto_daily_job() -> None:
    await run_scheduled_auto_daily()


GLOBAL_GAME_REGISTRY.register(
    CloudGameAdapterInfo(
        game_id=GAME_ID,
        display_name=GAME_LABEL,
        trigger_getter=get_okww_trigger,
        description="鸣潮 ok-wuthering-waves Headless 云游戏自动化",
        enqueue_auto_daily=run_scheduled_auto_daily,
    )
)


async def _handle_users(bot: Bot, ev: Event, rest: str, cmd: str) -> None:
    show_all = rest.strip().lower() in {"全部", "all"}
    default_tasks = get_okww_default_tasks()

    if show_all:
        if not is_bot_owner(ev.user_pm):
            await bot.send("❌ 仅 Bot 主人可查看全部 OK-WW 用户列表。")
            return
        all_bindings = _BINDING_STORE.all_bindings()
        lines = ["👥 OK-WW 已绑定用户（全部）："]
        if all_bindings:
            for qq, (accounts, active_alias) in all_bindings.items():
                for acc in accounts:
                    active_tag = " [当前]" if acc.alias == active_alias else ""
                    state_tag = "✅登录态有效" if acc.session_valid else "⚠️需重登"
                    daily_tag = " | ⏰自动每日" if acc.auto_daily else ""
                    tasks_str = ",".join(acc.tasks or default_tasks)
                    lines.append(
                        f"• QQ {qq} | {acc.alias}{active_tag} ({acc.account_tag}) - {state_tag}{daily_tag} | 任务:{tasks_str}"
                    )
        else:
            lines.append("（暂无绑定记录）")
        await bot.send("\n".join(lines))
        return

    accounts, active_alias = _BINDING_STORE.list_accounts(ev.user_id)
    if not accounts:
        await bot.send(f"📭 你还没有绑定云·鸣潮账号，请先发送 {cmd}登录 获取安全网页链接登录。")
        return

    lines = ["👥 你已绑定的 OK-WW 云·鸣潮账号："]
    for idx, acc in enumerate(accounts, start=1):
        active_tag = " ⭐[当前]" if acc.alias == active_alias else ""
        state_tag = "✅登录态有效" if acc.session_valid else "⚠️登录态需重登"
        daily_tag = " | ⏰自动每日" if acc.auto_daily else ""
        tasks_str = ",".join(acc.tasks or default_tasks)
        last_time = acc.last_login_at or acc.bound_at or "未知"
        lines.append(
            f"{idx}. {acc.alias}{active_tag} | {state_tag}{daily_tag} | 任务：{tasks_str} | 最近登录：{last_time}"
        )
    lines.append(f"💡 发送 {cmd}切换1 切换账号，{cmd}运行 / {cmd}开启自动每日 / {cmd}设置任务。")
    await bot.send("\n".join(lines))


async def handle_okww_command(bot: Bot, ev: Event, action: str, rest: str) -> None:
    cmd = _cmd_prefix()
    user_id = str(ev.user_id)
    user_pm = getattr(ev, "user_pm", 6)

    if action == "help":
        await bot.send(_format_help(cmd))
        return

    if action == "unknown":
        await bot.send(f"❓ 未识别的 OK-WW 子命令「{rest}」，发送 {cmd}帮助 查看可用指令。")
        return

    if action == "cancel_queue":
        _, msg = await GLOBAL_COORDINATOR.cancel_queued(
            user_id=user_id,
            user_pm=user_pm,
            selector=rest or None,
            game_id=None if is_bot_owner(user_pm) else GAME_ID,
        )
        await bot.send(msg)
        return

    if action == "users":
        await _handle_users(bot, ev, rest, cmd)
        return

    if action == "switch":
        if not rest:
            await bot.send(f"用法：{cmd}切换<序号/别名>（例：{cmd}切换1）")
            return
        switched = _BINDING_STORE.switch_account(user_id, rest)
        if switched is None:
            await bot.send(f"❌ 未找到已绑定账号「{rest}」，请先发送 {cmd}用户列表 查看。")
            return
        await bot.send(f"✅ 已切换当前 OK-WW 账号为【{switched.alias}】（标签：{switched.account_tag}）。")
        return

    if action == "unbind":
        if not rest:
            await bot.send(f"用法：{cmd}解绑<序号/别名>（例：{cmd}解绑1）")
            return
        removed = _BINDING_STORE.unbind_account(user_id, rest)
        if removed is None:
            await bot.send(f"❌ 未找到已绑定账号「{rest}」，请先发送 {cmd}用户列表 查看。")
            return
        await _remove_auto_daily_subscribe(ev, removed)
        await bot.send(f"✅ 已解绑 OK-WW 账号【{removed.alias}】（{removed.account_tag}）。")
        return

    if action == "set_tasks":
        if not rest:
            await bot.send(
                f"用法：{cmd}设置任务<任务1,任务2>[ 序号/别名]\n"
                f"例：{cmd}设置任务日常,无音区 或 {cmd}设置任务默认"
            )
            return
        parts = rest.split(maxsplit=1)
        raw_tasks = parts[0].strip()
        selector = parts[1].strip() if len(parts) > 1 else None
        if raw_tasks in {"默认", "default", "清空", "reset"}:
            parsed_tasks: list[str] = []
        else:
            items = [item.strip() for item in re.split(r"[,，、/+]+", raw_tasks) if item.strip()]
            parsed_tasks = [resolve_single_task_name(item) for item in items]
        updated = _BINDING_STORE.set_tasks(user_id, selector, parsed_tasks)
        if updated is None:
            await bot.send(f"❌ 未找到已绑定账号，请先发送 {cmd}登录 绑定账号。")
            return
        shown = "、".join(format_task_label(t) for t in (updated.tasks or get_okww_default_tasks()))
        await bot.send(f"✅ 已设置账号【{updated.alias}】的日常运行任务为：{shown}")
        return

    if action == "auto_daily_off":
        target, status_code = _BINDING_STORE.set_auto_daily(user_id, rest or None, enabled=False)
        if target is None or status_code == "not_found":
            await bot.send(f"❌ 未找到已绑定账号，请先发送 {cmd}用户列表 查看。")
            return
        await _remove_auto_daily_subscribe(ev, target)
        await bot.send(f"✅ 已关闭 OK-WW 账号【{target.alias}】的自动每日任务。")
        return

    if action == "auto_daily_list":
        queue = _BINDING_STORE.list_auto_daily_queue(only_valid_session=False)
        hour, minute = get_okww_auto_daily_time()
        if not queue:
            await bot.send(f"📭 当前 OK-WW 自动每日队列为空（每天 {hour:02d}:{minute:02d} 入队执行）。")
            return
        lines = [f"⏰ OK-WW 自动每日队列（每天 {hour:02d}:{minute:02d} 推入全局共享队列）："]
        for idx, (qq, acc) in enumerate(queue, start=1):
            state = "✅登录态有效" if acc.session_valid else "⚠️需重登(将跳过)"
            lines.append(f"{idx}. QQ {qq} | {acc.alias} | {state}")
        await bot.send("\n".join(lines))
        return

    try:
        client = _build_client()
    except OKWWClientError as exc:
        await bot.send(f"❌ {exc.message}")
        return

    try:
        if action == "auto_daily_on":
            account = _BINDING_STORE.resolve_account(user_id, rest or None)
            if account is None:
                if rest:
                    await bot.send(f"❌ 未找到已绑定账号「{rest}」，请先发送 {cmd}用户列表 查看。")
                else:
                    await bot.send(f"❌ 你还没有绑定账号，请先发送 {cmd}登录 完成登录。")
                return
            if not account.session_valid:
                await bot.send(
                    f"❌ 账号【{account.alias}】当前没有有效的云·鸣潮登录态，无法开启自动每日。\n"
                    f"请先发送 {cmd}登录{account.alias} 完成网页登录后再开启。"
                )
                return
            target, _ = _BINDING_STORE.set_auto_daily(user_id, account.alias, enabled=True)
            assert target is not None
            await _register_auto_daily_subscribe(ev, target)
            hour, minute = get_okww_auto_daily_time()
            pos = next(
                (
                    i
                    for i, (qq, acc) in enumerate(
                        _BINDING_STORE.list_auto_daily_queue(only_valid_session=True), start=1
                    )
                    if qq == user_id and acc.account_tag == target.account_tag
                ),
                1,
            )
            await bot.send(
                f"✅ 已为账号【{target.alias}】开启 OK-WW 自动每日！\n"
                f"⏰ 入队时间：每天 {hour:02d}:{minute:02d}（当前 OK-WW 排队第 {pos} 位，按全局共享队列执行）\n"
                f"关闭请发送：{cmd}关闭自动每日{target.alias}"
            )
            return

        if action == "auto_daily_now":
            if not is_bot_owner(user_pm):
                await bot.send("❌ 仅 Bot 主人可手动触发 OK-WW 自动每日队列。")
                return
            summaries = await run_scheduled_auto_daily()
            await bot.send("🌅 已将 OK-WW 自动每日账号加入全局共享队列：\n" + "\n".join(summaries))
            return

        if action == "test":
            ok, auth_msg = await client.check_auth()
            if not ok:
                await bot.send(f"❌ OK-WW 鉴权失败：{auth_msg}")
                return
            info = await client.get_system_info()
            ver = info.get("plugin_version") or "未知"
            plat = info.get("platform") or "未知"
            cloud = info.get("cloud") if isinstance(info.get("cloud"), dict) else {}
            cloud_state = cloud.get("state") or "unknown"
            await bot.send(
                f"✅ OK-WW 服务端连接正常！\n"
                f"🌐 地址：{client.base_url}\n"
                f"📦 插件版本：{ver} | 系统：{plat}\n"
                f"☁️ 云游戏状态：{cloud_state}"
            )
            return

        if action == "tasks":
            tasks = await client.list_tasks()
            if not tasks:
                await bot.send("📭 OK-WW 服务端暂未返回可用任务列表。")
                return
            await bot.send(format_tasks_list_text(tasks, cmd))
            return

        if action == "configs":
            allowed, deny_msg, _ = await _SESSION_MANAGER.check_readonly_access(
                client, user_id, user_pm
            )
            if not allowed:
                await bot.send(deny_msg)
                return
            if rest:
                if not is_bot_owner(user_pm):
                    await bot.send("❌ 仅 Bot 主人可查看 OK-WW 原生配置详情。")
                    return
                cfg = await client.get_config(rest.strip())
                preview = json.dumps(cfg, ensure_ascii=False, indent=2)
                if len(preview) > 1500:
                    preview = preview[:1500] + "\n...（已截断）"
                await bot.send(f"⚙️ OK-WW 配置【{rest.strip()}】：\n{preview}")
                return
            configs = await client.list_configs()
            if not configs:
                await bot.send("📁 OK-WW 服务端暂无配置文件。")
                return
            await bot.send("📁 OK-WW 服务端配置列表：\n" + "\n".join(f"• {name}" for name in configs))
            return

        if action == "status":
            task_status = await client.get_task_status()
            cloud_status = await client.get_cloud_status(inspect=False)
            await bot.send(
                format_status_text(
                    task_status,
                    cloud_status,
                    GLOBAL_COORDINATOR.active_entry,
                    len(GLOBAL_COORDINATOR.pending_entries),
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

        if action == "confirm_login":
            reply = await _SESSION_MANAGER.confirm_web_login(
                client,
                user_id=user_id,
                user_pm=user_pm,
            )
            await bot.send(reply)
            return

        if action == "screenshot":
            allowed, deny_msg, _ = await _SESSION_MANAGER.check_readonly_access(
                client, user_id, user_pm
            )
            if not allowed:
                await bot.send(deny_msg)
                return
            image_bytes = await client.get_screenshot()
            await bot.send(image_bytes)
            return

        if action == "logs":
            allowed, deny_msg, _ = await _SESSION_MANAGER.check_readonly_access(
                client, user_id, user_pm
            )
            if not allowed:
                await bot.send(deny_msg)
                return
            limit = 15
            if rest:
                if rest.isdigit():
                    limit = max(1, min(int(rest), 50))
                else:
                    await bot.send(f"用法：{cmd}日志[条数(1-50)]（例：{cmd}日志20）")
                    return
            logs = await client.get_logs(limit)
            if not logs:
                await bot.send("📋 OK-WW 服务端暂无日志。")
                return
            await bot.send(f"📋 OK-WW 最近 {len(logs)} 条日志：\n" + "\n".join(logs))
            return

        if action == "enter_game":
            allowed, deny_msg, _ = await _SESSION_MANAGER.check_readonly_access(
                client, user_id, user_pm
            )
            if not allowed:
                await bot.send(deny_msg)
                return
            acc = _BINDING_STORE.resolve_account(user_id, rest or None)
            tag = acc.account_tag if acc else ("default" if is_bot_owner(user_pm) else None)
            if not tag:
                await bot.send(f"❌ 你还没有绑定账号，请先发送 {cmd}登录。")
                return
            await bot.send("☁️ 正在尝试点击进入云·鸣潮游戏（如遇排队请稍候）...")
            ok, msg, data = await client.enter_game(account_tag=tag, timeout=90.0)
            state = data.get("state") or ""
            icon = "✅" if ok else "⚠️"
            await bot.send(f"{icon} {msg or '操作完成'}{f' ({state})' if state else ''}")
            return

        if action == "restart_browser":
            if not is_bot_owner(user_pm):
                await bot.send("❌ 仅 Bot 主人可重启 OK-WW 无头浏览器。")
                return
            st = await client.restart_browser()
            await bot.send(f"🔄 已重启 OK-WW 无头浏览器，当前状态：{st.state}")
            return

        if action == "stop_browser":
            if not is_bot_owner(user_pm):
                await bot.send("❌ 仅 Bot 主人可直接关闭 OK-WW 无头浏览器。")
                return
            st = await client.stop_browser()
            await bot.send(f"⏹️ 已关闭 OK-WW 无头浏览器，当前状态：{st.state}")
            return

        if action == "login":
            sender = make_session_sender(bot, ev, logger_tag="OK-WW")
            is_group = getattr(ev, "user_type", "group") == "group" or bool(getattr(ev, "group_id", None))
            reply = await _SESSION_MANAGER.start_web_login(
                client,
                user_id=user_id,
                user_pm=user_pm,
                requested_alias=rest or None,
                send=sender,
                cmd_prefix=cmd,
                login_base_url=resolve_login_base_url(get_okww_login_url()),
                login_ttl=get_okww_login_ttl(),
                forward=get_okww_login_forward(),
                use_qr=get_okww_login_qr(),
                tencent_word=get_okww_tencent_word(),
                is_group=is_group,
                bot_id=str(getattr(ev, "bot_id", "") or ""),
                temp_dir=TEMP_PATH,
            )
            if reply is not None and reply != "":
                await bot.send(reply)
            return

        if action == "run":
            reply = await _SESSION_MANAGER.start_task(
                client,
                user_id=user_id,
                user_pm=user_pm,
                selector=rest or None,
                default_tasks=get_okww_default_tasks(),
                send=make_session_sender(bot, ev, logger_tag="OK-WW"),
                cmd_prefix=cmd,
                poll_interval=get_okww_poll_interval(),
                task_timeout=get_okww_task_timeout_seconds(),
            )
            if reply:
                await bot.send(reply)
            return

        if action == "single":
            task_name, selector = parse_single_task_args(rest)
            if not task_name:
                await bot.send(
                    f"用法：{cmd}单任务<任务名>[序号/别名]（例：{cmd}单任务无音区 / {cmd}单任务DailyTask）\n"
                    f"支持别名：日常 / 刷声骸 / 无音区 / 凝素 / 模拟 / 梦魇 / 养成 / 合成声骸 / 强化声骸，或发送 {cmd}任务列表 查看。"
                )
                return
            reply = await _SESSION_MANAGER.start_task(
                client,
                user_id=user_id,
                user_pm=user_pm,
                selector=selector,
                default_tasks=get_okww_default_tasks(),
                send=make_session_sender(bot, ev, logger_tag="OK-WW"),
                cmd_prefix=cmd,
                poll_interval=get_okww_poll_interval(),
                single_task_name=task_name,
                task_timeout=get_okww_task_timeout_seconds(),
            )
            if reply:
                await bot.send(reply)
            return
    except OKWWMaintenanceError as err:
        logger.warning(f"[OK-WW] 服务器维护中: {err.detail}")
        await bot.send(f"🚧 云·鸣潮服务器维护中：{err.detail}")
    except OKWWClientError as exc:
        logger.warning(f"[OK-WW] 指令 {action} 请求失败: {exc.message}")
        await bot.send(f"❌ {exc.message}")


@sv_okww.on_regex(r"^(?P<raw>[\s\S]+)$", block=False)
async def okww_dispatch(bot: Bot, ev: Event) -> None:
    raw = ""
    if hasattr(ev, "regex_dict") and isinstance(ev.regex_dict, dict):
        raw = str(ev.regex_dict.get("raw") or "")
    if not raw:
        raw = str(getattr(ev, "text", "") or "")

    matched, action, rest = parse_okww_command(raw, get_okww_trigger())
    if not matched:
        return
    await handle_okww_command(bot, ev, action, rest)
