from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import html
import json
import math
from pathlib import Path
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any

from gsuid_core.logger import logger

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

        class HTMLResponse(Response):
            pass

        class JSONResponse(Response):
            pass

from .client import OKWWClient, OKWWClientError, OKWWLoginStatus, OKWWMaintenanceError
from ..utils.sender import sanitize_token

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "okww_login.html"

OKWW_WEB_ROUTE_PREFIX = "/api/cloudgameuid/okww"

# Generic browser remote control is disabled on the user-facing login page;
# captcha solving exclusively uses the dedicated /login/captcha/interact endpoint.
ALLOWED_LOGIN_OPERATORS: frozenset[str] = frozenset()

_MIN_WAIT_AFTER = 0.0
_MAX_WAIT_AFTER = 10.0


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
    return _TEMPLATE_PATH.read_text(encoding="utf-8")


@dataclass(slots=True)
class OKWWLoginSession:
    token: str
    user_id: str
    alias: str
    account_tag: str
    client: OKWWClient
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    done: bool = False
    saw_not_logged_in: bool = True
    maintenance_detail: str = ""
    sms_send_count: int = 0
    last_sms_sent_at: float = 0.0
    verify_fail_count: int = 0

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


class OKWWLoginSessionStore:
    """Thread-safe bounded in-memory store for short-lived one-time OK-WW web login tokens."""

    def __init__(self, *, maxsize: int = 64) -> None:
        self._lock = threading.RLock()
        self._maxsize = max(1, int(maxsize))
        self._sessions: dict[str, OKWWLoginSession] = {}

    def create(
        self,
        *,
        user_id: str,
        alias: str,
        account_tag: str,
        client: OKWWClient,
        ttl_seconds: float = 300.0,
        initial_logged_in: bool = False,
    ) -> OKWWLoginSession:
        now = time.time()
        uid = str(user_id)
        token = secrets.token_urlsafe(24)
        session = OKWWLoginSession(
            token=token,
            user_id=uid,
            alias=alias,
            account_tag=account_tag,
            client=client,
            created_at=now,
            expires_at=now + max(30.0, min(1800.0, float(ttl_seconds))),
            saw_not_logged_in=not initial_logged_in,
        )
        with self._lock:
            self._cleanup_locked(now)
            # Evict any previous pending session belonging to the same user
            stale_user_tokens = [
                tok for tok, sess in self._sessions.items() if sess.user_id == uid
            ]
            for tok in stale_user_tokens:
                self._sessions.pop(tok, None)
            # Enforce bounded capacity by evicting oldest entries first
            while len(self._sessions) >= self._maxsize:
                oldest_tok = min(
                    self._sessions,
                    key=lambda tok: self._sessions[tok].created_at,
                )
                self._sessions.pop(oldest_tok, None)
            self._sessions[token] = session
        return session

    def get(self, token: str) -> OKWWLoginSession | None:
        now = time.time()
        with self._lock:
            self._cleanup_locked(now)
            session = self._sessions.get(token)
            if session is None or session.done or session.is_expired:
                self._sessions.pop(token, None)
                return None
            return session

    def mark_done(self, token: str) -> OKWWLoginSession | None:
        """Mark session completed and immediately revoke token from active lookup."""
        with self._lock:
            session = self._sessions.pop(token, None)
            if session is not None:
                session.done = True
            return session

    def revoke(self, token: str) -> OKWWLoginSession | None:
        with self._lock:
            return self._sessions.pop(token, None)

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()

    def _cleanup_locked(self, now: float) -> None:
        expired = [
            tok
            for tok, sess in self._sessions.items()
            if sess.done or now >= sess.expires_at
        ]
        for tok in expired:
            self._sessions.pop(tok, None)


OKWW_LOGIN_STORE = OKWWLoginSessionStore()


def render_login_html(session: OKWWLoginSession) -> str:
    template = _load_login_template()
    token_json = json.dumps(session.token).replace("<", "\\u003c")
    return (
        template.replace("__AUTH_TOKEN_JSON__", token_json)
        .replace("__ALIAS__", html.escape(session.alias))
        .replace("__USER_ID__", html.escape(session.user_id))
        .replace("__EXPIRES_AT_MS__", str(int(session.expires_at * 1000)))
    )


def render_expired_html() -> str:
    return (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='UTF-8'/>"
        "<meta name='viewport' content='width=device-width,initial-scale=1.0'/>"
        "<title>登录链接已失效</title>"
        "<style>body{background:#0f141d;color:#e6edf7;font-family:sans-serif;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px;}"
        ".box{background:#171f2d;border:1px solid #2c3952;border-radius:12px;padding:24px;max-width:420px;text-align:center;}"
        "h2{margin:0 0 10px;color:#f05a65;}p{color:#93a4bf;line-height:1.6;margin:0;}</style>"
        "</head><body><div class='box'><h2>⚠️ 登录链接已失效</h2>"
        "<p>本次一次性云·鸣潮登录链接已过期、已完成或被取消。<br/>请返回 QQ 私聊重新发送登录指令获取新链接。</p>"
        "</div></body></html>"
    )


def resolve_login_base_url(configured_url: str = "") -> str:
    """Resolve explicit HTTPS reverse-proxy base URL; refuse implicit plaintext HOST:PORT fallback."""
    url = configured_url.strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def _resolve_qr_temp_dir(temp_dir: Path | None) -> Path:
    if temp_dir is not None:
        base_dir = Path(temp_dir)
    else:
        from ..utils.resource.RESOURCE_PATH import TEMP_PATH

        base_dir = TEMP_PATH
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir


async def build_login_link_payload(
    *,
    user_id: str,
    alias: str,
    login_url: str,
    ttl_seconds: float,
    forward: bool = True,
    use_qr: bool = False,
    is_group: bool = False,
    bot_id: str = "",
    temp_dir: Path | None = None,
) -> Any:
    """Build private-chat one-time web login payload (no third-party redirect wrapping)."""
    ttl_min = max(1, round(ttl_seconds / 60.0))
    private_onebot = (not is_group) and (bot_id == "onebot")
    disclaimer = (
        "⚠️ 风险提示：云游戏自动化可能违反游戏服务条款；登录态保存于 Bot 部署者自建服务端而非官方服务器，请仅在信任的私人 Bot 使用。"
    )

    if use_qr and MessageSegment is not None:
        try:
            from gsuid_core.utils.cookie_manager.qrlogin import get_qrcode_base64

            base_dir = _resolve_qr_temp_dir(temp_dir)
            safe_uid = sanitize_token(str(user_id), "user", max_len=32)
            qr_path = base_dir / f"okww_login_{safe_uid}_{secrets.token_hex(6)}.gif"
            resolved_base = base_dir.resolve()
            resolved_qr = qr_path.resolve()
            if not resolved_qr.is_relative_to(resolved_base):
                raise ValueError("Invalid QR temp path")
            try:
                qr_b64 = await get_qrcode_base64(login_url, qr_path, bot_id or "onebot")
                items: list[Any] = [
                    f"[OK-WW] 您的QQ为【{user_id}】，正在登录云·鸣潮账号【{alias}】",
                    "请扫描下方二维码打开一次性登录页面，输入手机号与短信验证码完成登录：",
                    MessageSegment.image(qr_b64),
                    f"⏰ 链接 {ttl_min} 分钟内有效，仅限本人私聊使用请勿转发；登录成功后链接立即失效。",
                    disclaimer,
                ]
                if forward and not private_onebot:
                    return MessageSegment.node(items)
                return items
            finally:
                if qr_path.exists():
                    qr_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(f"[OK-WW] 生成登录链接二维码失败，回退文字链接: {exc}")

    nodes = [
        f"[OK-WW] 您的QQ为【{user_id}】，正在登录云·鸣潮账号【{alias}】",
        "请复制或点击下方一次性安全链接在浏览器中打开，输入手机号与短信验证码完成云·鸣潮登录：",
        f" {login_url}",
        f"⏰ 本链接 {ttl_min} 分钟内有效，仅限本人使用请勿转发；登录成功后链接立即失效。",
        disclaimer,
    ]
    if forward and not private_onebot and MessageSegment is not None:
        return MessageSegment.node(nodes)
    return "\n".join(nodes)


class OKWWLoginWebController:
    """Framework-agnostic handler layer backing FastAPI/Starlette routes for easy unit testing."""

    def __init__(
        self,
        store: OKWWLoginSessionStore | None = None,
        *,
        sms_cooldown_seconds: float = 60.0,
        max_sms_sends: int = 3,
        max_verify_failures: int = 5,
    ) -> None:
        self.store = store or OKWW_LOGIN_STORE
        self._sms_cooldown_seconds = max(0.0, float(sms_cooldown_seconds))
        self._max_sms_sends = max(1, int(max_sms_sends))
        self._max_verify_failures = max(1, int(max_verify_failures))

    def _check_sms_rate_limit(self, session: OKWWLoginSession) -> tuple[int, dict[str, Any]] | None:
        now = time.monotonic()
        with self.store._lock:
            if session.sms_send_count >= self._max_sms_sends:
                return 429, {
                    "ok": False,
                    "done": False,
                    "logged_in": False,
                    "message": "本次登录会话发送验证码次数已达上限，请返回 QQ 重新获取登录链接。",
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

    def _record_verify_failure(
        self,
        auth_token: str,
        session: OKWWLoginSession,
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
                "message": "验证码校验失败次数过多，本次登录链接已作废，请返回 QQ 私聊重新发起登录。",
            }
        return None

    def get_page(self, auth_token: str) -> tuple[int, str]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, render_expired_html()
        return 200, render_login_html(session)

    async def _probe_login(self, client: OKWWClient) -> OKWWLoginStatus:
        """Use strict /api/cloudgame/login/status, falling back to /api/cloudgame/status only on 404."""
        try:
            return await client.get_login_status()
        except OKWWClientError as err:
            if err.status_code != 404:
                raise
        cloud = await client.get_cloud_status(inspect=True)
        return OKWWLoginStatus(
            ok=True,
            connected=cloud.connected,
            logged_in=bool(cloud.logged_in) if cloud.logged_in is not None else cloud.is_logged_in,
            stage="logged_in" if cloud.is_logged_in else "need_login",
            state=cloud.state,
            message="当前已处于登录状态" if cloud.is_logged_in else "当前未登录",
        )

    @staticmethod
    def _format_step_response(
        ok: bool,
        msg: str,
        data: dict[str, Any],
        *,
        done: bool = False,
    ) -> dict[str, Any]:
        logged_in = bool(data.get("logged_in", False))
        captcha_raw = data.get("captcha")
        captcha = (
            dict(captcha_raw)
            if isinstance(captcha_raw, dict)
            else {"active": bool(data.get("captcha_required", False)), "box": None, "hint": ""}
        )
        return {
            "ok": bool(ok),
            "done": bool(done and logged_in),
            "logged_in": logged_in,
            "stage": str(data.get("stage") or ""),
            "state": str(data.get("state") or ""),
            "captcha_required": bool(data.get("captcha_required", captcha.get("active", False))),
            "captcha": captcha,
            "sms_countdown": int(data.get("sms_countdown") or 0),
            "error_message": str(data.get("error_message") or ""),
            "login_dialog_visible": bool(data.get("login_dialog_visible", False)),
            "message": msg or str(data.get("message") or ""),
        }

    async def get_status(self, auth_token: str, *, manual: bool = False) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            st = await self._probe_login(session.client)
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 200, {
                "ok": False,
                "done": False,
                "logged_in": False,
                "state": "maintenance",
                "stage": "maintenance",
                "detail": err.detail,
                "message": f"服务器维护中: {err.detail}",
            }
        except OKWWClientError as err:
            return 502, {
                "ok": False,
                "done": False,
                "logged_in": False,
                "state": "error",
                "stage": "error",
                "message": err.message,
            }

        if not st.is_logged_in:
            session.saw_not_logged_in = True

        if st.is_logged_in:
            if session.saw_not_logged_in or manual:
                self.store.mark_done(auth_token)
                return 200, {
                    "ok": True,
                    "done": True,
                    "logged_in": True,
                    "stage": st.stage or "logged_in",
                    "state": st.state,
                    "captcha_required": False,
                    "captcha": {"active": False, "box": None, "hint": ""},
                    "sms_countdown": 0,
                    "error_message": "",
                    "login_dialog_visible": False,
                    "message": "✅ 云·鸣潮登录成功！登录态已保存，本链接已失效，可关闭页面返回 QQ。",
                }
            return 200, {
                "ok": True,
                "done": False,
                "logged_in": False,
                "stage": "need_confirm",
                "state": st.state,
                "captcha_required": False,
                "captcha": {"active": False, "box": None, "hint": ""},
                "sms_countdown": 0,
                "error_message": "",
                "login_dialog_visible": st.login_dialog_visible,
                "message": "检测到历史登录态：若需换号请点「重新拉起登录弹窗」；若确认是本人账号请点「手动校验登录态」。",
            }
        if st.is_maintenance:
            detail = st.error_message or st.message or "云·鸣潮服务器维护中"
            session.maintenance_detail = detail
            return 200, {
                "ok": False,
                "done": False,
                "logged_in": False,
                "stage": "maintenance",
                "state": "maintenance",
                "detail": detail,
                "message": detail,
            }
        return 200, {
            "ok": st.ok,
            "done": False,
            "logged_in": False,
            "stage": st.stage,
            "state": st.state,
            "captcha_required": st.captcha_required,
            "captcha": st.captcha,
            "sms_countdown": st.sms_countdown,
            "error_message": st.error_message,
            "login_dialog_visible": st.login_dialog_visible,
            "message": st.message,
        }

    async def get_screen(self, auth_token: str) -> tuple[int, bytes, str]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, _json_error_bytes("login link expired", expired=True), "application/json"
        return 403, _json_error_bytes("登录页已禁用实时截屏接口"), "application/json"

    async def login_open(self, auth_token: str, *, force: bool = False) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            try:
                ok, msg, data = await session.client.login_open(force=force)
            except TypeError:
                ok, msg, data = await session.client.login_open()
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 503, {"ok": False, "logged_in": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        logged_in = bool(data.get("logged_in"))
        if not logged_in:
            session.saw_not_logged_in = True
        done = ok and logged_in and session.saw_not_logged_in
        if done:
            self.store.mark_done(auth_token)
        return (200 if ok else 400), self._format_step_response(ok, msg, data, done=done)

    async def login_phone(self, auth_token: str, phone: str, *, agree: bool = True) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            ok, msg, data = await session.client.login_input_phone(phone, agree=agree)
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 503, {"ok": False, "logged_in": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        if not bool(data.get("logged_in")):
            session.saw_not_logged_in = True
        return (200 if ok else 400), self._format_step_response(ok, msg, data, done=False)

    async def login_code_send(self, auth_token: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        limited = self._check_sms_rate_limit(session)
        if limited is not None:
            return limited
        try:
            ok, msg, data = await session.client.login_send_code()
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 503, {"ok": False, "logged_in": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        if not bool(data.get("logged_in")):
            session.saw_not_logged_in = True
        return (200 if ok else 400), self._format_step_response(ok, msg, data, done=False)

    async def login_get_captcha(self, auth_token: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            ok, msg, data = await session.client.login_get_captcha()
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        done = ok and bool(data.get("logged_in"))
        if done:
            self.store.mark_done(auth_token)
        return 200, self._format_step_response(ok, msg, data, done=done)

    async def login_get_captcha_image(self, auth_token: str) -> tuple[int, bytes, str]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, _json_error_bytes("login link expired", expired=True), "application/json"
        try:
            img = await session.client.login_get_captcha_image()
        except OKWWClientError as err:
            return 502, _json_error_bytes(err.message), "application/json"
        if not img:
            return 404, _json_error_bytes("no active captcha"), "application/json"
        return 200, img, "image/png"

    async def login_interact_captcha(
        self,
        auth_token: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
    ) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        if str(action or "").strip().lower() not in {"drag", "clicks", "refresh"}:
            return 400, {"ok": False, "message": "仅支持 drag / clicks / refresh 人机验证交互"}
        safe_wait, valid = _clamp_wait_after(wait_after)
        if not valid:
            return 400, {"ok": False, "message": "wait_after 参数无效，必须为数字"}
        try:
            ok, msg, data = await session.client.login_interact_captcha(
                action, params or {}, wait_after=safe_wait
            )
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        done = ok and bool(data.get("logged_in"))
        if done:
            self.store.mark_done(auth_token)
        return (200 if ok else 400), self._format_step_response(ok, msg, data, done=done)

    async def login_code_input(self, auth_token: str, code: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            ok, msg, data = await session.client.login_input_code(code)
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        return (200 if ok else 400), self._format_step_response(ok, msg, data, done=False)

    async def login_submit(self, auth_token: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            ok, msg, data = await session.client.login_submit(account_tag=session.account_tag)
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 503, {"ok": False, "logged_in": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        done = ok and bool(data.get("logged_in"))
        if done:
            self.store.mark_done(auth_token)
            return 200, self._format_step_response(True, msg, data, done=True)
        locked = self._record_verify_failure(auth_token, session)
        if locked is not None:
            return locked
        return 400, self._format_step_response(False, msg, data, done=False)

    async def sms_send(self, auth_token: str, phone: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        limited = self._check_sms_rate_limit(session)
        if limited is not None:
            return limited
        try:
            ok, msg, data = await session.client.sms_send_code(phone)
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 503, {"ok": False, "logged_in": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}
        done = ok and bool(data.get("logged_in"))
        if done:
            self.store.mark_done(auth_token)
        return (200 if ok else 400), self._format_step_response(ok, msg, data, done=done)

    async def sms_verify(self, auth_token: str, code: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            ok, msg, data = await session.client.sms_verify_code(
                code,
                account_tag=session.account_tag,
            )
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 503, {"ok": False, "logged_in": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "logged_in": False, "message": err.message}

        # Strictly require logged_in=True to mark login done (never trust pending/lobby text alone)
        done = ok and bool(data.get("logged_in"))
        if done:
            self.store.mark_done(auth_token)
            return 200, self._format_step_response(True, msg, data, done=True)
        locked = self._record_verify_failure(auth_token, session)
        if locked is not None:
            return locked
        return 400, self._format_step_response(False, msg, data, done=False)

    async def operator(
        self,
        auth_token: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        _ = params
        return 403, {"ok": False, "message": f"出于安全策略，登录页已禁用通用浏览器操控接口：{method}"}


_ROUTES_REGISTERED = False
_DEFAULT_CONTROLLER = OKWWLoginWebController(OKWW_LOGIN_STORE)


def register_okww_login_routes(app: Any | None = None) -> bool:
    """Mount OK-WW one-time web login endpoints under /api/cloudgameuid/okww on gsuid_core's FastAPI app."""
    global _ROUTES_REGISTERED
    if _ROUTES_REGISTERED and app is None:
        return True

    target_app = app
    if target_app is None:
        try:
            from gsuid_core.web_app import app as gscore_app

            target_app = gscore_app
        except Exception as exc:
            logger.debug(f"[OK-WW] 未检测到 gsuid_core.web_app，跳过路由挂载: {exc}")
            return False

    controller = _DEFAULT_CONTROLLER
    prefix = OKWW_WEB_ROUTE_PREFIX

    @target_app.get(f"{prefix}/i/{{auth_token}}")
    async def _okww_login_page(auth_token: str) -> HTMLResponse:
        status, html_text = controller.get_page(auth_token)
        return HTMLResponse(html_text, status_code=status)

    @target_app.get(f"{prefix}/api/{{auth_token}}/status")
    async def _okww_login_status(auth_token: str, manual: str = "") -> JSONResponse:
        is_manual = str(manual or "").lower() in {"1", "true", "yes"}
        status, body = await controller.get_status(auth_token, manual=is_manual)
        return JSONResponse(body, status_code=status)

    @target_app.post(f"{prefix}/api/{{auth_token}}/login/open")
    async def _okww_login_open(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        force = bool(payload.get("force", False)) if isinstance(payload, dict) else False
        status, body = await controller.login_open(auth_token, force=force)
        return JSONResponse(body, status_code=status)

    @target_app.post(f"{prefix}/api/{{auth_token}}/login/phone")
    async def _okww_login_phone(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        phone = str(payload.get("phone") or "") if isinstance(payload, dict) else ""
        agree = bool(payload.get("agree", True)) if isinstance(payload, dict) else True
        status, body = await controller.login_phone(auth_token, phone, agree=agree)
        return JSONResponse(body, status_code=status)

    @target_app.post(f"{prefix}/api/{{auth_token}}/login/code/send")
    async def _okww_login_code_send(auth_token: str) -> JSONResponse:
        status, body = await controller.login_code_send(auth_token)
        return JSONResponse(body, status_code=status)

    @target_app.get(f"{prefix}/api/{{auth_token}}/login/captcha")
    async def _okww_login_captcha(auth_token: str) -> JSONResponse:
        status, body = await controller.login_get_captcha(auth_token)
        return JSONResponse(body, status_code=status)

    @target_app.get(f"{prefix}/api/{{auth_token}}/login/captcha/image")
    async def _okww_login_captcha_image(auth_token: str) -> Response:
        status, data, media = await controller.login_get_captcha_image(auth_token)
        return Response(
            content=data,
            status_code=status,
            media_type=media,
            headers={"Cache-Control": "no-store"},
        )

    @target_app.post(f"{prefix}/api/{{auth_token}}/login/captcha/interact")
    async def _okww_login_captcha_interact(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "message": "Invalid JSON body"}, status_code=400)
        action = str(payload.get("action") or "")
        wait_after, valid_wait = _clamp_wait_after(payload.get("wait_after", 1.5))
        if not valid_wait:
            return JSONResponse(
                {"ok": False, "message": "wait_after 参数无效，必须为有限数字"},
                status_code=400,
            )
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        status, body = await controller.login_interact_captcha(
            auth_token, action, params, wait_after=wait_after
        )
        return JSONResponse(body, status_code=status)

    @target_app.post(f"{prefix}/api/{{auth_token}}/login/code/input")
    async def _okww_login_code_input(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        code = str(payload.get("code") or "") if isinstance(payload, dict) else ""
        status, body = await controller.login_code_input(auth_token, code)
        return JSONResponse(body, status_code=status)

    @target_app.post(f"{prefix}/api/{{auth_token}}/login/submit")
    async def _okww_login_submit(auth_token: str) -> JSONResponse:
        status, body = await controller.login_submit(auth_token)
        return JSONResponse(body, status_code=status)

    @target_app.post(f"{prefix}/api/{{auth_token}}/sms/send")
    async def _okww_login_sms_send(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        phone = str(payload.get("phone") or "") if isinstance(payload, dict) else ""
        status, body = await controller.sms_send(auth_token, phone)
        return JSONResponse(body, status_code=status)

    @target_app.post(f"{prefix}/api/{{auth_token}}/sms/verify")
    async def _okww_login_sms_verify(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        code = str(payload.get("code") or "") if isinstance(payload, dict) else ""
        status, body = await controller.sms_verify(auth_token, code)
        return JSONResponse(body, status_code=status)

    if app is None:
        _ROUTES_REGISTERED = True
    logger.info(f"[OK-WW] 已挂载一次性网页登录路由 {prefix}/i/{{auth_token}}")
    return True
