from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import math
from typing import Any
from urllib.parse import quote

import httpx

_SHARED_OKWW_CLIENTS: dict[str, httpx.AsyncClient] = {}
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


def _get_shared_okww_client(base_url: str, timeout: float) -> httpx.AsyncClient:
    client = _SHARED_OKWW_CLIENTS.get(base_url)
    if client is None or getattr(client, "is_closed", False):
        if len(_SHARED_OKWW_CLIENTS) >= _MAX_SHARED_CLIENTS:
            oldest_key = next(iter(_SHARED_OKWW_CLIENTS))
            evicted = _SHARED_OKWW_CLIENTS.pop(oldest_key, None)
            if evicted is not None:
                _schedule_client_close(evicted)
        client = httpx.AsyncClient(timeout=timeout)
        _SHARED_OKWW_CLIENTS[base_url] = client
    return client


async def close_okww_http_clients() -> None:
    """Close all pooled OK-WW httpx.AsyncClient instances on shutdown/reload."""
    clients = list(_SHARED_OKWW_CLIENTS.values())
    _SHARED_OKWW_CLIENTS.clear()
    for client in clients:
        with suppress(Exception):
            await client.aclose()

EXIT_OK = 0
EXIT_MAINTENANCE = 10
EXIT_LOGIN_REQUIRED = 20

LOCKED_EXIT_AFTER_TASK_KEY = "Exit After Task"
DAILY_TASK_ID = "DailyTask"
DAILY_ADDITIONAL_TASKS_KEY = "Additional Tasks to Run After Daily Task"
DAILY_CHECK_WEEKLY_GARDEN = "Check Weekly Garden"
DAILY_AUTO_FARM_NIGHTMARE_NEST = "Auto Farm all Nightmare Nest"
_UPSTREAM_DAILY_ADDITIONAL_TASKS_DEFAULT = [DAILY_CHECK_WEEKLY_GARDEN]
DEFAULT_DAILY_ADDITIONAL_TASKS: list[str] = [
    DAILY_CHECK_WEEKLY_GARDEN,
    DAILY_AUTO_FARM_NIGHTMARE_NEST,
]
LOCKED_TASK_FIELD_KEYS: frozenset[str] = frozenset({LOCKED_EXIT_AFTER_TASK_KEY})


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
    logged_in: bool | None = None
    url: str = ""
    frame_source: str = "none"
    queue_info: str = ""
    maintenance: dict[str, Any] | None = None

    @property
    def is_logged_in(self) -> bool:
        if self.logged_in is not None:
            return bool(self.logged_in)
        # Never trust "logged_in_lobby" without an explicit logged_in=True from server
        return self.state in {"in_queue", "in_game"}

    @property
    def is_maintenance(self) -> bool:
        return self.state == "maintenance"

    @classmethod
    def from_payload(cls, data: Any) -> OKWWCloudStatus:
        if not isinstance(data, dict):
            return cls()
        maint = data.get("maintenance")
        raw_logged_in = data.get("logged_in")
        logged_in = bool(raw_logged_in) if isinstance(raw_logged_in, bool) else None
        return cls(
            state=str(data.get("state") or "stopped"),
            connected=bool(data.get("connected", False)),
            logged_in=logged_in,
            url=str(data.get("url") or ""),
            frame_source=str(data.get("frame_source") or "none"),
            queue_info=str(data.get("queue_info") or ""),
            maintenance=dict(maint) if isinstance(maint, dict) else None,
        )


@dataclass(slots=True)
class OKWWLoginStatus:
    ok: bool = True
    connected: bool = False
    logged_in: bool = False
    stage: str = "need_login"
    state: str = "stopped"
    captcha_required: bool = False
    captcha: dict[str, Any] = field(default_factory=lambda: {"active": False, "box": None, "hint": ""})
    sms_countdown: int = 0
    error_message: str = ""
    login_dialog_visible: bool = False
    has_sdk_token: bool = False
    cuid: str = ""
    h5_sdk_phone_visible: bool = False
    message: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_logged_in(self) -> bool:
        return bool(self.logged_in)

    @property
    def is_maintenance(self) -> bool:
        return self.state == "maintenance"

    @classmethod
    def from_payload(cls, data: Any) -> OKWWLoginStatus:
        if not isinstance(data, dict):
            return cls()
        cap_raw = data.get("captcha")
        captcha = (
            dict(cap_raw)
            if isinstance(cap_raw, dict)
            else {"active": bool(data.get("captcha_required", False)), "box": None, "hint": ""}
        )
        try:
            countdown = int(data.get("sms_countdown") or 0)
        except (TypeError, ValueError):
            countdown = 0
        state = str(data.get("state") or "stopped")
        connected = bool(data.get("connected", state != "stopped"))
        return cls(
            ok=bool(data.get("ok", True)),
            connected=connected,
            logged_in=bool(data.get("logged_in", False)),
            stage=str(data.get("stage") or ("logged_in" if data.get("logged_in") else "need_login")),
            state=state,
            captcha_required=bool(data.get("captcha_required", captcha.get("active", False))),
            captcha=captcha,
            sms_countdown=countdown,
            error_message=str(data.get("error_message") or ""),
            login_dialog_visible=bool(data.get("login_dialog_visible", False)),
            has_sdk_token=bool(data.get("has_sdk_token", False)),
            cuid=str(data.get("cuid") or ""),
            h5_sdk_phone_visible=bool(data.get("h5_sdk_phone_visible", False)),
            message=str(data.get("message") or ""),
            raw=dict(data),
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
        self._client_factory = client_factory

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
            if self._client_factory is not None:
                async with self._client_factory(timeout=req_timeout) as client:
                    response = await client.request(
                        method,
                        url,
                        headers=self._headers(include_auth=include_auth),
                        json=json_body,
                        params=params,
                    )
            else:
                client = _get_shared_okww_client(self.base_url, self.timeout)
                response = await client.request(
                    method,
                    url,
                    headers=self._headers(include_auth=include_auth),
                    json=json_body,
                    params=params,
                    timeout=req_timeout,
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

    async def _request_login_step(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        fallback_error: str = "登录步骤请求失败",
        timeout: float | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        response = await self._request(
            method,
            path,
            json_body=json_body,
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
        if response.status_code == 404:
            raise OKWWClientError(
                _extract_error_message(response, f"服务端不支持接口 {path}"),
                status_code=404,
            )
        if isinstance(payload, dict):
            data = payload.get("data")
            return (
                bool(payload.get("success", False)),
                str(payload.get("message") or ""),
                data if isinstance(data, dict) else {},
            )
        raise OKWWClientError(
            _extract_error_message(response, fallback_error),
            status_code=response.status_code,
        )

    async def get_login_status(self) -> OKWWLoginStatus:
        _, _, data = await self._request_login_step(
            "GET",
            "/api/cloudgame/login/status",
            fallback_error="获取登录状态失败",
        )
        return OKWWLoginStatus.from_payload(data)

    async def login_open(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
        poll_interval: float = 0.4,
    ) -> tuple[bool, str, dict[str, Any]]:
        body: dict[str, Any] = {
            "timeout": float(timeout),
            "poll_interval": float(poll_interval),
        }
        if force:
            body["force"] = True
        return await self._request_login_step(
            "POST",
            "/api/cloudgame/login/open",
            json_body=body,
            fallback_error="打开登录窗口失败",
            timeout=max(self.timeout, float(timeout) + 10.0),
        )

    async def login_input_phone(
        self,
        phone: str,
        *,
        agree: bool = True,
    ) -> tuple[bool, str, dict[str, Any]]:
        return await self._request_login_step(
            "POST",
            "/api/cloudgame/login/phone",
            json_body={"phone": phone, "agree": bool(agree)},
            fallback_error="填入手机号失败",
        )

    async def login_send_code(
        self,
        *,
        timeout: float = 5.0,
        poll_interval: float = 0.4,
    ) -> tuple[bool, str, dict[str, Any]]:
        return await self._request_login_step(
            "POST",
            "/api/cloudgame/login/code/send",
            json_body={"timeout": float(timeout), "poll_interval": float(poll_interval)},
            fallback_error="发送短信验证码失败",
            timeout=max(self.timeout, float(timeout) + 10.0),
        )

    async def login_get_captcha(self) -> tuple[bool, str, dict[str, Any]]:
        return await self._request_login_step(
            "GET",
            "/api/cloudgame/login/captcha",
            fallback_error="查询人机验证状态失败",
        )

    async def login_get_captcha_image(self) -> bytes | None:
        response = await self._request("GET", "/api/cloudgame/login/captcha/image")
        if response.status_code == 404:
            return None
        content_type = response.headers.get("content-type", "").lower()
        if response.status_code == 200 and content_type.startswith("image/") and response.content:
            return response.content
        msg = _extract_error_message(response, "获取人机验证图片失败")
        raise OKWWClientError(msg, status_code=response.status_code)

    async def login_interact_captcha(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
    ) -> tuple[bool, str, dict[str, Any]]:
        try:
            wait_val = float(wait_after)
        except (TypeError, ValueError):
            wait_val = 1.5
        if not math.isfinite(wait_val):
            wait_val = 1.5
        wait_val = max(0.0, min(10.0, wait_val))
        return await self._request_login_step(
            "POST",
            "/api/cloudgame/login/captcha/interact",
            json_body={
                "action": action,
                "params": params or {},
                "wait_after": wait_val,
            },
            fallback_error="人机验证交互失败",
            timeout=max(self.timeout, wait_val + 15.0),
        )

    async def login_input_code(self, code: str) -> tuple[bool, str, dict[str, Any]]:
        return await self._request_login_step(
            "POST",
            "/api/cloudgame/login/code/input",
            json_body={"code": code},
            fallback_error="填入短信验证码失败",
        )

    async def login_submit(
        self,
        *,
        account_tag: str | None = None,
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> tuple[bool, str, dict[str, Any]]:
        body: dict[str, Any] = {
            "timeout": float(timeout),
            "poll_interval": float(poll_interval),
        }
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        ok, msg, data = await self._request_login_step(
            "POST",
            "/api/cloudgame/login/submit",
            json_body=body,
            fallback_error="提交登录失败",
            timeout=max(self.timeout, float(timeout) + 15.0),
        )
        strict_ok = ok and bool(data.get("logged_in"))
        return strict_ok, msg, data

    async def inject_session(
        self,
        sdk_login_info: dict[str, Any],
        *,
        kr_sdk_storage: dict[str, Any] | str | None = None,
        account_tag: str | None = None,
        auto_start: bool = False,
        reload_page: bool = True,
        verify_timeout: float = 8.0,
        poll_interval: float = 0.5,
    ) -> tuple[bool, str, dict[str, Any]]:
        body: dict[str, Any] = {
            "sdk_login_info": dict(sdk_login_info),
            "auto_start": bool(auto_start),
            "reload": bool(reload_page),
            "verify_timeout": float(verify_timeout),
            "poll_interval": float(poll_interval),
        }
        if kr_sdk_storage is not None:
            body["kr_sdk_storage"] = kr_sdk_storage
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        ok, msg, data = await self._request_login_step(
            "POST",
            "/api/cloudgame/session/inject",
            json_body=body,
            fallback_error="注入云游戏登录态失败",
            timeout=max(self.timeout, float(verify_timeout) + 15.0),
        )
        strict_ok = ok and bool(data.get("logged_in"))
        return strict_ok, msg, data

    async def sms_send_code(self, phone: str) -> tuple[bool, str, dict[str, Any]]:
        return await self._request_login_step(
            "POST",
            "/api/cloudgame/sms/send",
            json_body={"phone": phone},
            fallback_error="发送短信验证码失败",
        )

    async def sms_verify_code(
        self,
        code: str,
        *,
        account_tag: str | None = None,
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> tuple[bool, str, dict[str, Any]]:
        body: dict[str, Any] = {
            "code": code,
            "timeout": float(timeout),
            "poll_interval": float(poll_interval),
        }
        if account_tag and account_tag.strip():
            body["account_tag"] = account_tag.strip()
        ok, msg, data = await self._request_login_step(
            "POST",
            "/api/cloudgame/sms/verify",
            json_body=body,
            fallback_error="提交验证码登录失败",
            timeout=max(self.timeout, float(timeout) + 15.0),
        )
        strict_ok = ok and bool(data.get("logged_in"))
        return strict_ok, msg, data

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
        if LOCKED_EXIT_AFTER_TASK_KEY in patch and not bool(patch[LOCKED_EXIT_AFTER_TASK_KEY]):
            raise OKWWClientError("【任务完成后退出】已锁定为默认开启，不可更改")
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
        cls_name = str(data.get("class_name") or task_id).strip()
        enforced = await self.ensure_task_config_policy(
            cls_name,
            detail=data,
            force_daily_defaults=(cls_name == DAILY_TASK_ID),
        )
        return message, enforced

    async def ensure_task_config_policy(
        self,
        task_id: str,
        *,
        detail: dict[str, Any] | None = None,
        force_daily_defaults: bool = False,
        allow_default_additional_upgrade: bool = True,
    ) -> dict[str, Any]:
        """Enforce CloudGameUID OK-WW task policy:
        - `Exit After Task` is always enabled and locked on tasks that expose it.
        - `DailyTask` defaults `Additional Tasks to Run After Daily Task` to
          `["Check Weekly Garden", "Auto Farm all Nightmare Nest"]` unless
          explicitly customized via Bot (or forced on reset).
        """
        current = detail if isinstance(detail, dict) else await self.get_task_config(task_id)
        cls_name = str(current.get("class_name") or task_id).strip()
        raw_fields = current.get("fields")
        fields = [f for f in raw_fields if isinstance(f, dict)] if isinstance(raw_fields, list) else []
        by_key = {str(f.get("key") or ""): f for f in fields}

        patch: dict[str, Any] = {}
        exit_field = by_key.get(LOCKED_EXIT_AFTER_TASK_KEY)
        exit_was_disabled = exit_field is not None and not bool(exit_field.get("value"))
        if exit_was_disabled:
            patch[LOCKED_EXIT_AFTER_TASK_KEY] = True

        if cls_name == DAILY_TASK_ID and DAILY_ADDITIONAL_TASKS_KEY in by_key:
            add_field = by_key[DAILY_ADDITIONAL_TASKS_KEY]
            cur_add = add_field.get("value")
            cur_list = list(cur_add) if isinstance(cur_add, list) else []
            if force_daily_defaults:
                if cur_list != DEFAULT_DAILY_ADDITIONAL_TASKS:
                    patch[DAILY_ADDITIONAL_TASKS_KEY] = list(DEFAULT_DAILY_ADDITIONAL_TASKS)
            elif allow_default_additional_upgrade and (
                not cur_list or cur_list == _UPSTREAM_DAILY_ADDITIONAL_TASKS_DEFAULT
            ):
                patch[DAILY_ADDITIONAL_TASKS_KEY] = list(DEFAULT_DAILY_ADDITIONAL_TASKS)

        if not patch:
            return current

        _, updated = await self.update_task_config(cls_name, patch)
        return updated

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
