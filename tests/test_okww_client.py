import asyncio
import json
import unittest

from tests.support import load_modules, stub_module


class _TimeoutError(Exception):
    pass


class _RequestError(Exception):
    pass


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        if json_data is not None and not content:
            self.content = json.dumps(json_data).encode("utf-8")
            self.text = self.content.decode("utf-8")
            self.headers.setdefault("content-type", "application/json")
        else:
            self.content = content
            self.text = text or (content.decode("utf-8", errors="ignore") if content else "")

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


class OKWWClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        httpx_stub = stub_module(
            "httpx",
            AsyncClient=object,
            Response=_FakeResponse,
            TimeoutException=_TimeoutError,
            RequestError=_RequestError,
        )
        loaded = load_modules(
            ["CloudGameUID/cloudgameuid_okww/client.py"],
            {"httpx": httpx_stub},
        )
        self.mod = loaded["CloudGameUID/cloudgameuid_okww/client.py"]

    def _make_client(self, handler, *, token="ww-secret"):
        recorded = []

        class _FakeAsyncClient:
            def __init__(self, timeout=30.0):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def request(self, method, url, headers=None, json=None, params=None):
                recorded.append((method, url, headers or {}, json, params))
                return handler(method, url, headers or {}, json, params)

        client = self.mod.OKWWClient(
            "http://127.0.0.1:5074/",
            access_token=token,
            timeout=15,
            client_factory=_FakeAsyncClient,
        )
        return client, recorded

    async def test_bearer_auth_tasks_logs_and_maintenance_503(self):
        def handler(method, url, headers, body, params):
            if url.endswith("/api/auth"):
                return _FakeResponse(200, {"success": True, "message": "authorized"})
            self.assertEqual(headers.get("Authorization"), "Bearer ww-secret")
            if url.endswith("/api/task/run"):
                return _FakeResponse(200, {"success": True, "message": "tasks started", "data": {"started": True}})
            if url.endswith("/api/backend/logs"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": [{"time": "10:00:00", "level": "INFO", "message": "hello okww"}],
                    },
                )
            if url.endswith("/api/cloudgame/start"):
                return _FakeResponse(
                    503,
                    {
                        "success": False,
                        "message": "服务器维护中: 停服更新至12:00",
                        "data": {"maintenance": {"detail": "停服更新至12:00"}},
                    },
                )
            return _FakeResponse(404, {"success": False})

        client, recorded = self._make_client(handler)
        ok, _ = await client.check_auth()
        self.assertTrue(ok)

        started, _ = await client.run_tasks(["DailyTask"], account_tag="okww_1_a")
        self.assertTrue(started)
        self.assertEqual(
            recorded[1][3],
            {
                "tasks": ["DailyTask"],
                "exit_browser_after": True,
                "notify": False,
                "account_tag": "okww_1_a",
            },
        )

        logs = await client.get_logs(10)
        self.assertEqual(logs, ["hello okww"])

        with self.assertRaises(self.mod.OKWWMaintenanceError) as ctx:
            await client.start_browser(account_tag="okww_1_a")
        self.assertIn("停服更新至12:00", ctx.exception.detail)

    async def test_structured_task_config_defaults_and_locked_exit(self):
        put_patches = []

        def handler(method, url, headers, body, params):
            self.assertEqual(headers.get("Authorization"), "Bearer ww-secret")
            if method == "GET" and url.endswith("/api/tasks/DailyTask/config"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "class_name": "DailyTask",
                            "name": "📅 每日任务",
                            "fields": [
                                {
                                    "key": "Additional Tasks to Run After Daily Task",
                                    "label": "每日任务后运行的附加任务",
                                    "kind": "multi_selection",
                                    "value": ["Check Weekly Garden"],
                                },
                                {
                                    "key": "Exit After Task",
                                    "label": "任务完成后退出",
                                    "kind": "boolean",
                                    "value": False,
                                },
                            ],
                        },
                    },
                )
            if method == "PUT" and url.endswith("/api/tasks/DailyTask/config"):
                put_patches.append(dict(body))
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "已保存任务配置：📅 每日任务",
                        "data": {
                            "class_name": "DailyTask",
                            "name": "📅 每日任务",
                            "fields": [
                                {
                                    "key": "Additional Tasks to Run After Daily Task",
                                    "label": "每日任务后运行的附加任务",
                                    "kind": "multi_selection",
                                    "value": body.get(
                                        "Additional Tasks to Run After Daily Task",
                                        ["Auto Farm all Nightmare Nest"],
                                    ),
                                },
                                {
                                    "key": "Exit After Task",
                                    "label": "任务完成后退出",
                                    "kind": "boolean",
                                    "value": body.get("Exit After Task", True),
                                },
                            ],
                        },
                    },
                )
            if method == "POST" and url.endswith("/api/tasks/DailyTask/config/reset"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "已重置任务配置：📅 每日任务",
                        "data": {
                            "class_name": "DailyTask",
                            "name": "📅 每日任务",
                            "fields": [
                                {
                                    "key": "Additional Tasks to Run After Daily Task",
                                    "label": "每日任务后运行的附加任务",
                                    "kind": "multi_selection",
                                    "value": ["Check Weekly Garden"],
                                },
                                {
                                    "key": "Exit After Task",
                                    "label": "任务完成后退出",
                                    "kind": "boolean",
                                    "value": False,
                                },
                            ],
                        },
                    },
                )
            return _FakeResponse(404, {"success": False})

        client, _ = self._make_client(handler)
        # Fresh DailyTask automatically enforces Exit After Task=True while preserving Check Weekly Garden + Auto Farm all Nightmare Nest
        enforced = await client.ensure_task_config_policy("DailyTask")
        self.assertEqual(enforced["name"], "📅 每日任务")
        self.assertEqual(
            put_patches[0],
            {
                "Exit After Task": True,
                "Additional Tasks to Run After Daily Task": [
                    "Check Weekly Garden",
                    "Auto Farm all Nightmare Nest",
                ],
            },
        )

        # Disabling Exit After Task is strictly forbidden
        with self.assertRaises(self.mod.OKWWClientError):
            await client.update_task_config("DailyTask", {"Exit After Task": False})

        # Resetting DailyTask restores Check Weekly Garden + Auto Farm all Nightmare Nest + locked Exit After Task=True
        reset_msg, reset_data = await client.reset_task_config("DailyTask")
        self.assertIn("已重置", reset_msg)
        self.assertEqual(
            put_patches[-1],
            {
                "Exit After Task": True,
                "Additional Tasks to Run After Daily Task": [
                    "Check Weekly Garden",
                    "Auto Farm all Nightmare Nest",
                ],
            },
        )
        self.assertTrue(reset_data["fields"][1]["value"])

        # Even if Exit After Task was ALREADY True while Additional Tasks was still upstream default,
        # ensure_task_config_policy preserves Check Weekly Garden alongside Auto Farm all Nightmare Nest unless customized
        put_patches.clear()
        already_exit_true_detail = {
            "class_name": "DailyTask",
            "name": "📅 每日任务",
            "fields": [
                {
                    "key": "Additional Tasks to Run After Daily Task",
                    "label": "每日任务后运行的附加任务",
                    "kind": "multi_selection",
                    "value": ["Check Weekly Garden"],
                },
                {
                    "key": "Exit After Task",
                    "label": "任务完成后退出",
                    "kind": "boolean",
                    "value": True,
                },
            ],
        }
        await client.ensure_task_config_policy(
            "DailyTask",
            detail=already_exit_true_detail,
            allow_default_additional_upgrade=True,
        )
        self.assertEqual(
            put_patches,
            [
                {
                    "Additional Tasks to Run After Daily Task": [
                        "Check Weekly Garden",
                        "Auto Farm all Nightmare Nest",
                    ]
                }
            ],
        )

        # Once explicitly customized via Bot, upstream/custom choice is preserved
        put_patches.clear()
        await client.ensure_task_config_policy(
            "DailyTask",
            detail=already_exit_true_detail,
            allow_default_additional_upgrade=False,
        )
        self.assertEqual(put_patches, [])

    async def test_stepwise_login_apis_and_strict_logged_in_verdict(self):
        # Strict cloud status must NOT false-positive when logged_in is explicitly False
        st_false = self.mod.OKWWCloudStatus.from_payload(
            {"state": "logged_in_lobby", "connected": True, "logged_in": False}
        )
        self.assertFalse(st_false.is_logged_in)

        def handler(method, url, headers, body, params):
            if method == "GET" and url.endswith("/api/cloudgame/login/status"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "登录窗口已打开",
                        "data": {
                            "ok": True,
                            "connected": True,
                            "logged_in": False,
                            "stage": "login_dialog_open",
                            "state": "need_login",
                            "captcha_required": False,
                            "login_dialog_visible": True,
                        },
                    },
                )
            if method == "POST" and url.endswith("/api/cloudgame/login/open"):
                return _FakeResponse(200, {"success": True, "message": "已拉起", "data": {"logged_in": False, "stage": "login_dialog_open"}})
            if method == "POST" and url.endswith("/api/cloudgame/login/phone"):
                return _FakeResponse(200, {"success": True, "message": "已填入", "data": {"logged_in": False, "stage": "phone_filled"}})
            if method == "POST" and url.endswith("/api/cloudgame/login/code/send"):
                return _FakeResponse(200, {"success": True, "message": "已触发验证", "data": {"logged_in": False, "stage": "captcha_required", "captcha_required": True}})
            if method == "GET" and url.endswith("/api/cloudgame/login/captcha/image"):
                return _FakeResponse(200, content=b"\x89PNGFAKE", headers={"content-type": "image/png"})
            if method == "POST" and url.endswith("/api/cloudgame/login/captcha/interact"):
                return _FakeResponse(200, {"success": True, "message": "通过", "data": {"logged_in": False, "stage": "captcha_passed_code_sent", "sms_countdown": 60}})
            if method == "POST" and url.endswith("/api/cloudgame/login/code/input"):
                return _FakeResponse(200, {"success": True, "message": "已填入验证码", "data": {"logged_in": False, "stage": "code_filled"}})
            if method == "POST" and url.endswith("/api/cloudgame/login/submit"):
                # Even if envelope success were True without logged_in=True, strict check rejects false positive
                if body.get("account_tag") == "fail_tag":
                    return _FakeResponse(200, {"success": True, "message": "pending", "data": {"logged_in": False, "stage": "login_timeout"}})
                return _FakeResponse(200, {"success": True, "message": "登录成功", "data": {"logged_in": True, "stage": "logged_in", "state": "logged_in_lobby"}})
            return _FakeResponse(404, {"success": False})

        client, _ = self._make_client(handler)
        ls = await client.get_login_status()
        self.assertFalse(ls.is_logged_in)
        self.assertTrue(ls.login_dialog_visible)

        ok, _, _ = await client.login_open(force=True)
        self.assertTrue(ok)
        ok, _, _ = await client.login_input_phone("13800138000")
        self.assertTrue(ok)
        ok, _, data = await client.login_send_code()
        self.assertTrue(ok)
        self.assertTrue(data["captcha_required"])

        png = await client.login_get_captcha_image()
        self.assertEqual(png, b"\x89PNGFAKE")

        ok, _, data = await client.login_interact_captcha("drag", {"x1": 1, "y1": 2, "x2": 100, "y2": 2})
        self.assertTrue(ok)
        self.assertEqual(data["sms_countdown"], 60)

        ok, _, _ = await client.login_input_code("1234")
        self.assertTrue(ok)

        ok_false, _, _ = await client.login_submit(account_tag="fail_tag")
        self.assertFalse(ok_false)

        ok_true, _, data_ok = await client.login_submit(account_tag="ok_tag")
        self.assertTrue(ok_true)
        self.assertTrue(data_ok["logged_in"])

    async def test_inject_session_endpoint(self):
        def handler(method, url, headers, body, params):
            if method == "POST" and url.endswith("/api/cloudgame/session/inject"):
                self.assertEqual(body["sdk_login_info"]["token"], "tok-1")
                self.assertEqual(body["sdk_login_info"]["cuid"], "10086")
                self.assertEqual(body["account_tag"], "okww_1_a")
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "云游戏登录态注入并校验成功",
                        "data": {"logged_in": True, "stage": "session_injected", "has_sdk_token": True, "cuid": "10086"},
                    },
                )
            return _FakeResponse(404, {"success": False})

        client, _ = self._make_client(handler)
        ok, msg, data = await client.inject_session(
            {"token": "tok-1", "cuid": "10086"},
            account_tag="okww_1_a",
        )
        self.assertTrue(ok)
        self.assertIn("注入", msg)
        self.assertEqual(data["cuid"], "10086")

    async def test_shared_client_eviction_closes_evicted_client(self):
        closed_clients: list[str] = []

        class _TrackingClient:
            def __init__(self, timeout: float = 10.0) -> None:
                self.timeout = timeout
                self.is_closed = False

            async def aclose(self) -> None:
                self.is_closed = True
                closed_clients.append("closed")

        orig_cls = self.mod.httpx.AsyncClient
        self.mod.httpx.AsyncClient = _TrackingClient
        self.mod._SHARED_OKWW_CLIENTS.clear()
        try:
            for idx in range(self.mod._MAX_SHARED_CLIENTS + 1):
                self.mod._get_shared_okww_client(f"http://127.0.0.1:{17000 + idx}", 10.0)
            await asyncio.sleep(0.05)
            self.assertEqual(len(closed_clients), 1)
        finally:
            await self.mod.close_okww_http_clients()
            self.mod.httpx.AsyncClient = orig_cls
