from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from support import load_modules


class CGMBindingsAndSchedulesTests(unittest.TestCase):
    def setUp(self) -> None:
        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_manager/schedules.py",
                "CloudGameUID/cloudgameuid_manager/bindings.py",
            ]
        )
        self.schedules_mod = loaded["CloudGameUID/cloudgameuid_manager/schedules.py"]
        self.bindings_mod = loaded["CloudGameUID/cloudgameuid_manager/bindings.py"]

    def test_schedule_defaults_update_validation_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "schedules.json")
            all_scheds = store.list_all()
            self.assertEqual([s.game_id for s in all_scheds], ["okww", "m7a", "okef", "oknte", "bgi", "zzz"])
            self.assertEqual(store.get("okww").auto_daily_time, "04:30")
            self.assertEqual(store.get("bgi").task_timeout_minutes, 45)
            zzz_sched = store.get("zzz")
            self.assertEqual(zzz_sched.trigger, "zod")
            self.assertEqual(zzz_sched.default_tasks, ["one_dragon"])
            self.assertEqual(self.schedules_mod.DEFAULT_GAME_METADATA["zzz"]["login_modes"], ["qrcode"])

            updated = store.update(
                "m7a",
                {
                    "auto_daily_enabled": False,
                    "auto_daily_time": "07:15",
                    "task_timeout_minutes": 60,
                    "queue_timeout_minutes": 25,
                    "trigger": "hsr",
                    "default_tasks": ["main", "universe"],
                },
            )
            self.assertFalse(updated.auto_daily_enabled)
            self.assertEqual(updated.auto_daily_time, "07:15")
            self.assertEqual(updated.task_timeout_minutes, 60)
            self.assertEqual(updated.queue_timeout_minutes, 25)
            self.assertEqual(updated.queue_timeout_seconds, 1500)
            self.assertEqual(updated.trigger, "hsr")
            self.assertEqual(updated.default_tasks, ["main", "universe"])
            self.assertEqual(store.resolve_game_id("hsr"), "m7a")
            self.assertEqual(store.resolve_game_id("原神"), "bgi")
            self.assertEqual(store.resolve_game_id("异环"), "oknte")
            self.assertEqual(store.resolve_game_id("绝区零"), "zzz")
            self.assertEqual(store.resolve_game_id("云绝区零"), "zzz")
            self.assertEqual(store.resolve_game_id("zod"), "zzz")
            self.assertEqual(store.resolve_game_id("nap"), "zzz")
            self.assertTrue(self.schedules_mod.is_task_allowed_for_game("zzz", "one_dragon"))
            self.assertTrue(self.schedules_mod.is_task_allowed_for_game("zzz", "charge_plan"))
            self.assertFalse(self.schedules_mod.is_task_allowed_for_game("zzz", "game"))

            with self.assertRaises(ValueError):
                store.update("okww", {"auto_daily_time": "25:99"})
            with self.assertRaises(ValueError):
                store.update("okww", {"task_timeout_minutes": 500})
            with self.assertRaises(ValueError):
                store.update("okww", {"trigger": "bad trigger"})

    def test_schema_cache_ttl_and_disk_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            cache = self.schedules_mod.CGMSchemaCacheStore(path, ttl_seconds=60.0)
            cache.set("okww", {"game_id": "okww", "tasks": [{"id": "DailyTask"}]})
            self.assertEqual(cache.get("okww")["tasks"][0]["id"], "DailyTask")

            # New instance reloads from disk
            cache2 = self.schedules_mod.CGMSchemaCacheStore(path, ttl_seconds=60.0)
            self.assertEqual(cache2.get("okww")["game_id"], "okww")

    def test_bindings_per_user_task_profile_locked_fields_and_legacy_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.bindings_mod.CGMBindingStore(Path(tmp) / "cgm_bindings.json")
            alias1, tag1 = store.allocate_alias_and_tag("okww", "10001", "大号")
            self.assertEqual(alias1, "大号")
            store.bind_account("okww", "10001", alias1, tag1, session_valid=True)

            # Per-user task profile with locked safety field override attempt
            updated, code = store.update_task_profile(
                "okww",
                "10001",
                tag1,
                tasks=["DailyTask", "FarmEchoTask"],
                task_configs={
                    "DailyTask": {"Exit After Task": False, "Use Stamina": True},
                    "FarmEchoTask": {"Max Runs": 3},
                },
                auto_daily=True,
            )
            self.assertEqual(code, "ok")
            assert updated is not None
            self.assertTrue(updated.auto_daily)
            self.assertEqual(updated.tasks, ["DailyTask", "FarmEchoTask"])
            # Locked safety field forced back to True
            self.assertTrue(updated.task_configs["DailyTask"]["Exit After Task"])
            self.assertTrue(updated.task_configs["DailyTask"]["Use Stamina"])

            # Reset single task vs full account
            after_one = store.reset_task_profile("okww", "10001", tag1, task_id="FarmEchoTask")
            assert after_one is not None
            self.assertNotIn("FarmEchoTask", after_one.task_configs)
            self.assertIn("DailyTask", after_one.task_configs)

            after_all = store.reset_task_profile("okww", "10001", tag1)
            assert after_all is not None
            self.assertEqual(after_all.tasks, [])
            self.assertEqual(after_all.task_configs, {})

            # Multi-game support (BGI extra_options)
            bgi_alias, bgi_tag = store.allocate_alias_and_tag("bgi", "10001", "原神号")
            store.bind_account("bgi", "10001", bgi_alias, bgi_tag, session_valid=True)
            bgi_acc, bgi_code = store.update_task_profile(
                "bgi",
                "10001",
                bgi_tag,
                tasks=["one_dragon"],
                extra_options={"one_dragon_config": "日常方案A", "plan_id": "plan-1"},
            )
            self.assertEqual(bgi_code, "ok")
            assert bgi_acc is not None
            self.assertEqual(bgi_acc.extra_options["one_dragon_config"], "日常方案A")
            self.assertEqual(set(store.list_user_games("10001").keys()), {"okww", "bgi"})

            # Legacy OK-WW migration (idempotent)
            legacy_path = Path(tmp) / "okww_bindings.json"
            legacy_path.write_text(
                json.dumps(
                    {
                        "users": {
                            "20002": {
                                "active_alias": "鸣潮主号",
                                "accounts": [
                                    {
                                        "alias": "鸣潮主号",
                                        "account_tag": "okww_20002_main",
                                        "bound_at": "2026-01-01T00:00:00+08:00",
                                        "last_login_at": "2026-01-01T00:00:00+08:00",
                                        "session_valid": True,
                                        "auto_daily": True,
                                        "auto_daily_order": 1,
                                        "tasks": ["DailyTask"],
                                    }
                                ],
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res1 = store.migrate_from_legacy_okww(legacy_path)
            self.assertEqual(res1, {"imported": 1, "skipped": 0})
            res2 = store.migrate_from_legacy_okww(legacy_path)
            self.assertEqual(res2, {"imported": 0, "skipped": 1})
            migrated = store.get_active_account("okww", "20002")
            assert migrated is not None
            self.assertEqual(migrated.account_tag, "okww_20002_main")
            self.assertTrue(migrated.auto_daily)

    def test_set_use_paid_time_persists_across_task_profile_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.bindings_mod.CGMBindingStore(Path(tmp) / "bindings.json")
            store.bind_account("zzz", "30003", "主号", "zzz_30003_main", set_active=True, session_valid=True)

            acc = store.set_use_paid_time("zzz", "30003", None, enabled=True)
            assert acc is not None
            self.assertTrue(acc.extra_options.get("use_paid_time"))

            # Saving web task config without extra_options["use_paid_time"] must preserve preference
            updated, status = store.update_task_profile(
                "zzz",
                "30003",
                None,
                tasks=["one_dragon"],
                extra_options={},
            )
            self.assertEqual(status, "ok")
            assert updated is not None
            self.assertTrue(updated.extra_options.get("use_paid_time"))

            # Switching back to free time works cleanly
            acc2 = store.set_use_paid_time("zzz", "30003", "主号", enabled=False)
            assert acc2 is not None
            self.assertFalse(acc2.extra_options.get("use_paid_time"))


if __name__ == "__main__":
    unittest.main()
