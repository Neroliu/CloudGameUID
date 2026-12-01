import unittest

from tests.support import load_modules, stub_module


class _FakeWebClient:
    def __init__(self, cloud_cls, login_cls):
        self.cloud_cls = cloud_cls
        self.login_cls = login_cls
        self.state = "need_login"
        self.logged_in = False
        self.captcha_active = False
        self.op_calls = []
        self.step_calls = []
        self.captcha_actions = []

    async def get_login_status(self):
        return self.login_cls(
            ok=True,
            connected=True,
            logged_in=self.logged_in,
            stage="logged_in" if self.logged_in else ("captcha_required" if self.captcha_active else "login_dialog_open"),
            state=self.state,
            captcha_required=self.captcha_active,
            captcha={"active": self.captcha_active, "box": {"x": 10, "y": 20, "width": 300, "height": 200}, "hint": "拖动滑块"},
            login_dialog_visible=not self.logged_in,
        )

    async def get_cloud_status(self, *, inspect=True):
        return self.cloud_cls(state=self.state, connected=True, logged_in=self.logged_in)

    async def get_screenshot(self, *, fmt="jpeg", quality=70, width=1280):
        return b"\xff\xd8FAKEJPEG"

    async def login_open(self, *, force=False):
        self.step_calls.append(("login_open", {"force": force}))
        return True, "已拉起登录窗口", {"logged_in": self.logged_in, "stage": "login_dialog_open", "login_dialog_visible": True}

    async def login_input_phone(self, phone, *, agree=True):
        self.step_calls.append(("login_phone", {"phone": phone, "agree": agree}))
        return True, "已填入手机号", {"logged_in": False, "stage": "phone_filled"}

    async def login_send_code(self):
        self.step_calls.append(("login_code_send", {}))
        self.captcha_active = True
        return True, "已触发人机验证", {"logged_in": False, "stage": "captcha_required", "captcha_required": True}

    async def login_input_code(self, code):
        self.step_calls.append(("login_code", {"code": code}))
        return True, "已填入验证码", {"logged_in": False, "stage": "code_filled"}

    async def login_submit(self, *, account_tag=None):
        self.state = "logged_in_lobby"
        self.logged_in = True
        return True, "登录成功", {"logged_in": True, "stage": "logged_in", "state": "logged_in_lobby"}

    async def login_get_captcha_image(self):
        return b"\x89PNGCAP" if self.captcha_active else None

    async def login_interact_captcha(self, action, params=None, *, wait_after=1.5):
        self.captcha_actions.append((action, params))
        self.captcha_active = False
        return True, "人机验证已通过", {"logged_in": False, "stage": "captcha_passed_code_sent", "captcha_required": False, "sms_countdown": 60}

    async def sms_send_code(self, phone):
        self.captcha_active = True
        return True, "已触发人机验证", {"logged_in": False, "stage": "captcha_required", "captcha_required": True}

    async def sms_verify_code(self, code, *, account_tag=None):
        if code == "000000":
            # Simulate failed / unconfirmed login even if landing page says logged_in_lobby
            return False, "验证码错误", {"logged_in": False, "stage": "login_failed", "state": "logged_in_lobby", "error_message": "验证码错误"}
        self.state = "logged_in_lobby"
        self.logged_in = True
        return True, "登录成功", {"logged_in": True, "stage": "logged_in", "state": "logged_in_lobby"}

    async def operator_call(self, method, params=None):
        self.op_calls.append((method, params))
        return True, "ok", {"ok": True}


class OKWWLoginWebTests(unittest.IsolatedAsyncioTestCase):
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
                "CloudGameUID/cloudgameuid_okww/client.py",
                "CloudGameUID/cloudgameuid_okww/login_web.py",
            ],
            {"httpx": httpx_stub},
        )
        self.client_mod = loaded["CloudGameUID/cloudgameuid_okww/client.py"]
        self.web_mod = loaded["CloudGameUID/cloudgameuid_okww/login_web.py"]

    async def test_build_merged_forward_login_link_and_private_onebot_fallback(self):
        node_payload = await self.web_mod.build_login_link_payload(
            user_id="10001",
            alias="大号",
            login_url="https://bot.example.com/okww/i/abc123",
            ttl_seconds=300,
            forward=True,
            is_group=True,
            bot_id="onebot",
        )
        self.assertEqual(node_payload["type"], "node")
        joined = "\n".join(node_payload["data"])
        self.assertIn("https://bot.example.com/okww/i/abc123", joined)
        self.assertIn("大号", joined)

        # Private OneBot falls back to direct text
        direct_payload = await self.web_mod.build_login_link_payload(
            user_id="10001",
            alias="大号",
            login_url="https://bot.example.com/okww/i/abc123",
            ttl_seconds=300,
            forward=True,
            tencent_word=True,
            is_group=False,
            bot_id="onebot",
        )
        self.assertIsInstance(direct_payload, str)
        self.assertIn("docs.qq.com/scenario/link.html", direct_payload)

    async def test_web_controller_whitelist_sms_and_expiry(self):
        store = self.web_mod.OKWWLoginSessionStore()
        ctrl = self.web_mod.OKWWLoginWebController(store)
        fake_client = _FakeWebClient(self.client_mod.OKWWCloudStatus, self.client_mod.OKWWLoginStatus)

        sess = store.create(
            user_id="10001",
            alias="大号",
            account_tag="okww_10001_大号",
            client=fake_client,
            ttl_seconds=300,
        )

        # Valid page renders alias, user_id, token, and XutheringWavesUID-style stepwise form
        code, html_doc = ctrl.get_page(sess.token)
        self.assertEqual(code, 200)
        self.assertIn("大号", html_doc)
        self.assertIn("10001", html_doc)
        self.assertIn(sess.token, html_doc)
        self.assertIn("/login/phone", html_doc)
        self.assertIn("/login/code/send", html_doc)
        self.assertIn("/login/submit", html_doc)

        # Stepwise login flow works end-to-end
        open_code, open_body = await ctrl.login_open(sess.token, force=True)
        self.assertEqual(open_code, 200)
        self.assertEqual(open_body["stage"], "login_dialog_open")
        phone_code, phone_body = await ctrl.login_phone(sess.token, "13800138000", agree=True)
        self.assertEqual(phone_code, 200)
        self.assertEqual(phone_body["stage"], "phone_filled")
        send_code, send_body = await ctrl.login_code_send(sess.token)
        self.assertEqual(send_code, 200)
        self.assertTrue(send_body["captcha_required"])

        # Disallowed operator method is rejected with 403
        op_code, _ = await ctrl.operator(sess.token, "goto", {"url": "http://evil"})
        self.assertEqual(op_code, 403)

        # Allowed pointer/drag method passes through
        op_code_ok, _ = await ctrl.operator(sess.token, "drag", {"x1": 10, "y1": 10, "x2": 200, "y2": 10})
        self.assertEqual(op_code_ok, 200)
        self.assertEqual(fake_client.op_calls[0][0], "drag")

        # SMS send reports captcha_required and captcha image becomes available
        sms_code, sms_body = await ctrl.sms_send(sess.token, "13800138000")
        self.assertEqual(sms_code, 200)
        self.assertTrue(sms_body["captcha_required"])
        cap_img_code, cap_img_bytes, cap_media = await ctrl.login_get_captcha_image(sess.token)
        self.assertEqual((cap_img_code, cap_img_bytes, cap_media), (200, b"\x89PNGCAP", "image/png"))

        # Human captcha interaction forwards cleanly
        cap_act_code, cap_act_body = await ctrl.login_interact_captcha(
            sess.token, "drag", {"x1": 5, "y1": 5, "x2": 120, "y2": 5}
        )
        self.assertEqual(cap_act_code, 200)
        self.assertEqual(cap_act_body["sms_countdown"], 60)

        # Wrong code MUST NOT false-positive done=True even if state text says logged_in_lobby
        bad_code, bad_body = await ctrl.sms_verify(sess.token, "000000")
        self.assertEqual(bad_code, 400)
        self.assertFalse(bad_body["done"])
        self.assertFalse(bad_body["logged_in"])
        self.assertFalse(sess.done)

        # Valid SMS verify completes login and marks session done
        ver_code, ver_body = await ctrl.sms_verify(sess.token, "123456")
        self.assertEqual(ver_code, 200)
        self.assertTrue(ver_body["done"])
        self.assertTrue(ver_body["logged_in"])
        self.assertTrue(sess.done)

        # After revoke, page & API return 404
        store.revoke(sess.token)
        code_gone, _ = ctrl.get_page(sess.token)
        self.assertEqual(code_gone, 404)
        st_code_gone, _ = await ctrl.get_status(sess.token)
        self.assertEqual(st_code_gone, 404)

    async def test_get_status_does_not_auto_mark_done_when_initially_logged_in(self):
        store = self.web_mod.OKWWLoginSessionStore()
        ctrl = self.web_mod.OKWWLoginWebController(store)
        fake_client = _FakeWebClient(self.client_mod.OKWWCloudStatus, self.client_mod.OKWWLoginStatus)
        fake_client.logged_in = True
        fake_client.state = "logged_in_lobby"

        sess = store.create(
            user_id="10001",
            alias="大号",
            account_tag="okww_10001_大号_1",
            client=fake_client,
            ttl_seconds=300,
            initial_logged_in=True,
        )
        # Auto poll on page load MUST NOT mark done!
        code, body = await ctrl.get_status(sess.token, manual=False)
        self.assertEqual(code, 200)
        self.assertFalse(body["done"])
        self.assertEqual(body["stage"], "need_confirm")
        self.assertFalse(sess.done)

        # Explicit manual confirmation button (?manual=1) succeeds
        m_code, m_body = await ctrl.get_status(sess.token, manual=True)
        self.assertEqual(m_code, 200)
        self.assertTrue(m_body["done"])
        self.assertTrue(sess.done)

    def test_registered_fastapi_route_type_hints_resolve_in_module_globals(self):
        import typing

        registered = []

        class _FakeApp:
            def get(self, path):
                def _dec(fn):
                    registered.append(("GET", path, fn))
                    return fn
                return _dec

            def post(self, path):
                def _dec(fn):
                    registered.append(("POST", path, fn))
                    return fn
                return _dec

        ok = self.web_mod.register_okww_login_routes(_FakeApp())
        self.assertTrue(ok)
        self.assertGreaterEqual(len(registered), 12)
        for method, path, fn in registered:
            # FastAPI inspects route handlers with typing.get_type_hints(fn) using fn.__globals__.
            # Local imports under `from __future__ import annotations` would raise NameError here!
            hints = typing.get_type_hints(fn)
            self.assertIn("auth_token", hints, f"{method} {path} missing auth_token hint")
