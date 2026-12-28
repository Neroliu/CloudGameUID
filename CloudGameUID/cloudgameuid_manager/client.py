from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any
from urllib.parse import quote

import httpx

_SHARED_CGM_CLIENTS: dict[str, httpx.AsyncClient] = {}
_PENDING_CLOSE_TASKS: set[asyncio.Task[Any]] = set()
_MAX_SHARED_CLIENTS = 4


def _schedule_client_close(client: httpx.AsyncClient) -> None:
    if getattr(client, "is_closed", False):
        return
    with suppress(RuntimeError, Exception):
        loop = asyncio.get_running_loop()
        task = loop.create_task(client.aclose())
        _PENDING_CLOSE_TASKS.add(task)
        task.add_done_callback(_PENDING_CLOSE_TASKS.discard)


def _get_shared_cgm_client(base_url: str, timeout: float) -> httpx.AsyncClient:
    client = _SHARED_CGM_CLIENTS.get(base_url)
    if client is None or getattr(client, "is_closed", False):
        if len(_SHARED_CGM_CLIENTS) >= _MAX_SHARED_CLIENTS:
            oldest_key = next(iter(_SHARED_CGM_CLIENTS))
            evicted = _SHARED_CGM_CLIENTS.pop(oldest_key, None)
            if evicted is not None:
                _schedule_client_close(evicted)
        client = httpx.AsyncClient(timeout=timeout)
        _SHARED_CGM_CLIENTS[base_url] = client
    return client


async def close_cgm_http_clients() -> None:
    """Close all pooled CloudGameManager httpx.AsyncClient instances on shutdown/reload."""
    clients = list(_SHARED_CGM_CLIENTS.values())
    _SHARED_CGM_CLIENTS.clear()
    for client in clients:
        with suppress(Exception):
            await client.aclose()


class CGMClientError(Exception):
    """Error raised when communicating with CloudGameManager or a proxied child game backend."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        code: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.payload = payload if isinstance(payload, dict) else None


class CGMAuthError(CGMClientError):
    """Raised on HTTP 401/403 from CloudGameManager."""


class CGMMaintenanceError(CGMClientError):
    """Raised when a child game backend reports HTTP 503 maintenance."""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message, status_code=503, code="MAINTENANCE")
        self.detail = detail or message


class CloudGameManagerClient:
    """Async HTTP client for CloudGameManager gateway, catalog, queue, and proxied game APIs."""

    def __init__(
        self,
        base_url: str,
        access_token: str = "",
        timeout: float = 30.0,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        if not self.base_url:
            raise CGMClientError("未配置 CloudGameManager 服务端地址（CGMServerUrl）")
        if not self.base_url.startswith(("http://", "https://")):
            self.base_url = f"http://{self.base_url}"
        self.access_token = access_token.strip()
        self.timeout = max(3.0, float(timeout))
        self._injected_client = http_client

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def _client(self) -> httpx.AsyncClient:
        if self._injected_client is not None:
            return self._injected_client
        return _get_shared_cgm_client(self.base_url, self.timeout)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        require_success: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            resp = await self._client().request(
                method,
                url,
                json=json_body,
                params=params,
                headers=self._headers(),
                timeout=timeout or self.timeout,
            )
        except httpx.TimeoutException as err:
            raise CGMClientError(f"请求 CloudGameManager 超时 ({path}): {err}") from err
        except httpx.HTTPError as err:
            raise CGMClientError(f"无法连接 CloudGameManager ({self.base_url}): {err}") from err

        try:
            payload = resp.json()
        except ValueError:
            payload = None

        if resp.status_code in (401, 403):
            msg = (
                str(payload.get("message") or "")
                if isinstance(payload, dict)
                else f"鉴权失败 (HTTP {resp.status_code})"
            )
            raise CGMAuthError(
                msg or "CloudGameManager 访问令牌无效或缺失",
                status_code=resp.status_code,
                code="UNAUTHORIZED",
            )

        if resp.status_code == 503 and isinstance(payload, dict):
            code = str(payload.get("code") or "")
            msg = str(payload.get("message") or "")
            if "维护" in msg or code == "MAINTENANCE" or (
                isinstance(payload.get("data"), dict) and payload["data"].get("state") == "maintenance"
            ):
                raise CGMMaintenanceError(msg or "游戏服务器维护中", detail=msg or "游戏服务器维护中")

        if resp.status_code >= 400:
            msg = ""
            code = ""
            if isinstance(payload, dict):
                msg = str(payload.get("message") or payload.get("detail") or "")
                code = str(payload.get("code") or "")
            raise CGMClientError(
                msg or f"CloudGameManager 返回 HTTP {resp.status_code}",
                status_code=resp.status_code,
                code=code,
                payload=payload if isinstance(payload, dict) else None,
            )

        if not isinstance(payload, dict):
            raise CGMClientError(f"CloudGameManager 返回非 JSON 响应 ({path})", status_code=resp.status_code)

        if require_success and payload.get("success") is False:
            raise CGMClientError(
                str(payload.get("message") or f"请求失败 ({path})"),
                status_code=resp.status_code,
                code=str(payload.get("code") or ""),
            )
        return payload

    async def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[bytes, str]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            resp = await self._client().request(
                method,
                url,
                params=params,
                headers=self._headers(),
                timeout=timeout or self.timeout,
            )
        except httpx.TimeoutException as err:
            raise CGMClientError(f"请求 CloudGameManager 超时 ({path}): {err}") from err
        except httpx.HTTPError as err:
            raise CGMClientError(f"无法连接 CloudGameManager ({self.base_url}): {err}") from err

        if resp.status_code in (401, 403):
            raise CGMAuthError("CloudGameManager 访问令牌无效", status_code=resp.status_code)
        if resp.status_code == 404:
            return b"", "application/octet-stream"
        if resp.status_code >= 400:
            raise CGMClientError(f"获取二进制资源失败 (HTTP {resp.status_code})", status_code=resp.status_code)
        content_type = resp.headers.get("content-type", "image/png").split(";")[0].strip()
        return resp.content, content_type or "image/png"

    # ── Manager Core / Catalog / Lifecycle / Jobs ──

    async def health(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/health", timeout=10.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def check_auth(self) -> dict[str, Any]:
        payload = await self._request_json("POST", "/api/auth", json_body={}, timeout=10.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def get_system_info(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/manager/system-info")
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def get_manager_settings(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/manager/settings", timeout=15.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def update_manager_settings(self, settings: dict[str, Any]) -> tuple[dict[str, Any], str]:
        payload = await self._request_json(
            "PUT",
            "/api/manager/settings",
            json_body=dict(settings or {}),
            timeout=20.0,
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        msg = str(payload.get("message") or "").strip()
        return data, msg

    async def get_native_status(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/native/status", timeout=10.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def native_action(self, action: str, *, force: bool = False) -> tuple[dict[str, Any], str]:
        act = action.strip().lower()
        body: dict[str, Any] = {} if act == "start" else {"force": bool(force)}
        payload = await self._request_json("POST", f"/api/native/{act}", json_body=body, timeout=30.0)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        msg = str(payload.get("message") or "").strip()
        return data, msg

    async def get_browser_status(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/browser/status", timeout=10.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def browser_action(
        self,
        action: str,
        *,
        pool: str = "task",
        force: bool = False,
        game_id: str = "",
        account_tag: str = "",
    ) -> tuple[dict[str, Any], str]:
        act = action.strip().lower()
        body: dict[str, Any] = {"pool": pool or "task"}
        if act != "start":
            body["force"] = bool(force)
        if game_id:
            body["game_id"] = game_id
        if account_tag:
            body["account_tag"] = account_tag
        payload = await self._request_json("POST", f"/api/browser/{act}", json_body=body, timeout=30.0)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        msg = str(payload.get("message") or "").strip()
        return data, msg

    async def get_browser_screenshot(self, *, pool: str = "task") -> tuple[bytes, str]:
        return await self._request_bytes(
            "GET",
            "/api/browser/screenshot",
            params={"pool": pool or "task"},
            timeout=20.0,
        )

    async def list_browser_profiles(self) -> list[dict[str, Any]]:
        payload = await self._request_json("GET", "/api/browser/profiles", timeout=15.0)
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def delete_browser_profile(self, game_id: str, account_tag: str) -> str:
        gid = quote(game_id.strip(), safe="")
        tag = quote(account_tag.strip(), safe="")
        payload = await self._request_json("DELETE", f"/api/browser/profiles/{gid}/{tag}", timeout=15.0)
        return str(payload.get("message") or "已删除浏览器 Profile").strip()

    async def list_log_channels(self) -> list[str]:
        payload = await self._request_json("GET", "/api/logs/channels", timeout=10.0)
        data = payload.get("data")
        return [str(x) for x in data] if isinstance(data, list) else []

    async def get_channel_logs(
        self,
        channel: str,
        *,
        limit: int = 200,
        level: str = "",
        keyword: str = "",
    ) -> list[dict[str, Any]]:
        ch = quote(channel.strip(), safe="")
        params: dict[str, Any] = {"limit": max(1, min(2000, int(limit)))}
        if level:
            params["level"] = level
        if keyword:
            params["keyword"] = keyword
        payload = await self._request_json("GET", f"/api/logs/{ch}", params=params, timeout=15.0)
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def list_log_files(self) -> list[dict[str, Any]]:
        payload = await self._request_json("GET", "/api/logs/files", timeout=15.0)
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def download_log_file(self, rel_path: str) -> tuple[bytes, str]:
        safe_path = quote(rel_path.lstrip("/"), safe="/")
        return await self._request_bytes("GET", f"/api/logs/files/{safe_path}", timeout=30.0)

    async def cleanup_logs(self, *, retention_days: int | None = None) -> tuple[dict[str, Any], str]:
        body: dict[str, Any] = {}
        if retention_days is not None:
            body["retention_days"] = int(retention_days)
        payload = await self._request_json("POST", "/api/logs/cleanup", json_body=body, timeout=30.0)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        msg = str(payload.get("message") or "过期日志清理完成").strip()
        return data, msg

    async def get_game_config(self, game_id: str) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json("GET", f"/api/manager/games/{gid}/config")
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def update_game_config(
        self,
        game_id: str,
        config: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json(
            "PUT",
            f"/api/manager/games/{gid}/config",
            json_body=dict(config or {}),
            timeout=max(self.timeout, 60.0),
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        msg = str(payload.get("message") or "").strip()
        return data, msg

    async def get_manager_update_status(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/manager/update/status", timeout=15.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def check_manager_update(self) -> dict[str, Any]:
        payload = await self._request_json("POST", "/api/manager/update/check", json_body={}, timeout=30.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def apply_manager_update(
        self,
        *,
        restart: bool = True,
        force: bool = False,
        update_webui: bool = True,
    ) -> dict[str, Any]:
        payload = await self._request_json(
            "POST",
            "/api/manager/update/apply",
            json_body={
                "restart": bool(restart),
                "force": bool(force),
                "update_webui": bool(update_webui),
            },
            timeout=30.0,
        )
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def rollback_manager_update(
        self,
        *,
        restart: bool = True,
        force: bool = False,
    ) -> tuple[dict[str, Any], str]:
        payload = await self._request_json(
            "POST",
            "/api/manager/update/rollback",
            json_body={"restart": bool(restart), "force": bool(force)},
            timeout=30.0,
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        msg = str(payload.get("message") or "已触发回滚").strip()
        return data, msg

    async def restart_manager(self, *, force: bool = False) -> tuple[dict[str, Any], str]:
        payload = await self._request_json(
            "POST",
            "/api/manager/restart",
            json_body={"force": bool(force)},
            timeout=20.0,
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        msg = str(payload.get("message") or "正在重启 CloudGameManager").strip()
        return data, msg

    async def check_game_update(self, game_id: str) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json("POST", f"/api/manager/games/{gid}/check-update", json_body={}, timeout=20.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def reinstall_game(self, game_id: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json(
            "POST",
            f"/api/manager/games/{gid}/reinstall",
            json_body=options or {},
        )
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def list_jobs(self, *, limit: int = 30) -> list[dict[str, Any]]:
        payload = await self._request_json("GET", "/api/manager/jobs", params={"limit": limit}, timeout=15.0)
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def list_catalog(self) -> list[dict[str, Any]]:
        payload = await self._request_json("GET", "/api/manager/catalog")
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def list_gateway_games(self) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/gateway/games")
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def get_game(self, game_id: str) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json("GET", f"/api/manager/games/{gid}")
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def install_game(self, game_id: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json(
            "POST",
            f"/api/manager/games/{gid}/install",
            json_body=options or {},
        )
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def update_game(self, game_id: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json(
            "POST",
            f"/api/manager/games/{gid}/update",
            json_body=options or {},
        )
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def uninstall_game(self, game_id: str, *, keep_data: bool = True) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json(
            "DELETE",
            f"/api/manager/games/{gid}",
            params={"keep_data": "true" if keep_data else "false"},
        )
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def start_game(self, game_id: str) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json("POST", f"/api/manager/games/{gid}/start", json_body={}, timeout=60.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def stop_game(self, game_id: str) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json("POST", f"/api/manager/games/{gid}/stop", json_body={})
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def restart_game(self, game_id: str) -> dict[str, Any]:
        gid = quote(game_id.strip().lower(), safe="")
        payload = await self._request_json("POST", f"/api/manager/games/{gid}/restart", json_body={}, timeout=60.0)
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def get_job(self, job_id: str) -> dict[str, Any]:
        jid = quote(job_id.strip(), safe="")
        payload = await self._request_json("GET", f"/api/manager/jobs/{jid}")
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def get_job_logs(self, job_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        jid = quote(job_id.strip(), safe="")
        payload = await self._request_json("GET", f"/api/manager/jobs/{jid}/logs", params={"limit": limit})
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    # ── Global Serialized Queue ──

    async def get_queue_snapshot(self, *, history_limit: int = 20) -> dict[str, Any]:
        payload = await self._request_json("GET", "/api/queue", params={"history_limit": history_limit})
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    async def submit_task(
        self,
        *,
        game_id: str,
        kind: str = "run_tasks",
        account_tag: str = "default",
        payload: dict[str, Any] | None = None,
        source: str = "cloudgameuid",
        requester: dict[str, Any] | None = None,
        priority: int | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "game_id": game_id.strip().lower(),
            "kind": kind,
            "account_tag": account_tag,
            "payload": dict(payload or {}),
            "source": source,
            "requester": dict(requester or {}),
        }
        if priority is not None:
            body["priority"] = int(priority)
        if timeout_sec is not None:
            body["timeout_sec"] = int(timeout_sec)
        resp = await self._request_json("POST", "/api/queue/tasks", json_body=body)
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    async def get_task(self, task_id: str) -> dict[str, Any]:
        tid = quote(task_id.strip(), safe="")
        resp = await self._request_json("GET", f"/api/queue/tasks/{tid}")
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    async def cancel_task(self, task_id: str, *, reason: str = "cancelled by CloudGameUID") -> dict[str, Any]:
        tid = quote(task_id.strip(), safe="")
        resp = await self._request_json(
            "POST",
            f"/api/queue/tasks/{tid}/cancel",
            json_body={"reason": reason},
        )
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    async def complete_login_session(
        self,
        task_id: str,
        *,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        tid = quote(task_id.strip(), safe="")
        resp = await self._request_json(
            "POST",
            f"/api/queue/tasks/{tid}/complete",
            json_body=result or {"completed": True},
        )
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    async def stop_current_queue_task(self, *, pool: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"pool": pool} if pool else {}
        resp = await self._request_json("POST", "/api/queue/stop-current", json_body=body)
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    async def clear_waiting_queue(self, *, pool: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"pool": pool} if pool else {}
        resp = await self._request_json("POST", "/api/queue/clear", json_body=body)
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    # ── Proxied Game Backend APIs (/api/games/{game_id}/...) ──

    @staticmethod
    def _game_path(game_id: str, subpath: str) -> str:
        gid = quote(game_id.strip().lower(), safe="")
        return f"/api/games/{gid}/{subpath.lstrip('/')}"

    async def game_json(
        self,
        game_id: str,
        method: str,
        subpath: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        auto_wake: bool = False,
        timeout: float | None = None,
        require_success: bool = False,
    ) -> dict[str, Any]:
        q = dict(params or {})
        if auto_wake:
            q["auto_wake"] = "true"
        return await self._request_json(
            method,
            self._game_path(game_id, subpath),
            json_body=json_body,
            params=q or None,
            timeout=timeout,
            require_success=require_success,
        )

    async def game_bytes(
        self,
        game_id: str,
        subpath: str,
        *,
        params: dict[str, Any] | None = None,
        auto_wake: bool = False,
        timeout: float | None = None,
    ) -> tuple[bytes, str]:
        q = dict(params or {})
        if auto_wake:
            q["auto_wake"] = "true"
        return await self._request_bytes(
            "GET",
            self._game_path(game_id, subpath),
            params=q or None,
            timeout=timeout,
        )

    async def list_game_tasks(self, game_id: str, *, auto_wake: bool = True) -> Any:
        payload = await self.game_json(
            game_id,
            "GET",
            "/api/tasks",
            auto_wake=auto_wake,
            timeout=max(self.timeout, 45.0),
            require_success=True,
        )
        return payload.get("data")

    async def get_task_config(self, game_id: str, task_id: str, *, auto_wake: bool = True) -> dict[str, Any]:
        tid = quote(task_id.strip(), safe="")
        payload = await self.game_json(
            game_id,
            "GET",
            f"/api/tasks/{tid}/config",
            auto_wake=auto_wake,
            timeout=max(self.timeout, 45.0),
            require_success=True,
        )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    async def list_game_workflows(self, game_id: str, *, auto_wake: bool = False) -> list[Any]:
        try:
            payload = await self.game_json(
                game_id,
                "GET",
                "/api/workflows",
                auto_wake=auto_wake,
                require_success=True,
            )
            data = payload.get("data")
            return list(data) if isinstance(data, list) else []
        except CGMClientError:
            return []

    async def get_game_screenshot(self, game_id: str) -> tuple[bytes, str]:
        return await self.game_bytes(game_id, "/api/backend/screenshot", timeout=20.0)

    async def get_game_cloud_status(self, game_id: str) -> dict[str, Any]:
        try:
            payload = await self.game_json(
                game_id,
                "GET",
                "/api/cloudgame/status",
                auto_wake=False,
                timeout=8.0,
                require_success=False,
            )
        except CGMClientError:
            return {}
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    async def get_game_logs(self, game_id: str, *, limit: int = 40) -> list[Any]:
        payload = await self.game_json(
            game_id,
            "GET",
            "/api/backend/logs",
            params={"limit": limit},
            require_success=True,
        )
        data = payload.get("data")
        if isinstance(data, list):
            return list(data)
        if isinstance(data, dict) and isinstance(data.get("logs"), list):
            return list(data["logs"])
        return []

    # ── Proxied Cloud-Game Login Endpoints ──

    async def cloudgame_start(
        self,
        game_id: str,
        *,
        account_tag: str,
        purpose: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"account_tag": account_tag}
        if purpose:
            body["purpose"] = purpose
        payload = await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/start",
            json_body=body,
            timeout=max(self.timeout, 90.0),
            require_success=False,
        )
        return payload

    async def cloudgame_stop(self, game_id: str, *, purpose: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"purpose": purpose} if purpose else {}
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/stop",
            json_body=body,
            require_success=False,
        )

    async def login_status(self, game_id: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "GET",
            "/api/cloudgame/login/status",
            require_success=False,
        )

    async def login_open(
        self,
        game_id: str,
        *,
        force: bool = False,
        account_tag: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"force": bool(force)}
        if account_tag:
            body["account_tag"] = account_tag
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/login/open",
            json_body=body,
            require_success=False,
        )

    async def login_phone(self, game_id: str, phone: str, *, agree: bool = True) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/login/phone",
            json_body={"phone": phone, "agree": bool(agree)},
            require_success=False,
        )

    async def login_password(self, game_id: str, password: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/login/password",
            json_body={"password": password},
            require_success=False,
        )

    async def login_code_send(self, game_id: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/login/code/send",
            json_body={},
            require_success=False,
        )

    async def login_code_input(self, game_id: str, code: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/login/code/input",
            json_body={"code": code},
            require_success=False,
        )

    async def login_submit(self, game_id: str, *, account_tag: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/login/submit",
            json_body={"account_tag": account_tag},
            require_success=False,
        )

    async def login_sms_send(self, game_id: str, phone: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/sms/send",
            json_body={"phone": phone},
            require_success=False,
        )

    async def login_sms_verify(self, game_id: str, code: str, *, account_tag: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/sms/verify",
            json_body={"code": code, "account_tag": account_tag},
            require_success=False,
        )

    async def login_captcha(self, game_id: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "GET",
            "/api/cloudgame/login/captcha",
            require_success=False,
        )

    async def login_captcha_image(self, game_id: str) -> tuple[bytes, str]:
        return await self.game_bytes(game_id, "/api/cloudgame/login/captcha/image")

    async def login_captcha_interact(
        self,
        game_id: str,
        action: str,
        params: dict[str, Any],
        *,
        wait_after: float = 1.5,
    ) -> dict[str, Any]:
        try:
            return await self.game_json(
                game_id,
                "POST",
                "/api/cloudgame/login/captcha/interact",
                json_body={"action": action, "params": params, "wait_after": wait_after},
                require_success=False,
            )
        except CGMClientError as err:
            if err.status_code == 400 and isinstance(err.payload, dict):
                return {**err.payload, "success": False}
            raise

    async def login_wanmei_prepare(
        self,
        game_id: str,
        *,
        session_id: str = "",
    ) -> dict[str, Any]:
        try:
            return await self.game_json(
                game_id,
                "POST",
                "/api/cloudgame/login/wanmei/prepare",
                json_body={"session_id": session_id},
                require_success=False,
            )
        except CGMClientError as err:
            if err.status_code == 400 and isinstance(err.payload, dict):
                return {**err.payload, "success": False}
            raise

    async def login_wanmei_sms_send(
        self,
        game_id: str,
        *,
        session_id: str,
        phone: str,
        cap_ticket: str,
        sec_code: str,
        area_code_id: int = 1,
        app_id: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "session_id": session_id,
            "phone": phone,
            "cap_ticket": cap_ticket,
            "sec_code": sec_code,
            "area_code_id": int(area_code_id),
        }
        if app_id:
            body["app_id"] = app_id
        try:
            return await self.game_json(
                game_id,
                "POST",
                "/api/cloudgame/login/wanmei/sms/send",
                json_body=body,
                require_success=False,
            )
        except CGMClientError as err:
            if err.status_code == 400 and isinstance(err.payload, dict):
                return {**err.payload, "success": False}
            raise

    async def login_wanmei_submit(
        self,
        game_id: str,
        *,
        session_id: str,
        phone: str,
        sms_code: str,
        cap_ticket: str,
        sec_code: str,
        account_tag: str,
        area_code_id: int = 1,
        app_id: str = "",
        auto_start: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "session_id": session_id,
            "phone": phone,
            "sms_code": sms_code,
            "cap_ticket": cap_ticket,
            "sec_code": sec_code,
            "account_tag": account_tag,
            "area_code_id": int(area_code_id),
            "auto_start": bool(auto_start),
        }
        if app_id:
            body["app_id"] = app_id
        try:
            return await self.game_json(
                game_id,
                "POST",
                "/api/cloudgame/login/wanmei/submit",
                json_body=body,
                timeout=max(self.timeout, 60.0),
                require_success=False,
            )
        except CGMClientError as err:
            if err.status_code == 400 and isinstance(err.payload, dict):
                return {**err.payload, "success": False}
            raise

    async def login_qrcode_start(self, game_id: str, *, account_tag: str = "") -> dict[str, Any]:
        # m7a, bgi & zzz expose POST /api/cloudgame/login/qrcode/start;
        # okef & oknte expose GET /api/cloudgame/login/qrcode?refresh=false
        body: dict[str, Any] = {"account_tag": account_tag} if account_tag else {}
        try:
            return await self.game_json(
                game_id,
                "POST",
                "/api/cloudgame/login/qrcode/start",
                json_body=body,
                require_success=False,
            )
        except CGMClientError as err:
            if err.status_code != 404:
                raise
        return await self.game_json(
            game_id,
            "GET",
            "/api/cloudgame/login/qrcode",
            params={"refresh": "false"},
            require_success=False,
        )

    async def login_qrcode_refresh(self, game_id: str, *, account_tag: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"account_tag": account_tag} if account_tag else {}
        try:
            return await self.game_json(
                game_id,
                "POST",
                "/api/cloudgame/login/qrcode/refresh",
                json_body=body,
                require_success=False,
            )
        except CGMClientError as err:
            if err.status_code != 404:
                raise
        return await self.game_json(
            game_id,
            "GET",
            "/api/cloudgame/login/qrcode",
            params={"refresh": "true"},
            require_success=False,
        )

    async def login_qrcode_image(self, game_id: str) -> tuple[bytes, str]:
        img, media = await self.game_bytes(game_id, "/api/cloudgame/login/qrcode/image")
        if img:
            return img, media
        return await self.game_bytes(game_id, "/api/cloudgame/qrcode")

    async def login_text(self, game_id: str, text: str) -> dict[str, Any]:
        return await self.game_json(
            game_id,
            "POST",
            "/api/cloudgame/login/text",
            json_body={"text": text},
            require_success=False,
        )
