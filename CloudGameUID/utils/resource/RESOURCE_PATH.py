from __future__ import annotations

from pathlib import Path

from gsuid_core.data_store import get_res_path

MAIN_PATH: Path = get_res_path("CloudGameUID")
CONFIG_PATH: Path = MAIN_PATH / "config.json"
TEMP_PATH: Path = MAIN_PATH / "temp"
CGM_BINDINGS_PATH: Path = MAIN_PATH / "cgm_bindings.json"
CGM_SCHEDULES_PATH: Path = MAIN_PATH / "cgm_game_schedules.json"
CGM_SCHEMA_CACHE_PATH: Path = MAIN_PATH / "cgm_schema_cache.json"
CGM_PINS_PATH: Path = MAIN_PATH / "cgm_user_pins.json"
CGM_CHANNELS_PATH: Path = MAIN_PATH / "cgm_user_channels.json"
CGM_PROFILE_USAGE_PATH: Path = MAIN_PATH / "cgm_profile_usage.json"
OKWW_BINDINGS_PATH: Path = MAIN_PATH / "okww_bindings.json"
SRA_BINDINGS_PATH: Path = MAIN_PATH / "sra_bindings.json"


def init_dir() -> None:
    for path in (MAIN_PATH, TEMP_PATH):
        path.mkdir(parents=True, exist_ok=True)
    cleanup_temp_files()


def cleanup_temp_files() -> None:
    """Remove leftover temporary QR files inside TEMP_PATH."""
    if not TEMP_PATH.is_dir():
        return
    for pattern in ("okww_login_*.gif", "cgm_login_*.gif", "cgm_login_*.png"):
        for item in TEMP_PATH.glob(pattern):
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass


def _register_backup_hints() -> None:
    try:
        from gsuid_core.utils.backup.hints import register_backup_path
    except ImportError:
        return
    try:
        register_backup_path("CloudGameUID", CONFIG_PATH, "config", "CloudGameUID 插件配置")
        register_backup_path("CloudGameUID", CGM_BINDINGS_PATH, "user_data", "CloudGameManager 账号绑定与用户任务配置")
        register_backup_path("CloudGameUID", CGM_PINS_PATH, "user_data", "CloudGameManager 用户网页安全 4 位密码哈希")
        register_backup_path("CloudGameUID", CGM_SCHEDULES_PATH, "config", "CloudGameManager 各游戏每日调度与超时配置")
        register_backup_path("CloudGameUID", OKWW_BINDINGS_PATH, "user_data", "[已废弃] 旧版 OK-WW 账号绑定数据")
        register_backup_path("CloudGameUID", SRA_BINDINGS_PATH, "user_data", "[已废弃] 旧版 SRA 账号绑定数据")
        register_backup_path(
            "CloudGameUID",
            CGM_SCHEMA_CACHE_PATH,
            "regenerable",
            "CloudGameManager 游戏任务 Schema 缓存",
            default_selected=False,
        )
        register_backup_path(
            "CloudGameUID",
            TEMP_PATH,
            "regenerable",
            "CloudGameUID 临时缓存目录",
            default_selected=False,
        )
    except Exception as exc:
        from gsuid_core.logger import logger

        logger.debug(f"[CloudGameUID] 跳过备份路径注册: {exc}")


init_dir()
_register_backup_hints()
