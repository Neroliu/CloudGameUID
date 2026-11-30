from __future__ import annotations

from dataclasses import dataclass, field
import html
from pathlib import Path
import secrets
import threading
import time
from typing import Any
from urllib.parse import quote

from gsuid_core.logger import logger

try:
    from gsuid_core.segment import MessageSegment
except Exception:  # pragma: no cover
    MessageSegment = None  # type: ignore[assignment]

from .client import OKWWClient, OKWWClientError, OKWWMaintenanceError

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "okww_login.html"

ALLOWED_LOGIN_OPERATORS: frozenset[str] = frozenset(
    {"click", "pointer", "drag", "wheel", "press_key", "type_text", "reload"}
)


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
    maintenance_detail: str = ""

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


class OKWWLoginSessionStore:
    """Thread-safe in-memory store for short-lived one-time OK-WW web login tokens."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, OKWWLoginSession] = {}

    def create(
        self,
        *,
        user_id: str,
        alias: str,
        account_tag: str,
        client: OKWWClient,
        ttl_seconds: float = 300.0,
    ) -> OKWWLoginSession:
        now = time.time()
        token = secrets.token_urlsafe(12)
        session = OKWWLoginSession(
            token=token,
            user_id=str(user_id),
            alias=alias,
            account_tag=account_tag,
            client=client,
            created_at=now,
            expires_at=now + max(30.0, float(ttl_seconds)),
        )
        with self._lock:
            self._cleanup_locked(now)
            self._sessions[token] = session
        return session

    def get(self, token: str) -> OKWWLoginSession | None:
        now = time.time()
        with self._lock:
            self._cleanup_locked(now)
            session = self._sessions.get(token)
            if session is None or session.is_expired:
                self._sessions.pop(token, None)
                return None
            return session

    def mark_done(self, token: str) -> OKWWLoginSession | None:
        with self._lock:
            session = self._sessions.get(token)
            if session is not None:
                session.done = True
            return session

    def revoke(self, token: str) -> OKWWLoginSession | None:
        with self._lock:
            return self._sessions.pop(token, None)

    def _cleanup_locked(self, now: float) -> None:
        expired = [tok for tok, sess in self._sessions.items() if now >= sess.expires_at]
        for tok in expired:
            self._sessions.pop(tok, None)


OKWW_LOGIN_STORE = OKWWLoginSessionStore()


def render_login_html(session: OKWWLoginSession) -> str:
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    return (
        template.replace("__AUTH_TOKEN__", html.escape(session.token, quote=True))
        .replace("__ALIAS__", html.escape(session.alias))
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
        "<p>本次一次性云·鸣潮登录链接已过期、已完成或被取消。<br/>请返回 QQ 重新发送登录指令获取新链接。</p>"
        "</div></body></html>"
    )


def resolve_login_base_url(configured_url: str = "") -> str:
    url = configured_url.strip().rstrip("/")
    if url:
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        return url

    host = "127.0.0.1"
    port = 8765
    try:
        from gsuid_core.config import core_config  # noqa: PLC0415

        raw_host = str(core_config.get_config("HOST") or "").strip()
        raw_port = core_config.get_config("PORT")
        if raw_host and raw_host not in {"0.0.0.0", "::"}:
            host = raw_host
        if raw_port:
            port = int(raw_port)
    except Exception:
        pass
    return f"http://{host}:{port}"


async def build_login_link_payload(
    *,
    user_id: str,
    alias: str,
    login_url: str,
    ttl_seconds: float,
    forward: bool = True,
    use_qr: bool = False,
    tencent_word: bool = False,
    is_group: bool = True,
    bot_id: str = "",
    temp_dir: Path | None = None,
) -> Any:
    """Build XutheringWavesUID-style merged-forward web login message."""
    display_url = login_url
    if tencent_word:
        display_url = f"https://docs.qq.com/scenario/link.html?url={quote(login_url, safe='')}"

    ttl_min = max(1, int(round(ttl_seconds / 60.0)))
    private_onebot = (not is_group) and (bot_id == "onebot")

    if use_qr and MessageSegment is not None:
        try:
            from gsuid_core.utils.cookie_manager.qrlogin import get_qrcode_base64  # noqa: PLC0415

            qr_path = (temp_dir or Path("/tmp")) / f"okww_login_{user_id}.gif"
            try:
                qr_b64 = await get_qrcode_base64(display_url, qr_path, bot_id or "onebot")
                items: list[Any] = [
                    f"[OK-WW] 您的QQ为【{user_id}】，正在登录云·鸣潮账号【{alias}】",
                    "请扫描下方二维码打开一次性安全登录页面，完成手机号验证码（及滑块）登录：",
                    MessageSegment.image(qr_b64),
                    f"链接 {ttl_min} 分钟内有效，请勿转发给他人；登录成功后会自动通知并绑定。",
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
        "请复制或点击下方一次性安全链接在浏览器中打开，输入手机号与短信验证码完成登录（如遇滑块验证可直接在页面实时画面手动拖动）：",
        f" {display_url}",
        f"⏰ 本链接 {ttl_min} 分钟内有效，仅限本人使用请勿转发；登录成功后会自动通知并持久化绑定。",
    ]
    if forward and not private_onebot and MessageSegment is not None:
        return MessageSegment.node(nodes)
    return "\n".join(nodes)


class OKWWLoginWebController:
    """Framework-agnostic handler layer backing FastAPI/Starlette routes for easy unit testing."""

    def __init__(self, store: OKWWLoginSessionStore | None = None) -> None:
        self.store = store or OKWW_LOGIN_STORE

    def get_page(self, auth_token: str) -> tuple[int, str]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, render_expired_html()
        return 200, render_login_html(session)

    async def get_status(self, auth_token: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            st = await session.client.get_cloud_status(inspect=True)
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 200, {
                "ok": False,
                "done": False,
                "state": "maintenance",
                "detail": err.detail,
                "message": f"服务器维护中: {err.detail}",
            }
        except OKWWClientError as err:
            return 502, {"ok": False, "done": False, "state": "error", "message": err.message}

        if st.is_logged_in:
            self.store.mark_done(auth_token)
            return 200, {
                "ok": True,
                "done": True,
                "state": st.state,
                "message": "✅ 云·鸣潮登录成功！登录态已保存，可关闭页面返回 QQ。",
            }
        if st.is_maintenance:
            detail = str((st.maintenance or {}).get("detail") or "云·鸣潮服务器维护中")
            session.maintenance_detail = detail
            return 200, {
                "ok": False,
                "done": False,
                "state": "maintenance",
                "detail": detail,
                "message": detail,
            }
        return 200, {
            "ok": True,
            "done": session.done,
            "state": st.state,
            "queue_info": st.queue_info,
        }

    async def get_screen(self, auth_token: str) -> tuple[int, bytes, str]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, b'{"ok":false,"expired":true,"message":"login link expired"}', "application/json"
        try:
            img = await session.client.get_screenshot(fmt="jpeg", quality=70, width=1280)
            return 200, img, "image/jpeg"
        except OKWWClientError as err:
            payload = f'{{"ok":false,"message":"{html.escape(err.message)}"}}'.encode()
            return 503, payload, "application/json"

    async def sms_send(self, auth_token: str, phone: str) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        try:
            ok, msg, data = await session.client.sms_send_code(phone)
        except OKWWMaintenanceError as err:
            session.maintenance_detail = err.detail
            return 503, {"ok": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "message": err.message}
        return (200 if ok else 400), {
            "ok": ok,
            "message": msg or data.get("message", ""),
            "stage": data.get("stage", ""),
            "captcha_required": bool(data.get("captcha_required", False)),
        }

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
            return 503, {"ok": False, "state": "maintenance", "message": f"服务器维护中: {err.detail}"}
        except OKWWClientError as err:
            return 502, {"ok": False, "message": err.message}

        stage = str(data.get("stage") or "")
        state = str(data.get("state") or "")
        done = ok and (stage == "logged_in" or state in {"logged_in_lobby", "in_queue", "in_game"})
        if done:
            self.store.mark_done(auth_token)
        return (200 if ok else 400), {
            "ok": ok,
            "done": done,
            "stage": stage,
            "state": state,
            "message": msg or data.get("message", ""),
        }

    async def operator(
        self,
        auth_token: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        session = self.store.get(auth_token)
        if session is None:
            return 404, {"ok": False, "expired": True, "message": "登录链接已失效"}
        clean_method = str(method or "").strip()
        if clean_method not in ALLOWED_LOGIN_OPERATORS:
            return 403, {"ok": False, "message": f"登录页不允许调用操作方法：{clean_method}"}
        try:
            ok, msg, data = await session.client.operator_call(clean_method, params or {})
        except OKWWClientError as err:
            return 502, {"ok": False, "message": err.message}
        return (200 if ok else 400), {"ok": ok, "message": msg, "data": data}


_ROUTES_REGISTERED = False
_DEFAULT_CONTROLLER = OKWWLoginWebController(OKWW_LOGIN_STORE)


def register_okww_login_routes(app: Any | None = None) -> bool:
    """Mount OK-WW one-time web login endpoints onto gsuid_core's FastAPI app."""
    global _ROUTES_REGISTERED
    if _ROUTES_REGISTERED and app is None:
        return True

    target_app = app
    if target_app is None:
        try:
            from gsuid_core.web_app import app as gscore_app  # noqa: PLC0415

            target_app = gscore_app
        except Exception as exc:
            logger.debug(f"[OK-WW] 未检测到 gsuid_core.web_app，跳过路由挂载: {exc}")
            return False

    from starlette.requests import Request  # noqa: PLC0415
    from starlette.responses import HTMLResponse, JSONResponse, Response  # noqa: PLC0415

    controller = _DEFAULT_CONTROLLER

    @target_app.get("/okww/i/{auth_token}")
    async def _okww_login_page(auth_token: str) -> HTMLResponse:
        status, html_text = controller.get_page(auth_token)
        return HTMLResponse(html_text, status_code=status)

    @target_app.get("/okww/api/{auth_token}/status")
    async def _okww_login_status(auth_token: str) -> JSONResponse:
        status, body = await controller.get_status(auth_token)
        return JSONResponse(body, status_code=status)

    @target_app.get("/okww/api/{auth_token}/screen")
    async def _okww_login_screen(auth_token: str) -> Response:
        status, data, media = await controller.get_screen(auth_token)
        return Response(
            content=data,
            status_code=status,
            media_type=media,
            headers={"Cache-Control": "no-store"},
        )

    @target_app.post("/okww/api/{auth_token}/sms/send")
    async def _okww_login_sms_send(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        phone = str(payload.get("phone") or "") if isinstance(payload, dict) else ""
        status, body = await controller.sms_send(auth_token, phone)
        return JSONResponse(body, status_code=status)

    @target_app.post("/okww/api/{auth_token}/sms/verify")
    async def _okww_login_sms_verify(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        code = str(payload.get("code") or "") if isinstance(payload, dict) else ""
        status, body = await controller.sms_verify(auth_token, code)
        return JSONResponse(body, status_code=status)

    @target_app.post("/okww/api/{auth_token}/operator")
    async def _okww_login_operator(auth_token: str, request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "message": "Invalid JSON body"}, status_code=400)
        method = str(payload.get("method") or "")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        status, body = await controller.operator(auth_token, method, params)
        return JSONResponse(body, status_code=status)

    if app is None:
        _ROUTES_REGISTERED = True
    logger.info("[OK-WW] 已挂载一次性网页登录路由 /okww/i/{auth_token}")
    return True
