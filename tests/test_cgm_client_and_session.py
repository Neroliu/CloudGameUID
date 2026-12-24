from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest
from urllib.parse import urlparse

from support import load_modules, stub_module


class _FakeTimeoutError(Exception):
    pass


class _FakeHTTPError(Exception):
    pass


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None, content: bytes = b"", headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = dict(headers or {})
        if json_data is not None and not content:
            self.content = json.dumps(json_data, ensure_ascii=False).encode("utf-8")
            self.headers.setdefault("content-type", "application/json")
        else:
            self.content = content

    def json(self) -> Any:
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


def _httpx_stub():
    return stub_module(
        "httpx",
        AsyncClient=_FakeAsyncClient,
        TimeoutException=_FakeTimeoutError,
        HTTPError=_FakeHTTPError,
    )


class CGMClientAndSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_manager/schedules.py",
                "CloudGameUID/cloudgameuid_manager/bindings.py",
                "CloudGameUID/cloudgameuid_manager/client.py",
                "CloudGameUID/cloudgameuid_manager/pins.py",
                "CloudGameUID/cloudgameuid_manager/user_web.py",
                "CloudGameUID/cloudgameuid_manager/session.py",
            ],
            {"httpx": _httpx_stub()},
        )
        self.schedules_mod = loaded["CloudGameUID/cloudgameuid_manager/schedules.py"]
        self.bindings_mod = loaded["CloudGameUID/cloudgameuid_manager/bindings.py"]
        self.client_mod = loaded["CloudGameUID/cloudgameuid_manager/client.py"]
        self.user_web_mod = loaded["CloudGameUID/cloudgameuid_manager/user_web.py"]
        self.session_mod = loaded["CloudGameUID/cloudgameuid_manager/session.py"]

    async def test_client_auth_catalog_queue_and_qr_fallback(self) -> None:
        seen: list[tuple[str, str, str, dict]] = []

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = body
            seen.append((method, path, headers.get("Authorization", ""), dict(params)))
            if path == "/api/health":
                return _FakeResponse(200, {"success": True, "data": {"status": "ok", "version": "1.2.0"}})
            if path == "/api/manager/catalog":
                return _FakeResponse(200, {"success": True, "data": [{"spec": {"id": "okww"}, "installed": True}]})
            if path in ("/api/games/okef/api/cloudgame/login/qrcode/start", "/api/games/okef/api/cloudgame/login/qrcode/refresh"):
                return _FakeResponse(404, {"success": False, "message": "not found"})
            if path == "/api/games/okef/api/cloudgame/login/qrcode" and method == "GET":
                return _FakeResponse(200, {"success": True, "data": {"stage": "qr_ready", "refresh": params.get("refresh")}})
            if path == "/api/games/bgi/api/backend/logs":
                return _FakeResponse(200, {"success": True, "data": {"logs": [{"level": "INFO", "message": "bgi ok"}]}})
            if path == "/api/games/okww/api/cloudgame/start":
                return _FakeResponse(503, {"success": False, "code": "MAINTENANCE", "message": "停服维护"})
            return _FakeResponse(401, {"success": False, "message": "invalid token"})

        http_client = _FakeAsyncClient(handler)
        client = self.client_mod.CloudGameManagerClient(
            "http://127.0.0.1:15080",
            access_token="secret-tok",
            http_client=http_client,
        )
        health = await client.health()
        self.assertEqual(health["version"], "1.2.0")
        cat = await client.list_catalog()
        self.assertEqual(len(cat), 1)
        self.assertEqual(seen[1][2], "Bearer secret-tok")

        # QR start & refresh pass account_tag to POST backends (bgi/m7a) and fallback to GET for okef
        qr_bodies: list[tuple[str, Any]] = []
        orig_handler = handler

        def qr_handler(method: str, path: str, body: Any, params: dict, headers: dict):
            if path.startswith("/api/games/bgi/api/cloudgame/login/qrcode/"):
                qr_bodies.append((path, body))
                return _FakeResponse(200, {"success": True, "data": {"has_qrcode": True}})
            return orig_handler(method, path, body, params, headers)

        http_client._handler = qr_handler
        qr_bgi = await client.login_qrcode_start("bgi", account_tag="bgi_10001_main")
        self.assertTrue(qr_bgi["data"]["has_qrcode"])
        await client.login_qrcode_refresh("bgi", account_tag="bgi_10001_main")
        self.assertEqual(
            qr_bodies,
            [
                ("/api/games/bgi/api/cloudgame/login/qrcode/start", {"account_tag": "bgi_10001_main"}),
                ("/api/games/bgi/api/cloudgame/login/qrcode/refresh", {"account_tag": "bgi_10001_main"}),
            ],
        )

        # QR start & refresh fallback to GET /api/cloudgame/login/qrcode?refresh=false|true
        qr = await client.login_qrcode_start("okef", account_tag="okef_10001_main")
        self.assertEqual(qr["data"]["stage"], "qr_ready")
        self.assertEqual(qr["data"]["refresh"], "false")
        qr_ref = await client.login_qrcode_refresh("okef", account_tag="okef_10001_main")
        self.assertEqual(qr_ref["data"]["refresh"], "true")

        # BGI logs unwrap data["logs"]
        bgi_logs = await client.get_game_logs("bgi", limit=10)
        self.assertEqual(len(bgi_logs), 1)
        self.assertEqual(bgi_logs[0]["message"], "bgi ok")

        with self.assertRaises(self.client_mod.CGMMaintenanceError):
            await client.cloudgame_start("okww", account_tag="tag1")

        with self.assertRaises(self.client_mod.CGMAuthError):
            await client.check_auth()

        # Verify _SHARED_CGM_CLIENTS eviction closes evicted client
        closed_clients: list[str] = []

        class _TrackingClient:
            def __init__(self, timeout: float = 10.0) -> None:
                self.timeout = timeout
                self.is_closed = False

            async def aclose(self) -> None:
                self.is_closed = True
                closed_clients.append("closed")

        orig_cls = self.client_mod.httpx.AsyncClient
        self.client_mod.httpx.AsyncClient = _TrackingClient
        self.client_mod._SHARED_CGM_CLIENTS.clear()
        try:
            for idx in range(self.client_mod._MAX_SHARED_CLIENTS + 1):
                self.client_mod._get_shared_cgm_client(f"http://127.0.0.1:{16000 + idx}", 10.0)
            await asyncio.sleep(0.05)
            self.assertEqual(len(closed_clients), 1)
        finally:
            await self.client_mod.close_cgm_http_clients()
            self.client_mod.httpx.AsyncClient = orig_cls

    def test_exit_codes_distinguish_maintenance_20_from_login_required_21(self) -> None:
        is_login_req = self.session_mod._is_login_required_result
        # EXIT_MAINTENANCE = 20 must NOT invalidate session
        self.assertFalse(is_login_req({"error": "", "result": {"last_exit_code": 20, "last_result": "maintenance"}}))
        self.assertFalse(is_login_req({"error": "服务器维护中", "result": {"last_exit_code": 20}}))
        # EXIT_LOGIN_REQUIRED = 21 MUST invalidate session even without keyword text
        self.assertTrue(is_login_req({"error": "task failed", "result": {"last_exit_code": 21}}))
        self.assertTrue(is_login_req({"error": "", "result": {"last_result": "login_required"}}))
        # OK-NTE should not advertise broken wanmei or unsupported qrcode tab; m7a/okef/bgi support qrcode
        self.assertNotIn("wanmei", self.schedules_mod.DEFAULT_GAME_METADATA["oknte"]["login_modes"])
        self.assertNotIn("qrcode", self.schedules_mod.DEFAULT_GAME_METADATA["oknte"]["login_modes"])
        for qr_gid in ("m7a", "okef", "bgi"):
            self.assertIn("qrcode", self.schedules_mod.DEFAULT_GAME_METADATA[qr_gid]["login_modes"])

    async def test_group_login_direct_in_group_with_at_and_optional_confirm(self) -> None:
        task_state = {"status": "running"}
        completed_calls: list[dict] = []

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            if path == "/api/queue/tasks" and method == "POST":
                return _FakeResponse(
                    202,
                    {"success": True, "data": {"task": {"task_id": "t_login_1", "status": "running"}, "position": 1}},
                )
            if path == "/api/queue/tasks/t_login_1":
                return _FakeResponse(200, {"success": True, "data": {"task_id": "t_login_1", **task_state}})
            if path == "/api/queue/tasks/t_login_1/complete":
                completed_calls.append(dict(body or {}))
                task_state["status"] = "completed"
                return _FakeResponse(200, {"success": True, "data": {}})
            if path == "/api/games/okww/api/cloudgame/start":
                return _FakeResponse(200, {"success": True, "data": {"state": "need_login"}})
            if path == "/api/games/okww/api/cloudgame/login/status":
                return _FakeResponse(200, {"success": True, "data": {"logged_in": False, "stage": "need_login"}})
            if path == "/api/games/okww/api/cloudgame/login/open":
                return _FakeResponse(200, {"success": True, "data": {"logged_in": False}})
            return _FakeResponse(200, {"success": True, "data": {}})

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            login_store = self.user_web_mod.UnifiedLoginSessionStore()
            mgr = self.session_mod.CGMSessionManager(
                bindings=bindings,
                schedules=schedules,
                login_store=login_store,
            )

            pushed: list = []

            async def send(payload):
                pushed.append(payload)

            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            try:
                reply = await mgr.start_web_login(
                    client,
                    game_id="okww",
                    user_id="123456789",
                    requested_alias="鸣潮号",
                    send=send,
                    cmd_prefix="okww",
                    public_base_url="https://bot.example.com",
                    login_ttl=300.0,
                    is_group=True,
                    require_chat_confirm=True,
                    poll_interval=0.2,
                )
                # Sent directly in group chat with @mention segment (no DM attempt)
                self.assertIsInstance(reply, list)
                self.assertEqual(reply[0], {"type": "at", "data": "123456789"})
                self.assertIn("https://bot.example.com/api/cloudgameuid/u/login/", reply[1]["data"])
                self.assertIn("cg确认", reply[1]["data"])

                # Simulate browser completing login -> pending_chat_confirm with 4-digit code
                token = next(iter(login_store._sessions.keys()))
                code = login_store.mark_pending_chat_confirm(token)
                self.assertEqual(len(code), 4)
                self.assertIsNone(bindings.get_active_account("okww", "123456789"))

                wrong_msg = await mgr.confirm_group_login("123456789", "9999" if code != "9999" else "0000")
                self.assertIn("不正确", wrong_msg)

                ok_msg = await mgr.confirm_group_login("123456789", code)
                self.assertIn("二次确认通过", ok_msg)
                bound = bindings.get_active_account("okww", "123456789")
                assert bound is not None
                self.assertEqual(bound.alias, "鸣潮号")
                self.assertEqual(len(completed_calls), 1)
            finally:
                await mgr.shutdown()

    async def test_start_task_dispatches_per_user_task_config_overrides_and_pushes_result(self) -> None:
        submitted_bodies: list[dict] = []
        poll_count = {"n": 0}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            if path == "/api/queue/tasks" and method == "POST":
                submitted_bodies.append(dict(body or {}))
                return _FakeResponse(
                    202,
                    {"success": True, "data": {"task": {"task_id": "t_run_1", "status": "queued"}, "position": 1}},
                )
            if path == "/api/queue/tasks/t_run_1":
                poll_count["n"] += 1
                if poll_count["n"] >= 1:
                    return _FakeResponse(
                        200,
                        {"success": True, "data": {"task_id": "t_run_1", "status": "completed", "result": {"ok": True}}},
                    )
            return _FakeResponse(200, {"success": True, "data": {}})

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            schedules.update("okww", {"task_timeout_minutes": 42})
            bindings.bind_account("okww", "777888", "主号", "okww_777888_main", session_valid=True)
            bindings.update_task_profile(
                "okww",
                "777888",
                "主号",
                tasks=["DailyTask", "FarmEchoTask"],
                task_configs={"DailyTask": {"Use Stamina": False, "Exit After Task": False}},
            )

            mgr = self.session_mod.CGMSessionManager(bindings=bindings, schedules=schedules)
            pushed: list = []

            async def send(payload):
                pushed.append(payload)

            send.is_group = True  # type: ignore[attr-defined]
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            try:
                reply = await mgr.start_task(
                    client,
                    game_id="okww",
                    user_id="777888",
                    selector=None,
                    send=send,
                    cmd_prefix="okww",
                    poll_interval=0.05,
                )
                self.assertIn("已提交", reply)
                self.assertIn("个人专属配置", reply)
                self.assertEqual(len(submitted_bodies), 1)
                body = submitted_bodies[0]
                self.assertEqual(body["timeout_sec"], 42 * 60)
                self.assertEqual(body["payload"]["tasks"], ["DailyTask", "FarmEchoTask"])
                self.assertEqual(
                    body["payload"]["task_config_overrides"],
                    {
                        "DailyTask": {
                            "Use Stamina": False,
                            "Exit After Task": True,
                        }
                    },
                )

                for _ in range(50):
                    if pushed:
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(pushed)
                self.assertEqual(pushed[0][0], {"type": "at", "data": "777888"})
                self.assertIn("任务执行完成", pushed[0][1]["data"])
            finally:
                await mgr.shutdown()

    # ── Task-start @user notifications & single-task elapsed time ──

    @staticmethod
    def _fast_sleep():
        real_sleep = asyncio.sleep

        async def _fast(_delay, *args, **kwargs):
            await real_sleep(0)

        return _fast

    def _make_tracked(self, *, user_id="9001", is_group=True, is_auto=False, tasks_label="DailyTask, FarmEchoTask"):
        pushed: list = []

        async def send(payload):
            pushed.append(payload)

        send.is_group = is_group  # type: ignore[attr-defined]
        tracked = self.session_mod.TrackedCGMTask(
            cgm_task_id="t_watch",
            game_id="okww",
            game_label="云·鸣潮",
            kind="run_tasks",
            user_id=user_id,
            alias="主号",
            account_tag="okww_9001_main",
            send=send,
            cmd_prefix="okww",
            is_auto_daily=is_auto,
            tasks_label=tasks_label,
        )
        return tracked, pushed

    async def _watch(self, tracked, snapshots: list[dict]) -> None:
        class _FakeClient:
            def __init__(self, seq):
                self.seq = list(seq)
                self.calls = 0

            async def get_task(self, _task_id):
                self.calls += 1
                return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]

        with tempfile.TemporaryDirectory() as tmp:
            mgr = self.session_mod.CGMSessionManager(
                bindings=self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json"),
                schedules=self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json"),
            )
            from unittest.mock import patch

            with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                await asyncio.wait_for(
                    mgr._watch_execution_task(_FakeClient(snapshots), tracked, poll_interval=0.01),
                    timeout=5,
                )

    async def test_start_notice_mentions_user_once_on_queued_to_running_and_elapsed_excludes_queue_wait(self) -> None:
        tracked, pushed = self._make_tracked(is_group=True)
        # Simulate 20 minutes of queue wait before execution actually begins.
        tracked.started_at -= 1200
        await self._watch(
            tracked,
            [
                {"status": "queued"},
                {"status": "queued"},
                {"status": "preparing", "started_at": "2026-01-01T10:20:00+00:00"},
                {"status": "running", "started_at": "2026-01-01T10:20:00+00:00"},
                {"status": "running", "started_at": "2026-01-01T10:20:00+00:00"},
                {
                    "status": "completed",
                    "started_at": "2026-01-01T10:20:00+00:00",
                    "finished_at": "2026-01-01T10:23:05+00:00",
                },
            ],
        )
        self.assertEqual(len(pushed), 2, pushed)  # exactly one start notice + one completion notice
        start, done = pushed
        self.assertEqual(start[0], {"type": "at", "data": "9001"})
        start_text = start[1]["data"]
        for expected in ("任务开始执行", "云·鸣潮", "主号", "每日任务、刷声骸", "#t_watch"):
            self.assertIn(expected, start_text)
        self.assertNotIn("耗时", start_text)
        self.assertEqual(done[0], {"type": "at", "data": "9001"})
        self.assertIn("任务执行完成", done[1]["data"])
        self.assertIn("耗时 3分5秒", done[1]["data"])  # single-task time, NOT 20min queue wait + run

    async def test_start_notice_in_private_chat_is_plain_text_without_at(self) -> None:
        tracked, pushed = self._make_tracked(is_group=False)
        await self._watch(
            tracked,
            [
                {"status": "running"},
                {"status": "completed", "started_at": "2026-01-01T00:00:00+00:00", "finished_at": "2026-01-01T00:00:42+00:00"},
            ],
        )
        self.assertEqual(len(pushed), 2)
        self.assertIsInstance(pushed[0], str)
        self.assertIn("任务开始执行", pushed[0])
        self.assertIn("主号", pushed[0])
        self.assertIn("耗时 42秒", pushed[1])

    async def test_auto_daily_start_notice_is_tagged_and_not_repeated(self) -> None:
        tracked, pushed = self._make_tracked(is_auto=True, tasks_label="DailyTask")
        await self._watch(
            tracked,
            [{"status": "queued"}] + [{"status": "running"}] * 6 + [{"status": "failed", "error": "boom"}],
        )
        starts = [p for p in pushed if "任务开始执行" in p[1]["data"]]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][0], {"type": "at", "data": "9001"})
        self.assertIn("[自动每日]", starts[0][1]["data"])
        self.assertIn("每日任务", starts[0][1]["data"])
        self.assertIn("执行失败", pushed[-1][1]["data"])

    async def test_elapsed_falls_back_to_first_running_observation_not_submit_time(self) -> None:
        tracked, pushed = self._make_tracked()
        tracked.started_at -= 3600  # submitted an hour ago, waited in queue
        await self._watch(tracked, [{"status": "queued"}, {"status": "running"}, {"status": "completed"}])
        self.assertIn("耗时 0秒", pushed[-1][1]["data"])
        self.assertNotIn("小时", pushed[-1][1]["data"])

    async def test_fast_task_without_observed_start_sends_only_completion_with_backend_elapsed(self) -> None:
        tracked, pushed = self._make_tracked()
        tracked.started_at -= 900
        await self._watch(
            tracked,
            [
                {"status": "queued"},
                {
                    "status": "completed",
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "finished_at": "2026-01-01T00:01:30+00:00",
                },
            ],
        )
        self.assertEqual(len(pushed), 1)
        self.assertIn("耗时 1分30秒", pushed[0][1]["data"])

        tracked2, pushed2 = self._make_tracked()
        tracked2.started_at -= 900
        await self._watch(tracked2, [{"status": "queued"}, {"status": "completed"}])
        self.assertEqual(len(pushed2), 1)
        self.assertIn("耗时 未知", pushed2[0][1]["data"])

    async def test_two_consecutive_tasks_report_independent_durations(self) -> None:
        durations = []
        for end in ("00:02:00", "00:00:30"):
            tracked, pushed = self._make_tracked()
            await self._watch(
                tracked,
                [
                    {"status": "running"},
                    {
                        "status": "completed",
                        "started_at": "2026-01-01T00:00:00+00:00",
                        "finished_at": f"2026-01-01T{end}+00:00",
                    },
                ],
            )
            durations.append(pushed[-1][1]["data"])
        self.assertIn("耗时 2分0秒", durations[0])
        self.assertIn("耗时 30秒", durations[1])

    async def test_completed_task_with_nonfatal_warning_keeps_success_notice_and_appends_warning(self) -> None:
        tracked, pushed = self._make_tracked(is_group=True)
        await self._watch(
            tracked,
            [
                {"status": "running"},
                {
                    "status": "completed",
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "finished_at": "2026-01-01T00:02:15+00:00",
                    "result": {
                        "steps_finished": True,
                        "last_exit_code": 0,
                        "last_result": "completed_with_warnings",
                        "warning": "兑换码未完成；日常准备未完成",
                    },
                },
            ],
        )
        self.assertEqual(len(pushed), 2, pushed)
        done_msg = pushed[-1][1]["data"]
        self.assertIn("✅", done_msg)
        self.assertIn("任务执行完成", done_msg)
        self.assertIn("耗时 2分15秒", done_msg)
        self.assertNotIn("❌", done_msg)
        self.assertNotIn("执行失败", done_msg)
        self.assertIn("⚠️ 部分非致命步骤提示：兑换码未完成；日常准备未完成", done_msg)

        # Fallback to last_warning, collapse whitespace/newlines, and truncate to max 200 chars
        long_warning = "  第一行\n\t" + ("警" * 240)
        tracked2, pushed2 = self._make_tracked(is_group=False)
        await self._watch(
            tracked2,
            [
                {
                    "status": "completed",
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "finished_at": "2026-01-01T00:00:10+00:00",
                    "result": {
                        "last_result": "completed_with_warnings",
                        "warning": "   ",
                        "last_warning": long_warning,
                    },
                },
            ],
        )
        self.assertEqual(len(pushed2), 1)
        done_msg2 = pushed2[0]
        self.assertTrue(done_msg2.startswith("✅"))
        self.assertNotIn("❌", done_msg2)
        lines = done_msg2.splitlines()
        self.assertEqual(len(lines), 2)
        prefix = "⚠️ 部分非致命步骤提示："
        self.assertTrue(lines[1].startswith(prefix))
        warning_text = lines[1][len(prefix) :]
        self.assertLessEqual(len(warning_text), 200)
        self.assertTrue(warning_text.startswith("第一行 "))
        self.assertTrue(warning_text.endswith("…"))

        # Clean completion without warnings omits the warning line
        tracked3, pushed3 = self._make_tracked(is_group=False)
        await self._watch(
            tracked3,
            [
                {
                    "status": "completed",
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "finished_at": "2026-01-01T00:00:05+00:00",
                    "result": {"last_result": "ok", "warning": ""},
                },
            ],
        )
        self.assertEqual(len(pushed3), 1)
        self.assertIn("✅", pushed3[0])
        self.assertNotIn("⚠️", pushed3[0])

    async def test_manual_and_auto_daily_submission_track_start_notices_end_to_end(self) -> None:
        polls: dict[str, int] = {}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            if path == "/api/health":
                return _FakeResponse(200, {"success": True, "data": {"status": "ok"}})
            if path == "/api/queue/tasks" and method == "POST":
                tid = "t_auto_1" if (body or {}).get("source") == "scheduler" else "t_man_1"
                return _FakeResponse(202, {"success": True, "data": {"task": {"task_id": tid}, "position": 2}})
            if path.startswith("/api/queue/tasks/"):
                tid = path.rsplit("/", 1)[-1]
                polls[tid] = polls.get(tid, 0) + 1
                n = polls[tid]
                stamp = {"started_at": "2026-01-01T00:00:00+00:00", "finished_at": "2026-01-01T00:04:10+00:00"}
                if n == 1:
                    return _FakeResponse(200, {"success": True, "data": {"task_id": tid, "status": "queued"}})
                if n == 2:
                    return _FakeResponse(200, {"success": True, "data": {"task_id": tid, "status": "running"}})
                return _FakeResponse(200, {"success": True, "data": {"task_id": tid, "status": "completed", **stamp}})
            return _FakeResponse(200, {"success": True, "data": {}})

        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            bindings.bind_account("okww", "5555", "主号", "okww_5555_main", session_valid=True)
            bindings.set_auto_daily("okww", "5555", "主号", enabled=True)
            mgr = self.session_mod.CGMSessionManager(bindings=bindings, schedules=schedules)
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            manual_msgs: list = []
            auto_msgs: list = []

            async def manual_send(payload):
                manual_msgs.append(payload)

            manual_send.is_group = True  # type: ignore[attr-defined]

            async def auto_send(payload):
                auto_msgs.append(payload)

            auto_send.is_group = False  # type: ignore[attr-defined]

            async def resolver(_gid, _uid, _acc):
                return auto_send

            try:
                with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                    reply = await mgr.start_task(
                        client,
                        game_id="okww",
                        user_id="5555",
                        selector=None,
                        send=manual_send,
                        cmd_prefix="okww",
                        poll_interval=0.01,
                    )
                    self.assertIn("开始执行与执行完成时将自动 @ 通知你", reply)
                    self.assertIn("任务：每日任务", reply)
                    summaries = await mgr.enqueue_auto_daily_game(
                        client,
                        game_id="okww",
                        cmd_prefix="okww",
                        poll_interval=0.01,
                        send_resolver=resolver,
                    )
                    self.assertTrue(summaries[0].startswith("✅"), summaries)
                    bg = [t.bg_task for t in mgr._tracked.values() if t.bg_task is not None]
                    await asyncio.wait_for(asyncio.gather(*bg), timeout=5)
            finally:
                await mgr.shutdown()

        self.assertEqual(len(manual_msgs), 2)
        self.assertEqual(manual_msgs[0][0], {"type": "at", "data": "5555"})
        self.assertIn("任务开始执行", manual_msgs[0][1]["data"])
        self.assertIn("每日任务", manual_msgs[0][1]["data"])
        self.assertIn("耗时 4分10秒", manual_msgs[1][1]["data"])
        self.assertEqual(len(auto_msgs), 2)
        self.assertIsInstance(auto_msgs[0], str)  # private chat -> direct message, no @ segment
        self.assertIn("[自动每日]", auto_msgs[0])
        self.assertIn("任务开始执行", auto_msgs[0])
        self.assertIn("耗时 4分10秒", auto_msgs[1])

    async def test_dual_queue_format_stop_cancel_and_clear_all(self) -> None:
        recorded_calls: list[tuple[str, str, Any]] = []
        dual_snap = {
            "current": {
                "task_id": "t_run_9",
                "game_id": "okww",
                "kind": "run_tasks",
                "status": "running",
                "account_tag": "okww_1111111_a",
                "requester": {"user_id": "1111111", "alias": "鸣潮大号"},
            },
            "waiting": [
                {
                    "task_id": "t_wait_1",
                    "game_id": "bgi",
                    "kind": "run_tasks",
                    "status": "queued",
                    "requester": {"user_id": "2222222", "alias": "原神号"},
                }
            ],
            "login_current": {
                "task_id": "t_login_9",
                "game_id": "m7a",
                "kind": "login_session",
                "status": "running",
                "requester": {"user_id": "3333333", "alias": "星铁号"},
            },
            "login_waiting": [
                {
                    "task_id": "t_login_w1",
                    "game_id": "okef",
                    "kind": "login_session",
                    "status": "queued",
                    "requester": {"user_id": "4444444", "alias": "终末地号"},
                }
            ],
        }
        legacy_snap = {
            "current": dual_snap["current"],
            "waiting": [],
        }
        mode = {"dual": True}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            recorded_calls.append((method, path, body))
            if path == "/api/queue":
                return _FakeResponse(200, {"success": True, "data": dual_snap if mode["dual"] else legacy_snap})
            if path == "/api/queue/stop-current":
                return _FakeResponse(200, {"success": True, "data": {"stopped": True}})
            if path == "/api/queue/clear":
                return _FakeResponse(200, {"success": True, "data": {"cleared": 2}})
            if path.startswith("/api/queue/tasks/") and path.endswith("/cancel"):
                return _FakeResponse(200, {"success": True, "data": {"cancelled": True}})
            return _FakeResponse(200, {"success": True, "data": {}})

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            mgr = self.session_mod.CGMSessionManager(bindings=bindings, schedules=schedules)
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))

            # Dual queue formatting shows BOTH 任务队列 and 登录队列 with QQ masking for non-owner
            text = await mgr.format_queue_text(client, viewer_user_id="3333333", is_owner=False)
            self.assertIn("任务队列", text)
            self.assertIn("登录队列", text)
            self.assertIn("t_run_9", text)
            self.assertIn("t_login_9", text)
            self.assertIn("t_login_w1", text)
            self.assertIn("3333333", text)
            self.assertNotIn("1111111", text)
            self.assertNotIn("4444444", text)

            # Backward compatibility when login_current / login_waiting are absent
            mode["dual"] = False
            legacy_text = await mgr.format_queue_text(client, viewer_user_id="1111111", is_owner=False)
            self.assertNotIn("登录队列", legacy_text)
            self.assertIn("t_run_9", legacy_text)

            # Stopping own active login sends pool="login"
            mode["dual"] = True
            stop_msg = await mgr.stop_current(client, user_id="3333333", user_pm=6)
            self.assertIn("登录会话", stop_msg)
            self.assertIn(("POST", "/api/queue/stop-current", {"pool": "login"}), recorded_calls)

            # Cancelling queued login works across login_waiting
            cancel_msg = await mgr.cancel_queued(client, user_id="4444444", user_pm=6)
            self.assertIn("#t_login_w1", cancel_msg)

            # Clear queue + stop_active sends pool="all" to both /clear and /stop-current
            clear_msg = await mgr.clear_queue(client, user_pm=1, stop_active=True)
            self.assertIn("任务与登录", clear_msg)
            self.assertIn(("POST", "/api/queue/clear", {"pool": "all"}), recorded_calls)
            self.assertIn(("POST", "/api/queue/stop-current", {"pool": "all"}), recorded_calls)

    async def test_per_game_timeout_seconds_propagated_for_manual_and_auto_daily(self) -> None:
        submitted_bodies: list[dict] = []
        counter = {"n": 0}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            if path == "/api/health":
                return _FakeResponse(200, {"success": True, "data": {"status": "ok"}})
            if path == "/api/queue/tasks" and method == "POST":
                counter["n"] += 1
                tid = f"t_to_{counter['n']}"
                submitted_bodies.append(dict(body or {}))
                return _FakeResponse(
                    202,
                    {"success": True, "data": {"task": {"task_id": tid, "status": "queued"}, "position": 1}},
                )
            if path.startswith("/api/queue/tasks/"):
                tid = path.rsplit("/", 1)[-1]
                return _FakeResponse(200, {"success": True, "data": {"task_id": tid, "status": "completed"}})
            return _FakeResponse(200, {"success": True, "data": {}})

        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            bindings.bind_account("okww", "8881", "鸣潮主号", "okww_8881_main", session_valid=True)
            bindings.set_auto_daily("okww", "8881", "鸣潮主号", enabled=True)
            bindings.bind_account("okef", "8881", "终末地主号", "okef_8881_main", session_valid=True)
            bindings.set_auto_daily("okef", "8881", "终末地主号", enabled=True)

            # Custom timeout on okef (25 min -> 1500s), default timeout on okww (30 min -> 1800s)
            schedules.update("okef", {"task_timeout_minutes": 25})
            mgr = self.session_mod.CGMSessionManager(bindings=bindings, schedules=schedules)
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))

            async def _noop_send(_payload):
                return None

            async def _resolver(_gid, _uid, _acc):
                return _noop_send

            try:
                with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                    # 1) Manual run_tasks on okww (default 30 min -> 1800s)
                    await mgr.start_task(
                        client,
                        game_id="okww",
                        user_id="8881",
                        selector=None,
                        send=_noop_send,
                        cmd_prefix="okww",
                        poll_interval=0.01,
                    )
                    # 2) Manual single_task on okef (25 min -> 1500s)
                    await mgr.start_task(
                        client,
                        game_id="okef",
                        user_id="8881",
                        selector=None,
                        send=_noop_send,
                        cmd_prefix="okef",
                        poll_interval=0.01,
                        single_task_name="DailyTask",
                    )
                    # 3) Auto-daily on okww (30 min -> 1800s)
                    await mgr.enqueue_auto_daily_game(
                        client,
                        game_id="okww",
                        cmd_prefix="okww",
                        poll_interval=0.01,
                        send_resolver=_resolver,
                    )
                    # 4) Auto-daily on okef (25 min -> 1500s)
                    await mgr.enqueue_auto_daily_game(
                        client,
                        game_id="okef",
                        cmd_prefix="okef",
                        poll_interval=0.01,
                        send_resolver=_resolver,
                    )
                    bg = [t.bg_task for t in mgr._tracked.values() if t.bg_task is not None]
                    await asyncio.wait_for(asyncio.gather(*bg), timeout=5)
            finally:
                await mgr.shutdown()

            okww_expected = schedules.get("okww").task_timeout_minutes * 60
            okef_expected = schedules.get("okef").task_timeout_minutes * 60

        self.assertEqual(len(submitted_bodies), 4)
        self.assertEqual(submitted_bodies[0]["game_id"], "okww")
        self.assertEqual(submitted_bodies[0]["source"], "cloudgameuid")
        self.assertEqual(submitted_bodies[0]["timeout_sec"], okww_expected)
        self.assertEqual(submitted_bodies[0]["timeout_sec"], 1800)

        self.assertEqual(submitted_bodies[1]["game_id"], "okef")
        self.assertEqual(submitted_bodies[1]["kind"], "single_task")
        self.assertEqual(submitted_bodies[1]["timeout_sec"], okef_expected)
        self.assertEqual(submitted_bodies[1]["timeout_sec"], 1500)

        self.assertEqual(submitted_bodies[2]["game_id"], "okww")
        self.assertEqual(submitted_bodies[2]["source"], "scheduler")
        self.assertEqual(submitted_bodies[2]["timeout_sec"], okww_expected)
        self.assertEqual(submitted_bodies[2]["timeout_sec"], 1800)

        self.assertEqual(submitted_bodies[3]["game_id"], "okef")
        self.assertEqual(submitted_bodies[3]["source"], "scheduler")
        self.assertEqual(submitted_bodies[3]["timeout_sec"], okef_expected)
        self.assertEqual(submitted_bodies[3]["timeout_sec"], 1500)

    async def test_manager_self_update_client_methods(self) -> None:
        recorded: list[tuple[str, str, Any]] = []
        busy_mode = {"busy": False}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            recorded.append((method, path, body))
            if path == "/api/manager/update/status" and method == "GET":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "current_version": "1.3.0",
                            "current_sha": "aaa111222333444",
                            "remote_sha": "bbb555666777888",
                            "update_available": True,
                            "mode": "docker_overlay",
                            "active_job": None,
                        },
                    },
                )
            if path == "/api/manager/update/check" and method == "POST":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "发现新版本",
                        "data": {
                            "current_version": "1.3.0",
                            "current_sha": "aaa111222333444",
                            "remote_sha": "ccc999888777666",
                            "update_available": True,
                            "commits": [{"sha": "ccc999888777", "message": "feat: test"}],
                        },
                    },
                )
            if path == "/api/manager/update/apply" and method == "POST":
                if busy_mode["busy"]:
                    return _FakeResponse(
                        409,
                        {"success": False, "code": "QUEUE_BUSY", "message": "任务队列正在执行"},
                    )
                return _FakeResponse(
                    202,
                    {
                        "success": True,
                        "data": {
                            "job_id": "selfupd001",
                            "game_id": "cloudgame-manager",
                            "action": "self_update",
                            "status": "pending",
                            "progress": 0,
                        },
                    },
                )
            return _FakeResponse(404, {"success": False, "message": "not found"})

        client = self.client_mod.CloudGameManagerClient(
            "http://127.0.0.1:15080",
            access_token="tok-upd",
            http_client=_FakeAsyncClient(handler),
        )
        st = await client.get_manager_update_status()
        self.assertEqual(st["current_version"], "1.3.0")
        self.assertTrue(st["update_available"])

        chk = await client.check_manager_update()
        self.assertEqual(chk["remote_sha"], "ccc999888777666")
        self.assertEqual(len(chk["commits"]), 1)

        job = await client.apply_manager_update(restart=True, force=False, update_webui=True)
        self.assertEqual(job["job_id"], "selfupd001")
        self.assertEqual(
            recorded,
            [
                ("GET", "/api/manager/update/status", None),
                ("POST", "/api/manager/update/check", {}),
                ("POST", "/api/manager/update/apply", {"restart": True, "force": False, "update_webui": True}),
            ],
        )

        busy_mode["busy"] = True
        with self.assertRaises(self.client_mod.CGMClientError) as ctx:
            await client.apply_manager_update()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "QUEUE_BUSY")

    async def test_oknte_wanmei_sms_client_and_400_payload_unwrap(self) -> None:
        self.assertEqual(
            self.schedules_mod.DEFAULT_GAME_METADATA["oknte"]["login_modes"],
            ["wanmei_sms"],
        )
        calls: list[tuple[str, str, Any]] = []
        fail_flags = {"sms": False, "submit": False}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            calls.append((method, path, body))
            if path == "/api/games/oknte/api/cloudgame/login/wanmei/prepare":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "ok": True,
                            "session_id": "wm_s1",
                            "app_id": "20047",
                            "cap_ticket": "tk_abc",
                            "area_codes": [{"areaCodeId": 1, "areaName": "中国大陆", "areaCode": "86"}],
                            "captcha_script_url": "https://cstatic.games.wanmei.com/captchas/ai/js/wanmeiCaptcha.min.js",
                        },
                    },
                )
            if path == "/api/games/oknte/api/cloudgame/login/wanmei/sms/send":
                if fail_flags["sms"]:
                    return _FakeResponse(
                        400,
                        {
                            "success": False,
                            "message": "滑块票据已过期",
                            "data": {"ok": False, "need_refresh_captcha": True, "session_id": "wm_s1"},
                        },
                    )
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "短信已发送",
                        "data": {"ok": True, "session_id": "wm_s1", "phone_masked": "138****0000", "sms_countdown": 60},
                    },
                )
            if path == "/api/games/oknte/api/cloudgame/login/wanmei/submit":
                if fail_flags["submit"]:
                    return _FakeResponse(
                        400,
                        {
                            "success": False,
                            "message": "短信验证码错误",
                            "data": {"ok": False, "logged_in": False, "need_refresh_captcha": True},
                        },
                    )
                return _FakeResponse(
                    200,
                    {"success": True, "message": "登录成功", "data": {"ok": True, "logged_in": True}},
                )
            if path == "/api/games/oknte/api/cloudgame/login/captcha/interact":
                return _FakeResponse(
                    400,
                    {
                        "success": False,
                        "message": "滑块验证未通过，请重试",
                        "data": {"ok": False, "captcha_required": True, "captcha": {"active": True, "type": "slider"}},
                    },
                )
            return _FakeResponse(404, {"success": False, "message": "not found"})

        client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
        prep = await client.login_wanmei_prepare("oknte", session_id="wm_0")
        self.assertEqual(prep["data"]["cap_ticket"], "tk_abc")

        fail_flags["sms"] = True
        sms_fail = await client.login_wanmei_sms_send(
            "oknte",
            session_id="wm_s1",
            phone="13800138000",
            cap_ticket="tk_abc",
            sec_code="sec_1",
            area_code_id=1,
            app_id="20047",
        )
        self.assertFalse(sms_fail["success"])
        self.assertTrue(sms_fail["data"]["need_refresh_captcha"])

        fail_flags["sms"] = False
        sms_ok = await client.login_wanmei_sms_send(
            "oknte",
            session_id="wm_s1",
            phone="13800138000",
            cap_ticket="tk_abc",
            sec_code="sec_2",
        )
        self.assertTrue(sms_ok["success"])
        self.assertEqual(sms_ok["data"]["sms_countdown"], 60)

        fail_flags["submit"] = True
        sub_fail = await client.login_wanmei_submit(
            "oknte",
            session_id="wm_s1",
            phone="13800138000",
            sms_code="000000",
            cap_ticket="tk_abc",
            sec_code="sec_2",
            account_tag="oknte_1001_main",
        )
        self.assertFalse(sub_fail["success"])
        self.assertTrue(sub_fail["data"]["need_refresh_captcha"])

        fail_flags["submit"] = False
        sub_ok = await client.login_wanmei_submit(
            "oknte",
            session_id="wm_s1",
            phone="13800138000",
            sms_code="123456",
            cap_ticket="tk_abc",
            sec_code="sec_3",
            account_tag="oknte_1001_main",
            area_code_id=1,
            app_id="20047",
            auto_start=True,
        )
        self.assertTrue(sub_ok["data"]["logged_in"])
        self.assertEqual(calls[-1][2]["account_tag"], "oknte_1001_main")
        self.assertTrue(calls[-1][2]["auto_start"])

        cap_res = await client.login_captcha_interact("oknte", "slide", {"distance_ratio": 0.55}, wait_after=2.0)
        self.assertFalse(cap_res["success"])
        self.assertEqual(cap_res["data"]["captcha"]["type"], "slider")

    def test_okww_build_task_payload_preserves_weekly_garden_and_garden_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            mgr = self.session_mod.CGMSessionManager(bindings=bindings, schedules=schedules)

            # 1) Empty user overrides do NOT force Additional Tasks to [] (upstream okww defaults preserved)
            acc_empty = bindings.bind_account("okww", "1001", "主号", "okww_1001_main", session_valid=True)
            kind, payload, _ = mgr.build_task_payload("okww", acc_empty, default_tasks=["DailyTask"])
            self.assertEqual(kind, "run_tasks")
            self.assertEqual(payload["tasks"], ["DailyTask"])
            self.assertNotIn("task_config_overrides", payload)

            # 2) single_task DailyTask with account=None also does NOT inject forced [] override
            kind_s, payload_s, _ = mgr.build_task_payload(
                "okww", None, default_tasks=["DailyTask"], single_task_name="DailyTask"
            )
            self.assertEqual(kind_s, "single_task")
            self.assertNotIn("task_config_overrides", payload_s)

            # 3) User override containing Check Weekly Garden preserves Check Weekly Garden alongside other items
            acc_empty.tasks = ["DailyTask", "GardenTask"]
            acc_empty.task_configs = {
                "DailyTask": {
                    "Additional Tasks to Run After Daily Task": [
                        "Check Weekly Garden",
                        "Auto Farm all Nightmare Nest",
                    ]
                },
                "GardenTask": {"Enable": True},
            }
            _, payload_keep, _ = mgr.build_task_payload("okww", acc_empty, default_tasks=["DailyTask"])
            self.assertEqual(payload_keep["tasks"], ["DailyTask", "GardenTask"])
            self.assertEqual(
                payload_keep["task_config_overrides"]["DailyTask"]["Additional Tasks to Run After Daily Task"],
                ["Check Weekly Garden", "Auto Farm all Nightmare Nest"],
            )
            self.assertEqual(payload_keep["task_config_overrides"]["GardenTask"], {"Enable": True})

            # 4) Single-task Chinese alias 自动周常乐园 resolves to GardenTask and forwards GardenTask overrides
            kind_g, payload_g, _ = mgr.build_task_payload(
                "okww", acc_empty, default_tasks=["DailyTask"], single_task_name="自动周常乐园"
            )
            self.assertEqual(kind_g, "single_task")
            self.assertEqual(payload_g["task"], "GardenTask")
            self.assertEqual(payload_g["task_config_overrides"], {"GardenTask": {"Enable": True}})

            # 5) Non-DailyTask single task and non-okww games unaffected
            acc_clean = bindings.bind_account("okww", "1002", "小号", "okww_1002_alt", session_valid=True)
            _, payload_echo, _ = mgr.build_task_payload(
                "okww", acc_clean, default_tasks=["DailyTask"], single_task_name="FarmEchoTask"
            )
            self.assertNotIn("task_config_overrides", payload_echo)

            acc_m7a = bindings.bind_account("m7a", "1002", "星铁", "m7a_1002_main", session_valid=True)
            _, payload_m7a, _ = mgr.build_task_payload("m7a", acc_m7a, default_tasks=["main"])
            self.assertNotIn("task_config_overrides", payload_m7a)

    def test_format_cloud_quota_summary_variants(self) -> None:
        fmt = self.session_mod.format_cloud_quota_summary
        self.assertEqual(fmt(None), "")
        self.assertEqual(fmt({"checked": False, "has_pass": True, "pass_days_left": 10}), "")
        self.assertEqual(
            fmt(
                {
                    "checked": True,
                    "has_pass": True,
                    "pass_name": "畅玩卡",
                    "pass_days_left": 18,
                    "remaining_minutes": 125,
                    "remaining_text": "2小时5分钟",
                }
            ),
            "🎫 畅玩卡：剩余 18 天 | ⏱️ 可用时长：2小时5分钟",
        )
        self.assertEqual(
            fmt({"checked": True, "has_pass": False, "remaining_minutes": 45}),
            "🎫 畅玩卡：未开通 | ⏱️ 可用时长：45分钟",
        )
        self.assertEqual(
            fmt({"checked": True, "has_pass": True, "pass_days_left": None, "remaining_minutes": None}),
            "🎫 畅玩卡：有效",
        )

    async def test_task_start_notice_includes_live_cloud_quota_cached_fallback_and_no_playtime_stop(self) -> None:
        from unittest.mock import patch

        class _FakeClient:
            def __init__(self, seq):
                self.seq = list(seq)

            async def get_task(self, _task_id):
                return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]

        with tempfile.TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "b.json"
            bindings = self.bindings_mod.CGMBindingStore(bpath)
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            bindings.bind_account("okww", "9001", "主号", "okww_9001_main", session_valid=True)

            # 1) Live cloud_quota arrives on second executing poll -> start notice includes live pass + playtime & persists
            mgr = self.session_mod.CGMSessionManager(bindings=bindings, schedules=schedules, quota_grace_seconds=12.0)
            tracked, pushed = self._make_tracked(is_group=True, is_auto=True)
            live_quota = {
                "supported": True,
                "checked": True,
                "has_pass": True,
                "pass_name": "畅玩卡",
                "pass_days_left": 18,
                "remaining_minutes": 125,
                "remaining_text": "2小时5分钟",
                "can_play": True,
                "exhausted": False,
            }
            with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                await asyncio.wait_for(
                    mgr._watch_execution_task(
                        _FakeClient(
                            [
                                {"status": "preparing"},
                                {"status": "running", "result": {"cloud_quota": live_quota}},
                                {
                                    "status": "completed",
                                    "started_at": "2026-01-01T00:00:00+00:00",
                                    "finished_at": "2026-01-01T00:01:00+00:00",
                                },
                            ]
                        ),
                        tracked,
                        poll_interval=0.01,
                    ),
                    timeout=5,
                )
            self.assertEqual(len(pushed), 2, pushed)
            self.assertEqual(pushed[0][0], {"type": "at", "data": "9001"})
            self.assertIn("任务开始执行", pushed[0][1]["data"])
            self.assertIn("🎫 畅玩卡：剩余 18 天 | ⏱️ 可用时长：2小时5分钟", pushed[0][1]["data"])
            self.assertIn("任务执行完成", pushed[1][1]["data"])
            saved_acc = self.bindings_mod.CGMBindingStore(bpath).resolve_account("okww", "9001", "okww_9001_main")
            assert saved_acc is not None
            self.assertEqual(saved_acc.last_cloud_quota.get("pass_days_left"), 18)

            # 2) Grace window elapses without live cloud_quota -> falls back to cached last_cloud_quota during running
            bindings.update_cloud_quota(
                "okww",
                "9001",
                "主号",
                {"checked": True, "has_pass": False, "remaining_minutes": 45, "exhausted": False},
            )
            tracked2, pushed2 = self._make_tracked(is_group=True, is_auto=False)
            with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                await asyncio.wait_for(
                    mgr._watch_execution_task(
                        _FakeClient(
                            [
                                {"status": "running"},
                                {
                                    "status": "completed",
                                    "started_at": "2026-01-01T00:00:00+00:00",
                                    "finished_at": "2026-01-01T00:00:30+00:00",
                                },
                            ]
                        ),
                        tracked2,
                        poll_interval=0.01,
                        quota_grace_seconds=0.0,
                    ),
                    timeout=5,
                )
            self.assertEqual(len(pushed2), 2, pushed2)
            self.assertIn("🎫 畅玩卡：未开通 | ⏱️ 可用时长：45分钟", pushed2[0][1]["data"])

            # 3) no_playtime early abort during grace window skips start notice & sends clean ⏹️ stop notice (keeps session_valid!)
            exhausted_quota = {
                "supported": True,
                "checked": True,
                "has_pass": False,
                "pass_name": "畅玩卡",
                "remaining_minutes": 0,
                "remaining_text": "0分钟",
                "can_play": False,
                "exhausted": True,
            }
            tracked3, pushed3 = self._make_tracked(is_group=True, is_auto=True)
            with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                await asyncio.wait_for(
                    mgr._watch_execution_task(
                        _FakeClient(
                            [
                                {"status": "preparing"},
                                {"status": "running", "result": {"cloud_quota": exhausted_quota}},
                                {
                                    "status": "failed",
                                    "error": "无可用云游戏时长",
                                    "result": {
                                        "stop_reason": "no_playtime",
                                        "last_result": "no_playtime",
                                        "cloud_quota": exhausted_quota,
                                    },
                                },
                            ]
                        ),
                        tracked3,
                        poll_interval=0.01,
                        quota_grace_seconds=12.0,
                    ),
                    timeout=5,
                )
            self.assertEqual(len(pushed3), 1, pushed3)  # NO misleading start notice!
            self.assertEqual(pushed3[0][0], {"type": "at", "data": "9001"})
            stop_text = pushed3[0][1]["data"]
            self.assertIn("⏹️ [自动每日] [云·鸣潮] 账号【主号】已自动停止：当前无畅玩卡且无可用游戏时长，请补充时长后再试。", stop_text)
            self.assertIn("🎫 畅玩卡：未开通 | ⏱️ 可用时长：0分钟", stop_text)
            self.assertNotIn("任务开始执行", stop_text)
            acc_after_stop = bindings.resolve_account("okww", "9001", "okww_9001_main")
            assert acc_after_stop is not None
            self.assertTrue(acc_after_stop.session_valid)
            self.assertTrue(acc_after_stop.last_cloud_quota.get("exhausted"))

    async def test_single_task_chinese_alias_resolves_canonical_key_and_override(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            cache = self.schedules_mod.CGMSchemaCacheStore(Path(tmp) / "c.json")
            mgr = self.session_mod.CGMSessionManager(
                bindings=bindings,
                schedules=schedules,
                schema_cache=cache,
            )

            acc = bindings.bind_account("oknte", "7771", "异环主号", "oknte_7771_main", session_valid=True)
            ordered_targets = ["Good Boy Stamp", "Good Boy Stamp", "Eternal Memory"]
            acc, _ = bindings.update_task_profile(
                "oknte",
                "7771",
                "oknte_7771_main",
                tasks=["DailyRoutineTask", "AnomalyPilgrimage"],
                task_configs={
                    "DailyRoutineTask": {
                        "Routine Items": [{"id": "coffee", "enabled": True}],
                        "Exit After Task": False,
                    },
                    "AnomalyPilgrimage": {
                        "目标": ordered_targets,
                        "每周开始运行日": "周五",
                        "轮换起始日期": "2026-12-14",
                    },
                },
            )
            assert acc is not None

            # 1) Chinese display alias "异象巡礼" resolves to canonical "AnomalyPilgrimage"
            #    and injects ONLY AnomalyPilgrimage's override (not DailyRoutineTask's!)
            kind_zh, payload_zh, desc_zh = mgr.build_task_payload(
                "oknte",
                acc,
                default_tasks=["DailyRoutineTask"],
                single_task_name="异象巡礼",
            )
            self.assertEqual(kind_zh, "single_task")
            self.assertEqual(payload_zh["task"], "AnomalyPilgrimage")
            self.assertEqual(desc_zh, "单任务【异象巡礼】")
            self.assertEqual(
                payload_zh["task_config_overrides"],
                {
                    "AnomalyPilgrimage": {
                        "目标": ordered_targets,
                        "每周开始运行日": "周五",
                        "轮换起始日期": "2026-12-14",
                    }
                },
            )

            # 2) Direct canonical name and case-insensitive key match identically
            kind_en, payload_en, desc_en = mgr.build_task_payload(
                "oknte",
                acc,
                default_tasks=["DailyRoutineTask"],
                single_task_name="AnomalyPilgrimage",
            )
            self.assertEqual((kind_en, payload_en, desc_en), (kind_zh, payload_zh, desc_zh))

            kind_ci, payload_ci, _ = mgr.build_task_payload(
                "oknte",
                acc,
                default_tasks=["DailyRoutineTask"],
                single_task_name="anomalypilgrimage",
            )
            self.assertEqual(kind_ci, "single_task")
            self.assertEqual(payload_ci["task"], "AnomalyPilgrimage")
            self.assertEqual(payload_ci["task_config_overrides"], payload_zh["task_config_overrides"])

            # 3) okww Chinese aliases "每日任务" / "自动周常乐园" resolve to canonical keys without stripping weekly garden
            okww_acc = bindings.bind_account("okww", "7771", "鸣潮主号", "okww_7771_main", session_valid=True)
            _, okww_payload, _ = mgr.build_task_payload(
                "okww",
                okww_acc,
                default_tasks=["DailyTask"],
                single_task_name="每日任务",
            )
            self.assertEqual(okww_payload["task"], "DailyTask")
            self.assertNotIn("task_config_overrides", okww_payload)
            _, garden_payload, _ = mgr.build_task_payload(
                "okww",
                okww_acc,
                default_tasks=["DailyTask"],
                single_task_name="自动周常乐园",
            )
            self.assertEqual(garden_payload["task"], "GardenTask")

            # 4) start_task with live catalog resolves non-fallback Chinese task names too
            submitted: list[dict[str, Any]] = []
            list_calls: list[str] = []

            class _FakeSingleClient:
                async def list_game_tasks(self, game_id: str, *, auto_wake: bool = False) -> dict[str, Any]:
                    list_calls.append(game_id)
                    return {
                        "tasks": [
                            {"class_name": "AnomalyPilgrimage", "name": "异象巡礼"},
                            {"class_name": "AnomalyHunter", "name": "异象追猎"},
                            {"class_name": "FishingTask", "name": "自动钓鱼"},
                        ]
                    }

                async def submit_task(self, **kwargs: Any) -> dict[str, Any]:
                    submitted.append(kwargs)
                    return {"task": {"task_id": f"single_{len(submitted)}"}, "position": 1}

                async def get_task(self, task_id: str) -> dict[str, Any]:
                    return {"task_id": task_id, "status": "completed"}

            async def _noop_send(_msg: Any) -> None:
                return None

            try:
                with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                    # "异象巡礼" and "异象追猎" resolve immediately via _FALLBACK_TASK_LABELS_ZH (no live catalog roundtrip needed)
                    reply_ap = await mgr.start_task(
                        _FakeSingleClient(),  # type: ignore[arg-type]
                        game_id="oknte",
                        user_id="7771",
                        selector=None,
                        send=_noop_send,
                        cmd_prefix="oknte",
                        poll_interval=0.01,
                        single_task_name="异象巡礼",
                    )
                    self.assertIn("任务：异象巡礼", reply_ap)
                    self.assertEqual(list_calls, [])

                    reply_ah = await mgr.start_task(
                        _FakeSingleClient(),  # type: ignore[arg-type]
                        game_id="oknte",
                        user_id="7771",
                        selector=None,
                        send=_noop_send,
                        cmd_prefix="oknte",
                        poll_interval=0.01,
                        single_task_name="异象追猎",
                    )
                    self.assertIn("任务：异象追猎", reply_ah)
                    self.assertEqual(list_calls, [])

                    # "自动钓鱼" is not in static fallback -> falls back to live catalog lookup
                    reply_fish = await mgr.start_task(
                        _FakeSingleClient(),  # type: ignore[arg-type]
                        game_id="oknte",
                        user_id="7771",
                        selector=None,
                        send=_noop_send,
                        cmd_prefix="oknte",
                        poll_interval=0.01,
                        single_task_name="自动钓鱼",
                    )
                    self.assertIn("任务：自动钓鱼", reply_fish)
                    self.assertEqual(list_calls, ["oknte"])

                    bg = [t.bg_task for t in mgr._tracked.values() if t.bg_task is not None]
                    await asyncio.wait_for(asyncio.gather(*bg), timeout=5)
            finally:
                await mgr.shutdown()

            self.assertEqual(len(submitted), 3)
            self.assertEqual(submitted[0]["payload"]["task"], "AnomalyPilgrimage")
            self.assertEqual(
                submitted[0]["payload"]["task_config_overrides"],
                {
                    "AnomalyPilgrimage": {
                        "目标": ordered_targets,
                        "每周开始运行日": "周五",
                        "轮换起始日期": "2026-12-14",
                    }
                },
            )
            self.assertEqual(submitted[1]["payload"]["task"], "AnomalyHunter")
            self.assertEqual(submitted[2]["payload"]["task"], "FishingTask")

    async def test_oknte_start_web_login_skips_browser_login_open(self) -> None:
        called_paths: list[str] = []

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = method, body, params, headers
            called_paths.append(path)
            if path == "/api/queue/tasks" and method == "POST":
                return _FakeResponse(
                    202,
                    {"success": True, "data": {"task": {"task_id": "t_nte_login_1", "status": "running"}, "position": 1}},
                )
            if path == "/api/queue/tasks/t_nte_login_1":
                return _FakeResponse(200, {"success": True, "data": {"task_id": "t_nte_login_1", "status": "running"}})
            if path.endswith("/api/cloudgame/start"):
                return _FakeResponse(200, {"success": True, "data": {"ok": True}})
            if path.endswith("/api/cloudgame/login/status"):
                return _FakeResponse(200, {"success": True, "data": {"ok": True, "logged_in": False}})
            if path.endswith("/api/cloudgame/login/open"):
                return _FakeResponse(200, {"success": True, "data": {"ok": True}})
            return _FakeResponse(200, {"success": True, "data": {"ok": True}})

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "bindings.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "schedules.json")
            login_store = self.user_web_mod.UnifiedLoginSessionStore()
            mgr = self.session_mod.CGMSessionManager(
                bindings=bindings,
                schedules=schedules,
                login_store=login_store,
            )
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))

            async def _noop_send(msg: Any) -> None:
                _ = msg

            try:
                reply = await mgr.start_web_login(
                    client,
                    game_id="oknte",
                    user_id="991122",
                    requested_alias=None,
                    send=_noop_send,
                    cmd_prefix="oknte",
                    public_base_url="https://bot.example.com",
                    login_ttl=120.0,
                    is_group=False,
                    poll_interval=60.0,
                )
                self.assertIn("https://bot.example.com/api/cloudgameuid/u/login/", str(reply))
                self.assertTrue(any(p.endswith("/api/cloudgame/start") for p in called_paths))
                self.assertTrue(any(p.endswith("/api/cloudgame/login/status") for p in called_paths))
                self.assertFalse(any(p.endswith("/api/cloudgame/login/open") for p in called_paths))
            finally:
                await mgr.shutdown()

    async def test_game_config_and_native_status_client_methods(self) -> None:
        recorded: list[tuple[str, str, Any]] = []

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = params, headers
            recorded.append((method, path, body))
            if path == "/api/native/status" and method == "GET":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "available": True,
                            "running": False,
                            "healthy": False,
                            "port": 9225,
                            "binary_path": "/usr/local/bin/cgm-webrtc",
                        },
                    },
                )
            if path == "/api/manager/games/okww/config" and method == "GET":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "game_id": "okww",
                            "installed": True,
                            "port": 15074,
                            "transport_mode": "browser",
                        },
                    },
                )
            if path == "/api/manager/games/okww/config" and method == "PUT":
                mode = (body or {}).get("transport_mode")
                if mode not in ("browser", "native"):
                    return _FakeResponse(
                        400,
                        {"success": False, "message": f"不支持的云游戏传输模式 '{mode}'"},
                    )
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "已保存实例配置并自动重启游戏后端使新传输模式生效",
                        "data": {
                            "game_id": "okww",
                            "installed": True,
                            "port": 15074,
                            "transport_mode": mode,
                        },
                    },
                )
            return _FakeResponse(404, {"success": False, "message": "not found"})

        client = self.client_mod.CloudGameManagerClient(
            "http://127.0.0.1:15080",
            access_token="tok-transport",
            http_client=_FakeAsyncClient(handler),
        )

        native_st = await client.get_native_status()
        self.assertTrue(native_st["available"])
        self.assertEqual(native_st["port"], 9225)

        cfg = await client.get_game_config("OKWW")
        self.assertEqual(cfg["transport_mode"], "browser")

        saved, msg = await client.update_game_config("OKWW", {"transport_mode": "native"})
        self.assertEqual(saved["transport_mode"], "native")
        self.assertIn("自动重启", msg)

        with self.assertRaises(self.client_mod.CGMClientError) as ctx:
            await client.update_game_config("okww", {"transport_mode": "invalid"})
        self.assertEqual(ctx.exception.status_code, 400)

        self.assertEqual(
            recorded,
            [
                ("GET", "/api/native/status", None),
                ("GET", "/api/manager/games/okww/config", None),
                ("PUT", "/api/manager/games/okww/config", {"transport_mode": "native"}),
                ("PUT", "/api/manager/games/okww/config", {"transport_mode": "invalid"}),
            ],
        )

    async def test_start_task_and_auto_daily_deduplicate_existing_queue_entries(self) -> None:
        from unittest.mock import patch

        queue_state: dict[str, Any] = {
            "current": None,
            "waiting": [],
            "login_current": None,
            "login_waiting": [],
        }
        submitted: list[dict[str, Any]] = []
        fail_queue_snapshot = False
        hold_submit_event: asyncio.Event | None = None
        submit_entered_event: asyncio.Event | None = None

        class _FakeDedupClient:
            async def health(self) -> dict[str, Any]:
                return {"ok": True}

            async def get_queue_snapshot(self, *, history_limit: int = 20) -> dict[str, Any]:
                _ = history_limit
                if fail_queue_snapshot:
                    raise self.client_mod_err("queue unreachable")
                return {
                    "current": queue_state["current"],
                    "waiting": list(queue_state["waiting"]),
                    "login_current": queue_state["login_current"],
                    "login_waiting": list(queue_state["login_waiting"]),
                }

            async def submit_task(self, **kwargs: Any) -> dict[str, Any]:
                if submit_entered_event is not None:
                    submit_entered_event.set()
                if hold_submit_event is not None:
                    await hold_submit_event.wait()
                submitted.append(kwargs)
                tid = f"q_{len(submitted)}"
                task_item = {
                    "task_id": tid,
                    "game_id": kwargs["game_id"],
                    "kind": kwargs["kind"],
                    "account_tag": kwargs["account_tag"],
                    "requester": kwargs.get("requester") or {},
                    "status": "queued",
                }
                if queue_state["current"] is None:
                    task_item["status"] = "running"
                    queue_state["current"] = task_item
                    pos = 1
                else:
                    queue_state["waiting"].append(task_item)
                    pos = len(queue_state["waiting"]) + 1
                return {"task": task_item, "position": pos}

            async def get_task(self, task_id: str) -> dict[str, Any]:
                # Keep tasks alive until shutdown() cancels background watchers
                return {"task_id": task_id, "status": "queued"}

        client = _FakeDedupClient()
        client.client_mod_err = self.client_mod.CGMClientError

        async def _noop_send(_msg: Any) -> None:
            return None

        async def _resolver(_gid: str, _uid: str, _acc: Any):
            return _noop_send

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            bindings.bind_account("okww", "1001", "主号", "okww_1001_main", session_valid=True)
            bindings.bind_account("okww", "1001", "小号", "okww_1001_alt", session_valid=True, set_active=False)
            bindings.bind_account("okef", "1001", "终末地号", "okef_1001_main", session_valid=True)
            bindings.bind_account("okww", "2002", "他人号", "okww_2002_main", session_valid=True)
            bindings.set_auto_daily("okww", "1001", "主号", enabled=True)
            bindings.set_auto_daily("okww", "1001", "小号", enabled=True)

            mgr = self.session_mod.CGMSessionManager(bindings=bindings, schedules=schedules)

            try:
                # 0) Login session for (okww, 1001) does NOT block execution task submission
                queue_state["login_current"] = {
                    "task_id": "login_1",
                    "game_id": "okww",
                    "kind": "login_session",
                    "account_tag": "okww_1001_main",
                    "requester": {"user_id": "1001", "alias": "主号"},
                    "status": "running",
                }
                r1 = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okww",
                    user_id="1001",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okww",
                    poll_interval=60.0,
                )
                self.assertIn("已提交", r1)
                self.assertEqual(len(submitted), 1)

                # 1) Same user + same game already RUNNING -> blocked with running notice
                r_dup_running = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okww",
                    user_id="1001",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okww",
                    poll_interval=60.0,
                )
                self.assertIn("正在执行中", r_dup_running)
                self.assertIn("#q_1", r_dup_running)
                self.assertIn("不再重复加入队列", r_dup_running)
                self.assertEqual(len(submitted), 1)

                # 2) Same user + same game single_task while already in queue -> also blocked
                r_dup_single = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okww",
                    user_id="1001",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okww",
                    poll_interval=60.0,
                    single_task_name="DailyTask",
                )
                self.assertIn("正在执行中", r_dup_single)
                self.assertEqual(len(submitted), 1)

                # 3) Different user + same game -> allowed (goes into waiting queue pos 1)
                r_other_user = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okww",
                    user_id="2002",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okww",
                    poll_interval=60.0,
                )
                self.assertIn("已提交", r_other_user)
                self.assertEqual(len(submitted), 2)

                # 4) Different user repeats while WAITING -> blocked with waiting position & cancel hint
                r_dup_waiting = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okww",
                    user_id="2002",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okww",
                    poll_interval=60.0,
                )
                self.assertIn("已在等待队列中", r_dup_waiting)
                self.assertIn("排队第 1 位", r_dup_waiting)
                self.assertIn("#q_2", r_dup_waiting)
                self.assertIn("okww取消 #q_2", r_dup_waiting)
                self.assertEqual(len(submitted), 2)

                # 5) Same user + DIFFERENT game (okef) -> allowed!
                r_other_game = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okef",
                    user_id="1001",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okef",
                    poll_interval=60.0,
                )
                self.assertIn("已提交", r_other_game)
                self.assertEqual(len(submitted), 3)

                # 6) Fallback to local _tracked when get_queue_snapshot raises CGMClientError
                fail_queue_snapshot = True
                r_fallback = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okef",
                    user_id="1001",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okef",
                    poll_interval=60.0,
                )
                self.assertIn("已在等待队列中", r_fallback)
                self.assertIn("#q_3", r_fallback)
                self.assertEqual(len(submitted), 3)
                fail_queue_snapshot = False

                # 7) enqueue_auto_daily_game skips account already in queue (主号) but still queues distinct alt (小号)
                summaries = await mgr.enqueue_auto_daily_game(
                    client,  # type: ignore[arg-type]
                    game_id="okww",
                    cmd_prefix="okww",
                    poll_interval=60.0,
                    send_resolver=_resolver,
                )
                self.assertEqual(len(summaries), 2)
                self.assertIn("跳过重复入队", summaries[0])
                self.assertIn("#q_1", summaries[0])
                self.assertIn("小号 -> #q_4", summaries[1])
                self.assertEqual(len(submitted), 4)

                # 8) Concurrent double-submit race for fresh (okef, 2002) -> only 1 submit_task executes
                bindings.bind_account("okef", "2002", "终末地他人", "okef_2002_main", session_valid=True)
                hold_submit_event = asyncio.Event()
                submit_entered_event = asyncio.Event()

                t_first = asyncio.create_task(
                    mgr.start_task(
                        client,  # type: ignore[arg-type]
                        game_id="okef",
                        user_id="2002",
                        selector=None,
                        send=_noop_send,
                        cmd_prefix="okef",
                        poll_interval=60.0,
                    )
                )
                await submit_entered_event.wait()
                r_race = await mgr.start_task(
                    client,  # type: ignore[arg-type]
                    game_id="okef",
                    user_id="2002",
                    selector=None,
                    send=_noop_send,
                    cmd_prefix="okef",
                    poll_interval=60.0,
                )
                self.assertIn("正在提交入队中", r_race)
                hold_submit_event.set()
                r_first = await t_first
                self.assertIn("已提交", r_first)
                self.assertEqual(len(submitted), 5)
            finally:
                with patch.object(self.session_mod.asyncio, "sleep", self._fast_sleep()):
                    await mgr.shutdown()

    async def test_task_start_notifications_use_chinese_names_across_all_games(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            schema_cache = self.schedules_mod.CGMSchemaCacheStore(Path(tmp) / "c.json")
            schema_cache.set(
                "zzz",
                {
                    "tasks": [
                        {"id": "random_play", "name": "录像店营业"},
                        {"id": "custom_event", "name": "限时活动"},
                    ]
                },
            )
            mgr = self.session_mod.CGMSessionManager(
                bindings=bindings,
                schedules=schedules,
                schema_cache=schema_cache,
            )

            cases = [
                ("okww", ["DailyTask", "FarmEchoTask", "GardenTask"], "每日任务、刷声骸、自动周常乐园"),
                ("m7a", ["main", "power", "divergent", "currencywars"], "完整运行、清体力、差分宇宙、货币战争"),
                ("okef", ["DailyTask", "ActivityRewardTask"], "每日任务、活动奖励"),
                ("oknte", ["DailyRoutineTask", "AnomalyTask", "AnomalyHunter"], "日常任务、异象界域、异象追猎"),
                ("bgi", ["one_dragon", "one_dragon:默认配置", "claim_daily_rewards"], "一条龙、一条龙（默认配置）、领取每日奖励"),
                ("zzz", ["one_dragon", "random_play", "coffee", "custom_event"], "一条龙、录像店营业、咖啡店、限时活动"),
            ]
            for gid, raw_tasks, expected_zh in cases:
                self.assertEqual(mgr.format_tasks_label(gid, raw_tasks), expected_zh)

            # Verify _notify_task_started translates raw English keys too
            pushed: list = []

            async def _send(payload):
                pushed.append(payload)

            _send.is_group = False  # type: ignore[attr-defined]
            tracked = self.session_mod.TrackedCGMTask(
                cgm_task_id="t_zh_1",
                game_id="zzz",
                game_label="绝区零 (OneDragon)",
                kind="run_tasks",
                user_id="8001",
                alias="主号",
                account_tag="zzz_8001_main",
                send=_send,
                cmd_prefix="zod",
                tasks_label="one_dragon, random_play",
            )
            await mgr._notify_task_started(tracked)
            self.assertEqual(len(pushed), 1)
            self.assertIn("任务：一条龙、录像店营业 | 队列号：#t_zh_1", pushed[0])


if __name__ == "__main__":
    unittest.main()
