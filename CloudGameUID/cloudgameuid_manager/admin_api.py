from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
import asyncio
import math
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

import httpx
from gsuid_core.logger import logger

try:
    from gsuid_core.subscribe import Subscribe as _GS_SUBSCRIBE_MODEL
except Exception:  # pragma: no cover
    _GS_SUBSCRIBE_MODEL = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from starlette.requests import Request
else:
    try:
        from starlette.requests import Request
    except ImportError:  # pragma: no cover

        class Request:
            async def json(self) -> Any:
                return {}

from .bindings import CGMBindingStore
from .client import CGMClientError, CloudGameManagerClient
from .profile_usage import get_profile_usage_map, normalize_profile_tag
from .schedules import CGMGameScheduleStore
from ..cloudgameuid_config.cg_config import (
    cgconfig,
    get_cg_help_theme,
    get_cg_trigger,
    get_cgm_access_token,
    get_cgm_config_ttl,
    get_cgm_group_login_require_confirm,
    get_cgm_login_qr,
    get_cgm_login_ttl,
    get_cgm_poll_interval,
    get_cgm_public_url,
    get_cgm_request_timeout,
    get_cgm_server_url,
)
from ..utils.resource.RESOURCE_PATH import OKWW_BINDINGS_PATH

ScheduleChangedCallback = Callable[[str], None]
ListSubscriptionsCallback = Callable[[], Awaitable[list[dict[str, Any]]]]
DeleteSubscriptionsCallback = Callable[..., Awaitable[int]]

AUTO_DAILY_SUB_PREFIX = "[云游戏CGM自动每日]"
_AUTO_DAILY_SUB_RE = re.compile(r"^\[云游戏CGM自动每日\]\[([^\]]+)\](.*)$")
VALID_TRANSPORT_MODES = ("browser", "native")
_GAME_UPDATE_CACHE_TTL = 300.0
_GAME_UPDATE_FAILURE_TTL = 60.0
_GAME_UPDATE_HTTP_TIMEOUT = 5.0
_GITHUB_MIRROR_PREFIX = "https://gh-proxy.com/"


def _normalize_repo_url(repo_url: str) -> str:
    url = str(repo_url or "").strip()
    if not url:
        return ""
    if url.startswith("git@") and ":" in url:
        host, path = url[4:].split(":", 1)
        url = f"https://{host}/{path}"
    elif url.startswith("ssh://"):
        url = "https://" + url[len("ssh://"):].split("@", 1)[-1]
    if url.endswith(".git"):
        url = url[:-4]
    return url.rstrip("/")


def _same_commit(current_sha: str, remote_sha: str) -> bool:
    current = current_sha.strip().lower()
    remote = remote_sha.strip().lower()
    if not current or not remote:
        return False
    if current == remote:
        return True
    shorter, longer = (current, remote) if len(current) <= len(remote) else (remote, current)
    return len(shorter) >= 7 and longer.startswith(shorter)


async def _race_first_sha(
    probes: list[Awaitable[tuple[str, str]]],
) -> tuple[str, str]:
    """Run remote SHA probes concurrently and return the first valid 40-char SHA."""
    if not probes:
        return "", ""
    tasks = [asyncio.create_task(coro) for coro in probes]
    pending = set(tasks)
    last_error = ""
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    sha, err = task.result()
                except Exception as exc:
                    last_error = str(exc) or exc.__class__.__name__
                    continue
                if sha:
                    return sha, ""
                if err:
                    last_error = err
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    return "", last_error


async def _remote_head_sha(repo_url: str, branch: str) -> tuple[str, str]:
    """读取远程仓库指定分支的最新 commit；返回 (sha, 错误信息)。"""
    base = _normalize_repo_url(repo_url)
    if not base.startswith(("http://", "https://")):
        return "", "不支持的仓库地址"
    headers = {"User-Agent": "gsuid-core-CloudGameUID"}
    ref_pattern = re.compile(
        r"([0-9a-fA-F]{40}) refs/heads/" + re.escape(branch) + r"(?:\x00|\s)"
    )

    async def _probe_info_refs(target_url: str) -> tuple[str, str]:
        try:
            async with httpx.AsyncClient(
                timeout=_GAME_UPDATE_HTTP_TIMEOUT,
                follow_redirects=True,
                headers=headers,
            ) as http:
                resp = await http.get(target_url)
                resp.raise_for_status()
            text = resp.content.decode("utf-8", errors="ignore")
            matched = ref_pattern.search(text)
            if matched:
                return matched.group(1).lower(), ""
            return "", f"远程仓库中未找到分支 {branch}"
        except Exception as exc:
            return "", str(exc) or exc.__class__.__name__

    async def _probe_github_api(target_url: str) -> tuple[str, str]:
        try:
            async with httpx.AsyncClient(
                timeout=_GAME_UPDATE_HTTP_TIMEOUT,
                follow_redirects=True,
                headers=headers,
            ) as http:
                resp = await http.get(target_url)
                resp.raise_for_status()
                payload = resp.json()
            if isinstance(payload, list) and payload and isinstance(payload[0], dict):
                sha = str(payload[0].get("sha") or "").strip().lower()
                if sha:
                    return sha, ""
            return "", f"GitHub API 未返回分支 {branch} 的提交信息"
        except Exception as exc:
            return "", str(exc) or exc.__class__.__name__

    parsed = urlsplit(base)
    info_refs_url = f"{base}.git/info/refs?service=git-upload-pack"
    ref_targets = [info_refs_url]
    if parsed.hostname == "github.com":
        ref_targets.append(f"{_GITHUB_MIRROR_PREFIX}{info_refs_url}")

    sha, last_error = await _race_first_sha([_probe_info_refs(u) for u in ref_targets])
    if sha:
        return sha, ""

    if parsed.hostname == "github.com":
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2:
            api_url = (
                f"https://api.github.com/repos/{parts[0]}/{parts[1]}/commits"
                f"?sha={quote(branch, safe='')}&per_page=1"
            )
            sha, api_err = await _race_first_sha(
                [_probe_github_api(api_url), _probe_github_api(f"{_GITHUB_MIRROR_PREFIX}{api_url}")]
            )
            if sha:
                return sha, ""
            if api_err:
                last_error = api_err

    logger.warning(
        f"[CloudGameManager] 检查游戏更新失败({repo_url}@{branch}): {last_error or '无法获取远程版本'}"
    )
    return "", last_error or "无法获取远程版本"


def _normalize_transport_mode(value: Any) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned not in VALID_TRANSPORT_MODES:
        raise ValueError(
            f"不支持的云游戏传输模式 '{value}'，仅支持 browser（浏览器模式）或 native（原生协议模式）"
        )
    return cleaned


async def _default_list_auto_daily_subscriptions() -> list[dict[str, Any]]:
    sub_model = _GS_SUBSCRIBE_MODEL
    if sub_model is None:
        try:
            from gsuid_core.subscribe import Subscribe as sub_model
        except Exception:
            return []

    get_all = getattr(sub_model, "get_all_data", None)
    if not callable(get_all):
        return []
    try:
        rows = await get_all()
    except Exception as exc:
        logger.warning(f"[CloudGameManager] 读取自动每日订阅列表失败: {exc}")
        return []

    result: list[dict[str, Any]] = []
    for row in rows or []:
        task_name = str(getattr(row, "task_name", "") or "")
        if not task_name.startswith(AUTO_DAILY_SUB_PREFIX):
            continue
        match = _AUTO_DAILY_SUB_RE.match(task_name)
        if not match:
            continue
        gid = match.group(1).strip().lower()
        tag_from_name = match.group(2).strip()
        account_tag = str(getattr(row, "uid", "") or tag_from_name).strip()
        user_id = str(getattr(row, "user_id", "") or "").strip()
        result.append(
            {
                "game_id": gid,
                "user_id": user_id,
                "account_tag": account_tag,
                "task_name": task_name,
                "user_type": str(getattr(row, "user_type", "") or ""),
                "group_id": str(getattr(row, "group_id", "") or ""),
                "bot_id": str(getattr(row, "bot_id", "") or ""),
                "extra_message": str(getattr(row, "extra_message", "") or ""),
            }
        )
    return result


async def _default_delete_auto_daily_subscriptions(
    game_id: str,
    user_id: str,
    *,
    account_tags: list[str] | None = None,
) -> int:
    sub_model = _GS_SUBSCRIBE_MODEL
    if sub_model is None:
        try:
            from gsuid_core.subscribe import Subscribe as sub_model
        except Exception:
            return 0

    delete_row = getattr(sub_model, "delete_row", None)
    if not callable(delete_row):
        return 0

    gid = str(game_id or "").strip().lower()
    uid = str(user_id or "").strip()
    if not gid or not uid:
        return 0

    deleted = 0
    seen_tasks: set[str] = set()
    rows = await _default_list_auto_daily_subscriptions()
    for row in rows:
        if row["game_id"] != gid or row["user_id"] != uid:
            continue
        task_name = row["task_name"]
        if task_name in seen_tasks:
            continue
        seen_tasks.add(task_name)
        with suppress(Exception):
            kwargs: dict[str, Any] = {"user_id": uid, "task_name": task_name}
            if row["account_tag"]:
                kwargs["uid"] = row["account_tag"]
            res = await delete_row(**kwargs)
            deleted += int(res) if isinstance(res, int) and res > 0 else 1

    if deleted == 0 and account_tags:
        for tag in account_tags:
            clean_tag = str(tag or "").strip()
            if not clean_tag:
                continue
            task_name = f"{AUTO_DAILY_SUB_PREFIX}[{gid}]{clean_tag}"
            if task_name in seen_tasks:
                continue
            seen_tasks.add(task_name)
            with suppress(Exception):
                res = await delete_row(user_id=uid, task_name=task_name, uid=clean_tag)
                if isinstance(res, int):
                    deleted += max(0, res)
    return deleted


class CGMAdminController:
    """Framework-agnostic admin backend logic for the GsCore Hub embedded console page."""

    def __init__(
        self,
        *,
        schedules: CGMGameScheduleStore,
        bindings: CGMBindingStore,
        client_factory: Callable[[], CloudGameManagerClient],
        on_schedule_changed: ScheduleChangedCallback | None = None,
        login_store: Any = None,
        config_store: Any = None,
        list_subscriptions: ListSubscriptionsCallback | None = None,
        delete_subscriptions: DeleteSubscriptionsCallback | None = None,
    ) -> None:
        self.schedules = schedules
        self.bindings = bindings
        self.client_factory = client_factory
        self.on_schedule_changed = on_schedule_changed
        self.login_store = login_store
        self.config_store = config_store
        self._list_subscriptions = list_subscriptions or _default_list_auto_daily_subscriptions
        self._delete_subscriptions = delete_subscriptions or _default_delete_auto_daily_subscriptions
        self._game_update_cache: dict[tuple[str, str], tuple[float, str, str]] = {}

    def get_connection_info(self) -> dict[str, Any]:
        return {
            "server_url": get_cgm_server_url(),
            "has_access_token": bool(get_cgm_access_token()),
            "public_url": get_cgm_public_url(),
            "request_timeout": get_cgm_request_timeout(),
        }

    def update_connection(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        if "server_url" in payload and payload["server_url"] is not None:
            url = str(payload["server_url"]).strip().rstrip("/")
            if url and not url.startswith(("http://", "https://")):
                return False, "CloudGameManager 服务端地址必须以 http:// 或 https:// 开头", self.get_connection_info()
            cgconfig.set_config("CGMServerUrl", url)

        if "access_token" in payload and payload["access_token"] is not None:
            tok = str(payload["access_token"]).strip()
            # Only overwrite when non-empty, or explicit clear_token=True
            if tok or payload.get("clear_token") is True:
                cgconfig.set_config("CGMAccessToken", tok)

        if "public_url" in payload and payload["public_url"] is not None:
            pub = str(payload["public_url"]).strip().rstrip("/")
            if pub and not pub.startswith(("http://", "https://")):
                return False, "对外反代地址必须以 https://（或 http://）开头", self.get_connection_info()
            cgconfig.set_config("CGMPublicUrl", pub)

        return True, "连接配置已保存", self.get_connection_info()

    def get_plugin_settings(self) -> dict[str, Any]:
        return {
            "CGTrigger": get_cg_trigger(),
            "CGMLoginTTL": int(get_cgm_login_ttl()),
            "CGMLoginQR": get_cgm_login_qr(),
            "CGMGroupLoginRequireConfirm": get_cgm_group_login_require_confirm(),
            "CGMConfigTTL": int(get_cgm_config_ttl()),
            "CGHelpTheme": get_cg_help_theme(),
            "CGMPollInterval": get_cgm_poll_interval(),
            "CGMRequestTimeout": get_cgm_request_timeout(),
        }

    def update_plugin_settings(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        updates: dict[str, Any] = {}

        if "CGTrigger" in payload:
            trigger = str(payload.get("CGTrigger") or "").strip()
            if not trigger or any(ch.isspace() for ch in trigger):
                return False, "全局队列指令触发词不能为空且不能包含空白字符", self.get_plugin_settings()
            updates["CGTrigger"] = trigger

        int_specs = (
            ("CGMLoginTTL", "一次性网页登录有效期", 60, 1800),
            ("CGMConfigTTL", "个人每日任务配置链接有效期", 120, 3600),
        )
        for key, label, min_value, max_value in int_specs:
            if key not in payload:
                continue
            try:
                value = int(str(payload.get(key)).strip())
            except (TypeError, ValueError):
                return False, f"{label}必须为整数", self.get_plugin_settings()
            if value < min_value or value > max_value:
                return False, f"{label}需在 {min_value}~{max_value} 之间", self.get_plugin_settings()
            updates[key] = value

        float_specs = (
            ("CGMPollInterval", "CloudGameManager 任务轮询间隔", 1.0, 120.0),
            ("CGMRequestTimeout", "CloudGameManager 请求超时", 5.0, 180.0),
        )
        for key, label, min_value, max_value in float_specs:
            if key not in payload:
                continue
            try:
                value = float(str(payload.get(key)).strip())
            except (TypeError, ValueError):
                return False, f"{label}必须为数字", self.get_plugin_settings()
            if not math.isfinite(value) or value < min_value or value > max_value:
                return False, f"{label}需在 {min_value:g}~{max_value:g} 之间", self.get_plugin_settings()
            updates[key] = value

        for key in ("CGMLoginQR", "CGMGroupLoginRequireConfirm"):
            if key in payload:
                raw_bool = payload.get(key)
                if isinstance(raw_bool, bool):
                    updates[key] = raw_bool
                else:
                    updates[key] = str(raw_bool).strip().lower() in {"1", "true", "yes", "on"}

        if "CGHelpTheme" in payload:
            theme = str(payload.get("CGHelpTheme") or "").strip()
            if theme not in ("红黑", "蓝紫"):
                return False, "帮助图配色主题仅支持「红黑」或「蓝紫」", self.get_plugin_settings()
            updates["CGHelpTheme"] = theme

        for key, value in updates.items():
            cgconfig.set_config(key, value)
        return True, "插件设置已保存", self.get_plugin_settings()

    async def test_connection(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            health = await client.health()
            auth = await client.check_auth()
            return (
                True,
                f"连接成功（CloudGameManager v{health.get('version', 'unknown')}）",
                {"connected": True, "health": health, "auth": auth},
            )
        except CGMClientError as exc:
            return False, exc.message, {"connected": False}

    async def get_overview(self) -> dict[str, Any]:
        conn = self.get_connection_info()
        binding_stats = self.bindings.summary_stats()
        catalog: list[dict[str, Any]] = []
        queue_snap: dict[str, Any] = {}
        connected = False
        error_msg = ""
        manager_version = ""
        manager_update: dict[str, Any] | None = None
        native_status: dict[str, Any] | None = None
        system_info: dict[str, Any] | None = None
        browser_status: dict[str, Any] | None = None

        if conn["server_url"]:
            try:
                client = self.client_factory()
                health = await client.health()
                manager_version = str(health.get("version") or "")
                catalog = await client.list_catalog()
                queue_snap = await client.get_queue_snapshot(history_limit=5)
                connected = True
                try:
                    manager_update = await client.get_manager_update_status()
                except CGMClientError:
                    manager_update = None
                try:
                    native_status = await client.get_native_status()
                except CGMClientError:
                    native_status = None
                try:
                    system_info = await client.get_system_info()
                except (CGMClientError, AttributeError):
                    system_info = None
                try:
                    browser_status = await client.get_browser_status()
                except (CGMClientError, AttributeError):
                    browser_status = None
            except CGMClientError as exc:
                error_msg = exc.message

        extra_ids = [
            str((item.get("spec") or {}).get("id") or "")
            for item in catalog
            if isinstance(item.get("spec"), dict)
        ]
        schedules = [s.to_dict() for s in self.schedules.list_all(extra_ids)]
        return {
            "connection": conn,
            "connected": connected,
            "manager_version": manager_version,
            "manager_update": manager_update,
            "native_status": native_status,
            "system_info": system_info,
            "browser_status": browser_status,
            "error": error_msg,
            "catalog": catalog,
            "schedules": schedules,
            "queue": queue_snap,
            "binding_stats": binding_stats,
            "has_legacy_okww_bindings": OKWW_BINDINGS_PATH.is_file(),
        }

    async def get_queue_snapshot(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            snap = await client.get_queue_snapshot(history_limit=20)
            return True, "", snap
        except CGMClientError as exc:
            return False, exc.message, {}

    async def queue_action(self, action: str, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            if action == "stop_current":
                pool = str(payload.get("pool") or "").strip() or None
                await client.stop_current_queue_task(pool=pool)
                message = "已请求停止当前任务"
            elif action == "clear_waiting":
                pool = str(payload.get("pool") or "").strip() or None
                await client.clear_waiting_queue(pool=pool)
                message = "已清空等待队列"
            elif action == "cancel_task":
                task_id = str(payload.get("task_id") or "").strip()
                if not task_id:
                    return False, "缺少任务 ID", {}
                await client.cancel_task(task_id, reason="cancelled from admin console")
                message = "已取消排队任务"
            elif action == "complete_session":
                task_id = str(payload.get("task_id") or "").strip()
                if not task_id:
                    return False, "缺少任务 ID", {}
                await client.complete_login_session(task_id, result={"completed_from": "admin_console"})
                message = "已标记登录会话完成"
            elif action == "submit_task":
                game_id = str(payload.get("game_id") or "").strip().lower()
                if not game_id:
                    return False, "缺少游戏 ID", {}
                kind = str(payload.get("kind") or "run_tasks").strip()
                account_tag = str(payload.get("account_tag") or "default").strip() or "default"
                task_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
                priority = int(payload.get("priority") or 0)
                timeout_sec = max(60, min(14400, int(payload.get("timeout_sec") or 1800)))
                await client.submit_task(
                    game_id=game_id,
                    kind=kind,
                    account_tag=account_tag,
                    payload=task_payload,
                    source="admin_console",
                    priority=priority,
                    timeout_sec=timeout_sec,
                )
                message = f"已提交 {game_id} ({kind}) 到队列"
            else:
                return False, f"未知队列操作: {action}", {}
        except CGMClientError as exc:
            return False, exc.message, {}
        ok, error, snap = await self.get_queue_snapshot()
        if not ok:
            return False, error, snap
        return True, message, snap

    async def get_manager_update_status(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            data = await client.get_manager_update_status()
            return True, "ok", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def check_manager_update(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            data = await client.check_manager_update()
            msg = (
                "发现 CloudGameManager 新版本"
                if data.get("update_available")
                else "CloudGameManager 当前已是最新版本"
            )
            return True, msg, data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def apply_manager_update(
        self,
        body: dict[str, Any] | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        opts = dict(body or {})
        try:
            client = self.client_factory()
            data = await client.apply_manager_update(
                restart=bool(opts.get("restart", True)),
                force=bool(opts.get("force", False)),
                update_webui=bool(opts.get("update_webui", True)),
            )
            return True, "已启动 CloudGameManager 自更新任务", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def rollback_manager_update(
        self,
        body: dict[str, Any] | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        opts = dict(body or {})
        try:
            client = self.client_factory()
            data, msg = await client.rollback_manager_update(
                restart=bool(opts.get("restart", True)),
                force=bool(opts.get("force", False)),
            )
            return True, msg or "已触发 CloudGameManager 回滚", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def restart_manager(
        self,
        body: dict[str, Any] | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        opts = dict(body or {})
        try:
            client = self.client_factory()
            data, msg = await client.restart_manager(force=bool(opts.get("force", False)))
            return True, msg or "已触发 CloudGameManager 优雅重启", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def get_manager_settings(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            data = await client.get_manager_settings()
            return True, "ok", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def update_manager_settings(self, body: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            data, msg = await client.update_manager_settings(dict(body or {}))
            return True, msg or "CloudGameManager 全局设置已保存", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def get_browser_status(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            data = await client.get_browser_status()
            return True, "ok", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def browser_action(self, body: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
        opts = dict(body or {})
        action = str(opts.get("action") or "").strip().lower()
        if action not in ("start", "stop", "restart"):
            return False, f"不支持的浏览器操作: {action}", {}
        pool = str(opts.get("pool") or "task").strip().lower()
        try:
            client = self.client_factory()
            data, msg = await client.browser_action(
                action,
                pool=pool,
                force=bool(opts.get("force", False)),
                game_id=str(opts.get("game_id") or "").strip(),
                account_tag=str(opts.get("account_tag") or "").strip(),
            )
            return True, msg or f"浏览器操作 {action} 完成", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def get_browser_screenshot_b64(self, pool: str = "task") -> tuple[bool, str, dict[str, Any]]:
        import base64

        try:
            client = self.client_factory()
            raw, content_type = await client.get_browser_screenshot(pool=pool or "task")
            return True, "ok", {
                "pool": pool or "task",
                "content_type": content_type or "image/png",
                "data_url": f"data:{content_type or 'image/png'};base64,{base64.b64encode(raw).decode('ascii')}",
            }
        except CGMClientError as exc:
            return False, exc.message, {}

    async def list_browser_profiles(self) -> tuple[bool, str, list[dict[str, Any]]]:
        try:
            client = self.client_factory()
            items = await client.list_browser_profiles()
        except CGMClientError as exc:
            return False, exc.message, []
        lookups: dict[str, dict[str, dict[str, Any]]] = {}
        try:
            binding_rows = self.bindings.list_all_accounts()
        except Exception as exc:
            logger.warning(f"[CloudGameUID] 读取绑定账号失败: {exc}")
            binding_rows = []
        for row in binding_rows:
            gid = str(row.get("game_id") or "").strip().lower()
            uid = str(row.get("user_id") or "")
            alias = str(row.get("alias") or "")
            raw_tag = str(row.get("account_tag") or "")
            if not gid or not raw_tag:
                continue
            table = lookups.setdefault(gid, {"mapping": {}, "by_uid": {}})
            mapping = table["mapping"]
            mapping[raw_tag] = (alias, uid)
            mapping[normalize_profile_tag(raw_tag)] = (alias, uid)
            table["by_uid"].setdefault(uid, []).append((alias, uid))
        usage = get_profile_usage_map()
        enriched: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            gid = str(row.get("game_id") or "").strip().lower()
            tag = str(row.get("account_tag") or "").strip()
            if gid in {"shared", "shared-login"}:
                continue
            if gid and tag:
                table = lookups.get(gid) or {"mapping": {}, "by_uid": {}}
                norm_tag = normalize_profile_tag(tag)
                alias, uid = table["mapping"].get(tag) or table["mapping"].get(norm_tag) or ("", "")
                if not alias:
                    # 旧标签可能带冲突后缀：尝试用标签里嵌入的 QQ 匹配唯一账号
                    prefix = f"{gid}_"
                    rest = tag[len(prefix):] if tag.lower().startswith(prefix) else ""
                    owner = rest.split("_", 1)[0] if rest else ""
                    candidates = table["by_uid"].get(owner) or []
                    if len(candidates) == 1:
                        alias, uid = candidates[0]
                row["alias"] = alias
                row["user_id"] = uid
                row["last_used_at"] = usage.get(f"{gid}|{norm_tag}", "")
            row["display_tag"] = re.sub(r"_+", "_", tag)
            enriched.append(row)
        return True, "ok", enriched

    async def delete_browser_profile(self, game_id: str, account_tag: str) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            msg = await client.delete_browser_profile(game_id, account_tag)
            return True, msg, {"game_id": game_id, "account_tag": account_tag}
        except CGMClientError as exc:
            return False, exc.message, {}

    async def native_action(self, body: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
        opts = dict(body or {})
        action = str(opts.get("action") or "").strip().lower()
        if action not in ("start", "stop", "restart"):
            return False, f"不支持的原生侧车操作: {action}", {}
        try:
            client = self.client_factory()
            data, msg = await client.native_action(action, force=bool(opts.get("force", False)))
            return True, msg or f"原生侧车 {action} 完成", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def list_jobs(self, limit: int = 20) -> tuple[bool, str, list[dict[str, Any]]]:
        try:
            client = self.client_factory()
            return True, "ok", await client.list_jobs(limit=limit)
        except CGMClientError as exc:
            return False, exc.message, []

    async def list_log_channels(self) -> tuple[bool, str, list[str]]:
        try:
            client = self.client_factory()
            return True, "ok", await client.list_log_channels()
        except CGMClientError as exc:
            return False, exc.message, []

    async def get_channel_logs(
        self,
        channel: str,
        *,
        limit: int = 200,
        level: str = "",
        keyword: str = "",
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        try:
            client = self.client_factory()
            items = await client.get_channel_logs(channel or "manager", limit=limit, level=level, keyword=keyword)
            return True, "ok", items
        except CGMClientError as exc:
            return False, exc.message, []

    async def list_log_files(self) -> tuple[bool, str, list[dict[str, Any]]]:
        try:
            client = self.client_factory()
            return True, "ok", await client.list_log_files()
        except CGMClientError as exc:
            return False, exc.message, []

    async def download_log_file_text(self, rel_path: str) -> tuple[bool, str, dict[str, Any]]:
        clean = str(rel_path or "").strip()
        if not clean or ".." in clean:
            return False, "日志路径非法", {}
        try:
            client = self.client_factory()
            raw, content_type = await client.download_log_file(clean)
            return True, "ok", {
                "path": clean,
                "filename": Path(clean).name or "log.txt",
                "content_type": content_type or "text/plain; charset=utf-8",
                "content": raw.decode("utf-8", errors="replace"),
            }
        except CGMClientError as exc:
            return False, exc.message, {}

    async def cleanup_logs(self, body: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
        opts = dict(body or {})
        raw_days = opts.get("retention_days")
        days = int(raw_days) if raw_days is not None and str(raw_days).strip() != "" else None
        try:
            client = self.client_factory()
            data, msg = await client.cleanup_logs(retention_days=days)
            return True, msg, data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def probe_gateway(self, body: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
        opts = dict(body or {})
        gid = str(opts.get("game_id") or "").strip().lower()
        path = str(opts.get("path") or "/api/health").strip() or "/api/health"
        if not gid:
            return False, "缺少 game_id", {}
        if not path.startswith("/"):
            path = "/" + path
        try:
            client = self.client_factory()
            resp = await client.game_json(gid, "GET", path, timeout=15.0)
            return True, "ok", {"game_id": gid, "path": path, "response": resp}
        except CGMClientError as exc:
            return False, exc.message, {}

    async def list_catalog(self) -> tuple[bool, str, list[dict[str, Any]]]:
        try:
            client = self.client_factory()
            items = await client.list_catalog()
            return True, "ok", items
        except CGMClientError as exc:
            return False, exc.message, []

    async def _cached_remote_head_sha(self, repo_url: str, branch: str) -> tuple[str, str]:
        key = (repo_url, branch)
        now = time.monotonic()
        cached = self._game_update_cache.get(key)
        if cached is not None:
            cached_at, cached_sha, cached_error = cached
            ttl = _GAME_UPDATE_CACHE_TTL if cached_sha else _GAME_UPDATE_FAILURE_TTL
            if now - cached_at < ttl:
                return cached_sha, cached_error
        sha, error = await _remote_head_sha(repo_url, branch)
        self._game_update_cache[key] = (now, sha, error)
        return sha, error

    async def check_game_update(self, game_id: str) -> tuple[bool, str, dict[str, object]]:
        gid = str(game_id or "").strip().lower()
        if not gid:
            return False, "缺少 game_id", {}
        try:
            client = self.client_factory()
            item = await client.get_game(gid)
        except CGMClientError as exc:
            return False, exc.message, {}

        data = item if isinstance(item, dict) else {}
        spec_raw = data.get("spec")
        inst_raw = data.get("instance")
        spec = spec_raw if isinstance(spec_raw, dict) else {}
        inst = inst_raw if isinstance(inst_raw, dict) else {}
        installed = bool(data.get("installed"))
        repo_url = str(inst.get("repo_url") or spec.get("default_repo_url") or "").strip()
        branch = str(inst.get("branch") or spec.get("default_branch") or "main").strip() or "main"
        current_sha = str(inst.get("commit_sha") or "").strip().lower()

        result: dict[str, object] = {
            "game_id": gid,
            "installed": installed,
            "branch": branch,
            "repo_url": repo_url,
            "current_sha": current_sha,
            "remote_sha": "",
            "update_available": None,
            "checkable": False,
        }
        if not installed:
            result["update_available"] = False
            return True, "未安装", result
        if not repo_url or not current_sha:
            return True, "无法检查游戏更新（缺少仓库或当前版本信息）", result

        remote_sha, error = await self._cached_remote_head_sha(repo_url, branch)
        if not remote_sha:
            result["error"] = error
            return True, "暂时无法检查游戏更新", result

        update_available = not _same_commit(current_sha, remote_sha)
        result["remote_sha"] = remote_sha
        result["update_available"] = update_available
        result["checkable"] = True
        return True, "发现游戏新版本" if update_available else "游戏已是最新版本", result

    async def get_native_status(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            data = await client.get_native_status()
            return True, "ok", data
        except CGMClientError as exc:
            return False, exc.message, {}

    async def get_game_config(self, game_id: str) -> tuple[bool, str, dict[str, Any]]:
        gid = str(game_id or "").strip().lower()
        if not gid:
            return False, "缺少 game_id", {}
        try:
            client = self.client_factory()
            data = await client.get_game_config(gid)
            normalized = dict(data)
            mode = str(normalized.get("transport_mode") or "browser").strip().lower()
            normalized["transport_mode"] = mode if mode in VALID_TRANSPORT_MODES else "browser"
            return True, "ok", normalized
        except CGMClientError as exc:
            return False, exc.message, {}

    async def update_game_config(
        self,
        game_id: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        gid = str(game_id or "").strip().lower()
        if not gid:
            return False, "缺少 game_id", {}
        payload = dict(body or {})
        if not payload:
            return False, "未提供需要更新的配置项", {}
        if "transport_mode" in payload and payload["transport_mode"] is not None:
            try:
                payload["transport_mode"] = _normalize_transport_mode(payload["transport_mode"])
            except ValueError as exc:
                return False, str(exc), {}
        try:
            client = self.client_factory()
            saved, manager_msg = await client.update_game_config(gid, payload)
            effective_mode = str(
                saved.get("transport_mode") or payload.get("transport_mode") or "browser"
            ).strip().lower()
            if effective_mode not in VALID_TRANSPORT_MODES:
                effective_mode = "browser"

            sidecar_available: bool | None = None
            native_warning = ""
            if effective_mode == "native":
                try:
                    native_st = await client.get_native_status()
                    sidecar_available = bool(native_st.get("available"))
                    if not sidecar_available:
                        native_warning = (
                            "当前 CloudGameManager 未检测到 cgm-webrtc 原生侧车，"
                            "执行任务时可能无法使用原生协议或将自动回退至浏览器模式。"
                        )
                except CGMClientError:
                    sidecar_available = None

            base_msg = manager_msg or f"已保存 {gid} 的实例配置"
            final_msg = f"{base_msg}（注意：{native_warning}）" if native_warning else base_msg
            result: dict[str, Any] = {
                **saved,
                "game_id": str(saved.get("game_id") or gid),
                "transport_mode": effective_mode,
                "manager_message": base_msg,
            }
            if sidecar_available is not None:
                result["sidecar_available"] = sidecar_available
            if native_warning:
                result["native_warning"] = native_warning
            return True, final_msg, result
        except CGMClientError as exc:
            return False, exc.message, {}

    async def game_action(
        self,
        game_id: str,
        action: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        gid = game_id.strip().lower()
        opts = dict(body or {})
        if action == "install" and "transport_mode" in opts and opts["transport_mode"] is not None:
            try:
                opts["transport_mode"] = _normalize_transport_mode(opts["transport_mode"])
            except ValueError as exc:
                return False, str(exc), {}
        try:
            client = self.client_factory()
            if action == "install":
                data = await client.install_game(gid, opts)
                self._game_update_cache.clear()
                with suppress(Exception):
                    from ..cloudgameuid_help import invalidate_help_cache

                    invalidate_help_cache()
                return True, f"已创建 {gid} 安装任务", data
            if action == "reinstall":
                data = await client.reinstall_game(gid, opts)
                self._game_update_cache.clear()
                with suppress(Exception):
                    from ..cloudgameuid_help import invalidate_help_cache

                    invalidate_help_cache()
                return True, f"已创建 {gid} 重装任务", data
            if action == "update":
                data = await client.update_game(gid, opts)
                self._game_update_cache.clear()
                return True, f"已创建 {gid} 更新任务", data
            if action == "uninstall":
                keep_data = bool(opts.get("keep_data", True))
                data = await client.uninstall_game(gid, keep_data=keep_data)
                self._game_update_cache.clear()
                with suppress(Exception):
                    from ..cloudgameuid_help import invalidate_help_cache

                    invalidate_help_cache()
                return True, f"已创建 {gid} 卸载任务", data
            if action == "start":
                data = await client.start_game(gid)
                return True, f"{gid} 已启动", data
            if action == "stop":
                data = await client.stop_game(gid)
                return True, f"{gid} 已停止", data
            if action == "restart":
                data = await client.restart_game(gid)
                return True, f"{gid} 已重启", data
            return False, f"不支持的操作: {action}", {}
        except CGMClientError as exc:
            return False, exc.message, {}

    async def get_job_status(self, job_id: str, *, include_logs: bool = True) -> tuple[bool, str, dict[str, Any]]:
        try:
            client = self.client_factory()
            job = await client.get_job(job_id)
            logs = await client.get_job_logs(job_id, limit=200) if include_logs else []
            return True, "ok", {"job": job, "logs": logs}
        except CGMClientError as exc:
            return False, exc.message, {}

    def list_schedules(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.schedules.list_all()]

    def update_schedule(self, game_id: str, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        try:
            updated = self.schedules.update(game_id, payload)
        except ValueError as exc:
            return False, str(exc), {}
        if self.on_schedule_changed is not None:
            try:
                self.on_schedule_changed(updated.game_id)
            except Exception as exc:
                logger.warning(f"[CloudGameManager] 热更新定时任务失败({updated.game_id}): {exc}")
        return True, f"已保存 {updated.display_name} 的每日调度与超时配置并即时生效", updated.to_dict()

    def migrate_legacy_okww(self, legacy_path: Path | None = None) -> tuple[bool, str, dict[str, int]]:
        target = legacy_path or OKWW_BINDINGS_PATH
        result = self.bindings.migrate_from_legacy_okww(target)
        msg = f"迁移完成：新导入 {result['imported']} 个账号，跳过已存在 {result['skipped']} 个账号。"
        return True, msg, result

    def _game_label(self, game_id: str) -> str:
        return self.schedules.get(game_id).display_name

    async def list_accounts(
        self,
        *,
        game_id: str = "",
        only_auto_daily: bool = False,
    ) -> dict[str, Any]:
        gid_filter = str(game_id or "").strip().lower()
        all_accounts = self.bindings.list_all_accounts(
            game_id=gid_filter or None,
            only_auto_daily=False,
        )
        raw_subs = await self._list_subscriptions()
        subs = [
            s
            for s in raw_subs
            if not gid_filter or str(s.get("game_id") or "").strip().lower() == gid_filter
        ]

        active_sub_pairs = {
            (str(s.get("game_id") or "").strip().lower(), str(s.get("user_id") or "").strip())
            for s in subs
        }
        active_sub_tags = {
            (
                str(s.get("game_id") or "").strip().lower(),
                str(s.get("user_id") or "").strip(),
                str(s.get("account_tag") or "").strip(),
            )
            for s in subs
            if str(s.get("account_tag") or "").strip()
        }
        auto_daily_pairs = {
            (row["game_id"], row["user_id"])
            for row in all_accounts
            if row["auto_daily"]
        }

        enriched: list[dict[str, Any]] = []
        for row in all_accounts:
            gid = row["game_id"]
            uid = row["user_id"]
            tag = row["account_tag"]
            has_sub = (gid, uid, tag) in active_sub_tags or (gid, uid) in active_sub_pairs
            item = {
                **row,
                "game_label": self._game_label(gid),
                "subscribe_active": has_sub,
            }
            if not only_auto_daily or item["auto_daily"]:
                enriched.append(item)

        orphans: list[dict[str, Any]] = []
        seen_orphans: set[tuple[str, str, str]] = set()
        for sub in subs:
            gid = str(sub.get("game_id") or "").strip().lower()
            uid = str(sub.get("user_id") or "").strip()
            tag = str(sub.get("account_tag") or "").strip()
            if not gid or not uid:
                continue
            if (gid, uid) in auto_daily_pairs:
                continue
            key = (gid, uid, tag)
            if key in seen_orphans:
                continue
            seen_orphans.add(key)
            orphans.append(
                {
                    "game_id": gid,
                    "game_label": self._game_label(gid),
                    "user_id": uid,
                    "account_tag": tag,
                    "task_name": str(sub.get("task_name") or ""),
                    "user_type": str(sub.get("user_type") or ""),
                    "group_id": str(sub.get("group_id") or ""),
                }
            )
        orphans.sort(key=lambda item: (item["game_id"], item["user_id"], item["account_tag"]))

        total_accounts = len(all_accounts)
        auto_daily_accounts = sum(1 for row in all_accounts if row["auto_daily"])
        total_subscriptions = len(subs)

        return {
            "accounts": enriched,
            "orphan_subscriptions": orphans,
            "total_accounts": total_accounts,
            "auto_daily_accounts": auto_daily_accounts,
            "total_subscriptions": total_subscriptions,
            "summary": {
                "total_accounts": total_accounts,
                "auto_daily_accounts": auto_daily_accounts,
                "total_subscriptions": total_subscriptions,
                "orphan_subscriptions": len(orphans),
            },
        }

    async def set_account_auto_daily(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        gid = str(payload.get("game_id") or "").strip().lower()
        uid = str(payload.get("user_id") or "").strip()
        alias = str(payload.get("alias") or "").strip()
        raw_enabled = payload.get("enabled")
        if not gid or not uid or not alias:
            return False, "缺少必要参数（game_id / user_id / alias）", {}
        if not isinstance(raw_enabled, bool):
            return False, "参数 enabled 必须为布尔值（true/false）", {}

        acc, status_code = self.bindings.set_auto_daily(gid, uid, alias, enabled=raw_enabled)
        if acc is None or status_code == "not_found":
            return False, f"未找到 {gid} 用户 {uid} 的绑定账号「{alias}」", {}
        if status_code == "session_invalid":
            return False, f"账号「{acc.alias}」登录态已失效，请先让用户重新登录后再开启自动每日", {}

        if not raw_enabled:
            remaining_auto = self.bindings.has_any_auto_daily(gid, uid)
            deleted_subs = 0
            subscribe_deleted = False
            if not remaining_auto:
                deleted_subs = await self._delete_subscriptions(
                    gid,
                    uid,
                    account_tags=[acc.account_tag],
                )
                subscribe_deleted = True
            msg = (
                f"已关闭 {gid} 账号「{acc.alias}」的自动每日，并同步清理自动每日推送订阅"
                if subscribe_deleted
                else f"已关闭 {gid} 账号「{acc.alias}」的自动每日（同用户仍有其他开启自动每日的账号，已保留推送订阅）"
            )
            return (
                True,
                msg,
                {
                    "game_id": gid,
                    "user_id": uid,
                    "alias": acc.alias,
                    "account_tag": acc.account_tag,
                    "auto_daily": acc.auto_daily,
                    "remaining_auto_daily": remaining_auto,
                    "subscribe_deleted": subscribe_deleted,
                    "deleted_subscriptions": deleted_subs,
                },
            )

        subs = await self._list_subscriptions()
        has_sub = any(
            str(s.get("game_id") or "").strip().lower() == gid
            and str(s.get("user_id") or "").strip() == uid
            for s in subs
        )
        msg = (
            f"已开启 {gid} 账号「{acc.alias}」的自动每日（已有推送订阅目标）"
            if has_sub
            else f"已开启 {gid} 账号「{acc.alias}」的自动每日（尚未绑定聊天推送目标，如需结果推送请让用户在聊天中重新发送开启自动每日指令）"
        )
        return (
            True,
            msg,
            {
                "game_id": gid,
                "user_id": uid,
                "alias": acc.alias,
                "account_tag": acc.account_tag,
                "auto_daily": acc.auto_daily,
                "subscribe_active": has_sub,
                "needs_chat_resubscribe": not has_sub,
            },
        )

    async def remove_account(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        gid = str(payload.get("game_id") or "").strip().lower()
        uid = str(payload.get("user_id") or "").strip()
        alias = str(payload.get("alias") or "").strip()
        if not gid or not uid or not alias:
            return False, "缺少必要参数（game_id / user_id / alias）", {}

        removed = self.bindings.unbind_account(gid, uid, alias)
        if removed is None:
            return False, f"未找到 {gid} 用户 {uid} 的绑定账号「{alias}」", {}

        remaining_auto = self.bindings.has_any_auto_daily(gid, uid)
        deleted_subs = 0
        subscribe_deleted = False
        if not remaining_auto:
            deleted_subs = await self._delete_subscriptions(
                gid,
                uid,
                account_tags=[removed.account_tag],
            )
            subscribe_deleted = True

        revoked_login = 0
        if self.login_store is not None:
            if hasattr(self.login_store, "revoke_for_account"):
                revoked_login = int(
                    self.login_store.revoke_for_account(
                        uid,
                        game_id=gid,
                        account_tag=removed.account_tag,
                    )
                )
            elif hasattr(self.login_store, "revoke_for_user"):
                revoked_login = int(self.login_store.revoke_for_user(uid))

        revoked_config = 0
        if self.config_store is not None and hasattr(self.config_store, "revoke_for_user"):
            revoked_config = int(self.config_store.revoke_for_user(uid))

        rem_accounts, new_active_alias = self.bindings.list_accounts(gid, uid)
        return (
            True,
            f"已移除 {gid} 用户 {uid} 的账号「{removed.alias}」",
            {
                "game_id": gid,
                "user_id": uid,
                "removed_alias": removed.alias,
                "removed_account_tag": removed.account_tag,
                "remaining_accounts": len(rem_accounts),
                "new_active_alias": new_active_alias,
                "subscribe_deleted": subscribe_deleted,
                "deleted_subscriptions": deleted_subs,
                "revoked_login_sessions": revoked_login,
                "revoked_config_sessions": revoked_config,
            },
        )

    async def remove_subscription(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        gid = str(payload.get("game_id") or "").strip().lower()
        uid = str(payload.get("user_id") or "").strip()
        if not gid or not uid:
            return False, "缺少必要参数（game_id / user_id）", {}

        existing_accounts, _ = self.bindings.list_accounts(gid, uid)
        all_tags = [acc.account_tag for acc in existing_accounts]
        disabled_accounts = self.bindings.disable_all_auto_daily(gid, uid)
        deleted_subs = await self._delete_subscriptions(gid, uid, account_tags=all_tags)
        return (
            True,
            f"已移除 {gid} 用户 {uid} 的自动每日订阅（关闭 {len(disabled_accounts)} 个账号自动每日，清理 {deleted_subs} 条订阅记录）",
            {
                "game_id": gid,
                "user_id": uid,
                "disabled_accounts": [acc.alias for acc in disabled_accounts],
                "deleted_subscriptions": deleted_subs,
            },
        )


_ADMIN_ROUTES_REGISTERED = False


def register_cgm_admin_page_and_api(controller: CGMAdminController) -> bool:
    """Register the GsCore Hub embedded admin page and admin-only PluginAPI endpoints."""
    global _ADMIN_ROUTES_REGISTERED

    try:
        from fastapi import Depends
        from gsuid_core.webconsole.plugin_page import (
            PluginAPI,
            api_fail,
            api_ok,
            register_plugin_page,
        )
        from gsuid_core.webconsole.web_api import require_admin
    except Exception as exc:
        logger.debug(f"[CloudGameManager] 未检测到 gsuid_core webconsole 插件页支持，跳过注册: {exc}")
        return False

    # Always re-register the plugin page (idempotent/overwrite-safe for GsCore hot-reload)
    static_dir = Path(__file__).resolve().parents[1] / "web" / "admin"
    if static_dir.is_dir() and (static_dir / "index.html").is_file():
        register_plugin_page(
            title="云游戏管理控制台",
            static_dir=static_dir,
            page_id="console",
            plugin="CloudGameUID",
            description="连接 CloudGameManager 安装云游戏、配置各游戏每日执行时间与任务超时",
            confirm_message="即将打开 CloudGameUID 管理控制台页面。",
            title_i18n={
                "zh-CN": "云游戏管理控制台",
                "en-US": "CloudGame Console",
                "ja-JP": "クラウドゲーム管理",
            },
            description_i18n={
                "zh-CN": "连接 CloudGameManager 安装云游戏、配置各游戏每日执行时间与任务超时",
                "en-US": "Install cloud games from CloudGameManager catalog and edit per-game schedules & timeouts",
                "ja-JP": "CloudGameManager からのゲーム導入および日次スケジュール・タイムアウト設定",
            },
            confirm_message_i18n={
                "zh-CN": "即将打开 CloudGameUID 管理控制台页面。",
                "en-US": "Open the CloudGameUID management console page.",
                "ja-JP": "CloudGameUID 管理コンソールページを開きます。",
            },
            icon="gamepad-2",
        )

    if _ADMIN_ROUTES_REGISTERED:
        return True

    api = PluginAPI(plugin="CloudGameUID", prefix="/api/cloudgameuid", auth=True)
    admin_dep = Depends(require_admin)

    async def _read_dict(request: Request) -> dict[str, Any]:
        try:
            raw = await request.json()
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    @api.get("/admin/overview")
    async def _admin_overview(_admin: Any = admin_dep) -> dict[str, Any]:
        return api_ok(await controller.get_overview())

    @api.put("/admin/connection")
    async def _admin_update_connection(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = controller.update_connection(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/connection/test")
    async def _admin_test_connection(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.test_connection()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/settings")
    async def _admin_get_settings(_admin: Any = admin_dep) -> dict[str, Any]:
        return api_ok(controller.get_plugin_settings())

    @api.put("/admin/settings")
    async def _admin_update_settings(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = controller.update_plugin_settings(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/queue")
    async def _admin_get_queue(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.get_queue_snapshot()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/queue/action")
    async def _admin_queue_action(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        action = str(body.get("action") or "")
        ok, msg, data = await controller.queue_action(action, body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/manager/update")
    async def _admin_manager_update_status(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.get_manager_update_status()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/manager/update/check")
    async def _admin_manager_update_check(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.check_manager_update()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/manager/update/apply")
    async def _admin_manager_update_apply(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.apply_manager_update(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/manager/update/rollback")
    async def _admin_manager_update_rollback(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.rollback_manager_update(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/manager/restart")
    async def _admin_manager_restart(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.restart_manager(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/manager/settings")
    async def _admin_get_manager_settings(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.get_manager_settings()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.put("/admin/manager/settings")
    async def _admin_update_manager_settings(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.update_manager_settings(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/browser/status")
    async def _admin_browser_status(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.get_browser_status()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/browser/action")
    async def _admin_browser_action(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.browser_action(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/browser/screenshot")
    async def _admin_browser_screenshot(
        pool: str = "task",
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.get_browser_screenshot_b64(pool=pool)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/browser/profiles")
    async def _admin_browser_profiles(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.list_browser_profiles()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.delete("/admin/browser/profiles/{game_id}/{account_tag}")
    async def _admin_delete_browser_profile(
        game_id: str,
        account_tag: str,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.delete_browser_profile(game_id, account_tag)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/native/action")
    async def _admin_native_action(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.native_action(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/jobs")
    async def _admin_list_jobs(
        limit: int = 20,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.list_jobs(limit=limit)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/logs/channels")
    async def _admin_log_channels(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.list_log_channels()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/logs/recent")
    async def _admin_log_recent(
        channel: str = "manager",
        limit: int = 200,
        level: str = "",
        keyword: str = "",
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.get_channel_logs(channel, limit=limit, level=level, keyword=keyword)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/logs/files")
    async def _admin_log_files(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.list_log_files()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/logs/files/download")
    async def _admin_log_file_download(
        path: str = "",
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.download_log_file_text(path)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/logs/cleanup")
    async def _admin_log_cleanup(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.cleanup_logs(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/gateway/probe")
    async def _admin_gateway_probe(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.probe_gateway(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/catalog")
    async def _admin_catalog(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.list_catalog()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/native/status")
    async def _admin_native_status(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = await controller.get_native_status()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/games/{game_id}/config")
    async def _admin_get_game_config(
        game_id: str,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.get_game_config(game_id)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/games/{game_id}/update/check")
    async def _admin_check_game_update(
        game_id: str,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.check_game_update(game_id)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.put("/admin/games/{game_id}/config")
    async def _admin_update_game_config(
        game_id: str,
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.update_game_config(game_id, body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/games/{game_id}/install")
    async def _admin_install_game(
        game_id: str,
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.game_action(game_id, "install", body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/games/{game_id}/reinstall")
    async def _admin_reinstall_game(
        game_id: str,
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.game_action(game_id, "reinstall", body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/games/{game_id}/update")
    async def _admin_update_game(
        game_id: str,
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.game_action(game_id, "update", body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/games/{game_id}/start")
    async def _admin_start_game(
        game_id: str,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.game_action(game_id, "start")
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/games/{game_id}/stop")
    async def _admin_stop_game(
        game_id: str,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.game_action(game_id, "stop")
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/games/{game_id}/restart")
    async def _admin_restart_game(
        game_id: str,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.game_action(game_id, "restart")
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.delete("/admin/games/{game_id}")
    async def _admin_uninstall_game(
        game_id: str,
        keep_data: bool = True,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.game_action(game_id, "uninstall", {"keep_data": keep_data})
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/jobs/{job_id}")
    async def _admin_job_status(
        job_id: str,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        ok, msg, data = await controller.get_job_status(job_id, include_logs=True)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/schedules")
    async def _admin_list_schedules(_admin: Any = admin_dep) -> dict[str, Any]:
        return api_ok(controller.list_schedules())

    @api.put("/admin/schedules/{game_id}")
    async def _admin_update_schedule(
        game_id: str,
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = controller.update_schedule(game_id, body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/migrate-legacy-okww")
    async def _admin_migrate_legacy(_admin: Any = admin_dep) -> dict[str, Any]:
        ok, msg, data = controller.migrate_legacy_okww()
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.get("/admin/accounts")
    async def _admin_list_accounts(
        game_id: str = "",
        only_auto_daily: bool = False,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        data = await controller.list_accounts(
            game_id=game_id,
            only_auto_daily=only_auto_daily,
        )
        return api_ok(data)

    @api.post("/admin/accounts/auto-daily")
    async def _admin_set_account_auto_daily(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.set_account_auto_daily(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/accounts/remove")
    async def _admin_remove_account(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.remove_account(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    @api.post("/admin/subscriptions/remove")
    async def _admin_remove_subscription(
        request: Request,
        _admin: Any = admin_dep,
    ) -> dict[str, Any]:
        body = await _read_dict(request)
        ok, msg, data = await controller.remove_subscription(body)
        return api_ok(data, msg) if ok else api_fail(msg)

    _ADMIN_ROUTES_REGISTERED = True
    return True
