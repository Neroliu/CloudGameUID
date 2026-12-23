from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import re
from typing import Any

from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.subscribe import Subscribe, gs_subscribe
from gsuid_core.sv import SV

from .bindings import OKWWBindingStore, OKWWBoundAccount
from .client import (
    DAILY_ADDITIONAL_TASKS_KEY,
    DAILY_TASK_ID,
    LOCKED_TASK_FIELD_KEYS,
    OKWWClient,
    OKWWClientError,
    OKWWMaintenanceError,
)
from .login_web import OKWW_LOGIN_STORE, register_okww_login_routes, resolve_login_base_url
from .session import GAME_ID, GAME_LABEL, OKWWSessionManager, format_status_text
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
    get_okww_trigger,
    is_legacy_okww_active,
)
from ..cloudgameuid_core.coordinator import GLOBAL_COORDINATOR
from ..cloudgameuid_core.registry import GLOBAL_GAME_REGISTRY, CloudGameAdapterInfo
from ..utils.resource.RESOURCE_PATH import OKWW_BINDINGS_PATH, TEMP_PATH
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

register_okww_login_routes()

sv_okww = SV("云游戏OKWW助手", priority=5)
sv_okww_login = SV("云游戏OKWW登录", priority=5, area="DIRECT")
sv_okww_login_group_hint = SV("云游戏OKWW登录群提示", priority=5, area="GROUP")
sv_okww_admin = SV("云游戏OKWW管理", pm=1, priority=5)

_BINDING_STORE = OKWWBindingStore(OKWW_BINDINGS_PATH)
_SESSION_MANAGER = OKWWSessionManager(
    _BINDING_STORE,
    coordinator=GLOBAL_COORDINATOR,
    login_store=OKWW_LOGIN_STORE,
)
_AUTO_DAILY_SUB_PREFIX = "[云游戏OKWW自动每日]"
_AUTO_DAILY_HOUR, _AUTO_DAILY_MINUTE = get_okww_auto_daily_time()

ALLOWED_TASK_ORDER: tuple[str, ...] = (
    "DailyTask",
    "FarmEchoTask",
    "NightmareNestTask",
    "CultivationTask",
)
ALLOWED_TASK_SET: frozenset[str] = frozenset(ALLOWED_TASK_ORDER)

TASK_DISPLAY_NAMES_ZH: dict[str, str] = {
    "DailyTask": "每日任务",
    "FarmEchoTask": "副本/大世界刷4C",
    "NightmareNestTask": "噩梦巢穴任务",
    "CultivationTask": "刷共鸣者材料",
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
    "dailytask": "DailyTask",
    "刷声骸": "FarmEchoTask",
    "刷4c": "FarmEchoTask",
    "刷4C": "FarmEchoTask",
    "副本/大世界刷4c": "FarmEchoTask",
    "副本/大世界刷4C": "FarmEchoTask",
    "副本/大世界刷4c声骸": "FarmEchoTask",
    "副本/大世界刷4C声骸": "FarmEchoTask",
    "大世界刷4c": "FarmEchoTask",
    "大世界刷4C": "FarmEchoTask",
    "副本刷4c": "FarmEchoTask",
    "副本刷4C": "FarmEchoTask",
    "4c": "FarmEchoTask",
    "4C": "FarmEchoTask",
    "声骸": "FarmEchoTask",
    "echo": "FarmEchoTask",
    "farmechotask": "FarmEchoTask",
    "噩梦": "NightmareNestTask",
    "噩梦巢穴": "NightmareNestTask",
    "噩梦巢穴任务": "NightmareNestTask",
    "梦魇": "NightmareNestTask",
    "梦魇巢穴": "NightmareNestTask",
    "梦魇巢穴任务": "NightmareNestTask",
    "梦魇残象": "NightmareNestTask",
    "nightmare": "NightmareNestTask",
    "nightmarenesttask": "NightmareNestTask",
    "养成": "CultivationTask",
    "培养": "CultivationTask",
    "刷共鸣者材料": "CultivationTask",
    "共鸣者材料": "CultivationTask",
    "材料": "CultivationTask",
    "cultivation": "CultivationTask",
    "cultivationtask": "CultivationTask",
}

_LOGIN_SUBCOMMAND_ALIASES: dict[str, str] = {
    "重新登录": "relogin",
    "重登": "relogin",
    "网页登录": "relogin",
    "relogin": "relogin",
    "登录": "login",
    "绑定": "login",
    "login": "login",
    "bind": "login",
}

_ADMIN_SUBCOMMAND_ALIASES: dict[str, str] = {
    "修改配置": "task_config_set",
    "修改任务配置": "task_config_set",
    "改配置": "task_config_set",
    "重置配置": "task_config_reset",
    "重置任务配置": "task_config_reset",
    "立即自动每日": "auto_daily_now",
    "执行自动每日": "auto_daily_now",
    "开启": "task_config_on",
    "关闭": "task_config_off",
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
    "任务配置": "task_config",
    "每日配置": "task_config",
    "任务开关": "task_config",
    "开启自动每日": "auto_daily_on",
    "打开自动每日": "auto_daily_on",
    "关闭自动每日": "auto_daily_off",
    "取消自动每日": "auto_daily_off",
    "自动每日列表": "auto_daily_list",
    "自动每日队列": "auto_daily_list",
    "自动每日": "auto_daily_list",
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
    "截图": "screenshot",
    "screenshot": "screenshot",
}

_SUBCOMMAND_ALIASES: dict[str, str] = {
    **_USER_SUBCOMMAND_ALIASES,
    **_LOGIN_SUBCOMMAND_ALIASES,
    **_ADMIN_SUBCOMMAND_ALIASES,
}

_ADMIN_ACTIONS: frozenset[str] = frozenset(_ADMIN_SUBCOMMAND_ALIASES.values())
_LOGIN_ACTIONS: frozenset[str] = frozenset(_LOGIN_SUBCOMMAND_ALIASES.values())
_USER_ACTIONS: frozenset[str] = frozenset(_USER_SUBCOMMAND_ALIASES.values())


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

    # Ignore non-command text silently instead of polluting group chats
    return False, "", ""


def resolve_single_task_name(raw_name: str) -> str:
    key = raw_name.strip()
    if key in SINGLE_TASK_ALIASES:
        return SINGLE_TASK_ALIASES[key]
    low = key.lower()
    if low in SINGLE_TASK_ALIASES:
        return SINGLE_TASK_ALIASES[low]
    for cls_name in ALLOWED_TASK_ORDER:
        if cls_name.lower() == low:
            return cls_name
    return key


def resolve_allowed_task_name(raw_name: str, *, allow_index: bool = True) -> str | None:
    key = raw_name.strip()
    if not key:
        return None
    if allow_index and key.isdigit():
        idx = int(key) - 1
        if 0 <= idx < len(ALLOWED_TASK_ORDER):
            return ALLOWED_TASK_ORDER[idx]
        return None
    resolved = resolve_single_task_name(key)
    return resolved if resolved in ALLOWED_TASK_SET else None


def _allowed_tasks_hint() -> str:
    return " / ".join(
        f"{idx}. {TASK_DISPLAY_NAMES_ZH.get(cls_name, cls_name)}({cls_name})"
        for idx, cls_name in enumerate(ALLOWED_TASK_ORDER, start=1)
    )


def filter_allowed_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_cls: dict[str, dict[str, Any]] = {}
    for item in tasks:
        if not isinstance(item, dict):
            continue
        cls_name = str(item.get("class_name") or item.get("name") or "").strip()
        if cls_name in ALLOWED_TASK_SET and cls_name not in by_cls:
            by_cls[cls_name] = dict(item)
    filtered: list[dict[str, Any]] = []
    for idx, cls_name in enumerate(ALLOWED_TASK_ORDER, start=1):
        entry = by_cls.get(cls_name)
        if entry is None:
            continue
        entry["index"] = idx
        entry["kind"] = "onetime"
        filtered.append(entry)
    return filtered


def get_task_display_name(item: dict[str, Any] | str) -> tuple[str, str]:
    """Return (zh_display_name, class_name) for an OK-WW task entry."""
    if isinstance(item, str):
        cls_name = item.strip()
        return TASK_DISPLAY_NAMES_ZH.get(cls_name, cls_name), cls_name

    cls_name = str(item.get("class_name") or item.get("name") or "Unknown").strip()
    for field_name in ("name_zh", "display_name"):
        val = str(item.get(field_name) or "").strip()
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


def format_tasks_list_text(tasks: list[dict[str, Any]], cmd: str) -> str:
    allowed = filter_allowed_tasks(tasks)
    if not allowed:
        allowed = [
            {
                "index": idx,
                "kind": "onetime",
                "class_name": cls_name,
                "name": TASK_DISPLAY_NAMES_ZH[cls_name],
            }
            for idx, cls_name in enumerate(ALLOWED_TASK_ORDER, start=1)
        ]
    lines = ["📋 OK-WW 可用任务列表："]
    for item in allowed:
        zh_name, cls_name = get_task_display_name(item)
        raw_kind = str(item.get("kind") or "onetime").strip().lower()
        kind_label = TASK_KIND_LABELS_ZH.get(raw_kind, raw_kind)
        idx = item.get("index")
        prefix = f"{idx}. " if isinstance(idx, int) else "• "
        cfg_count = item.get("config_count")
        cfg_tag = f" · {cfg_count}项配置" if isinstance(cfg_count, int) and cfg_count > 0 else ""
        if zh_name and zh_name != cls_name:
            lines.append(f"{prefix}[{kind_label}] {zh_name} ({cls_name}){cfg_tag}")
        else:
            lines.append(f"{prefix}[{kind_label}] {cls_name}{cfg_tag}")
    lines.append(
        f"💡 查看配置：{cmd}任务配置[任务名/序号] | 执行：{cmd}单任务<任务名> | 设置日常：{cmd}设置任务每日,刷4C"
    )
    return "\n".join(lines)


_BOOL_TRUE_WORDS = frozenset({"1", "true", "yes", "y", "on", "是", "开", "开启", "打开", "启用"})
_BOOL_FALSE_WORDS = frozenset({"0", "false", "no", "n", "off", "否", "关", "关闭", "停用", "禁用"})


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _display_field_value(field: dict[str, Any]) -> str:
    kind = str(field.get("kind") or "text")
    val = field.get("value")
    raw_options = field.get("options")
    options: list[dict[str, Any]] = (
        [opt for opt in raw_options if isinstance(opt, dict)]
        if isinstance(raw_options, list)
        else []
    )
    opt_map: dict[Any, str] = {
        opt.get("value"): str(opt.get("label") or opt.get("value") or "")
        for opt in options
    }

    if kind == "boolean":
        return "开启" if bool(val) else "关闭"
    if isinstance(val, list):
        if not val:
            return "（空）"
        return "、".join(opt_map.get(v, str(v)) for v in val)
    if opt_map and val in opt_map:
        return opt_map[val]
    if val is None or val == "":
        return "（空）"
    return str(val)


def _visible_or_all_fields(fields: list[dict[str, Any]], *, show_all: bool = False) -> list[dict[str, Any]]:
    if show_all:
        return list(fields)
    visible = [f for f in fields if f.get("visible", True)]
    return visible or list(fields)


def format_task_config_detail_text(
    detail: dict[str, Any],
    cmd: str,
    *,
    show_all: bool = False,
) -> str:
    name = str(detail.get("name") or detail.get("class_name") or "未知任务")
    cls_name = str(detail.get("class_name") or "")
    title = f"{name} ({cls_name})" if cls_name and cls_name not in name else name
    raw_fields = detail.get("fields")
    all_fields = [f for f in raw_fields if isinstance(f, dict)] if isinstance(raw_fields, list) else []
    shown_fields = _visible_or_all_fields(all_fields, show_all=show_all)
    hidden_count = len(all_fields) - len(shown_fields)

    lines = [f"⚙️ OK-WW 任务配置【{title}】"]
    if not shown_fields:
        lines.append("（该任务暂无可配置项）")
        return "\n".join(lines)

    for idx, field in enumerate(shown_fields, start=1):
        field_key = str(field.get("key") or "")
        label = str(field.get("label") or field_key or "")
        kind = str(field.get("kind") or "text")
        hidden_tag = " [隐藏]" if not field.get("visible", True) else ""
        if field_key in LOCKED_TASK_FIELD_KEYS:
            lines.append(f"{idx}. 🔒✅ {label}（默认勾选，不可更改）{hidden_tag}")
            continue
        if kind == "boolean":
            icon = "✅" if bool(field.get("value")) else "❌"
            lines.append(f"{idx}. {icon} {label}{hidden_tag}")
            continue

        val_text = _display_field_value(field)
        extra = ""
        raw_options = field.get("options")
        options = (
            [o for o in raw_options if isinstance(o, dict)]
            if isinstance(raw_options, list)
            else []
        )
        if options:
            opt_labels = [str(o.get("label") or o.get("value") or "") for o in options]
            if opt_labels:
                preview = " / ".join(opt_labels[:8])
                if len(opt_labels) > 8:
                    preview += f" 等{len(opt_labels)}项"
                extra = f"（可选：{preview}）"
        else:
            lo = field.get("minimum")
            hi = field.get("maximum")
            if lo is not None or hi is not None:
                extra = f"（范围：{lo if lo is not None else ''}~{hi if hi is not None else ''}）"

        kind_icon = {
            "integer": "🔢",
            "number": "🔢",
            "select": "🔽",
            "multi_selection": "☑️",
            "list": "📝",
        }.get(kind, "✏️")
        lines.append(f"{idx}. {kind_icon} {label}：{val_text}{extra}{hidden_tag}")

    if hidden_count > 0:
        lines.append(f"ℹ️ 另有 {hidden_count} 项条件隐藏配置，发送 {cmd}任务配置 {cls_name or name} 全部 可查看全部。")

    short_target = cls_name if cls_name and cls_name != "DailyTask" else ""
    prefix_arg = f"{short_target} " if short_target else ""
    lines.append(
        f"💡 [仅主人修改] {cmd}修改配置 {prefix_arg}<序号/项名> <值> | 布尔开关：{cmd}开启/{cmd}关闭 {prefix_arg}<序号/项名> | 重置：{cmd}重置配置 {short_target or '每日'}"
    )
    return "\n".join(lines)


def resolve_config_field(
    fields: list[dict[str, Any]],
    selector: str,
) -> tuple[dict[str, Any] | None, str]:
    query = selector.strip()
    if not query:
        return None, "❌ 请提供配置项序号或名称。"

    visible = _visible_or_all_fields(fields, show_all=False)
    if query.isdigit():
        idx = int(query) - 1
        if 0 <= idx < len(visible):
            return visible[idx], ""
        if 0 <= idx < len(fields):
            return fields[idx], ""
        return None, f"❌ 配置项序号「{query}」超出范围（当前共 {len(visible)} 项）。"

    low = query.lower()
    for pool in (visible, fields):
        for f in pool:
            if str(f.get("label") or "").lower() == low or str(f.get("key") or "").lower() == low:
                return f, ""

    matches = [
        f
        for f in visible
        if low in str(f.get("label") or "").lower() or low in str(f.get("key") or "").lower()
    ]
    if not matches:
        matches = [
            f
            for f in fields
            if low in str(f.get("label") or "").lower() or low in str(f.get("key") or "").lower()
        ]
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        names = "、".join(str(m.get("label") or m.get("key") or "") for m in matches[:6])
        return None, f"❓ 匹配到多个配置项（{names}），请输入更完整的名称或直接使用序号。"
    return None, f"❌ 未找到配置项「{query}」，请先发送任务配置指令查看序号与名称。"


def parse_config_field_value(
    field: dict[str, Any],
    raw_value: str,
) -> tuple[Any, str]:
    kind = str(field.get("kind") or "text")
    val_str = raw_value.strip()
    label = str(field.get("label") or field.get("key") or "")
    raw_options = field.get("options")
    options = (
        [opt for opt in raw_options if isinstance(opt, dict)]
        if isinstance(raw_options, list)
        else []
    )

    if kind == "boolean":
        low = val_str.lower()
        if low in _BOOL_TRUE_WORDS:
            return True, ""
        if low in _BOOL_FALSE_WORDS:
            return False, ""
        return None, f"❌ 【{label}】是开关项，请输入 开/关（或 true/false）。"

    if kind == "integer":
        try:
            num = int(val_str)
        except ValueError:
            return None, f"❌ 【{label}】需要整数值，收到「{val_str}」。"
        lo_int = _as_int(field.get("minimum"))
        hi_int = _as_int(field.get("maximum"))
        if lo_int is not None and num < lo_int:
            return None, f"❌ 【{label}】不能小于 {lo_int}。"
        if hi_int is not None and num > hi_int:
            return None, f"❌ 【{label}】不能大于 {hi_int}。"
        return num, ""

    if kind == "number":
        try:
            num_f = float(val_str)
        except ValueError:
            return None, f"❌ 【{label}】需要数字值，收到「{val_str}」。"
        lo_f = _as_float(field.get("minimum"))
        hi_f = _as_float(field.get("maximum"))
        if lo_f is not None and num_f < lo_f:
            return None, f"❌ 【{label}】不能小于 {lo_f}。"
        if hi_f is not None and num_f > hi_f:
            return None, f"❌ 【{label}】不能大于 {hi_f}。"
        return num_f, ""

    if kind == "select" and options:
        if val_str.isdigit():
            idx = int(val_str) - 1
            if 0 <= idx < len(options):
                return options[idx].get("value"), ""
        low = val_str.lower()
        for opt in options:
            if str(opt.get("label") or "").lower() == low or str(opt.get("value") or "").lower() == low:
                return opt.get("value"), ""
        partial = [
            opt
            for opt in options
            if low in str(opt.get("label") or "").lower() or low in str(opt.get("value") or "").lower()
        ]
        if len(partial) == 1:
            return partial[0].get("value"), ""
        avail = " / ".join(str(o.get("label") or o.get("value") or "") for o in options)
        return None, f"❌ 【{label}】的值「{val_str}」无效，可选：{avail}"

    if kind == "multi_selection":
        if val_str.lower() in {"空", "无", "清空", "none", "[]"}:
            return [], ""
        raw_items = [x.strip() for x in re.split(r"[,，、/+]+", val_str) if x.strip()]
        if options:
            mapped: list[Any] = []
            for item in raw_items:
                low = item.lower()
                found: Any = None
                for opt in options:
                    if str(opt.get("label") or "").lower() == low or str(opt.get("value") or "").lower() == low:
                        found = opt.get("value")
                        break
                if found is None and item.isdigit():
                    idx = int(item) - 1
                    if 0 <= idx < len(options):
                        found = options[idx].get("value")
                mapped.append(found if found is not None else item)
            return mapped, ""
        return raw_items, ""

    if kind == "list":
        if val_str.lower() in {"空", "无", "清空", "none", "[]"}:
            return [], ""
        return [x.strip() for x in re.split(r"[,，、]+", val_str) if x.strip()], ""

    return val_str, ""


def parse_modify_config_args(rest: str) -> tuple[str, str, str]:
    """Parse `<field> <value>`, `<task> <field> <value>`, or `[task] <field>=<value>`."""
    cleaned = rest.strip()
    if not cleaned:
        return "", "", ""

    if "=" in cleaned:
        left, right = cleaned.split("=", 1)
        left_parts = left.strip().split()
        if len(left_parts) >= 2:
            return resolve_single_task_name(left_parts[0]), " ".join(left_parts[1:]), right.strip()
        return "DailyTask", left.strip(), right.strip()

    parts = cleaned.split()
    if len(parts) < 2:
        return "", "", ""
    if len(parts) == 2:
        return "DailyTask", parts[0], parts[1]
    return resolve_single_task_name(parts[0]), parts[1], " ".join(parts[2:])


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
            "⚠️ [已废弃] 旧版直连 OK-WW 适配器已进入废弃状态，建议迁移至 CloudGameManager 统一后端（在管理控制台可一键迁移绑定）。",
            f"🌊 OK-WW 云·鸣潮助手指令（前缀：{cmd}，可在后台配置修改，与其它云游戏共享排队）",
            f"• [仅私聊] {cmd}登录[别名] / {cmd}绑定[别名]：新增账号或校验登录态，发送一次性安全网页登录链接",
            f"• [仅私聊] {cmd}重新登录[别名] / {cmd}网页登录[别名]：强制使用全新会话打开网页重新登录（换手机号/重登用）",
            f"• {cmd}确认登录：手动同步校验当前网页登录状态（兜底指令）",
            f"• {cmd}用户列表[全部]：查看已绑定账号、登录态、任务与自动每日状态（主人可查全部）",
            f"• {cmd}切换<序号/别名> / {cmd}解绑<序号/别名>：切换当前账号或解除绑定",
            f"• {cmd}运行[序号/别名]：执行每日任务，完成后自动 @ 推送结果",
            f"• {cmd}单任务<任务名>[序号/别名]：执行单个任务（开放：每日任务 / 副本/大世界刷4C / 噩梦巢穴任务 / 刷共鸣者材料）",
            f"• {cmd}任务列表：查看当前开放的任务列表",
            f"• {cmd}任务配置[任务名/序号]：查看任务中文配置项与当前值（默认每日任务；任务完成后退出已锁定开启）",
            f"• {cmd}设置任务<任务1,任务2>[ 别名]：自定义账号日常运行任务（传 默认 恢复全局配置）",
            f"• {cmd}开启自动每日[序号/别名]：开启每天 {hour:02d}:{minute:02d} 按共享队列自动每日",
            f"• {cmd}关闭自动每日[序号/别名] / {cmd}自动每日列表：关闭或查看自动每日队列",
            f"• {cmd}状态 / {cmd}停止 / {cmd}取消排队：查看状态、停止 OK-WW 任务或取消 OK-WW 排队（跨游戏强停请使用 cg强停）",
            f"• {cmd}截图：查看当前实时画面（仅主人或当前正在执行任务的用户可用）",
            f"• [仅主人] {cmd}修改配置 / {cmd}开启 / {cmd}关闭 / {cmd}重置配置：修改全局共享任务配置",
            f"• [仅主人] {cmd}测试 / {cmd}日志[条数] / {cmd}配置[名]：检测服务端连通性、查看日志与配置",
            f"• [仅主人] {cmd}进入游戏 / {cmd}重启浏览器 / {cmd}关闭浏览器 / {cmd}立即自动每日：云游戏控制",
        ]
    )


async def _register_auto_daily_subscribe(ev: Event, account: OKWWBoundAccount) -> str:
    sub_name = _auto_daily_sub_name(account.account_tag)
    return await upsert_auto_daily_subscribe(
        ev,
        sub_name=sub_name,
        uid=account.account_tag,
        extra_message=account.alias,
        gs_subscribe=gs_subscribe,
        subscribe_model=Subscribe,
        logger_tag="OK-WW",
    )


async def _migrate_auto_daily_subscribe(
    _user_id: str,
    old_tag: str,
    account: OKWWBoundAccount,
) -> bool:
    return await migrate_auto_daily_subscribe(
        old_sub_name=_auto_daily_sub_name(old_tag),
        old_uid=old_tag,
        new_sub_name=_auto_daily_sub_name(account.account_tag),
        new_uid=account.account_tag,
        extra_message=account.alias,
        gs_subscribe=gs_subscribe,
        subscribe_model=Subscribe,
        logger_tag="OK-WW",
    )


async def _remove_auto_daily_subscribe(ev: Event, account: OKWWBoundAccount) -> None:
    sub_name = _auto_daily_sub_name(account.account_tag)
    with suppress(Exception):
        await gs_subscribe.delete_subscribe("single", sub_name, ev, uid=account.account_tag)


async def _resolve_auto_daily_sender(user_id: str, account: OKWWBoundAccount) -> SendFunc | None:
    sub_name = _auto_daily_sub_name(account.account_tag)
    return await resolve_auto_daily_subscribe_sender(
        sub_name=sub_name,
        uid=account.account_tag,
        user_id=user_id,
        game_task_prefix=_AUTO_DAILY_SUB_PREFIX,
        gs_subscribe=gs_subscribe,
        subscribe_model=Subscribe,
        logger_tag="OK-WW",
        account_alias=account.alias,
    )


_SESSION_MANAGER.on_account_tag_rotated = _migrate_auto_daily_subscribe


_OKWW_AUTO_DAILY_JOB_ID = "cloudgameuid_okww_auto_daily"
_SCHEDULED_OKWW_TIME: tuple[int, int] = (_AUTO_DAILY_HOUR, _AUTO_DAILY_MINUTE)
_AUTO_DAILY_LOCK = asyncio.Lock()


def sync_okww_auto_daily_schedule() -> tuple[int, int]:
    """Keep APScheduler trigger aligned with OKWWAutoDailyTime in WebConsole config."""
    global _SCHEDULED_OKWW_TIME
    hour, minute = get_okww_auto_daily_time()
    if (hour, minute) != _SCHEDULED_OKWW_TIME:
        reschedule = getattr(scheduler, "reschedule_job", None)
        if callable(reschedule):
            with suppress(Exception):
                reschedule(_OKWW_AUTO_DAILY_JOB_ID, trigger="cron", hour=hour, minute=minute)
                logger.info(
                    f"[OK-WW] 已同步更新自动每日定时计划为每天 {hour:02d}:{minute:02d}"
                )
        _SCHEDULED_OKWW_TIME = (hour, minute)
    return hour, minute


async def run_scheduled_auto_daily() -> list[str]:
    logger.info("[OK-WW] 开始将定时自动每日账号推入全局共享队列")
    try:
        client = _build_client()
    except OKWWClientError as exc:
        logger.warning(f"[OK-WW] 跳过定时自动每日: {exc.message}")
        return [f"❌ {exc.message}"]
    summaries = await _SESSION_MANAGER.enqueue_auto_daily_queue(
        client,
        default_tasks=get_okww_default_tasks(),
        cmd_prefix=_cmd_prefix(),
        poll_interval=get_okww_poll_interval(),
        send_resolver=_resolve_auto_daily_sender,
        task_timeout=get_okww_task_timeout_seconds(),
    )
    logger.info("[OK-WW] 定时自动每日入队结果: " + " | ".join(summaries))
    return summaries


@scheduler.scheduled_job(
    "cron",
    hour=_AUTO_DAILY_HOUR,
    minute=_AUTO_DAILY_MINUTE,
    id=_OKWW_AUTO_DAILY_JOB_ID,
    name="cloudgameuid_okww_auto_daily_job",
    replace_existing=True,
    misfire_grace_time=300,
)
async def cloudgameuid_okww_auto_daily_job() -> None:
    if not is_legacy_okww_active():
        return
    if _AUTO_DAILY_LOCK.locked():
        logger.warning("[OK-WW] 上一次定时自动每日入队尚未完成，跳过本次重入")
        return
    async with _AUTO_DAILY_LOCK:
        try:
            await run_scheduled_auto_daily()
        except Exception as exc:
            logger.exception(f"[OK-WW] 定时自动每日任务执行异常: {exc}")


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
        await bot.send(f"📭 你还没有绑定云·鸣潮账号，请私聊机器人发送 {cmd}登录 获取安全网页链接登录。")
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
            game_id=GAME_ID,
        )
        await bot.send(msg)
        return True

    if action == "users":
        await _handle_users(bot, ev, rest, cmd)
        return True

    if action == "switch":
        if not rest:
            await bot.send(f"用法：{cmd}切换<序号/别名>（例：{cmd}切换1）")
            return True
        switched = _BINDING_STORE.switch_account(user_id, rest)
        if switched is None:
            await bot.send(f"❌ 未找到已绑定账号「{rest}」，请先发送 {cmd}用户列表 查看。")
            return True
        await bot.send(f"✅ 已切换当前 OK-WW 账号为【{switched.alias}】（标签：{switched.account_tag}）。")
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
        await bot.send(f"✅ 已解绑 OK-WW 账号【{removed.alias}】（{removed.account_tag}）。")
        return True

    if action == "set_tasks":
        if not rest:
            await bot.send(
                f"用法：{cmd}设置任务<任务1,任务2>[ 序号/别名]\n"
                f"例：{cmd}设置任务每日,刷4C 或 {cmd}设置任务默认\n"
                f"当前开放任务：{_allowed_tasks_hint()}"
            )
            return True
        parts = rest.split(maxsplit=1)
        raw_tasks = parts[0].strip()
        selector = parts[1].strip() if len(parts) > 1 else None
        if raw_tasks in {"默认", "default", "清空", "reset"}:
            parsed_tasks: list[str] = []
        else:
            items = [item.strip() for item in re.split(r"[,，、/+]+", raw_tasks) if item.strip()]
            parsed_tasks = []
            for item in items:
                resolved = resolve_allowed_task_name(item, allow_index=True)
                if resolved is None:
                    await bot.send(
                        f"❌ 不支持的任务「{item}」。\n当前仅开放以下 4 个任务：{_allowed_tasks_hint()}"
                    )
                    return True
                if resolved not in parsed_tasks:
                    parsed_tasks.append(resolved)
        updated = _BINDING_STORE.set_tasks(user_id, selector, parsed_tasks)
        if updated is None:
            await bot.send(f"❌ 未找到已绑定账号，请私聊机器人发送 {cmd}登录 绑定账号。")
            return True
        shown = "、".join(format_task_label(t) for t in (updated.tasks or get_okww_default_tasks()))
        await bot.send(f"✅ 已设置账号【{updated.alias}】的日常运行任务为：{shown}")
        return True

    if action == "auto_daily_off":
        target, status_code = _BINDING_STORE.set_auto_daily(user_id, rest or None, enabled=False)
        if target is None or status_code == "not_found":
            await bot.send(f"❌ 未找到已绑定账号，请先发送 {cmd}用户列表 查看。")
            return True
        await _remove_auto_daily_subscribe(ev, target)
        await bot.send(f"✅ 已关闭 OK-WW 账号【{target.alias}】的自动每日任务。")
        return True

    if action == "auto_daily_list":
        hour, minute = sync_okww_auto_daily_schedule()
        queue = _BINDING_STORE.list_auto_daily_queue(only_valid_session=False)
        if not queue:
            await bot.send(f"📭 当前 OK-WW 自动每日队列为空（每天 {hour:02d}:{minute:02d} 入队执行）。")
            return True
        owner = is_bot_owner(user_pm)
        lines = [f"⏰ OK-WW 自动每日队列（每天 {hour:02d}:{minute:02d} 推入全局共享队列）："]
        for idx, (qq, acc) in enumerate(queue, start=1):
            state = "✅登录态有效" if acc.session_valid else "⚠️需重登(将跳过)"
            shown_qq = qq if (owner or qq == user_id) else mask_user_id(qq)
            lines.append(f"{idx}. QQ {shown_qq} | {acc.alias} | {state}")
        await bot.send("\n".join(lines))
        return True

    return False


async def _handle_task_config_action(
    bot: Bot,
    client: OKWWClient,
    action: str,
    rest: str,
    *,
    cmd: str,
    user_pm: int | None,
) -> bool:
    if action == "task_config":
        tokens = rest.split()
        show_all = False
        if tokens and tokens[-1].lower() in {"全部", "all"}:
            show_all = True
            tokens = tokens[:-1]
        raw_task = " ".join(tokens).strip()
        if raw_task:
            task_id = resolve_allowed_task_name(raw_task, allow_index=True)
            if task_id is None:
                await bot.send(f"❌ 当前仅开放以下 4 个任务的配置：{_allowed_tasks_hint()}")
                return True
        else:
            task_id = DAILY_TASK_ID
        try:
            detail = await client.ensure_task_config_policy(
                task_id,
                allow_default_additional_upgrade=not _BINDING_STORE.is_daily_additional_customized(),
            )
        except TypeError:
            detail = await client.ensure_task_config_policy(task_id)
        await bot.send(format_task_config_detail_text(detail, cmd, show_all=show_all))
        return True

    if action in {"task_config_on", "task_config_off"}:
        if not is_bot_owner(user_pm):
            await bot.send("❌ OK-WW 任务配置为全局共享配置，仅 Bot 主人可修改。")
            return True
        enabled = action == "task_config_on"
        verb = "开启" if enabled else "关闭"
        parts = rest.split(maxsplit=1)
        if not parts or not parts[0].strip():
            await bot.send(
                f"用法：{cmd}{verb}<序号/项名> 或 {cmd}{verb} <任务名/序号> <序号/项名>\n"
                f"例：{cmd}{verb}5 / {cmd}{verb} 刷4C 7 / {cmd}{verb} 刷共鸣者材料 1"
            )
            return True
        if len(parts) == 1:
            task_id, field_sel = DAILY_TASK_ID, parts[0].strip()
        else:
            resolved_task = resolve_allowed_task_name(parts[0], allow_index=True)
            if resolved_task is None:
                await bot.send(
                    f"❌ 不支持的任务「{parts[0]}」。\n当前仅开放以下 4 个任务：{_allowed_tasks_hint()}"
                )
                return True
            task_id, field_sel = resolved_task, parts[1].strip()
        detail = await client.ensure_task_config_policy(task_id)
        fields = [f for f in (detail.get("fields") or []) if isinstance(f, dict)]
        field, err = resolve_config_field(fields, field_sel)
        if err or field is None:
            await bot.send(err)
            return True
        field_key = str(field.get("key") or "")
        label = str(field.get("label") or field_key or "")
        if field_key in LOCKED_TASK_FIELD_KEYS:
            await bot.send(f"🔒 【{label}】已锁定为默认勾选，不可更改。")
            return True
        if str(field.get("kind") or "") != "boolean":
            await bot.send(
                f"❌ 【{label}】不是布尔开关项，请使用：{cmd}修改配置 {detail.get('class_name') or task_id} {field_sel} <值>"
            )
            return True
        _, updated = await client.update_task_config(
            str(detail.get("class_name") or task_id),
            {field_key: enabled},
        )
        tname = str(updated.get("name") or updated.get("class_name") or task_id)
        await bot.send(
            f"✅ 已为【{tname}】{verb}【{label}】。\n发送 {cmd}任务配置 {updated.get('class_name') or ''} 可查看最新配置。"
        )
        return True

    if action == "task_config_set":
        if not is_bot_owner(user_pm):
            await bot.send("❌ OK-WW 任务配置为全局共享配置，仅 Bot 主人可修改。")
            return True
        raw_task_id, field_sel, raw_val = parse_modify_config_args(rest)
        if not raw_task_id or not field_sel:
            await bot.send(
                f"用法：{cmd}修改配置 [任务名/序号] <项序号/项名> <新值>\n"
                f"例：{cmd}修改配置 2 3 / {cmd}修改配置 刷4C 4 10 / {cmd}修改配置 刷第几个无音区=3"
            )
            return True
        task_id = resolve_allowed_task_name(raw_task_id, allow_index=True)
        if task_id is None:
            await bot.send(
                f"❌ 不支持的任务「{raw_task_id}」。\n当前仅开放以下 4 个任务：{_allowed_tasks_hint()}"
            )
            return True
        detail = await client.ensure_task_config_policy(task_id)
        fields = [f for f in (detail.get("fields") or []) if isinstance(f, dict)]
        field, err = resolve_config_field(fields, field_sel)
        if err or field is None:
            await bot.send(err)
            return True
        field_key = str(field.get("key") or "")
        if field_key in LOCKED_TASK_FIELD_KEYS:
            label = str(field.get("label") or field_key or "")
            await bot.send(f"🔒 【{label}】已锁定为默认勾选，不可更改。")
            return True
        parsed_val, val_err = parse_config_field_value(field, raw_val)
        if val_err:
            await bot.send(val_err)
            return True
        _, updated = await client.update_task_config(
            str(detail.get("class_name") or task_id),
            {field_key: parsed_val},
        )
        if (str(detail.get("class_name") or task_id) == DAILY_TASK_ID) and (
            field_key == DAILY_ADDITIONAL_TASKS_KEY
        ):
            _BINDING_STORE.set_daily_additional_customized(True)
        updated_fields = [f for f in (updated.get("fields") or []) if isinstance(f, dict)]
        new_field = next((f for f in updated_fields if f.get("key") == field.get("key")), field)
        label = str(new_field.get("label") or field.get("key") or "")
        shown_val = _display_field_value(new_field)
        tname = str(updated.get("name") or updated.get("class_name") or task_id)
        await bot.send(
            f"✅ 已保存【{tname}】配置：\n• {label} = {shown_val}\n发送 {cmd}任务配置 {updated.get('class_name') or ''} 可查看完整配置。"
        )
        return True

    if action == "task_config_reset":
        if not is_bot_owner(user_pm):
            await bot.send("❌ OK-WW 任务配置为全局共享配置，仅 Bot 主人可重置。")
            return True
        if rest.strip():
            task_id = resolve_allowed_task_name(rest.strip(), allow_index=True)
            if task_id is None:
                await bot.send(
                    f"❌ 不支持的任务「{rest.strip()}」。\n当前仅开放以下 4 个任务：{_allowed_tasks_hint()}"
                )
                return True
        else:
            task_id = DAILY_TASK_ID
        msg, updated = await client.reset_task_config(task_id)
        if task_id == DAILY_TASK_ID:
            _BINDING_STORE.set_daily_additional_customized(False)
        tname = str(updated.get("name") or updated.get("class_name") or task_id)
        extra = (
            "（已保持默认附加检测每周乐园、自动刷所有梦魇巢穴，任务完成后退出已锁定开启）"
            if task_id == DAILY_TASK_ID
            else "（任务完成后退出已锁定开启）"
        )
        await bot.send(f"🔄 {msg or f'已重置任务配置：{tname}'}{extra}。")
        return True

    return False


async def _handle_admin_action(
    bot: Bot,
    client: OKWWClient,
    action: str,
    rest: str,
    *,
    cmd: str,
    user_id: str,
    user_pm: int | None,
) -> bool:
    if action == "auto_daily_now":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可手动触发 OK-WW 自动每日队列。")
            return True
        summaries = await run_scheduled_auto_daily()
        await bot.send("🌅 已将 OK-WW 自动每日账号加入全局共享队列：\n" + "\n".join(summaries))
        return True

    if action == "test":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可使用 OK-WW 服务端连通性测试。")
            return True
        ok, auth_msg = await client.check_auth()
        if not ok:
            await bot.send(f"❌ OK-WW 鉴权失败：{auth_msg}")
            return True
        info = await client.get_system_info()
        ver = info.get("plugin_version") or "未知"
        plat = info.get("platform") or "未知"
        raw_cloud = info.get("cloud")
        cloud: dict[str, Any] = raw_cloud if isinstance(raw_cloud, dict) else {}
        cloud_state = cloud.get("state") or "unknown"
        await bot.send(
            f"✅ OK-WW 服务端连接正常！\n"
            f"🌐 地址：{client.base_url}\n"
            f"📦 插件版本：{ver} | 系统：{plat}\n"
            f"☁️ 云游戏状态：{cloud_state}"
        )
        return True

    if action == "configs":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可使用 OK-WW 配置指令。")
            return True
        if rest:
            cfg = await client.get_config(rest.strip())
            preview = json.dumps(cfg, ensure_ascii=False, indent=2)
            if len(preview) > 1500:
                preview = preview[:1500] + "\n...（已截断）"
            await bot.send(f"⚙️ OK-WW 配置【{rest.strip()}】：\n{preview}")
            return True
        configs = await client.list_configs()
        if not configs:
            await bot.send("📁 OK-WW 服务端暂无配置文件。")
            return True
        await bot.send("📁 OK-WW 服务端配置列表：\n" + "\n".join(f"• {name}" for name in configs))
        return True

    if action == "logs":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可查看 OK-WW 服务端日志。")
            return True
        limit = 15
        if rest:
            if rest.isdigit():
                limit = max(1, min(int(rest), 50))
            else:
                await bot.send(f"用法：{cmd}日志[条数(1-50)]（例：{cmd}日志20）")
                return True
        logs = await client.get_logs(limit)
        if not logs:
            await bot.send("📋 OK-WW 服务端暂无日志。")
            return True
        await bot.send(f"📋 OK-WW 最近 {len(logs)} 条日志：\n" + "\n".join(logs))
        return True

    if action == "enter_game":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可使用 OK-WW 浏览器控制指令。")
            return True
        acc = _BINDING_STORE.resolve_account(user_id, rest or None)
        tag = acc.account_tag if acc else "default"
        await bot.send("☁️ 正在尝试点击进入云·鸣潮游戏（如遇排队请稍候）...")
        ok, msg, data = await client.enter_game(account_tag=tag, timeout=90.0)
        state = data.get("state") or ""
        icon = "✅" if ok else "⚠️"
        await bot.send(f"{icon} {msg or '操作完成'}{f' ({state})' if state else ''}")
        return True

    if action == "restart_browser":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可重启 OK-WW 无头浏览器。")
            return True
        st = await client.restart_browser()
        await bot.send(f"🔄 已重启 OK-WW 无头浏览器，当前状态：{st.state}")
        return True

    if action == "stop_browser":
        if not is_bot_owner(user_pm):
            await bot.send("❌ 仅 Bot 主人可直接关闭 OK-WW 无头浏览器。")
            return True
        st = await client.stop_browser()
        await bot.send(f"⏹️ 已关闭 OK-WW 无头浏览器，当前状态：{st.state}")
        return True

    return False


async def _handle_runtime_action(
    bot: Bot,
    ev: Event,
    client: OKWWClient,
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
                await bot.send(f"❌ 你还没有绑定账号，请私聊机器人发送 {cmd}登录 完成登录。")
            return
        if not account.session_valid:
            await bot.send(
                f"❌ 账号【{account.alias}】当前没有有效的云·鸣潮登录态，无法开启自动每日。\n"
                f"请私聊机器人发送 {cmd}登录{account.alias} 完成网页登录后再开启。"
            )
            return
        target, _ = _BINDING_STORE.set_auto_daily(user_id, account.alias, enabled=True)
        if target is None:
            await bot.send("❌ 开启自动每日失败，请稍后重试。")
            return
        push_target = await _register_auto_daily_subscribe(ev, target)
        hour, minute = sync_okww_auto_daily_schedule()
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
            f"📬 推送位置：{push_target}\n"
            f"关闭请发送：{cmd}关闭自动每日{target.alias}"
        )
        return

    if action == "tasks":
        tasks = await client.list_tasks()
        if not tasks:
            await bot.send("📭 OK-WW 服务端暂未返回可用任务列表。")
            return
        await bot.send(format_tasks_list_text(tasks, cmd))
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

    if action == "confirm_login":
        reply = await _SESSION_MANAGER.confirm_web_login(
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
            await bot.send("❌ 仅 Bot 主人或当前正在执行任务的用户可使用 OK-WW 截图指令。")
            return
        image_bytes = await client.get_screenshot()
        await bot.send(image_bytes)
        return

    if action in {"login", "relogin"}:
        is_group = getattr(ev, "user_type", "group") == "group" or bool(getattr(ev, "group_id", None))
        if is_group:
            await bot.send(
                f"🔒 为防止一次性登录链接在群聊泄露或被他人劫持，请私聊机器人发起登录（发送 {cmd}登录）。"
            )
            return
        login_base_url = resolve_login_base_url(get_okww_login_url())
        if not login_base_url:
            await bot.send(
                "❌ 未配置 OK-WW 网页登录域名（OKWWLoginUrl），为防止明文传输手机号与验证码，"
                "已拒绝回退明文 HTTP。请联系管理员在插件配置中填写 HTTPS 反代地址（如 https://bot.example.com）。"
            )
            return
        sender = make_session_sender(bot, ev, logger_tag="OK-WW")
        reply = await _SESSION_MANAGER.start_web_login(
            client,
            user_id=user_id,
            user_pm=user_pm,
            requested_alias=rest or None,
            send=sender,
            cmd_prefix=cmd,
            login_base_url=login_base_url,
            login_ttl=get_okww_login_ttl(),
            forward=get_okww_login_forward(),
            use_qr=get_okww_login_qr(),
            is_group=False,
            bot_id=str(getattr(ev, "bot_id", "") or ""),
            temp_dir=TEMP_PATH,
            force_web_login=(action == "relogin"),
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
        raw_task_name, selector = parse_single_task_args(rest)
        if not raw_task_name:
            await bot.send(
                f"用法：{cmd}单任务<任务名>[序号/别名]（例：{cmd}单任务刷4C / {cmd}单任务DailyTask）\n"
                f"当前仅开放以下 4 个任务：{_allowed_tasks_hint()}"
            )
            return
        task_name = resolve_allowed_task_name(raw_task_name, allow_index=True)
        if task_name is None:
            await bot.send(
                f"❌ 不支持的单任务「{raw_task_name}」。\n当前仅开放以下 4 个任务：{_allowed_tasks_hint()}"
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


async def handle_okww_command(bot: Bot, ev: Event, action: str, rest: str) -> None:
    cmd = _cmd_prefix()
    user_id = str(ev.user_id)
    user_pm = getattr(ev, "user_pm", 6)

    if await _handle_local_action(
        bot, ev, action, rest, cmd=cmd, user_id=user_id, user_pm=user_pm
    ):
        return

    try:
        client = _build_client()
    except OKWWClientError as exc:
        await bot.send(f"❌ {exc.message}")
        return

    try:
        if await _handle_task_config_action(bot, client, action, rest, cmd=cmd, user_pm=user_pm):
            return
        if await _handle_admin_action(
            bot, client, action, rest, cmd=cmd, user_id=user_id, user_pm=user_pm
        ):
            return
        await _handle_runtime_action(
            bot, ev, client, action, rest, cmd=cmd, user_id=user_id, user_pm=user_pm
        )
    except OKWWMaintenanceError as err:
        logger.warning(f"[OK-WW] 服务器维护中: {err.detail}")
        await bot.send(f"🚧 云·鸣潮服务器维护中：{err.detail}")
    except OKWWClientError as exc:
        logger.warning(f"[OK-WW] 指令 {action} 请求失败: {exc.message}")
        await bot.send(f"❌ {exc.message}")


def _extract_raw_text(ev: Event) -> str:
    regex_dict = getattr(ev, "regex_dict", None)
    if isinstance(regex_dict, dict):
        raw = str(regex_dict.get("raw") or "")
        if raw:
            return raw
    return str(getattr(ev, "raw_text", "") or getattr(ev, "text", "") or "")


_OKWW_INITIAL_TRIGGER = get_okww_trigger()
_OKWW_USER_PATTERN = build_command_regex(
    (_OKWW_INITIAL_TRIGGER,),
    [k for k in _USER_SUBCOMMAND_ALIASES if k],
    allow_bare_triggers=(_OKWW_INITIAL_TRIGGER,),
    exclude_subcommands=[*_LOGIN_SUBCOMMAND_ALIASES.keys(), *_ADMIN_SUBCOMMAND_ALIASES.keys()],
)
_OKWW_LOGIN_PATTERN = build_command_regex(
    (_OKWW_INITIAL_TRIGGER,),
    list(_LOGIN_SUBCOMMAND_ALIASES.keys()),
    exclude_subcommands=[k for k in _USER_SUBCOMMAND_ALIASES if k],
)
_OKWW_ADMIN_PATTERN = build_command_regex(
    (_OKWW_INITIAL_TRIGGER,),
    list(_ADMIN_SUBCOMMAND_ALIASES.keys()),
    exclude_subcommands=[k for k in _USER_SUBCOMMAND_ALIASES if k] + list(_LOGIN_SUBCOMMAND_ALIASES.keys()),
)


@sv_okww.on_regex(_OKWW_USER_PATTERN, block=False)
async def okww_dispatch(bot: Bot, ev: Event) -> None:
    if not is_legacy_okww_active():
        return
    matched, action, rest = parse_okww_command(_extract_raw_text(ev), get_okww_trigger())
    if not matched or action not in _USER_ACTIONS:
        return
    await handle_okww_command(bot, ev, action, rest)


@sv_okww_login.on_regex(_OKWW_LOGIN_PATTERN, block=False)
async def okww_login_dispatch(bot: Bot, ev: Event) -> None:
    if not is_legacy_okww_active():
        return
    matched, action, rest = parse_okww_command(_extract_raw_text(ev), get_okww_trigger())
    if not matched or action not in _LOGIN_ACTIONS:
        return
    await handle_okww_command(bot, ev, action, rest)


@sv_okww_login_group_hint.on_regex(_OKWW_LOGIN_PATTERN, block=False)
async def okww_login_group_hint(bot: Bot, ev: Event) -> None:
    if not is_legacy_okww_active():
        return
    matched, action, _ = parse_okww_command(_extract_raw_text(ev), get_okww_trigger())
    if not matched or action not in _LOGIN_ACTIONS:
        return
    cmd = _cmd_prefix()
    await bot.send(
        f"🔒 为防止一次性登录链接在群聊泄露或被他人劫持，请私聊机器人发起登录（发送 {cmd}登录）。"
    )


@sv_okww_admin.on_regex(_OKWW_ADMIN_PATTERN, block=False)
async def okww_admin_dispatch(bot: Bot, ev: Event) -> None:
    if not is_legacy_okww_active():
        return
    matched, action, rest = parse_okww_command(_extract_raw_text(ev), get_okww_trigger())
    if not matched or action not in _ADMIN_ACTIONS:
        return
    await handle_okww_command(bot, ev, action, rest)


if is_legacy_okww_active():
    logger.warning(
        "[CloudGameUID] 旧版直连 OK-WW 适配器处于废弃状态（已检测到 OKWWServerUrl 或启用兼容开关），"
        "请尽快迁移至 CloudGameManager 统一后端。"
    )
