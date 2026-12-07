import asyncio
from pathlib import Path
import tempfile
import unittest

from tests.support import load_modules, stub_module


class _FakeOKWWClient:
    def __init__(self, task_cls, cloud_cls, login_cls):
        self.task_cls = task_cls
        self.cloud_cls = cloud_cls
        self.login_cls = login_cls
        self.task_seq = []
        self.cloud_seq = []
        self.login_seq = []
        self.stop_backend_called = 0
        self.stop_browser_called = 0
        self.login_open_called = 0
        self.started_tags = []
        self.run_calls = []

    async def check_health(self):
        return {"status": "ok"}

    async def get_task_status(self):
        if len(self.task_seq) > 1:
            return self.task_seq.pop(0)
        if self.task_seq:
            return self.task_seq[0]
        return self.task_cls(running=False)

    async def get_cloud_status(self, *, inspect=True):
        if len(self.cloud_seq) > 1:
            return self.cloud_seq.pop(0)
        if self.cloud_seq:
            return self.cloud_seq[0]
        return self.cloud_cls(state="stopped", connected=False, logged_in=False)

    async def get_login_status(self):
        if len(self.login_seq) > 1:
            return self.login_seq.pop(0)
        if self.login_seq:
            return self.login_seq[0]
        return self.login_cls(ok=True, connected=True, logged_in=False, stage="need_login", state="need_login")

    async def login_open(self, *, timeout=5.0, poll_interval=0.4):
        self.login_open_called += 1
        return True, "已拉起登录窗口", {"logged_in": False, "stage": "login_dialog_open"}

    async def start_browser(self, *, account_tag=None):
        self.started_tags.append(account_tag)
        return await self.get_cloud_status(inspect=True)

    async def stop_browser(self):
        self.stop_browser_called += 1
        return self.cloud_cls(state="stopped", connected=False)

    async def stop_backend(self):
        self.stop_backend_called += 1
        return self.cloud_cls(state="stopped", connected=False)

    async def run_tasks(self, tasks, *, account_tag=None, exit_browser_after=True, notify=False):
        self.run_calls.append(("run", tasks, account_tag, exit_browser_after, notify))
        return True, "started"

    async def run_single_task(self, task_name, *, account_tag=None, exit_browser_after=True, notify=False):
        self.run_calls.append(("single", [task_name], account_tag, exit_browser_after, notify))
        return True, "started"

    async def get_logs(self, limit=20):
        return ["log line 1", "log line 2"]


class OKWWSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        httpx_stub = stub_module(
            "httpx",
            AsyncClient=object,
            Response=object,
            TimeoutException=Exception,
            RequestError=Exception,
        )
        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_core/coordinator.py",
                "CloudGameUID/cloudgameuid_okww/bindings.py",
                "CloudGameUID/cloudgameuid_okww/client.py",
                "CloudGameUID/cloudgameuid_okww/login_web.py",
                "CloudGameUID/cloudgameuid_okww/session.py",
            ],
            {"httpx": httpx_stub},
        )
        self.sender_mod = loaded["CloudGameUID/utils/sender.py"]
        self.coord_mod = loaded["CloudGameUID/cloudgameuid_core/coordinator.py"]
        self.bindings_mod = loaded["CloudGameUID/cloudgameuid_okww/bindings.py"]
        self.client_mod = loaded["CloudGameUID/cloudgameuid_okww/client.py"]
        self.web_mod = loaded["CloudGameUID/cloudgameuid_okww/login_web.py"]
        self.session_mod = loaded["CloudGameUID/cloudgameuid_okww/session.py"]

    async def test_web_login_sends_merged_forward_and_completes_with_at(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.OKWWBindingStore(Path(tmpdir) / "okww_bindings.json")
            coord = self.coord_mod.CloudTaskCoordinator()
            login_store = self.web_mod.OKWWLoginSessionStore()
            mgr = self.session_mod.OKWWSessionManager(
                store, coordinator=coord, login_store=login_store
            )
            client = _FakeOKWWClient(
                self.client_mod.OKWWTaskStatus,
                self.client_mod.OKWWCloudStatus,
                self.client_mod.OKWWLoginStatus,
            )
            # Even if start_browser returned state="logged_in_lobby" with logged_in=False,
            # strict login/status prevents false-positive login success!
            client.cloud_seq = [
                self.client_mod.OKWWCloudStatus(state="stopped", connected=False, logged_in=False),
                self.client_mod.OKWWCloudStatus(state="logged_in_lobby", connected=True, logged_in=False),
            ]
            client.login_seq = [
                self.client_mod.OKWWLoginStatus(ok=True, connected=True, logged_in=False, stage="need_login", state="need_login", login_dialog_visible=False),
                self.client_mod.OKWWLoginStatus(ok=True, connected=True, logged_in=True, stage="logged_in", state="logged_in_lobby"),
            ]

            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="20001", is_group=False)
            # Group chat login must be rejected
            group_reply = await mgr.start_web_login(
                client,
                user_id="20001",
                user_pm=6,
                requested_alias="鸣潮大号",
                send=sender,
                cmd_prefix="okww",
                login_base_url="https://bot.example.com",
                login_ttl=300,
                forward=True,
                is_group=True,
                bot_id="onebot",
                poll_interval=0.01,
            )
            self.assertIn("私聊", str(group_reply))

            # Empty login_base_url must be rejected (no plaintext HTTP fallback)
            empty_url_reply = await mgr.start_web_login(
                client,
                user_id="20001",
                user_pm=6,
                requested_alias="鸣潮大号",
                send=sender,
                cmd_prefix="okww",
                login_base_url="",
                login_ttl=300,
                forward=True,
                is_group=False,
                bot_id="onebot",
                poll_interval=0.01,
            )
            self.assertIn("OKWWLoginUrl", str(empty_url_reply))

            reply = await mgr.start_web_login(
                client,
                user_id="20001",
                user_pm=6,
                requested_alias="鸣潮大号",
                send=sender,
                cmd_prefix="okww",
                login_base_url="https://bot.example.com",
                login_ttl=300,
                forward=True,
                is_group=False,
                bot_id="qqguild",
                poll_interval=0.01,
            )

            # Returned reply is a merged forward node containing /api/cloudgameuid/okww/i/<token>, and login_open was called
            self.assertEqual(client.login_open_called, 1)
            self.assertEqual(reply["type"], "node")
            self.assertTrue(any("/api/cloudgameuid/okww/i/" in str(item) for item in reply["data"]))

            for _ in range(50):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            self.assertIsNone(coord.active_entry)
            acc = store.get_active_account("20001")
            self.assertIsNotNone(acc)
            self.assertEqual(acc.alias, "鸣潮大号")
            self.assertTrue(acc.session_valid)
            # Success push delivered to private chat
            self.assertTrue(any("网页登录成功" in str(m) for m in pushed))

    async def test_daily_task_completion_mentions_user_and_login_required_invalidates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.OKWWBindingStore(Path(tmpdir) / "okww_bindings.json")
            store.bind_account("20001", "大号", "okww_20001_大号", session_valid=True)
            coord = self.coord_mod.CloudTaskCoordinator()
            mgr = self.session_mod.OKWWSessionManager(store, coordinator=coord)

            client = _FakeOKWWClient(
                self.client_mod.OKWWTaskStatus,
                self.client_mod.OKWWCloudStatus,
                self.client_mod.OKWWLoginStatus,
            )
            client.task_seq = [
                self.client_mod.OKWWTaskStatus(running=False),
                self.client_mod.OKWWTaskStatus(running=True, current_task="DailyTask"),
                self.client_mod.OKWWTaskStatus(running=False, last_result="success", last_exit_code=0),
            ]
            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="20001", is_group=True)
            reply = await mgr.start_task(
                client,
                user_id="20001",
                user_pm=6,
                selector=None,
                default_tasks=["DailyTask"],
                send=sender,
                cmd_prefix="okww",
                poll_interval=0.01,
            )
            self.assertIn("已启动 OK-WW 每日任务", reply)
            for _ in range(50):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            self.assertTrue(
                any(
                    isinstance(m, list)
                    and m[0] == {"type": "at", "data": "20001"}
                    and "执行完成" in m[1]["data"]
                    for m in pushed
                )
            )

            # Now test login_required invalidates session_valid
            pushed.clear()
            client.task_seq = [
                self.client_mod.OKWWTaskStatus(running=False),
                self.client_mod.OKWWTaskStatus(
                    running=False, last_result="login_required", last_exit_code=20
                ),
            ]
            await mgr.start_task(
                client,
                user_id="20001",
                user_pm=6,
                selector=None,
                default_tasks=["DailyTask"],
                send=sender,
                cmd_prefix="okww",
                poll_interval=0.01,
            )
            for _ in range(50):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(store.get_active_account("20001").session_valid)
            self.assertTrue(any("登录态已过期" in str(m) for m in pushed))

    async def test_unbind_then_relogin_uses_fresh_tag_and_forces_web_login(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.OKWWBindingStore(Path(tmpdir) / "okww_bindings.json")
            # Bind then delete/unbind 账号1
            store.bind_account("20001", "账号1", "okww_20001_账号1", session_valid=True)
            store.unbind_account("20001", "账号1")

            coord = self.coord_mod.CloudTaskCoordinator()
            login_store = self.web_mod.OKWWLoginSessionStore()
            mgr = self.session_mod.OKWWSessionManager(
                store, coordinator=coord, login_store=login_store
            )
            client = _FakeOKWWClient(
                self.client_mod.OKWWTaskStatus,
                self.client_mod.OKWWCloudStatus,
                self.client_mod.OKWWLoginStatus,
            )
            # Even if server initially reports logged_in=True, newly-bound account MUST NOT skip web login!
            client.cloud_seq = [
                self.client_mod.OKWWCloudStatus(state="stopped", connected=False, logged_in=False),
                self.client_mod.OKWWCloudStatus(state="logged_in_lobby", connected=True, logged_in=True),
            ]
            client.login_seq = [
                self.client_mod.OKWWLoginStatus(ok=True, connected=True, logged_in=True, stage="logged_in", state="logged_in_lobby", login_dialog_visible=True),
                self.client_mod.OKWWLoginStatus(ok=True, connected=True, logged_in=True, stage="logged_in", state="logged_in_lobby", login_dialog_visible=True),
            ]

            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="20001", is_group=False)
            reply = await mgr.start_web_login(
                client,
                user_id="20001",
                user_pm=6,
                requested_alias=None,
                send=sender,
                cmd_prefix="okww",
                login_base_url="https://bot.example.com",
                login_ttl=300,
                forward=True,
                is_group=False,
                bot_id="qqguild",
                poll_interval=0.01,
            )

            # 1. Must use a fresh tag, NOT the retired okww_20001_账号1
            self.assertNotEqual(client.started_tags[-1], "okww_20001_账号1")
            # 2. Must send merged-forward web login link (not auto-succeed!)
            self.assertEqual(reply["type"], "node")
            self.assertTrue(any("/api/cloudgameuid/okww/i/" in str(item) for item in reply["data"]))

            # 3. Wait a couple polls: MUST NOT falsely auto-succeed on stale initial logged_in=True
            await asyncio.sleep(0.05)
            self.assertIsNotNone(coord.active_entry)
            self.assertEqual(pushed, [])

            # 4. Once user explicitly confirms via web page / confirm command, it succeeds & binds
            await mgr.confirm_web_login(client, user_id="20001", user_pm=6)
            for _ in range(50):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNone(coord.active_entry)
            acc = store.get_active_account("20001")
            self.assertIsNotNone(acc)
            self.assertEqual(acc.account_tag, client.started_tags[-1])
