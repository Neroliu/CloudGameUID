from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import typing
from typing import Any
import unittest
from urllib.parse import urlparse

from support import ROOT, load_modules, stub_module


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


def _collect_leaf_keys(obj: dict, prefix: str = "") -> set[str]:
    out: set[str] = set()
    for k, v in obj.items():
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out |= _collect_leaf_keys(v, full)
        else:
            out.add(full)
    return out


class CGMWebAndAdminTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_manager/schedules.py",
                "CloudGameUID/cloudgameuid_manager/bindings.py",
                "CloudGameUID/cloudgameuid_manager/client.py",
                "CloudGameUID/cloudgameuid_manager/pins.py",
                "CloudGameUID/cloudgameuid_manager/user_web.py",
            ],
            {"httpx": _httpx_stub()},
        )
        self.schedules_mod = self.loaded["CloudGameUID/cloudgameuid_manager/schedules.py"]
        self.bindings_mod = self.loaded["CloudGameUID/cloudgameuid_manager/bindings.py"]
        self.client_mod = self.loaded["CloudGameUID/cloudgameuid_manager/client.py"]
        self.pins_mod = self.loaded["CloudGameUID/cloudgameuid_manager/pins.py"]
        self.user_web_mod = self.loaded["CloudGameUID/cloudgameuid_manager/user_web.py"]

    async def test_group_login_claim_cookie_pin_gate_and_rate_limits(self) -> None:
        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = method, body, params, headers
            if path.endswith("/login/code/send"):
                return _FakeResponse(200, {"success": True, "data": {"logged_in": False, "stage": "code_sent"}})
            if path.endswith("/login/submit"):
                return _FakeResponse(200, {"success": False, "message": "验证码错误", "data": {"logged_in": False}})
            if path.endswith("/login/status"):
                return _FakeResponse(200, {"success": True, "data": {"logged_in": False, "stage": "need_login"}})
            return _FakeResponse(200, {"success": True, "data": {}})

        with tempfile.TemporaryDirectory() as tmp:
            pin_path = Path(tmp) / "cgm_user_pins.json"
            pin_store = self.pins_mod.CGMUserPinStore(pin_path)
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            store = self.user_web_mod.UnifiedLoginSessionStore()
            ctrl = self.user_web_mod.UnifiedLoginWebController(
                store,
                pin_store=pin_store,
                sms_cooldown_seconds=60.0,
                max_sms_sends=2,
                max_verify_failures=2,
                max_pin_failures=3,
            )
            sess = store.create(
                game_id="okww",
                game_label="鸣潮 (OK-WW)",
                user_id="123456789",
                alias="大号",
                account_tag="okww_123456789_main",
                cgm_task_id="t1",
                client=client,
                login_modes=["phone_sms", "captcha"],
                source_is_group=True,
                require_chat_confirm=False,
            )

            # Multiple crawler/preview GETs MUST NOT claim or lock the session!
            for _ in range(3):
                status_crawler, html_crawler, claim_crawler = ctrl.get_page(sess.token, None)
                self.assertEqual(status_crawler, 200)
                self.assertIsNone(claim_crawler)
                self.assertEqual(sess.claim_id, "")
                self.assertIn("12***89", html_crawler)
                self.assertIn('"pin_is_set": false', html_crawler)

            # API blocked before PIN verification
            st_pre, body_pre = await ctrl.get_status(sess.token, cookie_val=None)
            self.assertEqual(st_pre, 403)
            self.assertTrue(body_pre.get("need_pin_verify"))

            # Invalid PIN format rejected with 400 and does NOT claim session
            st_fmt, _, claim_fmt = ctrl.verify_pin(sess.token, "12ab", cookie_val=None)
            self.assertEqual(st_fmt, 400)
            self.assertIsNone(claim_fmt)
            self.assertEqual(sess.claim_id, "")

            # First-time 4-digit PIN sets salted hash, unlocks AND mints browser claim cookie
            st_ok, body_ok, claim1 = ctrl.verify_pin(sess.token, "2468", cookie_val=None)
            self.assertEqual(st_ok, 200)
            self.assertTrue(body_ok.get("pin_verified"))
            self.assertTrue(body_ok.get("pin_created"))
            self.assertIsNotNone(claim1)
            self.assertEqual(sess.claim_id, claim1)

            # Plaintext PIN MUST NOT appear anywhere on disk; fresh store verifies hash
            raw_pin_file = pin_path.read_text(encoding="utf-8")
            self.assertNotIn("2468", raw_pin_file)
            self.assertIn("pbkdf2_hmac_sha256", raw_pin_file)
            reloaded_pins = self.pins_mod.CGMUserPinStore(pin_path)
            self.assertTrue(reloaded_pins.verify_pin("123456789", "2468"))
            self.assertFalse(reloaded_pins.verify_pin("123456789", "0000"))

            # Verified browser can refresh GET with its cookie
            status_ref, _, claim_ref = ctrl.get_page(sess.token, claim1)
            self.assertEqual(status_ref, 200)
            self.assertIsNone(claim_ref)

            # Second browser without cookie (or wrong cookie) is now blocked with 403 claim_conflict
            status2, _, claim2 = ctrl.get_page(sess.token, None)
            self.assertEqual(status2, 403)
            self.assertIsNone(claim2)
            st_hijack_pin, body_hijack_pin, claim_hijack = ctrl.verify_pin(sess.token, "2468", cookie_val="wrong")
            self.assertEqual(st_hijack_pin, 403)
            self.assertTrue(body_hijack_pin.get("claim_conflict"))
            self.assertIsNone(claim_hijack)
            st_hijack_api, body_hijack_api = await ctrl.get_status(sess.token, cookie_val=None)
            self.assertEqual(st_hijack_api, 403)
            self.assertTrue(body_hijack_api.get("claim_conflict"))

            # SMS rate limit
            st_sms1, _ = await ctrl.login_code_send(sess.token, cookie_val=claim1)
            self.assertEqual(st_sms1, 200)
            st_sms2, body_sms2 = await ctrl.login_code_send(sess.token, cookie_val=claim1)
            self.assertEqual(st_sms2, 429)
            self.assertGreater(body_sms2.get("sms_countdown", 0), 0)

            # Verify failure lockout revokes token on 2nd failure
            st_sub1, _ = await ctrl.login_submit(sess.token, cookie_val=claim1)
            self.assertEqual(st_sub1, 400)
            st_sub2, body_sub2 = await ctrl.login_submit(sess.token, cookie_val=claim1)
            self.assertEqual(st_sub2, 429)
            self.assertTrue(body_sub2.get("expired"))
            self.assertIsNone(store.get(sess.token))

            # Second session (PIN already set): wrong PIN fails and locks out at max_pin_failures=3
            sess2 = store.create(
                game_id="okww",
                game_label="鸣潮 (OK-WW)",
                user_id="123456789",
                alias="大号",
                account_tag="okww_123456789_main",
                cgm_task_id="t2",
                client=client,
                login_modes=["phone_sms", "captcha"],
                source_is_group=True,
            )
            st_p2, html_p2, _ = ctrl.get_page(sess2.token, None)
            self.assertEqual(st_p2, 200)
            self.assertIn('"pin_is_set": true', html_p2)
            for expected_code in (403, 403, 429):
                st_w, body_w, claim_w = ctrl.verify_pin(sess2.token, "9999", cookie_val=None)
                self.assertEqual(st_w, expected_code)
                self.assertIsNone(claim_w)
                if expected_code == 429:
                    self.assertTrue(body_w.get("expired"))
            self.assertIsNone(store.get(sess2.token))

            # Verification-free reset clears PIN so next session can set a brand-new 4-digit PIN
            self.assertTrue(pin_store.reset_pin("123456789"))
            self.assertFalse(pin_store.has_pin("123456789"))
            sess3 = store.create(
                game_id="okww",
                game_label="鸣潮 (OK-WW)",
                user_id="123456789",
                alias="大号",
                account_tag="okww_123456789_main",
                cgm_task_id="t3",
                client=client,
                login_modes=["phone_sms", "captcha"],
                source_is_group=False,
            )
            st_reset_ok, body_reset_ok, claim3 = ctrl.verify_pin(sess3.token, "1357", cookie_val=None)
            self.assertEqual(st_reset_ok, 200)
            self.assertTrue(body_reset_ok.get("pin_created"))
            self.assertIsNotNone(claim3)
            self.assertTrue(self.pins_mod.CGMUserPinStore(pin_path).verify_pin("123456789", "1357"))

    async def test_user_task_config_controller_isolation_both_schemas_and_save(self) -> None:
        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = method, body, headers
            if path == "/api/games/okww/api/tasks":
                self.assertEqual(params.get("auto_wake"), "true")
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": [
                            {"class_name": "DailyTask", "name": "每日任务"},
                            {"class_name": "FarmEchoTask", "name": "副本刷4c声骸"},
                            {"class_name": "NightmareNestTask", "name": "噩梦巢穴任务"},
                            {"class_name": "GardenTask", "name": "自动周常乐园"},
                            {"class_name": "TacetTask", "name": "无音区"},
                            {"class_name": "MergeEchoTask", "name": "合成声骸"},
                        ],
                    },
                )
            if path == "/api/games/okww/api/tasks/DailyTask/config":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "class_name": "DailyTask",
                            "name": "每日任务",
                            "fields": [
                                {"key": "Exit After Task", "label": "完成后退出", "kind": "boolean", "value": True},
                                {"key": "Use Stamina", "label": "清体力", "kind": "boolean", "value": True},
                            ],
                        },
                    },
                )
            if path == "/api/games/bgi/api/tasks":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "tasks": [
                                {"id": "one_dragon", "name": "一条龙"},
                                {"id": "one_dragon:日常", "name": "一条龙(日常)"},
                                {"id": "claim_daily_rewards", "name": "领取每日奖励"},
                                {"id": "auto_domain", "name": "自动秘境"},
                                {"id": "auto_fishing", "name": "自动钓鱼"},
                            ],
                            "one_dragon_configs": ["方案A", "方案B"],
                            "plans": [{"id": "p1", "name": "日常计划"}],
                        },
                    },
                )
            if path == "/api/games/bgi/api/tasks/one_dragon/config":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "task_id": "one_dragon",
                            "section": "AutoDomain",
                            "config": {"RoundNum": 4, "Enable": True, "auto_daily": True, "scheduler_enabled": True},
                        },
                    },
                )
            if path == "/api/games/m7a/api/tasks":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": [
                            {"id": "main", "name": "日常总览"},
                            {"id": "daily", "name": "每日实训"},
                        ],
                    },
                )
            if path == "/api/games/m7a/api/tasks/main/config":
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "id": "main",
                            "name": "日常总览",
                            "fields": [
                                {"key": "scheduled_tasks", "title": "定时计划", "type": "json", "value": []},
                                {"key": "power_enable", "title": "启用清体力", "type": "boolean", "value": True},
                            ],
                        },
                    },
                )
            if path == "/api/games/m7a/api/workflows":
                return _FakeResponse(200, {"success": True, "data": []})
            return _FakeResponse(404, {"success": False, "message": "not found"})

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            cache = self.schedules_mod.CGMSchemaCacheStore(Path(tmp) / "c.json")
            pin_store = self.pins_mod.CGMUserPinStore(Path(tmp) / "pins.json")
            pin_store.set_pin("10001", "8899")
            cfg_store = self.user_web_mod.UserTaskConfigSessionStore()

            bindings.bind_account("okww", "10001", "鸣潮1", "okww_10001_1", session_valid=True)
            bindings.bind_account("bgi", "10001", "原神1", "bgi_10001_1", session_valid=True)
            bindings.bind_account("m7a", "10001", "星铁1", "m7a_10001_1", session_valid=True)
            bindings.bind_account("okww", "20002", "他人号", "okww_20002_1", session_valid=True)

            sync_events: list[tuple[str, str, str, bool, Any]] = []

            async def _on_auto_daily_sync(gid, uid, acc, enabled, origin_ev):
                sync_events.append((gid, uid, acc.account_tag, enabled, origin_ev))

            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            ctrl = self.user_web_mod.UserTaskConfigWebController(
                store=cfg_store,
                bindings=bindings,
                schedules=schedules,
                schema_cache=cache,
                client_factory=lambda: client,
                pin_store=pin_store,
                auto_daily_sync=_on_auto_daily_sync,
                max_pin_failures=2,
            )
            sess = cfg_store.create(
                user_id="10001",
                initial_game_id="okww",
                ttl_seconds=600,
                source_is_group=True,
            )
            self.assertFalse(hasattr(sess, "origin_event"))

            # Config link: crawler/preview GETs MUST NOT claim or lock out the user
            for _ in range(3):
                st_p1, html_p1, cfg_claim_get = ctrl.get_page(sess.token, None)
                self.assertEqual(st_p1, 200)
                self.assertIsNone(cfg_claim_get)
                self.assertEqual(sess.claim_id, "")
                self.assertIn("1***1", html_p1)
                self.assertIn('"pin_is_set": true', html_p1)
                # Editable auto-daily toggle is available on the config page
                self.assertIn("autoDailyToggle", html_p1)
                self.assertIn("autoDailyStatusBadge", html_p1)
                self.assertIn("autoDailyCmdHint", html_p1)
                self.assertIn("开启自动每日", html_p1)

            # Blocked before PIN verify
            st_pre, body_pre = await ctrl.get_state(sess.token, cookie_val=None)
            self.assertEqual(st_pre, 403)
            self.assertTrue(body_pre.get("need_pin_verify"))

            # Wrong PIN fails without claiming; right PIN unlocks AND mints claim cookie
            st_bad_pin, _, bad_claim = ctrl.verify_pin(sess.token, "1111", cookie_val=None)
            self.assertEqual(st_bad_pin, 403)
            self.assertIsNone(bad_claim)
            st_good_pin, _, cfg_claim = ctrl.verify_pin(sess.token, "8899", cookie_val=None)
            self.assertEqual(st_good_pin, 200)
            self.assertIsNotNone(cfg_claim)

            # Verified browser can reload GET with cookie; another browser without cookie gets 403 claim_conflict
            st_reload, _, _ = ctrl.get_page(sess.token, cfg_claim)
            self.assertEqual(st_reload, 200)
            st_p2, _, cfg_claim2 = ctrl.get_page(sess.token, None)
            self.assertEqual(st_p2, 403)
            self.assertIsNone(cfg_claim2)
            st_other_api, body_other_api = await ctrl.get_state(sess.token, cookie_val=None)
            self.assertEqual(st_other_api, 403)
            self.assertTrue(body_other_api.get("claim_conflict"))

            # State only exposes user 10001's accounts (never 20002) and includes per-game trigger
            st, state_body = await ctrl.get_state(sess.token, cookie_val=cfg_claim)
            self.assertEqual(st, 200)
            all_tags = [a["account_tag"] for g in state_body["games"] for a in g["accounts"]]
            self.assertIn("okww_10001_1", all_tags)
            self.assertNotIn("okww_20002_1", all_tags)
            okww_state = next(g for g in state_body["games"] if g["game_id"] == "okww")
            self.assertEqual(okww_state["trigger"], "okww")

            # Fetch OK-WW schema: strictly whitelisted to the 4 allowed tasks (TacetTask/MergeEchoTask stripped, GardenTask allowed!)
            st_okww, okww_schema = await ctrl.get_game_schema(sess.token, "okww", refresh=True, cookie_val=cfg_claim)
            self.assertEqual(st_okww, 200)
            okww_ids = [t["id"] for t in okww_schema["schema"]["tasks"]]
            self.assertEqual(okww_ids, ["DailyTask", "FarmEchoTask", "NightmareNestTask", "GardenTask"])
            self.assertNotIn("TacetTask", okww_ids)
            self.assertNotIn("MergeEchoTask", okww_ids)
            fields = okww_schema["schema"]["task_configs"]["DailyTask"]["fields"]
            exit_field = next(f for f in fields if f["key"] == "Exit After Task")
            self.assertTrue(exit_field["locked"])

            # Fetch BGI schema: keeps one_dragon, one_dragon:*, claim_daily_rewards; strips auto_domain/auto_fishing
            # AND strips hidden game-internal scheduler keys (auto_daily / scheduler_enabled)
            st_bgi, bgi_schema = await ctrl.get_game_schema(sess.token, "bgi", refresh=True, cookie_val=cfg_claim)
            self.assertEqual(st_bgi, 200)
            bgi_ids = [t["id"] for t in bgi_schema["schema"]["tasks"]]
            self.assertEqual(bgi_ids, ["one_dragon", "one_dragon:日常", "claim_daily_rewards"])
            self.assertEqual(bgi_schema["schema"]["one_dragon_configs"], ["方案A", "方案B"])
            bgi_fields = bgi_schema["schema"]["task_configs"]["one_dragon"]["fields"]
            self.assertEqual({f["key"] for f in bgi_fields}, {"RoundNum", "Enable"})
            self.assertNotIn("auto_daily", bgi_schema["schema"]["task_configs"]["one_dragon"]["config"])

            # Fetch M7A schema: strips game-internal `scheduled_tasks` (定时计划) both on fresh fetch and cached read
            st_m7a, m7a_schema = await ctrl.get_game_schema(sess.token, "m7a", refresh=True, cookie_val=cfg_claim)
            self.assertEqual(st_m7a, 200)
            m7a_field_keys = {f["key"] for f in m7a_schema["schema"]["task_configs"]["main"]["fields"]}
            self.assertEqual(m7a_field_keys, {"power_enable"})
            self.assertNotIn("scheduled_tasks", m7a_field_keys)
            # Simulate a pre-existing stale cache containing `scheduled_tasks` and verify `_filter_cached_schema` strips it
            cache.set(
                "m7a",
                {
                    "game_id": "m7a",
                    "tasks": [{"id": "main", "name": "日常总览"}],
                    "task_configs": {
                        "main": {
                            "mode": "fields",
                            "fields": [
                                {"key": "scheduled_tasks", "title": "定时计划"},
                                {"key": "power_enable", "title": "启用清体力"},
                            ],
                            "config": {"scheduled_tasks": [{"time": "05:00"}], "power_enable": True},
                        }
                    },
                },
            )
            st_m7a_cached, m7a_cached = await ctrl.get_game_schema(sess.token, "m7a", refresh=False, cookie_val=cfg_claim)
            self.assertEqual(st_m7a_cached, 200)
            self.assertEqual(
                {f["key"] for f in m7a_cached["schema"]["task_configs"]["main"]["fields"]},
                {"power_enable"},
            )
            self.assertNotIn("scheduled_tasks", m7a_cached["schema"]["task_configs"]["main"]["config"])

            # Disallowed task rejected on PUT /account with HTTP 400
            st_forbid, body_forbid = await ctrl.save_account_config(
                sess.token,
                {"game_id": "okww", "account_tag": "okww_10001_1", "tasks": ["DailyTask", "TacetTask"]},
                cookie_val=cfg_claim,
            )
            self.assertEqual(st_forbid, 400)
            self.assertIn("TacetTask", body_forbid["message"])

            # Cannot mutate another user's account
            st_cross, _ = await ctrl.save_account_config(
                sess.token,
                {"game_id": "okww", "account_tag": "okww_20002_1", "tasks": ["DailyTask"]},
                cookie_val=cfg_claim,
            )
            self.assertEqual(st_cross, 404)

            # Save own config cleanly: enforces locked field, strips hidden scheduler keys,
            # and applies explicit `auto_daily` changes from the web panel.
            st_save, saved_body = await ctrl.save_account_config(
                sess.token,
                {
                    "game_id": "okww",
                    "account_tag": "okww_10001_1",
                    "auto_daily": True,
                    "tasks": ["DailyTask"],
                    "task_configs": {
                        "DailyTask": {"Exit After Task": False, "Use Stamina": False, "scheduled_tasks": [{"t": 1}]}
                    },
                    "extra_options": {"workflow_name": "daily_flow"},
                },
                cookie_val=cfg_claim,
            )
            self.assertEqual(st_save, 200)
            self.assertTrue(saved_body["account"]["auto_daily"])
            self.assertGreater(saved_body["account"]["auto_daily_order"], 0)
            self.assertTrue(saved_body["account"]["task_configs"]["DailyTask"]["Exit After Task"])
            self.assertFalse(saved_body["account"]["task_configs"]["DailyTask"]["Use Stamina"])
            self.assertNotIn("scheduled_tasks", saved_body["account"]["task_configs"]["DailyTask"])
            self.assertEqual(
                sync_events,
                [("okww", "10001", "okww_10001_1", True, None)],
            )

            # Verify disk persistence survives a brand-new CGMBindingStore reload
            reloaded_bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            reloaded_acc = reloaded_bindings.resolve_account("okww", "10001", "okww_10001_1")
            assert reloaded_acc is not None
            self.assertTrue(reloaded_acc.auto_daily)
            self.assertGreater(reloaded_acc.auto_daily_order, 0)
            self.assertEqual(reloaded_acc.tasks, ["DailyTask"])
            self.assertFalse(reloaded_acc.task_configs["DailyTask"]["Use Stamina"])
            self.assertTrue(reloaded_acc.task_configs["DailyTask"]["Exit After Task"])
            self.assertNotIn("scheduled_tasks", reloaded_acc.task_configs["DailyTask"])
            self.assertEqual(reloaded_acc.extra_options.get("workflow_name"), "daily_flow")

            # The web panel can also turn auto_daily off explicitly.
            bindings.set_auto_daily("okww", "10001", "okww_10001_1", enabled=True)
            before_acc = bindings.resolve_account("okww", "10001", "okww_10001_1")
            assert before_acc is not None
            self.assertTrue(before_acc.auto_daily)
            orig_order = before_acc.auto_daily_order
            self.assertGreater(orig_order, 0)

            st_preserve, preserve_body = await ctrl.save_account_config(
                sess.token,
                {
                    "game_id": "okww",
                    "account_tag": "okww_10001_1",
                    "auto_daily": False,
                    "tasks": ["DailyTask", "FarmEchoTask"],
                },
                cookie_val=cfg_claim,
            )
            self.assertEqual(st_preserve, 200)
            self.assertFalse(preserve_body["account"]["auto_daily"])
            self.assertEqual(preserve_body["account"]["auto_daily_order"], 0)
            self.assertEqual(preserve_body["account"]["tasks"], ["DailyTask", "FarmEchoTask"])
            self.assertEqual(len(sync_events), 2)
            self.assertEqual(
                sync_events[1],
                ("okww", "10001", "okww_10001_1", False, None),
            )

            # Omitting auto_daily (older clients / chat-command enabled account) preserves it.
            bindings.set_auto_daily("okww", "10001", "okww_10001_1", enabled=True)
            before_acc = bindings.resolve_account("okww", "10001", "okww_10001_1")
            assert before_acc is not None
            orig_order = before_acc.auto_daily_order
            self.assertTrue(before_acc.auto_daily)
            self.assertGreater(orig_order, 0)
            st_keep, keep_body = await ctrl.save_account_config(
                sess.token,
                {
                    "game_id": "okww",
                    "account_tag": "okww_10001_1",
                    "tasks": ["DailyTask"],
                },
                cookie_val=cfg_claim,
            )
            self.assertEqual(st_keep, 200)
            self.assertTrue(keep_body["account"]["auto_daily"])
            self.assertEqual(keep_body["account"]["auto_daily_order"], orig_order)
            self.assertEqual(len(sync_events), 2)

            # HTTPS cookie detection helper
            class _Req:
                def __init__(self, scheme: str, xfp: str = "") -> None:
                    self.url = type("U", (), {"scheme": scheme})()
                    self.headers = {"x-forwarded-proto": xfp} if xfp else {}

            self.assertTrue(self.user_web_mod._is_https_request(_Req("https")))
            self.assertTrue(self.user_web_mod._is_https_request(_Req("http", "https")))
            self.assertFalse(self.user_web_mod._is_https_request(_Req("http")))

    async def test_admin_static_assets_locales_and_route_type_hints(self) -> None:
        static_dir = ROOT / "CloudGameUID" / "web" / "admin"
        self.assertTrue(static_dir.is_dir())
        allowed_suffixes = {".html", ".js", ".css", ".json", ".png", ".svg", ".ico"}
        for f in static_dir.rglob("*"):
            if f.is_file():
                self.assertIn(f.suffix.lower(), allowed_suffixes, f"Disallowed file in static_dir: {f}")

        zh = json.loads((static_dir / "locales" / "zh-CN.json").read_text(encoding="utf-8"))
        en = json.loads((static_dir / "locales" / "en-US.json").read_text(encoding="utf-8"))
        ja = json.loads((static_dir / "locales" / "ja-JP.json").read_text(encoding="utf-8"))
        self.assertEqual(_collect_leaf_keys(zh), _collect_leaf_keys(en))
        self.assertEqual(_collect_leaf_keys(zh), _collect_leaf_keys(ja))

        registered_user_routes: list = []

        class _FakeApp:
            def _reg(self, method: str, path: str):
                def deco(fn):
                    registered_user_routes.append((method, path, fn))
                    return fn
                return deco

            def get(self, path: str, **_kw):
                return self._reg("GET", path)

            def post(self, path: str, **_kw):
                return self._reg("POST", path)

            def put(self, path: str, **_kw):
                return self._reg("PUT", path)

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            cache = self.schedules_mod.CGMSchemaCacheStore(Path(tmp) / "c.json")
            login_ctrl = self.user_web_mod.UnifiedLoginWebController()
            cfg_ctrl = self.user_web_mod.UserTaskConfigWebController(
                store=self.user_web_mod.UserTaskConfigSessionStore(),
                bindings=bindings,
                schedules=schedules,
                schema_cache=cache,
                client_factory=lambda: None,  # type: ignore[arg-type, return-value]
            )
            fake_app = _FakeApp()
            self.user_web_mod.register_cgm_user_routes(
                login_controller=login_ctrl,
                config_controller=cfg_ctrl,
                app=fake_app,
            )
            self.assertGreaterEqual(len(registered_user_routes), 20)
            for method, path, fn in registered_user_routes:
                self.assertTrue(path.startswith("/api/cloudgameuid/u/"), f"Bad route prefix: {path}")
                hints = typing.get_type_hints(fn, fn.__globals__)
                self.assertIsInstance(hints, dict, f"Failed type hints on {method} {path}")

            # Route-level verification of deferred cookie setting on POST /verify-pin (HTTP & HTTPS proxy)
            route_map = {(m, p): fn for m, p, fn in registered_user_routes}
            login_sess = login_ctrl.store.create(
                game_id="okww",
                game_label="鸣潮 (OK-WW)",
                user_id="555666",
                alias="A1",
                account_tag="okww_555666_a1",
                cgm_task_id="t_route_1",
                client=None,  # type: ignore[arg-type]
                login_modes=["phone_sms"],
                source_is_group=True,
            )
            cfg_sess = cfg_ctrl.store.create(
                user_id="555666",
                initial_game_id="okww",
                source_is_group=True,
            )

            class _MockRouteRequest:
                def __init__(self, *, body: dict | None = None, cookies: dict[str, str] | None = None, scheme: str = "http", xfp: str = "") -> None:
                    self._body = body or {}
                    self.cookies = dict(cookies or {})
                    self.url = type("U", (), {"scheme": scheme})()
                    self.headers = {"x-forwarded-proto": xfp} if xfp else {}

                async def json(self) -> Any:
                    return self._body

            login_get = route_map[("GET", "/api/cloudgameuid/u/login/{auth_token}")]
            login_verify = route_map[("POST", "/api/cloudgameuid/u/api/login/{auth_token}/verify-pin")]
            cfg_get = route_map[("GET", "/api/cloudgameuid/u/config/{config_token}")]
            cfg_verify = route_map[("POST", "/api/cloudgameuid/u/api/config/{config_token}/verify-pin")]

            def _resp_cookies(resp: Any) -> dict[str, dict[str, Any]]:
                if hasattr(resp, "_cookies"):
                    return dict(resp._cookies)
                parsed: dict[str, dict[str, Any]] = {}
                for k_bytes, v_bytes in getattr(resp, "raw_headers", []):
                    if k_bytes.lower() != b"set-cookie":
                        continue
                    parts = [p.strip() for p in v_bytes.decode("latin1").split(";")]
                    if not parts or "=" not in parts[0]:
                        continue
                    cname, cval = parts[0].split("=", 1)
                    attrs: dict[str, Any] = {"value": cval, "httponly": False, "secure": False, "samesite": "", "path": ""}
                    for attr in parts[1:]:
                        low = attr.lower()
                        if low == "httponly":
                            attrs["httponly"] = True
                        elif low == "secure":
                            attrs["secure"] = True
                        elif low.startswith("samesite="):
                            attrs["samesite"] = attr.split("=", 1)[1].strip().lower()
                        elif low.startswith("path="):
                            attrs["path"] = attr.split("=", 1)[1].strip()
                    parsed[cname] = attrs
                return parsed

            # 1) Multiple crawler GETs must NOT set any cookie or lock the session
            for _ in range(2):
                r_l = await login_get(login_sess.token, _MockRouteRequest(scheme="http", xfp="https"))
                self.assertEqual(r_l.status_code, 200)
                self.assertEqual(r_l.headers.get("Cache-Control"), "no-store")
                self.assertEqual(_resp_cookies(r_l), {})
                r_c = await cfg_get(cfg_sess.token, _MockRouteRequest(scheme="http"))
                self.assertEqual(r_c.status_code, 200)
                self.assertEqual(_resp_cookies(r_c), {})

            # 2) POST /verify-pin sets first-time 4-digit PIN & mints HttpOnly claim cookie (HTTPS -> secure=True, HTTP -> False)
            r_lv = await login_verify(
                login_sess.token,
                _MockRouteRequest(body={"pin": "4321"}, scheme="http", xfp="https"),
            )
            self.assertEqual(r_lv.status_code, 200)
            l_cookie = _resp_cookies(r_lv).get(self.user_web_mod.LOGIN_CLAIM_COOKIE)
            assert l_cookie is not None
            self.assertTrue(l_cookie["httponly"])
            self.assertTrue(l_cookie["secure"])
            self.assertEqual(l_cookie["samesite"], "lax")
            self.assertEqual(l_cookie["path"], "/api/cloudgameuid/u/")

            r_cv = await cfg_verify(
                cfg_sess.token,
                _MockRouteRequest(body={"pin": "4321"}, scheme="http"),
            )
            self.assertEqual(r_cv.status_code, 200)
            c_cookie = _resp_cookies(r_cv).get(self.user_web_mod.CONFIG_CLAIM_COOKIE)
            assert c_cookie is not None
            self.assertTrue(c_cookie["httponly"])
            self.assertFalse(c_cookie["secure"])
            self.assertEqual(c_cookie["samesite"], "lax")

            # 3) Another browser without cookie is now blocked with 403; verified browser with cookie gets 200
            r_l_other = await login_get(login_sess.token, _MockRouteRequest())
            self.assertEqual(r_l_other.status_code, 403)
            r_l_same = await login_get(
                login_sess.token,
                _MockRouteRequest(cookies={self.user_web_mod.LOGIN_CLAIM_COOKIE: l_cookie["value"]}),
            )
            self.assertEqual(r_l_same.status_code, 200)

            r_c_other = await cfg_get(cfg_sess.token, _MockRouteRequest())
            self.assertEqual(r_c_other.status_code, 403)
            r_c_same = await cfg_get(
                cfg_sess.token,
                _MockRouteRequest(cookies={self.user_web_mod.CONFIG_CLAIM_COOKIE: c_cookie["value"]}),
            )
            self.assertEqual(r_c_same.status_code, 200)

            # CSS & JS sanity: zero unsafe innerHTML, high-contrast primary buttons, zero Hub CSS-var collisions
            admin_js = (static_dir / "app.js").read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", admin_js, "web/admin/app.js must not use innerHTML")

            admin_css = (static_dir / "app.css").read_text(encoding="utf-8")
            self.assertIn("#2563eb", admin_css)
            self.assertNotIn("hsl(var(--primary", admin_css)
            self.assertNotIn("prefers-color-scheme", admin_css)
            # Never define Hub-injected variable names (--accent, --primary, --secondary, etc.) in app.css
            # because gshub-plugin.js overwrites them inline with raw HSL triplets (breaking background colors!)
            hub_var_names = (
                "--accent",
                "--accent-foreground",
                "--primary",
                "--primary-foreground",
                "--secondary",
                "--secondary-foreground",
                "--muted",
                "--muted-foreground",
                "--background",
                "--foreground",
                "--card",
                "--border",
            )
            for hub_var in hub_var_names:
                self.assertIsNone(
                    re.search(rf"(?<![\w-]){re.escape(hub_var)}\s*:", admin_css),
                    f"app.css must not define Hub-colliding CSS variable {hub_var}",
                )
            for tpl_name in ("unified_login.html", "user_task_config.html"):
                tpl = (ROOT / "CloudGameUID" / "cloudgameuid_manager" / "templates" / tpl_name).read_text(encoding="utf-8")
                self.assertIn("/verify-pin", tpl)
                self.assertIn("cg重置密码", tpl)
                self.assertIn("#2563eb", tpl)
                self.assertNotIn("/verify-qq", tpl)
                self.assertNotIn("qqGateCard", tpl)

    def test_personal_task_whitelist_enforced_for_all_five_games(self) -> None:
        is_allowed = self.schedules_mod.is_task_allowed_for_game
        normalize = self.user_web_mod.normalize_game_schema

        cases = [
            (
                "okww",
                ["DailyTask", "FarmEchoTask", "NightmareNestTask", "GardenTask"],
                ["TacetTask", "ForgeryTask", "SimulationTask", "CultivationTask", "MergeEchoTask", "GalGameTask"],
            ),
            (
                "m7a",
                [
                    "main",
                    "routine",
                    "daily",
                    "power",
                    "universe",
                    "divergent",
                    "currencywars",
                    "unknowable",
                    "forgottenhall",
                    "purefiction",
                    "apocalyptic",
                ],
                [
                    "divergentloop",
                    "divergenttemp",
                    "currencywarsloop",
                    "currencywarstemp",
                    "unknowabletemp",
                    "fight",
                    "redemption",
                    "kitchen",
                    "character_export",
                    "game",
                    "notify",
                    "screen_test",
                ],
            ),
            (
                "okef",
                ["DailyTask", "ActivityRewardTask"],
                ["MailTask", "CraftWeaponTask", "EnvironmentMonitoringPhotoTask", "TestStartGame", "DiagnosisTask", "FarmRelatedTask"],
            ),
            (
                "oknte",
                ["DailyRoutineTask", "AnomalyTask", "AnomalyHunter", "AnomalyPilgrimage"],
                ["LauncherTask", "FishingTask", "RhythmTask", "VolleyballTask", "DartTask", "AutoHeistTask", "DebugCharTask"],
            ),
            (
                "bgi",
                ["one_dragon", "one_dragon:日常配置", "claim_daily_rewards"],
                ["auto_domain", "auto_ley_line_outcrop", "auto_wood", "auto_fishing", "auto_cook", "get_grid_icons"],
            ),
        ]
        for gid, allowed_list, blocked_list in cases:
            for tid in allowed_list:
                self.assertTrue(is_allowed(gid, tid), f"{gid} should allow {tid}")
            for tid in blocked_list:
                self.assertFalse(is_allowed(gid, tid), f"{gid} should block {tid}")
            raw_tasks = [{"id": tid, "name": tid} for tid in (*allowed_list, *blocked_list)]
            raw_cfgs = {tid: {"config": {"k": 1}} for tid in (*allowed_list, *blocked_list)}
            schema = normalize(gid, raw_tasks, raw_cfgs)
            self.assertEqual([t["id"] for t in schema["tasks"]], allowed_list)
            self.assertEqual(set(schema["task_configs"].keys()), set(allowed_list))

        # Legacy binding file containing disallowed tasks is cleanly sanitized on load
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "legacy_b.json"
            p.write_text(
                json.dumps(
                    {
                        "games": {
                            "okww": {
                                "users": {
                                    "10001": {
                                        "active_alias": "A1",
                                        "accounts": [
                                            {
                                                "game_id": "okww",
                                                "alias": "A1",
                                                "account_tag": "okww_10001_a1",
                                                "bound_at": "2026-01-01T00:00:00+08:00",
                                                "last_login_at": "2026-01-01T00:00:00+08:00",
                                                "session_valid": True,
                                                "tasks": ["TacetTask", "GardenTask", "MergeEchoTask"],
                                                "task_configs": {
                                                    "TacetTask": {"a": 1},
                                                    "GardenTask": {"b": 2},
                                                },
                                            },
                                            {
                                                "game_id": "okww",
                                                "alias": "A2",
                                                "account_tag": "okww_10001_a2",
                                                "bound_at": "2026-01-01T00:00:00+08:00",
                                                "last_login_at": "2026-01-01T00:00:00+08:00",
                                                "session_valid": True,
                                                "tasks": ["TacetTask", "MergeEchoTask"],
                                                "task_configs": {
                                                    "TacetTask": {"a": 1},
                                                },
                                            },
                                        ],
                                    }
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            store = self.bindings_mod.CGMBindingStore(p)
            acc = store.resolve_account("okww", "10001", "A1")
            assert acc is not None
            self.assertEqual(acc.tasks, ["GardenTask"])
            self.assertEqual(list(acc.task_configs.keys()), ["GardenTask"])
            acc2 = store.resolve_account("okww", "10001", "A2")
            assert acc2 is not None
            self.assertEqual(acc2.tasks, ["DailyTask"])
            self.assertEqual(list(acc2.task_configs.keys()), [])

    async def test_admin_controller_hot_reschedule_and_legacy_deprecation_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res_root = Path(tmp) / "CloudGameUID"
            res_root.mkdir(parents=True, exist_ok=True)
            registered_svs: list[tuple[str, dict, str]] = []
            scheduled_jobs: list[tuple[str, dict]] = []
            registered_pages: list[dict] = []
            registered_admin_routes: list[tuple[str, str, object]] = []

            class _FakeSV:
                def __init__(self, name: str, **kwargs):
                    self.name = name
                    self.kwargs = kwargs

                def on_regex(self, pattern: str, **_kw):
                    def deco(fn):
                        registered_svs.append((self.name, self.kwargs, pattern))
                        return fn
                    return deco

            class _FakeScheduler:
                def add_job(self, func, trigger, **kwargs):
                    _ = func, trigger
                    scheduled_jobs.append((kwargs.get("id", ""), kwargs))

                def remove_job(self, job_id: str):
                    _ = job_id

                def scheduled_job(self, *_args, **kwargs):
                    def deco(fn):
                        scheduled_jobs.append((kwargs.get("id", fn.__name__), kwargs))
                        return fn
                    return deco

            class _DummyField:
                def __init__(self, title, desc, data=None, **kw):
                    self.title = title
                    self.desc = desc
                    self.data = data
                    self.kw = kw

            class _DummyStringConfig:
                def __init__(self, _name, _path, default):
                    self._default = {k: _DummyField(v.title, v.desc, v.data, **v.kw) for k, v in default.items()}

                def get_config(self, key: str):
                    return self._default[key]

                def set_config(self, key: str, value):
                    self._default[key].data = value
                    return True

            class _FakeDepends:
                def __init__(self, dep):
                    self.dependency = dep

            def _fake_require_admin():
                return {"role": "admin"}

            class _FakePluginAPI:
                def __init__(self, plugin=None, *, prefix=None, auth=True, tag=None):
                    _ = tag
                    self.prefix = prefix or f"/api/{(plugin or 'plugin').lower()}"
                    self.auth = auth

                def _reg(self, method, path):
                    def deco(fn):
                        registered_admin_routes.append((method, self.prefix + path, fn))
                        return fn
                    return deco

                def get(self, path):
                    return self._reg("GET", path)

                def post(self, path):
                    return self._reg("POST", path)

                def put(self, path):
                    return self._reg("PUT", path)

                def delete(self, path):
                    return self._reg("DELETE", path)

            def _fake_register_plugin_page(**kwargs):
                registered_pages.append(kwargs)

            stubs = {
                "httpx": _httpx_stub(),
                "fastapi": stub_module("fastapi", Depends=_FakeDepends),
                "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=_FakeScheduler()),
                "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
                "gsuid_core.data_store": stub_module("gsuid_core.data_store", get_res_path=lambda _name: res_root),
                "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
                "gsuid_core.subscribe": stub_module("gsuid_core.subscribe", Subscribe=object, gs_subscribe=object()),
                "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_FakeSV),
                "gsuid_core.webconsole.app_app": stub_module("gsuid_core.webconsole.app_app", app=None),
                "gsuid_core.webconsole.web_api": stub_module("gsuid_core.webconsole.web_api", require_admin=_fake_require_admin),
                "gsuid_core.webconsole.plugin_page": stub_module(
                    "gsuid_core.webconsole.plugin_page",
                    PluginAPI=_FakePluginAPI,
                    register_plugin_page=_fake_register_plugin_page,
                    api_ok=lambda data, msg="ok": {"status": 0, "msg": msg, "data": data},
                    api_fail=lambda msg, status=1: {"status": status, "msg": msg, "data": None},
                ),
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

            loaded = load_modules(
                [
                    "CloudGameUID/utils/resource/RESOURCE_PATH.py",
                    "CloudGameUID/utils/sender.py",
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
                stubs,
            )

            cfg_def = loaded["CloudGameUID/cloudgameuid_config/config_default.py"]
            cg_cfg = loaded["CloudGameUID/cloudgameuid_config/cg_config.py"]
            mgr_init = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]

            # Secret & Deprecation markers
            self.assertTrue(cfg_def.CONFIG_DEFAULT["CGMAccessToken"].kw.get("secret"))
            self.assertTrue(cfg_def.CONFIG_DEFAULT["SRAServerUrl"].title.startswith("[已废弃]"))
            self.assertTrue(cfg_def.CONFIG_DEFAULT["OKWWServerUrl"].title.startswith("[已废弃]"))

            # Legacy compatibility vs CGM precedence
            cg_cfg.cgconfig.set_config("OKWWServerUrl", "http://127.0.0.1:5074")
            self.assertTrue(cg_cfg.is_legacy_okww_active())
            cg_cfg.cgconfig.set_config("CGMServerUrl", "http://127.0.0.1:15080")
            self.assertFalse(cg_cfg.is_legacy_okww_active())
            cg_cfg.cgconfig.set_config("EnableLegacyDirectAdapters", True)
            self.assertTrue(cg_cfg.is_legacy_okww_active())

            # Plugin page registered with 3 locales and clean static_dir
            self.assertEqual(len(registered_pages), 1)
            self.assertEqual(registered_pages[0]["page_id"], "console")
            self.assertEqual(set(registered_pages[0]["title_i18n"].keys()), {"zh-CN", "en-US", "ja-JP"})

            # All admin API routes resolve type hints cleanly in module globals
            self.assertGreaterEqual(len(registered_admin_routes), 12)
            for method, path, fn in registered_admin_routes:
                self.assertTrue(path.startswith("/api/cloudgameuid/admin/"))
                hints = typing.get_type_hints(fn, fn.__globals__)
                self.assertIsInstance(hints, dict, f"Bad hints on {method} {path}")

            # Updating schedule via admin controller hot-reschedules APScheduler job AND persists to disk
            before_jobs = len(scheduled_jobs)
            ok, _, saved = mgr_init._ADMIN_CONTROLLER.update_schedule(
                "oknte",
                {
                    "auto_daily_enabled": True,
                    "auto_daily_time": "08:20",
                    "task_timeout_minutes": 50,
                    "trigger": "nte",
                    "default_tasks": ["DailyRoutineTask"],
                },
            )
            self.assertTrue(ok)
            self.assertEqual(saved["auto_daily_time"], "08:20")
            self.assertEqual(len(scheduled_jobs), before_jobs + 1)
            self.assertEqual(scheduled_jobs[-1][0], "cloudgameuid_cgm_daily_oknte")
            self.assertEqual(scheduled_jobs[-1][1]["hour"], 8)
            self.assertEqual(scheduled_jobs[-1][1]["minute"], 20)
            self.assertTrue(scheduled_jobs[-1][1]["replace_existing"])

            # Verify schedule persistence survives a fresh CGMGameScheduleStore reload from disk
            reloaded_sched_store = loaded["CloudGameUID/cloudgameuid_manager/schedules.py"].CGMGameScheduleStore(
                mgr_init._SCHEDULE_STORE.path
            )
            reloaded_oknte = reloaded_sched_store.get("oknte")
            self.assertEqual(reloaded_oknte.auto_daily_time, "08:20")
            self.assertEqual(reloaded_oknte.task_timeout_minutes, 50)
            self.assertEqual(reloaded_oknte.trigger, "nte")
            self.assertEqual(reloaded_oknte.default_tasks, ["DailyRoutineTask"])

            # Invalid schedule update is rejected without clobbering saved disk state
            ok_bad, err_bad, _ = mgr_init._ADMIN_CONTROLLER.update_schedule(
                "oknte",
                {"task_timeout_minutes": 999, "default_tasks": []},
            )
            self.assertFalse(ok_bad)
            self.assertTrue(err_bad)
            self.assertEqual(reloaded_sched_store.get("oknte").task_timeout_minutes, 50)

            # Verification-free PIN reset clears PIN hash & revokes active user sessions
            mgr_init._PIN_STORE.set_pin("334455", "7890")
            s_login = mgr_init.CGM_LOGIN_STORE.create(
                game_id="okww",
                game_label="鸣潮",
                user_id="334455",
                alias="A1",
                account_tag="okww_334455_a1",
                cgm_task_id="t_r1",
                client=None,  # type: ignore[arg-type]
                login_modes=["phone_sms"],
            )
            s_cfg = mgr_init.CGM_CONFIG_STORE.create(user_id="334455", initial_game_id="okww")
            reset_msg = mgr_init.reset_user_pin("334455", cmd_hint="cg")
            self.assertIn("已重置", reset_msg)
            self.assertFalse(mgr_init._PIN_STORE.has_pin("334455"))
            self.assertIsNone(mgr_init.CGM_LOGIN_STORE.get(s_login.token))
            self.assertIsNone(mgr_init.CGM_CONFIG_STORE.get(s_cfg.token))

            # Per-game reset_pin command parser
            self.assertEqual(mgr_init.parse_game_command("okww重置密码", "okww"), (True, "reset_pin", ""))
            self.assertEqual(mgr_init.parse_game_command("m7a忘记密码", "m7a"), (True, "reset_pin", ""))

            # Natural chat must not match any CGM per-game SV regex
            for sv_name, _, pattern in registered_svs:
                for chat in ("你好", "okww好玩吗", "m7a是什么", "bgi攻略", "okef怎么样", "oknte什么时候公测"):
                    self.assertIsNone(re.search(pattern, chat), f"{sv_name} matched chat: {chat}")

    async def test_admin_bound_accounts_and_auto_daily_management(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res_root = Path(tmp) / "CloudGameUID"
            res_root.mkdir(parents=True, exist_ok=True)
            registered_admin_routes: list[tuple[str, str, Any]] = []
            sub_rows: list[dict[str, Any]] = []

            class _FakeSubRow:
                def __init__(self, row: dict[str, Any]) -> None:
                    for k, v in row.items():
                        setattr(self, k, v)

            class _FakeSubscribe:
                @classmethod
                async def get_all_data(cls):
                    return [_FakeSubRow(r) for r in list(sub_rows)]

                @classmethod
                async def delete_row(cls, **kwargs):
                    uid = str(kwargs.get("user_id") or "")
                    task_name = str(kwargs.get("task_name") or "")
                    sub_uid = kwargs.get("uid")
                    before = len(sub_rows)
                    sub_rows[:] = [
                        r
                        for r in sub_rows
                        if not (
                            str(r.get("user_id") or "") == uid
                            and str(r.get("task_name") or "") == task_name
                            and (sub_uid is None or str(r.get("uid") or "") == str(sub_uid))
                        )
                    ]
                    return before - len(sub_rows)

            class _FakeDepends:
                def __init__(self, dep):
                    self.dependency = dep

            def _fake_require_admin():
                return {"role": "admin"}

            class _FakePluginAPI:
                def __init__(self, plugin=None, *, prefix=None, auth=True, tag=None):
                    _ = tag
                    self.prefix = prefix or f"/api/{(plugin or 'plugin').lower()}"
                    self.auth = auth

                def _reg(self, method, path):
                    def deco(fn):
                        registered_admin_routes.append((method, self.prefix + path, fn))
                        return fn

                    return deco

                def get(self, path):
                    return self._reg("GET", path)

                def post(self, path):
                    return self._reg("POST", path)

                def put(self, path):
                    return self._reg("PUT", path)

                def delete(self, path):
                    return self._reg("DELETE", path)

            class _DummyField:
                def __init__(self, title, desc, data=None, **kw):
                    self.title = title
                    self.desc = desc
                    self.data = data
                    self.kw = kw

            class _DummyStringConfig:
                def __init__(self, _name, _path, default):
                    self._default = {k: _DummyField(v.title, v.desc, v.data, **v.kw) for k, v in default.items()}

                def get_config(self, key: str):
                    return self._default[key]

                def set_config(self, key: str, value):
                    self._default[key].data = value
                    return True

            class _FakeSV:
                def __init__(self, name: str, **kwargs):
                    self.name = name
                    self.kwargs = kwargs

                def on_regex(self, pattern: str, **_kw):
                    def deco(fn):
                        return fn

                    return deco

            class _FakeScheduler:
                def add_job(self, *_a, **_kw):
                    return None

                def remove_job(self, *_a, **_kw):
                    return None

            stubs = {
                "httpx": _httpx_stub(),
                "fastapi": stub_module("fastapi", Depends=_FakeDepends),
                "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=_FakeScheduler()),
                "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
                "gsuid_core.data_store": stub_module("gsuid_core.data_store", get_res_path=lambda _name: res_root),
                "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
                "gsuid_core.subscribe": stub_module("gsuid_core.subscribe", Subscribe=_FakeSubscribe, gs_subscribe=object()),
                "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_FakeSV),
                "gsuid_core.webconsole.app_app": stub_module("gsuid_core.webconsole.app_app", app=None),
                "gsuid_core.webconsole.web_api": stub_module("gsuid_core.webconsole.web_api", require_admin=_fake_require_admin),
                "gsuid_core.webconsole.plugin_page": stub_module(
                    "gsuid_core.webconsole.plugin_page",
                    PluginAPI=_FakePluginAPI,
                    register_plugin_page=lambda **_kw: None,
                    api_ok=lambda data, msg="ok": {"status": 0, "msg": msg, "data": data},
                    api_fail=lambda msg, status=1: {"status": status, "msg": msg, "data": None},
                ),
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

            loaded = load_modules(
                [
                    "CloudGameUID/utils/resource/RESOURCE_PATH.py",
                    "CloudGameUID/utils/sender.py",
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
                stubs,
            )

            mgr_init = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]
            bindings = mgr_init._BINDING_STORE
            route_map = {(m, p): fn for m, p, fn in registered_admin_routes}

            # Verify all 4 new admin endpoints are registered & guarded by Depends(require_admin)
            expected_routes = [
                ("GET", "/api/cloudgameuid/admin/accounts"),
                ("POST", "/api/cloudgameuid/admin/accounts/auto-daily"),
                ("POST", "/api/cloudgameuid/admin/accounts/remove"),
                ("POST", "/api/cloudgameuid/admin/subscriptions/remove"),
            ]
            import inspect

            for key in expected_routes:
                self.assertIn(key, route_map, f"Missing admin route {key}")
                fn = route_map[key]
                sig = inspect.signature(fn)
                self.assertIn("_admin", sig.parameters)
                dep = sig.parameters["_admin"].default
                self.assertIsInstance(dep, _FakeDepends)
                self.assertIs(dep.dependency, _fake_require_admin)

            # Seed bindings across 2 games & multiple aliases + an orphan subscription
            bindings.bind_account("okww", "10001", "大号", "okww_10001_main", set_active=True, session_valid=True)
            bindings.bind_account("okww", "10001", "小号", "okww_10001_alt", set_active=False, session_valid=True)
            bindings.bind_account("bgi", "20002", "原神号", "bgi_20002_ys", set_active=True, session_valid=False)
            bindings.set_auto_daily("okww", "10001", "大号", enabled=True)
            bindings.set_auto_daily("okww", "10001", "小号", enabled=True)

            sub_rows.extend(
                [
                    {
                        "user_id": "10001",
                        "task_name": "[云游戏CGM自动每日][okww]okww_10001_main",
                        "uid": "okww_10001_main",
                        "user_type": "group",
                        "group_id": "8888",
                        "bot_id": "onebot",
                        "extra_message": "okww:大号",
                    },
                    {
                        "user_id": "99999",
                        "task_name": "[云游戏CGM自动每日][m7a]m7a_99999_old",
                        "uid": "m7a_99999_old",
                        "user_type": "direct",
                        "group_id": "",
                        "bot_id": "onebot",
                        "extra_message": "m7a:旧号",
                    },
                ]
            )

            class _Req:
                def __init__(self, body: dict[str, Any]) -> None:
                    self._body = body

                async def json(self) -> Any:
                    return self._body

            list_fn = route_map[("GET", "/api/cloudgameuid/admin/accounts")]
            auto_fn = route_map[("POST", "/api/cloudgameuid/admin/accounts/auto-daily")]
            rm_acc_fn = route_map[("POST", "/api/cloudgameuid/admin/accounts/remove")]
            rm_sub_fn = route_map[("POST", "/api/cloudgameuid/admin/subscriptions/remove")]

            # 1) GET /admin/accounts (unfiltered & filtered)
            res_all = await list_fn()
            self.assertEqual(res_all["status"], 0)
            data_all = res_all["data"]
            self.assertEqual(data_all["total_accounts"], 3)
            self.assertEqual(data_all["auto_daily_accounts"], 2)
            self.assertEqual(data_all["total_subscriptions"], 2)
            self.assertEqual(len(data_all["accounts"]), 3)
            self.assertEqual(len(data_all["orphan_subscriptions"]), 1)
            self.assertEqual(data_all["orphan_subscriptions"][0]["user_id"], "99999")
            self.assertEqual(data_all["orphan_subscriptions"][0]["game_id"], "m7a")
            okww_rows = [a for a in data_all["accounts"] if a["game_id"] == "okww"]
            self.assertTrue(all(a["subscribe_active"] for a in okww_rows))

            res_filtered = await list_fn(game_id="okww", only_auto_daily=True)
            self.assertEqual(len(res_filtered["data"]["accounts"]), 2)
            self.assertEqual(len(res_filtered["data"]["orphan_subscriptions"]), 0)

            # 2) Multi-alias auto-daily disable: disabling 小号 keeps gs_subscribe because 大号 still has auto_daily=True
            res_off1 = await auto_fn(_Req({"game_id": "okww", "user_id": "10001", "alias": "小号", "enabled": False}))
            self.assertEqual(res_off1["status"], 0)
            self.assertFalse(res_off1["data"]["subscribe_deleted"])
            self.assertTrue(res_off1["data"]["remaining_auto_daily"])
            self.assertEqual(len(sub_rows), 2)

            # Disabling 大号 (last auto_daily alias) deletes gs_subscribe for (okww, 10001)
            res_off2 = await auto_fn(_Req({"game_id": "okww", "user_id": "10001", "alias": "大号", "enabled": False}))
            self.assertEqual(res_off2["status"], 0)
            self.assertTrue(res_off2["data"]["subscribe_deleted"])
            self.assertFalse(res_off2["data"]["remaining_auto_daily"])
            self.assertEqual(len(sub_rows), 1)
            self.assertEqual(sub_rows[0]["user_id"], "99999")

            # Disk persistence check
            reloaded = loaded["CloudGameUID/cloudgameuid_manager/bindings.py"].CGMBindingStore(bindings.path)
            self.assertFalse(reloaded.has_any_auto_daily("okww", "10001"))

            # Re-enabling auto_daily on valid session works and notes missing chat subscribe target
            res_on1 = await auto_fn(_Req({"game_id": "okww", "user_id": "10001", "alias": "大号", "enabled": True}))
            self.assertEqual(res_on1["status"], 0)
            self.assertTrue(res_on1["data"]["auto_daily"])
            self.assertTrue(res_on1["data"]["needs_chat_resubscribe"])

            # Enabling auto_daily on invalid session is rejected
            res_on_inv = await auto_fn(_Req({"game_id": "bgi", "user_id": "20002", "alias": "原神号", "enabled": True}))
            self.assertNotEqual(res_on_inv["status"], 0)

            # 3) Remove active account: promotes remaining alias to active, deletes gs_subscribe, revokes web sessions
            sub_rows.append(
                {
                    "user_id": "10001",
                    "task_name": "[云游戏CGM自动每日][okww]okww_10001_main",
                    "uid": "okww_10001_main",
                    "user_type": "group",
                    "group_id": "8888",
                    "bot_id": "onebot",
                    "extra_message": "okww:大号",
                }
            )
            login_10001 = mgr_init.CGM_LOGIN_STORE.create(
                game_id="okww",
                game_label="鸣潮",
                user_id="10001",
                alias="大号",
                account_tag="okww_10001_main",
                cgm_task_id="t_rm1",
                client=None,  # type: ignore[arg-type]
                login_modes=["phone_sms"],
            )
            login_other = mgr_init.CGM_LOGIN_STORE.create(
                game_id="bgi",
                game_label="原神",
                user_id="20002",
                alias="原神号",
                account_tag="bgi_20002_ys",
                cgm_task_id="t_rm2",
                client=None,  # type: ignore[arg-type]
                login_modes=["qrcode"],
            )
            cfg_10001 = mgr_init.CGM_CONFIG_STORE.create(user_id="10001", initial_game_id="okww")
            cfg_other = mgr_init.CGM_CONFIG_STORE.create(user_id="20002", initial_game_id="bgi")

            res_rm = await rm_acc_fn(_Req({"game_id": "okww", "user_id": "10001", "alias": "大号"}))
            self.assertEqual(res_rm["status"], 0)
            self.assertEqual(res_rm["data"]["new_active_alias"], "小号")
            self.assertEqual(res_rm["data"]["remaining_accounts"], 1)
            self.assertTrue(res_rm["data"]["subscribe_deleted"])
            self.assertEqual(res_rm["data"]["revoked_login_sessions"], 1)
            self.assertEqual(res_rm["data"]["revoked_config_sessions"], 1)
            self.assertIsNone(mgr_init.CGM_LOGIN_STORE.get(login_10001.token))
            self.assertIsNone(mgr_init.CGM_CONFIG_STORE.get(cfg_10001.token))
            self.assertIsNotNone(mgr_init.CGM_LOGIN_STORE.get(login_other.token))
            self.assertIsNotNone(mgr_init.CGM_CONFIG_STORE.get(cfg_other.token))

            # 4) Remove orphan subscription & multi-account subscription cleanup
            res_rm_orphan = await rm_sub_fn(_Req({"game_id": "m7a", "user_id": "99999"}))
            self.assertEqual(res_rm_orphan["status"], 0)
            self.assertEqual(res_rm_orphan["data"]["deleted_subscriptions"], 1)
            self.assertEqual(len(sub_rows), 0)

            # Turn on auto_daily on 小号 + add sub row, then remove via /subscriptions/remove
            bindings.set_auto_daily("okww", "10001", "小号", enabled=True)
            sub_rows.append(
                {
                    "user_id": "10001",
                    "task_name": "[云游戏CGM自动每日][okww]okww_10001_alt",
                    "uid": "okww_10001_alt",
                    "user_type": "direct",
                    "group_id": "",
                    "bot_id": "onebot",
                    "extra_message": "okww:小号",
                }
            )
            res_rm_sub = await rm_sub_fn(_Req({"game_id": "okww", "user_id": "10001"}))
            self.assertEqual(res_rm_sub["status"], 0)
            self.assertEqual(res_rm_sub["data"]["disabled_accounts"], ["小号"])
            self.assertEqual(res_rm_sub["data"]["deleted_subscriptions"], 1)
            self.assertFalse(bindings.has_any_auto_daily("okww", "10001"))
            self.assertEqual(len(sub_rows), 0)

    async def test_admin_manager_self_update_routes_and_overview_graceful_degrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res_root = Path(tmp) / "CloudGameUID"
            res_root.mkdir(parents=True, exist_ok=True)
            registered_admin_routes: list[tuple[str, str, Any]] = []
            state = {"support_update": True, "update_available": True, "busy": False}
            apply_bodies: list[Any] = []

            def handler(method: str, path: str, body: Any, params: dict, headers: dict):
                _ = params, headers
                if path == "/api/health":
                    return _FakeResponse(200, {"success": True, "data": {"status": "ok", "version": "1.4.0"}})
                if path == "/api/manager/catalog":
                    return _FakeResponse(200, {"success": True, "data": [{"spec": {"id": "okww"}, "installed": True}]})
                if path == "/api/queue":
                    return _FakeResponse(200, {"success": True, "data": {"current": None, "waiting": []}})
                if path == "/api/manager/update/status" and method == "GET":
                    if not state["support_update"]:
                        return _FakeResponse(404, {"success": False, "message": "Not Found"})
                    return _FakeResponse(
                        200,
                        {
                            "success": True,
                            "data": {
                                "current_version": "1.4.0",
                                "current_sha": "1111aaaa2222bbbb",
                                "remote_sha": "3333cccc4444dddd" if state["update_available"] else "1111aaaa2222bbbb",
                                "update_available": state["update_available"],
                                "mode": "docker_overlay",
                                "branch": "main",
                                "active_job": None,
                            },
                        },
                    )
                if path == "/api/manager/update/check" and method == "POST":
                    return _FakeResponse(
                        200,
                        {
                            "success": True,
                            "data": {
                                "current_version": "1.4.0",
                                "current_sha": "1111aaaa2222bbbb",
                                "remote_sha": "3333cccc4444dddd" if state["update_available"] else "1111aaaa2222bbbb",
                                "update_available": state["update_available"],
                            },
                        },
                    )
                if path == "/api/manager/update/apply" and method == "POST":
                    apply_bodies.append(body)
                    if state["busy"]:
                        return _FakeResponse(409, {"success": False, "code": "QUEUE_BUSY", "message": "队列繁忙"})
                    return _FakeResponse(
                        202,
                        {
                            "success": True,
                            "data": {
                                "job_id": "job_mgr_99",
                                "game_id": "cloudgame-manager",
                                "action": "self_update",
                                "status": "pending",
                                "progress": 0,
                            },
                        },
                    )
                return _FakeResponse(404, {"success": False, "message": "not found"})

            class _FakeDepends:
                def __init__(self, dep):
                    self.dependency = dep

            def _fake_require_admin():
                return {"role": "admin"}

            class _FakePluginAPI:
                def __init__(self, plugin=None, *, prefix=None, auth=True, tag=None):
                    _ = tag
                    self.prefix = prefix or f"/api/{(plugin or 'plugin').lower()}"
                    self.auth = auth

                def _reg(self, method, path):
                    def deco(fn):
                        registered_admin_routes.append((method, self.prefix + path, fn))
                        return fn

                    return deco

                def get(self, path):
                    return self._reg("GET", path)

                def post(self, path):
                    return self._reg("POST", path)

                def put(self, path):
                    return self._reg("PUT", path)

                def delete(self, path):
                    return self._reg("DELETE", path)

            class _DummyField:
                def __init__(self, title, desc, data=None, **kw):
                    self.title = title
                    self.desc = desc
                    self.data = data
                    self.kw = kw

            class _DummyStringConfig:
                def __init__(self, _name, _path, default):
                    self._default = {k: _DummyField(v.title, v.desc, v.data, **v.kw) for k, v in default.items()}

                def get_config(self, key: str):
                    return self._default[key]

                def set_config(self, key: str, value):
                    self._default[key].data = value
                    return True

            class _FakeSV:
                def __init__(self, name: str, **kwargs):
                    self.name = name
                    self.kwargs = kwargs

                def on_regex(self, pattern: str, **_kw):
                    def deco(fn):
                        return fn

                    return deco

            class _FakeScheduler:
                def add_job(self, *_a, **_kw):
                    return None

                def remove_job(self, *_a, **_kw):
                    return None

            stubs = {
                "httpx": _httpx_stub(),
                "fastapi": stub_module("fastapi", Depends=_FakeDepends),
                "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=_FakeScheduler()),
                "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
                "gsuid_core.data_store": stub_module("gsuid_core.data_store", get_res_path=lambda _name: res_root),
                "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
                "gsuid_core.subscribe": stub_module("gsuid_core.subscribe", Subscribe=object, gs_subscribe=object()),
                "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_FakeSV),
                "gsuid_core.webconsole.app_app": stub_module("gsuid_core.webconsole.app_app", app=None),
                "gsuid_core.webconsole.web_api": stub_module("gsuid_core.webconsole.web_api", require_admin=_fake_require_admin),
                "gsuid_core.webconsole.plugin_page": stub_module(
                    "gsuid_core.webconsole.plugin_page",
                    PluginAPI=_FakePluginAPI,
                    register_plugin_page=lambda **_kw: None,
                    api_ok=lambda data, msg="ok": {"status": 0, "msg": msg, "data": data},
                    api_fail=lambda msg, status=1: {"status": status, "msg": msg, "data": None},
                ),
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

            loaded = load_modules(
                [
                    "CloudGameUID/utils/resource/RESOURCE_PATH.py",
                    "CloudGameUID/utils/sender.py",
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
                stubs,
            )

            cg_cfg = loaded["CloudGameUID/cloudgameuid_config/cg_config.py"]
            client_mod = loaded["CloudGameUID/cloudgameuid_manager/client.py"]
            mgr_init = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]

            cg_cfg.cgconfig.set_config("CGMServerUrl", "http://127.0.0.1:15080")
            fake_client = client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            mgr_init._ADMIN_CONTROLLER.client_factory = lambda: fake_client

            route_map = {(m, p): fn for m, p, fn in registered_admin_routes}
            import inspect

            for key in (
                ("GET", "/api/cloudgameuid/admin/manager/update"),
                ("POST", "/api/cloudgameuid/admin/manager/update/check"),
                ("POST", "/api/cloudgameuid/admin/manager/update/apply"),
            ):
                self.assertIn(key, route_map, f"Missing route {key}")
                fn = route_map[key]
                sig = inspect.signature(fn)
                self.assertIn("_admin", sig.parameters)
                dep = sig.parameters["_admin"].default
                self.assertIsInstance(dep, _FakeDepends)
                self.assertIs(dep.dependency, _fake_require_admin)
                hints = typing.get_type_hints(fn, fn.__globals__)
                self.assertIsInstance(hints, dict)

            overview_fn = route_map[("GET", "/api/cloudgameuid/admin/overview")]
            status_fn = route_map[("GET", "/api/cloudgameuid/admin/manager/update")]
            check_fn = route_map[("POST", "/api/cloudgameuid/admin/manager/update/check")]
            apply_fn = route_map[("POST", "/api/cloudgameuid/admin/manager/update/apply")]

            # 1) Overview includes manager_update when supported
            ov = await overview_fn()
            self.assertEqual(ov["status"], 0)
            self.assertTrue(ov["data"]["connected"])
            self.assertEqual(ov["data"]["manager_update"]["current_sha"], "1111aaaa2222bbbb")
            self.assertTrue(ov["data"]["manager_update"]["update_available"])

            # 2) Overview gracefully degrades when older Manager returns 404 for update/status
            state["support_update"] = False
            ov_old = await overview_fn()
            self.assertEqual(ov_old["status"], 0)
            self.assertTrue(ov_old["data"]["connected"])
            self.assertIsNone(ov_old["data"]["manager_update"])
            state["support_update"] = True

            # 3) GET /manager/update & POST /manager/update/check
            res_st = await status_fn()
            self.assertEqual(res_st["status"], 0)
            self.assertEqual(res_st["data"]["mode"], "docker_overlay")

            res_chk = await check_fn()
            self.assertEqual(res_chk["status"], 0)
            self.assertIn("新版本", res_chk["msg"])
            state["update_available"] = False
            res_chk_latest = await check_fn()
            self.assertEqual(res_chk_latest["status"], 0)
            self.assertIn("最新", res_chk_latest["msg"])

            # 4) POST /manager/update/apply success & busy error
            class _Req:
                def __init__(self, body: dict[str, Any]) -> None:
                    self._body = body

                async def json(self) -> Any:
                    return self._body

            res_apply = await apply_fn(_Req({"restart": True, "force": False, "update_webui": True}))
            self.assertEqual(res_apply["status"], 0)
            self.assertEqual(res_apply["data"]["job_id"], "job_mgr_99")
            self.assertEqual(apply_bodies[-1], {"restart": True, "force": False, "update_webui": True})

            state["busy"] = True
            res_busy = await apply_fn(_Req({}))
            self.assertNotEqual(res_busy["status"], 0)
            self.assertIn("队列繁忙", res_busy["msg"])

            # 5) Static admin HTML/JS include self-update UI hooks
            static_dir = ROOT / "CloudGameUID" / "web" / "admin"
            admin_html = (static_dir / "index.html").read_text(encoding="utf-8")
            admin_js = (static_dir / "app.js").read_text(encoding="utf-8")
            self.assertIn("checkMgrUpdateBtn", admin_html)
            self.assertIn("applyMgrUpdateBtn", admin_html)
            self.assertIn("mgrUpdateJobPanel", admin_html)
            self.assertIn("/manager/update/check", admin_js)
            self.assertIn("/manager/update/apply", admin_js)

    async def test_wanmei_sms_login_routes_rate_limit_refund_and_slider_captcha(self) -> None:
        upstream_state = {"sms_fail": True, "submit_ok": False}
        submit_payloads: list[Any] = []
        interact_payloads: list[Any] = []

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = method, params, headers
            if path.endswith("/login/wanmei/prepare"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "ok",
                        "data": {
                            "ok": True,
                            "stage": "wanmei_ready",
                            "session_id": "wm_sess_1",
                            "app_id": "20047",
                            "captcha_script_url": "https://cstatic.games.wanmei.com/captchas/ai/js/wanmeiCaptcha.min.js",
                            "area_codes": [{"areaCodeId": 1, "areaName": "中国大陆", "areaCode": "86"}],
                            "cap_ticket": "ticket_xyz",
                            "sms_countdown": 0,
                        },
                    },
                )
            if path.endswith("/login/wanmei/sms/send"):
                if upstream_state["sms_fail"]:
                    return _FakeResponse(
                        400,
                        {
                            "success": False,
                            "message": "滑块验证失效",
                            "data": {
                                "ok": False,
                                "stage": "captcha_required",
                                "session_id": "wm_sess_1",
                                "need_refresh_captcha": True,
                                "error_message": "ticket expired",
                            },
                        },
                    )
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "验证码已发送",
                        "data": {
                            "ok": True,
                            "stage": "code_sent",
                            "session_id": "wm_sess_1",
                            "phone_masked": "138****8000",
                            "sms_countdown": 60,
                        },
                    },
                )
            if path.endswith("/login/wanmei/submit"):
                submit_payloads.append(body)
                if not upstream_state["submit_ok"]:
                    return _FakeResponse(
                        400,
                        {
                            "success": False,
                            "message": "验证码错误",
                            "data": {
                                "ok": False,
                                "logged_in": False,
                                "stage": "code_invalid",
                                "need_refresh_captcha": True,
                                "error_message": "bad sms code",
                                "session_id": "wm_sess_1",
                            },
                        },
                    )
                return _FakeResponse(
                    200,
                    {"success": True, "message": "登录成功", "data": {"ok": True, "logged_in": True}},
                )
            if path.endswith("/login/captcha/interact"):
                interact_payloads.append(body)
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "message": "请继续拖动滑块",
                        "data": {
                            "logged_in": False,
                            "captcha_required": True,
                            "captcha": {
                                "active": True,
                                "type": "slider",
                                "hint": "拖动滑块至缺口",
                                "box": {"x": 10, "y": 20, "width": 300, "height": 180},
                                "slider": {"track_width": 260},
                            },
                        },
                    },
                )
            return _FakeResponse(200, {"success": True, "data": {}})

        with tempfile.TemporaryDirectory() as tmp:
            pin_store = self.pins_mod.CGMUserPinStore(Path(tmp) / "pins.json")
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            store = self.user_web_mod.UnifiedLoginSessionStore()
            ctrl = self.user_web_mod.UnifiedLoginWebController(
                store,
                pin_store=pin_store,
                sms_cooldown_seconds=60.0,
                max_sms_sends=2,
                max_verify_failures=3,
            )
            sess = store.create(
                game_id="oknte",
                game_label="异环 (OK-NTE)",
                user_id="889900",
                alias="异环主号",
                account_tag="oknte_889900_main",
                cgm_task_id="t_nte_1",
                client=client,
                login_modes=["wanmei_sms", "phone_sms", "captcha"],
                source_is_group=False,
            )

            # Register routes and verify all 3 wanmei routes exist & resolve type hints
            registered: list[tuple[str, str, Any]] = []

            class _FakeApp:
                def _reg(self, method: str, path: str):
                    def deco(fn):
                        registered.append((method, path, fn))
                        return fn

                    return deco

                def get(self, path: str, **_kw):
                    return self._reg("GET", path)

                def post(self, path: str, **_kw):
                    return self._reg("POST", path)

                def put(self, path: str, **_kw):
                    return self._reg("PUT", path)

            cfg_ctrl = self.user_web_mod.UserTaskConfigWebController(
                store=self.user_web_mod.UserTaskConfigSessionStore(),
                bindings=self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json"),
                schedules=self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json"),
                schema_cache=self.schedules_mod.CGMSchemaCacheStore(Path(tmp) / "c.json"),
                client_factory=lambda: client,
            )
            self.user_web_mod.register_cgm_user_routes(login_controller=ctrl, config_controller=cfg_ctrl, app=_FakeApp())
            route_map = {(m, p): fn for m, p, fn in registered}
            for key in (
                ("POST", "/api/cloudgameuid/u/api/login/{auth_token}/wanmei/prepare"),
                ("POST", "/api/cloudgameuid/u/api/login/{auth_token}/wanmei/sms/send"),
                ("POST", "/api/cloudgameuid/u/api/login/{auth_token}/wanmei/submit"),
            ):
                self.assertIn(key, route_map)
                self.assertIsInstance(typing.get_type_hints(route_map[key], route_map[key].__globals__), dict)

            # Blocked before PIN unlock
            st_block, body_block = await ctrl.login_wanmei_prepare(sess.token, cookie_val=None)
            self.assertEqual(st_block, 403)
            self.assertTrue(body_block.get("need_pin_verify"))

            # Unlock with PIN
            st_pin, _, claim = ctrl.verify_pin(sess.token, "1234", cookie_val=None)
            self.assertEqual(st_pin, 200)
            assert claim is not None

            # 1) Prepare returns ticket & area_codes
            st_prep, body_prep = await ctrl.login_wanmei_prepare(sess.token, cookie_val=claim)
            self.assertEqual(st_prep, 200)
            self.assertTrue(body_prep["ok"])
            self.assertEqual(body_prep["cap_ticket"], "ticket_xyz")
            self.assertEqual(body_prep["app_id"], "20047")

            # 2) Upstream !ok on sms/send returns 400 + need_refresh_captcha AND refunds SMS rate limit!
            st_sms_fail, body_sms_fail = await ctrl.login_wanmei_sms_send(
                sess.token,
                session_id="wm_sess_1",
                phone="13800138000",
                cap_ticket="ticket_xyz",
                sec_code="bad_sec",
                cookie_val=claim,
            )
            self.assertEqual(st_sms_fail, 400)
            self.assertTrue(body_sms_fail["need_refresh_captcha"])
            self.assertEqual(sess.sms_send_count, 0)

            # Immediate retry succeeds because rate-limit was refunded
            upstream_state["sms_fail"] = False
            st_sms_ok, body_sms_ok = await ctrl.login_wanmei_sms_send(
                sess.token,
                session_id="wm_sess_1",
                phone="13800138000",
                cap_ticket="ticket_xyz",
                sec_code="good_sec",
                cookie_val=claim,
            )
            self.assertEqual(st_sms_ok, 200)
            self.assertTrue(body_sms_ok["ok"])
            self.assertEqual(body_sms_ok["phone_masked"], "138****8000")
            self.assertEqual(sess.sms_send_count, 1)

            # Immediate duplicate call after success IS rate-limited (429)
            st_sms_429, _ = await ctrl.login_wanmei_sms_send(
                sess.token,
                session_id="wm_sess_1",
                phone="13800138000",
                cap_ticket="ticket_xyz",
                sec_code="good_sec",
                cookie_val=claim,
            )
            self.assertEqual(st_sms_429, 429)

            # 3) Slider & click captcha interactions preserve full captcha metadata
            st_slide, body_slide = await ctrl.login_captcha_interact(
                sess.token,
                "slide",
                {"distance_ratio": 0.65},
                wait_after=2.0,
                cookie_val=claim,
            )
            self.assertEqual(st_slide, 200)
            self.assertEqual(body_slide["captcha"]["type"], "slider")
            self.assertEqual(body_slide["captcha"]["slider"], {"track_width": 260})
            self.assertEqual(interact_payloads[-1]["action"], "slide")

            st_click, _ = await ctrl.login_captcha_interact(
                sess.token,
                "click",
                {"x_ratio": 0.3, "y_ratio": 0.4},
                cookie_val=claim,
            )
            self.assertEqual(st_click, 200)

            st_bad_act, _ = await ctrl.login_captcha_interact(sess.token, "unknown_act", {}, cookie_val=claim)
            self.assertEqual(st_bad_act, 400)

            # 4) Wanmei submit failure then success
            st_sub_fail, body_sub_fail = await ctrl.login_wanmei_submit(
                sess.token,
                session_id="wm_sess_1",
                phone="13800138000",
                sms_code="000000",
                cap_ticket="ticket_xyz",
                sec_code="good_sec",
                cookie_val=claim,
            )
            self.assertEqual(st_sub_fail, 400)
            self.assertTrue(body_sub_fail["need_refresh_captcha"])
            self.assertEqual(sess.verify_fail_count, 1)

            upstream_state["submit_ok"] = True
            st_sub_ok, body_sub_ok = await ctrl.login_wanmei_submit(
                sess.token,
                session_id="wm_sess_1",
                phone="13800138000",
                sms_code="654321",
                cap_ticket="ticket_xyz",
                sec_code="good_sec",
                cookie_val=claim,
            )
            self.assertEqual(st_sub_ok, 200)
            self.assertTrue(body_sub_ok["done"])
            self.assertTrue(body_sub_ok["logged_in"])
            self.assertEqual(submit_payloads[-1]["account_tag"], "oknte_889900_main")
            self.assertTrue(submit_payloads[-1]["auto_start"])
            self.assertIsNone(store.get(sess.token))

            # 5) Template sanity: WanmeiCaptcha UI + slider range + zero innerHTML + no global $ shadowing
            tpl = (ROOT / "CloudGameUID" / "cloudgameuid_manager" / "templates" / "unified_login.html").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("innerHTML", tpl)
            self.assertIn("panel_wanmei_sms", tpl)
            self.assertIn("wanmeiCaptchaBox", tpl)
            self.assertIn("captchaSliderRange", tpl)
            self.assertIn("https://cstatic.games.wanmei.com/", tpl)
            self.assertIn("qrcode_available", tpl)
            self.assertNotRegex(tpl, r"\b(?:const|let|var)\s+\$\b")
            self.assertNotIn("切换「📱 手机验证码」", tpl)
            self.assertNotIn("切换至「📱 手机验证码」", tpl)

    async def test_oknte_wanmei_only_mode_blocks_phone_sms_and_captcha_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pin_store = self.pins_mod.CGMUserPinStore(Path(tmp) / "pins.json")
            store = self.user_web_mod.UnifiedLoginSessionStore()
            calls: list[tuple[str, str]] = []
            status_state = {"logged_in": True}

            def handler(method: str, path: str, body: Any, params: dict, headers: dict):
                _ = body, params, headers
                calls.append((method, path))
                if path.endswith("/login/status"):
                    return _FakeResponse(
                        200,
                        {"success": True, "data": {"ok": True, "logged_in": status_state["logged_in"]}},
                    )
                if path.endswith("/login/wanmei/prepare"):
                    return _FakeResponse(
                        200,
                        {
                            "success": True,
                            "data": {
                                "ok": True,
                                "session_id": "wm_only_1",
                                "app_id": "20047",
                                "cap_ticket": "tk_only_1",
                                "area_codes": [{"areaCodeId": 1, "areaName": "中国大陆", "areaCode": "86"}],
                            },
                        },
                    )
                return _FakeResponse(200, {"success": True, "data": {"ok": True}})

            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            ctrl = self.user_web_mod.UnifiedLoginWebController(store, pin_store=pin_store)
            oknte_modes = list(self.schedules_mod.DEFAULT_GAME_METADATA["oknte"]["login_modes"])
            self.assertEqual(oknte_modes, ["wanmei_sms"])
            # Ensure other games keep their existing login_modes intact
            self.assertIn("phone_sms", self.schedules_mod.DEFAULT_GAME_METADATA["okww"]["login_modes"])
            self.assertIn("phone_sms", self.schedules_mod.DEFAULT_GAME_METADATA["m7a"]["login_modes"])
            self.assertIn("phone_sms", self.schedules_mod.DEFAULT_GAME_METADATA["okef"]["login_modes"])
            self.assertIn("qrcode", self.schedules_mod.DEFAULT_GAME_METADATA["bgi"]["login_modes"])

            sess = store.create(
                game_id="oknte",
                game_label="异环 (OK-NTE)",
                user_id="889901",
                alias="异环测试",
                account_tag="oknte_889901_main",
                cgm_task_id="t_nte_only",
                client=client,
                login_modes=oknte_modes,
                source_is_group=False,
                initial_logged_in=True,
            )
            st_pin, _, claim = ctrl.verify_pin(sess.token, "1234", cookie_val=None)
            self.assertEqual(st_pin, 200)
            assert claim is not None

            # Disallowed phone/sms/captcha routes return 400 without calling upstream
            for coro in (
                ctrl.login_phone(sess.token, "13800138000", cookie_val=claim),
                ctrl.login_code_send(sess.token, cookie_val=claim),
                ctrl.login_code_input(sess.token, "123456", cookie_val=claim),
                ctrl.login_submit(sess.token, cookie_val=claim),
                ctrl.login_captcha(sess.token, cookie_val=claim),
                ctrl.login_captcha_interact(sess.token, "slide", {"distance_ratio": 0.5}, cookie_val=claim),
            ):
                code, body = await coro
                self.assertEqual(code, 400)
                self.assertFalse(body["ok"])
            cap_img_code, _, _ = await ctrl.login_captcha_image(sess.token, cookie_val=claim)
            self.assertEqual(cap_img_code, 400)
            self.assertEqual(calls, [])

            # Historical logged-in prompt should not mention hidden "重新拉起登录弹窗" button
            st_hist, body_hist = await ctrl.get_status(sess.token, manual=False, cookie_val=claim)
            self.assertEqual(st_hist, 200)
            self.assertEqual(body_hist["stage"], "need_confirm")
            self.assertNotIn("重新拉起登录弹窗", body_hist["message"])

            # Allowed wanmei/prepare works normally
            st_prep, body_prep = await ctrl.login_wanmei_prepare(sess.token, cookie_val=claim)
            self.assertEqual(st_prep, 200)
            self.assertTrue(body_prep["ok"])

    async def test_okef_partial_qr_response_never_flips_saw_not_logged_in(self) -> None:
        status_state = {"logged_in": True}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = method, body, params, headers
            if path.endswith("/login/qrcode/start"):
                # Partial response omitting "logged_in" and reporting qrcode_available=False
                return _FakeResponse(
                    200,
                    {"success": True, "message": "二维码加载中", "data": {"stage": "qrcode_loading", "qrcode_available": False}},
                )
            if path.endswith("/login/status"):
                return _FakeResponse(
                    200,
                    {"success": True, "data": {"logged_in": status_state["logged_in"], "stage": "logged_in" if status_state["logged_in"] else "need_login"}},
                )
            return _FakeResponse(200, {"success": True, "data": {}})

        with tempfile.TemporaryDirectory() as tmp:
            pin_store = self.pins_mod.CGMUserPinStore(Path(tmp) / "pins.json")
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            store = self.user_web_mod.UnifiedLoginSessionStore()
            ctrl = self.user_web_mod.UnifiedLoginWebController(store, pin_store=pin_store)
            sess = store.create(
                game_id="okef",
                game_label="明日方舟：终末地 (OK-EF)",
                user_id="667788",
                alias="终末地主号",
                account_tag="okef_667788_main",
                cgm_task_id="t_ef_1",
                client=client,
                login_modes=["qrcode", "phone_sms", "password", "captcha"],
                initial_logged_in=True,
            )
            self.assertFalse(sess.saw_not_logged_in)
            st_pin, _, claim = ctrl.verify_pin(sess.token, "5678", cookie_val=None)
            self.assertEqual(st_pin, 200)
            assert claim is not None

            # Partial QR start without "logged_in" must NOT flip saw_not_logged_in and propagates qrcode_available
            st_qr, body_qr = await ctrl.login_qrcode_start(sess.token, refresh=False, cookie_val=claim)
            self.assertEqual(st_qr, 200)
            self.assertFalse(sess.saw_not_logged_in)
            self.assertIs(body_qr.get("qrcode_available"), False)

            # Subsequent status with logged_in=True must stay at need_confirm, NOT auto-complete
            st_check1, body_check1 = await ctrl.get_status(sess.token, manual=False, cookie_val=claim)
            self.assertEqual(st_check1, 200)
            self.assertFalse(body_check1["done"])
            self.assertEqual(body_check1["stage"], "need_confirm")

            # Once explicit logged_in=False is observed, saw_not_logged_in flips True and next logged_in=True completes
            status_state["logged_in"] = False
            st_check2, body_check2 = await ctrl.get_status(sess.token, manual=False, cookie_val=claim)
            self.assertEqual(st_check2, 200)
            self.assertFalse(body_check2["done"])
            self.assertTrue(sess.saw_not_logged_in)

            status_state["logged_in"] = True
            st_check3, body_check3 = await ctrl.get_status(sess.token, manual=False, cookie_val=claim)
            self.assertEqual(st_check3, 200)
            self.assertTrue(body_check3["done"])
            self.assertTrue(body_check3["logged_in"])

    async def test_okww_garden_reenabled_schema_labels_save_and_disk_persistence(self) -> None:
        self.assertEqual(
            self.schedules_mod.PERSONAL_TASK_WHITELIST["okww"],
            ("DailyTask", "FarmEchoTask", "NightmareNestTask", "GardenTask"),
        )
        self.assertTrue(self.schedules_mod.is_task_allowed_for_game("okww", "GardenTask"))
        self.assertEqual(self.schedules_mod.DEFAULT_GAME_METADATA["okww"]["default_tasks"], ["DailyTask"])
        self.assertEqual(self.user_web_mod.resolve_task_key_alias("okww", "自动周常乐园"), "GardenTask")

        # 1) normalize_game_schema preserves GardenTask (with Chinese fallback label) and Check Weekly Garden
        raw_tasks = [
            {"class_name": "DailyTask", "name": "每日任务"},
            {"class_name": "GardenTask", "name": "GardenTask"},
            {"class_name": "FarmEchoTask", "name": "刷声骸"},
        ]
        raw_configs = {
            "DailyTask": {
                "name": "每日任务",
                "fields": [
                    {
                        "key": "Additional Tasks to Run After Daily Task",
                        "label": "Additional Tasks to Run After Daily Task",
                        "kind": "multi_selection",
                        "options": [
                            {"value": "Check Weekly Garden", "label": "Check Weekly Garden"},
                            {"value": "Auto Farm all Nightmare Nest", "label": "自动刷噩梦巢穴"},
                        ],
                        "default": ["Check Weekly Garden"],
                        "value": ["Check Weekly Garden", "Auto Farm all Nightmare Nest"],
                    }
                ],
                "config": {
                    "Additional Tasks to Run After Daily Task": ["Check Weekly Garden"],
                },
            },
            "GardenTask": {
                "name": "GardenTask",
                "config": {"Enable": True},
            },
        }
        schema = self.user_web_mod.normalize_game_schema("okww", raw_tasks, raw_configs)
        self.assertEqual([t["id"] for t in schema["tasks"]], ["DailyTask", "GardenTask", "FarmEchoTask"])
        garden_task_entry = next(t for t in schema["tasks"] if t["id"] == "GardenTask")
        self.assertEqual(garden_task_entry["name"], "自动周常乐园")
        self.assertIn("GardenTask", schema["task_configs"])
        self.assertEqual(schema["task_configs"]["GardenTask"]["name"], "自动周常乐园")

        add_field = schema["task_configs"]["DailyTask"]["fields"][0]
        self.assertEqual(add_field["label"], "每日任务后运行的附加任务")
        self.assertEqual(add_field["options"], ["Check Weekly Garden", "Auto Farm all Nightmare Nest"])
        self.assertEqual(
            add_field["option_labels"],
            {
                "Check Weekly Garden": "检测每周乐园",
                "Auto Farm all Nightmare Nest": "自动刷噩梦巢穴",
            },
        )
        self.assertEqual(add_field["default"], ["Check Weekly Garden"])
        self.assertEqual(add_field["value"], ["Check Weekly Garden", "Auto Farm all Nightmare Nest"])
        self.assertEqual(
            schema["task_configs"]["DailyTask"]["config"]["Additional Tasks to Run After Daily Task"],
            ["Check Weekly Garden"],
        )

        # Also verify json_kv mode (_infer_fields_from_dict) and _filter_cached_schema preserve GardenTask & Check Weekly Garden
        kv_schema = self.user_web_mod.normalize_game_schema(
            "okww",
            [{"id": "DailyTask", "name": "每日"}],
            {"DailyTask": {"config": {"Additional Tasks to Run After Daily Task": ["Check Weekly Garden", "Other"]}}},
        )
        kv_field = kv_schema["task_configs"]["DailyTask"]["fields"][0]
        self.assertEqual(kv_field["value"], ["Check Weekly Garden", "Other"])
        self.assertEqual(kv_field["default"], ["Check Weekly Garden", "Other"])

        cached = {
            "game_id": "okww",
            "tasks": [{"id": "DailyTask", "name": "每日"}, {"id": "GardenTask", "name": "GardenTask"}],
            "task_configs": {
                "GardenTask": {"mode": "fields", "fields": [], "config": {}},
                "DailyTask": {
                    "mode": "fields",
                    "fields": [
                        {
                            "key": "Additional Tasks to Run After Daily Task",
                            "options": ["Check Weekly Garden", "Auto Farm all Nightmare Nest"],
                            "option_labels": ["检测每周乐园", "自动刷噩梦巢穴"],
                            "default": ["Check Weekly Garden"],
                            "value": ["Check Weekly Garden"],
                        }
                    ],
                    "config": {"Additional Tasks to Run After Daily Task": ["Check Weekly Garden"]},
                },
            },
        }
        filtered_cache = self.user_web_mod._filter_cached_schema("okww", cached)
        self.assertEqual([t["id"] for t in filtered_cache["tasks"]], ["DailyTask", "GardenTask"])
        self.assertEqual(filtered_cache["tasks"][1]["name"], "自动周常乐园")
        self.assertIn("GardenTask", filtered_cache["task_configs"])
        cf = filtered_cache["task_configs"]["DailyTask"]["fields"][0]
        self.assertEqual(cf["options"], ["Check Weekly Garden", "Auto Farm all Nightmare Nest"])
        self.assertEqual(
            cf["option_labels"],
            {
                "Check Weekly Garden": "检测每周乐园",
                "Auto Farm all Nightmare Nest": "自动刷噩梦巢穴",
            },
        )
        self.assertEqual(cf["default"], ["Check Weekly Garden"])
        self.assertEqual(cf["value"], ["Check Weekly Garden"])
        self.assertEqual(
            filtered_cache["task_configs"]["DailyTask"]["config"]["Additional Tasks to Run After Daily Task"],
            ["Check Weekly Garden"],
        )

        # 2) Disk load/migration preserves GardenTask + Check Weekly Garden while still stripping disallowed tasks
        with tempfile.TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "cgm_bindings.json"
            bpath.write_text(
                json.dumps(
                    {
                        "games": {
                            "okww": {
                                "users": {
                                    "10001": {
                                        "active_alias": "A1",
                                        "accounts": [
                                            {
                                                "game_id": "okww",
                                                "alias": "A1",
                                                "account_tag": "okww_10001_a1",
                                                "bound_at": "2026-01-01T00:00:00+08:00",
                                                "last_login_at": "2026-01-01T00:00:00+08:00",
                                                "session_valid": True,
                                                "tasks": ["GardenTask", "TacetTask"],
                                                "task_configs": {
                                                    "GardenTask": {"Enable": True},
                                                    "TacetTask": {"a": 1},
                                                    "DailyTask": {
                                                        "Additional Tasks to Run After Daily Task": [
                                                            "Check Weekly Garden",
                                                            "Auto Farm all Nightmare Nest",
                                                        ]
                                                    },
                                                },
                                            },
                                            {
                                                "game_id": "okww",
                                                "alias": "A2",
                                                "account_tag": "okww_10001_a2",
                                                "bound_at": "2026-01-01T00:00:00+08:00",
                                                "last_login_at": "2026-01-01T00:00:00+08:00",
                                                "session_valid": True,
                                                "tasks": ["DailyTask", "GardenTask"],
                                                "task_configs": {
                                                    "DailyTask": {
                                                        "Additional Tasks to Run After Daily Task": ["Check Weekly Garden"]
                                                    }
                                                },
                                            },
                                        ],
                                    }
                                }
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            store = self.bindings_mod.CGMBindingStore(bpath)
            raw_after = bpath.read_text(encoding="utf-8")
            self.assertIn("GardenTask", raw_after)
            self.assertIn("Check Weekly Garden", raw_after)
            self.assertNotIn("TacetTask", raw_after)

            a1 = store.resolve_account("okww", "10001", "A1")
            a2 = store.resolve_account("okww", "10001", "A2")
            assert a1 is not None and a2 is not None
            self.assertEqual(a1.tasks, ["GardenTask"])
            self.assertEqual(a1.task_configs["GardenTask"], {"Enable": True})
            self.assertEqual(
                a1.task_configs["DailyTask"]["Additional Tasks to Run After Daily Task"],
                ["Check Weekly Garden", "Auto Farm all Nightmare Nest"],
            )
            self.assertEqual(a2.tasks, ["DailyTask", "GardenTask"])
            self.assertEqual(
                a2.task_configs["DailyTask"]["Additional Tasks to Run After Daily Task"],
                ["Check Weekly Garden"],
            )

            # update_task_profile saves GardenTask & Check Weekly Garden cleanly to disk
            updated, code = store.update_task_profile(
                "okww",
                "10001",
                "A2",
                tasks=["DailyTask", "GardenTask"],
                task_configs={
                    "GardenTask": {"x": 1},
                    "DailyTask": {"Additional Tasks to Run After Daily Task": ["Check Weekly Garden"]},
                },
            )
            self.assertEqual(code, "ok")
            assert updated is not None
            self.assertEqual(updated.tasks, ["DailyTask", "GardenTask"])
            self.assertEqual(updated.task_configs["GardenTask"], {"x": 1})
            self.assertEqual(
                updated.task_configs["DailyTask"]["Additional Tasks to Run After Daily Task"],
                ["Check Weekly Garden"],
            )
            reloaded = self.bindings_mod.CGMBindingStore(bpath).resolve_account("okww", "10001", "A2")
            assert reloaded is not None
            self.assertEqual(reloaded.tasks, ["DailyTask", "GardenTask"])
            self.assertEqual(
                reloaded.task_configs["DailyTask"]["Additional Tasks to Run After Daily Task"],
                ["Check Weekly Garden"],
            )

    async def test_login_status_forwards_cloud_quota_persists_last_cloud_quota_and_template_zero_innerhtml(self) -> None:
        quota_payload = {
            "supported": True,
            "checked": True,
            "has_pass": True,
            "pass_name": "畅玩卡",
            "pass_days_left": 18,
            "pass_expire_text": "剩余18天",
            "remaining_minutes": 125,
            "remaining_text": "2小时5分钟",
            "can_play": True,
            "exhausted": False,
        }
        state = {"logged_in": False}

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = method, body, params, headers
            if path.endswith("/login/status"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "logged_in": state["logged_in"],
                            "stage": "logged_in" if state["logged_in"] else "need_login",
                            "cloud_quota": quota_payload,
                        },
                    },
                )
            if path.endswith("/login/open"):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "logged_in": False,
                            "stage": "dialog_open",
                            "cloud_quota": quota_payload,
                        },
                    },
                )
            return _FakeResponse(200, {"success": True, "data": {}})

        with tempfile.TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "b.json"
            bindings = self.bindings_mod.CGMBindingStore(bpath)
            bindings.bind_account("okww", "778899", "大号", "okww_778899_main", session_valid=True)
            pin_store = self.pins_mod.CGMUserPinStore(Path(tmp) / "pins.json")
            client = self.client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            store = self.user_web_mod.UnifiedLoginSessionStore()
            ctrl = self.user_web_mod.UnifiedLoginWebController(store, pin_store=pin_store, bindings=bindings)
            sess = store.create(
                game_id="okww",
                game_label="鸣潮 (OK-WW)",
                user_id="778899",
                alias="大号",
                account_tag="okww_778899_main",
                cgm_task_id="t_quota_login",
                client=client,
                login_modes=["phone_sms", "captcha"],
            )
            st_pin, _, claim = ctrl.verify_pin(sess.token, "1234", cookie_val=None)
            self.assertEqual(st_pin, 200)
            assert claim is not None

            # /open step forwards cloud_quota
            st_open, body_open = await ctrl.login_open(sess.token, cookie_val=claim)
            self.assertEqual(st_open, 200)
            self.assertEqual(body_open["cloud_quota"]["pass_days_left"], 18)

            # /status forwards cloud_quota while waiting and saves to bindings
            st1, body1 = await ctrl.get_status(sess.token, cookie_val=claim)
            self.assertEqual(st1, 200)
            self.assertEqual(body1["cloud_quota"]["remaining_text"], "2小时5分钟")
            reloaded = self.bindings_mod.CGMBindingStore(bpath).resolve_account("okww", "778899", "大号")
            assert reloaded is not None
            self.assertTrue(reloaded.last_cloud_quota.get("checked"))
            self.assertEqual(reloaded.last_cloud_quota.get("pass_days_left"), 18)
            self.assertEqual(reloaded.last_cloud_quota.get("remaining_minutes"), 125)

            # Final completion response also forwards cloud_quota
            state["logged_in"] = True
            st2, body2 = await ctrl.get_status(sess.token, cookie_val=claim)
            self.assertEqual(st2, 200)
            self.assertTrue(body2["done"])
            self.assertEqual(body2["cloud_quota"]["pass_days_left"], 18)

        # unified_login.html renders #quotaCard cleanly with ZERO innerHTML
        tpl = (ROOT / "CloudGameUID" / "cloudgameuid_manager" / "templates" / "unified_login.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("innerHTML", tpl)
        self.assertIn('id="quotaCard"', tpl)
        self.assertIn("renderCloudQuota", tpl)
        self.assertIn("当前无畅玩卡且可用游戏时长为 0，启动任务将自动停止，请先补充时长。", tpl)

    async def test_schema_i18n_object_options_routine_items_and_zero_object_object_rendering(self) -> None:
        import asyncio
        import shutil

        normalize = self.user_web_mod.normalize_game_schema
        filter_cached = self.user_web_mod._filter_cached_schema

        # 1) OK-NTE: DailyRoutineTask (routine_items + exclusive_group + dict options) & AnomalyPilgrimage (dict options)
        nte_raw_tasks = [
            {"class_name": "DailyRoutineTask", "name": "DailyRoutineTask"},
            {"class_name": "AnomalyPilgrimage", "name": "异象巡礼"},
        ]
        nte_routine_val = [
            {"id": "anomaly_pilgrimage", "enabled": False},
            {"id": "daily_anomaly", "enabled": True},
            {"id": "daily_anomaly_hunter", "enabled": False},
            {"id": "coffee", "enabled": False},
        ]
        nte_raw_configs = {
            "DailyRoutineTask": {
                "name": "日常任务",
                "fields": [
                    {
                        "key": "Routine Items",
                        "label": "日常执行项目",
                        "description": "勾选日常任务中要依次执行的子项目（异象界域与异象追猎互斥）",
                        "type": "routine_items",
                        "kind": "routine_items",
                        "value": nte_routine_val,
                        "default": nte_routine_val,
                        "options": [
                            {"value": "anomaly_pilgrimage", "label": "异象巡礼"},
                            {"value": "daily_anomaly", "label": "异象界域"},
                            {"id": "daily_anomaly_hunter", "name": "异象追猎"},
                            {"value": "coffee", "label": "一咖舍"},
                        ],
                        "option_labels": {
                            "anomaly_pilgrimage": "异象巡礼",
                            "daily_anomaly": "异象界域",
                            "daily_anomaly_hunter": "异象追猎",
                            "coffee": "一咖舍",
                        },
                        "routine_meta": {
                            "anomaly_pilgrimage": {"label": "异象巡礼", "exclusive_group": None},
                            "daily_anomaly": {"label": "异象界域", "exclusive_group": "daily_anomaly"},
                            "daily_anomaly_hunter": {"label": "异象追猎", "exclusive_group": "daily_anomaly"},
                            "coffee": {"label": "一咖舍", "exclusive_group": None},
                        },
                    },
                    {
                        "key": "Exit After Task",
                        "label": "Exit After Task",
                        "description": "Exit the Game and the App after Successfully Executing the Task",
                        "type": "bool",
                        "value": False,
                    },
                    {
                        "key": "enabled",
                        "label": "enabled",
                        "type": "bool",
                        "value": True,
                    },
                ],
                "config": {"Routine Items": nte_routine_val, "Exit After Task": False},
            },
            "AnomalyPilgrimage": {
                "name": "异象巡礼",
                "fields": [
                    {
                        "key": "目标",
                        "label": "目标",
                        "kind": "multi_selection",
                        "allow_duplication": True,
                        "options": [
                            {"value": "Good Boy Stamp", "label": "墨菲克斯"},
                            {"id": "Eternal Memory", "name": "讨债人"},
                        ],
                        "option_labels": {"Good Boy Stamp": "墨菲克斯", "Eternal Memory": "讨债人"},
                        "value": ["Good Boy Stamp", "Good Boy Stamp", "Eternal Memory"],
                        "default": [],
                    },
                    {
                        "key": "每周开始运行日",
                        "label": "每周开始运行日",
                        "type": "drop_down",
                        "kind": "select",
                        "options": [{"value": d, "label": d} for d in ("周一", "周二", "周三", "周四", "周五", "周六", "周日")],
                        "option_labels": {d: d for d in ("周一", "周二", "周三", "周四", "周五", "周六", "周日")},
                        "value": "周五",
                        "default": "周五",
                    },
                    {
                        "key": "轮换起始日期",
                        "label": "轮换起始日期",
                        "type": "str",
                        "kind": "string",
                        "value": "2026-12-14",
                        "default": "",
                    },
                ],
                "config": {
                    "目标": ["Good Boy Stamp", "Good Boy Stamp", "Eternal Memory"],
                    "每周开始运行日": "周五",
                    "轮换起始日期": "2026-12-14",
                },
            },
        }
        nte_schema = normalize("oknte", nte_raw_tasks, nte_raw_configs)
        self.assertEqual([t["name"] for t in nte_schema["tasks"]], ["日常任务", "异象巡礼"])

        routine_fields = {f["key"]: f for f in nte_schema["task_configs"]["DailyRoutineTask"]["fields"]}
        rf = routine_fields["Routine Items"]
        self.assertEqual(rf["label"], "日常执行项目")
        self.assertEqual(rf["kind"], "routine_items")
        self.assertEqual(rf["options"], ["anomaly_pilgrimage", "daily_anomaly", "daily_anomaly_hunter", "coffee"])
        self.assertEqual(rf["option_labels"]["coffee"], "一咖舍")
        self.assertEqual(rf["routine_meta"]["daily_anomaly"]["exclusive_group"], "daily_anomaly")
        self.assertEqual(rf["routine_meta"]["daily_anomaly_hunter"]["exclusive_group"], "daily_anomaly")
        self.assertEqual(rf["value"], nte_routine_val)

        # Fallback Chinese labels/descriptions when backend leaves raw English keys
        exit_f = routine_fields["Exit After Task"]
        self.assertEqual(exit_f["label"], "任务完成后退出游戏")
        self.assertEqual(exit_f["description"], "成功执行任务后自动退出游戏和程序")
        self.assertEqual(exit_f["kind"], "boolean")
        self.assertTrue(exit_f["locked"])
        self.assertTrue(exit_f["value"])
        self.assertEqual(routine_fields["enabled"]["label"], "启用")

        # AnomalyPilgrimage dict options flattened to strings + Chinese option_labels + allow_duplication & ordered duplicates preserved
        pilgrim_fields = {f["key"]: f for f in nte_schema["task_configs"]["AnomalyPilgrimage"]["fields"]}
        pilgrim_f = pilgrim_fields["目标"]
        self.assertEqual(pilgrim_f["kind"], "multi_selection")
        self.assertTrue(pilgrim_f["allow_duplication"])
        self.assertEqual(pilgrim_f["options"], ["Good Boy Stamp", "Eternal Memory"])
        self.assertEqual(pilgrim_f["option_labels"], {"Good Boy Stamp": "墨菲克斯", "Eternal Memory": "讨债人"})
        self.assertEqual(pilgrim_f["value"], ["Good Boy Stamp", "Good Boy Stamp", "Eternal Memory"])
        self.assertEqual(pilgrim_fields["每周开始运行日"]["kind"], "select")
        self.assertEqual(pilgrim_fields["每周开始运行日"]["options"], ["周一", "周二", "周三", "周四", "周五", "周六", "周日"])
        self.assertEqual(pilgrim_fields["轮换起始日期"]["kind"], "text")
        # Cached schema normalization preserves allow_duplication & ordered duplicates
        re_filtered_nte = filter_cached("oknte", nte_schema)
        re_pilgrim_f = {f["key"]: f for f in re_filtered_nte["task_configs"]["AnomalyPilgrimage"]["fields"]}["目标"]
        self.assertTrue(re_pilgrim_f["allow_duplication"])
        self.assertEqual(re_pilgrim_f["value"], ["Good Boy Stamp", "Good Boy Stamp", "Eternal Memory"])

        # 2) BGI: primitive int & string options + option_labels + nested object arrays as json
        bgi_schema = normalize(
            "bgi",
            [{"id": "one_dragon", "name": "一条龙"}, {"id": "claim_daily_rewards", "name": "领取每日奖励"}],
            {
                "one_dragon": {
                    "name": "一条龙",
                    "fields": [
                        {
                            "key": "EnabledTasks",
                            "label": "一条龙启用项目",
                            "kind": "multi_selection",
                            "options": ["领取邮件", "合成树脂"],
                            "option_labels": {"领取邮件": "领取邮件", "合成树脂": "合成树脂"},
                            "value": ["领取邮件"],
                        },
                        {
                            "key": "FishingTimePolicy",
                            "label": "钓鱼时段",
                            "kind": "select",
                            "options": [0, 1, 2],
                            "option_labels": {"0": "不限时间", "1": "仅白天", "2": "仅夜晚"},
                            "value": 1,
                        },
                        {
                            "key": "targetItems",
                            "label": "目标物品",
                            "kind": "list",
                            "value": [{"name": "摩拉", "count": 1}],
                        },
                    ],
                    "config": {},
                },
                "claim_daily_rewards": {
                    "name": "领取每日奖励",
                    "config": {
                        "country": "枫丹",
                        "nestedList": [{"id": "x", "v": 1}],
                        "routineList": [{"id": "coffee", "enabled": True}],
                    },
                },
            },
        )
        bgi_od_fields = {f["key"]: f for f in bgi_schema["task_configs"]["one_dragon"]["fields"]}
        self.assertEqual(bgi_od_fields["FishingTimePolicy"]["options"], [0, 1, 2])
        self.assertEqual(bgi_od_fields["FishingTimePolicy"]["option_labels"]["1"], "仅白天")
        # List of non-routine dicts forced to kind="json" (NEVER "list" -> "[object Object]")
        self.assertEqual(bgi_od_fields["targetItems"]["kind"], "json")

        bgi_kv_fields = {f["key"]: f for f in bgi_schema["task_configs"]["claim_daily_rewards"]["fields"]}
        self.assertEqual(bgi_kv_fields["country"]["label"], "国家/地区")
        self.assertEqual(bgi_kv_fields["nestedList"]["kind"], "json")
        self.assertEqual(bgi_kv_fields["routineList"]["kind"], "routine_items")

        # 3) _filter_cached_schema upgrades stale cached schemas with dict options & untranslated labels
        stale_cache = {
            "game_id": "okef",
            "tasks": [{"id": "DailyTask", "name": "DailyTask"}],
            "task_configs": {
                "DailyTask": {
                    "mode": "fields",
                    "fields": [
                        {
                            "key": "外部命令执行时机",
                            "label": "外部命令执行时机",
                            "type": "drop_down",
                            "options": [{"value": "before", "label": "执行前"}, {"value": "after", "label": "执行后"}],
                            "value": "after",
                        },
                        {
                            "key": "Exit After Task",
                            "label": "任务后退出",
                            "type": "bool",
                            "value": False,
                        },
                    ],
                    "config": {},
                }
            },
        }
        upgraded = filter_cached("okef", stale_cache)
        self.assertEqual(upgraded["tasks"][0]["name"], "每日任务")
        up_fields = {f["key"]: f for f in upgraded["task_configs"]["DailyTask"]["fields"]}
        self.assertEqual(up_fields["外部命令执行时机"]["kind"], "select")
        self.assertEqual(up_fields["外部命令执行时机"]["options"], ["before", "after"])
        self.assertEqual(up_fields["外部命令执行时机"]["option_labels"], {"before": "执行前", "after": "执行后"})
        # Preserves backend's explicit Chinese label ("任务后退出") and enforces locked=True
        self.assertEqual(up_fields["Exit After Task"]["label"], "任务后退出")
        self.assertTrue(up_fields["Exit After Task"]["locked"])
        self.assertTrue(up_fields["Exit After Task"]["value"])

        # 4) Round-trip saving oknte Routine Items preserves exact [{"id", "enabled"}] structure on disk
        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            cache = self.schedules_mod.CGMSchemaCacheStore(Path(tmp) / "c.json")
            pin_store = self.pins_mod.CGMUserPinStore(Path(tmp) / "pins.json")
            pin_store.set_pin("30001", "1234")
            bindings.bind_account("oknte", "30001", "异环主号", "oknte_30001_main", session_valid=True)

            cfg_store = self.user_web_mod.UserTaskConfigSessionStore()
            ctrl = self.user_web_mod.UserTaskConfigWebController(
                store=cfg_store,
                bindings=bindings,
                schedules=schedules,
                schema_cache=cache,
                client_factory=lambda: None,  # type: ignore[arg-type, return-value]
                pin_store=pin_store,
            )
            sess = cfg_store.create(user_id="30001", initial_game_id="oknte")
            st_pin, _, claim = ctrl.verify_pin(sess.token, "1234", cookie_val=None)
            self.assertEqual(st_pin, 200)
            assert claim is not None

            updated_routine = [
                {"id": "daily_anomaly", "enabled": False},
                {"id": "daily_anomaly_hunter", "enabled": True},
                {"id": "coffee", "enabled": True},
            ]
            ordered_dup_targets = ["Good Boy Stamp", "Good Boy Stamp", "Eternal Memory"]
            st_save, body_save = await ctrl.save_account_config(
                sess.token,
                {
                    "game_id": "oknte",
                    "account_tag": "oknte_30001_main",
                    "tasks": ["DailyRoutineTask", "AnomalyPilgrimage"],
                    "task_configs": {
                        "DailyRoutineTask": {
                            "Routine Items": updated_routine,
                            "Exit After Task": False,
                        },
                        "AnomalyPilgrimage": {
                            "目标": ordered_dup_targets,
                            "每周开始运行日": "周五",
                            "轮换起始日期": "2026-12-14",
                        },
                    },
                },
                cookie_val=claim,
            )
            self.assertEqual(st_save, 200)
            saved_cfg = body_save["account"]["task_configs"]["DailyRoutineTask"]
            self.assertEqual(saved_cfg["Routine Items"], updated_routine)
            self.assertTrue(saved_cfg["Exit After Task"])
            saved_ap_cfg = body_save["account"]["task_configs"]["AnomalyPilgrimage"]
            self.assertEqual(saved_ap_cfg["目标"], ordered_dup_targets)
            self.assertEqual(saved_ap_cfg["每周开始运行日"], "周五")
            self.assertEqual(saved_ap_cfg["轮换起始日期"], "2026-12-14")

            reloaded = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json").resolve_account(
                "oknte", "30001", "oknte_30001_main"
            )
            assert reloaded is not None
            self.assertEqual(reloaded.task_configs["DailyRoutineTask"]["Routine Items"], updated_routine)
            self.assertEqual(reloaded.task_configs["AnomalyPilgrimage"]["目标"], ordered_dup_targets)

        # 5) user_task_config.html template invariants: ZERO innerHTML, option_labels, routine_items, allow_duplication, JS rendering check
        tpl_path = ROOT / "CloudGameUID" / "cloudgameuid_manager" / "templates" / "user_task_config.html"
        tpl_text = tpl_path.read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", tpl_text)
        self.assertIn("option_labels", tpl_text)
        self.assertIn("routine_items", tpl_text)
        self.assertIn("exclusive_group", tpl_text)
        self.assertIn("resolveOptionLabel", tpl_text)
        self.assertIn("allow_duplication", tpl_text)
        self.assertIn("--cg-", tpl_text)
        self.assertIn("暂未添加目标，请从下方选择添加；可重复添加同一目标", tpl_text)
        self.assertIn("+ 添加目标", tpl_text)

        if shutil.which("node"):
            m = re.search(r"<script>(.*?)</script>", tpl_text, re.S)
            assert m is not None
            script_src = m.group(1).replace("__BOOTSTRAP_JSON__", "{}")
            harness = r"""
const vm = require('vm');
class Elem {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.style = {};
    this.className = '';
    this._textContent = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.type = '';
    this.classList = {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, f) { if (f === undefined) { this._set.has(c) ? this._set.delete(c) : this._set.add(c); } else if (f) this._set.add(c); else this._set.delete(c); },
    };
  }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ''); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  addEventListener() {}
  focus() {}
  get options() { return this.children.filter((c) => c.tagName === 'OPTION'); }
  get selectedIndex() { return this.options.findIndex((o) => o.value === this.value); }
}
const elemsById = new Map();
const document = {
  createElement: (tag) => new Elem(tag),
  createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt) }),
  getElementById: (id) => {
    if (!elemsById.has(id)) elemsById.set(id, new Elem('div'));
    return elemsById.get(id);
  },
  querySelectorAll: () => [],
};
const ctx = {
  document,
  window: {},
  console,
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: () => 0,
  clearTimeout: () => {},
  fetch: async () => ({ status: 200, json: async () => ({ ok: true, games: [] }) }),
  confirm: () => true,
  JSON,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Map,
  Set,
  Math,
  Date,
  encodeURIComponent,
  parseInt,
  parseFloat,
};
vm.createContext(ctx);
vm.runInContext(SCRIPT_SRC, ctx);

function collectAllText(node, out = []) {
  if (!node) return out;
  if (node.textContent) out.push(String(node.textContent));
  if (node.value !== undefined && node.value !== '') out.push(String(node.value));
  if (Array.isArray(node.children)) node.children.forEach((c) => collectAllText(c, out));
  return out;
}
function findAll(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  if (Array.isArray(node.children)) node.children.forEach((c) => findAll(c, pred, out));
  return out;
}

// A) routine_items interactive checklist + exclusive_group + save round-trip
const routineField = {
  key: 'Routine Items',
  label: '日常执行项目',
  kind: 'routine_items',
  value: [
    { id: 'daily_anomaly', enabled: true },
    { id: 'daily_anomaly_hunter', enabled: false },
    { id: 'coffee', enabled: false },
  ],
  options: ['daily_anomaly', 'daily_anomaly_hunter', 'coffee'],
  option_labels: { daily_anomaly: '异象界域', daily_anomaly_hunter: '异象追猎', coffee: '一咖舍' },
  routine_meta: {
    daily_anomaly: { label: '异象界域', exclusive_group: 'daily_anomaly' },
    daily_anomaly_hunter: { label: '异象追猎', exclusive_group: 'daily_anomaly' },
    coffee: { label: '一咖舍', exclusive_group: null },
  },
};
const routineRow = ctx.renderFieldControl('DailyRoutineTask', routineField);
const routineTexts = collectAllText(routineRow).join(' | ');
if (routineTexts.includes('[object Object]')) throw new Error('Found [object Object] in routine_items: ' + routineTexts);
if (!routineTexts.includes('异象界域') || !routineTexts.includes('异象追猎') || !routineTexts.includes('一咖舍')) {
  throw new Error('Missing Chinese routine labels: ' + routineTexts);
}
const cbs = findAll(routineRow, (n) => n.tagName === 'INPUT' && n.type === 'checkbox');
if (cbs.length !== 3 || !cbs[0].checked || cbs[1].checked) throw new Error('Unexpected routine checkbox state');
// Toggling daily_anomaly_hunter ON must disable exclusive sibling daily_anomaly and save exact [{id, enabled}]
cbs[1].checked = true;
cbs[1].onchange();
if (cbs[0].checked) throw new Error('exclusive_group did not uncheck sibling');
const savedRoutine = ctx.getFieldValue('DailyRoutineTask', routineField);
if (JSON.stringify(savedRoutine) !== JSON.stringify([
  { id: 'daily_anomaly', enabled: false },
  { id: 'daily_anomaly_hunter', enabled: true },
  { id: 'coffee', enabled: false },
])) {
  throw new Error('Unexpected saved routine items: ' + JSON.stringify(savedRoutine));
}

// B) select with integer options + option_labels + legacy dict option
const selectField = {
  key: 'FishingTimePolicy',
  label: '钓鱼时段',
  kind: 'select',
  options: [0, 1, { id: 2, name: '仅夜晚' }],
  option_labels: { '0': '不限时间', '1': '仅白天' },
  value: 1,
};
const selectRow = ctx.renderFieldControl('one_dragon', selectField);
const selectTexts = collectAllText(selectRow).join(' | ');
if (selectTexts.includes('[object Object]')) throw new Error('Found [object Object] in select: ' + selectTexts);
if (!selectTexts.includes('不限时间') || !selectTexts.includes('仅白天') || !selectTexts.includes('仅夜晚')) {
  throw new Error('Missing Chinese select option_labels: ' + selectTexts);
}

// C) regular multi_selection (allow_duplication falsy) keeps deduplicated checkbox grid
const multiField = {
  key: '目标',
  label: '目标',
  kind: 'multi_selection',
  options: ['Good Boy Stamp', { value: 'Eternal Memory', label: '讨债人' }],
  option_labels: { 'Good Boy Stamp': '墨菲克斯' },
  value: ['Good Boy Stamp'],
};
const multiRow = ctx.renderFieldControl('AnomalyPilgrimage', multiField);
const multiTexts = collectAllText(multiRow).join(' | ');
if (multiTexts.includes('[object Object]')) throw new Error('Found [object Object] in multi_selection: ' + multiTexts);
if (!multiTexts.includes('墨菲克斯') || !multiTexts.includes('讨债人')) {
  throw new Error('Missing Chinese multi_selection option_labels: ' + multiTexts);
}
const regularMultiCbs = findAll(multiRow, (n) => n.tagName === 'INPUT' && n.type === 'checkbox');
if (regularMultiCbs.length !== 2) throw new Error('Regular multi_selection must render checkbox grid');

// C2) allow_duplication=true multi_selection renders ordered duplicate-capable queue editor
const dupField = {
  key: '目标',
  label: '目标',
  kind: 'multi_selection',
  allow_duplication: true,
  options: ['Good Boy Stamp', { value: 'Eternal Memory', label: '讨债人' }],
  option_labels: { 'Good Boy Stamp': '墨菲克斯', 'Eternal Memory': '讨债人' },
  value: [],
};
const dupRow = ctx.renderFieldControl('AnomalyPilgrimage', dupField);
const dupInitialTexts = collectAllText(dupRow).join(' | ');
if (!dupInitialTexts.includes('暂未添加目标，请从下方选择添加；可重复添加同一目标')) {
  throw new Error('Missing empty-state hint in allow_duplication editor: ' + dupInitialTexts);
}
if (findAll(dupRow, (n) => n.tagName === 'INPUT' && n.type === 'checkbox').length !== 0) {
  throw new Error('allow_duplication editor must not render checkbox grid');
}
const addSelect = findAll(dupRow, (n) => n.tagName === 'SELECT')[0];
const addBtn = findAll(dupRow, (n) => n.tagName === 'BUTTON' && n.textContent === '+ 添加目标')[0];
if (!addSelect || !addBtn) throw new Error('Missing selector or + 添加目标 button');
// Add Good Boy Stamp twice, then Eternal Memory once
addSelect.value = JSON.stringify('Good Boy Stamp');
addBtn.onclick();
addBtn.onclick();
addSelect.value = JSON.stringify('Eternal Memory');
addBtn.onclick();
let dupSaved = ctx.getFieldValue('AnomalyPilgrimage', dupField);
if (JSON.stringify(dupSaved) !== JSON.stringify(['Good Boy Stamp', 'Good Boy Stamp', 'Eternal Memory'])) {
  throw new Error('Duplicates/order not preserved after add: ' + JSON.stringify(dupSaved));
}
const dupAfterAddTexts = collectAllText(dupRow).join(' | ');
if (!dupAfterAddTexts.includes('1.') || !dupAfterAddTexts.includes('2.') || !dupAfterAddTexts.includes('3.') ||
    !dupAfterAddTexts.includes('墨菲克斯') || !dupAfterAddTexts.includes('讨债人')) {
  throw new Error('Missing numbered rows or Chinese labels in allow_duplication queue: ' + dupAfterAddTexts);
}
// Move 3rd item (Eternal Memory) up -> ['Good Boy Stamp', 'Eternal Memory', 'Good Boy Stamp']
const upBtns = findAll(dupRow, (n) => n.tagName === 'BUTTON' && n.textContent === '↑');
if (upBtns.length !== 3 || !upBtns[0].disabled || upBtns[2].disabled) throw new Error('Bad ↑ button state');
upBtns[2].onclick();
dupSaved = ctx.getFieldValue('AnomalyPilgrimage', dupField);
if (JSON.stringify(dupSaved) !== JSON.stringify(['Good Boy Stamp', 'Eternal Memory', 'Good Boy Stamp'])) {
  throw new Error('Move up failed: ' + JSON.stringify(dupSaved));
}
// Move 1st item down -> ['Eternal Memory', 'Good Boy Stamp', 'Good Boy Stamp']
const dnBtns = findAll(dupRow, (n) => n.tagName === 'BUTTON' && n.textContent === '↓');
dnBtns[0].onclick();
dupSaved = ctx.getFieldValue('AnomalyPilgrimage', dupField);
if (JSON.stringify(dupSaved) !== JSON.stringify(['Eternal Memory', 'Good Boy Stamp', 'Good Boy Stamp'])) {
  throw new Error('Move down failed: ' + JSON.stringify(dupSaved));
}
// Remove 2nd item -> ['Eternal Memory', 'Good Boy Stamp']
const rmBtns = findAll(dupRow, (n) => n.tagName === 'BUTTON' && n.textContent === '×');
rmBtns[1].onclick();
dupSaved = ctx.getFieldValue('AnomalyPilgrimage', dupField);
if (JSON.stringify(dupSaved) !== JSON.stringify(['Eternal Memory', 'Good Boy Stamp'])) {
  throw new Error('Remove failed: ' + JSON.stringify(dupSaved));
}

// D) list/text fields receiving nested objects fall back to JSON textarea (NEVER [object Object])
const nestedRow = ctx.renderFieldControl('one_dragon', {
  key: 'targetItems',
  label: '目标物品',
  kind: 'list',
  value: [{ name: '摩拉', count: 1 }],
});
const nestedTexts = collectAllText(nestedRow).join(' | ');
if (nestedTexts.includes('[object Object]') || !nestedTexts.includes('"摩拉"')) {
  throw new Error('Bad nested list fallback: ' + nestedTexts);
}
console.log('NODE_DOM_CHECK_OK');
"""
            node_code = f"const SCRIPT_SRC = {json.dumps(script_src)};\n" + harness
            proc = await asyncio.create_subprocess_exec(
                "node",
                "-e",
                node_code,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await proc.communicate()
            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0, f"Node check failed:\n{stdout_text}\n{stderr_text}")
            self.assertIn("NODE_DOM_CHECK_OK", stdout_text)

    async def test_admin_transport_mode_routes_sidecar_feedback_and_ui_rendering(self) -> None:
        import asyncio
        import inspect
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            res_root = Path(tmp) / "CloudGameUID"
            res_root.mkdir(parents=True, exist_ok=True)
            registered_admin_routes: list[tuple[str, str, Any]] = []
            state: dict[str, Any] = {
                "support_native": True,
                "sidecar_available": True,
                "sidecar_running": False,
                "okww_mode": "browser",
                "m7a_has_mode_field": False,
            }
            config_put_bodies: list[tuple[str, Any]] = []
            install_bodies: list[tuple[str, Any]] = []

            def handler(method: str, path: str, body: Any, params: dict, headers: dict):
                _ = params, headers
                if path == "/api/health":
                    return _FakeResponse(200, {"success": True, "data": {"status": "ok", "version": "1.5.0"}})
                if path == "/api/manager/catalog":
                    m7a_inst: dict[str, Any] = {"game_id": "m7a", "installed": True, "port": 15075}
                    if state["m7a_has_mode_field"]:
                        m7a_inst["transport_mode"] = "native"
                    return _FakeResponse(
                        200,
                        {
                            "success": True,
                            "data": [
                                {
                                    "spec": {"id": "okww", "name": "OK-WW", "game_name": "鸣潮", "tags": ["云游戏"]},
                                    "installed": True,
                                    "instance": {
                                        "game_id": "okww",
                                        "installed": True,
                                        "port": 15074,
                                        "transport_mode": state["okww_mode"],
                                    },
                                    "process": {"running": True, "healthy": True, "state": "running"},
                                },
                                {
                                    "spec": {"id": "m7a", "name": "M7A", "game_name": "星穹铁道", "tags": []},
                                    "installed": True,
                                    "instance": m7a_inst,
                                    "process": {"running": False, "healthy": False, "state": "stopped"},
                                },
                            ],
                        },
                    )
                if path == "/api/queue":
                    return _FakeResponse(200, {"success": True, "data": {"current": None, "waiting": []}})
                if path == "/api/manager/update/status":
                    return _FakeResponse(404, {"success": False, "message": "Not Found"})
                if path == "/api/native/status" and method == "GET":
                    if not state["support_native"]:
                        return _FakeResponse(404, {"success": False, "message": "Not Found"})
                    return _FakeResponse(
                        200,
                        {
                            "success": True,
                            "data": {
                                "available": state["sidecar_available"],
                                "running": state["sidecar_running"],
                                "healthy": state["sidecar_running"],
                                "port": 9225,
                            },
                        },
                    )
                if path == "/api/manager/games/m7a/config" and method == "GET":
                    return _FakeResponse(
                        200,
                        {"success": True, "data": {"game_id": "m7a", "installed": True, "port": 15075}},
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
                                "transport_mode": state["okww_mode"],
                            },
                        },
                    )
                if path == "/api/manager/games/okww/config" and method == "PUT":
                    config_put_bodies.append(("okww", body))
                    mode = str((body or {}).get("transport_mode", "browser"))
                    state["okww_mode"] = mode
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
                if path == "/api/manager/games/okef/install" and method == "POST":
                    install_bodies.append(("okef", body))
                    return _FakeResponse(
                        202,
                        {
                            "success": True,
                            "data": {"job_id": "job_inst_1", "game_id": "okef", "action": "install", "status": "pending"},
                        },
                    )
                return _FakeResponse(404, {"success": False, "message": "not found"})

            class _FakeDepends:
                def __init__(self, dep):
                    self.dependency = dep

            def _fake_require_admin():
                return {"role": "admin"}

            class _FakePluginAPI:
                def __init__(self, plugin=None, *, prefix=None, auth=True, tag=None):
                    _ = tag
                    self.prefix = prefix or f"/api/{(plugin or 'plugin').lower()}"
                    self.auth = auth

                def _reg(self, method, path):
                    def deco(fn):
                        registered_admin_routes.append((method, self.prefix + path, fn))
                        return fn

                    return deco

                def get(self, path):
                    return self._reg("GET", path)

                def post(self, path):
                    return self._reg("POST", path)

                def put(self, path):
                    return self._reg("PUT", path)

                def delete(self, path):
                    return self._reg("DELETE", path)

            class _DummyField:
                def __init__(self, title, desc, data=None, **kw):
                    self.title = title
                    self.desc = desc
                    self.data = data
                    self.kw = kw

            class _DummyStringConfig:
                def __init__(self, _name, _path, default):
                    self._default = {k: _DummyField(v.title, v.desc, v.data, **v.kw) for k, v in default.items()}

                def get_config(self, key: str):
                    return self._default[key]

                def set_config(self, key: str, value):
                    self._default[key].data = value
                    return True

            class _FakeSV:
                def __init__(self, name: str, **kwargs):
                    self.name = name
                    self.kwargs = kwargs

                def on_regex(self, pattern: str, **_kw):
                    def deco(fn):
                        return fn

                    return deco

            class _FakeScheduler:
                def add_job(self, *_a, **_kw):
                    return None

                def remove_job(self, *_a, **_kw):
                    return None

            stubs = {
                "httpx": _httpx_stub(),
                "fastapi": stub_module("fastapi", Depends=_FakeDepends),
                "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=_FakeScheduler()),
                "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
                "gsuid_core.data_store": stub_module("gsuid_core.data_store", get_res_path=lambda _name: res_root),
                "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
                "gsuid_core.subscribe": stub_module("gsuid_core.subscribe", Subscribe=object, gs_subscribe=object()),
                "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_FakeSV),
                "gsuid_core.webconsole.app_app": stub_module("gsuid_core.webconsole.app_app", app=None),
                "gsuid_core.webconsole.web_api": stub_module("gsuid_core.webconsole.web_api", require_admin=_fake_require_admin),
                "gsuid_core.webconsole.plugin_page": stub_module(
                    "gsuid_core.webconsole.plugin_page",
                    PluginAPI=_FakePluginAPI,
                    register_plugin_page=lambda **_kw: None,
                    api_ok=lambda data, msg="ok": {"status": 0, "msg": msg, "data": data},
                    api_fail=lambda msg, status=1: {"status": status, "msg": msg, "data": None},
                ),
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

            loaded = load_modules(
                [
                    "CloudGameUID/utils/resource/RESOURCE_PATH.py",
                    "CloudGameUID/utils/sender.py",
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
                stubs,
            )

            cg_cfg = loaded["CloudGameUID/cloudgameuid_config/cg_config.py"]
            client_mod = loaded["CloudGameUID/cloudgameuid_manager/client.py"]
            mgr_init = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]

            cg_cfg.cgconfig.set_config("CGMServerUrl", "http://127.0.0.1:15080")
            fake_client = client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            mgr_init._ADMIN_CONTROLLER.client_factory = lambda: fake_client

            route_map = {(m, p): fn for m, p, fn in registered_admin_routes}
            for key in (
                ("GET", "/api/cloudgameuid/admin/native/status"),
                ("GET", "/api/cloudgameuid/admin/games/{game_id}/config"),
                ("PUT", "/api/cloudgameuid/admin/games/{game_id}/config"),
            ):
                self.assertIn(key, route_map, f"Missing route {key}")
                fn = route_map[key]
                sig = inspect.signature(fn)
                self.assertIn("_admin", sig.parameters)
                dep = sig.parameters["_admin"].default
                self.assertIsInstance(dep, _FakeDepends)
                self.assertIs(dep.dependency, _fake_require_admin)
                hints = typing.get_type_hints(fn, fn.__globals__)
                self.assertIsInstance(hints, dict)

            overview_fn = route_map[("GET", "/api/cloudgameuid/admin/overview")]
            native_status_fn = route_map[("GET", "/api/cloudgameuid/admin/native/status")]
            get_cfg_fn = route_map[("GET", "/api/cloudgameuid/admin/games/{game_id}/config")]
            put_cfg_fn = route_map[("PUT", "/api/cloudgameuid/admin/games/{game_id}/config")]
            install_fn = route_map[("POST", "/api/cloudgameuid/admin/games/{game_id}/install")]

            class _Req:
                def __init__(self, body: dict[str, Any]) -> None:
                    self._body = body

                async def json(self) -> Any:
                    return self._body

            # 1) Overview exposes native_status and gracefully degrades to None on older Manager
            ov = await overview_fn()
            self.assertEqual(ov["status"], 0)
            self.assertTrue(ov["data"]["connected"])
            self.assertTrue(ov["data"]["native_status"]["available"])

            state["support_native"] = False
            ov_old = await overview_fn()
            self.assertEqual(ov_old["status"], 0)
            self.assertIsNone(ov_old["data"]["native_status"])
            state["support_native"] = True

            # 2) GET /admin/native/status & GET /admin/games/{game_id}/config (defaulting absent mode to browser)
            res_native = await native_status_fn()
            self.assertEqual(res_native["status"], 0)
            self.assertEqual(res_native["data"]["port"], 9225)

            res_m7a_cfg = await get_cfg_fn("m7a")
            self.assertEqual(res_m7a_cfg["status"], 0)
            self.assertEqual(res_m7a_cfg["data"]["transport_mode"], "browser")

            # 3) PUT /admin/games/{game_id}/config validation & auto-restart feedback
            res_empty = await put_cfg_fn("okww", _Req({}))
            self.assertNotEqual(res_empty["status"], 0)

            res_bad = await put_cfg_fn("okww", _Req({"transport_mode": "webrtc"}))
            self.assertNotEqual(res_bad["status"], 0)
            self.assertEqual(config_put_bodies, [])

            res_to_native = await put_cfg_fn("okww", _Req({"transport_mode": "NATIVE"}))
            self.assertEqual(res_to_native["status"], 0)
            self.assertEqual(res_to_native["data"]["transport_mode"], "native")
            self.assertTrue(res_to_native["data"]["sidecar_available"])
            self.assertIn("自动重启", res_to_native["data"]["manager_message"])
            self.assertNotIn("native_warning", res_to_native["data"])
            self.assertEqual(config_put_bodies[-1], ("okww", {"transport_mode": "native"}))

            # Sidecar unavailable -> still saves, returns clear warning in both data & msg
            state["sidecar_available"] = False
            res_warn = await put_cfg_fn("okww", _Req({"transport_mode": "native"}))
            self.assertEqual(res_warn["status"], 0)
            self.assertEqual(res_warn["data"]["transport_mode"], "native")
            self.assertFalse(res_warn["data"]["sidecar_available"])
            self.assertIn("cgm-webrtc", res_warn["data"]["native_warning"])
            self.assertIn("cgm-webrtc", res_warn["msg"])

            # Switch back to browser -> no sidecar warning
            res_back = await put_cfg_fn("okww", _Req({"transport_mode": "browser"}))
            self.assertEqual(res_back["status"], 0)
            self.assertEqual(res_back["data"]["transport_mode"], "browser")
            self.assertNotIn("native_warning", res_back["data"])

            # 4) Install endpoint forwards valid transport_mode and rejects invalid value
            res_inst_bad = await install_fn("okef", _Req({"transport_mode": "invalid"}))
            self.assertNotEqual(res_inst_bad["status"], 0)
            res_inst_ok = await install_fn("okef", _Req({"branch": "main", "transport_mode": "native"}))
            self.assertEqual(res_inst_ok["status"], 0)
            self.assertEqual(install_bodies[-1], ("okef", {"branch": "main", "transport_mode": "native"}))

        # 5) Static admin HTML/JS/CSS & Node.js DOM rendering + toggle check
        static_dir = ROOT / "CloudGameUID" / "web" / "admin"
        admin_html = (static_dir / "index.html").read_text(encoding="utf-8")
        admin_js = (static_dir / "app.js").read_text(encoding="utf-8")
        zh_locale = json.loads((static_dir / "locales" / "zh-CN.json").read_text(encoding="utf-8"))

        for token in (
            'id="nativeSidecarBadge"',
            'id="storeGameTransportPill"',
            'id="storeTransportBox"',
            'id="storeTransportSelect"',
            'id="saveTransportBtn"',
            'id="storeTransportWarn"',
            'id="storeTransportMsg"',
            'data-i18n="table.transport"',
        ):
            self.assertIn(token, admin_html)
        self.assertNotIn("innerHTML", admin_js)
        self.assertIn("getGameTransportMode", admin_js)
        self.assertIn("/config", admin_js)

        if shutil.which("node"):
            harness = r"""
const vm = require('vm');
class Elem {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.style = {};
    this._className = '';
    this._textContent = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.placeholder = '';
    this._classes = new Set();
    this.classList = {
      add: (...cs) => cs.forEach((c) => this._classes.add(c)),
      remove: (...cs) => cs.forEach((c) => this._classes.delete(c)),
      toggle: (c, f) => {
        if (f === undefined) {
          if (this._classes.has(c)) this._classes.delete(c); else this._classes.add(c);
        } else if (f) this._classes.add(c); else this._classes.delete(c);
      },
      contains: (c) => this._classes.has(c),
    };
  }
  get className() { return Array.from(this._classes).join(' '); }
  set className(v) {
    this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean));
  }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ''); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  append(...cs) { cs.forEach((c) => this.children.push(c)); }
  replaceChildren(...cs) { this.children = [...cs]; }
  addEventListener() {}
  getAttribute() { return ''; }
}
const elemsById = new Map();
const document = {
  title: '',
  createElement: (tag) => new Elem(tag),
  getElementById: (id) => {
    if (!elemsById.has(id)) elemsById.set(id, new Elem('div'));
    return elemsById.get(id);
  },
  querySelectorAll: () => [],
};

let currentMode = 'browser';
const apiCalls = [];
function lookupI18n(obj, key) {
  return key.split('.').reduce((acc, part) => (acc && acc[part] !== undefined ? acc[part] : undefined), obj);
}

const windowObj = {
  GsHubPlugin: {
    ready: Promise.resolve(),
    t: (key, vars) => {
      let val = lookupI18n(ZH_LOCALE, key);
      if (typeof val !== 'string') return key;
      if (vars) {
        Object.entries(vars).forEach(([k, v]) => { val = val.replace(new RegExp('\\{' + k + '\\}', 'g'), String(v)); });
      }
      return val;
    },
    api: async (url, opts) => {
      apiCalls.push({ url, method: (opts && opts.method) || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : null });
      if (url.endsWith('/overview')) {
        return {
          connected: true,
          manager_version: '1.5.0',
          connection: { server_url: 'http://127.0.0.1:15080', has_access_token: true, public_url: '' },
          native_status: { available: false, running: false, healthy: false },
          catalog: [
            {
              spec: { id: 'okww', name: 'OK-WW', game_name: '鸣潮', description: 'desc', tags: [] },
              installed: true,
              instance: { game_id: 'okww', installed: true, transport_mode: currentMode },
              process: { running: true },
            },
            {
              spec: { id: 'm7a', name: 'M7A', game_name: '星穹铁道', description: 'desc', tags: [] },
              installed: true,
              instance: { game_id: 'm7a', installed: true }, // absent transport_mode -> must default to browser
              process: { running: false },
            },
          ],
          schedules: [
            { game_id: 'okww', display_name: '鸣潮', auto_daily_enabled: true, auto_daily_time: '05:00', task_timeout_minutes: 30, trigger: 'okww', default_tasks: ['DailyTask'] },
            { game_id: 'm7a', display_name: '星穹铁道', auto_daily_enabled: false, auto_daily_time: '05:30', task_timeout_minutes: 30, trigger: 'm7a', default_tasks: ['main'] },
          ],
          binding_stats: {},
          has_legacy_okww_bindings: false,
        };
      }
      if (url.includes('/accounts')) {
        return { accounts: [], orphan_subscriptions: [], total_accounts: 0, auto_daily_accounts: 0, total_subscriptions: 0 };
      }
      if (url.endsWith('/games/okww/config') && opts && opts.method === 'PUT') {
        const body = JSON.parse(opts.body);
        currentMode = body.transport_mode;
        return {
          game_id: 'okww',
          transport_mode: currentMode,
          sidecar_available: false,
          manager_message: '已保存实例配置并自动重启游戏后端使新传输模式生效',
          native_warning: '当前 CloudGameManager 未检测到 cgm-webrtc 原生侧车',
        };
      }
      return {};
    },
  },
};

const ctx = {
  document,
  window: windowObj,
  console,
  URLSearchParams,
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: () => 0,
  clearTimeout: () => {},
  confirm: () => true,
  JSON,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Set,
  Map,
  Math,
  Date,
  Promise,
  encodeURIComponent,
};
vm.createContext(ctx);
vm.runInContext(APP_JS, ctx);

(async () => {
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));

  // Verify initial state: sidecar badge shows unavailable, okww defaults to browser, save button disabled
  const sidecarBadge = document.getElementById('nativeSidecarBadge');
  if (sidecarBadge.classList.contains('hidden') || !sidecarBadge.textContent.includes('未就绪')) {
    throw new Error('Bad sidecar badge: ' + sidecarBadge.textContent);
  }
  const sel = document.getElementById('storeTransportSelect');
  const saveBtn = document.getElementById('saveTransportBtn');
  const warnEl = document.getElementById('storeTransportWarn');
  const pillEl = document.getElementById('storeGameTransportPill');
  const gameSel = document.getElementById('storeGameSelect');
  if (gameSel.value !== 'okww' && gameSel.children.length) {
    gameSel.value = gameSel.children[0].value;
    gameSel.onchange();
  }
  if (sel.value !== 'browser') throw new Error('Expected initial okww transport browser, got ' + sel.value);
  if (!saveBtn.disabled) throw new Error('Save button should be disabled when unchanged');
  if (!warnEl.classList.contains('hidden')) throw new Error('Warning should be hidden in browser mode');
  if (!pillEl.textContent.includes('浏览器')) throw new Error('Bad initial transport pill: ' + pillEl.textContent);

  // Switch dropdown to native -> save button enabled + dirty + sidecar unavailable warning shown
  sel.value = 'native';
  sel.onchange();
  if (saveBtn.disabled || !saveBtn.classList.contains('is-dirty')) {
    throw new Error('Save button should be enabled and dirty after switching to native');
  }
  if (warnEl.classList.contains('hidden') || !warnEl.textContent.includes('cgm-webrtc')) {
    throw new Error('Expected sidecar unavailable warning, got: ' + warnEl.textContent);
  }

  // Click save -> PUT /games/okww/config called, manager message + warning shown, pill updated to 原生协议
  await saveBtn.onclick();
  const putCall = apiCalls.find((c) => c.method === 'PUT' && c.url.endsWith('/games/okww/config'));
  if (!putCall || putCall.body.transport_mode !== 'native') {
    throw new Error('Expected PUT /games/okww/config with transport_mode=native');
  }
  const msgEl = document.getElementById('storeTransportMsg');
  if (!msgEl.textContent.includes('自动重启') || !msgEl.textContent.includes('cgm-webrtc')) {
    throw new Error('Expected auto-restart + sidecar warning feedback, got: ' + msgEl.textContent);
  }
  if (!pillEl.textContent.includes('原生协议')) {
    throw new Error('Expected updated transport pill 原生协议, got: ' + pillEl.textContent);
  }
  if (!saveBtn.disabled) {
    throw new Error('Save button should be disabled again after save');
  }

  // Switch to m7a (absent transport_mode) -> safely defaults to browser
  gameSel.value = 'm7a';
  gameSel.onchange();
  if (sel.value !== 'browser') throw new Error('Absent transport_mode must default to browser, got ' + sel.value);

  console.log('ADMIN_TRANSPORT_NODE_OK');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
            node_code = (
                f"const APP_JS = {json.dumps(admin_js)};\n"
                f"const ZH_LOCALE = {json.dumps(zh_locale)};\n"
                + harness
            )
            proc = await asyncio.create_subprocess_exec(
                "node",
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await proc.communicate(node_code.encode("utf-8"))
            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0, f"Node admin transport check failed:\n{stdout_text}\n{stderr_text}")
            self.assertIn("ADMIN_TRANSPORT_NODE_OK", stdout_text)

    async def test_oknte_anomaly_sub_configs_and_routine_jump_ui(self) -> None:
        import asyncio
        import shutil

        normalize = self.user_web_mod.normalize_game_schema
        filter_cached = self.user_web_mod._filter_cached_schema

        raw_tasks = [
            {"class_name": "DailyRoutineTask", "name": "日常任务"},
            {"class_name": "AnomalyTask", "name": "AnomalyTask"},
            {"class_name": "AnomalyHunter", "name": "AnomalyHunter"},
            {"class_name": "AnomalyPilgrimage", "name": "异象巡礼"},
        ]
        raw_cfgs = {
            "DailyRoutineTask": {
                "name": "日常任务",
                "fields": [
                    {
                        "key": "Routine Items",
                        "label": "日常执行项目",
                        "kind": "routine_items",
                        "value": [
                            {"id": "daily_anomaly", "enabled": True},
                            {"id": "daily_anomaly_hunter", "enabled": False},
                            {"id": "anomaly_pilgrimage", "enabled": False},
                        ],
                        "default": [
                            {"id": "daily_anomaly", "enabled": True},
                            {"id": "daily_anomaly_hunter", "enabled": False},
                            {"id": "anomaly_pilgrimage", "enabled": False},
                        ],
                        "routine_meta": {
                            "daily_anomaly": {"label": "异象界域", "exclusive_group": "daily_anomaly"},
                            "daily_anomaly_hunter": {"label": "异象追猎", "exclusive_group": "daily_anomaly"},
                            "anomaly_pilgrimage": {"label": "异象巡礼", "exclusive_group": None},
                        },
                    }
                ],
                "config": {},
            },
            "AnomalyTask": {
                "name": "AnomalyTask",
                "fields": [
                    {
                        "key": "目标消耗体力",
                        "label": "目标消耗体力",
                        "kind": "integer",
                        "value": 180,
                        "default": 180,
                    },
                    {
                        "key": "任务类型",
                        "label": "任务类型",
                        "kind": "select",
                        "value": "经验与甲硬币",
                        "default": "经验与甲硬币",
                        "options": ["经验与甲硬币", "异能升级材料", "弧盘突破材料", "空幕"],
                        "sub_configs": {
                            "经验与甲硬币": ["具体奖励目标"],
                            "异能升级材料": ["异能材料序号"],
                            "弧盘突破材料": ["弧盘材料序号"],
                            "空幕": ["空幕序号"],
                        },
                    },
                    {
                        "key": "具体奖励目标",
                        "label": "具体奖励目标",
                        "kind": "select",
                        "value": "角色经验",
                        "default": "角色经验",
                        "options": ["角色经验", "弧盘经验", "甲硬币"],
                    },
                    {
                        "key": "异能材料序号",
                        "label": "异能材料序号",
                        "kind": "integer",
                        "value": 1,
                        "default": 1,
                    },
                    {
                        "key": "弧盘材料序号",
                        "label": "弧盘材料序号",
                        "kind": "integer",
                        "value": 1,
                        "default": 1,
                    },
                    {
                        "key": "空幕序号",
                        "label": "空幕序号",
                        "kind": "integer",
                        "value": 1,
                        "default": 1,
                    },
                    {
                        "key": "循环模式",
                        "label": "循环模式",
                        "kind": "select",
                        "value": "停用",
                        "default": "停用",
                        "options": ["停用", "自动循环序号/目标", "自定义循环"],
                        "sub_configs": {"自定义循环": ["循环序列"]},
                    },
                    {
                        "key": "循环序列",
                        "label": "循环序列",
                        "kind": "multi_selection",
                        "value": [],
                        "default": [],
                        "options": ["角色经验", "甲硬币", "空幕: 1"],
                    },
                ],
                "config": {},
            },
            "AnomalyHunter": {
                "name": "AnomalyHunter",
                "fields": [
                    {
                        "key": "追猎目标",
                        "label": "追猎目标",
                        "kind": "select",
                        "value": "电离态伊格纳",
                        "default": "电离态伊格纳",
                        "options": ["电离态伊格纳", "梦魇"],
                    }
                ],
                "config": {},
            },
            "AnomalyPilgrimage": {
                "name": "异象巡礼",
                "fields": [
                    {
                        "key": "目标",
                        "label": "目标",
                        "kind": "multi_selection",
                        "allow_duplication": True,
                        "value": [],
                        "default": [],
                        "options": ["法尼娅", "黑天鹅"],
                    }
                ],
                "config": {"目标": []},
            },
        }
        schema = normalize("oknte", raw_tasks, raw_cfgs)
        task_names = {t["id"]: t["name"] for t in schema["tasks"]}
        self.assertEqual(task_names["AnomalyTask"], "异象界域")
        self.assertEqual(task_names["AnomalyHunter"], "异象追猎")

        # Verify sub_configs survives both normalize_game_schema and _filter_cached_schema
        filtered = filter_cached("oknte", schema)
        anom_fields = {f["key"]: f for f in filtered["task_configs"]["AnomalyTask"]["fields"]}
        self.assertEqual(
            anom_fields["任务类型"]["sub_configs"],
            {
                "经验与甲硬币": ["具体奖励目标"],
                "异能升级材料": ["异能材料序号"],
                "弧盘突破材料": ["弧盘材料序号"],
                "空幕": ["空幕序号"],
            },
        )
        self.assertEqual(anom_fields["循环模式"]["sub_configs"], {"自定义循环": ["循环序列"]})

        if shutil.which("node"):
            tpl_html = (
                ROOT / "CloudGameUID" / "cloudgameuid_manager" / "templates" / "user_task_config.html"
            ).read_text(encoding="utf-8")
            script_match = re.search(r"<script>([\s\S]*?)</script>", tpl_html)
            assert script_match is not None
            script_src = script_match.group(1)
            boot_json = json.dumps(
                {
                    "api_base": "/api/cloudgameuid/u/api/config/testtok",
                    "expires_at_ms": 4102444800000,
                    "pin_verified": True,
                    "pin_is_set": True,
                    "claim_conflict": False,
                }
            )
            script_src = script_src.replace("__BOOTSTRAP_JSON__", boot_json)
            harness = r"""
const vm = require('vm');
class Elem {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.style = {};
    this.dataset = {};
    this._textContent = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.placeholder = '';
    this.title = '';
    this.selectedIndex = 0;
    this._classes = new Set();
    this.classList = {
      add: (...cs) => cs.forEach((c) => this._classes.add(c)),
      remove: (...cs) => cs.forEach((c) => this._classes.delete(c)),
      toggle: (c, f) => {
        if (f === undefined) {
          if (this._classes.has(c)) this._classes.delete(c); else this._classes.add(c);
        } else if (f) this._classes.add(c); else this._classes.delete(c);
      },
      contains: (c) => this._classes.has(c),
    };
  }
  get options() { return this.children.filter((c) => c.tagName === 'OPTION'); }
  get className() { return Array.from(this._classes).join(' '); }
  set className(v) { this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean)); }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ''); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  addEventListener() {}
  focus() {}
  blur() {}
  scrollIntoView() { this._scrolled = true; }
}
const elemsById = new Map();
const document = {
  activeElement: null,
  createElement: (tag) => new Elem(tag),
  createTextNode: (t) => ({ tagName: '#TEXT', textContent: String(t) }),
  getElementById: (id) => {
    if (!elemsById.has(id)) elemsById.set(id, new Elem('div'));
    return elemsById.get(id);
  },
  querySelectorAll: () => [],
};
let putCalls = [];
const fetch = async (url, opts) => {
  if (url.endsWith('/state')) {
    return {
      status: 200,
      json: async () => ({
        ok: true,
        selected_game_id: 'oknte',
        games: [{
          game_id: 'oknte',
          display_name: '异环 (OK-NTE)',
          trigger: 'oknte',
          auto_daily_enabled: true,
          auto_daily_time: '06:00',
          task_timeout_minutes: 30,
          default_tasks: ['DailyRoutineTask'],
          active_alias: '默认账号',
          accounts: [{
            alias: '默认账号',
            account_tag: 'oknte_1_1',
            session_valid: true,
            auto_daily: false,
            tasks: ['DailyRoutineTask'],
            task_configs: {},
            extra_options: {},
          }],
        }],
      }),
    };
  }
  if (url.includes('/schema')) {
    return { status: 200, json: async () => ({ ok: true, schema: SCHEMA }) };
  }
  if (url.endsWith('/account') && opts && opts.method === 'PUT') {
    const body = JSON.parse(opts.body);
    putCalls.push(body);
    return {
      status: 200,
      json: async () => ({
        ok: true,
        message: '已保存',
        account: {
          alias: '默认账号',
          account_tag: 'oknte_1_1',
          session_valid: true,
          auto_daily: false,
          tasks: body.tasks,
          task_configs: body.task_configs,
          extra_options: body.extra_options,
        },
      }),
    };
  }
  return { status: 404, json: async () => ({ ok: false }) };
};
const ctx = {
  document,
  fetch,
  console,
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: () => 0,
  clearTimeout: () => {},
  confirm: () => true,
  JSON,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Set,
  Map,
  Math,
  Date,
  Promise,
  encodeURIComponent,
};
vm.createContext(ctx);
vm.runInContext(SCRIPT_SRC, ctx);

function findNodes(root, pred, out = []) {
  if (!root || typeof root !== 'object') return out;
  if (pred(root)) out.push(root);
  if (Array.isArray(root.children)) {
    for (const c of root.children) findNodes(c, pred, out);
  }
  return out;
}

(async () => {
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));

  // 1) Expand DailyRoutineTask and click "配置目标 ↗" on daily_anomaly -> expands AnomalyTask
  const taskList = document.getElementById('taskList');
  const drCard = taskList.children.find((c) => c.dataset.taskId === 'DailyRoutineTask');
  const drCfgBtn = findNodes(drCard, (n) => n.tagName === 'BUTTON' && n.textContent.includes('配置项'))[0];
  drCfgBtn.onclick();

  const drCardOpen = taskList.children.find((c) => c.dataset.taskId === 'DailyRoutineTask');
  const jumpBtns = findNodes(drCardOpen, (n) => n.tagName === 'BUTTON' && n.textContent === '配置目标 ↗');
  if (jumpBtns.length !== 3) throw new Error('Expected 3 routine jump buttons, got ' + jumpBtns.length);
  jumpBtns[0].onclick(); // daily_anomaly -> AnomalyTask

  // 2) Verify AnomalyTask initial sub_configs visibility
  const anomCard = taskList.children.find((c) => c.dataset.taskId === 'AnomalyTask');
  const rowByKey = (card, k) => findNodes(card, (n) => n.dataset && n.dataset.fieldKey === k)[0];
  if (!rowByKey(anomCard, '具体奖励目标') || rowByKey(anomCard, '具体奖励目标').classList.contains('hidden')) {
    throw new Error('具体奖励目标 should be visible initially');
  }
  for (const hiddenKey of ['异能材料序号', '弧盘材料序号', '空幕序号', '循环序列']) {
    const r = rowByKey(anomCard, hiddenKey);
    if (!r || !r.classList.contains('hidden')) {
      throw new Error(hiddenKey + ' should be hidden initially');
    }
  }

  // 3) Switch 任务类型 -> 异能升级材料
  const typeSel = findNodes(rowByKey(anomCard, '任务类型'), (n) => n.tagName === 'SELECT')[0];
  typeSel.value = JSON.stringify('异能升级材料');
  typeSel.onchange();
  if (!rowByKey(anomCard, '具体奖励目标').classList.contains('hidden')) {
    throw new Error('具体奖励目标 should hide when 任务类型=异能升级材料');
  }
  if (rowByKey(anomCard, '异能材料序号').classList.contains('hidden')) {
    throw new Error('异能材料序号 should show when 任务类型=异能升级材料');
  }

  // 4) Switch 循环模式 -> 自定义循环
  const cycleSel = findNodes(rowByKey(anomCard, '循环模式'), (n) => n.tagName === 'SELECT')[0];
  cycleSel.value = JSON.stringify('自定义循环');
  cycleSel.onchange();
  if (rowByKey(anomCard, '循环序列').classList.contains('hidden')) {
    throw new Error('循环序列 should show when 循环模式=自定义循环');
  }

  // 5) Enable anomaly_pilgrimage in Routine Items with empty AnomalyPilgrimage targets -> save guard triggers
  const drCardNow = taskList.children.find((c) => c.dataset.taskId === 'DailyRoutineTask');
  const routineCbs = findNodes(drCardNow, (n) => n.tagName === 'INPUT' && n.type === 'checkbox');
  // First checkbox is DailyRoutineTask head checkbox; next 3 are routine items [daily_anomaly, daily_anomaly_hunter, anomaly_pilgrimage]
  const pilgCb = routineCbs[3];
  pilgCb.checked = true;
  pilgCb.onchange();
  await document.getElementById('saveBtn').onclick();
  if (putCalls.length !== 0) throw new Error('Expected empty AnomalyPilgrimage target guard to block save');
  const bannerText = document.getElementById('statusBanner').textContent;
  if (!bannerText.includes('异象巡礼') || !bannerText.includes('添加目标')) {
    throw new Error('Unexpected guard banner: ' + bannerText);
  }

  // 6) Add a target in AnomalyPilgrimage -> save succeeds
  const pilgCard = taskList.children.find((c) => c.dataset.taskId === 'AnomalyPilgrimage');
  const addTargetBtn = findNodes(pilgCard, (n) => n.tagName === 'BUTTON' && n.textContent === '+ 添加目标')[0];
  addTargetBtn.onclick();
  await document.getElementById('saveBtn').onclick();
  if (putCalls.length !== 1) throw new Error('Expected save to succeed after adding target, got ' + putCalls.length);

  console.log('OKNTE_ANOMALY_UI_NODE_OK');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
            node_code = (
                f"const SCHEMA = {json.dumps(filtered, ensure_ascii=False)};\n"
                f"const SCRIPT_SRC = {json.dumps(script_src)};\n"
                + harness
            )
            proc = await asyncio.create_subprocess_exec(
                "node",
                "-e",
                node_code,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await proc.communicate()
            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0, f"Node oknte anomaly UI check failed:\n{stdout_text}\n{stderr_text}")
            self.assertIn("OKNTE_ANOMALY_UI_NODE_OK", stdout_text)

    async def test_admin_first_entry_auto_update_check_and_banner_reminder(self) -> None:
        import asyncio
        import shutil

        static_dir = ROOT / "CloudGameUID" / "web" / "admin"
        admin_html = (static_dir / "index.html").read_text(encoding="utf-8")
        admin_js = (static_dir / "app.js").read_text(encoding="utf-8")
        zh_locale = json.loads((static_dir / "locales" / "zh-CN.json").read_text(encoding="utf-8"))

        for token in (
            'id="mgrUpdateBanner"',
            'id="mgrUpdateBannerDetail"',
            'id="mgrUpdateBannerGoBtn"',
            'id="mgrUpdateBannerDismissBtn"',
        ):
            self.assertIn(token, admin_html)
        self.assertNotIn("innerHTML", admin_js)

        if shutil.which("node"):
            harness = r"""
const vm = require('vm');
class Elem {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.style = {};
    this._textContent = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.placeholder = '';
    this.scrolled = false;
    this.focused = false;
    this._classes = new Set();
    this.classList = {
      add: (...cs) => cs.forEach((c) => this._classes.add(c)),
      remove: (...cs) => cs.forEach((c) => this._classes.delete(c)),
      toggle: (c, f) => {
        if (f === undefined) {
          if (this._classes.has(c)) this._classes.delete(c); else this._classes.add(c);
        } else if (f) this._classes.add(c); else this._classes.delete(c);
      },
      contains: (c) => this._classes.has(c),
    };
  }
  get className() { return Array.from(this._classes).join(' '); }
  set className(v) { this._classes = new Set(String(v || '').split(/\s+/).filter(Boolean)); }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ''); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  append(...cs) { cs.forEach((c) => this.children.push(c)); }
  replaceChildren(...cs) { this.children = [...cs]; }
  addEventListener() {}
  getAttribute() { return ''; }
  scrollIntoView() { this.scrolled = true; }
  focus() { this.focused = true; }
}
function runScenario({ failCheck }) {
  const elemsById = new Map();
  const document = {
    title: '',
    createElement: (tag) => new Elem(tag),
    getElementById: (id) => {
      if (!elemsById.has(id)) {
        const el = new Elem('div');
        if (id === 'mgrUpdateBanner' || id === 'toast') el.classList.add('hidden');
        elemsById.set(id, el);
      }
      return elemsById.get(id);
    },
    querySelectorAll: () => [],
  };
  let checkCount = 0;
  function lookupI18n(obj, key) {
    return key.split('.').reduce((acc, part) => (acc && acc[part] !== undefined ? acc[part] : undefined), obj);
  }
  const windowObj = {
    GsHubPlugin: {
      ready: Promise.resolve(),
      t: (key, vars) => {
        let val = lookupI18n(ZH_LOCALE, key);
        if (typeof val !== 'string') return key;
        if (vars) {
          Object.entries(vars).forEach(([k, v]) => { val = val.replace(new RegExp('\\{' + k + '\\}', 'g'), String(v)); });
        }
        return val;
      },
      api: async (url, opts) => {
        if (url.endsWith('/overview')) {
          return {
            connected: true,
            manager_version: '0.2.0',
            connection: { server_url: 'http://127.0.0.1:15080', has_access_token: true, public_url: '' },
            manager_update: {
              current_version: '0.2.0',
              current_sha: '11111111aaaa',
              remote_sha: '',
              update_available: false,
              commits: [],
              mode: 'host_git',
              branch: 'main',
              last_checked_at: '',
              last_error: '',
              active_job: null,
            },
            catalog: [],
            schedules: [],
            binding_stats: {},
            has_legacy_okww_bindings: false,
          };
        }
        if (url.includes('/accounts')) {
          return { accounts: [], orphan_subscriptions: [], total_accounts: 0, auto_daily_accounts: 0, total_subscriptions: 0 };
        }
        if (url.endsWith('/manager/update/check') && opts && opts.method === 'POST') {
          checkCount += 1;
          if (failCheck) throw new Error('network timeout');
          return {
            current_version: '0.2.0',
            current_sha: '11111111aaaa',
            remote_sha: '22222222bbbb',
            update_available: true,
            commits: [{ sha: '22222222bbbb', message: 'fix: BT.709 decoder' }],
            mode: 'host_git',
            branch: 'main',
            last_checked_at: '2026-12-23T15:00:00Z',
            last_error: '',
            active_job: null,
          };
        }
        return {};
      },
    },
  };
  const ctx = {
    document,
    window: windowObj,
    console,
    URLSearchParams,
    setInterval: () => 0,
    clearInterval: () => {},
    setTimeout: () => 0,
    clearTimeout: () => {},
    confirm: () => true,
    JSON,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Set,
    Map,
    Math,
    Date,
    Promise,
    encodeURIComponent,
  };
  vm.createContext(ctx);
  vm.runInContext(APP_JS, ctx);
  return { document, getCheckCount: () => checkCount };
}

(async () => {
  // Scenario 1: First entry auto-checks once, shows banner + toast, go-button scrolls, dismiss hides, reload does NOT re-check
  const s1 = runScenario({ failCheck: false });
  for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r));
  if (s1.getCheckCount() !== 1) throw new Error('Expected 1 auto update check on first entry, got ' + s1.getCheckCount());
  const banner = s1.document.getElementById('mgrUpdateBanner');
  if (banner.classList.contains('hidden')) throw new Error('Expected mgrUpdateBanner visible when update available');
  const detail = s1.document.getElementById('mgrUpdateBannerDetail').textContent;
  if (!detail.includes('11111111aaaa') || !detail.includes('22222222bbbb') || !detail.includes('BT.709')) {
    throw new Error('Unexpected banner detail: ' + detail);
  }
  const toast = s1.document.getElementById('toast');
  if (toast.classList.contains('hidden') || !toast.textContent.includes('22222222bbbb')) {
    throw new Error('Expected update reminder toast, got: ' + toast.textContent);
  }
  // Clicking "前往更新" scrolls to mgrUpdateBox and focuses apply button
  s1.document.getElementById('mgrUpdateBannerGoBtn').onclick();
  if (!s1.document.getElementById('mgrUpdateBox').scrolled || !s1.document.getElementById('applyMgrUpdateBtn').focused) {
    throw new Error('Expected go-to-update button to scroll & focus');
  }
  // Clicking "稍后提醒" hides banner
  s1.document.getElementById('mgrUpdateBannerDismissBtn').onclick();
  if (!banner.classList.contains('hidden')) throw new Error('Expected banner hidden after dismiss');
  // Manual refresh does NOT trigger a second automatic /manager/update/check
  await s1.document.getElementById('reloadAllBtn').onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  if (s1.getCheckCount() !== 1) throw new Error('Reload should not re-trigger first-entry auto-check, got ' + s1.getCheckCount());

  // Scenario 2: Network error during background auto-check stays silent (no error toast)
  const s2 = runScenario({ failCheck: true });
  for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r));
  if (s2.getCheckCount() !== 1) throw new Error('Expected 1 attempted auto check in failure scenario');
  const toast2 = s2.document.getElementById('toast');
  if (!toast2.classList.contains('hidden')) throw new Error('Failure during background auto-check must stay silent, got toast: ' + toast2.textContent);

  console.log('ADMIN_AUTO_UPDATE_NODE_OK');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
            node_code = (
                f"const APP_JS = {json.dumps(admin_js)};\n"
                f"const ZH_LOCALE = {json.dumps(zh_locale)};\n"
                + harness
            )
            proc = await asyncio.create_subprocess_exec(
                "node",
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await proc.communicate(node_code.encode("utf-8"))
            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0, f"Node admin auto-update check failed:\n{stdout_text}\n{stderr_text}")
            self.assertIn("ADMIN_AUTO_UPDATE_NODE_OK", stdout_text)

    async def test_okww_farm_echo_sub_configs_with_initial_visible_false(self) -> None:
        """okww FarmEchoTask child fields with server-side visible=False must show when parent sub_configs activates."""
        import asyncio
        import re
        import shutil

        raw_tasks = {
            "tasks": [
                {"class_name": "FarmEchoTask", "name": "🌀 副本/大世界刷4C声骸", "kind": "onetime"},
            ]
        }
        raw_cfgs = {
            "FarmEchoTask": {
                "name": "🌀 副本/大世界刷4C声骸",
                "fields": [
                    {
                        "key": "Teleport to Boss",
                        "label": "传送至Boss",
                        "kind": "select",
                        "value": "No",
                        "default": "No",
                        "visible": True,
                        "options": [
                            {"value": "No", "label": "否"},
                            {"value": "Weekly Challenge", "label": "战歌重奏"},
                            {"value": "Boss Challenge", "label": "讨伐强敌"},
                            {"value": "Special Nightmare", "label": "特异梦魇"},
                        ],
                        "sub_configs": {
                            "Weekly Challenge": ["Which Weekly Boss to Teleport", "Boss Level"],
                            "Boss Challenge": ["Which Boss Challenge to Teleport", "Boss Level"],
                            "Special Nightmare": ["Which Special Nightmare to Teleport", "Boss Level"],
                        },
                    },
                    {
                        "key": "Boss Level",
                        "label": "Boss等级",
                        "kind": "select",
                        "value": "80",
                        "default": "80",
                        "visible": False,
                        "options": [{"value": v, "label": v} for v in ("50", "60", "70", "80", "90")],
                    },
                    {
                        "key": "Which Weekly Boss to Teleport",
                        "label": "传送到第几个周常Boss",
                        "kind": "integer",
                        "value": 1,
                        "default": 1,
                        "visible": False,
                    },
                    {
                        "key": "Which Boss Challenge to Teleport",
                        "label": "传送到第几个Boss挑战",
                        "kind": "integer",
                        "value": 1,
                        "default": 1,
                        "visible": False,
                    },
                    {
                        "key": "Which Special Nightmare to Teleport",
                        "label": "传送到第几个特异梦魇",
                        "kind": "integer",
                        "value": 1,
                        "default": 1,
                        "visible": False,
                    },
                    {
                        "key": "Static Hidden Field",
                        "label": "静态隐藏项",
                        "kind": "text",
                        "value": "",
                        "default": "",
                        "visible": False,
                    },
                    {
                        "key": "Enable External Cmd",
                        "label": "执行外部命令",
                        "kind": "boolean",
                        "value": False,
                        "default": False,
                        "visible": True,
                        "sub_configs": {"True": ["External Cmd Path"]},
                    },
                    {
                        "key": "External Cmd Path",
                        "label": "外部命令",
                        "kind": "text",
                        "value": "",
                        "default": "",
                        "visible": False,
                    },
                    {
                        "key": "Region Modes",
                        "label": "地区建设",
                        "kind": "multi_selection",
                        "value": ["据点兑换"],
                        "default": ["据点兑换"],
                        "visible": True,
                        "options": [
                            {"value": "据点兑换", "label": "据点兑换"},
                            {"value": "买卖货", "label": "买卖货"},
                        ],
                        "sub_configs": {
                            "据点兑换": ["Only Priority"],
                            "买卖货": ["Buy Only"],
                        },
                    },
                    {
                        "key": "Only Priority",
                        "label": "仅购买优先商品",
                        "kind": "boolean",
                        "value": False,
                        "default": False,
                        "visible": True,
                    },
                    {
                        "key": "Buy Only",
                        "label": "只买不卖",
                        "kind": "boolean",
                        "value": False,
                        "default": False,
                        "visible": False,
                    },
                ],
            }
        }
        schema = self.user_web_mod.normalize_game_schema("okww", raw_tasks, raw_cfgs)

        template_path = ROOT / "CloudGameUID" / "cloudgameuid_manager" / "templates" / "user_task_config.html"
        html_text = template_path.read_text(encoding="utf-8")
        m = re.search(r"<script>\s*(.*)\s*</script>", html_text, re.DOTALL)
        self.assertIsNotNone(m)
        script_src = m.group(1).replace(
            "__BOOTSTRAP_JSON__",
            json.dumps({
                "api_base": "/api",
                "token": "tok",
                "user_id": "u1",
                "require_pin": False,
                "pin_verified": True,
                "expires_at": 4102444800,
            }),
        )

        if shutil.which("node"):
            harness = r"""
const vm = require('vm');
class Elem {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.classList = new Set();
    this.classList.add = (...cs) => cs.forEach((c) => Set.prototype.add.call(this.classList, c));
    this.classList.remove = (...cs) => cs.forEach((c) => Set.prototype.delete.call(this.classList, c));
    this.classList.toggle = (c, f) => {
      if (f === undefined) {
        if (this.classList.has(c)) this.classList.delete(c); else this.classList.add(c);
      } else if (f) this.classList.add(c); else this.classList.delete(c);
    };
    this.classList.contains = (c) => this.classList.has(c);
    this._textContent = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
  }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ''); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  addEventListener() {}
  setAttribute(k, v) { this[k] = v; }
  scrollIntoView() {}
  focus() {}
}
function findNodes(root, pred, out = []) {
  if (!root) return out;
  if (pred(root)) out.push(root);
  for (const c of (root.children || [])) findNodes(c, pred, out);
  return out;
}
const elemsById = new Map();
const document = {
  getElementById(id) {
    if (!elemsById.has(id)) elemsById.set(id, new Elem('div'));
    return elemsById.get(id);
  },
  createElement(tag) { return new Elem(tag); },
  createTextNode(t) { return { tagName: '#TEXT', textContent: String(t) }; },
  querySelectorAll() { return []; },
};
const stateResp = {
  ok: true,
  selected_game_id: 'okww',
  games: [{
    game_id: 'okww',
    display_name: '鸣潮 (OK-WW)',
    trigger: 'okww',
    auto_daily_enabled: true,
    auto_daily_time: '04:30',
    task_timeout_minutes: 90,
    default_tasks: ['DailyTask'],
    active_alias: '账号1',
    accounts: [{
      alias: '账号1',
      account_tag: 'okww_u1',
      session_valid: true,
      auto_daily: false,
      tasks: ['FarmEchoTask'],
      task_configs: {},
      regular_tasks: ['FarmEchoTask'],
      regular_task_configs: {},
      extra_options: {},
    }],
  }],
};
const fetch = async (url) => {
  if (url.endsWith('/state')) return { status: 200, ok: true, json: async () => stateResp };
  if (url.includes('/schema')) return { status: 200, ok: true, json: async () => ({ ok: true, schema: SCHEMA }) };
  return { status: 200, ok: true, json: async () => ({ ok: true }) };
};
const sandbox = {
  window: { __USER_CONFIG_BOOT__: { api_base: '/api', token: 'tok', user_id: 'u1' }, addEventListener() {} },
  document, fetch, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {}, encodeURIComponent, console, JSON, Map, Set, Array, Object, String, Number, Boolean, Error,
};
vm.createContext(sandbox);
vm.runInContext(SCRIPT_SRC, sandbox);

(async () => {
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
  const taskList = document.getElementById('taskList');
  const card = taskList.children.find((c) => c.dataset.taskId === 'FarmEchoTask');
  const cfgBtn = findNodes(card, (n) => n.tagName === 'BUTTON' && n.textContent.includes('配置项'))[0];
  cfgBtn.onclick();

  const openCard = taskList.children.find((c) => c.dataset.taskId === 'FarmEchoTask');
  const rowByKey = (k) => findNodes(openCard, (n) => n.dataset && n.dataset.fieldKey === k)[0];
  const isHidden = (k) => {
    const r = rowByKey(k);
    if (!r) throw new Error('Missing field row: ' + k);
    return r.classList.contains('hidden');
  };

  // Initially Teleport to Boss = 'No' -> all 4 boss sub-configs + static hidden field are hidden
  for (const k of ['Boss Level', 'Which Weekly Boss to Teleport', 'Which Boss Challenge to Teleport', 'Which Special Nightmare to Teleport', 'Static Hidden Field']) {
    if (!isHidden(k)) throw new Error('Expected initially hidden: ' + k);
  }

  const tpSel = findNodes(rowByKey('Teleport to Boss'), (n) => n.tagName === 'SELECT')[0];

  // Switch -> Weekly Challenge (战歌重奏)
  tpSel.value = JSON.stringify('Weekly Challenge');
  tpSel.onchange();
  if (isHidden('Which Weekly Boss to Teleport') || isHidden('Boss Level')) {
    throw new Error('Weekly Challenge must reveal Which Weekly Boss to Teleport & Boss Level');
  }
  if (!isHidden('Which Boss Challenge to Teleport') || !isHidden('Which Special Nightmare to Teleport') || !isHidden('Static Hidden Field')) {
    throw new Error('Other boss sub-configs & static hidden field must remain hidden for Weekly Challenge');
  }

  // Switch -> Boss Challenge (讨伐强敌)
  tpSel.value = JSON.stringify('Boss Challenge');
  tpSel.onchange();
  if (isHidden('Which Boss Challenge to Teleport') || isHidden('Boss Level')) {
    throw new Error('Boss Challenge must reveal Which Boss Challenge to Teleport & Boss Level');
  }
  if (!isHidden('Which Weekly Boss to Teleport') || !isHidden('Which Special Nightmare to Teleport')) {
    throw new Error('Other boss sub-configs must hide for Boss Challenge');
  }

  // Switch -> Special Nightmare (特异梦魇)
  tpSel.value = JSON.stringify('Special Nightmare');
  tpSel.onchange();
  if (isHidden('Which Special Nightmare to Teleport') || isHidden('Boss Level')) {
    throw new Error('Special Nightmare must reveal Which Special Nightmare to Teleport & Boss Level');
  }
  if (!isHidden('Which Weekly Boss to Teleport') || !isHidden('Which Boss Challenge to Teleport')) {
    throw new Error('Other boss sub-configs must hide for Special Nightmare');
  }

  // Switch back -> No
  tpSel.value = JSON.stringify('No');
  tpSel.onchange();
  for (const k of ['Boss Level', 'Which Weekly Boss to Teleport', 'Which Boss Challenge to Teleport', 'Which Special Nightmare to Teleport']) {
    if (!isHidden(k)) throw new Error('Expected hidden again for No: ' + k);
  }

  // Boolean sub_configs ("True" from Python vs JS boolean true)
  if (!isHidden('External Cmd Path')) throw new Error('Expected External Cmd Path hidden when checkbox=false');
  const extChk = findNodes(rowByKey('Enable External Cmd'), (n) => n.tagName === 'INPUT' && n.type === 'checkbox')[0];
  extChk.checked = true;
  extChk.onchange();
  if (isHidden('External Cmd Path')) throw new Error('Expected External Cmd Path visible when checkbox=true (Python "True" key)');

  // Multi-selection array sub_configs
  if (isHidden('Only Priority') || !isHidden('Buy Only')) {
    throw new Error('Expected Only Priority visible and Buy Only hidden initially for Region Modes=["据点兑换"]');
  }
  const regionChks = findNodes(rowByKey('Region Modes'), (n) => n.tagName === 'INPUT' && n.type === 'checkbox');
  regionChks[1].checked = true; // enable "买卖货"
  regionChks[1].onchange();
  if (isHidden('Buy Only')) throw new Error('Expected Buy Only visible after checking "买卖货"');

  console.log('OKWW_FARM_ECHO_SUB_CONFIGS_OK');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
            node_code = (
                f"const SCHEMA = {json.dumps(schema, ensure_ascii=False)};\n"
                f"const SCRIPT_SRC = {json.dumps(script_src)};\n"
                + harness
            )
            proc = await asyncio.create_subprocess_exec(
                "node",
                "-e",
                node_code,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await proc.communicate()
            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0, f"Node okww FarmEchoTask sub_configs check failed:\n{stdout_text}\n{stderr_text}")
            self.assertIn("OKWW_FARM_ECHO_SUB_CONFIGS_OK", stdout_text)

    async def test_admin_settings_queue_and_game_update_check_apis(self) -> None:
        """Cover PR #3 admin settings, queue actions, game update check (with parallel mirror race & cache invalidation)."""
        import asyncio
        from unittest.mock import patch

        cfg_values: dict[str, Any] = {
            "CGTrigger": "cg",
            "CGMLoginTTL": 300,
            "CGMLoginQR": False,
            "CGMGroupLoginRequireConfirm": False,
            "CGMConfigTTL": 600,
            "CGHelpTheme": "红黑",
            "CGMPollInterval": 5.0,
            "CGMRequestTimeout": 30.0,
            "CGMServerUrl": "http://127.0.0.1:15080",
            "CGMAccessToken": "tok",
            "CGMPublicUrl": "https://bot.example.com",
        }

        class _FakeCfgStore:
            def get_config(self, key: str):
                return type("E", (), {"data": cfg_values.get(key)})()

            def set_config(self, key: str, value: Any) -> None:
                cfg_values[key] = value

        fake_cg_config = stub_module(
            "CloudGameUID.cloudgameuid_config.cg_config",
            cgconfig=_FakeCfgStore(),
            get_cg_trigger=lambda: str(cfg_values["CGTrigger"]),
            get_cg_help_theme=lambda: str(cfg_values["CGHelpTheme"]),
            get_cgm_access_token=lambda: str(cfg_values["CGMAccessToken"]),
            get_cgm_config_ttl=lambda: float(cfg_values["CGMConfigTTL"]),
            get_cgm_group_login_require_confirm=lambda: bool(cfg_values["CGMGroupLoginRequireConfirm"]),
            get_cgm_login_qr=lambda: bool(cfg_values["CGMLoginQR"]),
            get_cgm_login_ttl=lambda: float(cfg_values["CGMLoginTTL"]),
            get_cgm_poll_interval=lambda: float(cfg_values["CGMPollInterval"]),
            get_cgm_public_url=lambda: str(cfg_values["CGMPublicUrl"]),
            get_cgm_request_timeout=lambda: float(cfg_values["CGMRequestTimeout"]),
            get_cgm_server_url=lambda: str(cfg_values["CGMServerUrl"]),
        )
        fake_res_path = stub_module(
            "CloudGameUID.utils.resource.RESOURCE_PATH",
            OKWW_BINDINGS_PATH=Path("/tmp/nonexistent_okww_bindings.json"),
            CGM_PROFILE_USAGE_PATH=Path("/tmp/nonexistent_profile_usage.json"),
        )

        # Fake httpx.AsyncClient for _remote_head_sha racing test
        remote_calls: list[str] = []
        remote_mode = {"direct_fails": True, "sha": "a" * 40}

        class _RaceAsyncClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url: str):
                remote_calls.append(url)
                if remote_mode["direct_fails"] and url.startswith("https://github.com/"):
                    raise RuntimeError("direct github blocked")
                if "info/refs" in url:
                    body = f"001e# service=git-upload-pack\n0000{remote_mode['sha']} refs/heads/main\n".encode("utf-8")
                    resp = _FakeResponse(200, content=body)
                    resp.raise_for_status = lambda: None
                    return resp
                resp = _FakeResponse(200, json_data=[{"sha": remote_mode["sha"]}])
                resp.raise_for_status = lambda: None
                return resp

        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_manager/schedules.py",
                "CloudGameUID/cloudgameuid_manager/bindings.py",
                "CloudGameUID/cloudgameuid_manager/client.py",
                "CloudGameUID/cloudgameuid_manager/admin_api.py",
            ],
            {
                "httpx": stub_module(
                    "httpx",
                    AsyncClient=_RaceAsyncClient,
                    TimeoutException=_FakeTimeoutError,
                    HTTPError=_FakeHTTPError,
                ),
                "CloudGameUID.cloudgameuid_config.cg_config": fake_cg_config,
                "CloudGameUID.utils.resource.RESOURCE_PATH": fake_res_path,
            },
        )
        admin_mod = loaded["CloudGameUID/cloudgameuid_manager/admin_api.py"]

        # 1. _remote_head_sha parallel race: direct github.com fails -> gh-proxy.com wins immediately
        sha, err = await admin_mod._remote_head_sha("https://github.com/Neroliu/ok-nte.git", "main")
        self.assertEqual(sha, "a" * 40)
        self.assertEqual(err, "")
        self.assertTrue(any(u.startswith("https://gh-proxy.com/https://github.com/") for u in remote_calls))

        # 2. Controller tests: settings, queue, game update check + cache invalidation
        queue_ops: list[tuple[str, Any]] = []
        game_info_state = {
            "installed": True,
            "spec": {"id": "oknte", "default_repo_url": "https://github.com/Neroliu/ok-nte", "default_branch": "main"},
            "instance": {"repo_url": "https://github.com/Neroliu/ok-nte", "branch": "main", "commit_sha": "bbbbbbb"},
        }

        class _FakeAdminClient:
            async def get_queue_snapshot(self, *, history_limit: int = 20):
                return {"current": None, "waiting": [], "history_limit": history_limit}

            async def stop_current_queue_task(self, *, pool: str | None = None):
                queue_ops.append(("stop_current", pool))
                return {"ok": True}

            async def clear_waiting_queue(self, *, pool: str | None = None):
                queue_ops.append(("clear_waiting", pool))
                return {"ok": True}

            async def cancel_task(self, task_id: str, *, reason: str = ""):
                queue_ops.append(("cancel_task", task_id))
                return {"ok": True}

            async def get_game(self, gid: str):
                return dict(game_info_state)

            async def update_game(self, gid: str, opts: dict[str, Any]):
                return {"job_id": "job-upd-1"}

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            ctrl = admin_mod.CGMAdminController(
                bindings=bindings,
                schedules=schedules,
                client_factory=lambda: _FakeAdminClient(),
            )

            # 2a. Plugin settings GET & PUT validation
            s0 = ctrl.get_plugin_settings()
            self.assertEqual(s0["CGTrigger"], "cg")
            self.assertEqual(s0["CGHelpTheme"], "红黑")

            ok, msg, data = ctrl.update_plugin_settings({
                "CGTrigger": "cloud",
                "CGMLoginTTL": 600,
                "CGMLoginQR": True,
                "CGMGroupLoginRequireConfirm": "true",
                "CGMConfigTTL": 900,
                "CGHelpTheme": "蓝紫",
                "CGMPollInterval": 3.5,
                "CGMRequestTimeout": 45.0,
            })
            self.assertTrue(ok, msg)
            self.assertEqual(data["CGTrigger"], "cloud")
            self.assertEqual(data["CGMLoginTTL"], 600)
            self.assertTrue(data["CGMLoginQR"])
            self.assertTrue(data["CGMGroupLoginRequireConfirm"])
            self.assertEqual(data["CGHelpTheme"], "蓝紫")
            self.assertEqual(data["CGMPollInterval"], 3.5)

            for bad_payload in (
                {"CGTrigger": "bad trigger"},
                {"CGMLoginTTL": 10},
                {"CGMLoginTTL": "abc"},
                {"CGMPollInterval": float("nan")},
                {"CGMRequestTimeout": 999.0},
                {"CGHelpTheme": "绿黄"},
            ):
                ok_bad, _, _ = ctrl.update_plugin_settings(bad_payload)
                self.assertFalse(ok_bad, f"Expected validation error for {bad_payload}")

            # 2b. Queue snapshot & actions
            ok_q, _, q_snap = await ctrl.get_queue_snapshot()
            self.assertTrue(ok_q)
            self.assertEqual(q_snap["history_limit"], 20)

            ok_s, _, _ = await ctrl.queue_action("stop_current", {"pool": "task"})
            ok_c, _, _ = await ctrl.queue_action("clear_waiting", {"pool": "login"})
            ok_x, _, _ = await ctrl.queue_action("cancel_task", {"task_id": "t-9"})
            self.assertTrue(ok_s and ok_c and ok_x)
            self.assertEqual(queue_ops, [("stop_current", "task"), ("clear_waiting", "login"), ("cancel_task", "t-9")])

            ok_missing, _, _ = await ctrl.queue_action("cancel_task", {})
            ok_unknown, _, _ = await ctrl.queue_action("drop_db", {})
            self.assertFalse(ok_missing)
            self.assertFalse(ok_unknown)

            # 2c. Game update check, 5-min caching, and invalidation on game_action("update")
            remote_calls.clear()
            ok_u1, _, u1 = await ctrl.check_game_update("oknte")
            self.assertTrue(ok_u1)
            self.assertTrue(u1["checkable"])
            self.assertTrue(u1["update_available"])
            calls_after_first = len(remote_calls)
            self.assertGreater(calls_after_first, 0)

            # Second call hits cache (no extra HTTP calls)
            ok_u2, _, u2 = await ctrl.check_game_update("oknte")
            self.assertTrue(ok_u2 and u2["update_available"])
            self.assertEqual(len(remote_calls), calls_after_first)

            # Running update action clears cache; after commit_sha matches remote, reports up-to-date
            ok_act, _, _ = await ctrl.game_action("oknte", "update", {})
            self.assertTrue(ok_act)
            game_info_state["instance"]["commit_sha"] = "aaaaaaa"
            ok_u3, _, u3 = await ctrl.check_game_update("oknte")
            self.assertTrue(ok_u3)
            self.assertTrue(u3["checkable"])
            self.assertFalse(u3["update_available"])
            self.assertGreater(len(remote_calls), calls_after_first)

            # Uninstalled game returns update_available=False without HTTP calls
            game_info_state["installed"] = False
            before_uninst = len(remote_calls)
            ok_u4, _, u4 = await ctrl.check_game_update("oknte")
            self.assertTrue(ok_u4)
            self.assertFalse(u4["update_available"])
            self.assertEqual(len(remote_calls), before_uninst)

            # 2d. Verify all 5 new admin routes are registered with admin_dep
            registered_admin_routes: list[tuple[str, str, Any]] = []

            class _FakePluginAPI:
                def __init__(self, *args, **kwargs):
                    self.prefix = kwargs.get("prefix", "")

                def _reg(self, method: str, path: str):
                    def deco(fn):
                        registered_admin_routes.append((method, path, fn))
                        return fn
                    return deco

                def get(self, path: str):
                    return self._reg("GET", path)

                def post(self, path: str):
                    return self._reg("POST", path)

                def put(self, path: str):
                    return self._reg("PUT", path)

                def delete(self, path: str):
                    return self._reg("DELETE", path)

            fake_webconsole = {
                "fastapi": stub_module("fastapi", Depends=lambda fn: ("DEPENDS", fn), Request=object),
                "gsuid_core.webconsole.plugin_page": stub_module(
                    "gsuid_core.webconsole.plugin_page",
                    PluginAPI=_FakePluginAPI,
                    api_ok=lambda data=None, msg="": {"ok": True, "data": data, "msg": msg},
                    api_fail=lambda msg="": {"ok": False, "msg": msg},
                    register_plugin_page=lambda **kw: None,
                ),
                "gsuid_core.webconsole.web_api": stub_module(
                    "gsuid_core.webconsole.web_api",
                    require_admin="REQUIRE_ADMIN_DEP",
                ),
            }
            with patch.dict("sys.modules", fake_webconsole):
                self.assertTrue(admin_mod.register_cgm_admin_page_and_api(ctrl))
            route_pairs = {(m, p) for m, p, _ in registered_admin_routes}
            for expected in (
                ("GET", "/admin/settings"),
                ("PUT", "/admin/settings"),
                ("GET", "/admin/queue"),
                ("POST", "/admin/queue/action"),
                ("GET", "/admin/games/{game_id}/update/check"),
                ("POST", "/admin/manager/update/rollback"),
                ("POST", "/admin/manager/restart"),
                ("GET", "/admin/manager/settings"),
                ("PUT", "/admin/manager/settings"),
                ("GET", "/admin/browser/status"),
                ("POST", "/admin/browser/action"),
                ("GET", "/admin/browser/screenshot"),
                ("GET", "/admin/browser/profiles"),
                ("DELETE", "/admin/browser/profiles/{game_id}/{account_tag}"),
                ("POST", "/admin/native/action"),
                ("GET", "/admin/jobs"),
                ("GET", "/admin/logs/channels"),
                ("GET", "/admin/logs/recent"),
                ("GET", "/admin/logs/files"),
                ("GET", "/admin/logs/files/download"),
                ("POST", "/admin/logs/cleanup"),
                ("POST", "/admin/gateway/probe"),
                ("POST", "/admin/games/{game_id}/reinstall"),
            ):
                self.assertIn(expected, route_pairs)

    async def test_admin_full_cgm_feature_parity(self) -> None:
        from unittest.mock import patch

        calls: list[tuple[str, str, Any, dict[str, Any]]] = []

        def handler(method: str, path: str, body: Any, params: dict, headers: dict):
            _ = headers
            calls.append((method, path, body, dict(params)))
            if path == "/api/manager/settings" and method == "GET":
                return _FakeResponse(200, {"success": True, "data": {"pypi_index_url": "https://pypi.tuna.tsinghua.edu.cn/simple", "log_retention_days": 7}})
            if path == "/api/manager/settings" and method == "PUT":
                return _FakeResponse(200, {"success": True, "data": dict(body or {})})
            if path == "/api/manager/update/rollback":
                return _FakeResponse(200, {"success": True, "data": {"job_id": "job-rb-1"}})
            if path == "/api/manager/restart":
                return _FakeResponse(200, {"success": True, "data": {"restarting": True}})
            if path == "/api/browser/status":
                return _FakeResponse(200, {"success": True, "data": {"task": {"running": True}, "login": {"running": False}}})
            if path == "/api/browser/start":
                return _FakeResponse(200, {"success": True, "data": {"started": True}})
            if path == "/api/browser/screenshot":
                return _FakeResponse(200, content=b"\x89PNG\r\n\x1a\nfake", headers={"content-type": "image/png"})
            if path == "/api/browser/profiles" and method == "GET":
                return _FakeResponse(200, {"success": True, "data": [{"game_id": "okww", "account_tag": "u1", "size_bytes": 1024}]})
            if path == "/api/browser/profiles/okww/u1" and method == "DELETE":
                return _FakeResponse(200, {"success": True, "data": {"deleted": True}})
            if path == "/api/native/start":
                return _FakeResponse(200, {"success": True, "data": {"running": True}})
            if path == "/api/manager/jobs":
                return _FakeResponse(200, {"success": True, "data": [{"job_id": "j1", "status": "succeeded"}]})
            if path == "/api/logs/channels":
                return _FakeResponse(200, {"success": True, "data": ["manager", "browser", "native"]})
            if path == "/api/logs/manager":
                return _FakeResponse(200, {"success": True, "data": [{"level": "INFO", "message": "ok"}]})
            if path == "/api/logs/files":
                return _FakeResponse(200, {"success": True, "data": [{"path": "manager/2026-12-28.log", "size_bytes": 12}]})
            if path == "/api/logs/files/manager/2026-12-28.log":
                return _FakeResponse(200, content=b"line1\nline2\n", headers={"content-type": "text/plain; charset=utf-8"})
            if path == "/api/logs/cleanup":
                return _FakeResponse(200, {"success": True, "data": {"deleted_count": 3}})
            if path == "/api/manager/games/okww/reinstall":
                return _FakeResponse(200, {"success": True, "data": {"job_id": "job-reinst-1"}})
            if path == "/api/queue" and method == "GET":
                return _FakeResponse(200, {"success": True, "data": {"current": None, "waiting": [], "history": []}})
            if path == "/api/queue/tasks" and method == "POST":
                return _FakeResponse(200, {"success": True, "data": {"task_id": "qt-1"}})
            if path == "/api/queue/tasks/login-1/complete":
                return _FakeResponse(200, {"success": True, "data": {"completed": True}})
            if path == "/api/games/okww/api/status":
                return _FakeResponse(200, {"success": True, "data": {"running": False}})
            return _FakeResponse(404, {"success": False, "message": f"unexpected {method} {path}"})

        class _StoreVal:
            def __init__(self, data: Any):
                self.data = data

        cfg_store = {
            "CGMServerUrl": "http://127.0.0.1:15080",
            "CGMAccessToken": "tok",
            "CGMPublicBaseUrl": "",
            "CGTrigger": "cg",
            "CGMLoginTTL": 300,
            "CGMLoginQR": True,
            "CGMGroupLoginRequireConfirm": False,
            "CGMConfigTTL": 600,
            "CGHelpTheme": "红黑",
            "CGMPollInterval": 3.0,
            "CGMRequestTimeout": 30.0,
        }

        class _FakeCGConfig:
            def get_config(self, key: str):
                return _StoreVal(cfg_store[key])

            def set_config(self, key: str, value: Any):
                cfg_store[key] = value

        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_manager/schedules.py",
                "CloudGameUID/cloudgameuid_manager/bindings.py",
                "CloudGameUID/cloudgameuid_manager/client.py",
                "CloudGameUID/cloudgameuid_manager/admin_api.py",
            ],
            {
                "httpx": _httpx_stub(),
                "CloudGameUID.cloudgameuid_config.cg_config": stub_module(
                    "CloudGameUID.cloudgameuid_config.cg_config",
                    cgconfig=_FakeCGConfig(),
                    get_cg_trigger=lambda: str(cfg_store["CGTrigger"]),
                    get_cg_help_theme=lambda: str(cfg_store["CGHelpTheme"]),
                    get_cgm_access_token=lambda: str(cfg_store["CGMAccessToken"]),
                    get_cgm_config_ttl=lambda: float(cfg_store["CGMConfigTTL"]),
                    get_cgm_group_login_require_confirm=lambda: bool(cfg_store["CGMGroupLoginRequireConfirm"]),
                    get_cgm_login_qr=lambda: bool(cfg_store["CGMLoginQR"]),
                    get_cgm_login_ttl=lambda: float(cfg_store["CGMLoginTTL"]),
                    get_cgm_poll_interval=lambda: float(cfg_store["CGMPollInterval"]),
                    get_cgm_public_url=lambda: str(cfg_store["CGMPublicBaseUrl"]),
                    get_cgm_request_timeout=lambda: float(cfg_store["CGMRequestTimeout"]),
                    get_cgm_server_url=lambda: str(cfg_store["CGMServerUrl"]),
                ),
                "CloudGameUID.utils.resource.RESOURCE_PATH": stub_module(
                    "CloudGameUID.utils.resource.RESOURCE_PATH",
                    OKWW_BINDINGS_PATH=Path("/tmp/nonexistent_okww_bindings.json"),
                    CGM_PROFILE_USAGE_PATH=Path("/tmp/nonexistent_profile_usage.json"),
                ),
            },
        )
        admin_mod = loaded["CloudGameUID/cloudgameuid_manager/admin_api.py"]
        client_mod = loaded["CloudGameUID/cloudgameuid_manager/client.py"]
        client = client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))

        with tempfile.TemporaryDirectory() as tmp:
            bindings = self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json")
            schedules = self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json")
            ctrl = admin_mod.CGMAdminController(
                bindings=bindings,
                schedules=schedules,
                client_factory=lambda: client,
            )

            ok, _, s = await ctrl.get_manager_settings()
            self.assertTrue(ok)
            self.assertEqual(s["log_retention_days"], 7)

            ok, _, s2 = await ctrl.update_manager_settings({"log_retention_days": 14})
            self.assertTrue(ok)
            self.assertEqual(s2["log_retention_days"], 14)

            ok, _, rb = await ctrl.rollback_manager_update({"restart_after": True})
            self.assertTrue(ok)
            self.assertEqual(rb["job_id"], "job-rb-1")

            ok, _, rst = await ctrl.restart_manager({"delay_seconds": 1.0})
            self.assertTrue(ok)
            self.assertTrue(rst["restarting"])

            ok, _, bs = await ctrl.get_browser_status()
            self.assertTrue(ok)
            self.assertTrue(bs["task"]["running"])

            ok, _, _ = await ctrl.browser_action({"action": "start", "pool": "task"})
            self.assertTrue(ok)

            ok, _, shot = await ctrl.get_browser_screenshot_b64(pool="task")
            self.assertTrue(ok)
            self.assertTrue(shot["data_url"].startswith("data:image/png;base64,"))

            ok, _, profs = await ctrl.list_browser_profiles()
            self.assertTrue(ok)
            self.assertEqual(len(profs), 1)

            ok, _, _ = await ctrl.delete_browser_profile("okww", "u1")
            self.assertTrue(ok)

            ok, _, _ = await ctrl.native_action({"action": "start"})
            self.assertTrue(ok)

            ok, _, jobs = await ctrl.list_jobs(limit=10)
            self.assertTrue(ok)
            self.assertEqual(jobs[0]["job_id"], "j1")

            ok, _, ch = await ctrl.list_log_channels()
            self.assertTrue(ok)
            self.assertEqual(ch[0], "manager")

            ok, _, rec = await ctrl.get_channel_logs("manager", limit=50, level="INFO", keyword="ok")
            self.assertTrue(ok)
            self.assertEqual(rec[0]["message"], "ok")

            ok, _, files = await ctrl.list_log_files()
            self.assertTrue(ok)
            self.assertEqual(files[0]["path"], "manager/2026-12-28.log")

            ok, _, dl = await ctrl.download_log_file_text("manager/2026-12-28.log")
            self.assertTrue(ok)
            self.assertIn("line1", dl["content"])

            ok, _, cl = await ctrl.cleanup_logs({"retention_days": 7})
            self.assertTrue(ok)
            self.assertEqual(cl["deleted_count"], 3)

            ok, _, pr = await ctrl.probe_gateway({"game_id": "okww", "path": "/api/status"})
            self.assertTrue(ok)
            self.assertFalse(pr["response"]["data"]["running"])

            ok, _, sub = await ctrl.queue_action(
                "submit_task",
                {"game_id": "okww", "kind": "run_tasks", "account_tag": "u1", "tasks": ["DailyTask"]},
            )
            self.assertTrue(ok)
            self.assertEqual(sub["waiting"], [])
            self.assertTrue(any(m == "POST" and p == "/api/queue/tasks" for m, p, _, _ in calls))

            ok, _, comp = await ctrl.queue_action("complete_session", {"task_id": "login-1"})
            self.assertTrue(ok)
            self.assertEqual(comp["waiting"], [])
            self.assertTrue(any(m == "POST" and p == "/api/queue/tasks/login-1/complete" for m, p, _, _ in calls))

            ok, _, reinst = await ctrl.game_action("okww", "reinstall", {"branch": "main"})
            self.assertTrue(ok)
            self.assertEqual(reinst["job_id"], "job-reinst-1")

            # Static HTML/JS parity checks
            admin_html = (ROOT / "CloudGameUID" / "web" / "admin" / "index.html").read_text(encoding="utf-8")
            for elem_id in (
                'data-page="browser"',
                'data-page="logs"',
                'id="rollbackMgrUpdateBtn"',
                'id="restartMgrBtn"',
                'id="reinstallGameBtn"',
                'id="saveGameAdvConfigBtn"',
                'id="qSubmitBtn"',
                'id="captureShotBtn"',
                'id="logsCleanupBtn"',
                'id="saveMgrSettingsBtn"',
                'id="runProbeBtn"',
            ):
                self.assertIn(elem_id, admin_html)

    async def test_chat_install_reinstall_and_update_all_commands(self) -> None:
        """Verify owner-only chat commands: cg安装/重装/更新/更新全部/更新manager and <game>安装/重装/更新."""
        with tempfile.TemporaryDirectory() as tmp:
            res_root = Path(tmp) / "CloudGameUID"
            res_root.mkdir(parents=True, exist_ok=True)

            class _DummySV:
                def __init__(self, *_a, **_kw):
                    pass

                def on_regex(self, *_a, **_kw):
                    def deco(fn):
                        return fn
                    return deco

            class _DummyField:
                def __init__(self, title="", desc="", data=None, **kw):
                    self.title = title
                    self.desc = desc
                    self.data = data
                    self.options = kw.get("options") or []

            class _DummyStringConfig:
                def __init__(self, _name, _path, defaults):
                    self._vals = {k: _DummyField(data=v.data) for k, v in defaults.items()}

                def get_config(self, key: str):
                    return self._vals[key]

                def set_config(self, key: str, value: Any) -> None:
                    self._vals[key].data = value

            class _FakeBot:
                def __init__(self) -> None:
                    self.messages: list[str] = []

                async def send(self, msg: Any) -> None:
                    self.messages.append(str(msg))

            class _FakeEvent:
                def __init__(self, *, user_id: str = "10001", user_pm: int = 1, raw_text: str = "") -> None:
                    self.user_id = user_id
                    self.user_pm = user_pm
                    self.raw_text = raw_text
                    self.user_type = "direct"
                    self.group_id = None
                    self.bot_id = "onebot"

            stubs = {
                "httpx": _httpx_stub(),
                "gsuid_core.aps": stub_module("gsuid_core.aps", scheduler=object()),
                "gsuid_core.bot": stub_module("gsuid_core.bot", Bot=object),
                "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
                "gsuid_core.subscribe": stub_module("gsuid_core.subscribe", Subscribe=object, gs_subscribe=object()),
                "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_DummySV),
                "gsuid_core.data_store": stub_module("gsuid_core.data_store", get_res_path=lambda _p: res_root),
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
            loaded = load_modules(
                [
                    "CloudGameUID/utils/resource/RESOURCE_PATH.py",
                    "CloudGameUID/utils/sender.py",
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
                    "CloudGameUID/cloudgameuid_core/registry.py",
                    "CloudGameUID/cloudgameuid_core/coordinator.py",
                    "CloudGameUID/cloudgameuid_core/__init__.py",
                ],
                stubs,
            )

            cg_cfg = loaded["CloudGameUID/cloudgameuid_config/cg_config.py"]
            core_mod = loaded["CloudGameUID/cloudgameuid_core/__init__.py"]
            mgr_mod = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]
            client_mod = loaded["CloudGameUID/cloudgameuid_manager/client.py"]
            cg_cfg.cgconfig.set_config("CGMServerUrl", "http://127.0.0.1:15080")

            # 1. Command parsing tests (global `cg` and per-game triggers)
            self.assertEqual(core_mod.parse_cg_command("cg安装 okww", "cg"), (True, "install", "okww"))
            self.assertEqual(core_mod.parse_cg_command("cg安装zod main", "cg"), (True, "install", "zod main"))
            self.assertEqual(core_mod.parse_cg_command("cg重装 鸣潮 dev", "cg"), (True, "reinstall", "鸣潮 dev"))
            self.assertEqual(core_mod.parse_cg_command("cg更新全部", "cg"), (True, "update_all", ""))
            self.assertEqual(core_mod.parse_cg_command("cg更新 全部", "cg"), (True, "update", "全部"))
            self.assertEqual(core_mod.parse_cg_command("cg更新", "cg"), (True, "update", ""))
            self.assertEqual(core_mod.parse_cg_command("cg更新 manager", "cg"), (True, "update", "manager"))
            self.assertEqual(core_mod.parse_cg_command("cg更新okef", "cg"), (True, "update", "okef"))
            self.assertEqual(core_mod.parse_cg_command("云游戏更新全部", "cg"), (True, "update_all", ""))
            self.assertEqual(mgr_mod.parse_game_command("okww安装 main", "okww"), (True, "install", "main"))
            self.assertEqual(mgr_mod.parse_game_command("zod重装", "zod"), (True, "reinstall", ""))
            self.assertEqual(mgr_mod.parse_game_command("zod更新", "zod"), (True, "update", ""))

            # 2. Fake CloudGameManager backend state
            state: dict[str, Any] = {
                "mgr_update_available": True,
                "mgr_unsupported": False,
                "mgr_sha": "1111111",
                "mgr_remote_sha": "2222222",
                "health_failures": 1,
                "games": {
                    "okww": {"installed": True, "sha": "aaaa111", "remote_sha": "aaaa111", "update_available": False},
                    "okef": {"installed": True, "sha": "bbbb111", "remote_sha": "bbbb222", "update_available": True},
                    "zzz": {"installed": False, "sha": "", "remote_sha": "cccc333", "update_available": False},
                },
                "jobs": {},
                "install_calls": [],
                "update_calls": [],
                "mgr_apply_calls": 0,
            }

            def handler(method: str, path: str, body: Any, params: dict, headers: dict):
                _ = params, headers
                if path == "/api/health":
                    if state["health_failures"] > 0:
                        state["health_failures"] -= 1
                        raise _FakeHTTPError("restarting")
                    return _FakeResponse(200, {"success": True, "data": {"status": "ok", "version": "1.6.0"}})
                if path == "/api/manager/update/check" and method == "POST":
                    if state["mgr_unsupported"]:
                        return _FakeResponse(404, {"success": False, "message": "Not Found"})
                    return _FakeResponse(
                        200,
                        {
                            "success": True,
                            "data": {
                                "current_version": "1.5.0",
                                "current_sha": state["mgr_sha"],
                                "remote_sha": state["mgr_remote_sha"],
                                "update_available": state["mgr_update_available"],
                            },
                        },
                    )
                if path == "/api/manager/update/status" and method == "GET":
                    return _FakeResponse(
                        200,
                        {"success": True, "data": {"current_sha": state["mgr_sha"], "current_version": "1.6.0"}},
                    )
                if path == "/api/manager/update/apply" and method == "POST":
                    state["mgr_apply_calls"] += 1
                    state["mgr_sha"] = state["mgr_remote_sha"]
                    state["mgr_update_available"] = False
                    jid = f"mgr-job-{state['mgr_apply_calls']}"
                    state["jobs"][jid] = {"job_id": jid, "status": "succeeded"}
                    return _FakeResponse(200, {"success": True, "data": {"job_id": jid, "status": "running"}})
                if path == "/api/manager/catalog" and method == "GET":
                    items = []
                    for gid, ginfo in state["games"].items():
                        items.append(
                            {
                                "spec": {"id": gid, "game_name": gid},
                                "installed": ginfo["installed"],
                                "instance": {"game_id": gid, "commit_sha": ginfo["sha"]} if ginfo["installed"] else None,
                            }
                        )
                    return _FakeResponse(200, {"success": True, "data": items})
                if path.startswith("/api/manager/games/"):
                    rest_parts = path[len("/api/manager/games/") :].split("/")
                    gid = rest_parts[0]
                    sub = rest_parts[1] if len(rest_parts) > 1 else ""
                    ginfo = state["games"][gid]
                    if sub == "" and method == "GET":
                        return _FakeResponse(
                            200,
                            {
                                "success": True,
                                "data": {
                                    "spec": {"id": gid},
                                    "installed": ginfo["installed"],
                                    "instance": {"game_id": gid, "commit_sha": ginfo["sha"]} if ginfo["installed"] else None,
                                },
                            },
                        )
                    if sub == "check-update":
                        return _FakeResponse(
                            200,
                            {
                                "success": True,
                                "data": {
                                    "game_id": gid,
                                    "installed": ginfo["installed"],
                                    "checkable": ginfo["installed"],
                                    "current_sha": ginfo["sha"],
                                    "remote_sha": ginfo["remote_sha"],
                                    "update_available": ginfo["update_available"],
                                },
                            },
                        )
                    if sub in ("install", "reinstall") and method == "POST":
                        state["install_calls"].append((gid, sub, dict(body or {})))
                        ginfo["installed"] = True
                        ginfo["sha"] = ginfo["remote_sha"] or "dddd444"
                        ginfo["update_available"] = False
                        jid = f"{sub}-{gid}"
                        state["jobs"][jid] = {"job_id": jid, "status": "succeeded"}
                        return _FakeResponse(200, {"success": True, "data": {"job_id": jid, "status": "pending"}})
                    if sub == "update" and method == "POST":
                        state["update_calls"].append(gid)
                        ginfo["sha"] = ginfo["remote_sha"]
                        ginfo["update_available"] = False
                        jid = f"update-{gid}"
                        state["jobs"][jid] = {"job_id": jid, "status": "succeeded"}
                        return _FakeResponse(200, {"success": True, "data": {"job_id": jid, "status": "pending"}})
                if path.startswith("/api/manager/jobs/") and method == "GET":
                    jid = path[len("/api/manager/jobs/") :]
                    return _FakeResponse(200, {"success": True, "data": state["jobs"][jid]})
                return _FakeResponse(404, {"success": False, "message": f"unexpected {method} {path}"})

            fake_client = client_mod.CloudGameManagerClient("http://127.0.0.1:15080", http_client=_FakeAsyncClient(handler))
            mgr_mod._build_client = lambda: fake_client

            # Fast polling for unit tests
            orig_poll = mgr_mod._poll_cgm_job
            orig_wait = mgr_mod._wait_manager_reconnect

            async def _fast_poll(client, job_id, **kw):
                kw["poll_interval"] = 0.01
                return await orig_poll(client, job_id, **kw)

            async def _fast_wait(client, **kw):
                kw["initial_delay"] = 0.0
                kw["poll_interval"] = 0.01
                return await orig_wait(client, **kw)

            mgr_mod._poll_cgm_job = _fast_poll
            mgr_mod._wait_manager_reconnect = _fast_wait

            # 3. Non-owner rejected for install & update commands
            bot_denied = _FakeBot()
            await mgr_mod.handle_cg_unified_action(bot_denied, _FakeEvent(user_pm=6), "install", "zzz", "cg")
            await mgr_mod.handle_cg_unified_action(bot_denied, _FakeEvent(user_pm=6), "update_all", "", "cg")
            await mgr_mod.handle_game_command(bot_denied, _FakeEvent(user_pm=6), "okww", "update", "")
            self.assertEqual(len(bot_denied.messages), 3)
            for msg in bot_denied.messages:
                self.assertIn("仅 Bot 主人", msg)

            # 4. `cg更新全部`: updates Manager (waits reconnect), skips up-to-date okww, updates okef, skips uninstalled zzz
            bot_all = _FakeBot()
            await mgr_mod.handle_cg_unified_action(bot_all, _FakeEvent(user_pm=1), "update_all", "", "cg")
            final_all = bot_all.messages[-1]
            self.assertIn("全部更新完成（已更新 2 项 / 已最新 1 项 / 失败 0 项）", final_all)
            self.assertIn("CloudGameManager：更新成功并已重启恢复（1111111 → 2222222）", final_all)
            self.assertIn("鸣潮 (OK-WW)：已是最新版本（aaaa111）", final_all)
            self.assertIn("明日方舟：终末地 (OK-EF)：更新成功（bbbb111 → bbbb222）", final_all)
            self.assertNotIn("绝区零", final_all)
            self.assertEqual(state["mgr_apply_calls"], 1)
            self.assertEqual(state["update_calls"], ["okef"])

            # 5. `cg安装 zod main`: installs zzz on branch `main`; second `cg安装 zod` reports already installed
            bot_inst = _FakeBot()
            await mgr_mod.handle_cg_unified_action(bot_inst, _FakeEvent(user_pm=1), "install", "zod main", "cg")
            self.assertIn("安装完成（commit cccc333）", bot_inst.messages[-1])
            self.assertEqual(state["install_calls"][-1], ("zzz", "install", {"branch": "main"}))

            bot_inst2 = _FakeBot()
            await mgr_mod.handle_cg_unified_action(bot_inst2, _FakeEvent(user_pm=1), "install", "zod", "cg")
            self.assertIn("已安装，无需重复安装", bot_inst2.messages[-1])

            # 6. Per-game `zod重装` & `okww更新`
            bot_reinst = _FakeBot()
            await mgr_mod.handle_game_command(bot_reinst, _FakeEvent(user_pm=1), "zzz", "reinstall", "dev")
            self.assertIn("重装完成", bot_reinst.messages[-1])
            self.assertEqual(state["install_calls"][-1], ("zzz", "reinstall", {"branch": "dev"}))

            state["games"]["okww"]["remote_sha"] = "aaaa999"
            state["games"]["okww"]["update_available"] = True
            bot_single_upd = _FakeBot()
            await mgr_mod.handle_game_command(bot_single_upd, _FakeEvent(user_pm=1), "okww", "update", "")
            self.assertIn("更新成功（aaaa111 → aaaa999）", bot_single_upd.messages[-1])

            # 7. `cg更新全部` still updates installed games even when Manager self-update is unsupported (404)
            state["mgr_unsupported"] = True
            state["games"]["okef"]["remote_sha"] = "bbbb333"
            state["games"]["okef"]["update_available"] = True
            bot_fallback = _FakeBot()
            await mgr_mod.handle_cg_unified_action(bot_fallback, _FakeEvent(user_pm=1), "update", "全部", "cg")
            self.assertIn("当前服务端不支持远程自更新", bot_fallback.messages[-1])
            self.assertIn("明日方舟：终末地 (OK-EF)：更新成功（bbbb222 → bbbb333）", bot_fallback.messages[-1])


if __name__ == "__main__":
    unittest.main()
