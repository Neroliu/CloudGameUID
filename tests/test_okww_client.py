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

    async def test_structured_task_and_global_config_endpoints(self):
        def handler(method, url, headers, body, params):
            self.assertEqual(headers.get("Authorization"), "Bearer ww-secret")
            if method == "GET" and url.endswith("/api/tasks/DailyTask/config"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "class_name": "DailyTask",
                            "name": "📅 日常一条龙",
                            "fields": [{"key": "Exit After Task", "label": "任务完成后退出", "kind": "boolean", "value": False}],
                        },
                    },
                )
            if method == "PUT" and url.endswith("/api/tasks/DailyTask/config"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "已保存任务配置：📅 日常一条龙",
                        "data": {
                            "class_name": "DailyTask",
                            "name": "📅 日常一条龙",
                            "fields": [{"key": "Exit After Task", "label": "任务完成后退出", "kind": "boolean", "value": body["Exit After Task"]}],
                        },
                    },
                )
            if method == "POST" and url.endswith("/api/tasks/DailyTask/config/reset"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "已重置任务配置：📅 日常一条龙",
                        "data": {"class_name": "DailyTask", "name": "📅 日常一条龙", "fields": []},
                    },
                )
            if method == "GET" and url.endswith("/api/global-configs"):
                return _FakeResponse(
                    200,
                    {"success": True, "data": [{"key": "Monthly Card Config", "name": "月卡配置", "fields": []}]},
                )
            if method == "PUT" and "/api/global-configs/" in url:
                return _FakeResponse(
                    200,
                    {"success": True, "message": "已保存全局配置：月卡配置", "data": {"key": "Monthly Card Config", "name": "月卡配置", "fields": []}},
                )
            return _FakeResponse(404, {"success": False})

        client, _ = self._make_client(handler)
        detail = await client.get_task_config("DailyTask")
        self.assertEqual(detail["name"], "📅 日常一条龙")

        msg, updated = await client.update_task_config("DailyTask", {"Exit After Task": True})
        self.assertIn("已保存", msg)
        self.assertTrue(updated["fields"][0]["value"])

        reset_msg, _ = await client.reset_task_config("DailyTask")
        self.assertIn("已重置", reset_msg)

        g_list = await client.list_global_configs()
        self.assertEqual(g_list[0]["name"], "月卡配置")

        g_msg, _ = await client.update_global_config("Monthly Card Config", {"Check Monthly Card": False})
        self.assertIn("已保存全局配置", g_msg)
