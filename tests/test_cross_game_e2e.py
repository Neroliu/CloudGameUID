import asyncio
from pathlib import Path
import tempfile
import unittest

from tests.support import load_modules, stub_module


class _BlockingSRAClient:
    def __init__(self, status_cls, qr_cls):
        self.status_cls = status_cls
        self.qr_cls = qr_cls
        self.running = False
        self.stop_called = 0
        self.exit_called = 0

    async def list_configs(self):
        return ["Default", "sra_10001_星铁号"]

    async def get_task_status(self):
        return self.status_cls(status="running" if self.running else "idle", unit="TrailblazePowerTask")

    async def ensure_qr_account_config(self, config_name, template_name="Default", *, relogin):
        pass

    async def set_config_relogin(self, config_name, relogin):
        pass

    async def run_task(self, config_name=None):
        self.running = True
        return True, "started"

    async def stop_task(self):
        self.stop_called += 1
        self.running = False
        return True, "stopped"

    async def exit_game(self):
        self.exit_called += 1
        return True, "killed"

    async def get_logs(self, count=20):
        return []

    async def get_cloudgame_qrcode(self):
        return None


class _QueuedOKWWClient:
    def __init__(self, task_cls, cloud_cls):
        self.task_cls = task_cls
        self.cloud_cls = cloud_cls
        self.run_called = 0
        self._polls = 0

    async def get_task_status(self):
        if self.run_called == 0:
            return self.task_cls(running=False)
        self._polls += 1
        if self._polls == 1:
            return self.task_cls(running=True, current_task="DailyTask")
        return self.task_cls(running=False, last_result="success", last_exit_code=0)

    async def get_cloud_status(self, *, inspect=True):
        return self.cloud_cls(state="stopped", connected=False)

    async def stop_browser(self):
        return self.cloud_cls(state="stopped", connected=False)

    async def stop_backend(self):
        return self.cloud_cls(state="stopped", connected=False)

    async def run_tasks(self, tasks, *, account_tag=None, exit_browser_after=True, notify=False):
        self.run_called += 1
        return True, "started"


class CrossGameSharedQueueE2ETests(unittest.IsolatedAsyncioTestCase):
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
                "CloudGameUID/cloudgameuid_core/registry.py",
                "CloudGameUID/cloudgameuid_sra/bindings.py",
                "CloudGameUID/cloudgameuid_sra/client.py",
                "CloudGameUID/cloudgameuid_sra/session.py",
                "CloudGameUID/cloudgameuid_okww/bindings.py",
                "CloudGameUID/cloudgameuid_okww/client.py",
                "CloudGameUID/cloudgameuid_okww/login_web.py",
                "CloudGameUID/cloudgameuid_okww/session.py",
            ],
            {"httpx": httpx_stub},
        )
        self.sender_mod = loaded["CloudGameUID/utils/sender.py"]
        self.coord_mod = loaded["CloudGameUID/cloudgameuid_core/coordinator.py"]
        self.sra_bind = loaded["CloudGameUID/cloudgameuid_sra/bindings.py"]
        self.sra_cli = loaded["CloudGameUID/cloudgameuid_sra/client.py"]
        self.sra_sess = loaded["CloudGameUID/cloudgameuid_sra/session.py"]
        self.okww_bind = loaded["CloudGameUID/cloudgameuid_okww/bindings.py"]
        self.okww_cli = loaded["CloudGameUID/cloudgameuid_okww/client.py"]
        self.okww_web = loaded["CloudGameUID/cloudgameuid_okww/login_web.py"]
        self.okww_sess = loaded["CloudGameUID/cloudgameuid_okww/session.py"]

    async def test_sra_blocks_okww_until_owner_force_interrupts_then_okww_runs_and_mentions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            coord = self.coord_mod.CloudTaskCoordinator()
            sra_store = self.sra_bind.SRABindingStore(Path(tmpdir) / "sra.json")
            sra_store.bind_account("10001", "星铁号", "sra_10001_星铁号", cookie_valid=True)
            okww_store = self.okww_bind.OKWWBindingStore(Path(tmpdir) / "okww.json")
            okww_store.bind_account("20001", "鸣潮号", "okww_20001_鸣潮号", session_valid=True)

            sra_mgr = self.sra_sess.SRASessionManager(sra_store, coordinator=coord)
            okww_mgr = self.okww_sess.OKWWSessionManager(
                okww_store, coordinator=coord, login_store=self.okww_web.OKWWLoginSessionStore()
            )

            sra_client = _BlockingSRAClient(self.sra_cli.SRATaskStatus, self.sra_cli.SRAQRCode)
            okww_client = _QueuedOKWWClient(self.okww_cli.OKWWTaskStatus, self.okww_cli.OKWWCloudStatus)

            sra_msgs = []
            okww_msgs = []

            async def send_sra(p):
                sra_msgs.append(p)

            async def send_okww(p):
                okww_msgs.append(p)

            # 1. User 10001 starts SRA daily
            r_sra = await sra_mgr.start_task(
                sra_client,
                user_id="10001",
                user_pm=6,
                selector=None,
                template_config="Default",
                send=self.sender_mod.SessionSender(send_sra, user_id="10001", is_group=True),
                cmd_prefix="sra",
                poll_interval=0.05,
                qr_poll_interval=0.05,
            )
            self.assertIn("已启动 SRA 每日任务", r_sra)
            self.assertEqual(coord.active_entry.game_id, "sra")

            # 2. User 20001 requests OK-WW daily -> MUST queue behind SRA!
            r_okww = await okww_mgr.start_task(
                okww_client,
                user_id="20001",
                user_pm=6,
                selector=None,
                default_tasks=["DailyTask"],
                send=self.sender_mod.SessionSender(send_okww, user_id="20001", is_group=True),
                cmd_prefix="okww",
                poll_interval=0.01,
            )
            self.assertIn("已加入排队", r_okww)
            self.assertIn("星铁 SRA", r_okww)
            self.assertEqual(okww_client.run_called, 0)
            self.assertEqual(len(coord.pending_entries), 1)

            # 3. Game-specific stop (`okww停止`) MUST NOT stop SRA even for Bot owner!
            wrong_game_stop = await okww_mgr.stop_current(okww_client, user_id="99999", user_pm=0)
            self.assertIn("当前没有正在运行的", wrong_game_stop)
            self.assertIn("未予停止", wrong_game_stop)
            self.assertEqual(sra_client.stop_called, 0)
            self.assertEqual(coord.active_entry.game_id, "sra")

            # 4. Global `cg强停` (game_id=None) lets Bot owner force-interrupt running SRA
            ok_force, stop_reply = await coord.stop_current(user_id="99999", user_pm=0)
            self.assertTrue(ok_force)
            self.assertIn("已强制中断", stop_reply)
            self.assertEqual(sra_client.stop_called, 1)
            self.assertEqual(sra_client.exit_called, 1)

            # 4. OK-WW automatically dequeues, executes, completes, and @mentions 20001
            for _ in range(100):
                if coord.active_entry is None and not coord.pending_entries:
                    break
                await asyncio.sleep(0.01)

            self.assertEqual(okww_client.run_called, 1)
            self.assertIsNone(coord.active_entry)
            self.assertTrue(
                any(
                    isinstance(m, list)
                    and m[0] == {"type": "at", "data": "20001"}
                    and "OK-WW 每日任务执行完成" in m[1]["data"]
                    for m in okww_msgs
                )
            )
            # SRA user was also notified of admin interruption with @mention
            self.assertTrue(
                any(
                    isinstance(m, list)
                    and m[0] == {"type": "at", "data": "10001"}
                    and "管理员强制中断" in m[1]["data"]
                    for m in sra_msgs
                )
            )

    async def test_sra_stop_never_stops_running_okww_even_for_bot_owner(self):
        class _BlockingOKWWClient:
            def __init__(self, task_cls, cloud_cls):
                self.task_cls = task_cls
                self.cloud_cls = cloud_cls
                self.running = False
                self.stop_called = 0

            async def get_task_status(self):
                return self.task_cls(running=self.running, current_task="DailyTask" if self.running else "")

            async def get_cloud_status(self, *, inspect=True):
                return self.cloud_cls(state="in_game" if self.running else "stopped", connected=self.running)

            async def stop_browser(self):
                self.stop_called += 1
                self.running = False
                return self.cloud_cls(state="stopped", connected=False)

            async def stop_backend(self):
                self.stop_called += 1
                self.running = False
                return self.cloud_cls(state="stopped", connected=False)

            async def stop_task(self):
                self.stop_called += 1
                self.running = False
                return True, "stopped"

            async def run_tasks(self, tasks, *, account_tag=None, exit_browser_after=True, notify=False):
                self.running = True
                return True, "started"

        with tempfile.TemporaryDirectory() as tmpdir:
            coord = self.coord_mod.CloudTaskCoordinator()
            sra_store = self.sra_bind.SRABindingStore(Path(tmpdir) / "sra.json")
            okww_store = self.okww_bind.OKWWBindingStore(Path(tmpdir) / "okww.json")
            okww_store.bind_account("99999", "鸣潮大号", "okww_99999_鸣潮大号", session_valid=True)

            sra_mgr = self.sra_sess.SRASessionManager(sra_store, coordinator=coord)
            okww_mgr = self.okww_sess.OKWWSessionManager(
                okww_store, coordinator=coord, login_store=self.okww_web.OKWWLoginSessionStore()
            )
            sra_client = _BlockingSRAClient(self.sra_cli.SRATaskStatus, self.sra_cli.SRAQRCode)
            okww_client = _BlockingOKWWClient(self.okww_cli.OKWWTaskStatus, self.okww_cli.OKWWCloudStatus)

            async def _noop_send(_):
                pass

            # Owner starts an OK-WW daily task
            r_okww = await okww_mgr.start_task(
                okww_client,
                user_id="99999",
                user_pm=0,
                selector=None,
                default_tasks=["DailyTask"],
                send=self.sender_mod.SessionSender(_noop_send, user_id="99999", is_group=True),
                cmd_prefix="okww",
                poll_interval=0.05,
            )
            self.assertIn("已启动 OK-WW", r_okww)
            self.assertEqual(coord.active_entry.game_id, "okww")

            # Owner sends `sra停止` -> MUST NOT stop OK-WW!
            sra_stop_reply = await sra_mgr.stop_current(sra_client, user_id="99999", user_pm=0)
            self.assertIn("当前没有正在运行的 星铁 SRA 任务", sra_stop_reply)
            self.assertIn("未予停止", sra_stop_reply)
            self.assertEqual(okww_client.stop_called, 0)
            self.assertIsNotNone(coord.active_entry)
            self.assertEqual(coord.active_entry.game_id, "okww")

            # Owner sends `okww停止` -> stops OK-WW cleanly
            okww_stop_reply = await okww_mgr.stop_current(okww_client, user_id="99999", user_pm=0)
            self.assertIn("已停止", okww_stop_reply)
            self.assertGreaterEqual(okww_client.stop_called, 1)
            self.assertIsNone(coord.active_entry)

    async def test_okww_and_cg_command_parsers(self):
        registered_svs = []

        class _DummySV:
            def __init__(self, name="", *a, **kw):
                self.name = name
                self.kw = kw

            def on_regex(self, pattern, *a, **kw):
                registered_svs.append((self.name, self.kw, pattern))
                return lambda fn: fn

        scheduled_jobs = []

        class _DummySched:
            def scheduled_job(self, *a, **kw):
                def _dec(fn):
                    scheduled_jobs.append((fn.__name__, kw))
                    return fn

                return _dec

        class _DummyCfgField:
            def __init__(self, title, desc, data, **kw):
                self.data = data
                self.kw = kw

        class _DummyStringConfig:
            def __init__(self, name, path, default):
                self._default = default

            def get_config(self, key):
                return self._default[key]

        httpx_stub = stub_module(
            "httpx",
            AsyncClient=object,
            Response=object,
            TimeoutException=Exception,
            RequestError=Exception,
        )
        import re
        import sys

        with tempfile.TemporaryDirectory() as tmpdir:
            def _fake_get_res_path(sub=None):
                base = Path(tmpdir)
                return base / sub if isinstance(sub, str) else base

            sys_path_before = list(sys.path)
            stubs = {
                "httpx": httpx_stub,
                "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=_DummySched()),
                "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
                "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
                "gsuid_core.subscribe": stub_module(
                    "gsuid_core.subscribe", Subscribe=object, gs_subscribe=object()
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
                    "CloudGameUID/cloudgameuid_core/__init__.py",
                    "CloudGameUID/cloudgameuid_okww/bindings.py",
                    "CloudGameUID/cloudgameuid_okww/client.py",
                    "CloudGameUID/cloudgameuid_okww/login_web.py",
                    "CloudGameUID/cloudgameuid_okww/session.py",
                    "CloudGameUID/cloudgameuid_okww/__init__.py",
                    "CloudGameUID/cloudgameuid_sra/bindings.py",
                    "CloudGameUID/cloudgameuid_sra/client.py",
                    "CloudGameUID/cloudgameuid_sra/session.py",
                    "CloudGameUID/cloudgameuid_sra/__init__.py",
                ],
                stubs,
            )
            res_mod = loaded["CloudGameUID/utils/resource/RESOURCE_PATH.py"]
            cfg_def = loaded["CloudGameUID/cloudgameuid_config/config_default.py"]
            cg_init = loaded["CloudGameUID/cloudgameuid_core/__init__.py"]
            okww_init = loaded["CloudGameUID/cloudgameuid_okww/__init__.py"]

            # P0-4: RESOURCE_PATH MUST NOT inject MAIN_PATH into sys.path
            self.assertNotIn(str(res_mod.MAIN_PATH), sys.path)
            self.assertEqual(sys.path, sys_path_before)

            # P0-6: Access tokens MUST set secret=True
            self.assertTrue(cfg_def.CONFIG_DEFAULT["SRAAccessToken"].kw.get("secret"))
            self.assertTrue(cfg_def.CONFIG_DEFAULT["OKWWAccessToken"].kw.get("secret"))

            # P0-1: No catch-all regex, and natural chat must never match any SV trigger
            for sv_name, _, pattern in registered_svs:
                self.assertNotIn(r"^(?P<raw>[\s\S]+)$", pattern, f"{sv_name} used catch-all regex")
                for chat in ("你好", "云游戏画质不错", "cg图好看", "sra好用吗", "okww怎么样"):
                    self.assertIsNone(re.search(pattern, chat), f"{sv_name} matched chat: {chat}")

            # Verify OK-WW login SV is restricted to area="DIRECT"
            login_svs = [kw for name, kw, _ in registered_svs if name == "云游戏OKWW登录"]
            self.assertTrue(login_svs and login_svs[0].get("area") == "DIRECT")

            # Verify cron job names/IDs are unique and replace_existing=True
            job_names = {name for name, _ in scheduled_jobs}
            job_ids = {kw.get("id") for _, kw in scheduled_jobs}
            self.assertIn("cloudgameuid_okww_auto_daily_job", job_names)
            self.assertIn("cloudgameuid_sra_auto_daily_job", job_names)
            self.assertNotIn("sra_auto_daily_job", job_names)
            self.assertEqual(job_ids, {"cloudgameuid_okww_auto_daily", "cloudgameuid_sra_auto_daily"})
            self.assertTrue(all(kw.get("replace_existing") is True for _, kw in scheduled_jobs))

            self.assertEqual(cg_init.parse_cg_command("cg队列", "cg"), (True, "queue", ""))
            self.assertEqual(cg_init.parse_cg_command("cg强停", "cg"), (True, "stop", ""))
            self.assertEqual(cg_init.parse_cg_command("云游戏帮助", "cg"), (True, "help", ""))
            self.assertEqual(cg_init.parse_cg_command("云游戏画质不错", "cg"), (False, "", ""))
            self.assertEqual(cg_init.parse_cg_command("云游戏", "cg"), (False, "", ""))

            self.assertEqual(okww_init.parse_okww_command("okww登录大号", "okww"), (True, "login", "大号"))
            self.assertEqual(okww_init.parse_okww_command("okww单任务刷4C1", "okww"), (True, "single", "刷4C1"))
            self.assertEqual(okww_init.parse_single_task_args("刷4C1"), ("FarmEchoTask", "1"))
            self.assertEqual(okww_init.resolve_allowed_task_name("每日任务"), "DailyTask")
            self.assertEqual(okww_init.resolve_allowed_task_name("副本/大世界刷4C"), "FarmEchoTask")
            self.assertEqual(okww_init.resolve_allowed_task_name("噩梦巢穴"), "NightmareNestTask")
            self.assertEqual(okww_init.resolve_allowed_task_name("刷共鸣者材料"), "CultivationTask")
            self.assertEqual(okww_init.resolve_allowed_task_name("2"), "FarmEchoTask")
            self.assertEqual(okww_init.resolve_allowed_task_name("3"), "NightmareNestTask")
            self.assertEqual(okww_init.resolve_allowed_task_name("4"), "CultivationTask")
            self.assertIsNone(okww_init.resolve_allowed_task_name("无音区"))
            # Supports customized trigger in WebConsole (e.g. "ww")
            self.assertEqual(okww_init.parse_okww_command("ww运行", "ww"), (True, "run", ""))

            # Tasks list only exposes the 4 allowed tasks (DailyTask / FarmEchoTask / NightmareNestTask / CultivationTask)
            tasks_text = okww_init.format_tasks_list_text(
                [
                    {"index": 1, "kind": "onetime", "class_name": "DailyTask", "name": "📅 每日任务", "config_count": 8},
                    {"index": 2, "kind": "onetime", "class_name": "TacetTask", "name": "无音区", "config_count": 3},
                    {"index": 3, "kind": "onetime", "class_name": "FarmEchoTask", "name": "🌀 副本/大世界刷4C声骸", "config_count": 12},
                    {"index": 4, "kind": "onetime", "class_name": "NightmareNestTask", "name": "🌙 噩梦巢穴任务", "config_count": 2},
                    {"index": 5, "kind": "onetime", "class_name": "CultivationTask", "name": "刷共鸣者材料", "config_count": 2},
                    {"index": 1, "kind": "trigger", "class_name": "AutoCombatTask", "name": "⚔️ Auto Combat", "config_count": 2},
                ],
                "okww",
            )
            self.assertIn("1. [单次] 📅 每日任务 (DailyTask) · 8项配置", tasks_text)
            self.assertIn("2. [单次] 🌀 副本/大世界刷4C声骸 (FarmEchoTask) · 12项配置", tasks_text)
            self.assertIn("3. [单次] 🌙 噩梦巢穴任务 (NightmareNestTask) · 2项配置", tasks_text)
            self.assertIn("4. [单次] 刷共鸣者材料 (CultivationTask) · 2项配置", tasks_text)
            self.assertNotIn("TacetTask", tasks_text)
            self.assertNotIn("AutoCombatTask", tasks_text)

            # Global config commands are removed; task config commands remain
            self.assertEqual(okww_init.parse_okww_command("okww任务配置", "okww"), (True, "task_config", ""))
            self.assertEqual(okww_init.parse_okww_command("okww任务配置刷4C", "okww"), (True, "task_config", "刷4C"))
            self.assertEqual(okww_init.parse_okww_command("okww修改配置 1 关", "okww"), (True, "task_config_set", "1 关"))
            self.assertEqual(okww_init.parse_okww_command("okww开启自动每日大号", "okww"), (True, "auto_daily_on", "大号"))
            self.assertEqual(okww_init.parse_okww_command("okww开启1", "okww"), (True, "task_config_on", "1"))
            self.assertEqual(okww_init.parse_okww_command("okww关闭任务完成后退出", "okww"), (True, "task_config_off", "任务完成后退出"))
            self.assertEqual(okww_init.parse_okww_command("okww重置配置每日", "okww"), (True, "task_config_reset", "每日"))
            self.assertEqual(okww_init.parse_okww_command("okww全局配置", "okww"), (False, "", ""))
            self.assertEqual(okww_init.parse_okww_command("okww修改全局配置 月卡配置 1 关", "okww"), (False, "", ""))

            # Locked Exit After Task rendering & owner-only command enforcement
            sample_fields = [
                {"key": "Exit After Task", "label": "任务完成后退出", "kind": "boolean", "value": True, "visible": True},
                {"key": "Which Tacet", "label": "刷第几个无音区", "kind": "integer", "value": 1, "minimum": 1, "maximum": 10, "visible": True},
                {
                    "key": "Mode",
                    "label": "体力使用方式",
                    "kind": "select",
                    "value": "Tacet",
                    "options": [{"value": "Tacet", "label": "无音区"}, {"value": "Forgery", "label": "凝素领域"}],
                    "visible": True,
                },
                {"key": "HiddenOpt", "label": "隐藏项", "kind": "boolean", "value": True, "visible": False},
            ]
            cfg_text = okww_init.format_task_config_detail_text(
                {"class_name": "DailyTask", "name": "📅 每日任务", "fields": sample_fields},
                "okww",
            )
            self.assertIn("1. 🔒✅ 任务完成后退出（默认勾选，不可更改）", cfg_text)
            self.assertIn("2. 🔢 刷第几个无音区：1（范围：1~10）", cfg_text)
            self.assertIn("3. 🔽 体力使用方式：无音区（可选：无音区 / 凝素领域）", cfg_text)
            self.assertIn("另有 1 项条件隐藏配置", cfg_text)

            f1, err1 = okww_init.resolve_config_field(sample_fields, "2")
            self.assertEqual(err1, "")
            self.assertEqual(f1["key"], "Which Tacet")
            val_int, verr = okww_init.parse_config_field_value(f1, "5")
            self.assertEqual((val_int, verr), (5, ""))

            f3, err3 = okww_init.resolve_config_field(sample_fields, "体力使用")
            self.assertEqual(err3, "")
            val_sel, serr = okww_init.parse_config_field_value(f3, "凝素领域")
            self.assertEqual((val_sel, serr), ("Forgery", ""))

            self.assertEqual(okww_init.parse_modify_config_args("2 5"), ("DailyTask", "2", "5"))
            self.assertEqual(okww_init.parse_modify_config_args("刷4C 1 3"), ("FarmEchoTask", "1", "3"))
            self.assertEqual(okww_init.parse_modify_config_args("刷4C 刷多少次=2"), ("FarmEchoTask", "刷多少次", "2"))

            # Verify owner-only gating on browser control, logs, and raw configs + locked Exit After Task
            sent_messages = []

            class _FakeBot:
                async def send(self, msg):
                    sent_messages.append(msg)

            class _FakeEvent:
                def __init__(self, user_id="20001", user_pm=6):
                    self.user_id = user_id
                    self.user_pm = user_pm
                    self.bot_id = "onebot"
                    self.group_id = "9001"
                    self.user_type = "group"

            class _DummyClient:
                async def ensure_task_config_policy(self, task_id):
                    return {
                        "class_name": task_id,
                        "name": "📅 每日任务",
                        "fields": sample_fields,
                    }

                async def update_task_config(self, task_id, patch):
                    raise AssertionError(f"Should not update locked option: {patch}")

                async def get_screenshot(self):
                    return b"\xff\xd8SHOT"

            okww_init._build_client = _DummyClient
            okww_init._BINDING_STORE.bind_account("20001", "大号", "okww_20001_大号", session_valid=True)

            fake_bot = _FakeBot()
            normal_ev = _FakeEvent(user_id="20001", user_pm=6)
            other_ev = _FakeEvent(user_id="20002", user_pm=6)
            owner_ev = _FakeEvent(user_id="99999", user_pm=0)

            for restricted_action in (
                "enter_game",
                "restart_browser",
                "stop_browser",
                "logs",
                "configs",
                "test",
                "task_config_on",
                "task_config_off",
                "task_config_set",
                "task_config_reset",
            ):
                sent_messages.clear()
                await okww_init.handle_okww_command(fake_bot, normal_ev, restricted_action, "")
                self.assertEqual(len(sent_messages), 1, f"{restricted_action} should reply once")
                self.assertIn("仅 Bot 主人", sent_messages[0], f"{restricted_action} must be owner-only")

            # Group chat login must be rejected
            sent_messages.clear()
            await okww_init.handle_okww_command(fake_bot, normal_ev, "login", "")
            self.assertIn("私聊", sent_messages[0])

            # Screenshot: denied when idle, allowed for the user currently running a task, denied for others
            sent_messages.clear()
            await okww_init.handle_okww_command(fake_bot, normal_ev, "screenshot", "")
            self.assertIn("仅 Bot 主人或当前正在执行任务的用户", sent_messages[0])

            okww_session_mod = loaded["CloudGameUID/cloudgameuid_okww/session.py"]
            okww_init._SESSION_MANAGER._active = okww_session_mod.OKWWActiveSession(
                session_type="task",
                user_id="20001",
                alias="大号",
                account_tag="okww_20001_大号",
                send=None,
                cmd_prefix="okww",
            )
            try:
                sent_messages.clear()
                await okww_init.handle_okww_command(fake_bot, normal_ev, "screenshot", "")
                self.assertEqual(sent_messages, [b"\xff\xd8SHOT"])

                sent_messages.clear()
                await okww_init.handle_okww_command(fake_bot, other_ev, "screenshot", "")
                self.assertIn("仅 Bot 主人或当前正在执行任务的用户", sent_messages[0])
            finally:
                okww_init._SESSION_MANAGER._active = None

            # Locked Exit After Task cannot be disabled even by Bot owner
            sent_messages.clear()
            await okww_init.handle_okww_command(fake_bot, owner_ev, "task_config_off", "任务完成后退出")
            self.assertIn("不可更改", sent_messages[0])

            sent_messages.clear()
            await okww_init.handle_okww_command(fake_bot, owner_ev, "task_config_set", "任务完成后退出 关")
            self.assertIn("不可更改", sent_messages[0])

            # Disallowed task rejected in task_config / single / set_tasks
            for act, arg in (("task_config", "无音区"), ("single", "无音区"), ("set_tasks", "日常,无音区")):
                sent_messages.clear()
                await okww_init.handle_okww_command(fake_bot, normal_ev, act, arg)
                self.assertIn("仅开放以下 4 个任务", sent_messages[0], f"{act} should reject non-allowed task")
