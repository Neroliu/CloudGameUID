from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from support import load_modules, stub_module


class _FakeTimeoutError(Exception):
    pass


class _FakeHTTPError(Exception):
    pass


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ):
        import json

        self.status_code = status_code
        self._json_data = json_data
        self.headers = dict(headers or {})
        if json_data is not None and not content:
            self.content = json.dumps(json_data, ensure_ascii=False).encode("utf-8")
            self.headers.setdefault("content-type", "application/json")
        else:
            self.content = content

    def json(self) -> Any:
        import json

        if self._json_data is not None:
            return self._json_data
        return json.loads(self.content.decode("utf-8"))


class _FakeAsyncClient:
    def __init__(self, handler):
        self._handler = handler
        self.is_closed = False

    async def request(self, method: str, url: str, *, json=None, params=None, headers=None, timeout=None):
        _ = timeout
        parsed = urlparse(url)
        return self._handler(method, parsed.path, json, params or {}, headers or {})

    async def aclose(self) -> None:
        self.is_closed = True


class _FakeBot:
    def __init__(self) -> None:
        self.messages: list[Any] = []

    async def send(self, msg: Any) -> None:
        self.messages.append(msg)


def _load_manager(tmp_dir: Path):
    class _DummyField:
        def __init__(self, title: str = "", desc: str = "", data: Any = None, **kw):
            self.title = title
            self.desc = desc
            self.data = data
            self.kw = kw

    class _DummyStringConfig:
        def __init__(self, _name: str, _path: Path, default_dict: dict[str, Any]):
            self._values = {k: getattr(v, "data", v) for k, v in default_dict.items()}

        def get_config(self, key: str):
            val = self._values.get(key)
            return SimpleNamespace(data=val)

        def set_config(self, key: str, value: Any) -> None:
            self._values[key] = value

    class _DummySV:
        def __init__(self, *args, **kwargs):
            _ = args, kwargs

        def on_command(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

        def on_fullmatch(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

        def on_prefix(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

        def on_regex(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

    class _DummyScheduler:
        def add_job(self, *args, **kwargs):
            _ = args, kwargs

        def remove_job(self, *args, **kwargs):
            _ = args, kwargs

        def get_job(self, *args, **kwargs):
            _ = args, kwargs
            return None

    class _DummyApp:
        def add_api_route(self, *args, **kwargs):
            _ = args, kwargs

        def get(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

        def post(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

        def put(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

        def delete(self, *args, **kwargs):
            _ = args, kwargs
            return lambda fn: fn

    class _DummyLogger:
        def info(self, *args, **kwargs):
            _ = args, kwargs

        def warning(self, *args, **kwargs):
            _ = args, kwargs

        def error(self, *args, **kwargs):
            _ = args, kwargs

        def debug(self, *args, **kwargs):
            _ = args, kwargs

        def exception(self, *args, **kwargs):
            _ = args, kwargs

    stubs = {
        "httpx": stub_module(
            "httpx",
            AsyncClient=_FakeAsyncClient,
            TimeoutException=_FakeTimeoutError,
            HTTPError=_FakeHTTPError,
        ),
        "fastapi": stub_module(
            "fastapi",
            APIRouter=lambda *a, **k: _DummyApp(),
            Depends=lambda dep: dep,
            HTTPException=Exception,
            Query=lambda default=None, **k: default,
            Request=object,
        ),
        "fastapi.responses": stub_module(
            "fastapi.responses",
            HTMLResponse=lambda content="", status_code=200, **k: SimpleNamespace(
                body=content, status_code=status_code
            ),
            JSONResponse=lambda content=None, status_code=200, **k: SimpleNamespace(
                body=content, status_code=status_code
            ),
            Response=lambda content=b"", status_code=200, media_type="application/octet-stream", **k: SimpleNamespace(
                body=content, status_code=status_code, media_type=media_type
            ),
        ),
        "gsuid_core": stub_module("gsuid_core"),
        "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=_DummyScheduler()),
        "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
        "gsuid_core.data_store": stub_module("gsuid_core.data_store", get_res_path=lambda *a, **k: tmp_dir),
        "gsuid_core.logger": stub_module("gsuid_core.logger", logger=_DummyLogger()),
        "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
        "gsuid_core.segment": stub_module(
            "gsuid_core.segment",
            MessageSegment=SimpleNamespace(
                text=lambda t: {"type": "text", "data": t},
                at=lambda u: {"type": "at", "data": u},
                image=lambda b: {"type": "image", "data": b},
            ),
        ),
        "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_DummySV),
        "gsuid_core.subscribe": stub_module(
            "gsuid_core.subscribe",
            Subscribe=object,
            gs_subscribe=SimpleNamespace(
                add_subscribe=lambda *a, **k: None,
                delete_subscribe=lambda *a, **k: None,
                get_subscribe=lambda *a, **k: [],
            ),
        ),
        "gsuid_core.webconsole": stub_module("gsuid_core.webconsole"),
        "gsuid_core.webconsole.mount_app": stub_module("gsuid_core.webconsole.mount_app", site=SimpleNamespace()),
        "gsuid_core.webconsole.plugin_pages": stub_module(
            "gsuid_core.webconsole.plugin_pages",
            register_plugin_page=lambda *a, **k: None,
        ),
        "gsuid_core.server": stub_module("gsuid_core.server", app=_DummyApp()),
        "gsuid_core.webconsole.auth": stub_module("gsuid_core.webconsole.auth", require_admin=lambda: True),
        "gsuid_core.utils.plugins_config.models": stub_module(
            "gsuid_core.utils.plugins_config.models",
            GSC=object,
            GsBoolConfig=_DummyField,
            GsDivider=_DummyField,
            GsFloatConfig=_DummyField,
            GsIntConfig=_DummyField,
            GsListStrConfig=_DummyField,
            GsStrConfig=_DummyField,
            GsTimeRConfig=_DummyField,
        ),
        "gsuid_core.utils.plugins_config.gs_config": stub_module(
            "gsuid_core.utils.plugins_config.gs_config",
            StringConfig=_DummyStringConfig,
        ),
    }

    return load_modules(
        [
            "CloudGameUID/utils/sender.py",
            "CloudGameUID/utils/resource/RESOURCE_PATH.py",
            "CloudGameUID/cloudgameuid_config/config_default.py",
            "CloudGameUID/cloudgameuid_config/cg_config.py",
            "CloudGameUID/cloudgameuid_manager/schedules.py",
            "CloudGameUID/cloudgameuid_manager/bindings.py",
            "CloudGameUID/cloudgameuid_manager/client.py",
            "CloudGameUID/cloudgameuid_manager/pins.py",
            "CloudGameUID/cloudgameuid_manager/user_web.py",
            "CloudGameUID/cloudgameuid_manager/session.py",
            "CloudGameUID/cloudgameuid_manager/admin_api.py",
            "CloudGameUID/cloudgameuid_manager/__init__.py",
        ],
        stubs=stubs,
    )


class ScreenshotQueueInfoTests(unittest.IsolatedAsyncioTestCase):
    async def test_zod_screenshot_returns_cloud_queue_info_when_queuing(self) -> None:
        state: dict[str, Any] = {
            "screenshot_status": 404,
            "screenshot_bytes": b"",
            "cloud_status": {
                "state": "queuing",
                "queuing": True,
                "queue_status": {
                    "queuing": True,
                    "queue_type": "",
                    "queue_type_label": "免费队列",
                    "node_name": "华南节点",
                    "position": 88,
                    "total": 220,
                    "branch_queue_len": 320,
                    "wait_minutes": 6,
                    "elapsed_seconds": 75,
                    "max_queue_time": 2400,
                },
                "queue_message": (
                    "⏳ [绝区零] 正在云端排队中（免费队列 · 节点 华南节点），暂未进入游戏画面\n"
                    "当前排位：第 88 位 / 共 220 人 | 总队列：320 人\n"
                    "预计等待：约 6 分钟 | 已等待：1分15秒 | 超时上限：40分钟"
                ),
            },
            "queue_snapshot": {
                "current": {
                    "queue_id": "q-100",
                    "game_id": "zzz",
                    "status": "running",
                    "requester": {"user_id": "10001"},
                },
                "waiting": [
                    {
                        "queue_id": "q-101",
                        "game_id": "zzz",
                        "status": "queued",
                        "requester": {"user_id": "20002"},
                    }
                ],
            },
        }

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = method, body, params, headers
            if path == "/api/queue":
                return _FakeResponse(200, {"success": True, "data": state["queue_snapshot"]})
            if path == "/api/games/zzz/api/backend/screenshot":
                if state["screenshot_status"] == 200:
                    return _FakeResponse(
                        200,
                        content=state["screenshot_bytes"],
                        headers={"content-type": "image/jpeg"},
                    )
                return _FakeResponse(
                    state["screenshot_status"],
                    {"success": False, "message": "云·绝区零正在排队中"},
                )
            if path == "/api/games/zzz/api/cloudgame/status":
                return _FakeResponse(200, {"success": True, "data": state["cloud_status"]})
            return _FakeResponse(404, {"success": False, "message": "not found"})

        with tempfile.TemporaryDirectory() as tmp:
            loaded = _load_manager(Path(tmp))
            cg_cfg = loaded["CloudGameUID/cloudgameuid_config/cg_config.py"]
            client_mod = loaded["CloudGameUID/cloudgameuid_manager/client.py"]
            mgr = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]

            cg_cfg.cgconfig.set_config("CGMServerUrl", "http://127.0.0.1:15080")
            fake_client = client_mod.CloudGameManagerClient(
                "http://127.0.0.1:15080",
                http_client=_FakeAsyncClient(handler),
            )
            mgr._build_client = lambda: fake_client

            # 1. Active user runs `zod截图` while ZZZ is queuing in free queue
            bot1 = _FakeBot()
            ev1 = SimpleNamespace(user_id="10001", user_pm=6, user_type="group", group_id="9001")
            await mgr.handle_game_command(bot1, ev1, "zzz", "screenshot", "")
            self.assertEqual(len(bot1.messages), 1)
            msg1 = bot1.messages[0]
            self.assertIn("正在云端排队中", msg1)
            self.assertIn("第 88 位 / 共 220 人", msg1)
            self.assertIn("预计等待：约 6 分钟", msg1)
            self.assertIn("zod钱包时长", msg1)

            # 2. Bot owner runs `zod截图` while ZZZ is queuing in paid queue (no wallet tip)
            state["cloud_status"] = {
                "state": "queuing",
                "queue_info": {
                    "ticket_status": "QUEUEING",
                    "queue_info": {
                        "queue_rank": 5,
                        "queue_length": 18,
                        "waiting_time_min": 1,
                        "queue_type": "coin",
                    },
                },
            }
            bot2 = _FakeBot()
            ev2 = SimpleNamespace(user_id="99999", user_pm=1, user_type="direct", group_id=None)
            await mgr.handle_game_command(bot2, ev2, "zzz", "screenshot", "")
            self.assertEqual(len(bot2.messages), 1)
            msg2 = bot2.messages[0]
            self.assertIn("钱包优先队列", msg2)
            self.assertIn("第 5 位 / 共 18 人", msg2)
            self.assertIn("预计等待：约 1 分钟", msg2)
            self.assertNotIn("zod钱包时长", msg2)

            # 3. Non-owner whose task is waiting in CloudGameManager local queue gets local queue position
            bot3 = _FakeBot()
            ev3 = SimpleNamespace(user_id="20002", user_pm=6, user_type="group", group_id="9001")
            await mgr.handle_game_command(bot3, ev3, "zzz", "screenshot", "")
            self.assertEqual(len(bot3.messages), 1)
            self.assertIn("本地队列等待中（第 1 位，队列号 #q-101）", bot3.messages[0])

            # 4. Unrelated non-owner still gets permission denial
            bot4 = _FakeBot()
            ev4 = SimpleNamespace(user_id="30003", user_pm=6, user_type="group", group_id="9001")
            await mgr.handle_game_command(bot4, ev4, "zzz", "screenshot", "")
            self.assertEqual(len(bot4.messages), 1)
            self.assertIn("仅 Bot 主人或当前正在执行该游戏任务的用户可查看截图", bot4.messages[0])

            # 5. Connecting state returns connecting notice even on 503 ("暂未收到视频帧")
            state["screenshot_status"] = 503
            state["cloud_status"] = {"state": "connecting", "queuing": False}
            bot5 = _FakeBot()
            await mgr.handle_game_command(bot5, ev1, "zzz", "screenshot", "")
            self.assertEqual(len(bot5.messages), 1)
            self.assertIn("正在连接云游戏画面", bot5.messages[0])

            # 6. Idle state with 404 screenshot falls back to default message
            state["screenshot_status"] = 404
            state["cloud_status"] = {"state": "idle", "queuing": False}
            state["queue_snapshot"] = {"current": None, "waiting": []}
            bot6 = _FakeBot()
            await mgr.handle_game_command(bot6, ev2, "zzz", "screenshot", "")
            self.assertEqual(bot6.messages, ["ℹ️ 当前没有可用画面截图。"])

            # 7. When stream is active and screenshot returns JPEG bytes, sends image bytes directly
            state["screenshot_status"] = 200
            state["screenshot_bytes"] = b"\xff\xd8\xff\xe0FAKEJPEG"
            bot7 = _FakeBot()
            await mgr.handle_game_command(bot7, ev2, "zzz", "screenshot", "")
            self.assertEqual(bot7.messages, [b"\xff\xd8\xff\xe0FAKEJPEG"])


if __name__ == "__main__":
    unittest.main()
