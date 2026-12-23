from __future__ import annotations

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

from tests.support import DummyLogger, load_modules, stub_module


class _RecordingLogger(DummyLogger):
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []

    def info(self, msg, *args, **kwargs):
        self.infos.append(str(msg))

    def warning(self, msg, *args, **kwargs):
        self.warnings.append(str(msg))


class _FakeSubRow:
    def __init__(self, row: dict[str, Any], *, send_return: Any = 0, send_error: Exception | None = None) -> None:
        self.id = row.get("id")
        self.user_id = row.get("user_id")
        self.bot_id = row.get("bot_id")
        self.group_id = row.get("group_id")
        self.task_name = row.get("task_name")
        self.bot_self_id = row.get("bot_self_id")
        self.user_type = row.get("user_type")
        self.extra_message = row.get("extra_message")
        self.WS_BOT_ID = row.get("WS_BOT_ID")
        self.uid = row.get("uid")
        self.extra_data = row.get("extra_data")
        self.msg_id = row.get("msg_id")
        self._send_return = send_return
        self._send_error = send_error
        self.sent_payloads: list[Any] = []

    async def send(self, payload: Any = None, **_kwargs: Any) -> Any:
        self.sent_payloads.append(payload)
        if self._send_error is not None:
            raise self._send_error
        return self._send_return


class _FakeSubscribeStore:
    """In-memory Subscribe table + gs_subscribe emulator matching gsuid_core semantics."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._next_id = 1
        self.sent_by_id: dict[int, list[Any]] = {}

    def seed(self, **fields: Any) -> dict[str, Any]:
        row = {
            "id": fields.pop("id", self._next_id),
            "user_id": fields.pop("user_id", "10001"),
            "bot_id": fields.pop("bot_id", "onebot"),
            "group_id": fields.pop("group_id", None),
            "task_name": fields.pop("task_name", ""),
            "bot_self_id": fields.pop("bot_self_id", "999000"),
            "user_type": fields.pop("user_type", "direct"),
            "extra_message": fields.pop("extra_message", None),
            "WS_BOT_ID": fields.pop("WS_BOT_ID", "ws_1"),
            "uid": fields.pop("uid", None),
            "extra_data": fields.pop("extra_data", None),
            "msg_id": fields.pop("msg_id", "m0"),
        }
        row.update(fields)
        if isinstance(row["id"], int) and row["id"] >= self._next_id:
            self._next_id = row["id"] + 1
        self.rows.append(row)
        return row

    def _to_obj(self, row: dict[str, Any]) -> _FakeSubRow:
        obj = _FakeSubRow(row)
        rid = row.get("id")

        async def _send(payload: Any = None, **_kw: Any) -> int:
            obj.sent_payloads.append(payload)
            if isinstance(rid, int):
                self.sent_by_id.setdefault(rid, []).append(payload)
            return 0

        obj.send = _send  # type: ignore[method-assign]
        return obj

    def build_models(self):
        store = self

        class FakeSubscribe:
            @classmethod
            async def select_rows(cls, distinct: bool = False, **kwargs: Any):
                _ = distinct
                matched = [
                    store._to_obj(r)
                    for r in store.rows
                    if all(r.get(k) == v for k, v in kwargs.items())
                ]
                return matched

            @classmethod
            async def get_all_data(cls):
                return [store._to_obj(r) for r in store.rows]

            @classmethod
            async def update_data_by_data(cls, select_data: dict[str, Any], update_data: dict[str, Any]) -> int:
                updated = False
                for r in store.rows:
                    if all(r.get(k) == v for k, v in select_data.items()):
                        r.update(update_data)
                        updated = True
                return 0 if updated else -1

            @classmethod
            async def delete_row(cls, **kwargs: Any) -> int:
                before = len(store.rows)
                store.rows[:] = [
                    r for r in store.rows if not all(r.get(k) == v for k, v in kwargs.items())
                ]
                return 1 if len(store.rows) < before else 0

        class FakeGsSubscribe:
            async def get_subscribe(
                self,
                task_name: str,
                *,
                user_id: str | None = None,
                bot_id: str | None = None,
                user_type: str | None = None,
                uid: str | None = None,
                WS_BOT_ID: str | None = None,
            ):
                params: dict[str, Any] = {"task_name": task_name}
                if user_id and bot_id and user_type:
                    params["user_id"] = user_id
                    params["bot_id"] = bot_id
                    params["user_type"] = user_type
                if uid:
                    params["uid"] = uid
                if WS_BOT_ID:
                    params["WS_BOT_ID"] = WS_BOT_ID
                return await FakeSubscribe.select_rows(**params)

            async def add_subscribe(
                self,
                subscribe_type: str,
                task_name: str,
                event: Any,
                *,
                extra_message: str | None = None,
                uid: str | None = None,
                extra_data: str | None = None,
            ):
                _ = subscribe_type
                store.seed(
                    user_id=event.user_id,
                    bot_id=event.bot_id,
                    group_id=event.group_id,
                    task_name=task_name,
                    bot_self_id=event.bot_self_id,
                    user_type=event.user_type,
                    extra_message=extra_message,
                    WS_BOT_ID=getattr(event, "WS_BOT_ID", None),
                    uid=uid,
                    extra_data=extra_data,
                    msg_id=getattr(event, "msg_id", None),
                )

            async def delete_subscribe(
                self,
                subscribe_type: str,
                task_name: str,
                event: Any,
                uid: str | None = None,
                WS_BOT_ID: str | None = None,
            ):
                params: dict[str, Any] = {"task_name": task_name}
                if uid:
                    params["uid"] = uid
                if WS_BOT_ID:
                    params["WS_BOT_ID"] = WS_BOT_ID
                if subscribe_type == "session" and event.user_type == "group":
                    params["group_id"] = event.group_id
                else:
                    params["user_id"] = event.user_id
                await FakeSubscribe.delete_row(**params)

        return FakeSubscribe, FakeGsSubscribe()


def _make_event(
    *,
    user_id: str = "10001",
    user_type: str = "group",
    group_id: str | None = "88888",
    bot_id: str = "onebot",
    bot_self_id: str = "999000",
    ws_bot_id: str | None = "ws_live",
    msg_id: str | None = "msg_1",
    user_pm: int = 6,
) -> SimpleNamespace:
    return SimpleNamespace(
        user_id=user_id,
        user_type=user_type,
        group_id=group_id,
        bot_id=bot_id,
        bot_self_id=bot_self_id,
        WS_BOT_ID=ws_bot_id,
        msg_id=msg_id,
        user_pm=user_pm,
    )


class _FakeBot:
    def __init__(self) -> None:
        self.messages: list[Any] = []

    async def send(self, payload: Any) -> None:
        self.messages.append(payload)


class _FakeActiveWSBot:
    def __init__(self, bot_id: str = "onebot") -> None:
        self.bot_id = bot_id
        self.calls: list[tuple[Any, ...]] = []

    async def target_send(
        self,
        message: Any,
        target_type: str,
        target_id: str | None,
        bot_id: str,
        bot_self_id: str,
    ) -> list[str]:
        self.calls.append((message, target_type, target_id, bot_id, bot_self_id))
        return ["fallback_ok"]


def _httpx_stub():
    class _DummyAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def aclose(self):
            return None

    return stub_module(
        "httpx",
        AsyncClient=_DummyAsyncClient,
        HTTPError=Exception,
        TimeoutException=TimeoutError,
        ConnectError=ConnectionError,
    )


def _load_cgm_manager_module(
    res_root: Path,
    fake_subscribe: Any,
    fake_gs_subscribe: Any,
    rec_logger: _RecordingLogger,
):
    class _FakeDepends:
        def __init__(self, dep):
            self.dependency = dep

    class _FakePluginAPI:
        def __init__(self, plugin=None, *, prefix=None, auth=True, tag=None):
            _ = (plugin, prefix, auth, tag)

        def _reg(self, _path):
            def deco(fn):
                return fn

            return deco

        get = post = put = delete = _reg

    class _DummyField:
        def __init__(self, title, desc, data=None, **kw):
            self.title = title
            self.desc = desc
            self.data = data
            self.kw = kw

    class _DummyStringConfig:
        def __init__(self, _name, _path, default):
            self._default = {
                k: _DummyField(v.title, v.desc, v.data, **v.kw) for k, v in default.items()
            }

        def get_config(self, key: str):
            return self._default[key]

        def set_config(self, key: str, value):
            self._default[key].data = value
            return True

    class _FakeSV:
        def __init__(self, name: str, **kwargs):
            self.name = name
            self.kwargs = kwargs

        def on_regex(self, _pattern: str, **_kw):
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
        "gsuid_core.logger": stub_module("gsuid_core.logger", logger=rec_logger),
        "gsuid_core.models": stub_module("gsuid_core.models", Event=object),
        "gsuid_core.subscribe": stub_module(
            "gsuid_core.subscribe",
            Subscribe=fake_subscribe,
            gs_subscribe=fake_gs_subscribe,
        ),
        "gsuid_core.sv": stub_module("gsuid_core.sv", SV=_FakeSV),
        "gsuid_core.webconsole.app_app": stub_module("gsuid_core.webconsole.app_app", app=None),
        "gsuid_core.webconsole.web_api": stub_module(
            "gsuid_core.webconsole.web_api", require_admin=lambda: {"role": "admin"}
        ),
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
    return loaded


class AutoDailySubscribeNotifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_dm_reenable_preserves_group_and_refreshes_fields_without_wiping_ws_bot_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _FakeSubscribeStore()
            fake_sub, fake_gs = store.build_models()
            rec_logger = _RecordingLogger()
            loaded = _load_cgm_manager_module(Path(tmp), fake_sub, fake_gs, rec_logger)
            mgr = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]

            mgr._BINDING_STORE.bind_account("okww", "10001", "账号1", "okww_10001_账号1", session_valid=True)

            # 1. Enable auto-daily in Group 88888
            bot_group = _FakeBot()
            ev_group = _make_event(
                user_id="10001",
                user_type="group",
                group_id="88888",
                ws_bot_id="ws_old",
                bot_self_id="bot_self_1",
                msg_id="msg_g1",
            )
            await mgr.handle_game_command(bot_group, ev_group, "okww", "auto_daily_on", "账号1")
            self.assertEqual(len(store.rows), 1)
            self.assertEqual(store.rows[0]["user_type"], "group")
            self.assertEqual(store.rows[0]["group_id"], "88888")
            self.assertIn("推送位置：当前群聊", bot_group.messages[0])

            # 2. Re-enable in DM with refreshed WS_BOT_ID and msg_id -> must preserve group_id & user_type!
            bot_dm = _FakeBot()
            ev_dm = _make_event(
                user_id="10001",
                user_type="direct",
                group_id=None,
                ws_bot_id="ws_new",
                bot_self_id="bot_self_2",
                msg_id="msg_d2",
            )
            await mgr.handle_game_command(bot_dm, ev_dm, "okww", "auto_daily_on", "账号1")
            self.assertEqual(len(store.rows), 1)
            self.assertEqual(store.rows[0]["user_type"], "group")
            self.assertEqual(store.rows[0]["group_id"], "88888")
            self.assertEqual(store.rows[0]["WS_BOT_ID"], "ws_new")
            self.assertEqual(store.rows[0]["bot_self_id"], "bot_self_2")
            self.assertEqual(store.rows[0]["msg_id"], "msg_d2")
            self.assertEqual(store.rows[0]["extra_message"], "okww:账号1")
            self.assertIn("推送位置：沿用原群聊", bot_dm.messages[0])

            # 3. Re-enable again in DM with empty/None WS_BOT_ID & bot_self_id -> must NOT wipe them!
            bot_dm_empty = _FakeBot()
            ev_dm_empty = _make_event(
                user_id="10001",
                user_type="direct",
                group_id="",
                ws_bot_id=None,
                bot_self_id="",
                msg_id="",
            )
            await mgr.handle_game_command(bot_dm_empty, ev_dm_empty, "okww", "auto_daily_on", "账号1")
            self.assertEqual(store.rows[0]["user_type"], "group")
            self.assertEqual(store.rows[0]["group_id"], "88888")
            self.assertEqual(store.rows[0]["WS_BOT_ID"], "ws_new")
            self.assertEqual(store.rows[0]["bot_self_id"], "bot_self_2")
            self.assertEqual(store.rows[0]["msg_id"], "msg_d2")
            self.assertIn("推送位置：沿用原群聊", bot_dm_empty.messages[0])

            # 4. First-time enable in DM for another account -> direct push target
            mgr._BINDING_STORE.bind_account("okef", "20002", "终末地1", "okef_20002_终末地1", session_valid=True)
            bot_dm_new = _FakeBot()
            ev_dm_new = _make_event(user_id="20002", user_type="direct", group_id=None, ws_bot_id="ws_new")
            await mgr.handle_game_command(bot_dm_new, ev_dm_new, "okef", "auto_daily_on", "终末地1")
            self.assertIn("推送位置：私聊", bot_dm_new.messages[0])

    async def test_group_reenable_moves_group_and_deduplicates_stale_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _FakeSubscribeStore()
            fake_sub, fake_gs = store.build_models()
            rec_logger = _RecordingLogger()
            loaded = _load_cgm_manager_module(Path(tmp), fake_sub, fake_gs, rec_logger)
            mgr = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]

            mgr._BINDING_STORE.bind_account("okww", "10001", "账号1", "okww_10001_账号1", session_valid=True)
            sub_name = mgr._auto_daily_sub_name("okww", "okww_10001_账号1")

            # Seed two duplicate rows with different WS_BOT_IDs
            store.seed(
                id=1,
                user_id="10001",
                task_name=sub_name,
                uid="okww_10001_账号1",
                user_type="group",
                group_id="11111",
                WS_BOT_ID="ws_dead",
                bot_self_id="bot1",
            )
            store.seed(
                id=2,
                user_id="10001",
                task_name=sub_name,
                uid="okww_10001_账号1",
                user_type="group",
                group_id="11111",
                WS_BOT_ID="ws_live",
                bot_self_id="bot1",
            )

            bot_g2 = _FakeBot()
            ev_g2 = _make_event(
                user_id="10001",
                user_type="group",
                group_id="22222",
                ws_bot_id="ws_live",
                bot_self_id="bot1",
                msg_id="msg_g2",
            )
            gss_stub = stub_module("gsuid_core.gss", gss=SimpleNamespace(active_bot={"ws_live": _FakeActiveWSBot()}))
            with patch.dict(sys.modules, {"gsuid_core.gss": gss_stub}):
                await mgr.handle_game_command(bot_g2, ev_g2, "okww", "auto_daily_on", "账号1")

            self.assertEqual(len(store.rows), 1)
            self.assertEqual(store.rows[0]["id"], 2)
            self.assertEqual(store.rows[0]["group_id"], "22222")
            self.assertEqual(store.rows[0]["user_type"], "group")
            self.assertEqual(store.rows[0]["WS_BOT_ID"], "ws_live")
            self.assertEqual(store.rows[0]["msg_id"], "msg_g2")
            self.assertIn("推送位置：当前群聊", bot_g2.messages[0])

            # Re-enable in same group with empty WS_BOT_ID -> preserves ws_live
            ev_g2_empty_ws = _make_event(
                user_id="10001",
                user_type="group",
                group_id="22222",
                ws_bot_id="",
                bot_self_id="",
                msg_id="msg_g3",
            )
            await mgr.handle_game_command(_FakeBot(), ev_g2_empty_ws, "okww", "auto_daily_on", "账号1")
            self.assertEqual(len(store.rows), 1)
            self.assertEqual(store.rows[0]["WS_BOT_ID"], "ws_live")
            self.assertEqual(store.rows[0]["bot_self_id"], "bot1")
            self.assertEqual(store.rows[0]["msg_id"], "msg_g3")

    async def test_relogin_tag_rotation_migrates_subscription_and_legacy_fallback_resolves(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _FakeSubscribeStore()
            fake_sub, fake_gs = store.build_models()
            rec_logger = _RecordingLogger()
            loaded = _load_cgm_manager_module(Path(tmp), fake_sub, fake_gs, rec_logger)
            mgr = loaded["CloudGameUID/cloudgameuid_manager/__init__.py"]
            session_mod = loaded["CloudGameUID/cloudgameuid_manager/session.py"]

            # Bind initial account & enable auto-daily in Group 88888
            acc1 = mgr._BINDING_STORE.bind_account("okww", "10001", "账号1", "okww_10001_账号1", session_valid=True)
            mgr._BINDING_STORE.set_auto_daily("okww", "10001", "账号1", enabled=True)
            await mgr._register_auto_daily_subscribe(
                _make_event(user_id="10001", user_type="group", group_id="88888", ws_bot_id="ws_live"),
                "okww",
                acc1,
            )

            # Rotate tag via relogin allocation (okww_10001_账号1 -> okww_10001_账号1_1)
            alias, rotated_tag = mgr._BINDING_STORE.allocate_alias_and_tag(
                "okww", "10001", "账号1", force_new_tag=True
            )
            self.assertEqual(alias, "账号1")
            self.assertNotEqual(rotated_tag, acc1.account_tag)

            class _FakeClient:
                async def complete_login_session(self, *_a, **_kw):
                    return {"ok": True}

            sent_login: list[Any] = []

            async def _fake_send(payload: Any):
                sent_login.append(payload)

            login_sess = mgr.CGM_LOGIN_STORE.create(
                game_id="okww",
                game_label="鸣潮 OK-WW",
                user_id="10001",
                alias=alias,
                account_tag=rotated_tag,
                cgm_task_id="task-relogin-1",
                client=_FakeClient(),
                login_modes=["phone_sms"],
                ttl_seconds=300,
                source_is_group=False,
                require_chat_confirm=False,
                initial_logged_in=False,
            )
            tracked = session_mod.TrackedCGMTask(
                cgm_task_id="task-relogin-1",
                game_id="okww",
                game_label="鸣潮 OK-WW",
                kind="login_session",
                user_id="10001",
                alias=alias,
                account_tag=rotated_tag,
                send=_fake_send,
                cmd_prefix="okww",
                login_token=login_sess.token,
            )

            await mgr._SESSION_MANAGER._finalize_login_success(_FakeClient(), tracked, login_sess)

            # Subscription must have been migrated to rotated_tag while keeping group_id & user_type!
            self.assertEqual(len(store.rows), 1)
            self.assertEqual(store.rows[0]["uid"], rotated_tag)
            self.assertEqual(store.rows[0]["task_name"], mgr._auto_daily_sub_name("okww", rotated_tag))
            self.assertEqual(store.rows[0]["group_id"], "88888")
            self.assertEqual(store.rows[0]["user_type"], "group")

            # Also verify confirm_group_login rotates tag and migrates subscription
            alias_c, rotated_tag_2 = mgr._BINDING_STORE.allocate_alias_and_tag(
                "okww", "10001", "账号1", force_new_tag=True
            )
            self.assertNotEqual(rotated_tag_2, rotated_tag)
            confirm_sess = mgr.CGM_LOGIN_STORE.create(
                game_id="okww",
                game_label="鸣潮 OK-WW",
                user_id="10001",
                alias=alias_c,
                account_tag=rotated_tag_2,
                cgm_task_id="task-relogin-2",
                client=_FakeClient(),
                login_modes=["phone_sms"],
                ttl_seconds=300,
                source_is_group=True,
                require_chat_confirm=True,
                initial_logged_in=False,
            )
            confirm_code = mgr.CGM_LOGIN_STORE.mark_pending_chat_confirm(confirm_sess.token)
            assert confirm_code is not None
            confirm_reply = await mgr._SESSION_MANAGER.confirm_group_login("10001", confirm_code)
            self.assertIn("群聊二次确认通过", confirm_reply)
            self.assertEqual(len(store.rows), 1)
            self.assertEqual(store.rows[0]["uid"], rotated_tag_2)
            self.assertEqual(store.rows[0]["task_name"], mgr._auto_daily_sub_name("okww", rotated_tag_2))
            self.assertEqual(store.rows[0]["group_id"], "88888")

            # Resolving auto-daily sender for the rotated account succeeds immediately
            bound_after = mgr._BINDING_STORE.resolve_account("okww", "10001", "账号1")
            assert bound_after is not None
            self.assertEqual(bound_after.account_tag, rotated_tag_2)
            sender = await mgr._resolve_auto_daily_sender("okww", "10001", bound_after)
            self.assertIsNotNone(sender)
            assert sender is not None
            self.assertTrue(sender.is_group)
            self.assertEqual(sender.group_id, "88888")

            # Legacy already-rotated account (e.g. okef_10001_账号1_6) where DB still only has okef_10001_账号1
            legacy_old_sub = mgr._auto_daily_sub_name("okef", "okef_10001_账号1")
            store.seed(
                id=10,
                user_id="10001",
                task_name=legacy_old_sub,
                uid="okef_10001_账号1",
                user_type="group",
                group_id="77777",
                WS_BOT_ID="ws_live",
                extra_message="okef:账号1",
            )
            legacy_acc = mgr._BINDING_STORE.bind_account(
                "okef", "10001", "账号1", "okef_10001_账号1_6", session_valid=True
            )
            gss_stub = stub_module("gsuid_core.gss", gss=SimpleNamespace(active_bot={"ws_live": _FakeActiveWSBot()}))
            with patch.dict(sys.modules, {"gsuid_core.gss": gss_stub}):
                fallback_sender = await mgr._resolve_auto_daily_sender("okef", "10001", legacy_acc)
            self.assertIsNotNone(fallback_sender)
            assert fallback_sender is not None
            self.assertTrue(fallback_sender.is_group)
            self.assertEqual(fallback_sender.group_id, "77777")

            # Missing subscription logs a clear warning instead of failing silently
            missing_acc = mgr._BINDING_STORE.bind_account(
                "bgi", "30003", "无订阅", "bgi_30003_无订阅", session_valid=True
            )
            rec_logger.warnings.clear()
            none_sender = await mgr._resolve_auto_daily_sender("bgi", "30003", missing_acc)
            self.assertIsNone(none_sender)
            self.assertTrue(any("未找到自动每日推送订阅记录" in w for w in rec_logger.warnings))

    async def test_resolve_auto_daily_sender_prefers_active_ws_group_and_newest_id(self):
        rec_logger = _RecordingLogger()
        loaded = load_modules(
            ["CloudGameUID/utils/sender.py"],
            stubs={"gsuid_core.logger": stub_module("gsuid_core.logger", logger=rec_logger)},
        )
        sender_mod = loaded["CloudGameUID/utils/sender.py"]

        store = _FakeSubscribeStore()
        fake_sub, fake_gs = store.build_models()
        sub_name = "[云游戏CGM自动每日][okww]okww_10001_账号1"
        # Oldest row (subs[0]) has a dead WS_BOT_ID
        store.seed(
            id=1,
            user_id="10001",
            task_name=sub_name,
            uid="okww_10001_账号1",
            user_type="group",
            group_id="10000",
            WS_BOT_ID="ws_dead",
        )
        # Active direct row
        store.seed(
            id=2,
            user_id="10001",
            task_name=sub_name,
            uid="okww_10001_账号1",
            user_type="direct",
            group_id=None,
            WS_BOT_ID="ws_live",
        )
        # Active older group row
        store.seed(
            id=3,
            user_id="10001",
            task_name=sub_name,
            uid="okww_10001_账号1",
            user_type="group",
            group_id="30000",
            WS_BOT_ID="ws_live",
        )
        # Active newest group row
        store.seed(
            id=9,
            user_id="10001",
            task_name=sub_name,
            uid="okww_10001_账号1",
            user_type="group",
            group_id="90000",
            WS_BOT_ID="ws_live",
        )

        gss_stub = stub_module("gsuid_core.gss", gss=SimpleNamespace(active_bot={"ws_live": _FakeActiveWSBot()}))
        with patch.dict(sys.modules, {"gsuid_core.gss": gss_stub}):
            resolved = await sender_mod.resolve_auto_daily_subscribe_sender(
                sub_name=sub_name,
                uid="okww_10001_账号1",
                user_id="10001",
                game_task_prefix="[云游戏CGM自动每日][okww]",
                gs_subscribe=fake_gs,
                subscribe_model=fake_sub,
                logger_tag="CloudGameManager/okww",
            )
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertTrue(resolved.is_group)
        self.assertEqual(resolved.group_id, "90000")

    async def test_make_subscribe_sender_falls_back_to_active_bot_on_minus_one_and_exception(self):
        rec_logger = _RecordingLogger()
        loaded = load_modules(
            ["CloudGameUID/utils/sender.py"],
            stubs={"gsuid_core.logger": stub_module("gsuid_core.logger", logger=rec_logger)},
        )
        sender_mod = loaded["CloudGameUID/utils/sender.py"]

        # Case 1: sub.send returns -1 -> logs warning & falls back to active_bot.target_send
        sub_minus_one = _FakeSubRow(
            {
                "id": 1,
                "user_id": "10001",
                "bot_id": "onebot",
                "bot_self_id": "999000",
                "WS_BOT_ID": "ws_dead",
                "user_type": "group",
                "group_id": "88888",
            },
            send_return=-1,
        )
        active_bot = _FakeActiveWSBot(bot_id="onebot")
        gss_stub = stub_module("gsuid_core.gss", gss=SimpleNamespace(active_bot={"ws_reconnected": active_bot}))
        sender = sender_mod.make_subscribe_sender(sub_minus_one, logger_tag="CloudGameManager/okww")
        with patch.dict(sys.modules, {"gsuid_core.gss": gss_stub}):
            res = await sender("▶️ 任务开始")

        self.assertEqual(res, ["fallback_ok"])
        self.assertEqual(len(sub_minus_one.sent_payloads), 1)
        self.assertEqual(
            active_bot.calls,
            [("▶️ 任务开始", "group", "88888", "onebot", "999000")],
        )
        self.assertTrue(any("返回 -1" in w for w in rec_logger.warnings))

        # Case 2: sub.send raises exception -> logs warning & falls back to active_bot.target_send
        sub_raises = _FakeSubRow(
            {
                "id": 2,
                "user_id": "20002",
                "bot_id": "onebot",
                "bot_self_id": "999000",
                "WS_BOT_ID": "ws_live",
                "user_type": "direct",
                "group_id": None,
            },
            send_error=RuntimeError("ws closed"),
        )
        active_bot_2 = _FakeActiveWSBot(bot_id="onebot")
        gss_stub_2 = stub_module("gsuid_core.gss", gss=SimpleNamespace(active_bot={"ws_live": active_bot_2}))
        sender_2 = sender_mod.make_subscribe_sender(sub_raises, logger_tag="CloudGameManager/okef")
        self.assertFalse(sender_2.is_group)
        with patch.dict(sys.modules, {"gsuid_core.gss": gss_stub_2}):
            res_2 = await sender_2("✅ 任务完成")

        self.assertEqual(res_2, ["fallback_ok"])
        self.assertEqual(
            active_bot_2.calls,
            [("✅ 任务完成", "direct", "20002", "onebot", "999000")],
        )

        # Case 3: sub.send returns 0 -> no fallback triggered
        sub_ok = _FakeSubRow(
            {
                "id": 3,
                "user_id": "10001",
                "bot_id": "onebot",
                "bot_self_id": "999000",
                "WS_BOT_ID": "ws_live",
                "user_type": "group",
                "group_id": "88888",
            },
            send_return=0,
        )
        active_bot_3 = _FakeActiveWSBot(bot_id="onebot")
        gss_stub_3 = stub_module("gsuid_core.gss", gss=SimpleNamespace(active_bot={"ws_live": active_bot_3}))
        sender_3 = sender_mod.make_subscribe_sender(sub_ok)
        with patch.dict(sys.modules, {"gsuid_core.gss": gss_stub_3}):
            res_3 = await sender_3("ok")
        self.assertEqual(res_3, 0)
        self.assertEqual(active_bot_3.calls, [])

    async def test_okww_session_tag_rotation_and_sra_dm_preserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _FakeSubscribeStore()
            fake_sub, fake_gs = store.build_models()
            rec_logger = _RecordingLogger()
            loaded = load_modules(
                [
                    "CloudGameUID/utils/sender.py",
                    "CloudGameUID/cloudgameuid_core/coordinator.py",
                    "CloudGameUID/cloudgameuid_okww/bindings.py",
                    "CloudGameUID/cloudgameuid_okww/client.py",
                    "CloudGameUID/cloudgameuid_okww/login_web.py",
                    "CloudGameUID/cloudgameuid_okww/session.py",
                ],
                stubs={
                    "httpx": _httpx_stub(),
                    "gsuid_core.logger": stub_module("gsuid_core.logger", logger=rec_logger),
                },
            )
            sender_mod = loaded["CloudGameUID/utils/sender.py"]
            bindings_mod = loaded["CloudGameUID/cloudgameuid_okww/bindings.py"]
            session_mod = loaded["CloudGameUID/cloudgameuid_okww/session.py"]

            okww_bindings = bindings_mod.OKWWBindingStore(Path(tmp) / "okww_bindings.json")
            acc = okww_bindings.bind_account("50001", "大号", "okww_50001_大号", session_valid=True)
            okww_bindings.set_auto_daily("50001", "大号", enabled=True)

            old_sub = f"[云游戏OKWW自动每日]{acc.account_tag}"
            await sender_mod.upsert_auto_daily_subscribe(
                _make_event(user_id="50001", user_type="group", group_id="66666", ws_bot_id="ws_1"),
                sub_name=old_sub,
                uid=acc.account_tag,
                extra_message=acc.alias,
                gs_subscribe=fake_gs,
                subscribe_model=fake_sub,
                logger_tag="OK-WW",
            )

            async def _on_rot(_uid: str, old_tag: str, bound_acc: Any) -> bool:
                return await sender_mod.migrate_auto_daily_subscribe(
                    old_sub_name=f"[云游戏OKWW自动每日]{old_tag}",
                    old_uid=old_tag,
                    new_sub_name=f"[云游戏OKWW自动每日]{bound_acc.account_tag}",
                    new_uid=bound_acc.account_tag,
                    extra_message=bound_acc.alias,
                    gs_subscribe=fake_gs,
                    subscribe_model=fake_sub,
                    logger_tag="OK-WW",
                )

            okww_mgr = session_mod.OKWWSessionManager(
                okww_bindings,
                on_account_tag_rotated=_on_rot,
            )

            class _FakeOKWWClient:
                async def stop_backend(self):
                    return None

            alias, new_tag = okww_bindings.allocate_alias_and_tag("50001", "大号", force_new_tag=True)
            self.assertNotEqual(new_tag, acc.account_tag)

            sent: list[Any] = []

            async def _send(payload: Any):
                sent.append(payload)

            sess = session_mod.OKWWActiveSession(
                session_type="web_login",
                user_id="50001",
                alias=alias,
                account_tag=new_tag,
                send=_send,
                cmd_prefix="okww",
            )
            await okww_mgr._finish_web_login_success(sess, _FakeOKWWClient())

            self.assertEqual(len(store.rows), 1)
            self.assertEqual(store.rows[0]["uid"], new_tag)
            self.assertEqual(store.rows[0]["task_name"], f"[云游戏OKWW自动每日]{new_tag}")
            self.assertEqual(store.rows[0]["group_id"], "66666")
            self.assertEqual(store.rows[0]["user_type"], "group")

            # Verify SRA-style upsert also preserves group on DM re-enable
            sra_target_1 = await sender_mod.upsert_auto_daily_subscribe(
                _make_event(user_id="60001", user_type="group", group_id="55555", ws_bot_id="ws_1"),
                sub_name="[云游戏SRA自动每日]sra_60001_主号",
                uid="sra_60001_主号",
                extra_message="主号",
                gs_subscribe=fake_gs,
                subscribe_model=fake_sub,
                logger_tag="SRA",
            )
            self.assertEqual(sra_target_1, "当前群聊")
            sra_target_2 = await sender_mod.upsert_auto_daily_subscribe(
                _make_event(user_id="60001", user_type="direct", group_id=None, ws_bot_id="ws_2"),
                sub_name="[云游戏SRA自动每日]sra_60001_主号",
                uid="sra_60001_主号",
                extra_message="主号",
                gs_subscribe=fake_gs,
                subscribe_model=fake_sub,
                logger_tag="SRA",
            )
            self.assertEqual(sra_target_2, "沿用原群聊")
            sra_rows = await fake_gs.get_subscribe("[云游戏SRA自动每日]sra_60001_主号", uid="sra_60001_主号")
            self.assertEqual(len(sra_rows), 1)
            self.assertEqual(sra_rows[0].user_type, "group")
            self.assertEqual(sra_rows[0].group_id, "55555")
            self.assertEqual(sra_rows[0].WS_BOT_ID, "ws_2")


if __name__ == "__main__":
    unittest.main()
