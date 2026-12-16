from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from PIL import Image

from ..cloudgameuid_config.cg_config import (
    HELP_THEME_BLUE,
    HELP_THEME_RED,
    get_cg_help_theme,
    get_cg_trigger,
    get_okww_trigger,
    get_sra_trigger,
)
from ..version import CloudGameUID_version

HELP_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = HELP_DIR.parents[1]
HELP_DATA_PATH = HELP_DIR / "help.json"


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

_LAST_RENDERED_SIGNATURE: dict[int, tuple[str, str, str, str]] = {}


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


def _apply_custom_triggers(
    help_data: dict[str, Any],
    *,
    cg_trigger: str,
    sra_trigger: str,
    okww_trigger: str,
) -> dict[str, Any]:
    if cg_trigger == "cg" and sra_trigger == "sra" and okww_trigger == "okww":
        return help_data

    replacements = [
        (re.compile(r"(?<![A-Za-z0-9_])cg(?=[\u4e00-\u9fff/\[<\s]|$)"), cg_trigger),
        (re.compile(r"(?<![A-Za-z0-9_])sra(?=[\u4e00-\u9fff/\[<\s]|$)"), sra_trigger),
        (re.compile(r"(?<![A-Za-z0-9_])okww(?=[\u4e00-\u9fff/\[<\s]|$)"), okww_trigger),
    ]
    patched: dict[str, Any] = {}
    for cag_name, cag_val in help_data.items():
        new_items = []
        for item in cag_val.get("data", []):
            new_item = dict(item)
            eg = str(new_item.get("eg", ""))
            for pattern, repl in replacements:
                eg = pattern.sub(repl, eg)
            new_item["eg"] = eg
            new_items.append(new_item)
        new_cag = dict(cag_val)
        new_cag["data"] = new_items
        patched[cag_name] = new_cag
    return patched


def get_help_data() -> dict[str, Any]:
    raw = json.loads(HELP_DATA_PATH.read_text(encoding="utf-8"))
    return _apply_custom_triggers(
        raw,
        cg_trigger=get_cg_trigger(),
        sra_trigger=get_sra_trigger(),
        okww_trigger=get_okww_trigger(),
    )


async def get_help(
    pm: int = 6,
    *,
    theme: str | None = None,
    enable_cache: bool = True,
) -> bytes | str:
    from gsuid_core.help.draw_new_plugin_help import cache as help_cache, get_new_help

    spec = get_theme_spec(theme)
    cg_trig = get_cg_trigger()
    sra_trig = get_sra_trigger()
    okww_trig = get_okww_trigger()
    sig = (spec.key, cg_trig, sra_trig, okww_trig)

    # 主题或触发词在运行期切换后自动穿透缓存并重绘
    use_cache = enable_cache and _LAST_RENDERED_SIGNATURE.get(pm) == sig
    if not use_cache:
        help_cache.pop("CloudGameUID", None)

    plugin_icon_path = spec.plugin_icon_path
    if not plugin_icon_path.is_file():
        plugin_icon_path = PLUGIN_ROOT / "ICON.png"

    cag_bgs = [_load_rgba(spec.texture_dir / f"cag_bg_{i}.png") for i in range(4)]

    result = await get_new_help(
        plugin_name="CloudGameUID",
        plugin_info={f"v{CloudGameUID_version}": spec.version_badge_color},
        plugin_icon=_load_rgba(plugin_icon_path),
        plugin_help=get_help_data(),
        plugin_prefix="",
        help_mode="dark",
        banner_bg=_load_rgba(spec.texture_dir / "banner_bg.jpg"),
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
    "HELP_THEME_BLUE",
    "HELP_THEME_RED",
    "THEME_SPECS",
    "HelpThemeSpec",
    "get_help",
    "get_help_data",
    "get_theme_spec",
    "normalize_help_theme",
]
