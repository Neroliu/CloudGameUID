from __future__ import annotations

import math

from gsuid_core.utils.plugins_config.gs_config import StringConfig

from .config_default import CONFIG_DEFAULT
from ..utils.resource.RESOURCE_PATH import CONFIG_PATH

cgconfig = StringConfig(
    "CloudGameUID",
    CONFIG_PATH,
    CONFIG_DEFAULT,
)


def _get_positive_float(key: str, default: float, minimum: float) -> float:
    raw = cgconfig.get_config(key).data
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
    else:
        try:
            value = float(str(raw).strip())
        except ValueError:
            return default
    if not math.isfinite(value):
        return default
    return max(minimum, value)


def _get_time_pair(key: str, default_hour: int, default_minute: int) -> tuple[int, int]:
    raw = cgconfig.get_config(key).data
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        try:
            hour = int(str(raw[0]).strip())
            minute = int(str(raw[1]).strip())
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour, minute
        except ValueError:
            pass
    return default_hour, default_minute


# ── 全局队列 ──


def get_cg_trigger() -> str:
    trigger = str(cgconfig.get_config("CGTrigger").data).strip()
    return trigger or "cg"


# ── SRA ──


def get_sra_server_url() -> str:
    return str(cgconfig.get_config("SRAServerUrl").data).strip().rstrip("/")


def get_sra_access_token() -> str:
    return str(cgconfig.get_config("SRAAccessToken").data).strip()


def get_sra_trigger() -> str:
    trigger = str(cgconfig.get_config("SRATrigger").data).strip()
    return trigger or "sra"


def get_sra_template_config() -> str:
    name = str(cgconfig.get_config("SRATemplateConfig").data).strip()
    return name or "Default"


def get_sra_poll_interval() -> float:
    return _get_positive_float("SRAPollInterval", 10.0, 2.0)


def get_sra_qr_poll_interval() -> float:
    return _get_positive_float("SRAQrPollInterval", 3.0, 1.0)


def get_sra_request_timeout() -> float:
    return _get_positive_float("SRARequestTimeout", 15.0, 3.0)


def get_sra_task_timeout_seconds() -> float:
    return _get_positive_float("SRATaskTimeoutMinutes", 30.0, 1.0) * 60.0


def get_sra_auto_daily_time() -> tuple[int, int]:
    return _get_time_pair("SRAAutoDailyTime", 6, 0)


# ── OK-WW ──


def get_okww_server_url() -> str:
    return str(cgconfig.get_config("OKWWServerUrl").data).strip().rstrip("/")


def get_okww_access_token() -> str:
    return str(cgconfig.get_config("OKWWAccessToken").data).strip()


def get_okww_trigger() -> str:
    trigger = str(cgconfig.get_config("OKWWTrigger").data).strip()
    return trigger or "okww"


def get_okww_login_url() -> str:
    return str(cgconfig.get_config("OKWWLoginUrl").data).strip().rstrip("/")


def get_okww_login_forward() -> bool:
    return bool(cgconfig.get_config("OKWWLoginForward").data)


def get_okww_login_qr() -> bool:
    return bool(cgconfig.get_config("OKWWLoginQR").data)


def get_okww_login_ttl() -> float:
    return min(1800.0, _get_positive_float("OKWWLoginTTL", 300.0, 60.0))


def get_okww_default_tasks() -> list[str]:
    raw = cgconfig.get_config("OKWWDefaultTasks").data
    if isinstance(raw, list):
        cleaned = [str(item).strip() for item in raw if str(item).strip()]
        if cleaned:
            return cleaned
    return ["DailyTask"]


def get_okww_poll_interval() -> float:
    return _get_positive_float("OKWWPollInterval", 10.0, 2.0)


def get_okww_request_timeout() -> float:
    return _get_positive_float("OKWWRequestTimeout", 30.0, 5.0)


def get_okww_task_timeout_seconds() -> float:
    return _get_positive_float("OKWWTaskTimeoutMinutes", 30.0, 1.0) * 60.0


def get_okww_auto_daily_time() -> tuple[int, int]:
    return _get_time_pair("OKWWAutoDailyTime", 4, 30)
