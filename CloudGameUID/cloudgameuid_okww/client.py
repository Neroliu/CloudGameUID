from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

EXIT_OK = 0
EXIT_MAINTENANCE = 10
EXIT_LOGIN_REQUIRED = 20


class OKWWClientError(Exception):
    """Error raised when communicating with OK-WW Headless Cloud server."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class OKWWMaintenanceError(OKWWClientError):
    """Raised when OK-WW server reports HTTP 503 server maintenance."""

    def __init__(
        self,
        message: str,
        *,
        detail: str = "",
        maintenance_info: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, status_code=503)
        self.detail = detail or message
        self.maintenance_info = maintenance_info or {}


@dataclass(slots=True)
class OKWWTaskStatus:
    running: bool = False
    current_task: str = ""
    current_task_name: str = ""
    queue: list[str] = field(default_factory=list)
    last_result: str = ""  # success | error | login_required | maintenance | ""
    last_exit_code: int = EXIT_OK
    last_error: str = ""
    started_at: str = ""
    finished_at: str = ""

    @property
    def is_running(self) -> bool:
        return self.running

    @classmethod
    def from_payload(cls, data: Any) -> OKWWTaskStatus:
        if not isinstance(data, dict):
            return cls()
        raw_queue = data.get("queue")
        queue = [str(item) for item in raw_queue] if isinstance(raw_queue, list) else []
        raw_code = data.get("last_exit_code", EXIT_OK)
        exit_code = int(raw_code) if isinstance(raw_code, int) else EXIT_OK
        return cls(
            running=bool(data.get("running", False)),
            current_task=str(data.get("current_task") or ""),
            current_task_name=str(data.get("current_task_name") or ""),
            queue=queue,
            last_result=str(data.get("last_result") or ""),
            last_exit_code=exit_code,
            last_error=str(data.get("last_error") or ""),
            started_at=str(data.get("started_at") or ""),
            finished_at=str(data.get("finished_at") or ""),
        )


@dataclass(slots=True)
class OKWWCloudStatus:
    state: str = "stopped"
    connected: bool = False
    url: str = ""
    frame_source: str = "none"
    queue_info: str = ""
    maintenance: dict[str, Any] | None = None

    @property
    def is_logged_in(self) -> bool:
        return self.state in {"logged_in_lobby", "in_queue", "in_game"}

    @property
    def is_maintenance(self) -> bool:
        return self.state == "maintenance"

    @classmethod
    def from_payload(cls, data: Any) -> OKWWCloudStatus:
        if not isinstance(data, dict):
            return cls()
        maint = data.get("maintenance")
        return cls(
            state=str(data.get("state") or "stopped"),
            connected=bool(data.get("connected", False)),
            url=str(data.get("url") or ""),
            frame_source=str(data.get("frame_source") or "none"),
            queue_info=str(data.get("queue_info") or ""),
            maintenance=dict(maint) if isinstance(maint, dict) else None,
        )


def normalize_base_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if not url:
        raise OKWWClientError("未配置 OK-WW 服务端地址，请在插件配置页面填写 OKWWServerUrl")
    if not url.startswith(("http://", "https://")):
        raise OKWWClientError("OK-WW 服务端地址格式无效，请以 http:// 或 https:// 开头")
    return url


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _extract_error_message(response: httpx.Response, fallback: str) -> str:
    payload = _safe_json(response)
    if isinstance(payload, dict):
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    text = response.text.strip()
    if text and len(text) <= 200:
        return text
    return fallback


class OKWWClient:
    """Async HTTP client for OK-WW Headless Cloud Gaming Server (plugins/headless_cloud/server.py)."""

    def __init__(
        self,
        base_url: str,
        access_token: str = "",
        timeout: float = 30.0,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.access_token = access_token.strip()
        self.timeout = max(5.0, float(timeout))
        self._client_factory = client_factory or httpx.AsyncClient

    def _headers(self, *, include_auth: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {}
        if include_auth and self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        include_auth: bool = True,
        timeout: float | None = None,
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        req_timeout = max(5.0, float(timeout)) if timeout is not None else self.timeout
        try:
            async with self._client_factory(timeout=req_timeout) as client:
                response = await client.request(
                    method,
                    url,
                    headers=self._headers(include_auth=include_auth),
                    json=json_body,
                    params=params,
                )
        except httpx.TimeoutException as exc:
            raise OKWWClientError("请求 OK-WW 服务端超时，请检查服务是否在线") from exc
        except httpx.RequestError as exc:
            raise OKWWClientError("无法连接到 OK-WW 服务端，请检查地址与网络") from exc

        if response.status_code == 401:
            raise OKWWClientError(
                "OK-WW 访问令牌校验失败，请检查配置项 OKWWAccessToken",
                status_code=401,
            )
        return response

    async def _request_envelope(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        include_auth: bool = True,
        allow_business_failure: bool = False,
        timeout: float | None = None,
    ) -> tuple[bool, str, Any]:
        response = await self._request(
            method,
            path,
            json_body=json_body,
            params=params,
            include_auth=include_auth,
            timeout=timeout,
        )
        payload = _safe_json(response)
        if response.status_code == 503:
            msg = _extract_error_message(response, "云·鸣潮服务器维护中")
            data = payload.get("data") if isinstance(payload, dict) else {}
            maint_info = data.get("maintenance") if isinstance(data, dict) else {}
            detail = (
                str(maint_info.get("detail") or msg)
                if isinstance(maint_info, dict)
                else msg
            )
            raise OKWWMaintenanceError(
                msg,
                detail=detail,
                maintenance_info=maint_info if isinstance(maint_info, dict) else {},
            )
        if response.status_code == 409:
            msg = _extract_error_message(response, "OK-WW 服务端已有任务正在运行")
            raise OKWWClientError(msg, status_code=409)
        if response.status_code >= 400:
            msg = _extract_error_message(
                response, f"OK-WW 服务端返回错误 (HTTP {response.status_code})"
            )
            raise OKWWClientError(msg, status_code=response.status_code)
        if not isinstance(payload, dict):
            raise OKWWClientError(
                "OK-WW 服务端返回了无法解析的响应格式", status_code=response.status_code
            )

        success = bool(payload.get("success", False))
        message = str(payload.get("message") or "")
        data = payload.get("data")
        if not success and not allow_business_failure:
            raise OKWWClientError(message or "OK-WW 服务端返回失败", status_code=response.status_code)
        return success, message, data

    async def check_health(self) -> dict[str, Any]:
        _, _, data = await self._request_envelope("GET", "/api/health", include_auth=False)
        return data if isinstance(data, dict) else {}

    async def check_auth(self) -> tuple[bool, str]:
        response = await self._request(
            "POST",
            "/api/auth",
            json_body={"token": self.access_token},
            include_auth=False,
        )
        payload = _safe_json(response)
        if isinstance(payload, dict):
            return bool(payload.get("success", False)), str(payload.get("message") or "")
        if response.status_code == 200:
            return True, "authorized"
        return False, f"HTTP {response.status_code}"

    async def get_system_info(self) -> dict[str, Any]:
        _, _, data = await self._request_envelope("GET", "/api/app/system-info")
        return data if isinstance(data, dict) else {}

    async def list_tasks(self) -> list[dict[str, Any]]:
        _, _, data = await self._request_envelope("GET", "/api/tasks")
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    async def get_task_status(self) -> OKWWTaskStatus:
        _, _, data = await self._request_envelope("GET", "/api/task/status")
        return OKWWTaskStatus.from_payload(data)

    async def run_tasks(
        self,
        tasks: list[str],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = False,
    ) -> tuple[bool, str]:
        body: dict[str, Any] = {
            "tasks": tasks,
            "exit_browser_after": bool(exit_browser_after),
            "notify": bool(notify),
        }
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        success, message, _ = await self._request_envelope(
            "POST",
            "/api/task/run",
            json_body=body,
            allow_business_failure=True,
        )
        return success, message

    async def run_single_task(
        self,
        task_name: str,
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = False,
    ) -> tuple[bool, str]:
        body: dict[str, Any] = {
            "task": task_name,
            "exit_browser_after": bool(exit_browser_after),
            "notify": bool(notify),
        }
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        success, message, _ = await self._request_envelope(
            "POST",
            "/api/task/single",
            json_body=body,
            allow_business_failure=True,
        )
        return success, message

    async def stop_task(self) -> tuple[bool, str]:
        success, message, _ = await self._request_envelope(
            "POST",
            "/api/task/stop",
            allow_business_failure=True,
        )
        return success, message

    async def get_cloud_status(self, *, inspect: bool = True) -> OKWWCloudStatus:
        _, _, data = await self._request_envelope(
            "GET",
            "/api/cloudgame/status",
            params={"inspect": "true" if inspect else "false"},
        )
        return OKWWCloudStatus.from_payload(data)

    async def start_browser(self, *, account_tag: str | None = None) -> OKWWCloudStatus:
        body: dict[str, Any] = {}
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        _, _, data = await self._request_envelope(
            "POST",
            "/api/cloudgame/start",
            json_body=body,
            timeout=max(self.timeout, 60.0),
        )
        return OKWWCloudStatus.from_payload(data)

    async def stop_browser(self) -> OKWWCloudStatus:
        _, _, data = await self._request_envelope("POST", "/api/cloudgame/stop")
        return OKWWCloudStatus.from_payload(data)

    async def restart_browser(self) -> OKWWCloudStatus:
        _, _, data = await self._request_envelope(
            "POST",
            "/api/backend/restart",
            timeout=max(self.timeout, 60.0),
        )
        return OKWWCloudStatus.from_payload(data)

    async def stop_backend(self) -> OKWWCloudStatus:
        _, _, data = await self._request_envelope("POST", "/api/backend/stop")
        return OKWWCloudStatus.from_payload(data)

    async def enter_game(
        self,
        *,
        account_tag: str | None = None,
        timeout: float = 90.0,
    ) -> tuple[bool, str, dict[str, Any]]:
        body: dict[str, Any] = {"timeout": float(timeout)}
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        success, message, data = await self._request_envelope(
            "POST",
            "/api/cloudgame/enter",
            json_body=body,
            allow_business_failure=True,
            timeout=max(self.timeout, float(timeout) + 15.0),
        )
        return success, message, data if isinstance(data, dict) else {}

    async def reload_page(self) -> tuple[bool, str]:
        success, message, _ = await self._request_envelope(
            "POST",
            "/api/cloudgame/reload",
            allow_business_failure=True,
        )
        return success, message

    async def sms_send_code(self, phone: str) -> tuple[bool, str, dict[str, Any]]:
        response = await self._request(
            "POST",
            "/api/cloudgame/sms/send",
            json_body={"phone": phone},
        )
        payload = _safe_json(response)
        if response.status_code == 503:
            msg = _extract_error_message(response, "云·鸣潮服务器维护中")
            raise OKWWMaintenanceError(msg, detail=msg)
        if isinstance(payload, dict):
            data = payload.get("data")
            return (
                bool(payload.get("success", False)),
                str(payload.get("message") or ""),
                data if isinstance(data, dict) else {},
            )
        raise OKWWClientError(
            _extract_error_message(response, "发送短信验证码失败"),
            status_code=response.status_code,
        )

    async def sms_verify_code(
        self,
        code: str,
        *,
        account_tag: str | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        body: dict[str, Any] = {"code": code}
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        response = await self._request(
            "POST",
            "/api/cloudgame/sms/verify",
            json_body=body,
            timeout=max(self.timeout, 30.0),
        )
        payload = _safe_json(response)
        if response.status_code == 503:
            msg = _extract_error_message(response, "云·鸣潮服务器维护中")
            raise OKWWMaintenanceError(msg, detail=msg)
        if isinstance(payload, dict):
            data = payload.get("data")
            return (
                bool(payload.get("success", False)),
                str(payload.get("message") or ""),
                data if isinstance(data, dict) else {},
            )
        raise OKWWClientError(
            _extract_error_message(response, "提交验证码登录失败"),
            status_code=response.status_code,
        )

    async def operator_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[bool, str, Any]:
        return await self._request_envelope(
            "POST",
            "/api/operator/call",
            json_body={"method": method, "params": params or {}},
            allow_business_failure=True,
        )

    async def get_logs(self, limit: int = 20) -> list[str]:
        safe_limit = max(1, min(int(limit), 100))
        _, _, data = await self._request_envelope(
            "GET",
            "/api/backend/logs",
            params={"limit": safe_limit},
        )
        if not isinstance(data, list):
            return []
        lines: list[str] = []
        for item in data:
            if isinstance(item, dict):
                msg = str(item.get("message") or "")
                if msg:
                    lines.append(msg)
                else:
                    ts = str(item.get("time") or "")
                    lvl = str(item.get("level") or "")
                    lines.append(f"{ts} [{lvl}]".strip())
            else:
                lines.append(str(item))
        return lines

    async def get_screenshot(
        self,
        *,
        fmt: str = "jpeg",
        quality: int = 75,
        width: int | None = 1280,
    ) -> bytes:
        params: dict[str, Any] = {"format": fmt, "quality": int(quality)}
        if width is not None:
            params["width"] = int(width)
        response = await self._request("GET", "/api/backend/screenshot", params=params)
        content_type = response.headers.get("content-type", "").lower()
        if response.status_code == 200 and content_type.startswith("image/"):
            if not response.content:
                raise OKWWClientError("OK-WW 返回了空截图（浏览器可能未启动）")
            return response.content
        msg = _extract_error_message(response, "获取云·鸣潮画面截图失败（浏览器可能未启动）")
        raise OKWWClientError(msg, status_code=response.status_code)

    async def list_configs(self) -> list[str]:
        _, _, data = await self._request_envelope("GET", "/api/configs")
        if not isinstance(data, list):
            return []
        return [str(item) for item in data]

    async def get_config(self, config_name: str) -> dict[str, Any]:
        encoded = quote(config_name, safe="")
        _, _, data = await self._request_envelope("GET", f"/api/configs/{encoded}")
        if not isinstance(data, dict):
            raise OKWWClientError(f"配置 {config_name} 数据异常")
        return data

    async def get_task_config(self, task_id: str) -> dict[str, Any]:
        encoded = quote(str(task_id).strip(), safe="")
        _, _, data = await self._request_envelope("GET", f"/api/tasks/{encoded}/config")
        if not isinstance(data, dict):
            raise OKWWClientError(f"任务配置 {task_id} 数据异常")
        return data

    async def update_task_config(
        self,
        task_id: str,
        patch: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        encoded = quote(str(task_id).strip(), safe="")
        _, message, data = await self._request_envelope(
            "PUT",
            f"/api/tasks/{encoded}/config",
            json_body=patch,
        )
        if not isinstance(data, dict):
            raise OKWWClientError(f"更新任务配置 {task_id} 返回异常")
        return message, data

    async def reset_task_config(self, task_id: str) -> tuple[str, dict[str, Any]]:
        encoded = quote(str(task_id).strip(), safe="")
        _, message, data = await self._request_envelope(
            "POST",
            f"/api/tasks/{encoded}/config/reset",
        )
        if not isinstance(data, dict):
            raise OKWWClientError(f"重置任务配置 {task_id} 返回异常")
        return message, data

    async def list_global_configs(self) -> list[dict[str, Any]]:
        _, _, data = await self._request_envelope("GET", "/api/global-configs")
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    async def update_global_config(
        self,
        name: str,
        patch: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        encoded = quote(str(name).strip(), safe="")
        _, message, data = await self._request_envelope(
            "PUT",
            f"/api/global-configs/{encoded}",
            json_body=patch,
        )
        if not isinstance(data, dict):
            raise OKWWClientError(f"更新全局配置 {name} 返回异常")
        return message, data
