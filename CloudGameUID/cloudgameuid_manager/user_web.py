from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
import hmac
import html
import json
import math
from pathlib import Path
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any

from gsuid_core.logger import logger

from .bindings import CGMBindingStore, CGMBoundAccount
from .client import CGMClientError, CGMMaintenanceError, CloudGameManagerClient
from .pins import CGMUserPinStore, is_valid_pin_format
from .schedules import (
    DEFAULT_GAME_METADATA,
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
    source_is_group: bool = False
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

    def create(
        self,
        *,
        user_id: str,
        initial_game_id: str = "",
        ttl_seconds: float = 600.0,
        source_is_group: bool = False,
    ) -> UserTaskConfigSession:
        now = time.time()
        uid = str(user_id)
        token = secrets.token_urlsafe(24)
        session = UserTaskConfigSession(
            token=token,
            user_id=uid,
            initial_game_id=initial_game_id.strip().lower(),
            source_is_group=bool(source_is_group),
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
    bootstrap = {
        "token": session.token,
        "initial_game_id": session.initial_game_id,
        "masked_qq": masked_qq,
        "source_is_group": session.source_is_group,
        "pin_verified": session.pin_verified,
        "pin_is_set": bool(pin_is_set),
        "claim_conflict": claim_conflict,
        "expires_at_ms": int(session.expires_at * 1000),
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
    ]
    lines.append(
        f"🔑 安全保护：首次打开请设置 4 位数字密码，后续凭该密码解锁并锁定当前浏览器会话；"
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
            qr_path = base_dir / f"cgm_login_{safe_uid}_{secrets.token_hex(6)}.gif"
            if not qr_path.resolve().is_relative_to(base_dir.resolve()):
                raise ValueError("Invalid QR temp path")
            try:
                qr_b64 = await get_qrcode_base64(login_url, qr_path, bot_id or "onebot")
                qr_seg = MessageSegment.image(qr_b64)
            finally:
                if qr_path.exists():
                    qr_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(f"[CloudGameManager] 生成登录二维码失败，回退纯链接: {exc}")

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
) -> Any:
    ttl_min = max(1, round(ttl_seconds / 60.0))
    lines = [
        f"⚙️ [{game_label}] 个人每日任务配置网页（专属 QQ {mask_user_id(user_id)}）",
        f"打开链接自定义你的每日任务与任务详细选项：{config_url}",
        f"⏰ 链接 {ttl_min} 分钟内有效，仅可修改你本人的账号任务配置（不含任何账号凭证）。",
    ]
    lines.append(
        "🔑 安全保护：首次打开请设置 4 位数字密码，后续凭该密码解锁并锁定当前浏览器会话；"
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
            raise ValueError("安全密码必须为 4 位纯数字（例如 1234）")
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
        max_verify_failures: int = 5,
        max_pin_failures: int = 5,
    ) -> None:
        self.store = store or CGM_LOGIN_STORE
        self.pin_store = pin_store if pin_store is not None else _InMemoryPinStore()
        self.bindings = bindings
        self._sms_cooldown_seconds = max(0.0, float(sms_cooldown_seconds))
        self._max_sms_sends = max(1, int(max_sms_sends))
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
        with self.store._lock:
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
        with self.store._lock:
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
                    "message": "请先输入 4 位数字安全密码解锁本次登录。",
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
            return 400, {"ok": False, "message": "请输入 4 位纯数字密码（例如 1234）"}, None

        new_claim: str | None = None
        pin_created = False
        with self.store._lock:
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
            if not self.pin_store.has_pin(session.user_id):
                self.pin_store.set_pin(session.user_id, candidate)
                pin_created = True
                matched = True
            else:
                matched = self.pin_store.verify_pin(session.user_id, candidate)

            if matched:
                session.pin_verified = True
                if not session.claim_id:
                    new_claim = secrets.token_urlsafe(18)
                    session.claim_id = new_claim
            else:
                session.pin_fail_count += 1
                exceeded = session.pin_fail_count >= self._max_pin_failures

        if matched:
            msg = (
                "4 位安全密码已设置并锁定当前浏览器，请继续完成云游戏登录。"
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
                "message": "4 位密码不正确，请重试（忘记密码可在 QQ 发送「cg重置密码」无需验证重置）。",
            },
            None,
        )

    def _check_sms_rate_limit(self, session: UnifiedLoginSession) -> tuple[int, dict[str, Any]] | None:
        now = time.monotonic()
        with self.store._lock:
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
        with self.store._lock:
            session.sms_send_count = max(0, session.sms_send_count - 1)
            session.last_sms_sent_at = prev_sent_at

    def _record_verify_failure(
        self,
        auth_token: str,
        session: UnifiedLoginSession,
    ) -> tuple[int, dict[str, Any]] | None:
        with self.store._lock:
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
        return out

    @staticmethod
    def _extract_step_data(resp: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        ok = bool(resp.get("success", True))
        msg = str(resp.get("message") or "")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        return ok, msg, data

    def _format_step_response(
        self,
        auth_token: str,
        session: UnifiedLoginSession,
        resp: dict[str, Any],
        *,
        allow_complete: bool = True,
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
        if "qrcode_available" in data:
            out["qrcode_available"] = bool(data.get("qrcode_available"))
        if cloud_quota is not None:
            out["cloud_quota"] = cloud_quota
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
            }
        except CGMClientError as exc:
            return 502, {"ok": False, "done": False, "logged_in": False, "message": exc.message}

        _ok, _msg, data = self._extract_step_data(resp)
        cloud_quota = self._extract_and_record_cloud_quota(session, data)
        has_logged_in = "logged_in" in data
        logged_in = bool(data.get("logged_in", False))
        if has_logged_in and not logged_in:
            session.saw_not_logged_in = True
        if logged_in and (session.saw_not_logged_in or manual):
            return 200, self._complete_or_hold_login(auth_token, session, cloud_quota=cloud_quota)
        if logged_in:
            need_confirm_out: dict[str, Any] = {
                "ok": True,
                "done": False,
                "logged_in": False,
                "stage": "need_confirm",
                "state": str(data.get("state") or "logged_in"),
                "message": "检测到历史登录态：若需换号请点「重新拉起登录弹窗」，若确认是本人账号请点「手动校验登录态」。",
            }
            if cloud_quota is not None:
                need_confirm_out["cloud_quota"] = cloud_quota
            return 200, need_confirm_out
        return self._format_step_response(auth_token, session, resp, allow_complete=False)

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
        limited = self._check_sms_rate_limit(session)
        if limited is not None:
            return limited
        try:
            resp = await session.client.login_code_send(session.game_id)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        return self._format_step_response(auth_token, session, resp, allow_complete=False)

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
        try:
            resp = await session.client.login_submit(session.game_id, account_tag=session.account_tag)
        except CGMClientError as exc:
            return 502, {"ok": False, "logged_in": False, "message": exc.message}
        status, body = self._format_step_response(auth_token, session, resp, allow_complete=True)
        if body.get("logged_in"):
            return status, body
        locked = self._record_verify_failure(auth_token, session)
        if locked is not None:
            return locked
        return status, body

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
        with self.store._lock:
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
        label = str(item.get("name_zh") or item.get("display_name") or item.get("name") or tid).strip()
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
                f_copy = sanitize_task_config_field_schema(gid, f)
                if fkey in locked_fields:
                    f_copy["locked"] = True
                    f_copy["value"] = locked_fields[fkey]
                fields_out.append(f_copy)
            raw_cfg_map = detail.get("config") if isinstance(detail.get("config"), dict) else {}
            cleaned_cfg_map = {
                str(k): sanitize_task_config_value(gid, str(k), v)
                for k, v in raw_cfg_map.items()
                if not is_task_config_field_hidden(str(k))
            }
            normalized_configs[tid] = {
                "mode": "fields",
                "task_id": tid,
                "name": str(detail.get("name") or tid),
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
                "name": str(detail.get("name") or tid),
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
        elif isinstance(val, list):
            kind = "list"
        elif isinstance(val, dict):
            kind = "json"
        else:
            kind = "text"
        field_item: dict[str, Any] = {
            "key": k,
            "label": k,
            "kind": kind,
            "value": locked[k] if k in locked else val,
            "default": val,
            "visible": True,
            "locked": k in locked,
        }
        if gid:
            field_item = sanitize_task_config_field_schema(gid, field_item)
        fields.append(field_item)
    return fields


def _filter_cached_schema(game_id: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Ensure even previously cached schemas strictly respect the per-game personal task whitelist."""
    gid = game_id.strip().lower()
    out = dict(schema)
    raw_tasks = out.get("tasks")
    if isinstance(raw_tasks, list):
        out["tasks"] = [
            t for t in raw_tasks if isinstance(t, dict) and is_task_allowed_for_game(gid, str(t.get("id") or ""))
        ]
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
                        sanitize_task_config_field_schema(gid, f)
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
        max_pin_failures: int = 5,
    ) -> None:
        self.store = store
        self.bindings = bindings
        self.schedules = schedules
        self.schema_cache = schema_cache
        self.client_factory = client_factory
        self.pin_store = pin_store if pin_store is not None else _InMemoryPinStore()
        self.auto_daily_sync = auto_daily_sync
        self._max_pin_failures = max(1, int(max_pin_failures))

    def _check_claim_cookie(
        self,
        session: UserTaskConfigSession,
        cookie_val: str | None,
        *,
        require_claimed: bool = False,
    ) -> bool:
        incoming = str(cookie_val or "").strip()
        with self.store._lock:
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
        with self.store._lock:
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
                    "message": "请先输入 4 位数字安全密码解锁个人配置。",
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
            return 400, {"ok": False, "message": "请输入 4 位纯数字密码（例如 1234）"}, None

        new_claim: str | None = None
        pin_created = False
        with self.store._lock:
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
            if not self.pin_store.has_pin(sess.user_id):
                self.pin_store.set_pin(sess.user_id, candidate)
                pin_created = True
                matched = True
            else:
                matched = self.pin_store.verify_pin(sess.user_id, candidate)

            if matched:
                sess.pin_verified = True
                if not sess.claim_id:
                    new_claim = secrets.token_urlsafe(18)
                    sess.claim_id = new_claim
            else:
                sess.pin_fail_count += 1
                exceeded = sess.pin_fail_count >= self._max_pin_failures

        if matched:
            msg = (
                "4 位安全密码已设置并锁定当前浏览器，正在加载你的任务配置..."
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
                "message": "4 位密码不正确，请重试（忘记密码可在 QQ 发送「cg重置密码」无需验证重置）。",
            },
            None,
        )

    async def get_state(self, token: str, *, cookie_val: str | None = None) -> tuple[int, dict[str, Any]]:
        sess, err = self._require_ready_session(token, cookie_val, require_pin_verified=True)
        if err is not None or sess is None:
            return err or (404, {"ok": False, "expired": True, "message": "配置链接已失效，请返回 QQ 重新获取"})

        user_games = self.bindings.list_user_games(sess.user_id)
        schedules_map = {s.game_id: s for s in self.schedules.list_all()}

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
                    "accounts": sanitized_accounts,
                }
            )

        selected_game = sess.initial_game_id
        if not selected_game or selected_game not in user_games:
            selected_game = games_out[0]["game_id"] if games_out else ""

        return 200, {
            "ok": True,
            "masked_qq": mask_user_id(sess.user_id),
            "selected_game_id": selected_game,
            "games": games_out,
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
            for tid in task_ids:
                try:
                    details[tid] = await client.get_task_config(gid, tid, auto_wake=False)
                except CGMClientError:
                    continue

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

        gid = str(payload.get("game_id") or "").strip().lower()
        account_selector = str(payload.get("account_tag") or payload.get("alias") or "").strip()
        if not gid or not account_selector:
            return 400, {"ok": False, "message": "缺少 game_id 或 account_tag"}

        raw_tasks = payload.get("tasks")
        tasks: list[str] | None = None
        if raw_tasks is not None:
            if not isinstance(raw_tasks, list):
                return 400, {"ok": False, "message": "tasks 必须为字符串数组"}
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
            task_configs = {}
            for tid, cfg in raw_task_configs.items():
                clean_tid = str(tid).strip()
                if clean_tid and isinstance(cfg, dict) and is_task_allowed_for_game(gid, clean_tid):
                    task_configs[clean_tid] = dict(cfg)

        raw_extra = payload.get("extra_options")
        extra_options = dict(raw_extra) if isinstance(raw_extra, dict) else None

        # Per-user web config does NOT mutate auto_daily or gs_subscribe; users configure daily
        # auto-execution exclusively via CloudGameUID chat commands (e.g. `<游戏触发词>开启自动每日`).
        updated, code = self.bindings.update_task_profile(
            gid,
            sess.user_id,
            account_selector,
            tasks=tasks,
            task_configs=task_configs,
            extra_options=extra_options,
            auto_daily=None,
        )
        if code == "not_found" or updated is None:
            return 404, {"ok": False, "message": "未找到属于你的对应绑定账号"}

        return 200, {
            "ok": True,
            "message": "✅ 个人每日任务配置已保存！下次手动运行或定时自动每日将按你的配置执行。",
            "account": updated.to_dict(),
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
        if not gid or not account_selector:
            return 400, {"ok": False, "message": "缺少 game_id 或 account_tag"}

        updated = self.bindings.reset_task_profile(gid, sess.user_id, account_selector, task_id=task_id)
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
    if _USER_ROUTES_REGISTERED and app is None:
        return True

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
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    # ── Unified Login Routes ──

    @target_app.get(f"{prefix}/login/{{auth_token}}")
    async def _cgm_login_page(auth_token: str, request: Request) -> HTMLResponse:
        status, html_text, _ = login_controller.get_page(auth_token, _login_cookie(request))
        return HTMLResponse(html_text, status_code=status, headers={"Cache-Control": "no-store"})

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/verify-pin")
    async def _cgm_login_verify_pin(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data, new_claim = login_controller.verify_pin(
            auth_token,
            str(body.get("pin") or ""),
            _login_cookie(request),
        )
        resp = JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})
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
        status, data = await login_controller.get_status(
            auth_token,
            manual=is_manual,
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/open")
    async def _cgm_login_open(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_open(
            auth_token,
            force=bool(body.get("force", False)),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/phone")
    async def _cgm_login_phone(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_phone(
            auth_token,
            str(body.get("phone") or ""),
            agree=bool(body.get("agree", True)),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/password")
    async def _cgm_login_password(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_password(
            auth_token,
            str(body.get("password") or ""),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/code/send")
    async def _cgm_login_code_send(auth_token: str, request: Request) -> JSONResponse:
        status, data = await login_controller.login_code_send(auth_token, cookie_val=_login_cookie(request))
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/code/input")
    async def _cgm_login_code_input(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_code_input(
            auth_token,
            str(body.get("code") or ""),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/submit")
    async def _cgm_login_submit(auth_token: str, request: Request) -> JSONResponse:
        status, data = await login_controller.login_submit(auth_token, cookie_val=_login_cookie(request))
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/text")
    async def _cgm_login_text(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_text(
            auth_token,
            str(body.get("text") or ""),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/qrcode/start")
    async def _cgm_login_qr_start(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await login_controller.login_qrcode_start(
            auth_token,
            refresh=bool(body.get("refresh", False)),
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.get(f"{prefix}/api/login/{{auth_token}}/qrcode/image")
    async def _cgm_login_qr_image(auth_token: str, request: Request) -> Response:
        status, data, media = await login_controller.login_qrcode_image(auth_token, cookie_val=_login_cookie(request))
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    @target_app.get(f"{prefix}/api/login/{{auth_token}}/captcha")
    async def _cgm_login_captcha(auth_token: str, request: Request) -> JSONResponse:
        status, data = await login_controller.login_captcha(auth_token, cookie_val=_login_cookie(request))
        return JSONResponse(data, status_code=status)

    @target_app.get(f"{prefix}/api/login/{{auth_token}}/captcha/image")
    async def _cgm_login_captcha_image(auth_token: str, request: Request) -> Response:
        status, data, media = await login_controller.login_captcha_image(auth_token, cookie_val=_login_cookie(request))
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/captcha/interact")
    async def _cgm_login_captcha_interact(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        wait_after, valid_wait = _clamp_wait_after(body.get("wait_after", 1.5))
        if not valid_wait:
            return JSONResponse({"ok": False, "message": "wait_after 参数无效"}, status_code=400)
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        status, data = await login_controller.login_captcha_interact(
            auth_token,
            str(body.get("action") or ""),
            params,
            wait_after=wait_after,
            cookie_val=_login_cookie(request),
        )
        return JSONResponse(data, status_code=status)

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
        return JSONResponse(data, status_code=status)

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
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/login/{{auth_token}}/wanmei/submit")
    async def _cgm_login_wanmei_submit(auth_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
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
        return JSONResponse(data, status_code=status)

    # ── Per-User Task Config Routes ──

    @target_app.get(f"{prefix}/config/{{config_token}}")
    async def _cgm_user_config_page(config_token: str, request: Request) -> HTMLResponse:
        status, html_text, _ = config_controller.get_page(config_token, _config_cookie(request))
        return HTMLResponse(html_text, status_code=status, headers={"Cache-Control": "no-store"})

    @target_app.post(f"{prefix}/api/config/{{config_token}}/verify-pin")
    async def _cgm_user_config_verify_pin(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data, new_claim = config_controller.verify_pin(
            config_token,
            str(body.get("pin") or ""),
            _config_cookie(request),
        )
        resp = JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})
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
        return JSONResponse(data, status_code=status)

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
        return JSONResponse(data, status_code=status)

    @target_app.put(f"{prefix}/api/config/{{config_token}}/account")
    async def _cgm_user_config_save(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await config_controller.save_account_config(
            config_token,
            body,
            cookie_val=_config_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    @target_app.post(f"{prefix}/api/config/{{config_token}}/account/reset")
    async def _cgm_user_config_reset(config_token: str, request: Request) -> JSONResponse:
        body = await _read_dict(request)
        status, data = await config_controller.reset_account_config(
            config_token,
            body,
            cookie_val=_config_cookie(request),
        )
        return JSONResponse(data, status_code=status)

    if app is None:
        _USER_ROUTES_REGISTERED = True
    return True
