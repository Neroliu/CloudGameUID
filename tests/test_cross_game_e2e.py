import asyncio
import tempfile
from pathlib import Path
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

            # 3. Bot owner force-interrupts running SRA (even via okww stop!)
            stop_reply = await okww_mgr.stop_current(okww_client, user_id="99999", user_pm=0)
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

    async def test_okww_and_cg_command_parsers(self):
        class _DummySV:
            def __init__(self, *a, **kw):
                pass

            def on_regex(self, *a, **kw):
                return lambda fn: fn

        class _DummySched:
            def scheduled_job(self, *a, **kw):
                return lambda fn: fn

        class _DummyCfgField:
            def __init__(self, title, desc, data):
                self.data = data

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
        with tempfile.TemporaryDirectory() as tmpdir:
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
                    "gsuid_core.data_store", get_res_path=lambda: Path(tmpdir)
                ),
                "gsuid_core.utils.plugins_config.models": stub_module(
                    "gsuid_core.utils.plugins_config.models",
                    GSC=object,
                    GsBoolConfig=_DummyCfgField,
                    GsListStrConfig=_DummyCfgField,
                    GsStrConfig=_DummyCfgField,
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
                ],
                stubs,
            )
            cg_init = loaded["CloudGameUID/cloudgameuid_core/__init__.py"]
            okww_init = loaded["CloudGameUID/cloudgameuid_okww/__init__.py"]

            self.assertEqual(cg_init.parse_cg_command("cg队列", "cg"), (True, "queue", ""))
            self.assertEqual(cg_init.parse_cg_command("cg强停", "cg"), (True, "stop", ""))
            self.assertEqual(cg_init.parse_cg_command("云游戏帮助", "cg"), (True, "help", ""))

            self.assertEqual(okww_init.parse_okww_command("okww登录大号", "okww"), (True, "login", "大号"))
            self.assertEqual(okww_init.parse_okww_command("okww单任务无音区1", "okww"), (True, "single", "无音区1"))
            self.assertEqual(okww_init.parse_single_task_args("无音区1"), ("TacetTask", "1"))
            self.assertEqual(okww_init.resolve_single_task_name("日常一条龙"), "DailyTask")
            self.assertEqual(okww_init.resolve_single_task_name("刷共鸣者材料"), "CultivationTask")
            # Supports customized trigger in WebConsole (e.g. "ww")
            self.assertEqual(okww_init.parse_okww_command("ww运行", "ww"), (True, "run", ""))

            # Tasks list displays Chinese names from official mapping and server Chinese name/name_zh
            tasks_text = okww_init.format_tasks_list_text(
                [
                    {"index": 1, "kind": "onetime", "class_name": "DailyTask", "name": "📅 日常一条龙", "config_count": 12},
                    {"index": 2, "kind": "onetime", "class_name": "TacetTask", "name": "TacetTask", "config_count": 3},
                    {"index": 3, "kind": "onetime", "class_name": "FutureTask", "name": "未来新活动", "config_count": 0},
                    {"index": 1, "kind": "trigger", "class_name": "AutoCombatTask", "name": "⚔️ Auto Combat", "config_count": 2},
                ],
                "okww",
            )
            self.assertIn("1. [单次] 📅 日常一条龙 (DailyTask) · 12项配置", tasks_text)
            self.assertIn("2. [单次] 无音区 (TacetTask) · 3项配置", tasks_text)
            self.assertIn("3. [单次] 未来新活动 (FutureTask)", tasks_text)
            self.assertIn("• [触发] 自动战斗 (AutoCombatTask) · 2项配置", tasks_text)

            # Task config & global config command parsing
            self.assertEqual(okww_init.parse_okww_command("okww任务配置", "okww"), (True, "task_config", ""))
            self.assertEqual(okww_init.parse_okww_command("okww任务配置无音区", "okww"), (True, "task_config", "无音区"))
            self.assertEqual(okww_init.parse_okww_command("okww修改配置 1 关", "okww"), (True, "task_config_set", "1 关"))
            self.assertEqual(okww_init.parse_okww_command("okww开启自动每日大号", "okww"), (True, "auto_daily_on", "大号"))
            self.assertEqual(okww_init.parse_okww_command("okww开启1", "okww"), (True, "task_config_on", "1"))
            self.assertEqual(okww_init.parse_okww_command("okww关闭任务完成后退出", "okww"), (True, "task_config_off", "任务完成后退出"))
            self.assertEqual(okww_init.parse_okww_command("okww重置配置无音区", "okww"), (True, "task_config_reset", "无音区"))
            self.assertEqual(okww_init.parse_okww_command("okww全局配置月卡配置", "okww"), (True, "global_config", "月卡配置"))
            self.assertEqual(okww_init.parse_okww_command("okww修改全局配置 月卡配置 1 关", "okww"), (True, "global_config_set", "月卡配置 1 关"))

            # Field formatting, lookup, and value parsing
            sample_fields = [
                {"key": "Exit After Task", "label": "任务完成后退出", "kind": "boolean", "value": False, "visible": True},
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
                {"class_name": "DailyTask", "name": "📅 日常一条龙", "fields": sample_fields},
                "okww",
            )
            self.assertIn("1. ❌ 任务完成后退出", cfg_text)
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
            self.assertEqual(okww_init.parse_modify_config_args("无音区 1 3"), ("TacetTask", "1", "3"))
            self.assertEqual(okww_init.parse_modify_config_args("无音区 刷第几个=2"), ("TacetTask", "刷第几个", "2"))
