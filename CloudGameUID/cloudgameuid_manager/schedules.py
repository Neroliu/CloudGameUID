from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import threading
import time
from typing import Any

from ..utils.sender import sanitize_token

SUPPORTED_GAME_IDS: tuple[str, ...] = ("okww", "m7a", "okef", "oknte", "bgi", "zzz")

DEFAULT_GAME_METADATA: dict[str, dict[str, Any]] = {
    "okww": {
        "display_name": "鸣潮 (OK-WW)",
        "trigger": "okww",
        "auto_daily_enabled": True,
        "auto_daily_hour": 4,
        "auto_daily_minute": 30,
        "task_timeout_minutes": 30,
        "default_tasks": ["DailyTask"],
        "login_modes": ["phone_sms", "captcha"],
        "locked_task_fields": {"Exit After Task": True},
    },
    "m7a": {
        "display_name": "崩坏：星穹铁道 (M7A)",
        "trigger": "m7a",
        "auto_daily_enabled": True,
        "auto_daily_hour": 5,
        "auto_daily_minute": 0,
        "task_timeout_minutes": 30,
        "default_tasks": ["main"],
        "login_modes": ["qrcode", "phone_sms", "captcha"],
        "locked_task_fields": {},
    },
    "okef": {
        "display_name": "明日方舟：终末地 (OK-EF)",
        "trigger": "okef",
        "auto_daily_enabled": True,
        "auto_daily_hour": 5,
        "auto_daily_minute": 30,
        "task_timeout_minutes": 30,
        "default_tasks": ["DailyTask"],
        "login_modes": ["qrcode", "phone_sms", "password", "captcha"],
        "locked_task_fields": {"Exit After Task": True},
    },
    "oknte": {
        "display_name": "异环 (OK-NTE)",
        "trigger": "oknte",
        "auto_daily_enabled": True,
        "auto_daily_hour": 6,
        "auto_daily_minute": 0,
        "task_timeout_minutes": 30,
        "default_tasks": ["DailyRoutineTask"],
        "login_modes": ["wanmei_sms"],
        "locked_task_fields": {"Exit After Task": True},
    },
    "bgi": {
        "display_name": "原神 (BetterGI)",
        "trigger": "bgi",
        "auto_daily_enabled": True,
        "auto_daily_hour": 6,
        "auto_daily_minute": 30,
        "task_timeout_minutes": 45,
        "default_tasks": ["one_dragon"],
        "login_modes": ["qrcode", "text", "captcha"],
        "locked_task_fields": {},
    },
    "zzz": {
        "display_name": "绝区零 (OneDragon)",
        "trigger": "zod",
        "auto_daily_enabled": True,
        "auto_daily_hour": 7,
        "auto_daily_minute": 0,
        "task_timeout_minutes": 40,
        "default_tasks": ["one_dragon"],
        "login_modes": ["qrcode"],
        "locked_task_fields": {},
    },
}

GAME_ALIASES: dict[str, str] = {
    "okww": "okww",
    "ww": "okww",
    "鸣潮": "okww",
    "云鸣潮": "okww",
    "m7a": "m7a",
    "hsr": "m7a",
    "sr": "m7a",
    "星铁": "m7a",
    "崩铁": "m7a",
    "三月七": "m7a",
    "okef": "okef",
    "ef": "okef",
    "终末地": "okef",
    "云终末地": "okef",
    "oknte": "oknte",
    "nte": "oknte",
    "异环": "oknte",
    "云异环": "oknte",
    "bgi": "bgi",
    "ys": "bgi",
    "gi": "bgi",
    "原神": "bgi",
    "云原神": "bgi",
    "zzz": "zzz",
    "zod": "zzz",
    "nap": "zzz",
    "绝区零": "zzz",
    "云绝区零": "zzz",
    "绝区零一条龙": "zzz",
}

# Per-game personal daily/weekly task whitelist (only allowed tasks appear in user config & execute)
PERSONAL_TASK_WHITELIST: dict[str, tuple[str, ...]] = {
    "okww": (
        "DailyTask",
        "FarmEchoTask",
        "NightmareNestTask",
        "GardenTask",
    ),
    "m7a": (
        "main",
        "routine",
        "daily",
        "power",
        "universe",
        "divergent",
        "currencywars",
        "unknowable",
        "forgottenhall",
        "purefiction",
        "apocalyptic",
    ),
    "okef": (
        "DailyTask",
        "ActivityRewardTask",
    ),
    "oknte": (
        "DailyRoutineTask",
        "AnomalyTask",
        "AnomalyHunter",
        "AnomalyPilgrimage",
    ),
    "bgi": (
        "one_dragon",
        "claim_daily_rewards",
    ),
    "zzz": (
        "one_dragon",
        "daily_signin",
        "random_play",
        "coffee",
        "charge_plan",
        "engagement_reward",
        "city_fund",
        "ridu_weekly",
        "notorious_hunt",
        "lost_void",
        "suibian_temple",
        "shiyu_defense",
        "intel_board",
        "drive_disc_dismantle",
        "email",
        "redemption_code",
    ),
}

PERSONAL_TASK_PREFIX_WHITELIST: dict[str, tuple[str, ...]] = {
    "bgi": ("one_dragon:",),
}

# Game-internal auto-daily / scheduler keys hidden from per-user task config UI & overrides.
# Daily auto-execution must be configured exclusively via CloudGameUID commands (`<游戏触发词>开启自动每日`).
HIDDEN_TASK_CONFIG_FIELDS: frozenset[str] = frozenset(
    {
        "scheduled_tasks",  # M7A (`main` -> page="run"): 定时计划
        "auto_daily",
        "auto_daily_enabled",
        "auto_daily_time",
        "daily_schedule",
        "daily_scheduler",
        "scheduler",
        "scheduler_enabled",
    }
)

# Per-game forbidden multi-selection/list options stripped from schemas, stored profiles, and runtime overrides.
FORBIDDEN_TASK_CONFIG_OPTIONS: dict[str, dict[str, tuple[str, ...]]] = {}

# Per-game mandatory task_config_overrides defaults injected whenever the matching task executes.
REQUIRED_TASK_CONFIG_DEFAULTS: dict[str, dict[str, dict[str, Any]]] = {}


def is_task_config_field_hidden(field_key: str) -> bool:
    """Return True if a task-config field key belongs to a game-internal auto-daily/scheduler option."""
    clean = str(field_key or "").strip().lower()
    return bool(clean) and clean in HIDDEN_TASK_CONFIG_FIELDS


def get_forbidden_task_config_options(game_id: str, field_key: str) -> tuple[str, ...]:
    """Return forbidden option values for a specific (game_id, field_key) pair."""
    gid = str(game_id or "").strip().lower()
    fkey = str(field_key or "").strip()
    if not gid or not fkey:
        return ()
    game_map = FORBIDDEN_TASK_CONFIG_OPTIONS.get(gid)
    if not game_map:
        return ()
    return tuple(game_map.get(fkey) or ())


def _extract_option_value(opt: Any) -> str:
    if isinstance(opt, dict):
        val = opt.get("value")
        if val is None:
            val = opt.get("key")
        return str(val if val is not None else "")
    return str(opt)


def sanitize_task_config_value(game_id: str, field_key: str, value: Any) -> Any:
    """Strip forbidden multi-selection option values from a task config value."""
    forbidden = get_forbidden_task_config_options(game_id, field_key)
    if not forbidden:
        return deepcopy(value)
    forbidden_set = set(forbidden)
    if isinstance(value, list):
        return [deepcopy(item) for item in value if _extract_option_value(item) not in forbidden_set]
    if isinstance(value, tuple):
        return [deepcopy(item) for item in value if _extract_option_value(item) not in forbidden_set]
    return deepcopy(value)


def sanitize_task_config_field_schema(game_id: str, field_schema: dict[str, Any]) -> dict[str, Any]:
    """Strip forbidden options from a normalized field schema's options, option_labels, default, and value."""
    out = deepcopy(field_schema)
    fkey = str(out.get("key") or "").strip()
    forbidden = get_forbidden_task_config_options(game_id, fkey)
    if not forbidden:
        return out
    forbidden_set = set(forbidden)

    raw_options = out.get("options")
    kept_indices: list[int] | None = None
    if isinstance(raw_options, list):
        kept_indices = [
            idx
            for idx, opt in enumerate(raw_options)
            if _extract_option_value(opt) not in forbidden_set
        ]
        out["options"] = [raw_options[idx] for idx in kept_indices]

    raw_labels = out.get("option_labels")
    if isinstance(raw_labels, dict):
        out["option_labels"] = {
            k: v for k, v in raw_labels.items() if str(k) not in forbidden_set
        }
    elif isinstance(raw_labels, list) and kept_indices is not None and isinstance(raw_options, list):
        if len(raw_labels) == len(raw_options):
            out["option_labels"] = [raw_labels[idx] for idx in kept_indices]

    if "default" in out and isinstance(out["default"], (list, tuple)):
        out["default"] = sanitize_task_config_value(game_id, fkey, out["default"])
    if "value" in out and isinstance(out["value"], (list, tuple)):
        out["value"] = sanitize_task_config_value(game_id, fkey, out["value"])
    return out


def is_task_allowed_for_game(game_id: str, task_id: str) -> bool:
    """Return True if task_id is permitted in per-user daily/weekly task config for game_id."""
    gid = str(game_id or "").strip().lower()
    tid = str(task_id or "").strip()
    if not tid:
        return False
    allowed = PERSONAL_TASK_WHITELIST.get(gid)
    if allowed is None:
        return True
    if tid in allowed:
        return True
    prefixes = PERSONAL_TASK_PREFIX_WHITELIST.get(gid, ())
    return any(tid.startswith(pfx) and len(tid) > len(pfx) for pfx in prefixes)


def filter_allowed_tasks(game_id: str, tasks: list[str] | tuple[str, ...]) -> list[str]:
    """Keep only whitelisted tasks for game_id while preserving order and deduplicating."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tasks or ():
        tid = str(raw or "").strip()
        if tid and tid not in seen and is_task_allowed_for_game(game_id, tid):
            seen.add(tid)
            out.append(tid)
    return out


def filter_allowed_task_configs(
    game_id: str,
    task_configs: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Keep only task_config override entries for whitelisted task IDs, stripping hidden keys & forbidden options."""
    gid = str(game_id or "").strip().lower()
    out: dict[str, dict[str, Any]] = {}
    for raw_tid, cfg in (task_configs or {}).items():
        tid = str(raw_tid or "").strip()
        if tid and isinstance(cfg, dict) and is_task_allowed_for_game(gid, tid):
            cleaned = {
                str(k): sanitize_task_config_value(gid, str(k), v)
                for k, v in cfg.items()
                if not is_task_config_field_hidden(str(k))
            }
            if cleaned or not cfg:
                out[tid] = cleaned
    return out


def apply_required_task_config_defaults(
    game_id: str,
    tasks: list[str] | tuple[str, ...],
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Inject required per-game default overrides for active tasks while keeping all overrides sanitized."""
    gid = str(game_id or "").strip().lower()
    out = filter_allowed_task_configs(gid, overrides)
    required_for_game = REQUIRED_TASK_CONFIG_DEFAULTS.get(gid) or {}
    if not required_for_game:
        return out
    active_tasks = {str(t or "").strip() for t in (tasks or ()) if str(t or "").strip()}
    for req_tid, req_fields in required_for_game.items():
        if req_tid not in active_tasks:
            continue
        task_cfg = dict(out.get(req_tid) or {})
        for fk, default_val in req_fields.items():
            if fk not in task_cfg or task_cfg[fk] is None:
                task_cfg[fk] = deepcopy(default_val)
            else:
                task_cfg[fk] = sanitize_task_config_value(gid, fk, task_cfg[fk])
        out[req_tid] = task_cfg
    return out


def parse_hhmm(raw: str, default_hour: int = 5, default_minute: int = 0) -> tuple[int, int]:
    text = str(raw or "").strip()
    if ":" not in text:
        raise ValueError("每日执行时间必须为 HH:MM 格式（例如 05:30）")
    parts = text.split(":", 1)
    try:
        hour = int(parts[0].strip())
        minute = int(parts[1].strip())
    except ValueError as err:
        raise ValueError("每日执行时间必须为 HH:MM 数字格式（例如 05:30）") from err
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("小时范围需在 00~23，分钟范围需在 00~59")
    return hour, minute


@dataclass(slots=True)
class CGMGameSchedule:
    """Per-game schedule, timeout, trigger, and default-task configuration."""

    game_id: str
    display_name: str
    trigger: str
    auto_daily_enabled: bool = True
    auto_daily_hour: int = 5
    auto_daily_minute: int = 0
    task_timeout_minutes: int = 30
    queue_timeout_minutes: int = 0
    default_tasks: list[str] = field(default_factory=list)

    @property
    def auto_daily_time(self) -> str:
        return f"{self.auto_daily_hour:02d}:{self.auto_daily_minute:02d}"

    @property
    def task_timeout_seconds(self) -> int:
        return max(60, int(self.task_timeout_minutes) * 60)

    @property
    def queue_timeout_seconds(self) -> int:
        return max(0, int(self.queue_timeout_minutes) * 60)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["auto_daily_time"] = self.auto_daily_time
        return data

    @classmethod
    def default_for(cls, game_id: str) -> CGMGameSchedule:
        gid = str(game_id or "").strip().lower()
        meta = DEFAULT_GAME_METADATA.get(gid)
        if meta is not None:
            return cls(
                game_id=gid,
                display_name=str(meta["display_name"]),
                trigger=str(meta["trigger"]),
                auto_daily_enabled=bool(meta["auto_daily_enabled"]),
                auto_daily_hour=int(meta["auto_daily_hour"]),
                auto_daily_minute=int(meta["auto_daily_minute"]),
                task_timeout_minutes=int(meta["task_timeout_minutes"]),
                default_tasks=list(meta["default_tasks"]),
            )
        return cls(
            game_id=gid,
            display_name=gid.upper(),
            trigger=sanitize_token(gid, "game", max_len=16).lower(),
            auto_daily_enabled=True,
            auto_daily_hour=6,
            auto_daily_minute=0,
            task_timeout_minutes=30,
            default_tasks=["DailyTask"],
        )

    @classmethod
    def from_dict(cls, game_id: str, raw: dict[str, Any]) -> CGMGameSchedule:
        base = cls.default_for(game_id)
        if not isinstance(raw, dict):
            return base
        display_name = str(raw.get("display_name") or "").strip() or base.display_name
        trigger = str(raw.get("trigger") or "").strip() or base.trigger
        enabled = bool(raw.get("auto_daily_enabled", base.auto_daily_enabled))

        hour = base.auto_daily_hour
        minute = base.auto_daily_minute
        if isinstance(raw.get("auto_daily_time"), str) and ":" in raw["auto_daily_time"]:
            try:
                hour, minute = parse_hhmm(raw["auto_daily_time"], hour, minute)
            except ValueError:
                pass
        else:
            raw_h = raw.get("auto_daily_hour")
            raw_m = raw.get("auto_daily_minute")
            if isinstance(raw_h, int) and 0 <= raw_h <= 23:
                hour = raw_h
            if isinstance(raw_m, int) and 0 <= raw_m <= 59:
                minute = raw_m

        raw_timeout = raw.get("task_timeout_minutes", base.task_timeout_minutes)
        try:
            timeout_min = int(raw_timeout)
        except (TypeError, ValueError):
            timeout_min = base.task_timeout_minutes
        timeout_min = max(1, min(180, timeout_min))

        raw_q_timeout = raw.get("queue_timeout_minutes", base.queue_timeout_minutes)
        try:
            q_timeout_min = int(raw_q_timeout)
        except (TypeError, ValueError):
            q_timeout_min = base.queue_timeout_minutes
        q_timeout_min = max(0, min(180, q_timeout_min))

        raw_tasks = raw.get("default_tasks")
        if isinstance(raw_tasks, list):
            tasks = [str(t).strip() for t in raw_tasks if str(t).strip()]
        else:
            tasks = list(base.default_tasks)
        if not tasks:
            tasks = list(base.default_tasks)

        return cls(
            game_id=base.game_id,
            display_name=display_name,
            trigger=trigger,
            auto_daily_enabled=enabled,
            auto_daily_hour=hour,
            auto_daily_minute=minute,
            task_timeout_minutes=timeout_min,
            queue_timeout_minutes=q_timeout_min,
            default_tasks=tasks,
        )


class CGMGameScheduleStore:
    """Thread-safe atomic JSON store for per-game daily auto-run times and task timeouts."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None
        self._cache_mtime_ns: int | None = None

    @staticmethod
    def _empty_payload() -> dict[str, Any]:
        return {"games": {}}

    def _read_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            self._cache = self._empty_payload()
            self._cache_mtime_ns = None
            return deepcopy(self._cache)
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            return self._empty_payload()
        if self._cache is not None and self._cache_mtime_ns == mtime_ns:
            return deepcopy(self._cache)
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty_payload()
        if not isinstance(payload, dict) or not isinstance(payload.get("games"), dict):
            return self._empty_payload()
        self._cache = deepcopy(payload)
        self._cache_mtime_ns = mtime_ns
        return payload

    def _write_raw(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f"{self.path.suffix}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self._cache = deepcopy(payload)
        try:
            self._cache_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._cache_mtime_ns = None

    def get(self, game_id: str) -> CGMGameSchedule:
        gid = str(game_id or "").strip().lower()
        with self._lock:
            payload = self._read_raw()
            raw = payload["games"].get(gid)
            return CGMGameSchedule.from_dict(gid, raw if isinstance(raw, dict) else {})

    def list_all(self, extra_game_ids: list[str] | tuple[str, ...] = ()) -> list[CGMGameSchedule]:
        with self._lock:
            payload = self._read_raw()
            ordered_ids: list[str] = list(SUPPORTED_GAME_IDS)
            for gid in (*payload["games"].keys(), *extra_game_ids):
                clean = str(gid or "").strip().lower()
                if clean and clean not in ordered_ids:
                    ordered_ids.append(clean)
            return [
                CGMGameSchedule.from_dict(
                    gid,
                    payload["games"].get(gid) if isinstance(payload["games"].get(gid), dict) else {},
                )
                for gid in ordered_ids
            ]

    def update(self, game_id: str, patch: dict[str, Any]) -> CGMGameSchedule:
        gid = str(game_id or "").strip().lower()
        if not gid:
            raise ValueError("game_id 不能为空")
        with self._lock:
            payload = self._read_raw()
            current = CGMGameSchedule.from_dict(
                gid,
                payload["games"].get(gid) if isinstance(payload["games"].get(gid), dict) else {},
            )

            if "display_name" in patch and str(patch["display_name"] or "").strip():
                current.display_name = str(patch["display_name"]).strip()[:48]

            if "trigger" in patch and patch["trigger"] is not None:
                trig = str(patch["trigger"]).strip()
                if not trig:
                    raise ValueError("触发词不能为空")
                if len(trig) > 24 or any(ch.isspace() for ch in trig):
                    raise ValueError("触发词不能包含空格且长度不能超过 24 字符")
                current.trigger = trig

            if "auto_daily_enabled" in patch and patch["auto_daily_enabled"] is not None:
                current.auto_daily_enabled = bool(patch["auto_daily_enabled"])

            if "auto_daily_time" in patch and patch["auto_daily_time"] is not None:
                h, m = parse_hhmm(str(patch["auto_daily_time"]))
                current.auto_daily_hour = h
                current.auto_daily_minute = m
            else:
                if "auto_daily_hour" in patch and patch["auto_daily_hour"] is not None:
                    h = int(patch["auto_daily_hour"])
                    if not (0 <= h <= 23):
                        raise ValueError("小时范围需在 0~23")
                    current.auto_daily_hour = h
                if "auto_daily_minute" in patch and patch["auto_daily_minute"] is not None:
                    m = int(patch["auto_daily_minute"])
                    if not (0 <= m <= 59):
                        raise ValueError("分钟范围需在 0~59")
                    current.auto_daily_minute = m

            if "task_timeout_minutes" in patch and patch["task_timeout_minutes"] is not None:
                try:
                    timeout_min = int(patch["task_timeout_minutes"])
                except (TypeError, ValueError) as err:
                    raise ValueError("超时时间必须为整数（分钟）") from err
                if not (1 <= timeout_min <= 180):
                    raise ValueError("单任务超时时间需在 1~180 分钟之间")
                current.task_timeout_minutes = timeout_min

            if "queue_timeout_minutes" in patch and patch["queue_timeout_minutes"] is not None:
                try:
                    q_timeout_min = int(patch["queue_timeout_minutes"])
                except (TypeError, ValueError) as err:
                    raise ValueError("排队超时时间必须为整数（分钟）") from err
                if not (0 <= q_timeout_min <= 180):
                    raise ValueError("云游戏排队超时时间需在 0~180 分钟之间（0 表示跟随单任务超时）")
                current.queue_timeout_minutes = q_timeout_min

            if "default_tasks" in patch and patch["default_tasks"] is not None:
                raw_tasks = patch["default_tasks"]
                if isinstance(raw_tasks, str):
                    tasks = [x.strip() for x in raw_tasks.replace("，", ",").split(",") if x.strip()]
                elif isinstance(raw_tasks, list):
                    tasks = [str(x).strip() for x in raw_tasks if str(x).strip()]
                else:
                    raise ValueError("default_tasks 必须为任务列表")
                if not tasks:
                    raise ValueError("默认每日任务列表不能为空")
                current.default_tasks = tasks

            payload["games"][gid] = current.to_dict()
            self._write_raw(payload)
            return current

    def resolve_game_id(self, raw_name: str) -> str | None:
        query = str(raw_name or "").strip().lower()
        if not query:
            return None
        if query in GAME_ALIASES:
            return GAME_ALIASES[query]
        for sched in self.list_all():
            if query in {sched.game_id.lower(), sched.trigger.lower()}:
                return sched.game_id
        return None


class CGMSchemaCacheStore:
    """Bounded memory + disk cache for per-game task lists & task config field schemas."""

    def __init__(self, path: Path, *, ttl_seconds: float = 300.0) -> None:
        self.path = path
        self.ttl_seconds = max(10.0, float(ttl_seconds))
        self._lock = threading.RLock()
        self._memory: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            for gid, entry in raw.items():
                if isinstance(entry, dict) and isinstance(entry.get("schema"), dict):
                    self._memory[str(gid)] = entry

    def _persist_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f"{self.path.suffix}.tmp")
            tmp.write_text(json.dumps(self._memory, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def get(self, game_id: str, *, allow_stale: bool = False) -> dict[str, Any] | None:
        gid = str(game_id or "").strip().lower()
        now = time.time()
        with self._lock:
            self._load_locked()
            entry = self._memory.get(gid)
            if not entry:
                return None
            cached_at = float(entry.get("cached_at", 0.0) or 0.0)
            if not allow_stale and (now - cached_at) > self.ttl_seconds:
                return None
            return deepcopy(entry.get("schema"))

    def set(self, game_id: str, schema: dict[str, Any]) -> None:
        gid = str(game_id or "").strip().lower()
        if not gid:
            return
        with self._lock:
            self._load_locked()
            self._memory[gid] = {
                "cached_at": time.time(),
                "schema": deepcopy(schema),
            }
            self._persist_locked()

    def clear(self, game_id: str | None = None) -> None:
        with self._lock:
            self._load_locked()
            if game_id is None:
                self._memory.clear()
            else:
                self._memory.pop(str(game_id).strip().lower(), None)
            self._persist_locked()
