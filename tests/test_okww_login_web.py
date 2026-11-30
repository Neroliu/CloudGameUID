import unittest

from tests.support import load_modules, stub_module


class _FakeWebClient:
    def __init__(self, cloud_cls):
        self.cloud_cls = cloud_cls
        self.state = "need_login"
        self.op_calls = []

    async def get_cloud_status(self, *, inspect=True):
        return self.cloud_cls(state=self.state, connected=True)

    async def get_screenshot(self, *, fmt="jpeg", quality=70, width=1280):
        return b"\xff\xd8FAKEJPEG"

    async def sms_send_code(self, phone):
        return True, "ok", {"stage": "captcha_required", "captcha_required": True}

    async def sms_verify_code(self, code, *, account_tag=None):
        self.state = "logged_in_lobby"
        return True, "登录成功", {"stage": "logged_in", "state": "logged_in_lobby"}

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
        fake_client = _FakeWebClient(self.client_mod.OKWWCloudStatus)

        sess = store.create(
            user_id="10001",
            alias="大号",
            account_tag="okww_10001_大号",
            client=fake_client,
            ttl_seconds=300,
        )

        # Valid page renders alias and token
        code, html_doc = ctrl.get_page(sess.token)
        self.assertEqual(code, 200)
        self.assertIn("大号", html_doc)
        self.assertIn(sess.token, html_doc)

        # Disallowed operator method is rejected with 403
        op_code, _ = await ctrl.operator(sess.token, "goto", {"url": "http://evil"})
        self.assertEqual(op_code, 403)

        # Allowed pointer/drag method passes through
        op_code_ok, _ = await ctrl.operator(sess.token, "drag", {"x1": 10, "y1": 10, "x2": 200, "y2": 10})
        self.assertEqual(op_code_ok, 200)
        self.assertEqual(fake_client.op_calls[0][0], "drag")

        # SMS send reports captcha_required
        sms_code, sms_body = await ctrl.sms_send(sess.token, "13800138000")
        self.assertEqual(sms_code, 200)
        self.assertTrue(sms_body["captcha_required"])

        # SMS verify completes login and marks session done
        ver_code, ver_body = await ctrl.sms_verify(sess.token, "123456")
        self.assertEqual(ver_code, 200)
        self.assertTrue(ver_body["done"])
        self.assertTrue(sess.done)

        # After revoke, page & API return 404
        store.revoke(sess.token)
        code_gone, _ = ctrl.get_page(sess.token)
        self.assertEqual(code_gone, 404)
        st_code_gone, _ = await ctrl.get_status(sess.token)
        self.assertEqual(st_code_gone, 404)
