from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
import hmac
import html
import inspect
import ipaddress
import json
import math
from pathlib import Path
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from gsuid_core.logger import logger

from .bindings import CGMBindingStore, CGMBoundAccount
from .client import CGMClientError, CGMMaintenanceError, CloudGameManagerClient
from .pins import CGMUserPinStore, is_valid_pin_format
from .schedules import (
    DEFAULT_GAME_METADATA,
    PERSONAL_TASK_WHITELIST,
    CGMGameScheduleStore,
    CGMSchemaCacheStore,
    filter_allowed_task_configs,
    filter_allowed_tasks,
    is_task_allowed_for_game,
    is_task_config_field_hidden,
    sanitize_task_config_field_schema,
    sanitize_task_config_value,
)
from ..utils.sender import mask_user_id, sanitize_token

try:
    from gsuid_core.segment import MessageSegment
except ImportError:  # pragma: no cover
    MessageSegment = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response
else:
    try:
        from starlette.requests import Request
        from starlette.responses import HTMLResponse, JSONResponse, Response
    except ImportError:  # pragma: no cover

        class Request:
            def __init__(self) -> None:
                self.cookies: dict[str, str] = {}

            async def json(self) -> Any:
                return {}

        class Response:
            def __init__(
                self,
                content: bytes | str = b"",
                status_code: int = 200,
                media_type: str | None = None,
                headers: dict[str, str] | None = None,
            ) -> None:
                self.content = content
                self.status_code = status_code
                self.media_type = media_type
                self.headers = headers or {}
                self._cookies: dict[str, dict[str, Any]] = {}

            def set_cookie(self, key: str, value: str, **kwargs: Any) -> None:
                self._cookies[key] = {"value": value, **kwargs}

        class HTMLResponse(Response):
            pass

        class JSONResponse(Response):
            pass


_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_LOGIN_TEMPLATE_PATH = _TEMPLATES_DIR / "unified_login.html"
_CONFIG_TEMPLATE_PATH = _TEMPLATES_DIR / "user_task_config.html"

CGM_USER_ROUTE_PREFIX = "/api/cloudgameuid/u"
LOGIN_CLAIM_COOKIE = "cgm_login_claim"
CONFIG_CLAIM_COOKIE = "cgm_config_claim"

_MIN_WAIT_AFTER = 0.0
_MAX_WAIT_AFTER = 10.0

_PIN_IP_MAX_FAILURES = 10
_PIN_IP_WINDOW_SECONDS = 300.0
_PIN_IP_BLOCK_SECONDS = 300.0
_STORE_READONLY_MESSAGE = "存储处于只读保护，暂时无法保存，请稍后重试或联系管理员检查数据文件"


class _PinIpAttemptLimiter:
    """按来源 IP 对 PIN 校验失败做滑动窗口限流。

    达到阈值后封禁该 IP 一段时间；封禁只作用于封禁开始前创建的链接
    （session_created_at <= blocked_at），封禁开始后新发的登录/配置链接不受影响。
    """

    def __init__(
        self,
        *,
        max_failures: int = _PIN_IP_MAX_FAILURES,
        window_seconds: float = _PIN_IP_WINDOW_SECONDS,
        block_seconds: float = _PIN_IP_BLOCK_SECONDS,
    ) -> None:
        self._max_failures = max(1, int(max_failures))
        self._window_seconds = max(1.0, float(window_seconds))
        self._block_seconds = max(1.0, float(block_seconds))
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._blocked_at: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}

    def blocked_seconds(self, ip: str, session_created_at: float | None) -> float:
        """返回该 IP 针对指定链接的剩余封禁秒数；封禁后新发的链接返回 0。"""
        if not ip or session_created_at is None:
            return 0.0
        now = time.time()
        with self._lock:
            until = self._blocked_until.get(ip, 0.0)
            if until <= now:
                self._blocked_until.pop(ip, None)
                self._blocked_at.pop(ip, None)
                return 0.0
            blocked_at = self._blocked_at.get(ip, until)
            if session_created_at > blocked_at:
                return 0.0
            return until - now

    def record_failure(self, ip: str) -> None:
        if not ip:
            return
        now = time.time()
        with self._lock:
            recent = [t for t in self._failures.get(ip, []) if now - t <= self._window_seconds]
            recent.append(now)
            if len(recent) >= self._max_failures:
                self._blocked_at[ip] = now
                self._blocked_until[ip] = now + self._block_seconds
                self._failures.pop(ip, None)
            else:
                self._failures[ip] = recent
            if len(self._failures) > 2048:
                stale = [k for k, v in self._failures.items() if not v or now - v[-1] > self._window_seconds]
                for k in stale:
                    self._failures.pop(k, None)
            if len(self._blocked_until) > 2048:
                expired = [k for k, until in self._blocked_until.items() if until <= now]
                for k in expired:
                    self._blocked_until.pop(k, None)
                    self._blocked_at.pop(k, None)

    def record_success(self, ip: str) -> None:
        if not ip:
            return
        with self._lock:
            self._failures.pop(ip, None)


_PIN_IP_LIMITER = _PinIpAttemptLimiter()


def _client_ip(request: Request) -> str:
    client = getattr(request, "client", None)
    peer = str(getattr(client, "host", "") or "").strip()
    if not peer:
        return ""
    try:
        peer_addr = ipaddress.ip_address(peer)
    except ValueError as exc:
        logger.debug(f"[CloudGameUID] 无法解析请求来源地址 {peer}，回退使用原始 peer: {exc}")
        return peer
    if not (peer_addr.is_loopback or peer_addr.is_private):
        return peer
    headers = getattr(request, "headers", None)
    if headers is None:
        return peer
    forwarded = str(headers.get("x-forwarded-for") or "").strip()
    if not forwarded:
        return peer
    first = forwarded.split(",")[0].strip()
    if not first:
        return peer
    try:
        ipaddress.ip_address(first)
    except ValueError as exc:
        logger.debug(f"[CloudGameUID] X-Forwarded-For 首值 {first} 不是合法 IP，回退使用来源地址 {peer}: {exc}")
        return peer
    return first
_BODY_TOO_LARGE_KEY = "__cgm_body_too_large__"
_MAX_REQUEST_BODY_BYTES = 64 * 1024
_MAX_CONFIG_DEPTH = 4
_MAX_CONFIG_STRING_BYTES = 2048
_MAX_CONFIG_LIST_ITEMS = 256
_MAX_CONFIG_DICT_ITEMS = 128
_MAX_TASK_CONFIG_ENTRIES = 64
_MAX_TASK_CONFIG_BYTES = 32 * 1024
_MAX_TASK_NAME_BYTES = 256
_MAX_TASKS_PER_LIST = 64
_USER_WEB_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cstatic.games.wanmei.com https://*.wanmei.com https://wanmei.com; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https://*.wanmei.com; "
        "font-src 'self' data:; "
        "connect-src 'self' https://*.wanmei.com; "
        "frame-src 'self' https://*.wanmei.com; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    ),
}


def _user_web_response_headers() -> dict[str, str]:
    return dict(_USER_WEB_SECURITY_HEADERS)


def _is_local_http_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme.lower() == "http" and (parts.hostname or "").lower() in {"127.0.0.1", "localhost"}


def _callback_accepts_user_id(callback: Callable[..., object]) -> bool:
    """Best-effort check whether an injected callback accepts a ``user_id`` keyword."""
    try:
        params = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return False
    return "user_id" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


AutoDailySyncCallback = Callable[[str, str, CGMBoundAccount, bool, Any], Awaitable[None]]


def _is_https_request(request: Any) -> bool:
    url = getattr(request, "url", None)
    if getattr(url, "scheme", "") == "https":
        return True
    headers = getattr(request, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        proto = str(headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        if proto == "https":
            return True
    return False


def _clamp_wait_after(raw: Any, default: float = 1.5) -> tuple[float, bool]:
    if raw is None or raw == "":
        return default, True
    if isinstance(raw, bool):
        return default, False
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default, False
    if not math.isfinite(value):
        return default, False
    return max(_MIN_WAIT_AFTER, min(_MAX_WAIT_AFTER, value)), True


def _json_error_bytes(message: str, *, expired: bool = False) -> bytes:
    payload: dict[str, Any] = {"ok": False, "message": message}
    if expired:
        payload["expired"] = True
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@lru_cache(maxsize=1)
def _load_login_template() -> str:
    return _LOGIN_TEMPLATE_PATH.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _load_config_template() -> str:
    return _CONFIG_TEMPLATE_PATH.read_text(encoding="utf-8")


def resolve_public_base_url(configured_url: str = "") -> str:
    """Resolve explicit HTTPS reverse-proxy base URL; never probe public IP or fallback to localhost."""
    url = configured_url.strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    if url.startswith("http://") and not _is_local_http_url(url):
        logger.warning(f"[CloudGameUID] 对外反代地址 CGMPublicUrl 使用明文 HTTP，建议改为 HTTPS：{url}")
    return url


# ── Unified Login Session Store (supports Group + Private Chat safely) ──


@dataclass(slots=True)
class UnifiedLoginSession:
    token: str
    game_id: str
    game_label: str
    user_id: str
    alias: str
    account_tag: str
    cgm_task_id: str
    client: CloudGameManagerClient
    login_modes: list[str]
    source_is_group: bool = False
    source_channel: dict[str, str] = field(default_factory=dict)
    require_chat_confirm: bool = False
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    done: bool = False
    pending_chat_confirm: bool = False
    confirm_code: str = ""
    pin_verified: bool = False
    claim_id: str = ""
    saw_not_logged_in: bool = True
    maintenance_detail: str = ""
    sms_send_count: int = 0
    last_sms_sent_at: float = 0.0
    phone_submit_count: int = 0
    last_phone_submit_at: float = 0.0
    verify_fail_count: int = 0
    pin_fail_count: int = 0
    last_cloud_quota: dict[str, Any] = field(default_factory=dict)

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


class UnifiedLoginSessionStore:
    """Thread-safe bounded in-memory store for short-lived one-time multi-game login tokens."""

    def __init__(self, *, maxsize: int = 64) -> None:
        self._lock = threading.RLock()
        self._maxsize = max(1, int(maxsize))
        self._sessions: dict[str, UnifiedLoginSession] = {}

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Public guard for callers that need to mutate a session consistently with store operations."""
        with self._lock:
            yield

    def create(
        self,
        *,
        game_id: str,
        game_label: str,
        user_id: str,
        alias: str,
        account_tag: str,
        cgm_task_id: str,
        client: CloudGameManagerClient,
        login_modes: list[str],
        ttl_seconds: float = 300.0,
        source_is_group: bool = False,
        source_channel: dict[str, str] | None = None,
        require_chat_confirm: bool = False,
        initial_logged_in: bool = False,
    ) -> UnifiedLoginSession:
        now = time.time()
        uid = str(user_id)
        token = secrets.token_urlsafe(24)
        session = UnifiedLoginSession(
            token=token,
            game_id=game_id.strip().lower(),
            game_label=game_label,
            user_id=uid,
            alias=alias,
            account_tag=account_tag,
            cgm_task_id=cgm_task_id,
            client=client,
            login_modes=list(login_modes),
            source_is_group=bool(source_is_group),
            source_channel=dict(source_channel or {}),
            require_chat_confirm=bool(source_is_group and require_chat_confirm),
            created_at=now,
            expires_at=now + max(30.0, min(1800.0, float(ttl_seconds))),
            pin_verified=False,
            saw_not_logged_in=not initial_logged_in,
        )
        with self._lock:
            self._cleanup_locked(now)
            stale_tokens = [tok for tok, s in self._sessions.items() if s.user_id == uid]
            for tok in stale_tokens:
                self._sessions.pop(tok, None)
            while len(self._sessions) >= self._maxsize:
                oldest = min(self._sessions, key=lambda tok: self._sessions[tok].created_at)
                self._sessions.pop(oldest, None)
            self._sessions[token] = session
        return session

    def get(self, token: str) -> UnifiedLoginSession | None:
        now = time.time()
        with self._lock:
            self._cleanup_locked(now)
            sess = self._sessions.get(token)
            if sess is None or sess.done or sess.is_expired:
                self._sessions.pop(token, None)
                return None
            return sess

    def find_pending_confirm_for_user(self, user_id: str) -> UnifiedLoginSession | None:
        now = time.time()
        uid = str(user_id)
        with self._lock:
            self._cleanup_locked(now)
            for sess in self._sessions.values():
                if sess.user_id == uid and sess.pending_chat_confirm and not sess.done and not sess.is_expired:
                    return sess
            return None

    def mark_pending_chat_confirm(self, token: str) -> str:
        with self._lock:
            sess = self._sessions.get(token)
            if sess is None:
                return ""
            if not sess.confirm_code:
                sess.confirm_code = f"{secrets.randbelow(10000):04d}"
            sess.pending_chat_confirm = True
            return sess.confirm_code

    def verify_chat_confirm_code(self, user_id: str, code: str) -> UnifiedLoginSession | None:
        clean_code = str(code or "").strip()
        uid = str(user_id)
        if not clean_code:
            return None
        with self._lock:
            self._cleanup_locked(time.time())
            for tok, sess in list(self._sessions.items()):
                if sess.user_id == uid and sess.pending_chat_confirm and sess.confirm_code:
                    if hmac.compare_digest(sess.confirm_code, clean_code):
                        sess.done = True
                        sess.pending_chat_confirm = False
                        self._sessions.pop(tok, None)
                        return sess
            return None

    def mark_done(self, token: str) -> UnifiedLoginSession | None:
        with self._lock:
            sess = self._sessions.pop(token, None)
            if sess is not None:
                sess.done = True
                sess.pending_chat_confirm = False
            return sess

    def revoke(self, token: str) -> UnifiedLoginSession | None:
        with self._lock:
            return self._sessions.pop(token, None)

    def revoke_for_user(self, user_id: str) -> int:
        uid = str(user_id)
        with self._lock:
            tokens = [tok for tok, s in self._sessions.items() if s.user_id == uid]
            for tok in tokens:
                self._sessions.pop(tok, None)
            return len(tokens)

    def revoke_for_account(
        self,
        user_id: str,
        *,
        game_id: str | None = None,
        account_tag: str | None = None,
    ) -> int:
        uid = str(user_id)
        gid = str(game_id or "").strip().lower()
        tag = str(account_tag or "").strip().lower()
        with self._lock:
            tokens: list[str] = []
            for tok, s in self._sessions.items():
                if s.user_id != uid:
                    continue
                if tag and s.account_tag.lower() == tag:
                    tokens.append(tok)
                elif gid and s.game_id.lower() == gid:
                    tokens.append(tok)
                elif not gid and not tag:
                    tokens.append(tok)
            for tok in tokens:
                self._sessions.pop(tok, None)
            return len(tokens)

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()

    def _cleanup_locked(self, now: float) -> None:
        expired = [tok for tok, s in self._sessions.items() if s.done or now >= s.expires_at]
        for tok in expired:
            self._sessions.pop(tok, None)


CGM_LOGIN_STORE = UnifiedLoginSessionStore()


# ── Per-User Task Config Session Store ──


@dataclass(slots=True)
class UserTaskConfigSession:
    token: str
    user_id: str
    initial_game_id: str
    open_login: bool = False
    login_alias: str = ""
    owner_name: str = ""
    source_is_group: bool = False
    source_channel: dict[str, str] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    pin_verified: bool = False
    claim_id: str = ""
    pin_fail_count: int = 0

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


class UserTaskConfigSessionStore:
    """Thread-safe bounded in-memory store for short-lived user-scoped task config tokens."""

    def __init__(self, *, maxsize: int = 128) -> None:
        self._lock = threading.RLock()
        self._maxsize = max(1, int(maxsize))
        self._sessions: dict[str, UserTaskConfigSession] = {}

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Public guard for callers that need to mutate a session consistently with store operations."""
        with self._lock:
            yield

    def create(
        self,
        *,
        user_id: str,
        initial_game_id: str = "",
        open_login: bool = False,
        login_alias: str = "",
        ttl_seconds: float = 600.0,
        source_is_group: bool = False,
        source_channel: dict[str, str] | None = None,
        owner_name: str = "",
    ) -> UserTaskConfigSession:
        now = time.time()
        uid = str(user_id)
        token = secrets.token_urlsafe(24)
        session = UserTaskConfigSession(
            token=token,
            user_id=uid,
            initial_game_id=initial_game_id.strip().lower(),
            open_login=bool(open_login),
            login_alias=str(login_alias or "").strip()[:32],
            owner_name=str(owner_name or "").strip()[:64],
            source_is_group=bool(source_is_group),
            source_channel=dict(source_channel or {}),
            created_at=now,
            expires_at=now + max(60.0, min(3600.0, float(ttl_seconds))),
            pin_verified=False,
        )
        with self._lock:
            self._cleanup_locked(now)
            stale = [tok for tok, s in self._sessions.items() if s.user_id == uid]
            for tok in stale:
                self._sessions.pop(tok, None)
            while len(self._sessions) >= self._maxsize:
                oldest = min(self._sessions, key=lambda tok: self._sessions[tok].created_at)
                self._sessions.pop(oldest, None)
            self._sessions[token] = session
        return session

    def get(self, token: str) -> UserTaskConfigSession | None:
        now = time.time()
        with self._lock:
            self._cleanup_locked(now)
            sess = self._sessions.get(token)
            if sess is None or sess.is_expired:
                self._sessions.pop(token, None)
                return None
            return sess

    def revoke(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def revoke_for_user(self, user_id: str) -> int:
        uid = str(user_id)
        with self._lock:
            tokens = [tok for tok, s in self._sessions.items() if s.user_id == uid]
            for tok in tokens:
                self._sessions.pop(tok, None)
            return len(tokens)

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()

    def _cleanup_locked(self, now: float) -> None:
        expired = [tok for tok, s in self._sessions.items() if now >= s.expires_at]
        for tok in expired:
            self._sessions.pop(tok, None)


CGM_CONFIG_STORE = UserTaskConfigSessionStore()


# ── HTML Rendering ──


def _safe_json_for_script(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")


def _clock_fields(expires_at: float) -> dict[str, Any]:
    """服务端时间基准字段，避免客户端本地时钟偏快导致链接提前判定过期。"""
    now = time.time()
    return {
        "server_now_ms": int(now * 1000),
        "remaining_seconds": max(0.0, float(expires_at) - now),
    }


def render_unified_login_html(
    session: UnifiedLoginSession,
    *,
    pin_is_set: bool = False,
    claim_conflict: bool = False,
) -> str:
    template = _load_login_template()
    masked_qq = mask_user_id(session.user_id)
    bootstrap = {
        "token": session.token,
        "game_id": session.game_id,
        "game_label": session.game_label,
        "alias": session.alias,
        "masked_qq": masked_qq,
        "source_is_group": session.source_is_group,
        "pin_verified": session.pin_verified,
        "pin_is_set": bool(pin_is_set),
        "require_chat_confirm": session.require_chat_confirm,
        "login_modes": session.login_modes,
        "expires_at_ms": int(session.expires_at * 1000),
        **_clock_fields(session.expires_at),
        "claim_conflict": claim_conflict,
        "api_base": f"{CGM_USER_ROUTE_PREFIX}/api/login/{session.token}",
    }
    return (
        template.replace("__BOOTSTRAP_JSON__", _safe_json_for_script(bootstrap))
        .replace("__GAME_LABEL__", html.escape(session.game_label))
        .replace("__ALIAS__", html.escape(session.alias))
        .replace("__MASKED_QQ__", html.escape(masked_qq))
    )


def render_user_config_html(
    session: UserTaskConfigSession,
    *,
    pin_is_set: bool = False,
    claim_conflict: bool = False,
) -> str:
    template = _load_config_template()
    masked_qq = mask_user_id(session.user_id)
    meta = DEFAULT_GAME_METADATA.get(session.initial_game_id) or {}
    bootstrap = {
        "token": session.token,
        "initial_game_id": session.initial_game_id,
        "open_login": bool(session.open_login),
        "alias": session.login_alias,
        "login_alias": session.login_alias,
        "game_label": str(meta.get("display_name") or "") or "个人中心",
        "login_modes": list(meta.get("login_modes") or []),
        "masked_qq": masked_qq,
        "source_is_group": session.source_is_group,
        "pin_verified": session.pin_verified,
        "pin_is_set": bool(pin_is_set),
        "claim_conflict": claim_conflict,
        "expires_at_ms": int(session.expires_at * 1000),
        **_clock_fields(session.expires_at),
        "api_base": f"{CGM_USER_ROUTE_PREFIX}/api/config/{session.token}",
    }
    return (
        template.replace("__BOOTSTRAP_JSON__", _safe_json_for_script(bootstrap))
        .replace("__MASKED_QQ__", html.escape(masked_qq))
    )


def render_expired_html(title: str = "链接已失效", detail: str = "本一次性链接已过期、已完成或被取消，请返回 QQ 重新获取。") -> str:
    return (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='UTF-8'/>"
        "<meta name='viewport' content='width=device-width,initial-scale=1.0'/>"
        f"<title>{html.escape(title)}</title>"
        "<style>body{background:#0f141d;color:#e6edf7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px;}"
        ".box{background:#171f2d;border:1px solid #2c3952;border-radius:14px;padding:24px;max-width:420px;text-align:center;}"
        "h2{margin:0 0 10px;color:#f05a65;}p{color:#93a4bf;line-height:1.6;margin:0;}</style>"
        f"</head><body><div class='box'><h2>⚠️ {html.escape(title)}</h2>"
        f"<p>{html.escape(detail)}</p></div></body></html>"
    )


# ── Chat Payload Builders (Group @caller direct delivery + Private direct delivery) ──


async def build_login_link_message(
    *,
    user_id: str,
    game_label: str,
    alias: str,
    login_url: str,
    ttl_seconds: float,
    is_group: bool,
    require_chat_confirm: bool = False,
    use_qr: bool = False,
    bot_id: str = "",
    temp_dir: Path | None = None,
    cmd_prefix: str = "cg",
) -> Any:
    """Build login link message (sent directly in group with @caller, or directly in private)."""
    ttl_min = max(1, round(ttl_seconds / 60.0))
    lines = [
        f"🔐 [{game_label}] 账号【{alias}】一次性安全网页登录链接",
        f"请本人点击或复制下方链接在浏览器中打开：{login_url}",
        f"⏰ 有效期 {ttl_min} 分钟，登录完成后立即失效。",
        "♻️ 重新生成链接会令同一 QQ 之前的旧链接立即失效。",
    ]
    lines.append(
        f"🔑 安全保护：首次打开请设置 4 位或 6 位数字密码，后续凭该密码解锁并锁定当前浏览器会话；"
        f"忘记密码可随时发送「{cmd_prefix}重置密码」无需验证重置。"
    )
    if is_group and require_chat_confirm:
        lines.append(f"🔑 网页登录完成后，请在群聊发送「{cmd_prefix}确认 <4位确认码>」完成最终绑定。")
    lines.append("⚠️ 风险提示：云游戏自动化存在封禁风险，登录态保存于自建服务端，请仅在信任的私人 Bot 使用。")

    text = "\n".join(lines)

    qr_seg: Any = None
    if use_qr and MessageSegment is not None:
        try:
            from gsuid_core.utils.cookie_manager.qrlogin import get_qrcode_base64

            base_dir = Path(temp_dir) if temp_dir is not None else _default_temp_dir()
            base_dir.mkdir(parents=True, exist_ok=True)
            safe_uid = sanitize_token(str(user_id), "user", max_len=32)
            qr_path = base_dir / f"cgm_login_{safe_uid}_{secrets.token_hex(6)}.png"
            if not qr_path.resolve().is_relative_to(base_dir.resolve()):
                raise ValueError("Invalid QR temp path")
            try:
                qr_b64 = await get_qrcode_base64(login_url, qr_path, bot_id or "onebot")
                qr_seg = MessageSegment.image(qr_b64)
            finally:
                if qr_path.exists():
                    qr_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(f"[CloudGameUID] 生成登录二维码失败，回退纯链接: {exc}")

    if MessageSegment is not None and (is_group or qr_seg is not None):
        segs: list[Any] = []
        if is_group:
            segs.append(MessageSegment.at(str(user_id)))
            segs.append(MessageSegment.text(f"\n{text}"))
        else:
            segs.append(MessageSegment.text(text))
        if qr_seg is not None:
            segs.append(qr_seg)
        return segs

    if is_group:
        return f"@{user_id}\n{text}"
    return text


def build_config_link_message(
    *,
    user_id: str,
    game_label: str,
    config_url: str,
    ttl_seconds: float,
    is_group: bool,
    open_login: bool = False,
) -> Any:
    ttl_min = max(1, round(ttl_seconds / 60.0))
    if open_login:
        if game_label and game_label != "个人中心":
            headline = f"🔐 [{game_label}] 个人中心登录入口（QQ：{mask_user_id(user_id)}）"
            action_line = f"打开链接后将自动打开该游戏的登录界面：{config_url}"
        else:
            headline = f"🔐 个人中心登录入口（QQ：{mask_user_id(user_id)}）"
            action_line = f"打开链接后在个人中心选择游戏并登录：{config_url}"
    else:
        headline = f"⚙️ [{game_label}] 个人中心（QQ：{mask_user_id(user_id)}）"
        action_line = f"打开链接管理账号、任务配置与自动每日：{config_url}"
    lines = [
        headline,
        action_line,
        f"⏰ 链接 {ttl_min} 分钟内有效，仅可修改你本人的账号任务配置（不含任何账号凭证）。",
        "♻️ 重新生成链接会令同一 QQ 之前的旧链接立即失效。",
    ]
    lines.append(
        "🔑 安全保护：首次打开请设置 4 位或 6 位数字密码，后续凭该密码解锁并锁定当前浏览器会话；"
        "忘记密码可随时发送「cg重置密码」无需验证重置。"
    )
    text = "\n".join(lines)
    if is_group and MessageSegment is not None:
        return [MessageSegment.at(str(user_id)), MessageSegment.text(f"\n{text}")]
    if is_group:
        return f"@{user_id}\n{text}"
    return text


def _default_temp_dir() -> Path:
    from ..utils.resource.RESOURCE_PATH import TEMP_PATH

    return TEMP_PATH


# ── Unified Login Web Controller ──


class _InMemoryPinStore:
    """Fallback in-memory PIN store used only when tests omit an explicit disk-backed CGMUserPinStore."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pins: dict[str, str] = {}

    def has_pin(self, user_id: str) -> bool:
        with self._lock:
            return str(user_id) in self._pins

    def set_pin(self, user_id: str, pin: str) -> None:
        clean = str(pin or "").strip()
        if not is_valid_pin_format(clean):
            raise ValueError("安全密码必须为 4 位或 6 位纯数字（例如 1234 或 123456）")
        with self._lock:
            self._pins[str(user_id)] = clean

    def verify_pin(self, user_id: str, pin: str) -> bool:
        clean = str(pin or "").strip()
        with self._lock:
            expected = self._pins.get(str(user_id), "")
            return bool(expected and is_valid_pin_format(clean) and hmac.compare_digest(clean, expected))

    def reset_pin(self, user_id: str) -> bool:
        with self._lock:
            return self._pins.pop(str(user_id), None) is not None


class UnifiedLoginWebController:
    """Framework-agnostic handler layer for /api/cloudgameuid/u/login/{token} endpoints."""

    def __init__(
        self,
        store: UnifiedLoginSessionStore | None = None,
        *,
        pin_store: CGMUserPinStore | Any | None = None,
        bindings: CGMBindingStore | None = None,
        sms_cooldown_seconds: float = 60.0,
        max_sms_sends: int = 3,
        phone_cooldown_seconds: float = 5.0,
        max_phone_submits: int = 10,
        max_verify_failures: int = 5,
        max_pin_failures: int = 5,
    ) -> None:
        self.store = store or CGM_LOGIN_STORE
        self.pin_store = pin_store if pin_store is not None else _InMemoryPinStore()
        self.bindings = bindings
        self._sms_cooldown_seconds = max(0.0, float(sms_cooldown_seconds))
        self._max_sms_sends = max(1, int(max_sms_sends))
        self._phone_cooldown_seconds = max(0.0, float(phone_cooldown_seconds))
        self._max_phone_submits = max(1, int(max_phone_submits))
        self._max_verify_failures = max(1, int(max_verify_failures))
        self._max_pin_failures = max(1, int(max_pin_failures))

    def _check_claim_cookie(
        self,
        session: UnifiedLoginSession,
        cookie_val: str | None,
        *,
        require_claimed: bool = False,
    ) -> bool:
        """Check browser claim cookie without mutating state."""
        incoming = str(cookie_val or "").strip()
        with self.store.transaction():
            if not session.claim_id:
                return not require_claimed
            return bool(incoming and hmac.compare_digest(session.claim_id, incoming))

    def _require_ready_session(
        self,
        auth_token: str,
        cookie_val: str | None,
        *,
        require_pin_verified: bool = True,
    ) -> tuple[UnifiedLoginSession | None, tuple[int, dict[str, Any]] | None]:
        session = self.store.get(auth_token)
        if session is None:
            return None, (404, {"ok": False, "expired": True, "message": "登录链接已失效或已完成"})
        incoming = str(cookie_val or "").strip()
        with self.store.transaction():
            has_claim = bool(session.claim_id)
            claim_matches = has_claim and bool(incoming) and hmac.compare_digest(session.claim_id, incoming)
            pin_ok = session.pin_verified
        if has_claim and not claim_matches:
            return None, (
                403,
                {
                    "ok": False,
                    "claim_conflict": True,
                    "message": "该登录链接已被通过密码校验的浏览器会话锁定。如非本人操作，请返回 QQ 重新发起登录。",
                },
            )
        if require_pin_verified and (not pin_ok or not has_claim):
            return None, (
                403,
                {
                    "ok": False,
                    "need_pin_verify": True,
                    "pin_is_set": self.pin_store.has_pin(session.user_id),
                    "message": "请先输入 4 位或 6 位数字安全密码解锁本次登录。",
                },
            )
        return session, None

    def get_page(self, auth_token: str, cookie_val: str | None = None) -> tuple[int, str, str | None]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, render_expired_html("登录链接已失效"), None
        pin_is_set = self.pin_store.has_pin(session.user_id)
        # Never mint/bind claim_id on GET (prevents QQ link preview crawlers / in-app WebView prefetch lockout)
        if not self._check_claim_cookie(session, cookie_val, require_claimed=False):
            return 403, render_unified_login_html(session, pin_is_set=pin_is_set, claim_conflict=True), None
        return 200, render_unified_login_html(session, pin_is_set=pin_is_set, claim_conflict=False), None

    def session_created_at(self, token: str) -> float | None:
        """Return the creation timestamp of a login session without exposing store internals."""
        session = self.store.get(token)
        if session is None:
            return None
        return float(session.created_at)

    def verify_pin(
        self,
        auth_token: str,
        pin_input: str,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        session, err = self._require_ready_session(auth_token, cookie_val, require_pin_verified=False)
        if err is not None or session is None:
            code, payload = err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
            return code, payload, None
        candidate = str(pin_input or "").strip()
        if not is_valid_pin_format(candidate):
            return 400, {"ok": False, "message": "请输入 4 位或 6 位纯数字密码（例如 1234 或 123456）"}, None
        has_pin = self.pin_store.has_pin(session.user_id)

        new_claim: str | None = None
        pin_created = False
        exceeded = False
        with self.store.transaction():
            if session.claim_id:
                incoming = str(cookie_val or "").strip()
                if not incoming or not hmac.compare_digest(session.claim_id, incoming):
                    return (
                        403,
                        {
                            "ok": False,
                            "claim_conflict": True,
                            "message": "该登录链接已被通过密码校验的浏览器会话锁定。如非本人操作，请返回 QQ 重新发起登录。",
                        },
                        None,
                    )
            if not has_pin:
                self.pin_store.set_pin(session.user_id, candidate)
                pin_created = True
                matched = True
            else:
                matched = self.pin_store.verify_pin(session.user_id, candidate)

            if matched:
                session.pin_verified = True
                session.pin_fail_count = 0
                if not session.claim_id:
                    new_claim = secrets.token_urlsafe(18)
                    session.claim_id = new_claim
            else:
                session.pin_fail_count += 1
                exceeded = session.pin_fail_count >= self._max_pin_failures

        if matched:
            msg = (
                "4 位或 6 位安全密码已设置并锁定当前浏览器，请继续完成云游戏登录。"
                if pin_created
                else "密码校验通过，请继续完成云游戏登录。"
            )
            return 200, {"ok": True, "pin_verified": True, "pin_created": pin_created, "message": msg}, new_claim

        if exceeded:
            self.store.revoke(auth_token)
            return (
                429,
                {
                    "ok": False,
                    "expired": True,
                    "message": "密码连续输入错误过多，本次登录链接已作废，请返回 QQ 重新获取（忘记密码可发送「cg重置密码」）。",
                },
                None,
            )
        return (
            403,
            {
                "ok": False,
                "message": "密码不正确，请重试（忘记密码可在 QQ 发送「cg重置密码」无需验证重置）。",
            },
            None,
        )

    def _check_sms_rate_limit(self, session: UnifiedLoginSession) -> tuple[int, dict[str, Any]] | None:
        now = time.monotonic()
        with self.store.transaction():
            if session.sms_send_count >= self._max_sms_sends:
                return 429, {
                    "ok": False,
                    "done": False,
                    "logged_in": False,
                    "message": "本次登录发送验证码次数已达上限，请返回 QQ 重新获取登录链接。",
                }
            if session.last_sms_sent_at > 0 and self._sms_cooldown_seconds > 0:
                elapsed = now - session.last_sms_sent_at
                if elapsed < self._sms_cooldown_seconds:
                    remain = max(1, math.ceil(self._sms_cooldown_seconds - elapsed))
                    return 429, {
                        "ok": False,
                        "done": False,
                        "logged_in": False,
                        "sms_countdown": remain,
                        "message": f"发送验证码过于频繁，请在 {remain} 秒后重试。",
                    }
            session.last_sms_sent_at = now
            session.sms_send_count += 1
        return None

    def _refund_sms_rate_limit(self, session: UnifiedLoginSession, prev_sent_at: float) -> None:
        with self.store.transaction():
            session.sms_send_count = max(0, session.sms_send_count - 1)
            session.last_sms_sent_at = prev_sent_at

    def _check_phone_rate_limit(self, session: UnifiedLoginSession) -> tuple[int, dict[str, Any]] | None:
        now = time.monotonic()
        with self.store.transaction():
            if session.phone_submit_count >= self._max_phone_submits:
                return 429, {
                    "ok": False,
                    "done": False,
                    "logged_in": False,
                    "message": "本次登录提交手机号次数已达上限，请返回 QQ 重新获取登录链接。",
                }
            if session.last_phone_submit_at > 0 and self._phone_cooldown_seconds > 0:
                elapsed = now - session.last_phone_submit_at
                if elapsed < self._phone_cooldown_seconds:
                    remain = max(1, math.ceil(self._phone_cooldown_seconds - elapsed))
                    return 429, {
                        "ok": False,
                        "done": False,
                        "logged_in": False,
                        "message": f"提交手机号过于频繁，请在 {remain} 秒后重试。",
                    }
            session.last_phone_submit_at = now
            session.phone_submit_count += 1
        return None

    def _record_verify_failure(
        self,
        auth_token: str,
        session: UnifiedLoginSession,
    ) -> tuple[int, dict[str, Any]] | None:
        with self.store.transaction():
            session.verify_fail_count += 1
            exceeded = session.verify_fail_count >= self._max_verify_failures
        if exceeded:
            self.store.revoke(auth_token)
            return 429, {
                "ok": False,
                "done": False,
                "logged_in": False,
                "expired": True,
                "message": "验证失败次数过多，本次登录链接已作废，请返回 QQ 重新发起登录。",
            }
        return None

    def _extract_and_record_cloud_quota(
        self,
        session: UnifiedLoginSession,
        data: dict[str, Any],
    ) -> dict[str, Any] | None:
        raw_quota = data.get("cloud_quota")
        if not isinstance(raw_quota, dict):
            return None
        quota = dict(raw_quota)
        if quota.get("checked"):
            session.last_cloud_quota = dict(quota)
            if self.bindings is not None:
                self.bindings.update_cloud_quota(
                    session.game_id,
                    session.user_id,
                    session.account_tag,
                    quota,
                )
        return quota

    def _complete_or_hold_login(
        self,
        auth_token: str,
        session: UnifiedLoginSession,
        *,
        cloud_quota: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        effective_quota = (
            dict(cloud_quota)
            if isinstance(cloud_quota, dict)
            else (dict(session.last_cloud_quota) if session.last_cloud_quota.get("checked") else None)
        )
        if session.require_chat_confirm:
            code = self.store.mark_pending_chat_confirm(auth_token)
            out: dict[str, Any] = {
                "ok": True,
                "done": False,
                "logged_in": True,
                "pending_chat_confirm": True,
                "confirm_code": code,
                "stage": "pending_chat_confirm",
                "state": "logged_in",
                "message": f"✅ 云游戏登录成功！请返回群聊发送「cg确认 {code}」完成绑定。",
            }
            if effective_quota is not None:
                out["cloud_quota"] = effective_quota
            out.update(_clock_fields(session.expires_at))
            return out
        self.store.mark_done(auth_token)
        out = {
            "ok": True,
            "done": True,
            "logged_in": True,
            "pending_chat_confirm": False,
            "stage": "logged_in",
            "state": "logged_in",
            "message": f"✅ {session.game_label} 登录成功！登录态已保存，本链接已失效，可关闭页面返回 QQ。",
        }
        if effective_quota is not None:
            out["cloud_quota"] = effective_quota
        out.update(_clock_fields(session.expires_at))
        return out

    @staticmethod
    def _extract_step_data(resp: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        ok = bool(resp.get("success", True))
        msg = str(resp.get("message") or "")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        return ok, msg, data

    @staticmethod
    def _require_login_mode(
        session: UnifiedLoginSession,
        allowed_modes: tuple[str, ...],
    ) -> tuple[int, dict[str, Any]] | None:
        if any(mode in session.login_modes for mode in allowed_modes):
            return None
        return 400, {
            "ok": False,
            "done": False,
            "logged_in": False,
            "message": "当前游戏不支持该登录方式，请使用页面提供的登录方式。",
        }

    def _format_step_response(
        self,
        auth_token: str,
        session: UnifiedLoginSession,
        resp: dict[str, Any],
        *,
        allow_complete: bool = True,
        count_failure: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        ok, msg, data = self._extract_step_data(resp)
        cloud_quota = self._extract_and_record_cloud_quota(session, data)
        has_logged_in = "logged_in" in data
        logged_in = bool(data.get("logged_in", False))
        if has_logged_in and not logged_in:
            session.saw_not_logged_in = True
        if allow_complete and ok and logged_in and session.saw_not_logged_in:
            return 200, self._complete_or_hold_login(auth_token, session, cloud_quota=cloud_quota)

        captcha_raw = data.get("captcha")
        captcha = (
            dict(captcha_raw)
            if isinstance(captcha_raw, dict)
            else {
                "active": bool(data.get("captcha_required", False)),
                "box": None,
                "type": "",
                "hint": "",
                "slider": None,
            }
        )
        out: dict[str, Any] = {
            "ok": ok,
            "done": False,
            "logged_in": logged_in,
            "pending_chat_confirm": session.pending_chat_confirm,
            "confirm_code": session.confirm_code if session.pending_chat_confirm else "",
            "stage": str(data.get("stage") or ""),
            "state": str(data.get("state") or ""),
            "captcha_required": bool(data.get("captcha_required", captcha.get("active", False))),
            "captcha": captcha,
            "sms_countdown": int(data.get("sms_countdown") or 0),
            "error_message": str(data.get("error_message") or ""),
            "login_dialog_visible": bool(data.get("login_dialog_visible", False)),
            "message": msg or str(data.get("message") or ""),
        }
        out.update(_clock_fields(session.expires_at))
        if "qrcode_available" in data:
            out["qrcode_available"] = bool(data.get("qrcode_available"))
        if cloud_quota is not None:
            out["cloud_quota"] = cloud_quota
        if (
            count_failure
            and not ok
            and not logged_in
            and not session.pending_chat_confirm
        ):
            locked = self._record_verify_failure(auth_token, session)
            if locked is not None:
                return locked
        return (200 if ok else 400), out

    async def get_status(
        self,
        auth_token: str,
        *,
        manual: bool = False,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val, require_pin_verified=True)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        if session.pending_chat_confirm:
            pending_out: dict[str, Any] = {
                "ok": True,
                "done": False,
                "logged_in": True,
                "pending_chat_confirm": True,
                "confirm_code": session.confirm_code,
                "stage": "pending_chat_confirm",
                "state": "logged_in",
                "message": f"等待群聊确认：请在群聊发送「cg确认 {session.confirm_code}」完成绑定。",
            }
            if session.last_cloud_quota.get("checked"):
                pending_out["cloud_quota"] = dict(session.last_cloud_quota)
            pending_out.update(_clock_fields(session.expires_at))
            return 200, pending_out
        try:
            resp = await session.client.login_status(session.game_id)
        except CGMMaintenanceError as exc:
            session.maintenance_detail = exc.detail
            return 200, {
                "ok": False,
                "done": False,
                "logged_in": False,
                "stage": "maintenance",
                "state": "maintenance",
                "message": f"服务器维护中: {exc.detail}",
                **_clock_fields(session.expires_at),
            }
        except CGMClientError as exc:
            return 502, {
                "ok": False,
                "done": False,
                "logged_in": False,
                "message": exc.message,
                **_clock_fields(session.expires_at),
            }

        _ok, _msg, data = self._extract_step_data(resp)
        cloud_quota = self._extract_and_record_cloud_quota(session, data)
        has_logged_in = "logged_in" in data
        logged_in = bool(data.get("logged_in", False))
        if has_logged_in and not logged_in:
            session.saw_not_logged_in = True
        if logged_in and (session.saw_not_logged_in or manual):
            return 200, self._complete_or_hold_login(auth_token, session, cloud_quota=cloud_quota)
        if logged_in:
            wanmei_only = set(session.login_modes) == {"wanmei_sms"}
            need_confirm_msg = (
                "检测到历史登录态：若需换号请直接在下方重新完成完美验证登录，若确认是本人账号请点「手动校验登录态」。"
                if wanmei_only
                else "检测到历史登录态：若需换号请点「重新拉起登录弹窗」，若确认是本人账号请点「手动校验登录态」。"
            )
            need_confirm_out: dict[str, Any] = {
                "ok": True,
                "done": False,
                "logged_in": False,
                "stage": "need_confirm",
                "state": str(data.get("state") or "logged_in"),
                "message": need_confirm_msg,
            }
            if cloud_quota is not None:
                need_confirm_out["cloud_quota"] = cloud_quota
            need_confirm_out.update(_clock_fields(session.expires_at))
            return 200, need_confirm_out
        return self._format_step_response(auth_token, session, resp, allow_complete=False, count_failure=False)

    async def login_open(
        self,
        auth_token: str,
        *,
        force: bool = False,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        try:
            resp = await session.client.login_open(
                session.game_id,
                force=force,
                account_tag=session.account_tag,
            )
        except CGMMaintenanceError as exc:
            session.maintenance_detail = exc.detail
            return 503, {"ok": False, "logged_in": False, "state": "maintenance", "message": exc.detail}
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp)

    async def login_phone(
        self,
        auth_token: str,
        phone: str,
        *,
        agree: bool = True,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        mode_err = self._require_login_mode(session, ("phone_sms", "password"))
        if mode_err is not None:
            return mode_err
        limited = self._check_phone_rate_limit(session)
        if limited is not None:
            return limited
        try:
            resp = await session.client.login_phone(session.game_id, phone, agree=agree)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=False)

    async def login_password(
        self,
        auth_token: str,
        password: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        try:
            resp = await session.client.login_password(session.game_id, password)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=False)

    async def login_code_send(
        self,
        auth_token: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        mode_err = self._require_login_mode(session, ("phone_sms",))
        if mode_err is not None:
            return mode_err
        limited = self._check_sms_rate_limit(session)
        if limited is not None:
            return limited
        try:
            resp = await session.client.login_code_send(session.game_id)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=False, count_failure=False)

    async def login_code_input(
        self,
        auth_token: str,
        code: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        mode_err = self._require_login_mode(session, ("phone_sms",))
        if mode_err is not None:
            return mode_err
        try:
            resp = await session.client.login_code_input(session.game_id, code)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=False)

    async def login_submit(
        self,
        auth_token: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        mode_err = self._require_login_mode(session, ("phone_sms", "password"))
        if mode_err is not None:
            return mode_err
        try:
            resp = await session.client.login_submit(session.game_id, account_tag=session.account_tag)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=True)

    async def login_text(
        self,
        auth_token: str,
        text: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        try:
            resp = await session.client.login_text(session.game_id, text)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=True)

    async def login_qrcode_start(
        self,
        auth_token: str,
        *,
        refresh: bool = False,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        try:
            resp = (
                await session.client.login_qrcode_refresh(session.game_id, account_tag=session.account_tag)
                if refresh
                else await session.client.login_qrcode_start(session.game_id, account_tag=session.account_tag)
            )
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=True)

    async def login_qrcode_image(
        self,
        auth_token: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, bytes, str]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            code, payload = err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
            return code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json"
        try:
            img, media = await session.client.login_qrcode_image(session.game_id)
        except CGMClientError as exc:
            return 502, _json_error_bytes(exc.message), "application/json"
        if not img:
            return 404, _json_error_bytes("暂无可用二维码，请点击刷新二维码"), "application/json"
        return 200, img, media

    async def login_captcha(
        self,
        auth_token: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        mode_err = self._require_login_mode(session, ("captcha",))
        if mode_err is not None:
            return mode_err
        try:
            resp = await session.client.login_captcha(session.game_id)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=True)

    async def login_captcha_image(
        self,
        auth_token: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, bytes, str]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            code, payload = err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
            return code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json"
        mode_err = self._require_login_mode(session, ("captcha",))
        if mode_err is not None:
            code, payload = mode_err
            return code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json"
        try:
            img, media = await session.client.login_captcha_image(session.game_id)
        except CGMClientError as exc:
            return 502, _json_error_bytes(exc.message), "application/json"
        if not img:
            return 404, _json_error_bytes("当前无待处理人机验证"), "application/json"
        return 200, img, media

    async def login_captcha_interact(
        self,
        auth_token: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        mode_err = self._require_login_mode(session, ("captcha",))
        if mode_err is not None:
            return mode_err
        if str(action or "").strip().lower() not in {"drag", "slide", "clicks", "click", "refresh"}:
            return 400, {"ok": False, "message": "仅支持 drag / slide / clicks / click / refresh 人机验证交互"}
        safe_wait, valid = _clamp_wait_after(wait_after)
        if not valid:
            return 400, {"ok": False, "message": "wait_after 参数无效，必须为数字"}
        try:
            resp = await session.client.login_captcha_interact(
                session.game_id,
                action,
                params or {},
                wait_after=safe_wait,
            )
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=True)

    async def login_wanmei_prepare(
        self,
        auth_token: str,
        *,
        session_id: str = "",
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        try:
            resp = await session.client.login_wanmei_prepare(session.game_id, session_id=session_id)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        ok_top, msg, data = self._extract_step_data(resp)
        ok = ok_top and bool(data.get("ok", True))
        area_codes = data.get("area_codes") if isinstance(data.get("area_codes"), list) else []
        return (200 if ok else 400), {
            "ok": ok,
            "done": False,
            "logged_in": False,
            "stage": str(data.get("stage") or ""),
            "message": msg or str(data.get("message") or ""),
            "session_id": str(data.get("session_id") or session_id),
            "app_id": str(data.get("app_id") or ""),
            "captcha_script_url": str(data.get("captcha_script_url") or ""),
            "area_codes": area_codes,
            "cap_ticket": str(data.get("cap_ticket") or ""),
            "sms_countdown": int(data.get("sms_countdown") or 0),
        }

    async def login_wanmei_sms_send(
        self,
        auth_token: str,
        *,
        session_id: str,
        phone: str,
        cap_ticket: str,
        sec_code: str,
        area_code_id: int = 1,
        app_id: str = "",
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        with self.store.transaction():
            prev_sent_at = session.last_sms_sent_at
        limited = self._check_sms_rate_limit(session)
        if limited is not None:
            return limited
        try:
            resp = await session.client.login_wanmei_sms_send(
                session.game_id,
                session_id=session_id,
                phone=phone,
                cap_ticket=cap_ticket,
                sec_code=sec_code,
                area_code_id=area_code_id,
                app_id=app_id,
            )
        except CGMClientError as exc:
            self._refund_sms_rate_limit(session, prev_sent_at)
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        ok_top, msg, data = self._extract_step_data(resp)
        ok = ok_top and bool(data.get("ok", True))
        if not ok:
            self._refund_sms_rate_limit(session, prev_sent_at)
        return (200 if ok else 400), {
            "ok": ok,
            "done": False,
            "logged_in": False,
            "stage": str(data.get("stage") or ""),
            "message": msg or str(data.get("message") or ""),
            "session_id": str(data.get("session_id") or session_id),
            "phone_masked": str(data.get("phone_masked") or ""),
            "sms_countdown": int(data.get("sms_countdown") or 0),
            "need_refresh_captcha": bool(data.get("need_refresh_captcha", False)),
            "error_message": str(data.get("error_message") or ""),
        }

    async def login_wanmei_submit(
        self,
        auth_token: str,
        *,
        session_id: str,
        phone: str,
        sms_code: str,
        cap_ticket: str,
        sec_code: str,
        area_code_id: int = 1,
        app_id: str = "",
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session, err = self._require_ready_session(auth_token, cookie_val)
        if err is not None or session is None:
            return err or (404, {"ok": False, "expired": True, "message": "登录链接已失效"})
        try:
            resp = await session.client.login_wanmei_submit(
                session.game_id,
                session_id=session_id,
                phone=phone,
                sms_code=sms_code,
                cap_ticket=cap_ticket,
                sec_code=sec_code,
                account_tag=session.account_tag,
                area_code_id=area_code_id,
                app_id=app_id,
                auto_start=True,
            )
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        ok_top, msg, data = self._extract_step_data(resp)
        cloud_quota = self._extract_and_record_cloud_quota(session, data)
        ok = ok_top and bool(data.get("ok", True))
        logged_in = bool(data.get("logged_in", False))
        if ok and logged_in:
            return 200, self._complete_or_hold_login(auth_token, session, cloud_quota=cloud_quota)
        locked = self._record_verify_failure(auth_token, session)
        if locked is not None:
            return locked
        err_out: dict[str, Any] = {
            "ok": False,
            "done": False,
            "logged_in": False,
            "stage": str(data.get("stage") or ""),
            "message": msg or str(data.get("message") or ""),
            "need_refresh_captcha": bool(data.get("need_refresh_captcha", False)),
            "error_message": str(data.get("error_message") or ""),
            "session_id": str(data.get("session_id") or session_id),
        }
        if cloud_quota is not None:
            err_out["cloud_quota"] = cloud_quota
        return 400, err_out


# ── Per-User Task Config Web Controller ──

_FALLBACK_TASK_LABELS_ZH: dict[str, str] = {
    # OK-WW / OK-EF / OK-NTE
    "DailyTask": "每日任务",
    "DailyRoutineTask": "日常任务",
    "AnomalyTask": "异象界域",
    "AnomalyHunter": "异象追猎",
    "AnomalyPilgrimage": "异象巡礼",
    "ActivityRewardTask": "活动奖励",
    "FarmEchoTask": "刷声骸",
    "NightmareNestTask": "噩梦巢穴",
    "GardenTask": "自动周常乐园",
    # M7A (Honkai: Star Rail)
    "main": "完整运行",
    "routine": "日常任务",
    "daily": "每日任务",
    "power": "清体力",
    "universe": "模拟宇宙",
    "divergent": "差分宇宙",
    "currencywars": "货币战争",
    "unknowable": "不可知域",
    "forgottenhall": "混沌回忆",
    "purefiction": "虚构叙事",
    "apocalyptic": "末日幻影",
    # BGI (Genshin Impact) & ZZZ (Zenless Zone Zero OneDragon)
    "one_dragon": "一条龙",
    "claim_daily_rewards": "领取每日奖励",
    "daily_signin": "每日抽签",
    "random_play": "录像店营业",
    "coffee": "咖啡店",
    "charge_plan": "体力刷本",
    "engagement_reward": "活跃度奖励",
    "city_fund": "丽都城募",
    "ridu_weekly": "丽都周纪",
    "notorious_hunt": "恶名狩猎",
    "lost_void": "迷失之地",
    "suibian_temple": "随便观",
    "shiyu_defense": "式舆防卫战",
    "intel_board": "情报板",
    "drive_disc_dismantle": "驱动盘拆解",
    "email": "邮件领取",
    "redemption_code": "兑换码",
    "game": "仅启动云游戏",
}

_FALLBACK_FIELD_LABELS_ZH: dict[str, str] = {
    "Exit After Task": "任务完成后退出游戏",
    "exit after task": "任务完成后退出游戏",
    "exit_after_task": "任务完成后退出游戏",
    "Routine Items": "日常执行项目",
    "routine items": "日常执行项目",
    "routine_items": "日常执行项目",
    "enabled": "启用",
    "_enabled": "启用",
    "enable": "启用",
    "Enable": "启用",
    "Use Stamina": "清理体力",
    "Additional Tasks to Run After Daily Task": "每日任务后运行的附加任务",
    "Check Monthly Card": "检查月卡弹窗",
    "Monthly Card Time": "月卡弹窗时间(小时)",
    "EnabledTasks": "一条龙启用项目",
    "RoundNum": "挑战次数",
    "DomainName": "秘境名称",
    "country": "国家/地区",
    "party_name": "配队名称",
    "timeout": "超时时间",
}

_FALLBACK_FIELD_DESCRIPTIONS_ZH: dict[str, str] = {
    "Exit After Task": "成功执行任务后自动退出游戏和程序",
    "Exit the Game and the App after Successfully Executing the Task": "成功执行任务后自动退出游戏和程序",
}

_FALLBACK_OPTION_LABELS_ZH: dict[str, str] = {
    "Yes": "是",
    "No": "否",
    "auto": "自动",
    "disabled": "禁用",
    "DefaultRenderDevice": "默认输出设备",
    "Check Weekly Garden": "检测每周乐园",
    "Auto Farm all Nightmare Nest": "自动刷所有梦魇巢穴",
}

_KIND_ALIAS_MAP: dict[str, str] = {
    "bool": "boolean",
    "boolean": "boolean",
    "checkbox": "boolean",
    "switch": "boolean",
    "drop_down": "select",
    "dropdown": "select",
    "select": "select",
    "enum": "select",
    "multi_selection": "multi_selection",
    "multiselection": "multi_selection",
    "multi_select": "multi_selection",
    "multiselect": "multi_selection",
    "routine_items": "routine_items",
    "checklist": "routine_items",
    "int": "integer",
    "integer": "integer",
    "float": "number",
    "number": "number",
    "double": "number",
    "text_edit": "multiline",
    "textarea": "multiline",
    "multiline": "multiline",
    "json": "json",
    "object": "json",
    "dict": "json",
    "list": "list",
    "array": "list",
    "str": "text",
    "string": "text",
    "text": "text",
    "line_edit": "text",
}


def _contains_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _fallback_task_label(task_id: str, raw_label: str) -> str:
    clean_label = str(raw_label or "").strip()
    if clean_label and clean_label != task_id and _contains_cjk(clean_label):
        return clean_label
    if task_id in _FALLBACK_TASK_LABELS_ZH:
        return _FALLBACK_TASK_LABELS_ZH[task_id]
    if clean_label and clean_label != task_id:
        return clean_label
    return clean_label or task_id


def format_task_display_name(
    game_id: str,
    task_id: str,
    *,
    catalog_tasks: Any = None,
    schema: dict[str, Any] | None = None,
) -> str:
    """Resolve a canonical task key (or prefix like ``one_dragon:xxx``) to its Chinese display name."""
    raw = str(task_id or "").strip()
    if not raw:
        return ""

    # Handle BGI named one_dragon config (e.g. "one_dragon:默认配置") before CJK short-circuit
    if ":" in raw:
        prefix, suffix = raw.split(":", 1)
        prefix_clean = prefix.strip()
        suffix_clean = suffix.strip()
        if prefix_clean in _FALLBACK_TASK_LABELS_ZH and suffix_clean:
            return f"{_FALLBACK_TASK_LABELS_ZH[prefix_clean]}（{suffix_clean}）"

    if _contains_cjk(raw):
        return raw

    needle = raw.lower()
    candidates: list[str] = []

    def _scan_items(source: Any) -> None:
        items = source.get("tasks") if isinstance(source, dict) else source
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("class_name") or item.get("id") or item.get("name") or "").strip()
            if tid != raw and tid.lower() != needle:
                continue
            for k in ("name_zh", "display_name", "name", "label"):
                lbl = str(item.get(k) or "").strip()
                if lbl and lbl != tid and lbl not in candidates:
                    candidates.append(lbl)

    _scan_items(catalog_tasks)
    if isinstance(schema, dict):
        _scan_items(schema)
        raw_cfgs = schema.get("task_configs")
        if isinstance(raw_cfgs, dict):
            for tid_raw, detail in raw_cfgs.items():
                tid = str(tid_raw or "").strip()
                if (tid == raw or tid.lower() == needle) and isinstance(detail, dict):
                    lbl = str(detail.get("name") or "").strip()
                    if lbl and lbl != tid and lbl not in candidates:
                        candidates.append(lbl)

    # Prefer CJK display name from live catalog / cached schema first
    for lbl in candidates:
        if _contains_cjk(lbl):
            return lbl

    # Next use static Chinese fallback table (exact then case-insensitive)
    if raw in _FALLBACK_TASK_LABELS_ZH:
        return _FALLBACK_TASK_LABELS_ZH[raw]
    for k, zh in _FALLBACK_TASK_LABELS_ZH.items():
        if k.lower() == needle:
            return zh

    if candidates:
        return candidates[0]
    return raw


def format_tasks_display_label(
    game_id: str,
    task_ids: Iterable[str],
    *,
    catalog_tasks: Any = None,
    schema: dict[str, Any] | None = None,
    sep: str = "、",
) -> str:
    """Format a sequence of task keys into a Chinese display string."""
    labels: list[str] = []
    for tid in task_ids:
        lbl = format_task_display_name(
            game_id,
            tid,
            catalog_tasks=catalog_tasks,
            schema=schema,
        )
        if lbl:
            labels.append(lbl)
    return sep.join(labels)


def resolve_task_key_alias(
    game_id: str,
    raw_task_name: str,
    *,
    catalog_tasks: Any = None,
    schema: dict[str, Any] | None = None,
    known_keys: Iterable[str] | None = None,
) -> str:
    """Resolve a user-supplied task name or Chinese display alias to its canonical task key.

    Supports:
    - Exact / case-insensitive canonical task keys (whitelist, live catalog, cached schema, overrides)
    - Live catalog / cached schema display labels (name_zh / display_name / name / raw_name / label)
    - Static Chinese fallback labels (_FALLBACK_TASK_LABELS_ZH), prioritizing tasks allowed for game_id
    """
    raw = str(raw_task_name or "").strip()
    if not raw:
        return ""
    gid = str(game_id or "").strip().lower()
    needle = raw.lower()

    catalog_entries: list[tuple[str, list[str]]] = []
    seen_ids: set[str] = set()

    def _collect_items(source: Any) -> None:
        items = source.get("tasks") if isinstance(source, dict) else source
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("class_name") or item.get("id") or item.get("name") or "").strip()
            if not tid:
                continue
            labels = [
                str(item.get(k) or "").strip()
                for k in ("name_zh", "display_name", "name", "raw_name", "label")
                if str(item.get(k) or "").strip()
            ]
            if tid not in seen_ids:
                seen_ids.add(tid)
                catalog_entries.append((tid, labels))
            else:
                for existing_tid, existing_labels in catalog_entries:
                    if existing_tid == tid:
                        for lbl in labels:
                            if lbl not in existing_labels:
                                existing_labels.append(lbl)
                        break

    _collect_items(catalog_tasks)
    if isinstance(schema, dict):
        _collect_items(schema)
        raw_cfgs = schema.get("task_configs")
        if isinstance(raw_cfgs, dict):
            for tid_raw, detail in raw_cfgs.items():
                tid = str(tid_raw or "").strip()
                if not tid:
                    continue
                lbl = str(detail.get("name") or "").strip() if isinstance(detail, dict) else ""
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    catalog_entries.append((tid, [lbl] if lbl else []))
                elif lbl:
                    for existing_tid, existing_labels in catalog_entries:
                        if existing_tid == tid and lbl not in existing_labels:
                            existing_labels.append(lbl)
                            break

    whitelist = PERSONAL_TASK_WHITELIST.get(gid) or ()
    extra_keys = [str(k).strip() for k in (known_keys or ()) if str(k).strip()]

    # 1. Exact canonical key match
    if raw in whitelist:
        return raw
    for tid, _ in catalog_entries:
        if tid == raw:
            return tid
    if raw in extra_keys:
        return raw

    # 2. Case-insensitive canonical key match
    for tid in whitelist:
        if tid.lower() == needle:
            return tid
    for tid, _ in catalog_entries:
        if tid.lower() == needle:
            return tid
    for key in extra_keys:
        if key.lower() == needle:
            return key

    # 3. Display-name / Chinese alias match from live catalog & cached schema
    for require_allowed in (True, False):
        for tid, labels in catalog_entries:
            if require_allowed and not is_task_allowed_for_game(gid, tid):
                continue
            if any(lbl.lower() == needle for lbl in labels):
                return tid

    # 4. Static Chinese fallback label map (_FALLBACK_TASK_LABELS_ZH)
    for require_allowed in (True, False):
        for tid, zh_label in _FALLBACK_TASK_LABELS_ZH.items():
            if require_allowed and not is_task_allowed_for_game(gid, tid):
                continue
            if zh_label.strip().lower() == needle:
                return tid

    return raw


def _fallback_field_label(field_key: str, raw_label: str) -> str:
    clean_label = str(raw_label or "").strip()
    if clean_label and clean_label != field_key:
        return clean_label
    if field_key in _FALLBACK_FIELD_LABELS_ZH:
        return _FALLBACK_FIELD_LABELS_ZH[field_key]
    lower_key = field_key.lower()
    if lower_key in _FALLBACK_FIELD_LABELS_ZH:
        return _FALLBACK_FIELD_LABELS_ZH[lower_key]
    return clean_label or field_key


def _fallback_field_description(field_key: str, raw_desc: str) -> str:
    clean_desc = str(raw_desc or "").strip()
    if clean_desc in _FALLBACK_FIELD_DESCRIPTIONS_ZH:
        return _FALLBACK_FIELD_DESCRIPTIONS_ZH[clean_desc]
    if not clean_desc and field_key in _FALLBACK_FIELD_DESCRIPTIONS_ZH:
        return _FALLBACK_FIELD_DESCRIPTIONS_ZH[field_key]
    return clean_desc


def _is_routine_items_list(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) > 0
        and all(isinstance(item, dict) and "id" in item and "enabled" in item for item in value)
    )


def _contains_nested_structure(value: Any) -> bool:
    if isinstance(value, dict):
        return True
    if isinstance(value, list):
        return any(isinstance(item, (dict, list)) for item in value)
    return False


def _normalize_option_scalar(raw_val: Any) -> Any:
    if isinstance(raw_val, (bool, int, float, str)):
        return raw_val
    if raw_val is None:
        return ""
    if isinstance(raw_val, dict):
        for key in ("value", "id", "key", "name"):
            if key in raw_val and raw_val[key] is not None:
                return _normalize_option_scalar(raw_val[key])
        return json.dumps(raw_val, ensure_ascii=False, sort_keys=True)
    return str(raw_val)


def _normalize_routine_meta(
    raw_meta: Any,
    option_labels: dict[str, str],
    value: Any,
    default: Any,
) -> dict[str, dict[str, Any]]:
    meta_out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_meta, dict):
        for k, entry in raw_meta.items():
            item_id = str(k or "").strip()
            if not item_id:
                continue
            if isinstance(entry, dict):
                lbl = str(entry.get("label") or entry.get("name") or option_labels.get(item_id) or item_id).strip()
                excl = entry.get("exclusive_group")
                meta_out[item_id] = {
                    "label": lbl or item_id,
                    "exclusive_group": str(excl).strip() if excl else None,
                }
            elif entry is not None:
                meta_out[item_id] = {"label": str(entry).strip() or item_id, "exclusive_group": None}

    for source in (value, default):
        if not isinstance(source, list):
            continue
        for item in source:
            if not isinstance(item, dict) or "id" not in item:
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                continue
            if item_id not in meta_out:
                raw_lbl = item.get("label") or item.get("name") or option_labels.get(item_id) or item_id
                excl = item.get("exclusive_group")
                meta_out[item_id] = {
                    "label": str(raw_lbl).strip() or item_id,
                    "exclusive_group": str(excl).strip() if excl else None,
                }
            elif meta_out[item_id]["label"] == item_id:
                fallback = item.get("label") or item.get("name") or option_labels.get(item_id)
                if fallback:
                    meta_out[item_id]["label"] = str(fallback).strip()

    for opt_key, opt_lbl in option_labels.items():
        if opt_key not in meta_out and opt_lbl:
            meta_out[opt_key] = {"label": opt_lbl, "exclusive_group": None}
    return meta_out


def _normalize_field_options(
    raw_options: Any,
    raw_option_labels: Any,
) -> tuple[list[Any], dict[str, str]]:
    """Normalize dict/primitive options into flat primitive values + {str(val): label} map."""
    labels_map: dict[str, str] = {}
    parallel_labels: list[str] | None = None
    if isinstance(raw_option_labels, dict):
        for k, v in raw_option_labels.items():
            if v is None:
                continue
            sk = str(k)
            sv = str(v).strip()
            if sv:
                labels_map[sk] = sv
    elif isinstance(raw_option_labels, list):
        parallel_labels = [str(x).strip() if x is not None else "" for x in raw_option_labels]

    options_out: list[Any] = []
    seen: set[tuple[type, Any]] = set()
    if isinstance(raw_options, (list, tuple)):
        for idx, opt in enumerate(raw_options):
            if opt is None:
                continue
            dict_label = ""
            if isinstance(opt, dict):
                raw_val = None
                for k in ("value", "id", "key", "name"):
                    if k in opt and opt[k] is not None:
                        raw_val = opt[k]
                        break
                if raw_val is None:
                    continue
                val = _normalize_option_scalar(raw_val)
                for lk in ("label", "name", "title", "text"):
                    candidate = opt.get(lk)
                    if candidate is not None and str(candidate).strip():
                        dict_label = str(candidate).strip()
                        break
            else:
                val = _normalize_option_scalar(opt)

            dedup_key = (type(val), val)
            if dedup_key not in seen:
                seen.add(dedup_key)
                options_out.append(val)

            val_key = str(val)
            if dict_label and (val_key not in labels_map or labels_map[val_key] == val_key):
                labels_map[val_key] = dict_label
            elif parallel_labels is not None and idx < len(parallel_labels) and parallel_labels[idx]:
                if val_key not in labels_map or labels_map[val_key] == val_key:
                    labels_map[val_key] = parallel_labels[idx]
            if (val_key not in labels_map or labels_map[val_key] == val_key) and val_key in _FALLBACK_OPTION_LABELS_ZH:
                labels_map[val_key] = _FALLBACK_OPTION_LABELS_ZH[val_key]

    return options_out, labels_map


def _normalize_field_kind(
    *,
    raw_kind: Any,
    raw_type: Any,
    value: Any,
    default: Any,
    has_options: bool,
) -> str:
    if _is_routine_items_list(value) or _is_routine_items_list(default):
        return "routine_items"

    kind_str = str(raw_kind or "").strip().lower()
    type_str = str(raw_type or "").strip().lower()
    resolved = _KIND_ALIAS_MAP.get(kind_str) or _KIND_ALIAS_MAP.get(type_str) or ""

    if resolved == "routine_items":
        return "routine_items"

    sample = value if value is not None else default
    if not resolved:
        if isinstance(sample, bool):
            resolved = "boolean"
        elif isinstance(sample, int):
            resolved = "integer"
        elif isinstance(sample, float):
            resolved = "number"
        elif isinstance(sample, dict):
            resolved = "json"
        elif isinstance(sample, list):
            resolved = "json" if _contains_nested_structure(sample) else "list"
        else:
            resolved = "text"

    if resolved in {"list", "text"} and (
        _contains_nested_structure(value) or _contains_nested_structure(default)
    ):
        return "json"
    if resolved == "list" and has_options:
        return "multi_selection"
    if resolved == "select" and not has_options:
        if _contains_nested_structure(sample):
            return "json"
        return "text"
    if resolved == "multi_selection" and not has_options:
        if _contains_nested_structure(sample):
            return "json"
        return "list"
    return resolved


def _normalize_field_schema(
    game_id: str,
    raw_field: dict[str, Any],
    *,
    locked_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Sanitize and normalize a single field schema for safe Chinese rendering with zero [object Object]."""
    gid = str(game_id or "").strip().lower()
    locked = locked_fields if locked_fields is not None else dict((DEFAULT_GAME_METADATA.get(gid) or {}).get("locked_task_fields") or {})
    f_copy = sanitize_task_config_field_schema(gid, raw_field)
    fkey = str(f_copy.get("key") or "").strip()

    raw_label = str(f_copy.get("label") or f_copy.get("title") or f_copy.get("name") or "").strip()
    raw_desc = str(f_copy.get("description") or f_copy.get("desc") or "").strip()
    f_copy["key"] = fkey
    f_copy["label"] = _fallback_field_label(fkey, raw_label)
    f_copy["description"] = _fallback_field_description(fkey, raw_desc)

    has_options_key = "options" in f_copy or "options_available" in f_copy or "option_labels" in f_copy
    raw_options = f_copy.get("options") if f_copy.get("options") is not None else f_copy.get("options_available")
    options_out, option_labels = _normalize_field_options(
        raw_options,
        f_copy.get("option_labels"),
    )

    val = f_copy.get("value")
    default_val = f_copy.get("default")
    kind = _normalize_field_kind(
        raw_kind=f_copy.get("kind"),
        raw_type=f_copy.get("type"),
        value=val,
        default=default_val,
        has_options=bool(options_out),
    )
    f_copy["kind"] = kind

    if kind == "routine_items":
        routine_meta = _normalize_routine_meta(
            f_copy.get("routine_meta"),
            option_labels,
            val,
            default_val,
        )
        for item_id, info in routine_meta.items():
            if info.get("label") and (item_id not in option_labels or option_labels[item_id] == item_id):
                option_labels[item_id] = str(info["label"])
        if not options_out:
            source_ids: list[str] = []
            for src in (val, default_val):
                if isinstance(src, list):
                    for item in src:
                        if isinstance(item, dict) and item.get("id") is not None:
                            sid = str(item["id"]).strip()
                            if sid and sid not in source_ids:
                                source_ids.append(sid)
            for rid in routine_meta:
                if rid not in source_ids:
                    source_ids.append(rid)
            options_out = source_ids
        f_copy["routine_meta"] = routine_meta
        f_copy["options"] = options_out
        f_copy["option_labels"] = option_labels
    elif has_options_key or options_out or option_labels:
        f_copy["options"] = options_out
        if option_labels:
            f_copy["option_labels"] = option_labels
        elif "option_labels" in f_copy:
            f_copy["option_labels"] = {}

    if "allow_duplication" in f_copy:
        f_copy["allow_duplication"] = bool(f_copy.get("allow_duplication"))

    raw_sub_configs = f_copy.get("sub_configs")
    if isinstance(raw_sub_configs, dict):
        norm_sub: dict[str, list[str]] = {}
        for sk, sv in raw_sub_configs.items():
            if isinstance(sv, (list, tuple)):
                child_keys = [
                    str(x).strip()
                    for x in sv
                    if x is not None and str(x).strip() and not is_task_config_field_hidden(str(x))
                ]
            elif sv is not None and str(sv).strip() and not is_task_config_field_hidden(str(sv)):
                child_keys = [str(sv).strip()]
            else:
                child_keys = []
            norm_sub[str(sk)] = child_keys
        if norm_sub:
            f_copy["sub_configs"] = norm_sub
        else:
            f_copy.pop("sub_configs", None)
    elif "sub_configs" in f_copy:
        f_copy.pop("sub_configs", None)

    if fkey in locked:
        f_copy["locked"] = True
        f_copy["value"] = locked[fkey]
    elif "locked" not in f_copy:
        f_copy["locked"] = False

    if "visible" not in f_copy:
        f_copy["visible"] = True
    return f_copy


def normalize_game_schema(
    game_id: str,
    raw_tasks_data: Any,
    task_configs: dict[str, dict[str, Any]],
    *,
    workflows: list[Any] | None = None,
) -> dict[str, Any]:
    """Normalize heterogeneous child-game /api/tasks + /api/tasks/{id}/config into a uniform schema."""
    gid = game_id.strip().lower()
    meta = DEFAULT_GAME_METADATA.get(gid) or {}
    locked_fields = dict(meta.get("locked_task_fields") or {})

    tasks_list: list[dict[str, Any]] = []
    one_dragon_configs: list[str] = []
    plans: list[dict[str, Any]] = []

    if isinstance(raw_tasks_data, dict):
        raw_items = raw_tasks_data.get("tasks") if isinstance(raw_tasks_data.get("tasks"), list) else []
        if isinstance(raw_tasks_data.get("one_dragon_configs"), list):
            one_dragon_configs = [str(x) for x in raw_tasks_data["one_dragon_configs"] if str(x).strip()]
        if isinstance(raw_tasks_data.get("plans"), list):
            plans = [p for p in raw_tasks_data["plans"] if isinstance(p, dict)]
    elif isinstance(raw_tasks_data, list):
        raw_items = raw_tasks_data
    else:
        raw_items = []

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("class_name") or item.get("id") or item.get("name") or "").strip()
        if not tid or not is_task_allowed_for_game(gid, tid):
            continue
        raw_label = str(item.get("name_zh") or item.get("display_name") or item.get("name") or tid).strip()
        label = _fallback_task_label(tid, raw_label)
        tasks_list.append(
            {
                "id": tid,
                "name": label,
                "kind": str(item.get("kind") or "onetime"),
                "description": str(item.get("description") or ""),
                "group": str(item.get("group") or ""),
                "config_count": int(item.get("config_count") or 0),
            }
        )

    normalized_configs: dict[str, dict[str, Any]] = {}
    for tid, detail in task_configs.items():
        if not isinstance(detail, dict) or not is_task_allowed_for_game(gid, tid):
            continue
        raw_fields = detail.get("fields")
        if isinstance(raw_fields, list) and raw_fields:
            fields_out: list[dict[str, Any]] = []
            for f in raw_fields:
                if not isinstance(f, dict):
                    continue
                fkey = str(f.get("key") or "").strip()
                if not fkey or is_task_config_field_hidden(fkey):
                    continue
                fields_out.append(_normalize_field_schema(gid, f, locked_fields=locked_fields))
            raw_cfg_map = detail.get("config") if isinstance(detail.get("config"), dict) else {}
            cleaned_cfg_map = {
                str(k): sanitize_task_config_value(gid, str(k), v)
                for k, v in raw_cfg_map.items()
                if not is_task_config_field_hidden(str(k))
            }
            normalized_configs[tid] = {
                "mode": "fields",
                "task_id": tid,
                "name": _fallback_task_label(tid, str(detail.get("name") or tid)),
                "fields": fields_out,
                "config": cleaned_cfg_map,
            }
        else:
            raw_cfg = detail.get("config") if isinstance(detail.get("config"), dict) else {}
            cleaned_cfg = {
                str(k): sanitize_task_config_value(gid, str(k), v)
                for k, v in raw_cfg.items()
                if not is_task_config_field_hidden(str(k))
            }
            normalized_configs[tid] = {
                "mode": "json_kv",
                "task_id": tid,
                "section": str(detail.get("section") or ""),
                "name": _fallback_task_label(tid, str(detail.get("name") or tid)),
                "fields": _infer_fields_from_dict(cleaned_cfg, locked_fields=locked_fields, game_id=gid),
                "config": cleaned_cfg,
            }

    return {
        "game_id": gid,
        "tasks": tasks_list,
        "task_configs": normalized_configs,
        "workflows": list(workflows or []),
        "one_dragon_configs": one_dragon_configs,
        "plans": plans,
        "locked_fields": locked_fields,
    }


def _infer_fields_from_dict(
    cfg: dict[str, Any],
    *,
    locked_fields: dict[str, Any] | None = None,
    game_id: str = "",
) -> list[dict[str, Any]]:
    locked = locked_fields or {}
    gid = str(game_id or "").strip().lower()
    fields: list[dict[str, Any]] = []
    for key, raw_val in cfg.items():
        k = str(key)
        if is_task_config_field_hidden(k):
            continue
        val = sanitize_task_config_value(gid, k, raw_val) if gid else raw_val
        if isinstance(val, bool):
            kind = "boolean"
        elif isinstance(val, int):
            kind = "integer"
        elif isinstance(val, float):
            kind = "number"
        elif _is_routine_items_list(val):
            kind = "routine_items"
        elif isinstance(val, list):
            kind = "json" if _contains_nested_structure(val) else "list"
        elif isinstance(val, dict):
            kind = "json"
        else:
            kind = "text"
        field_item: dict[str, Any] = {
            "key": k,
            "label": _fallback_field_label(k, k),
            "description": _fallback_field_description(k, ""),
            "kind": kind,
            "value": locked[k] if k in locked else val,
            "default": val,
            "visible": True,
            "locked": k in locked,
        }
        field_item = _normalize_field_schema(gid, field_item, locked_fields=locked)
        fields.append(field_item)
    return fields


def _filter_cached_schema(game_id: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Ensure even previously cached schemas strictly respect whitelists, sanitization, and i18n normalization."""
    gid = game_id.strip().lower()
    meta = DEFAULT_GAME_METADATA.get(gid) or {}
    locked_fields = dict(meta.get("locked_task_fields") or {})
    out = dict(schema)
    raw_tasks = out.get("tasks")
    if isinstance(raw_tasks, list):
        filtered_tasks: list[dict[str, Any]] = []
        for t in raw_tasks:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "")
            if not is_task_allowed_for_game(gid, tid):
                continue
            t_copy = dict(t)
            t_copy["name"] = _fallback_task_label(tid, str(t_copy.get("name") or tid))
            filtered_tasks.append(t_copy)
        out["tasks"] = filtered_tasks
    raw_cfgs = out.get("task_configs")
    if isinstance(raw_cfgs, dict):
        filtered_cfgs: dict[str, Any] = {}
        for tid, cfg in raw_cfgs.items():
            if not is_task_allowed_for_game(gid, str(tid)):
                continue
            if isinstance(cfg, dict):
                cfg_copy = dict(cfg)
                if isinstance(cfg_copy.get("fields"), list):
                    cfg_copy["fields"] = [
                        _normalize_field_schema(gid, f, locked_fields=locked_fields)
                        for f in cfg_copy["fields"]
                        if isinstance(f, dict) and not is_task_config_field_hidden(str(f.get("key") or ""))
                    ]
                if isinstance(cfg_copy.get("config"), dict):
                    cfg_copy["config"] = {
                        str(k): sanitize_task_config_value(gid, str(k), v)
                        for k, v in cfg_copy["config"].items()
                        if not is_task_config_field_hidden(str(k))
                    }
                filtered_cfgs[tid] = cfg_copy
            else:
                filtered_cfgs[tid] = cfg
        out["task_configs"] = filtered_cfgs
    return out


def _strip_hidden_config_fields(value: object) -> object:
    """Recursively drop game-internal scheduler/auto-daily keys from a submitted task config."""
    if isinstance(value, dict):
        cleaned: dict[str, object] = {}
        for key, item in value.items():
            key_str = str(key)
            if is_task_config_field_hidden(key_str):
                continue
            cleaned[key_str] = _strip_hidden_config_fields(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_hidden_config_fields(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_hidden_config_fields(item) for item in value]
    return value


def _validate_config_value(value: object, *, depth: int = 0) -> str:
    """Return an error message when a task config value exceeds size, depth, or entry limits."""
    if depth > _MAX_CONFIG_DEPTH:
        return f"任务配置嵌套层级过深（最多 {_MAX_CONFIG_DEPTH} 层）"
    if isinstance(value, str):
        if len(value.encode("utf-8")) > _MAX_CONFIG_STRING_BYTES:
            return f"配置项文本过长（单个字符串最多 {_MAX_CONFIG_STRING_BYTES // 1024} KB）"
        return ""
    if value is None or isinstance(value, (bool, int, float)):
        return ""
    if isinstance(value, list):
        if len(value) > _MAX_CONFIG_LIST_ITEMS:
            return f"配置数组过长（最多 {_MAX_CONFIG_LIST_ITEMS} 项）"
        for item in value:
            err = _validate_config_value(item, depth=depth + 1)
            if err:
                return err
        return ""
    if isinstance(value, dict):
        if len(value) > _MAX_CONFIG_DICT_ITEMS:
            return f"配置对象字段过多（最多 {_MAX_CONFIG_DICT_ITEMS} 个）"
        for key, item in value.items():
            if len(str(key).encode("utf-8")) > _MAX_CONFIG_STRING_BYTES:
                return "配置项字段名过长"
            err = _validate_config_value(item, depth=depth + 1)
            if err:
                return err
        return ""
    return "配置值包含不支持的数据类型"


def _validate_task_name_list(raw: object, field_label: str) -> str:
    """Validate a submitted task-name list, returning an error message when limits are exceeded."""
    if not isinstance(raw, list):
        return f"{field_label} 必须为字符串数组"
    if len(raw) > _MAX_TASKS_PER_LIST:
        return f"{field_label} 条目过多（最多 {_MAX_TASKS_PER_LIST} 项）"
    for item in raw:
        if len(str(item).encode("utf-8")) > _MAX_TASK_NAME_BYTES:
            return f"{field_label} 中存在过长的任务名"
    return ""


class UserTaskConfigWebController:
    """Framework-agnostic handler layer for /api/cloudgameuid/u/config/{token} endpoints."""

    def __init__(
        self,
        *,
        store: UserTaskConfigSessionStore,
        bindings: CGMBindingStore,
        schedules: CGMGameScheduleStore,
        schema_cache: CGMSchemaCacheStore,
        client_factory: Callable[[], CloudGameManagerClient],
        pin_store: CGMUserPinStore | Any | None = None,
        auto_daily_sync: AutoDailySyncCallback | None = None,
        login_store: UnifiedLoginSessionStore | None = None,
        login_launcher: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        login_poller: Callable[..., dict[str, Any] | None] | None = None,
        login_canceller: Callable[..., Awaitable[bool]] | None = None,
        channel_lister: Callable[[str], list[dict[str, str]]] | None = None,
        max_pin_failures: int = 5,
    ) -> None:
        self.store = store
        self.bindings = bindings
        self.schedules = schedules
        self.schema_cache = schema_cache
        self.client_factory = client_factory
        self.pin_store = pin_store if pin_store is not None else _InMemoryPinStore()
        self.auto_daily_sync = auto_daily_sync
        self.login_store = login_store if login_store is not None else CGM_LOGIN_STORE
        self.login_launcher = login_launcher
        self.login_poller = login_poller
        self.login_canceller = login_canceller
        self.channel_lister = channel_lister
        self._max_pin_failures = max(1, int(max_pin_failures))
        self._inline_request_owners: dict[str, str] = {}

    def _remember_inline_request_owner(self, request_id: str, user_id: str) -> None:
        rid = str(request_id or "").strip()
        uid = str(user_id or "").strip()
        if not rid or not uid:
            return
        with self.store.transaction():
            self._inline_request_owners[rid] = uid
            if len(self._inline_request_owners) > 128:
                for stale in list(self._inline_request_owners.keys())[:-128]:
                    self._inline_request_owners.pop(stale, None)

    def _inline_request_owned_by(self, request_id: str, user_id: str) -> bool | None:
        """Return ownership when recorded, or None when the request id is unknown to this controller."""
        rid = str(request_id or "").strip()
        if not rid:
            return None
        with self.store.transaction():
            owner = self._inline_request_owners.get(rid)
        if owner is None:
            return None
        return owner == str(user_id or "").strip()

    def _check_claim_cookie(
        self,
        session: UserTaskConfigSession,
        cookie_val: str | None,
        *,
        require_claimed: bool = False,
    ) -> bool:
        incoming = str(cookie_val or "").strip()
        with self.store.transaction():
            if not session.claim_id:
                return not require_claimed
            return bool(incoming and hmac.compare_digest(session.claim_id, incoming))

    def _require_ready_session(
        self,
        token: str,
        cookie_val: str | None = None,
        *,
        require_pin_verified: bool = True,
    ) -> tuple[UserTaskConfigSession | None, tuple[int, dict[str, Any]] | None]:
        sess = self.store.get(token)
        if sess is None:
            return None, (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})
        incoming = str(cookie_val or "").strip()
        with self.store.transaction():
            has_claim = bool(sess.claim_id)
            claim_matches = has_claim and bool(incoming) and hmac.compare_digest(sess.claim_id, incoming)
            pin_ok = sess.pin_verified
        if has_claim and not claim_matches:
            return None, (
                403,
                {
                    "ok": False,
                    "claim_conflict": True,
                    "message": "该任务配置链接已被通过密码校验的浏览器会话锁定。如非本人操作，请返回 QQ 重新获取。",
                },
            )
        if require_pin_verified and (not pin_ok or not has_claim):
            return None, (
                403,
                {
                    "ok": False,
                    "need_pin_verify": True,
                    "pin_is_set": self.pin_store.has_pin(sess.user_id),
                    "message": "请先输入 4 位或 6 位数字安全密码解锁个人配置。",
                },
            )
        return sess, None

    def get_page(self, token: str, cookie_val: str | None = None) -> tuple[int, str, str | None]:
        sess = self.store.get(token)
        if sess is None:
            return 404, render_expired_html("任务配置链接已失效"), None
        pin_is_set = self.pin_store.has_pin(sess.user_id)
        # Never mint/bind claim_id on GET (prevents QQ link preview crawlers / in-app WebView prefetch lockout)
        if not self._check_claim_cookie(sess, cookie_val, require_claimed=False):
            return 403, render_user_config_html(sess, pin_is_set=pin_is_set, claim_conflict=True), None
        return 200, render_user_config_html(sess, pin_is_set=pin_is_set, claim_conflict=False), None

    def session_created_at(self, token: str) -> float | None:
        """Return the creation timestamp of a config session without exposing store internals."""
        sess = self.store.get(token)
        if sess is None:
            return None
        return float(sess.created_at)

    def verify_pin(
        self,
        token: str,
        pin_input: str,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=False)
        if err is not None or sess is None:
            code, payload = err or (404, {"ok": False, "expired": True, "message": "配置链接已失效"})
            return code, payload, None
        candidate = str(pin_input or "").strip()
        if not is_valid_pin_format(candidate):
            return 400, {"ok": False, "message": "请输入 4 位或 6 位纯数字密码（例如 1234 或 123456）"}, None
        has_pin = self.pin_store.has_pin(sess.user_id)

        new_claim: str | None = None
        pin_created = False
        exceeded = False
        with self.store.transaction():
            if sess.claim_id:
                incoming = str(cookie_val or "").strip()
                if not incoming or not hmac.compare_digest(sess.claim_id, incoming):
                    return (
                        403,
                        {
                            "ok": False,
                            "claim_conflict": True,
                            "message": "该任务配置链接已被通过密码校验的浏览器会话锁定。如非本人操作，请返回 QQ 重新获取。",
                        },
                        None,
                    )
            if not has_pin:
                self.pin_store.set_pin(sess.user_id, candidate)
                pin_created = True
                matched = True
            else:
                matched = self.pin_store.verify_pin(sess.user_id, candidate)

            if matched:
                sess.pin_verified = True
                sess.pin_fail_count = 0
                if not sess.claim_id:
                    new_claim = secrets.token_urlsafe(18)
                    sess.claim_id = new_claim
            else:
                sess.pin_fail_count += 1
                exceeded = sess.pin_fail_count >= self._max_pin_failures

        if matched:
            msg = (
                "4 位或 6 位安全密码已设置并锁定当前浏览器，正在加载你的任务配置..."
                if pin_created
                else "密码校验通过，正在加载你的任务配置..."
            )
            return 200, {"ok": True, "pin_verified": True, "pin_created": pin_created, "message": msg}, new_claim

        if exceeded:
            self.store.revoke(token)
            return (
                429,
                {
                    "ok": False,
                    "expired": True,
                    "message": "密码连续输入错误过多，本次配置链接已作废，请返回 QQ 重新获取（忘记密码可发送「cg重置密码」）。",
                },
                None,
            )
        return (
            403,
            {
                "ok": False,
                "message": "密码不正确，请重试（忘记密码可在 QQ 发送「cg重置密码」无需验证重置）。",
            },
            None,
        )

    def _prepare_inline_login_payload(
        self,
        token: str,
        data: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        payload = dict(data)
        login_token = str(payload.get("login_token") or "").strip()
        new_claim: str | None = None
        if login_token:
            login_sess = self.login_store.get(login_token)
            if login_sess is not None:
                with self.login_store.transaction():
                    login_sess.pin_verified = True
                    if not login_sess.claim_id:
                        new_claim = secrets.token_urlsafe(18)
                        login_sess.claim_id = new_claim
                payload.setdefault("login_modes", list(login_sess.login_modes))
                payload.setdefault("game_id", login_sess.game_id)
                payload.setdefault("game_label", login_sess.game_label)
                payload.setdefault("alias", login_sess.alias)
                payload.setdefault("account_tag", login_sess.account_tag)
                payload.setdefault("expires_at_ms", int(login_sess.expires_at * 1000))
                payload.setdefault("server_now_ms", int(time.time() * 1000))
                payload.setdefault("remaining_seconds", max(0.0, login_sess.expires_at - time.time()))
                payload.setdefault("require_chat_confirm", bool(login_sess.require_chat_confirm))
            payload["login_url"] = f"{CGM_USER_ROUTE_PREFIX}/login/{login_token}"
            payload["api_base"] = f"{CGM_USER_ROUTE_PREFIX}/api/login/{login_token}"
        return payload, new_claim

    async def start_inline_login(
        self,
        token: str,
        game_id: str,
        alias: str = "",
        *,
        force_relogin: bool = False,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            code, payload = err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})
            return code, payload, None
        gid = str(game_id or "").strip().lower()
        if not gid or gid not in {s.game_id for s in self.schedules.list_all()}:
            return 400, {"ok": False, "message": "请选择要登录的游戏。"}, None
        if self.login_launcher is None:
            return 503, {"ok": False, "message": "当前环境未启用网页面板内登录。"}, None
        clean_alias = str(alias or "").strip()[:32] or None
        try:
            result = await self.login_launcher(
                user_id=sess.user_id,
                game_id=gid,
                alias=clean_alias,
                is_group=sess.source_is_group,
                source_channel=dict(sess.source_channel) if sess.source_channel else None,
                force_relogin=bool(force_relogin),
            )
        except Exception as exc:
            logger.warning(f"[CloudGameUID] 网页面板发起登录失败: {exc}")
            return 502, {"ok": False, "message": f"发起登录失败：{exc}"}, None
        if not isinstance(result, dict):
            return 502, {"ok": False, "message": "发起登录失败：未返回有效结果。"}, None
        if not result.get("ok"):
            return 502, {"ok": False, "message": str(result.get("message") or "发起登录失败。")}, None
        self._remember_inline_request_owner(str(result.get("request_id") or ""), sess.user_id)
        if result.get("queued"):
            return 200, {
                "ok": True,
                "queued": True,
                "request_id": str(result.get("request_id") or ""),
                "message": "共享队列正忙，正在排队等待登录会话……",
            }, None
        payload, new_claim = self._prepare_inline_login_payload(token, result)
        payload.setdefault("ok", True)
        payload.setdefault("queued", False)
        return 200, payload, new_claim

    def poll_inline_login(
        self,
        token: str,
        request_id: str,
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            code, payload = err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})
            return code, payload, None
        rid = str(request_id or "").strip()
        if not rid:
            return 400, {"ok": False, "message": "缺少排队请求 ID。"}, None
        result: dict[str, Any] | None = None
        if self.login_poller is not None:
            if _callback_accepts_user_id(self.login_poller):
                try:
                    result = self.login_poller(rid, user_id=sess.user_id)
                except TypeError as exc:
                    logger.debug(f"[CloudGameUID] 登录轮询回调不接受 user_id，回退旧调用: {exc}")
                    result = self.login_poller(rid)
            else:
                result = self.login_poller(rid)
        if not isinstance(result, dict):
            return 200, {
                "ok": True,
                "queued": True,
                "request_id": rid,
                "message": "正在排队等待登录会话……",
            }, None
        rid_owner = self._inline_request_owned_by(rid, sess.user_id)
        if rid_owner is False:
            return 403, {"ok": False, "message": "无权查看该登录会话。"}, None
        login_token = str(result.get("login_token") or "").strip()
        if login_token:
            login_sess = self.login_store.get(login_token)
            if login_sess is None or login_sess.user_id != sess.user_id:
                return 403, {"ok": False, "message": "无权查看该登录会话。"}, None
            self._remember_inline_request_owner(rid, sess.user_id)
        elif rid_owner is None:
            return 403, {"ok": False, "message": "无权查看该登录会话。"}, None
        if not result.get("ok"):
            return 502, {"ok": False, "message": str(result.get("message") or "发起登录失败。")}, None
        payload, new_claim = self._prepare_inline_login_payload(token, result)
        payload.setdefault("ok", True)
        payload.setdefault("queued", False)
        return 200, payload, new_claim

    async def cancel_inline_login(
        self,
        token: str,
        request_id: str = "",
        login_token: str = "",
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})
        if self.login_canceller is None:
            return 200, {"ok": True, "cancelled": False}
        rid = str(request_id or "").strip()
        tok = str(login_token or "").strip()
        login_sess = self.login_store.get(tok) if tok else None
        if tok and login_sess is not None and login_sess.user_id != sess.user_id:
            return 403, {"ok": False, "message": "无权取消该登录会话。"}
        rid_owner = self._inline_request_owned_by(rid, sess.user_id) if rid else None
        if rid_owner is False:
            return 403, {"ok": False, "message": "无权取消该登录会话。"}
        if rid and rid_owner is None and login_sess is None:
            return 403, {"ok": False, "message": "无权取消该登录会话。"}
        if tok and login_sess is None and not rid:
            return 403, {"ok": False, "message": "无权取消该登录会话。"}
        canceller = self.login_canceller
        if _callback_accepts_user_id(canceller):
            try:
                cancelled = await canceller(request_id=rid, login_token=tok, user_id=sess.user_id)
            except TypeError as exc:
                logger.debug(f"[CloudGameUID] 登录取消回调不接受 user_id，回退旧调用: {exc}")
                cancelled = await canceller(request_id=rid, login_token=tok)
        else:
            cancelled = await canceller(request_id=rid, login_token=tok)
        return 200, {"ok": True, "cancelled": bool(cancelled)}

    def check_login_account(
        self,
        token: str,
        game_id: str,
        account_tag: str = "",
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})
        gid = str(game_id or "").strip().lower()
        tag = str(account_tag or "").strip()
        accounts, _ = self.bindings.list_accounts(gid, sess.user_id) if gid else ([], "")
        acc = next((item for item in accounts if item.account_tag == tag), None) if tag else None
        return 200, {
            "ok": True,
            "exists": acc is not None,
            "session_valid": bool(acc.session_valid) if acc is not None else False,
        }

    async def get_state(self, token: str, *, cookie_val: str | None = None) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})

        user_games = self.bindings.list_user_games(sess.user_id)
        all_schedules = self.schedules.list_all()
        schedules_map = {s.game_id: s for s in all_schedules}

        games_out: list[dict[str, Any]] = []
        for gid, (accounts, active_alias) in user_games.items():
            sched = schedules_map.get(gid) or self.schedules.get(gid)
            sanitized_accounts: list[dict[str, Any]] = []
            for acc in accounts:
                d = acc.to_dict()
                d["tasks"] = filter_allowed_tasks(gid, d.get("tasks") or [])
                d["task_configs"] = filter_allowed_task_configs(gid, d.get("task_configs"))
                sanitized_accounts.append(d)
            allowed_defaults = filter_allowed_tasks(gid, sched.default_tasks) or list(sched.default_tasks)
            login_modes = list((DEFAULT_GAME_METADATA.get(gid) or {}).get("login_modes") or ["phone_sms", "captcha"])
            games_out.append(
                {
                    "game_id": gid,
                    "display_name": sched.display_name,
                    "trigger": sched.trigger,
                    "auto_daily_time": sched.auto_daily_time,
                    "auto_daily_enabled": sched.auto_daily_enabled,
                    "task_timeout_minutes": sched.task_timeout_minutes,
                    "default_tasks": allowed_defaults,
                    "active_alias": active_alias,
                    "login_modes": login_modes,
                    "accounts": sanitized_accounts,
                }
            )

        all_games_out: list[dict[str, Any]] = []
        for sched in all_schedules:
            gid = sched.game_id
            meta = DEFAULT_GAME_METADATA.get(gid) or {}
            all_games_out.append(
                {
                    "game_id": gid,
                    "display_name": sched.display_name,
                    "trigger": sched.trigger,
                    "login_modes": list(meta.get("login_modes") or ["phone_sms", "captcha"]),
                }
            )

        selected_game = sess.initial_game_id
        if selected_game and selected_game not in schedules_map:
            selected_game = ""
        if not selected_game:
            selected_game = games_out[0]["game_id"] if games_out else ""

        available_channels: list[dict[str, str]] = []
        channel_rows = self.channel_lister(sess.user_id) if self.channel_lister is not None else []
        seen_channel_keys: set[str] = set()
        for row in channel_rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("user_type") or "").strip().lower() == "direct":
                continue
            group_id = str(row.get("group_id") or "").strip()
            key = str(row.get("key") or row.get("unified_msg_origin") or "").strip()
            if not group_id or not key or key in seen_channel_keys:
                continue
            seen_channel_keys.add(key)
            group_name = str(row.get("group_name") or "").strip()
            label = f"{group_name} ({group_id})" if group_name else f"群聊 ({group_id})"
            available_channels.append(
                {
                    "key": key,
                    "label": label,
                    "group_name": group_name,
                    "group_id": group_id,
                }
            )

        return 200, {
            "ok": True,
            "masked_qq": mask_user_id(sess.user_id),
            "owner_name": sess.owner_name,
            "selected_game_id": selected_game,
            "source_is_group": bool(sess.source_is_group),
            "source_channel_available": bool(sess.source_channel),
            "available_channels": available_channels,
            "games": games_out,
            "all_games": all_games_out,
            "expires_at_ms": int(sess.expires_at * 1000),
            **_clock_fields(sess.expires_at),
        }

    async def get_game_schema(
        self,
        token: str,
        game_id: str,
        *,
        refresh: bool = False,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})

        gid = game_id.strip().lower()
        user_accounts, _ = self.bindings.list_accounts(gid, sess.user_id)
        if not user_accounts:
            return 403, {"ok": False, "message": f"你尚未绑定 {gid} 账号，无权拉取该游戏配置"}

        if not refresh:
            cached = self.schema_cache.get(gid, allow_stale=False)
            if cached is not None:
                return 200, {"ok": True, "cached": True, "schema": _filter_cached_schema(gid, cached)}

        try:
            client = self.client_factory()
            raw_tasks = await client.list_game_tasks(gid, auto_wake=True)
            workflows = await client.list_game_workflows(gid, auto_wake=False) if gid == "m7a" else []
            # Fetch detailed config schema only for whitelisted tasks
            task_ids: list[str] = []
            raw_items = raw_tasks.get("tasks") if isinstance(raw_tasks, dict) else raw_tasks
            if isinstance(raw_items, list):
                for item in raw_items:
                    if isinstance(item, dict):
                        tid = str(item.get("class_name") or item.get("id") or item.get("name") or "").strip()
                        if tid and tid not in task_ids and is_task_allowed_for_game(gid, tid):
                            task_ids.append(tid)
                            if len(task_ids) >= 24:
                                break

            details: dict[str, dict[str, Any]] = {}
            sem = asyncio.Semaphore(8)

            async def _fetch_task_config(tid: str) -> tuple[str, dict[str, Any] | None]:
                async with sem:
                    try:
                        return tid, await client.get_task_config(gid, tid, auto_wake=False)
                    except CGMClientError as exc:
                        logger.debug(f"[CloudGameUID] 读取 {gid} 任务 {tid} 配置失败，跳过: {exc.message}")
                        return tid, None

            if task_ids:
                fetched = await asyncio.gather(*(_fetch_task_config(tid) for tid in task_ids))
                for tid, detail in fetched:
                    if detail is not None:
                        details[tid] = detail

            schema = normalize_game_schema(gid, raw_tasks, details, workflows=workflows)
            self.schema_cache.set(gid, schema)
            return 200, {"ok": True, "cached": False, "schema": schema}
        except CGMClientError as exc:
            stale = self.schema_cache.get(gid, allow_stale=True)
            if stale is not None:
                return 200, {
                    "ok": True,
                    "cached": True,
                    "stale": True,
                    "warning": f"无法连接后端实时拉取（{exc.message}），当前展示缓存配置项",
                    "schema": _filter_cached_schema(gid, stale),
                }
            return 502, {"ok": False, "message": f"拉取游戏任务配置项失败：{exc.message}"}

    async def save_account_config(
        self,
        token: str,
        payload: dict[str, Any],
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})
        if payload.get(_BODY_TOO_LARGE_KEY):
            return 413, {"ok": False, "message": "请求体过大，请精简后重试（单次保存上限 64 KB）"}

        gid = str(payload.get("game_id") or "").strip().lower()
        account_selector = str(payload.get("account_tag") or payload.get("alias") or "").strip()
        if not gid or not account_selector:
            return 400, {"ok": False, "message": "缺少 game_id 或 account_tag"}

        raw_tasks = payload.get("tasks")
        tasks: list[str] | None = None
        if raw_tasks is not None:
            list_err = _validate_task_name_list(raw_tasks, "tasks")
            if list_err:
                return 400, {"ok": False, "message": list_err}
            cleaned_tasks = [str(t).strip() for t in raw_tasks if str(t).strip()]
            disallowed = [t for t in cleaned_tasks if not is_task_allowed_for_game(gid, t)]
            if disallowed:
                return 400, {
                    "ok": False,
                    "message": f"包含不允许配置的非日常/周常任务：{', '.join(disallowed)}",
                }
            tasks = filter_allowed_tasks(gid, cleaned_tasks)

        raw_task_configs = payload.get("task_configs")
        task_configs: dict[str, dict[str, Any]] | None = None
        if raw_task_configs is not None:
            if not isinstance(raw_task_configs, dict):
                return 400, {"ok": False, "message": "task_configs 必须为对象"}
            if len(raw_task_configs) > _MAX_TASK_CONFIG_ENTRIES:
                return 400, {
                    "ok": False,
                    "message": f"task_configs 条目过多（最多 {_MAX_TASK_CONFIG_ENTRIES} 个）",
                }
            task_configs = {}
            for tid, cfg in raw_task_configs.items():
                clean_tid = str(tid).strip()
                if clean_tid and isinstance(cfg, dict) and is_task_allowed_for_game(gid, clean_tid):
                    stripped = _strip_hidden_config_fields(cfg)
                    if not isinstance(stripped, dict):
                        continue
                    config_err = _validate_config_value(stripped)
                    if config_err:
                        return 400, {"ok": False, "message": f"任务 {clean_tid} 的配置不合法：{config_err}"}
                    task_configs[clean_tid] = stripped

        raw_regular_tasks = payload.get("regular_tasks")
        regular_tasks: list[str] | None = None
        if raw_regular_tasks is not None:
            regular_list_err = _validate_task_name_list(raw_regular_tasks, "regular_tasks")
            if regular_list_err:
                return 400, {"ok": False, "message": regular_list_err}
            cleaned_regular_tasks = [str(t).strip() for t in raw_regular_tasks if str(t).strip()]
            disallowed_regular = [t for t in cleaned_regular_tasks if not is_task_allowed_for_game(gid, t)]
            if disallowed_regular:
                return 400, {
                    "ok": False,
                    "message": f"包含不允许配置的非日常/周常任务：{', '.join(disallowed_regular)}",
                }
            regular_tasks = filter_allowed_tasks(gid, cleaned_regular_tasks)

        raw_regular_configs = payload.get("regular_task_configs")
        regular_task_configs: dict[str, dict[str, Any]] | None = None
        if raw_regular_configs is not None:
            if not isinstance(raw_regular_configs, dict):
                return 400, {"ok": False, "message": "regular_task_configs 必须为对象"}
            if len(raw_regular_configs) > _MAX_TASK_CONFIG_ENTRIES:
                return 400, {
                    "ok": False,
                    "message": f"regular_task_configs 条目过多（最多 {_MAX_TASK_CONFIG_ENTRIES} 个）",
                }
            regular_task_configs = {}
            for tid, cfg in raw_regular_configs.items():
                clean_tid = str(tid).strip()
                if clean_tid and isinstance(cfg, dict) and is_task_allowed_for_game(gid, clean_tid):
                    stripped = _strip_hidden_config_fields(cfg)
                    if not isinstance(stripped, dict):
                        continue
                    config_err = _validate_config_value(stripped)
                    if config_err:
                        return 400, {"ok": False, "message": f"常驻任务 {clean_tid} 的配置不合法：{config_err}"}
                    regular_task_configs[clean_tid] = stripped

        raw_extra = payload.get("extra_options")
        extra_options = dict(raw_extra) if isinstance(raw_extra, dict) else None
        if extra_options is not None:
            extra_err = _validate_config_value(extra_options)
            if extra_err:
                return 400, {"ok": False, "message": f"extra_options 不合法：{extra_err}"}

        if task_configs or regular_task_configs or extra_options:
            try:
                combined_bytes = len(
                    json.dumps(
                        {
                            "task_configs": task_configs or {},
                            "regular_task_configs": regular_task_configs or {},
                            "extra_options": extra_options or {},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                )
            except (TypeError, ValueError) as exc:
                logger.debug(f"[CloudGameUID] 估算账号配置体积失败: {exc}")
                return 400, {"ok": False, "message": "配置内容无法序列化，请检查后重试"}
            if combined_bytes > _MAX_TASK_CONFIG_BYTES:
                return 413, {
                    "ok": False,
                    "message": f"任务配置体积过大（单个账号最多 {_MAX_TASK_CONFIG_BYTES // 1024} KB）",
                }

        raw_auto_daily = payload.get("auto_daily")
        auto_daily: bool | None = None
        if raw_auto_daily is not None:
            if not isinstance(raw_auto_daily, bool):
                return 400, {"ok": False, "message": "auto_daily 必须为布尔值"}
            auto_daily = raw_auto_daily

        prev_acc = self.bindings.resolve_account(gid, sess.user_id, account_selector)
        prev_auto_daily = bool(prev_acc.auto_daily) if prev_acc is not None else False
        updated, code = self.bindings.update_task_profile(
            gid,
            sess.user_id,
            account_selector,
            tasks=tasks,
            task_configs=task_configs,
            regular_tasks=regular_tasks,
            regular_task_configs=regular_task_configs,
            extra_options=extra_options,
            auto_daily=auto_daily,
        )
        if code == "not_found" or updated is None:
            return 404, {"ok": False, "message": "未找到属于你的对应绑定账号"}
        if code == "session_invalid":
            return 400, {"ok": False, "message": "账号登录态已失效，请先重新登录后再开启自动每日"}
        if auto_daily is not None and self.auto_daily_sync is not None:
            try:
                origin_source: dict[str, Any] | None = None
                if sess.source_channel:
                    origin_source = {
                        "source": dict(sess.source_channel),
                        "just_enabled": bool(auto_daily and not prev_auto_daily),
                    }
                await self.auto_daily_sync(gid, sess.user_id, updated, auto_daily, origin_source)
            except Exception as exc:
                logger.warning(f"[CloudGameUID] 同步网页自动每日订阅失败: {exc}")

        return 200, {
            "ok": True,
            "message": "✅ 个人每日任务配置已保存！下次手动运行或定时自动每日将按你的配置执行。",
            "account": updated.to_dict(),
        }

    async def delete_account(
        self,
        token: str,
        payload: dict[str, Any],
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})
        gid = str(payload.get("game_id") or "").strip().lower()
        selector = str(payload.get("account_tag") or payload.get("alias") or "").strip()
        if not gid or not selector:
            return 400, {"ok": False, "message": "缺少 game_id 或 account_tag"}
        removed = self.bindings.unbind_account(gid, sess.user_id, selector)
        if removed is None:
            return 404, {"ok": False, "message": "未找到属于你的对应绑定账号"}
        if self.auto_daily_sync is not None:
            try:
                await self.auto_daily_sync(gid, sess.user_id, removed, False, None)
            except Exception as exc:
                logger.warning(f"[CloudGameUID] 删除账号时清理自动每日订阅失败: {exc}")
        return 200, {
            "ok": True,
            "message": f"已删除账号【{removed.alias}】",
            "account_tag": removed.account_tag,
        }

    async def reset_account_config(
        self,
        token: str,
        payload: dict[str, Any],
        *,
        cookie_val: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})

        gid = str(payload.get("game_id") or "").strip().lower()
        account_selector = str(payload.get("account_tag") or payload.get("alias") or "").strip()
        task_id = str(payload.get("task_id") or "").strip() or None
        profile = str(payload.get("profile") or "").strip().lower() or None
        if not gid or not account_selector:
            return 400, {"ok": False, "message": "缺少 game_id 或 account_tag"}

        updated = self.bindings.reset_task_profile(gid, sess.user_id, account_selector, task_id=task_id, profile=profile)
        if updated is None:
            return 404, {"ok": False, "message": "未找到属于你的对应绑定账号"}

        msg = (
            f"✅ 已将任务【{task_id}】恢复为服务端默认配置。"
            if task_id
            else "✅ 已将当前账号的所有每日任务配置恢复为默认。"
        )
        return 200, {"ok": True, "message": msg, "account": updated.to_dict()}


# ── FastAPI Route Registration ──

_USER_ROUTES_REGISTERED = False


def register_cgm_user_routes(
    *,
    login_controller: UnifiedLoginWebController,
    config_controller: UserTaskConfigWebController,
    app: Any | None = None,
) -> bool:
    """Mount user-facing one-time login and per-user task config routes under /api/cloudgameuid/u."""
    global _USER_ROUTES_REGISTERED
    if _USER_ROUTES_REGISTERED:
        return app is None
    target_app = app
    if target_app is None:
        try:
            from gsuid_core.webconsole.app_app import app as gscore_app

            target_app = gscore_app
        except Exception as exc:
            logger.debug(f"[CloudGameManager] 未检测到 gsuid_core.webconsole.app_app，跳过用户页路由挂载: {exc}")
            return False
        if target_app is None:
            return False

    prefix = CGM_USER_ROUTE_PREFIX

    def _login_cookie(request: Request) -> str | None:
        return request.cookies.get(LOGIN_CLAIM_COOKIE)

    def _config_cookie(request: Request) -> str | None:
        return request.cookies.get(CONFIG_CLAIM_COOKIE)

    async def _read_dict(request: Request) -> dict[str, Any]:
        body_reader = getattr(request, "body", None)
        if callable(body_reader):
            try:
                raw = await body_reader()
            except Exception as exc:
                logger.debug(f"[CloudGameUID] 读取请求体失败: {exc}")
                return {}
            if len(raw) > _MAX_REQUEST_BODY_BYTES:
                logger.warning(f"[CloudGameUID] 请求体过大({len(raw)} 字节)，已拒绝解析")
                return {_BODY_TOO_LARGE_KEY: True}
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                logger.debug(f"[CloudGameUID] 请求体不是合法 JSON: {exc}")
                return {}
            return data if isinstance(data, dict) else {}
        try:
            data = await request.json()
        except Exception as exc:
            logger.debug(f"[CloudGameUID] 请求体 JSON 解析失败: {exc}")
            return {}
        if not isinstance(data, dict):
            return {}
        try:
            estimated = len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError) as exc:
            logger.debug(f"[CloudGameUID] 估算请求体体积失败: {exc}")
            return {}
        if estimated > _MAX_REQUEST_BODY_BYTES:
            logger.warning(f"[CloudGameUID] 请求体过大({estimated} 字节)，已拒绝解析")
            return {_BODY_TOO_LARGE_KEY: True}
        return data

    def _store_write_failed(exc: OSError, action: str) -> JSONResponse:
        logger.error(f"[CloudGameUID] {action}失败：存储处于只读保护或写入异常: {exc!r}")
        return JSONResponse(
            {"ok": False, "message": _STORE_READONLY_MESSAGE},
            status_code=503,
            headers=_user_web_response_headers(),
        )

    # ── Unified Login Routes ──

    @target_app.get(f"{prefix}/login/{{auth_token}}")
    async def _cgm_login_page(auth_token: str, request: Request) -> HTMLResponse:
        status, html_text, _ = await asyncio.to_thread(
            login_controller.get_page, auth_token, _login_cookie(request)
        )
        return HTMLResponse(html_text, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/verify-pin")
    async def _cgm_login_verify_pin(auth_token: str, request: Request) -> JSONResponse:
        ip = _client_ip(request)
        retry_after = _PIN_IP_LIMITER.blocked_seconds(ip, login_controller.session_created_at(auth_token))
        if retry_after > 0:
            headers = _user_web_response_headers()
            headers["Retry-After"] = str(math.ceil(retry_after))
            return JSONResponse(
                {"ok": False, "message": "密码验证过于频繁，请稍后再试。"},
                status_code=429,
                headers=headers,
            )
        body = await _read_dict(request)
        try:
            status, data, new_claim = await asyncio.to_thread(
                login_controller.verify_pin,
                auth_token,
                str(body.get("pin") or ""),
                _login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "登录密码校验")
        if status == 200:
            _PIN_IP_LIMITER.record_success(ip)
        elif status in (401, 403) and not data.get("claim_conflict") and not data.get("expired"):
            _PIN_IP_LIMITER.record_failure(ip)
        resp = JSONResponse(data, status_code=status, headers=_user_web_response_headers())
        if new_claim:
            resp.set_cookie(
                LOGIN_CLAIM_COOKIE,
                new_claim,
                path=f"{prefix}/",
                httponly=True,
                samesite="lax",
                secure=_is_https_request(request),
            )
        return resp

    @target_app.get(f"{prefix}/api/login/{{auth_token}}/status")
    async def _cgm_login_status(auth_token: str, request: Request, manual: str = "") -> JSONResponse:
        is_manual = str(manual or "").lower() in {"1", "true", "yes"}
        try:
            status, data = await login_controller.get_status(
                auth_token,
                manual=is_manual,
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "查询登录状态")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/open")
    async def _cgm_login_open(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await login_controller.login_open(
                auth_token,
                force=bool(body.get("force", False)),
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "发起登录")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/phone")
    async def _cgm_login_phone(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await login_controller.login_phone(
                auth_token,
                str(body.get("phone") or ""),
                agree=bool(body.get("agree", True)),
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "提交手机号")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/password")
    async def _cgm_login_password(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await login_controller.login_password(
                auth_token,
                str(body.get("password") or ""),
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "提交密码")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/code/send")
    async def _cgm_login_code_send(auth_token: str, request: Request) -> JSONResponse:
        try:
            status, data = await login_controller.login_code_send(auth_token, cookie_val=_login_cookie(request))
        except OSError as exc:
            return _store_write_failed(exc, "发送验证码")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/code/input")
    async def _cgm_login_code_input(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await login_controller.login_code_input(
                auth_token,
                str(body.get("code") or ""),
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "提交验证码")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/submit")
    async def _cgm_login_submit(auth_token: str, request: Request) -> JSONResponse:
        try:
            status, data = await login_controller.login_submit(auth_token, cookie_val=_login_cookie(request))
        except OSError as exc:
            return _store_write_failed(exc, "提交登录")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/text")
    async def _cgm_login_text(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await login_controller.login_text(
                auth_token,
                str(body.get("text") or ""),
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "提交登录文本")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/qrcode/start")
    async def _cgm_login_qr_start(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await login_controller.login_qrcode_start(
                auth_token,
                refresh=bool(body.get("refresh", False)),
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "启动二维码登录")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.get(f"{prefix}/api/login/{{auth_token}}/qrcode/image")
    async def _cgm_login_qr_image(auth_token: str, request: Request) -> Response:
        status, data, media = await login_controller.login_qrcode_image(auth_token, cookie_val=_login_cookie(request))
        return Response(content=data, status_code=status, media_type=media, headers=_user_web_response_headers())

    @target_app.get(f"{prefix}/api/login/{{auth_token}}/captcha")
    async def _cgm_login_captcha(auth_token: str, request: Request) -> JSONResponse:
        try:
            status, data = await login_controller.login_captcha(auth_token, cookie_val=_login_cookie(request))
        except OSError as exc:
            return _store_write_failed(exc, "获取人机验证")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.get(f"{prefix}/api/login/{{auth_token}}/captcha/image")
    async def _cgm_login_captcha_image(auth_token: str, request: Request) -> Response:
        status, data, media = await login_controller.login_captcha_image(auth_token, cookie_val=_login_cookie(request))
        return Response(content=data, status_code=status, media_type=media, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/captcha/interact")
    async def _cgm_login_captcha_interact(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        wait_after, valid_wait = _clamp_wait_after(body.get("wait_after", 1.5))
        if not valid_wait:
            return JSONResponse({"ok": False, "message": "wait_after 参数无效"}, status_code=400, headers=_user_web_response_headers())
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        try:
            status, data = await login_controller.login_captcha_interact(
                auth_token,
                str(body.get("action") or ""),
                params,
                wait_after=wait_after,
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "提交人机验证")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    def _safe_area_code_id(raw: Any) -> int:
        try:
            val = int(raw)
            return val if val >= 1 else 1
        except (TypeError, ValueError):
            return 1

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/wanmei/prepare")
    async def _cgm_login_wanmei_prepare(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_wanmei_prepare(
            auth_token,
            session_id=str(body.get("session_id") or ""),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/wanmei/sms/send")
    async def _cgm_login_wanmei_sms_send(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_wanmei_sms_send(
            auth_token,
            session_id=str(body.get("session_id") or ""),
            phone=str(body.get("phone") or ""),
            cap_ticket=str(body.get("cap_ticket") or body.get("capTicket") or ""),
            sec_code=str(body.get("sec_code") or body.get("secCode") or ""),
            area_code_id=_safe_area_code_id(body.get("area_code_id") or body.get("areaCodeId")),
            app_id=str(body.get("app_id") or body.get("appId") or ""),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/wanmei/submit")
    async def _cgm_login_wanmei_submit(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await login_controller.login_wanmei_submit(
                auth_token,
                session_id=str(body.get("session_id") or ""),
                phone=str(body.get("phone") or ""),
                sms_code=str(body.get("sms_code") or body.get("smsCode") or body.get("code") or ""),
                cap_ticket=str(body.get("cap_ticket") or body.get("capTicket") or ""),
                sec_code=str(body.get("sec_code") or body.get("secCode") or ""),
                area_code_id=_safe_area_code_id(body.get("area_code_id") or body.get("areaCodeId")),
                app_id=str(body.get("app_id") or body.get("appId") or ""),
                cookie_val=_login_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "提交完美登录")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    # ── Per-User Task Config Routes ──

    @target_app.get(f"{prefix}/config/{{config_token}}")
    async def _cgm_user_config_page(config_token: str, request: Request) -> HTMLResponse:
        status, html_text, _ = await asyncio.to_thread(
            config_controller.get_page, config_token, _config_cookie(request)
        )
        return HTMLResponse(html_text, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/config/{{config_token}}/verify-pin")
    async def _cgm_user_config_verify_pin(config_token: str, request: Request) -> JSONResponse:
        ip = _client_ip(request)
        retry_after = _PIN_IP_LIMITER.blocked_seconds(ip, config_controller.session_created_at(config_token))
        if retry_after > 0:
            headers = _user_web_response_headers()
            headers["Retry-After"] = str(math.ceil(retry_after))
            return JSONResponse(
                {"ok": False, "message": "密码验证过于频繁，请稍后再试。"},
                status_code=429,
                headers=headers,
            )
        body = await _read_dict(request)
        try:
            status, data, new_claim = await asyncio.to_thread(
                config_controller.verify_pin,
                config_token,
                str(body.get("pin") or ""),
                _config_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "配置密码校验")
        if status == 200:
            _PIN_IP_LIMITER.record_success(ip)
        elif status in (401, 403) and not data.get("claim_conflict") and not data.get("expired"):
            _PIN_IP_LIMITER.record_failure(ip)
        resp = JSONResponse(data, status_code=status, headers=_user_web_response_headers())
        if new_claim:
            resp.set_cookie(
                CONFIG_CLAIM_COOKIE,
                new_claim,
                path=f"{prefix}/",
                httponly=True,
                samesite="lax",
                secure=_is_https_request(request),
            )
        return resp

    @target_app.get(f"{prefix}/api/config/{{config_token}}/state")
    async def _cgm_user_config_state(config_token: str, request: Request) -> JSONResponse:
        status, data = await config_controller.get_state(config_token, cookie_val=_config_cookie(request))
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.get(f"{prefix}/api/config/{{config_token}}/game/{{game_id}}/schema")
    async def _cgm_user_config_schema(
        config_token: str,
        game_id: str,
        request: Request,
        refresh: str = "",
    ) -> JSONResponse:
        wants_refresh = str(refresh or "").lower() in {"1", "true", "yes"}
        status, data = await config_controller.get_game_schema(
            config_token,
            game_id,
            refresh=wants_refresh,
            cookie_val=_config_cookie(request),
        )
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.put(f"{prefix}/api/config/{{config_token}}/account")
    async def _cgm_user_config_save(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await config_controller.save_account_config(
                config_token,
                body,
                cookie_val=_config_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "保存账号配置")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/config/{{config_token}}/account/reset")
    async def _cgm_user_config_reset(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await config_controller.reset_account_config(
                config_token,
                body,
                cookie_val=_config_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "重置账号配置")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/config/{{config_token}}/account/delete")
    async def _cgm_user_config_delete(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        try:
            status, data = await config_controller.delete_account(
                config_token,
                body,
                cookie_val=_config_cookie(request),
            )
        except OSError as exc:
            return _store_write_failed(exc, "删除账号")
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/config/{{config_token}}/login/start")
    async def _cgm_user_config_login_start(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        raw_force = body.get("wants_new_account", body.get("force_relogin", False))
        if isinstance(raw_force, bool):
            force_relogin = raw_force
        else:
            force_relogin = str(raw_force or "").strip().lower() in {"1", "true", "yes", "on"}
        status, data, new_login_claim = await config_controller.start_inline_login(
            config_token,
            str(body.get("game_id") or ""),
            str(body.get("alias") or ""),
            force_relogin=force_relogin,
            cookie_val=_config_cookie(request),
        )
        resp = JSONResponse(data, status_code=status, headers=_user_web_response_headers())
        if new_login_claim:
            resp.set_cookie(
                LOGIN_CLAIM_COOKIE,
                new_login_claim,
                path=f"{prefix}/",
                httponly=True,
                samesite="lax",
                secure=_is_https_request(request),
            )
        return resp

    @target_app.get(f"{prefix}/api/config/{{config_token}}/login/poll")
    async def _cgm_user_config_login_poll(config_token: str, request: Request, request_id: str = "") -> JSONResponse:
        status, data, new_login_claim = config_controller.poll_inline_login(
            config_token,
            request_id,
            cookie_val=_config_cookie(request),
        )
        resp = JSONResponse(data, status_code=status, headers=_user_web_response_headers())
        if new_login_claim:
            resp.set_cookie(
                LOGIN_CLAIM_COOKIE,
                new_login_claim,
                path=f"{prefix}/",
                httponly=True,
                samesite="lax",
                secure=_is_https_request(request),
            )
        return resp

    @target_app.get(f"{prefix}/api/config/{{config_token}}/login/account")
    async def _cgm_user_config_login_account(
        config_token: str,
        request: Request,
        game_id: str = "",
        account_tag: str = "",
    ) -> JSONResponse:
        status, data = config_controller.check_login_account(
            config_token,
            game_id,
            account_tag,
            cookie_val=_config_cookie(request),
        )
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    @target_app.post(f"{prefix}/api/config/{{config_token}}/login/cancel")
    async def _cgm_user_config_login_cancel(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await config_controller.cancel_inline_login(
            config_token,
            str(body.get("request_id") or ""),
            str(body.get("login_token") or ""),
            cookie_val=_config_cookie(request),
        )
        return JSONResponse(data, status_code=status, headers=_user_web_response_headers())

    _USER_ROUTES_REGISTERED = True
    return True
