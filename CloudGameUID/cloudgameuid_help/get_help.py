from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from ..cloudgameuid_config.cg_config import (
    HELP_THEME_BLUE,
    HELP_THEME_RED,
    get_cg_help_theme,
    get_cg_trigger,
    get_cgm_access_token,
    get_cgm_request_timeout,
    get_cgm_server_url,
    is_cgm_enabled,
)
from ..version import CloudGameUID_version

HELP_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = HELP_DIR.parents[1]
HELP_DATA_PATH = HELP_DIR / "help.json"

DEFAULT_GAME_ORDER: tuple[str, ...] = ("okww", "m7a", "okef", "oknte", "bgi", "zzz")
DEFAULT_GAME_TRIGGERS: tuple[str, ...] = ("okww", "m7a", "okef", "oknte", "bgi", "zod")
DEFAULT_GAME_TRIGGER_MAP: dict[str, str] = dict(zip(DEFAULT_GAME_ORDER, DEFAULT_GAME_TRIGGERS))
GAME_SHORT_NAMES: dict[str, str] = {
    "okww": "鸣潮",
    "m7a": "星铁",
    "okef": "终末地",
    "oknte": "异环",
    "bgi": "原神",
    "zzz": "绝区零",
}
_DEFAULT_GAME_TRIGGERS_STR = "/".join(DEFAULT_GAME_TRIGGERS)
_UNSET: Any = object()


@dataclass(frozen=True)
class HelpThemeSpec:
    key: str
    texture_dir: Path
    icon_dir: Path
    plugin_icon_path: Path
    version_badge_color: tuple[int, int, int]
    banner_title_color: tuple[int, int, int]
    banner_sub_color: tuple[int, int, int]
    cag_title_color: tuple[int, int, int]
    cag_sub_color: tuple[int, int, int]


THEME_SPECS: dict[str, HelpThemeSpec] = {
    HELP_THEME_RED: HelpThemeSpec(
        key=HELP_THEME_RED,
        texture_dir=HELP_DIR / "texture2d",
        icon_dir=HELP_DIR / "icon_path",
        plugin_icon_path=HELP_DIR / "texture2d" / "plugin_icon.png",
        version_badge_color=(196, 34, 50),
        banner_title_color=(246, 242, 240),
        banner_sub_color=(162, 156, 158),
        cag_title_color=(244, 240, 238),
        cag_sub_color=(152, 146, 148),
    ),
    HELP_THEME_BLUE: HelpThemeSpec(
        key=HELP_THEME_BLUE,
        texture_dir=HELP_DIR / "themes" / "blue" / "texture2d",
        icon_dir=HELP_DIR / "themes" / "blue" / "icon_path",
        plugin_icon_path=PLUGIN_ROOT / "ICON.png",
        version_badge_color=(22, 168, 148),
        banner_title_color=(246, 250, 255),
        banner_sub_color=(172, 206, 234),
        cag_title_color=(244, 249, 255),
        cag_sub_color=(158, 192, 222),
    ),
}

_LAST_RENDERED_SIGNATURE: dict[int, tuple[str, str, tuple[tuple[str, str, str], ...], bool]] = {}


def invalidate_help_cache() -> None:
    """Clear remembered render signatures so the next help call redraws fresh."""
    _LAST_RENDERED_SIGNATURE.clear()
    with suppress(Exception):
        from gsuid_core.help.draw_new_plugin_help import cache as help_cache

        help_cache.pop("CloudGameUID", None)


def normalize_help_theme(theme: str | None) -> str:
    if theme is None:
        return get_cg_help_theme()
    raw = str(theme).strip().lower()
    if raw in {"蓝紫", "blue", "purple", "v1"}:
        return HELP_THEME_BLUE
    return HELP_THEME_RED


def get_theme_spec(theme: str | None = None) -> HelpThemeSpec:
    resolved = normalize_help_theme(theme)
    return THEME_SPECS.get(resolved, THEME_SPECS[HELP_THEME_RED])


def _load_rgba(path: Path) -> Image.Image:
    with Image.open(path) as im:
        return im.convert("RGBA")


def _strip_cag_right_label(img: Image.Image) -> Image.Image:
    """Clear the baked legacy right-side game label inside cag_bg_1 while preserving borders."""
    cleaned = img.copy()
    w, h = cleaned.size
    if w >= 1500 and h >= 90:
        px = cleaned.load()
        for x in range(1250, min(1495, w)):
            for y in range(26, min(83, h)):
                px[x, y] = (0, 0, 0, 0)
    return cleaned


def _get_live_game_trigger_map() -> dict[str, str]:
    """Read live per-game shortcut triggers from CGMGameScheduleStore when available."""
    mapping = dict(DEFAULT_GAME_TRIGGER_MAP)
    try:
        from ..cloudgameuid_manager.schedules import (
            SUPPORTED_GAME_IDS,
            CGMGameScheduleStore,
        )
        from ..utils.resource.RESOURCE_PATH import CGM_SCHEDULES_PATH

        if CGM_SCHEDULES_PATH is not None:
            store = CGMGameScheduleStore(CGM_SCHEDULES_PATH)
            for gid in SUPPORTED_GAME_IDS:
                trig = (store.get(gid).trigger or "").strip()
                if trig:
                    mapping[gid] = trig
    except Exception:
        pass
    return mapping


def _get_live_game_entries(
    installed_game_ids: Sequence[str] | None = None,
) -> tuple[tuple[str, str, str], ...]:
    """Return ordered (game_id, trigger, short_name) tuples filtered by installed games when known."""
    trigger_map = _get_live_game_trigger_map()
    if installed_game_ids is None:
        ordered_ids: list[str] = list(DEFAULT_GAME_ORDER)
    else:
        installed_set = {str(g or "").strip().lower() for g in installed_game_ids if str(g or "").strip()}
        ordered_ids = [gid for gid in DEFAULT_GAME_ORDER if gid in installed_set]
        for gid in sorted(installed_set):
            if gid not in ordered_ids:
                ordered_ids.append(gid)

    return tuple(
        (
            gid,
            trigger_map.get(gid, gid),
            GAME_SHORT_NAMES.get(gid, gid.upper()),
        )
        for gid in ordered_ids
    )


async def _fetch_installed_game_ids() -> tuple[str, ...] | None:
    """Query CloudGameManager catalog for currently installed game IDs; returns None if unavailable."""
    if not is_cgm_enabled():
        return None
    try:
        from ..cloudgameuid_manager.client import CloudGameManagerClient

        client = CloudGameManagerClient(
            base_url=get_cgm_server_url(),
            access_token=get_cgm_access_token(),
            timeout=min(5.0, float(get_cgm_request_timeout() or 15.0)),
        )
        catalog = await client.list_catalog()
    except Exception:
        return None

    installed_set: set[str] = set()
    for item in catalog:
        if not isinstance(item, dict) or not item.get("installed"):
            continue
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        gid = str(spec.get("id") or "").strip().lower()
        if gid:
            installed_set.add(gid)

    ordered = [gid for gid in DEFAULT_GAME_ORDER if gid in installed_set]
    for gid in sorted(installed_set):
        if gid not in ordered:
            ordered.append(gid)
    return tuple(ordered)


def _format_banner_installed_text(
    entries: tuple[tuple[str, str, str], ...],
    *,
    installed_known: bool,
) -> str:
    if not installed_known:
        return f"已支持 {len(entries)} 款云游戏"
    if not entries:
        return "暂未安装云游戏"
    if len(entries) == 1:
        _, trig, name = entries[0]
        return f"{name} ({trig})"
    if len(entries) == 2:
        return f"{entries[0][2]} · {entries[1][2]}"
    return f"已安装 {len(entries)} 款云游戏"


def _load_banner_card_font(size: int = 22) -> Any:
    try:
        from gsuid_core.utils.fonts.fonts import core_font

        return core_font(size)
    except Exception:
        return ImageFont.load_default()


def _draw_banner_installed_summary(
    banner_bg: Image.Image,
    spec: HelpThemeSpec,
    entries: tuple[tuple[str, str, str], ...],
    *,
    installed_known: bool,
) -> Image.Image:
    """Draw the live installed-games summary onto the right-hand banner info card."""
    out = banner_bg.copy()
    w, h = out.size
    if w < 1200 or h < 720:
        return out

    draw = ImageDraw.Draw(out)
    text = _format_banner_installed_text(entries, installed_known=installed_known)
    font = _load_banner_card_font(22)

    if spec.key == HELP_THEME_BLUE:
        draw.rectangle([992, 672, 1195, 712], fill=(17, 28, 48, 255))
        draw.text((998, 689), text, fill=(240, 248, 255, 255), font=font, anchor="lm")
    else:
        draw.rectangle([985, 672, 1195, 712], fill=(21, 21, 23, 255))
        draw.text((988, 689), text, fill=(241, 239, 240, 255), font=font, anchor="lm")
    return out


def _apply_custom_triggers(
    help_data: dict[str, Any],
    *,
    cg_trigger: str,
    game_entries: tuple[tuple[str, str, str], ...],
    installed_known: bool = False,
    icon_dir: Path | None = None,
) -> dict[str, Any]:
    cg_pattern = re.compile(r"(?<![A-Za-z0-9_])cg(?=[\u4e00-\u9fff/\[<\s]|$)")

    patched: dict[str, Any] = {}
    for cag_name, cag_val in help_data.items():
        new_cag = dict(cag_val)
        desc = str(new_cag.get("desc", ""))
        if cag_name == "云游戏聚合":
            if installed_known and not game_entries:
                desc = f"暂未安装云游戏，请主人先发送 {cg_trigger}安装 <游戏>"
            else:
                triggers_str = "/".join(t for _, t, _ in game_entries)
                names_str = "/".join(n for _, _, n in game_entries)
                desc = f"<游戏> = {triggers_str} · {names_str}"
        elif cg_trigger != "cg":
            desc = cg_pattern.sub(cg_trigger, desc)
        new_cag["desc"] = desc

        new_items = []
        for item in cag_val.get("data", []):
            new_item = dict(item)
            eg = str(new_item.get("eg", ""))
            if cg_trigger != "cg":
                eg = cg_pattern.sub(cg_trigger, eg)
            new_item["eg"] = eg

            icon_name = str(new_item.pop("icon_name", "") or "").strip()
            if icon_dir is not None and icon_name and "icon" not in new_item:
                cand = icon_dir / f"{icon_name}.png"
                if cand.is_file():
                    new_item["icon"] = cand
            new_items.append(new_item)
        new_cag["data"] = new_items
        patched[cag_name] = new_cag
    return patched


def get_help_data(
    *,
    icon_dir: Path | None = None,
    installed_game_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    raw = json.loads(HELP_DATA_PATH.read_text(encoding="utf-8"))
    entries = _get_live_game_entries(installed_game_ids)
    return _apply_custom_triggers(
        raw,
        cg_trigger=get_cg_trigger(),
        game_entries=entries,
        installed_known=(installed_game_ids is not None),
        icon_dir=icon_dir,
    )


async def get_help(
    pm: int = 6,
    *,
    theme: str | None = None,
    enable_cache: bool = True,
    installed_game_ids: Sequence[str] | None | Any = _UNSET,
) -> bytes | str:
    from gsuid_core.help.draw_new_plugin_help import cache as help_cache, get_new_help

    spec = get_theme_spec(theme)
    cg_trig = get_cg_trigger()
    resolved_installed = (
        await _fetch_installed_game_ids()
        if installed_game_ids is _UNSET
        else (tuple(installed_game_ids) if installed_game_ids is not None else None)
    )
    installed_known = resolved_installed is not None
    entries = _get_live_game_entries(resolved_installed)
    sig = (spec.key, cg_trig, entries, installed_known)

    # 主题、触发词或已安装游戏集合变化后自动穿透缓存并重绘
    use_cache = enable_cache and _LAST_RENDERED_SIGNATURE.get(pm) == sig
    if not use_cache:
        help_cache.pop("CloudGameUID", None)

    plugin_icon_path = spec.plugin_icon_path
    if not plugin_icon_path.is_file():
        plugin_icon_path = PLUGIN_ROOT / "ICON.png"

    cag_bgs = [
        _load_rgba(spec.texture_dir / "cag_bg_0.png"),
        _strip_cag_right_label(_load_rgba(spec.texture_dir / "cag_bg_1.png")),
        _load_rgba(spec.texture_dir / "cag_bg_3.png"),
    ]
    banner_img = _draw_banner_installed_summary(
        _load_rgba(spec.texture_dir / "banner_bg.jpg"),
        spec,
        entries,
        installed_known=installed_known,
    )

    result = await get_new_help(
        plugin_name="CloudGameUID",
        plugin_info={f"v{CloudGameUID_version}": spec.version_badge_color},
        plugin_icon=_load_rgba(plugin_icon_path),
        plugin_help=get_help_data(
            icon_dir=spec.icon_dir,
            installed_game_ids=resolved_installed,
        ),
        plugin_prefix="",
        help_mode="dark",
        banner_bg=banner_img,
        banner_sub_text="多云游戏共享队列 · 每日任务自动化",
        help_bg=_load_rgba(spec.texture_dir / "bg.jpg"),
        cag_bg=cag_bgs,
        item_bg=_load_rgba(spec.texture_dir / "item.png"),
        icon_path=spec.icon_dir,
        column=3,
        enable_cache=use_cache,
        pm=pm,
        banner_title_color=spec.banner_title_color,
        banner_sub_color=spec.banner_sub_color,
        cag_title_color=spec.cag_title_color,
        cag_sub_color=spec.cag_sub_color,
    )
    _LAST_RENDERED_SIGNATURE[pm] = sig
    return result


__all__ = [
    "DEFAULT_GAME_ORDER",
    "DEFAULT_GAME_TRIGGERS",
    "GAME_SHORT_NAMES",
    "HELP_THEME_BLUE",
    "HELP_THEME_RED",
    "THEME_SPECS",
    "HelpThemeSpec",
    "get_help",
    "get_help_data",
    "get_theme_spec",
    "invalidate_help_cache",
    "normalize_help_theme",
]
