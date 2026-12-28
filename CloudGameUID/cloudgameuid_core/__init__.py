from __future__ import annotations

from contextlib import suppress
from pathlib import Path

from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.sv import SV

from .coordinator import GLOBAL_COORDINATOR
from .registry import GLOBAL_GAME_REGISTRY
from ..cloudgameuid_config.cg_config import get_cg_trigger
from ..utils.sender import build_command_regex, is_bot_owner

sv_cg = SV("云游戏全局队列", priority=5)
sv_cg_admin = SV("云游戏全局管理", pm=1, priority=5)

_CG_PUBLIC_ALIASES: dict[str, str] = {
    "": "help",
    "帮助": "help",
    "help": "help",
    "队列": "queue",
    "状态": "queue",
    "queue": "queue",
    "status": "queue",
    "游戏": "games",
    "游戏列表": "games",
    "games": "games",
    "重新登录": "relogin",
    "重登": "relogin",
    "relogin": "relogin",
    "登录": "login",
    "绑定": "login",
    "login": "login",
    "任务配置": "config",
    "配置网页": "config",
    "配置": "config",
    "config": "config",
    "确认登录": "confirm",
    "确认": "confirm",
    "confirm": "confirm",
    "重置密码": "reset_pin",
    "重设密码": "reset_pin",
    "忘记密码": "reset_pin",
    "resetpin": "reset_pin",
    "运行": "run",
    "run": "run",
    "取消排队": "cancel",
    "取消": "cancel",
    "cancel": "cancel",
    "停止": "stop",
    "强停": "stop",
    "中断": "stop",
    "stop": "stop",
}

_CG_ADMIN_ALIASES: dict[str, str] = {
    "清空队列": "clear",
    "清空": "clear",
    "clear": "clear",
    "强停全部": "stop_all",
    "全部停止": "stop_all",
    "stopall": "stop_all",
    "立即自动每日": "auto_daily_now",
    "全部自动每日": "auto_daily_now",
    "执行自动每日": "auto_daily_now",
    "更新全部": "update_all",
    "全部更新": "update_all",
    "updateall": "update_all",
    "更新": "update",
    "update": "update",
    "重新安装": "reinstall",
    "重装": "reinstall",
    "reinstall": "reinstall",
    "安装游戏": "install",
    "安装": "install",
    "install": "install",
}

_CG_SUBCOMMAND_ALIASES: dict[str, str] = {
    **_CG_PUBLIC_ALIASES,
    **_CG_ADMIN_ALIASES,
}

_EXTRA_TRIGGERS = ("云游戏",)


def parse_cg_command(raw_text: str, trigger: str) -> tuple[bool, str, str]:
    text = raw_text.strip()
    if not text:
        return False, "", ""

    primary = trigger.strip()
    triggers = [t for t in (primary, *_EXTRA_TRIGGERS) if t]
    matched_trig = ""
    for trig in triggers:
        if text.lower().startswith(trig.lower()):
            rem = text[len(trig) :]
            if trig.isascii() and rem and rem[0].isascii() and rem[0].isalnum():
                continue
            matched_trig = trig
            break
    if not matched_trig:
        return False, "", ""

    body = text[len(matched_trig) :].strip()
    if not body:
        # Never treat bare natural word "云游戏" as a command trigger
        if matched_trig in _EXTRA_TRIGGERS:
            return False, "", ""
        return True, "help", ""

    parts = body.split(maxsplit=1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    action = _CG_SUBCOMMAND_ALIASES.get(first.lower()) or _CG_SUBCOMMAND_ALIASES.get(first)
    if action is not None:
        return True, action, rest

    for alias in sorted(_CG_SUBCOMMAND_ALIASES, key=len, reverse=True):
        if not alias:
            continue
        if body.lower().startswith(alias.lower()):
            tail = body[len(alias) :]
            if alias.isascii() and tail and tail[0].isascii() and tail[0].isalnum():
                continue
            return True, _CG_SUBCOMMAND_ALIASES[alias], tail.strip()

    # Natural chat like "云游戏画质不错" / "cg图好看" must be ignored silently
    return False, "", ""


def _format_cg_help(cmd: str) -> str:
    lines = [
        f"🎮 CloudGameUID 云游戏统一助手（全局总控前缀：{cmd} / 云游戏）",
        f"• {cmd}游戏：查看 CloudGameManager 支持的云游戏及安装/调度状态",
        f"• {cmd}登录 <游戏> [别名] / {cmd}重新登录 <游戏> [别名]：获取一次性安全网页登录链接（支持群聊与私聊）",
        f"• {cmd}任务配置 [游戏] / {cmd}配置 [游戏]：获取个人专属每日任务网页配置链接",
        f"• {cmd}运行 <游戏> [别名]：按个人配置提交至全局共享队列执行",
        f"• {cmd}确认 <4位码>：群聊登录开启二次确认时用于提交确认码",
        f"• {cmd}重置密码 / {cmd}忘记密码：无需验证直接重置你的 4 位网页安全密码",
        f"• {cmd}队列 / {cmd}状态：查看当前正在运行的云游戏任务与共享等待队列",
        f"• {cmd}取消[序号/#ID]：取消自己（或主人指定）的排队任务",
        f"• {cmd}停止 / {cmd}强停：停止当前任务（Bot 主人可跨游戏强制中断任意任务）",
        f"• [仅主人] {cmd}清空队列 / {cmd}强停全部 / {cmd}立即自动每日：全局队列与定时控制",
        f"• [仅主人] {cmd}安装 <游戏> [分支] / {cmd}重装 <游戏> [分支]：安装或重装云游戏",
        f"• [仅主人] {cmd}更新 [全部|manager|游戏] / {cmd}更新全部：更新 Manager 与已安装云游戏",
        "",
        "📦 CloudGameManager 支持快捷指令（默认触发词，可在管理控制台修改）：",
        "• okww（鸣潮） / m7a（星穹铁道） / okef（终末地） / oknte（异环） / bgi（原神 BetterGI） / zod（绝区零 OneDragon）",
        "  例：okww登录 / m7a任务配置 / zod登录 / zod运行（发送 <触发词>帮助 查看完整说明）",
    ]
    adapters = GLOBAL_GAME_REGISTRY.all_adapters()
    if adapters:
        lines.append("")
        lines.append("📦 [已废弃] 旧版直连模块（建议迁移至 CloudGameManager）：")
        for adapter in adapters:
            trig = adapter.trigger_getter()
            lines.append(
                f"• [已废弃] {adapter.display_name}（触发词：{trig}）：发送 {trig}帮助 查看 — {adapter.description}"
            )
    lines.append("")
    lines.append("⚠️ 风险提示：游戏自动化存在违反服务条款与封禁风险；登录凭证存储于 Bot 部署者自建服务端，请仅在信任的私人 Bot 上使用。")
    return "\n".join(lines)


async def handle_cg_command(bot: Bot, ev: Event, action: str, rest: str) -> None:
    cmd = get_cg_trigger()
    user_id = str(ev.user_id)
    user_pm = getattr(ev, "user_pm", 6)

    if action == "help":
        try:
            from ..cloudgameuid_help import get_help

            help_img = await get_help(pm=user_pm)
            await bot.send(help_img)
            return
        except Exception as exc:
            logger.warning(f"[CloudGameUID] 帮助图渲染失败，降级为文本帮助: {exc}")
        await bot.send(_format_cg_help(cmd))
        return

    with suppress(ImportError):
        from ..cloudgameuid_manager import handle_cg_unified_action

        if await handle_cg_unified_action(bot, ev, action, rest, cmd):
            return

    if action == "queue":
        await bot.send(
            GLOBAL_COORDINATOR.format_queue_text(
                cmd_prefix=cmd,
                viewer_user_id=user_id,
                is_owner=is_bot_owner(user_pm),
            )
        )
        return

    if action == "cancel":
        _, msg = await GLOBAL_COORDINATOR.cancel_queued(
            user_id=user_id,
            user_pm=user_pm,
            selector=rest or None,
        )
        await bot.send(msg)
        return

    if action == "stop":
        _, msg = await GLOBAL_COORDINATOR.stop_current(
            user_id=user_id,
            user_pm=user_pm,
        )
        await bot.send(msg)
        return

    if action == "clear":
        msg = await GLOBAL_COORDINATOR.clear_queue(
            user_id=user_id,
            user_pm=user_pm,
            stop_active=False,
        )
        await bot.send(msg)
        return

    if action == "stop_all":
        msg = await GLOBAL_COORDINATOR.clear_queue(
            user_id=user_id,
            user_pm=user_pm,
            stop_active=True,
        )
        await bot.send(msg)
        return

    if action in {"install", "reinstall", "update", "update_all"}:
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可执行云游戏安装与更新操作。")
            return
        await bot.send("ℹ️ 尚未配置 CloudGameManager（CGMServerUrl），无法执行安装/更新操作。")
        return

    if action == "auto_daily_now":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可手动触发全部云游戏自动每日队列。")
            return
        adapters = GLOBAL_GAME_REGISTRY.all_adapters()
        if not adapters:
            await bot.send("📭 当前没有已注册的云游戏模块。")
            return
        all_lines: list[str] = ["🌅 已触发全部云游戏自动每日入队（共享队列串行执行）："]
        for adapter in adapters:
            summaries = await adapter.enqueue_auto_daily()
            all_lines.append(f"【{adapter.display_name}】")
            all_lines.extend(f"  {line}" for line in summaries)
        await bot.send("\n".join(all_lines))
        return


def _extract_raw_text(ev: Event) -> str:
    regex_dict = getattr(ev, "regex_dict", None)
    if isinstance(regex_dict, dict):
        raw = str(regex_dict.get("raw") or "")
        if raw:
            return raw
    return str(getattr(ev, "raw_text", "") or getattr(ev, "text", "") or "")


_CG_INITIAL_TRIGGER = get_cg_trigger()
_CG_PUBLIC_PATTERN = build_command_regex(
    (_CG_INITIAL_TRIGGER, *_EXTRA_TRIGGERS),
    [k for k in _CG_PUBLIC_ALIASES if k],
    allow_bare_triggers=(_CG_INITIAL_TRIGGER,),
    exclude_subcommands=list(_CG_ADMIN_ALIASES.keys()),
)
_CG_ADMIN_PATTERN = build_command_regex(
    (_CG_INITIAL_TRIGGER, *_EXTRA_TRIGGERS),
    list(_CG_ADMIN_ALIASES.keys()),
    exclude_subcommands=[k for k in _CG_PUBLIC_ALIASES if k],
)


@sv_cg.on_regex(_CG_PUBLIC_PATTERN, block=False)
async def cg_dispatch(bot: Bot, ev: Event) -> None:
    matched, action, rest = parse_cg_command(_extract_raw_text(ev), get_cg_trigger())
    if not matched or action not in set(_CG_PUBLIC_ALIASES.values()):
        return
    await handle_cg_command(bot, ev, action, rest)


@sv_cg_admin.on_regex(_CG_ADMIN_PATTERN, block=False)
async def cg_admin_dispatch(bot: Bot, ev: Event) -> None:
    matched, action, rest = parse_cg_command(_extract_raw_text(ev), get_cg_trigger())
    if not matched or action not in set(_CG_ADMIN_ALIASES.values()):
        return
    await handle_cg_command(bot, ev, action, rest)


async def _shutdown_cloudgame() -> None:
    logger.info("[CloudGameUID] 正在执行停机/重载清理...")
    await GLOBAL_COORDINATOR.shutdown()
    with suppress(Exception):
        from ..cloudgameuid_manager import shutdown_cgm

        await shutdown_cgm()
    with suppress(Exception):
        from ..cloudgameuid_okww.login_web import OKWW_LOGIN_STORE

        OKWW_LOGIN_STORE.clear()
    with suppress(Exception):
        from ..cloudgameuid_okww.client import close_okww_http_clients

        await close_okww_http_clients()
    with suppress(Exception):
        from ..cloudgameuid_sra.client import close_sra_http_clients

        await close_sra_http_clients()
    with suppress(Exception):
        from ..utils.resource.RESOURCE_PATH import cleanup_temp_files

        cleanup_temp_files()


def _register_lifecycle_and_core_metadata() -> None:
    with suppress(ImportError, Exception):
        from gsuid_core.server import on_core_shutdown

        on_core_shutdown(_shutdown_cloudgame)

    icon_path = Path(__file__).resolve().parents[2] / "ICON.png"
    icon_img = None
    if icon_path.is_file():
        with suppress(ImportError, Exception):
            from PIL import Image

            with Image.open(icon_path) as raw_icon:
                icon_img = raw_icon.convert("RGBA")

    with suppress(ImportError, Exception):
        from gsuid_core.help.utils import register_help

        register_help("CloudGameUID", f"{get_cg_trigger()}帮助", icon_img)

    if icon_img is not None:
        with suppress(ImportError, Exception):
            from gsuid_core.status.plugin_status import register_status

            async def _active_status() -> str:
                entry = GLOBAL_COORDINATOR.active_entry
                return entry.game_label if entry is not None else "空闲"

            async def _pending_count() -> int:
                return len(GLOBAL_COORDINATOR.pending_entries)

            async def _registered_games() -> int:
                return len(GLOBAL_GAME_REGISTRY.all_adapters())

            register_status(
                icon_img,
                "CloudGameUID",
                {
                    "当前队列": _active_status,
                    "排队任务": _pending_count,
                    "接入游戏": _registered_games,
                },
            )


_register_lifecycle_and_core_metadata()
