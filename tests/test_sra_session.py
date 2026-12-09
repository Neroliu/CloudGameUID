import asyncio
from pathlib import Path
import tempfile
import unittest

from tests.support import load_modules, stub_module


class _FakeSRAClient:
    def __init__(self, status_cls, qr_cls):
        self.status_cls = status_cls
        self.qr_cls = qr_cls
        self.status_seq = []
        self.logs = []
        self.qr_bytes = None
        self.configs = ["Default", "sra_10001_大号"]
        self.exit_called = 0
        self.stop_called = 0
        self.relogin_updates = []

    async def list_configs(self):
        return list(self.configs)

    async def get_task_status(self):
        if len(self.status_seq) > 1:
            return self.status_seq.pop(0)
        if self.status_seq:
            return self.status_seq[0]
        return self.status_cls(status="idle")

    async def ensure_qr_account_config(self, config_name, template_name="Default", *, relogin):
        self.relogin_updates.append((config_name, relogin))
        if config_name not in self.configs:
            self.configs.append(config_name)

    async def set_config_relogin(self, config_name, relogin):
        self.relogin_updates.append((config_name, relogin))

    async def ensure_relogin_disabled_if_qr(self, config_name):
        pass

    async def run_task(self, config_name=None):
        return True, "started"

    async def run_single_task(self, task_name, config_name=None):
        return True, "started"

    async def stop_task(self):
        self.stop_called += 1
        return True, "stopped"

    async def exit_game(self):
        self.exit_called += 1
        return True, "killed"

    async def get_logs(self, count=20):
        return list(self.logs[-count:]) if count > 0 else list(self.logs)

    async def get_cloudgame_qrcode(self):
        if self.qr_bytes is None:
            return None
        return self.qr_cls(image_bytes=self.qr_bytes, sha256="hash-" + self.qr_bytes.decode())


class SRASessionTests(unittest.IsolatedAsyncioTestCase):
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
                "CloudGameUID/cloudgameuid_sra/bindings.py",
                "CloudGameUID/cloudgameuid_sra/client.py",
                "CloudGameUID/cloudgameuid_sra/session.py",
            ],
            {"httpx": httpx_stub},
        )
        self.sender_mod = loaded["CloudGameUID/utils/sender.py"]
        self.coord_mod = loaded["CloudGameUID/cloudgameuid_core/coordinator.py"]
        self.bindings_mod = loaded["CloudGameUID/cloudgameuid_sra/bindings.py"]
        self.client_mod = loaded["CloudGameUID/cloudgameuid_sra/client.py"]
        self.session_mod = loaded["CloudGameUID/cloudgameuid_sra/session.py"]

    async def test_daily_task_completion_mentions_user_and_exits_game(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.SRABindingStore(Path(tmpdir) / "sra_bindings.json")
            store.bind_account("10001", "大号", "sra_10001_大号", cookie_valid=True)
            coord = self.coord_mod.CloudTaskCoordinator()
            mgr = self.session_mod.SRASessionManager(store, coordinator=coord)

            client = _FakeSRAClient(self.client_mod.SRATaskStatus, self.client_mod.SRAQRCode)
            client.status_seq = [
                self.client_mod.SRATaskStatus(status="idle"),
                self.client_mod.SRATaskStatus(status="running", unit="TrailblazePowerTask"),
                self.client_mod.SRATaskStatus(status="completed"),
            ]
            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="10001", is_group=True)
            reply = await mgr.start_task(
                client,
                user_id="10001",
                user_pm=6,
                selector=None,
                template_config="Default",
                send=sender,
                cmd_prefix="sra",
                poll_interval=0.01,
                qr_poll_interval=0.01,
            )
            self.assertIn("已启动 SRA 每日任务", reply)
            # Wait for completion
            for _ in range(50):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            self.assertIsNone(coord.active_entry)
            self.assertEqual(client.exit_called, 1)
            # Completion notification must @mention 10001 in group chat
            self.assertTrue(
                any(
                    isinstance(msg, list)
                    and msg[0] == {"type": "at", "data": "10001"}
                    and "执行完成" in msg[1]["data"]
                    for msg in pushed
                )
            )

    async def test_sra_command_parsing_without_sr_prefix(self):
        # Load parse_sra_command with minimal gsuid_core stubs
        registered_svs = []

        class _DummySV:
            def __init__(self, name="", *a, **kw):
                self.name = name
                self.kw = kw

            def on_regex(self, pattern, *a, **kw):
                registered_svs.append((self.name, self.kw, pattern))
                return lambda fn: fn

        class _DummySched:
            def scheduled_job(self, *a, **kw):
                return lambda fn: fn

        class _DummyCfgItem:
            def __init__(self, data):
                self.data = data

        class _DummyStringConfig:
            def __init__(self, name, path, default):
                self._default = default

            def get_config(self, key):
                return _DummyCfgItem(self._default[key].data)

        class _DummyCfgField:
            def __init__(self, title, desc, data, **kw):
                self.data = data
                self.kw = kw

        httpx_stub = stub_module(
            "httpx",
            AsyncClient=object,
            Response=object,
            TimeoutException=Exception,
            RequestError=Exception,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            def _fake_get_res_path(sub=None):
                base = Path(tmpdir)
                return base / sub if isinstance(sub, str) else base

            deleted_subs = []

            class _FakeSubscribe:
                @staticmethod
                async def delete_row(**kw):
                    deleted_subs.append(kw)

            stubs = {
                "httpx": httpx_stub,
                "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=_DummySched()),
                "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
                "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
                "gsuid_core.subscribe": stub_module(
                    "gsuid_core.subscribe", Subscribe=_FakeSubscribe, gs_subscribe=object()
                ),
                "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_DummySV),
                "gsuid_core.data_store": stub_module(
                    "gsuid_core.data_store", get_res_path=_fake_get_res_path
                ),
                "gsuid_core.utils.plugins_config.models": stub_module(
                    "gsuid_core.utils.plugins_config.models",
                    GSC=object,
                    GsBoolConfig=_DummyCfgField,
                    GsFloatConfig=_DummyCfgField,
                    GsIntConfig=_DummyCfgField,
                    GsListStrConfig=_DummyCfgField,
                    GsStrConfig=_DummyCfgField,
                    GsTimeRConfig=_DummyCfgField,
                ),
                "gsuid_core.utils.plugins_config.gs_config": stub_module(
                    "gsuid_core.utils.plugins_config.gs_config",
                    StringConfig=_DummyStringConfig,
                ),
            }
            loaded = load_modules(
                [
                    "CloudGameUID/utils/resource/RESOURCE_PATH.py",
                    "CloudGameUID/utils/sender.py",
                    "CloudGameUID/cloudgameuid_config/config_default.py",
                    "CloudGameUID/cloudgameuid_config/cg_config.py",
                    "CloudGameUID/cloudgameuid_core/coordinator.py",
                    "CloudGameUID/cloudgameuid_core/registry.py",
                    "CloudGameUID/cloudgameuid_sra/bindings.py",
                    "CloudGameUID/cloudgameuid_sra/client.py",
                    "CloudGameUID/cloudgameuid_sra/session.py",
                    "CloudGameUID/cloudgameuid_sra/__init__.py",
                ],
                stubs,
            )
            sra_init = loaded["CloudGameUID/cloudgameuid_sra/__init__.py"]
            self.assertEqual(sra_init._cmd_prefix(), "sra")
            self.assertEqual(sra_init.parse_sra_command("sra扫码登录大号", "sra"), (True, "qr_login", "大号"))
            self.assertEqual(sra_init.parse_sra_command("sra运行", "sra"), (True, "run", ""))
            self.assertEqual(sra_init.parse_sra_command("srsra运行", "sra"), (False, "", ""))
            self.assertEqual(sra_init.parse_sra_command("sra好用吗", "sra"), (False, "", ""))
            help_text = sra_init._format_help("sra")
            self.assertIn("sra运行", help_text)
            self.assertNotIn("srsra", help_text)

            # Verify no catch-all regex and natural chat does not match any registered trigger
            import re

            for _, _, pattern in registered_svs:
                self.assertNotIn(r"^(?P<raw>[\s\S]+)$", pattern)
                self.assertIsNone(re.search(pattern, "你好世界"))
                self.assertIsNone(re.search(pattern, "sra好用吗"))

            # Verify owner-only gating for logs, configs, test; screenshot gating; single-task whitelist;
            # QQ masking in auto_daily_list; subscribe cleanup on owner deleting other user's config.
            sent = []

            class _FakeBot:
                async def send(self, msg):
                    sent.append(msg)

            class _FakeEvent:
                def __init__(self, user_id="100000002", user_pm=6):
                    self.user_id = user_id
                    self.user_pm = user_pm
                    self.bot_id = "onebot"
                    self.group_id = "9001"
                    self.user_type = "group"

            class _DummyClient:
                base_url = "http://127.0.0.1:5073"

                async def list_configs(self):
                    return ["Default", "sra_100000001_账号1"]

                async def delete_config(self, name):
                    return True

                async def get_screenshot(self):
                    return b"\x89PNGSHOT"

            sra_init._build_client = _DummyClient
            sra_init._BINDING_STORE.bind_account("100000001", "账号1", "sra_100000001_账号1", cookie_valid=True)
            sra_init._BINDING_STORE.set_auto_daily("100000001", "账号1", enabled=True)

            bot = _FakeBot()
            normal_ev = _FakeEvent(user_id="100000002", user_pm=6)
            owner_ev = _FakeEvent(user_id="999999", user_pm=0)

            for restricted in ("logs", "configs", "test", "auto_daily_now"):
                sent.clear()
                await sra_init.handle_sra_command(bot, normal_ev, restricted, "")
                self.assertIn("仅 Bot 主人", sent[0], f"{restricted} must be owner-only")

            # Screenshot denied when idle for normal user
            sent.clear()
            await sra_init.handle_sra_command(bot, normal_ev, "screenshot", "")
            self.assertIn("仅 Bot 主人或当前正在执行任务的用户", sent[0])

            # Single task rejects non-whitelist name
            sent.clear()
            await sra_init.handle_sra_command(bot, normal_ev, "single", "ArbitraryEvilTask")
            self.assertIn("不支持的 SRA 单任务", sent[0])

            # auto_daily_list masks other user's QQ for non-owner
            sent.clear()
            await sra_init.handle_sra_command(bot, normal_ev, "auto_daily_list", "")
            self.assertNotIn("100000001", sent[0])
            self.assertIn("10***01", sent[0])

            # Owner deleting another user's config also deletes their Subscribe record
            sent.clear()
            await sra_init.handle_sra_command(bot, owner_ev, "delete_config", "sra_100000001_账号1")
            self.assertEqual(len(deleted_subs), 1)
            self.assertEqual(deleted_subs[0]["user_id"], "100000001")
            self.assertEqual(deleted_subs[0]["uid"], "sra_100000001_账号1")

    async def test_extract_new_logs_and_no_false_login_expiry_with_stale_qr(self):
        # Exact reproduction of the 08:40:26 incident: baseline has 20 lines, latest has 25 lines
        # with only 3 new lines appended (so baseline sits at latest[2:22], NOT a prefix of latest!)
        history = [f"00:38:{i:02d} | INFO | line-{i}" for i in range(30)]
        history[20] = "00:38:04 | INFO | 打开二维码登录界面..."
        history[21] = "00:38:05 | INFO | 请在 180 秒内使用米游社 App 扫描二维码登录"
        baseline_20 = history[-20:]
        latest_25 = ([*history, "08:40:26 | INFO | TaskManager thread started", "08:40:26 | INFO | 当前配置：sra_1_a", "08:40:31 | INFO | 使用扫码登录云游戏"])[-25:]
        extracted = self.session_mod.extract_new_logs(baseline_20, latest_25)
        self.assertEqual(
            extracted,
            [
                "08:40:26 | INFO | TaskManager thread started",
                "08:40:26 | INFO | 当前配置：sra_1_a",
                "08:40:31 | INFO | 使用扫码登录云游戏",
            ],
        )

        # End-to-end session test: stale QR PNG + stale QR logs MUST NOT trigger false expiry
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.SRABindingStore(Path(tmpdir) / "sra_bindings.json")
            store.bind_account("100000001", "账号1", "sra_100000001_账号1", cookie_valid=True)
            coord = self.coord_mod.CloudTaskCoordinator()
            mgr = self.session_mod.SRASessionManager(store, coordinator=coord)

            client = _FakeSRAClient(self.client_mod.SRATaskStatus, self.client_mod.SRAQRCode)
            client.qr_bytes = b"STALE-QR-003805"
            client.logs = list(history)
            poll_step = 0

            async def _status_with_progress():
                nonlocal poll_step
                poll_step += 1
                if poll_step == 1:
                    return self.client_mod.SRATaskStatus(status="idle")
                if poll_step == 2:
                    client.logs.extend([
                        "08:40:26 | INFO | TaskManager thread started",
                        "08:40:26 | INFO | 当前配置：sra_100000001_账号1",
                        "08:40:31 | INFO | 使用扫码登录云游戏",
                    ])
                    return self.client_mod.SRATaskStatus(status="running", unit="StartGameTask")
                if poll_step == 3:
                    client.logs.extend([
                        "08:40:56 | INFO | 已恢复账号 sra_100000001_账号1 的登录态（17 个 Cookie）",
                        "08:40:58 | INFO | 检测到已登录状态",
                        "08:41:30 | INFO | 已保存账号 sra_100000001_账号1 的登录态",
                        "08:41:30 | INFO | 登录成功",
                    ])
                    return self.client_mod.SRATaskStatus(status="running", unit="TrailblazePowerTask")
                return self.client_mod.SRATaskStatus(status="completed")

            client.get_task_status = _status_with_progress
            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="100000001", is_group=True)
            reply = await mgr.start_task(
                client,
                user_id="100000001",
                user_pm=6,
                selector=None,
                template_config="Default",
                send=sender,
                cmd_prefix="sra",
                poll_interval=0.01,
                qr_poll_interval=0.01,
            )
            self.assertIn("已启动 SRA 每日任务", reply)
            for _ in range(80):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            # Zero false expiry alerts and zero stale QR images sent
            self.assertFalse(any(p == b"STALE-QR-003805" for p in pushed))
            self.assertFalse(
                any(
                    isinstance(p, list) and len(p) > 1 and "已失效" in str(p[1].get("data", ""))
                    for p in pushed
                )
            )
            self.assertTrue(
                any(
                    isinstance(p, list) and len(p) > 1 and "执行完成" in str(p[1].get("data", ""))
                    for p in pushed
                )
            )

    async def test_real_cookie_expiry_still_pushes_new_renewal_qr(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.SRABindingStore(Path(tmpdir) / "sra_bindings.json")
            store.bind_account("100000001", "账号1", "sra_100000001_账号1", cookie_valid=True)
            coord = self.coord_mod.CloudTaskCoordinator()
            mgr = self.session_mod.SRASessionManager(store, coordinator=coord)

            client = _FakeSRAClient(self.client_mod.SRATaskStatus, self.client_mod.SRAQRCode)
            client.qr_bytes = b"OLD-QR"
            client.logs = ["00:01:00 | INFO | prev task done"]
            poll_step = 0

            async def _status_with_expiry():
                nonlocal poll_step
                poll_step += 1
                if poll_step == 1:
                    return self.client_mod.SRATaskStatus(status="idle")
                if poll_step == 2:
                    client.logs.extend([
                        "08:40:26 | INFO | 启动游戏任务开始",
                        "08:40:35 | INFO | 打开二维码登录界面...",
                        "08:40:36 | INFO | 请在 180 秒内使用米游社 App 扫描二维码登录",
                    ])
                    client.qr_bytes = b"FRESH-RENEWAL-QR"
                    return self.client_mod.SRATaskStatus(status="running", unit="StartGameTask")
                return self.client_mod.SRATaskStatus(status="completed")

            client.get_task_status = _status_with_expiry
            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="100000001", is_group=True)
            await mgr.start_task(
                client,
                user_id="100000001",
                user_pm=6,
                selector=None,
                template_config="Default",
                send=sender,
                cmd_prefix="sra",
                poll_interval=0.01,
                qr_poll_interval=0.01,
            )
            for _ in range(80):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            self.assertIn(b"FRESH-RENEWAL-QR", pushed)
            self.assertTrue(
                any(
                    isinstance(p, list) and len(p) > 1 and "登录态已失效" in str(p[1].get("data", ""))
                    for p in pushed
                )
            )

    async def test_qr_login_aborts_on_unsolicited_already_logged_in_to_prevent_cookie_mix(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.SRABindingStore(Path(tmpdir) / "sra_bindings.json")
            coord = self.coord_mod.CloudTaskCoordinator()
            mgr = self.session_mod.SRASessionManager(store, coordinator=coord)

            client = _FakeSRAClient(self.client_mod.SRATaskStatus, self.client_mod.SRAQRCode)
            client.logs = ["00:00:01 | INFO | prev session"]
            poll_step = 0

            async def _status_contaminated():
                nonlocal poll_step
                if client.stop_called > 0:
                    return self.client_mod.SRATaskStatus(status="stopped")
                poll_step += 1
                if poll_step == 1:
                    return self.client_mod.SRATaskStatus(status="idle")
                # Simulate SRA failing to clear previous user's cookies (Ituid_v2 typo) and
                # directly detecting "检测到已登录状态" without ever showing/scanning QR!
                client.logs.extend([
                    "09:00:01 | INFO | 使用扫码登录云游戏",
                    "09:00:02 | INFO | 已清除登录态 Cookie，准备重新登录",
                    "09:00:04 | INFO | 检测到已登录状态",
                ])
                return self.client_mod.SRATaskStatus(status="running", unit="StartGameTask")

            client.get_task_status = _status_contaminated
            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="100000001", is_group=True)
            await mgr.start_qr_login(
                client,
                user_id="100000001",
                user_pm=6,
                requested_alias="账号1",
                template_config="Default",
                send=sender,
                cmd_prefix="sra",
                qr_poll_interval=0.01,
            )
            for _ in range(80):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            self.assertIsNone(coord.active_entry)
            self.assertGreaterEqual(client.stop_called, 1)
            self.assertGreaterEqual(client.exit_called, 2)  # pre-clean + abort exit
            self.assertEqual(client.relogin_updates[-1], ("sra_100000001_账号1", False))
            # Must NOT bind contaminated account
            accounts, _ = store.list_accounts("100000001")
            self.assertEqual(accounts, [])
            self.assertTrue(
                any(
                    isinstance(p, list) and len(p) > 1 and "串 Cookie" in str(p[1].get("data", ""))
                    for p in pushed
                )
            )

    async def test_task_aborts_on_mismatched_restored_account_cookie(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.SRABindingStore(Path(tmpdir) / "sra_bindings.json")
            store.bind_account("100000001", "账号1", "sra_100000001_账号1", cookie_valid=True)
            coord = self.coord_mod.CloudTaskCoordinator()
            mgr = self.session_mod.SRASessionManager(store, coordinator=coord)

            client = _FakeSRAClient(self.client_mod.SRATaskStatus, self.client_mod.SRAQRCode)
            client.configs.append("sra_100000001_账号1")
            poll_step = 0

            async def _status_mismatch():
                nonlocal poll_step
                if client.stop_called > 0:
                    return self.client_mod.SRATaskStatus(status="stopped")
                poll_step += 1
                if poll_step == 1:
                    return self.client_mod.SRATaskStatus(status="idle")
                client.logs.extend([
                    "09:10:01 | INFO | 已恢复账号 sra_200000002_账号1 的登录态（17 个 Cookie）",
                ])
                return self.client_mod.SRATaskStatus(status="running", unit="StartGameTask")

            client.get_task_status = _status_mismatch
            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="100000001", is_group=True)
            await mgr.start_task(
                client,
                user_id="100000001",
                user_pm=6,
                selector=None,
                template_config="Default",
                send=sender,
                cmd_prefix="sra",
                poll_interval=0.01,
                qr_poll_interval=0.01,
            )
            for _ in range(80):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            self.assertIsNone(coord.active_entry)
            self.assertGreaterEqual(client.stop_called, 1)
            acc = store.get_active_account("100000001")
            self.assertIsNotNone(acc)
            self.assertFalse(acc.cookie_valid)
            self.assertTrue(
                any(
                    isinstance(p, list) and len(p) > 1 and "sra_200000002_账号1" in str(p[1].get("data", ""))
                    for p in pushed
                )
            )

    async def test_qr_login_succeeds_after_real_qr_scan_and_closes_browser(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.bindings_mod.SRABindingStore(Path(tmpdir) / "sra_bindings.json")
            coord = self.coord_mod.CloudTaskCoordinator()
            mgr = self.session_mod.SRASessionManager(store, coordinator=coord)

            client = _FakeSRAClient(self.client_mod.SRATaskStatus, self.client_mod.SRAQRCode)
            poll_step = 0

            async def _status_ok_qr():
                nonlocal poll_step
                poll_step += 1
                if poll_step == 1:
                    return self.client_mod.SRATaskStatus(status="idle")
                if poll_step == 2:
                    client.logs.extend([
                        "09:20:01 | INFO | 打开二维码登录界面...",
                        "09:20:02 | INFO | 请在 180 秒内使用米游社 App 扫描二维码登录",
                    ])
                    client.qr_bytes = b"FRESH-QR"
                    return self.client_mod.SRATaskStatus(status="running", unit="StartGameTask")
                if poll_step == 3:
                    client.logs.extend([
                        "09:20:10 | INFO | 扫码登录成功",
                        "09:20:20 | INFO | 已保存账号 sra_100000001_账号1 的登录态",
                        "09:20:20 | INFO | 登录成功",
                    ])
                    return self.client_mod.SRATaskStatus(status="completed")
                return self.client_mod.SRATaskStatus(status="completed")

            client.get_task_status = _status_ok_qr
            pushed = []

            async def _send(p):
                pushed.append(p)

            sender = self.sender_mod.SessionSender(_send, user_id="100000001", is_group=True)
            await mgr.start_qr_login(
                client,
                user_id="100000001",
                user_pm=6,
                requested_alias="账号1",
                template_config="Default",
                send=sender,
                cmd_prefix="sra",
                qr_poll_interval=0.01,
            )
            for _ in range(80):
                if coord.active_entry is None:
                    break
                await asyncio.sleep(0.01)

            self.assertIsNone(coord.active_entry)
            acc = store.get_active_account("100000001")
            self.assertIsNotNone(acc)
            self.assertTrue(acc.cookie_valid)
            # Pre-clean + post-complete exit_game
            self.assertGreaterEqual(client.exit_called, 2)
            self.assertTrue(
                any(
                    isinstance(p, list) and len(p) > 1 and "扫码登录成功并已进入游戏" in str(p[1].get("data", ""))
                    for p in pushed
                )
            )
