from pathlib import Path
import tempfile
import unittest

from tests.support import load_modules


class SRABindingsTests(unittest.TestCase):
    def setUp(self):
        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_sra/bindings.py",
            ]
        )
        self.mod = loaded["CloudGameUID/cloudgameuid_sra/bindings.py"]

    def test_allocate_bind_switch_unbind_and_auto_daily(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.mod.SRABindingStore(Path(tmpdir) / "sra_bindings.json")
            alias1, cfg1 = store.allocate_alias_and_config("10001")
            self.assertEqual(alias1, "账号1")
            self.assertEqual(cfg1, "sra_10001_账号1")

            acc1 = store.bind_account("10001", alias1, cfg1, cookie_valid=True)
            self.assertTrue(acc1.cookie_valid)

            alias2, cfg2 = store.allocate_alias_and_config("10001", "大号")
            self.assertEqual(alias2, "大号")
            store.bind_account("10001", alias2, cfg2, cookie_valid=False)

            # Cannot enable auto-daily when cookie invalid
            _, code = store.set_auto_daily("10001", "大号", enabled=True)
            self.assertEqual(code, "cookie_invalid")

            target, code = store.set_auto_daily("10001", "1", enabled=True)
            self.assertEqual(code, "ok")
            self.assertIsNotNone(target)
            self.assertEqual(len(store.list_auto_daily_queue(only_valid_cookie=True)), 1)

            switched = store.switch_account("10001", "1")
            self.assertEqual(switched.alias, "账号1")

            removed = store.unbind_account("10001", "大号")
            self.assertEqual(removed.alias, "大号")
            accounts, active = store.list_accounts("10001")
            self.assertEqual(len(accounts), 1)
            self.assertEqual(active, "账号1")
