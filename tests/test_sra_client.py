import asyncio
import json
import unittest

from tests.support import load_modules, stub_module


class _TimeoutError(Exception):
    pass


class _RequestError(Exception):
    pass


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        if json_data is not None and not content:
            self.content = json.dumps(json_data).encode("utf-8")
            self.text = self.content.decode("utf-8")
            self.headers.setdefault("content-type", "application/json")
        else:
            self.content = content
            self.text = text or (content.decode("utf-8", errors="ignore") if content else "")

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


class SRAClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        httpx_stub = stub_module(
            "httpx",
            AsyncClient=object,
            Response=_FakeResponse,
            TimeoutException=_TimeoutError,
            RequestError=_RequestError,
        )
        loaded = load_modules(
            ["CloudGameUID/cloudgameuid_sra/client.py"],
            {"httpx": httpx_stub},
        )
        self.mod = loaded["CloudGameUID/cloudgameuid_sra/client.py"]

    def _make_client(self, handler, *, token="secret-token"):
        recorded = []

        class _FakeAsyncClient:
            def __init__(self, timeout=15.0):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def request(self, method, url, headers=None, json=None, params=None):
                recorded.append((method, url, headers or {}, json, params))
                return handler(method, url, headers or {}, json, params)

        client = self.mod.SRAClient(
            "http://127.0.0.1:5073/",
            access_token=token,
            timeout=10,
            client_factory=_FakeAsyncClient,
        )
        return client, recorded

    async def test_auth_and_locked_task_option(self):
        def handler(method, url, headers, body, params):
            if url.endswith("/api/auth"):
                return _FakeResponse(200, {"success": True, "message": "ok"})
            return _FakeResponse(404, {"success": False, "message": "not found"})

        client, recorded = self._make_client(handler)
        ok, _ = await client.check_auth()
        self.assertTrue(ok)
        self.assertEqual(recorded[0][3], {"token": "secret-token"})

        with self.assertRaises(self.mod.SRAClientError):
            await client.update_task_option("sra_1_a", "missionAccomplished", "exitGame", False)

    async def test_ensure_qr_account_config_applies_defaults_and_locked_exit(self):
        stored = {"Default": {"name": "Default", "version": 4}}

        def handler(method, url, headers, body, params):
            self.assertEqual(headers.get("X-Access-Token"), "secret-token")
            if method == "GET" and url.endswith("/api/configs"):
                return _FakeResponse(200, {"success": True, "data": list(stored.keys())})
            if method == "POST" and "/api/configs/" in url:
                name = url.rsplit("/", 1)[-1]
                stored[name] = {"name": name}
                return _FakeResponse(200, {"success": True})
            if method == "GET" and "/api/configs/" in url:
                name = url.rsplit("/", 1)[-1]
                return _FakeResponse(200, {"success": True, "data": stored[name]})
            if method == "PUT" and "/api/configs/" in url:
                name = url.rsplit("/", 1)[-1]
                stored[name] = body
                return _FakeResponse(200, {"success": True})
            return _FakeResponse(404, {"success": False})

        client, _ = self._make_client(handler)
        await client.ensure_qr_account_config("sra_1_a", relogin=True)
        cfg = stored["sra_1_a"]
        self.assertEqual(cfg["startGame"]["loginMethod"], 1)
        self.assertTrue(cfg["startGame"]["relogin"])
        self.assertTrue(cfg["trailblazePower"]["enabled"])
        self.assertTrue(cfg["missionAccomplished"]["exitGame"])

    async def test_shared_client_eviction_closes_evicted_client(self):
        closed_clients: list[str] = []

        class _TrackingClient:
            def __init__(self, timeout: float = 10.0) -> None:
                self.timeout = timeout
                self.is_closed = False

            async def aclose(self) -> None:
                self.is_closed = True
                closed_clients.append("closed")

        orig_cls = self.mod.httpx.AsyncClient
        self.mod.httpx.AsyncClient = _TrackingClient
        self.mod._SHARED_SRA_CLIENTS.clear()
        try:
            for idx in range(self.mod._MAX_SHARED_CLIENTS + 1):
                self.mod._get_shared_sra_client(f"http://127.0.0.1:{18000 + idx}", 10.0)
            await asyncio.sleep(0.05)
            self.assertEqual(len(closed_clients), 1)
        finally:
            await self.mod.close_sra_http_clients()
            self.mod.httpx.AsyncClient = orig_cls
