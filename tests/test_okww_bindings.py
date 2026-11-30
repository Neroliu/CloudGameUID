import tempfile
from pathlib import Path
import unittest

from tests.support import load_modules


class OKWWBindingsTests(unittest.TestCase):
    def setUp(self):
        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_okww/bindings.py",
            ]
        )
        self.mod = loaded["CloudGameUID/cloudgameuid_okww/bindings.py"]

    def test_allocate_bind_tasks_auto_daily_switch_unbind(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.mod.OKWWBindingStore(Path(tmpdir) / "okww_bindings.json")
            alias1, tag1 = store.allocate_alias_and_tag("20001")
            self.assertEqual(alias1, "账号1")
            self.assertEqual(tag1, "okww_20001_账号1")

            store.bind_account("20001", alias1, tag1, session_valid=True)
            updated = store.set_tasks("20001", None, ["DailyTask", "TacetTask"])
            self.assertEqual(updated.tasks, ["DailyTask", "TacetTask"])

            target, code = store.set_auto_daily("20001", "账号1", enabled=True)
            self.assertEqual(code, "ok")
            self.assertEqual(target.auto_daily_order, 1)

            alias2, tag2 = store.allocate_alias_and_tag("20001", "小号")
            store.bind_account("20001", alias2, tag2, session_valid=False)
            _, code2 = store.set_auto_daily("20001", "小号", enabled=True)
            self.assertEqual(code2, "session_invalid")

            self.assertEqual(len(store.list_auto_daily_queue(only_valid_session=True)), 1)

            switched = store.switch_account("20001", "1")
            self.assertEqual(switched.alias, "账号1")

            removed = store.unbind_account("20001", "小号")
            self.assertEqual(removed.alias, "小号")
            accounts, active = store.list_accounts("20001")
            self.assertEqual(len(accounts), 1)
            self.assertEqual(active, "账号1")

            # Re-allocating a deleted alias MUST get a brand-new account_tag (never reuse retired profile)
            re_alias, re_tag = store.allocate_alias_and_tag("20001", "小号")
            self.assertEqual(re_alias, "小号")
            self.assertNotEqual(re_tag, tag2)
            self.assertTrue(re_tag.startswith(f"{tag2}_"))

            # force_new_tag on an existing bound account also rotates to a fresh tag
            rot_alias, rot_tag = store.allocate_alias_and_tag("20001", "账号1", force_new_tag=True)
            self.assertEqual(rot_alias, "账号1")
            self.assertNotEqual(rot_tag, tag1)
