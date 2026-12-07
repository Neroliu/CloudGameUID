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
        self.captcha_actions.append((action, params, wait_after))
        self.captcha_active = False
        return True, "人机验证已通过", {"logged_in": False, "stage": "captcha_passed_code_sent", "captcha_required": False, "sms_countdown": 60}

    async def sms_send_code(self, phone):
        self.captcha_active = True
        return True, "已触发人机验证", {"logged_in": False, "stage": "captcha_required", "captcha_required": True}

    async def sms_verify_code(self, code, *, account_tag=None):
        if code == "000000":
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
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_okww/client.py",
                "CloudGameUID/cloudgameuid_okww/login_web.py",
            ],
            {"httpx": httpx_stub},
        )
        self.client_mod = loaded["CloudGameUID/cloudgameuid_okww/client.py"]
        self.web_mod = loaded["CloudGameUID/cloudgameuid_okww/login_web.py"]

    async def test_build_login_link_payload_and_private_onebot_fallback(self):
        # Non-OneBot private chat uses merged forward node
        node_payload = await self.web_mod.build_login_link_payload(
            user_id="10001",
            alias="大号",
            login_url="https://bot.example.com/api/cloudgameuid/okww/i/abc123",
            ttl_seconds=300,
            forward=True,
            is_group=False,
            bot_id="qqguild",
        )
        self.assertEqual(node_payload["type"], "node")
        joined = "\n".join(node_payload["data"])
        self.assertIn("https://bot.example.com/api/cloudgameuid/okww/i/abc123", joined)
        self.assertIn("大号", joined)
        self.assertIn("风险提示", joined)
        self.assertNotIn("docs.qq.com", joined)

        # Private OneBot falls back to direct text (and never wraps docs.qq.com)
        direct_payload = await self.web_mod.build_login_link_payload(
            user_id="10001",
            alias="大号",
            login_url="https://bot.example.com/api/cloudgameuid/okww/i/abc123",
            ttl_seconds=300,
            forward=True,
            is_group=False,
            bot_id="onebot",
        )
        self.assertIsInstance(direct_payload, str)
        self.assertNotIn("docs.qq.com", direct_payload)

        # Empty OKWWLoginUrl refuses implicit plaintext HOST:PORT fallback
        self.assertEqual(self.web_mod.resolve_login_base_url(""), "")
        self.assertEqual(self.web_mod.resolve_login_base_url("bot.example.com/"), "https://bot.example.com")

    async def test_web_controller_security_rate_limits_and_immediate_revocation(self):
        store = self.web_mod.OKWWLoginSessionStore(maxsize=2)
        ctrl = self.web_mod.OKWWLoginWebController(
            store,
            sms_cooldown_seconds=60.0,
            max_sms_sends=3,
            max_verify_failures=5,
        )
        fake_client = _FakeWebClient(self.client_mod.OKWWCloudStatus, self.client_mod.OKWWLoginStatus)

        sess = store.create(
            user_id="10001",
            alias="大号",
            account_tag="okww_10001_大号",
            client=fake_client,
            ttl_seconds=300,
        )
        # Token entropy >= 192 bits (24 bytes urlsafe -> 32 chars)
        self.assertGreaterEqual(len(sess.token), 32)

        # Valid page renders alias, user_id, token, disclaimer, and no external CDN/debug remote control
        code, html_doc = ctrl.get_page(sess.token)
        self.assertEqual(code, 200)
        self.assertIn("大号", html_doc)
        self.assertIn("10001", html_doc)
        self.assertIn(sess.token, html_doc)
        self.assertIn("/login/phone", html_doc)
        self.assertIn("/login/code/send", html_doc)
        self.assertIn("/login/submit", html_doc)
        self.assertNotIn("kurobbs.com", html_doc)
        self.assertNotIn("debugModal", html_doc)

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

        # Immediate second SMS send hits server-side cooldown (429)
        rl_code, _ = await ctrl.sms_send(sess.token, "13800138000")
        self.assertEqual(rl_code, 429)

        # Generic operator & live screen endpoints are disabled (403)
        op_code, _ = await ctrl.operator(sess.token, "drag", {"x1": 10, "y1": 10, "x2": 200, "y2": 10})
        self.assertEqual(op_code, 403)
        scr_code, _, _ = await ctrl.get_screen(sess.token)
        self.assertEqual(scr_code, 403)

        # Captcha image & interact with wait_after clamping
        cap_img_code, cap_img_bytes, cap_media = await ctrl.login_get_captcha_image(sess.token)
        self.assertEqual((cap_img_code, cap_img_bytes, cap_media), (200, b"\x89PNGCAP", "image/png"))
        cap_act_code, cap_act_body = await ctrl.login_interact_captcha(
            sess.token, "drag", {"x1": 5, "y1": 5, "x2": 120, "y2": 5}, wait_after=999999
        )
        self.assertEqual(cap_act_code, 200)
        self.assertEqual(cap_act_body["sms_countdown"], 60)
        self.assertEqual(fake_client.captcha_actions[-1][2], 10.0)

        # Wrong code MUST NOT false-positive done=True
        bad_code, bad_body = await ctrl.sms_verify(sess.token, "000000")
        self.assertEqual(bad_code, 400)
        self.assertFalse(bad_body["done"])
        self.assertFalse(sess.done)

        # Valid SMS verify completes login and IMMEDIATELY revokes token from store!
        ver_code, ver_body = await ctrl.sms_verify(sess.token, "123456")
        self.assertEqual(ver_code, 200)
        self.assertTrue(ver_body["done"])
        self.assertTrue(sess.done)
        self.assertIsNone(store.get(sess.token))
        code_gone, _ = ctrl.get_page(sess.token)
        self.assertEqual(code_gone, 404)
        st_code_gone, _ = await ctrl.get_status(sess.token)
        self.assertEqual(st_code_gone, 404)

        # Brute-force protection: 5 failed verify attempts revoke session with 429
        sess2 = store.create(
            user_id="10002",
            alias="小号",
            account_tag="okww_10002_小号",
            client=fake_client,
            ttl_seconds=300,
        )
        for _ in range(4):
            c, _ = await ctrl.sms_verify(sess2.token, "000000")
            self.assertEqual(c, 400)
        c5, b5 = await ctrl.sms_verify(sess2.token, "000000")
        self.assertEqual(c5, 429)
        self.assertTrue(b5.get("expired"))
        self.assertIsNone(store.get(sess2.token))

        # Same-user eviction and bounded maxsize=2
        s_u1_a = store.create(user_id="u1", alias="a", account_tag="t1", client=fake_client)
        s_u1_b = store.create(user_id="u1", alias="b", account_tag="t2", client=fake_client)
        self.assertIsNone(store.get(s_u1_a.token))
        self.assertIsNotNone(store.get(s_u1_b.token))
        s_u2 = store.create(user_id="u2", alias="a", account_tag="t3", client=fake_client)
        s_u3 = store.create(user_id="u3", alias="a", account_tag="t4", client=fake_client)
        # Oldest (s_u1_b) was evicted when s_u3 exceeded maxsize=2
        self.assertIsNone(store.get(s_u1_b.token))
        self.assertIsNotNone(store.get(s_u2.token))
        self.assertIsNotNone(store.get(s_u3.token))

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
        code, body = await ctrl.get_status(sess.token, manual=False)
        self.assertEqual(code, 200)
        self.assertFalse(body["done"])
        self.assertEqual(body["stage"], "need_confirm")
        self.assertFalse(sess.done)

        m_code, m_body = await ctrl.get_status(sess.token, manual=True)
        self.assertEqual(m_code, 200)
        self.assertTrue(m_body["done"])
        self.assertTrue(sess.done)
        self.assertIsNone(store.get(sess.token))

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
        self.assertGreaterEqual(len(registered), 11)
        paths = [p for _, p, _ in registered]
        self.assertTrue(all(p.startswith("/api/cloudgameuid/okww/") for p in paths))
        self.assertFalse(any(p.endswith(("/operator", "/screen")) for p in paths))
        for method, path, fn in registered:
            hints = typing.get_type_hints(fn)
            self.assertIn("auth_token", hints, f"{method} {path} missing auth_token hint")
