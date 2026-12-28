from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from PIL import Image  # noqa: F401  # keep Pillow plugins registered across sys.modules patches

from tests.support import load_modules, stub_module


class _FakeConfigItem:
    def __init__(self, data):
        self.data = data


class _FakeStringConfig:
    def __init__(self, _name, _path, defaults):
        self._values = {key: _FakeConfigItem(val.data) for key, val in defaults.items()}

    def get_config(self, key: str):
        return self._values[key]

    def set_value(self, key: str, value) -> None:
        self._values[key].data = value


def _make_config_stubs():
    class _Cfg:
        def __init__(self, title, desc, data, **kwargs):
            self.title = title
            self.desc = desc
            self.data = data
            self.options = kwargs.get("options", [])

    models = stub_module(
        "gsuid_core.utils.plugins_config.models",
        GSC=object,
        GsBoolConfig=_Cfg,
        GsFloatConfig=_Cfg,
        GsIntConfig=_Cfg,
        GsListStrConfig=_Cfg,
        GsStrConfig=_Cfg,
        GsTimeRConfig=_Cfg,
    )
    gs_config = stub_module(
        "gsuid_core.utils.plugins_config.gs_config",
        StringConfig=_FakeStringConfig,
    )
    data_store = stub_module("gsuid_core.data_store", get_res_path=lambda _p: None)
    return {
        "gsuid_core.utils.plugins_config.models": models,
        "gsuid_core.utils.plugins_config.gs_config": gs_config,
        "gsuid_core.data_store": data_store,
    }


class HelpThemeTests(unittest.TestCase):
    def _load(self):
        stubs = _make_config_stubs()
        stubs["CloudGameUID.utils.resource.RESOURCE_PATH"] = stub_module(
            "CloudGameUID.utils.resource.RESOURCE_PATH",
            CONFIG_PATH=None,
        )
        return load_modules(
            [
                "CloudGameUID/version.py",
                "CloudGameUID/cloudgameuid_config/config_default.py",
                "CloudGameUID/cloudgameuid_config/cg_config.py",
                "CloudGameUID/cloudgameuid_help/get_help.py",
            ],
            stubs=stubs,
        )

    def test_config_default_and_assets_exist_for_both_themes(self) -> None:
        loaded = self._load()
        cfg_default = loaded["CloudGameUID/cloudgameuid_config/config_default.py"]
        cg_cfg = loaded["CloudGameUID/cloudgameuid_config/cg_config.py"]
        help_mod = loaded["CloudGameUID/cloudgameuid_help/get_help.py"]

        theme_cfg = cfg_default.CONFIG_DEFAULT["CGHelpTheme"]
        self.assertEqual(theme_cfg.data, "红黑")
        self.assertEqual(theme_cfg.options, ["红黑", "蓝紫"])

        # Both theme directories and required texture/icon files exist
        for key in ("红黑", "蓝紫"):
            spec = help_mod.THEME_SPECS[key]
            self.assertTrue(spec.texture_dir.is_dir(), key)
            self.assertTrue(spec.icon_dir.is_dir(), key)
            for fname in ("banner_bg.jpg", "bg.jpg", "item.png", "cag_bg_0.png", "cag_bg_1.png", "cag_bg_2.png", "cag_bg_3.png"):
                self.assertTrue((spec.texture_dir / fname).is_file(), f"{key}:{fname}")
            self.assertTrue(spec.plugin_icon_path.is_file(), f"{key}:plugin_icon")

        # Normalization aliases
        self.assertEqual(help_mod.normalize_help_theme("红黑"), "红黑")
        self.assertEqual(help_mod.normalize_help_theme("red"), "红黑")
        self.assertEqual(help_mod.normalize_help_theme("蓝紫"), "蓝紫")
        self.assertEqual(help_mod.normalize_help_theme("blue"), "蓝紫")
        self.assertEqual(help_mod.normalize_help_theme("v1"), "蓝紫")

        cg_cfg.cgconfig.set_value("CGHelpTheme", "蓝紫")
        self.assertEqual(cg_cfg.get_cg_help_theme(), "蓝紫")
        self.assertEqual(help_mod.get_theme_spec().key, "蓝紫")

    def test_theme_switch_invalidates_cache_and_custom_triggers_apply(self) -> None:
        loaded = self._load()
        cg_cfg = loaded["CloudGameUID/cloudgameuid_config/cg_config.py"]
        help_mod = loaded["CloudGameUID/cloudgameuid_help/get_help.py"]

        calls: list[dict] = []
        fake_cache = {"CloudGameUID": 1}

        async def fake_get_new_help(**kwargs):
            calls.append(kwargs)
            fake_cache["CloudGameUID"] = 1
            return b"fake-jpeg"

        draw_stub = stub_module(
            "gsuid_core.help.draw_new_plugin_help",
            cache=fake_cache,
            get_new_help=fake_get_new_help,
        )

        with patch.dict("sys.modules", {"gsuid_core.help.draw_new_plugin_help": draw_stub}):
            # 1) Default 红黑 renders without cache on first call
            res1 = asyncio.run(help_mod.get_help(pm=0))
            self.assertEqual(res1, b"fake-jpeg")
            self.assertFalse(calls[0]["enable_cache"])
            self.assertEqual(calls[0]["icon_path"], help_mod.THEME_SPECS["红黑"].icon_dir)
            self.assertEqual(calls[0]["plugin_info"], {"v0.1.0": (196, 34, 50)})

            # 2) Same theme + same pm hits cache
            asyncio.run(help_mod.get_help(pm=0))
            self.assertTrue(calls[1]["enable_cache"])

            # 3) Switching config to 蓝紫 bypasses cache immediately and uses blue assets
            cg_cfg.cgconfig.set_value("CGHelpTheme", "蓝紫")
            asyncio.run(help_mod.get_help(pm=0))
            self.assertFalse(calls[2]["enable_cache"])
            self.assertEqual(calls[2]["icon_path"], help_mod.THEME_SPECS["蓝紫"].icon_dir)
            self.assertEqual(calls[2]["plugin_info"], {"v0.1.0": (22, 168, 148)})

        # Verify every icon_name in help.json exists in BOTH theme icon dirs
        raw_help = help_mod.json.loads(help_mod.HELP_DATA_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("星穹铁道 · SRA", raw_help)
        self.assertNotIn("鸣潮 · OK-WW", raw_help)
        self.assertEqual(list(raw_help.keys()), ["全局总控", "云游戏聚合", "主人运维"])
        for cag_val in raw_help.values():
            for item in cag_val["data"]:
                icon_name = item.get("icon_name")
                self.assertTrue(icon_name, f"Missing icon_name for {item}")
                for key in ("红黑", "蓝紫"):
                    self.assertTrue(
                        (help_mod.THEME_SPECS[key].icon_dir / f"{icon_name}.png").is_file(),
                        f"Missing icon {icon_name}.png in theme {key}",
                    )

        # Custom trigger substitution (global CGTrigger + live per-game triggers)
        cg_cfg.cgconfig.set_value("CGTrigger", "cloud")
        data = help_mod.get_help_data()
        self.assertEqual(data["全局总控"]["data"][0]["eg"], "cloud游戏 / cloud游戏列表")
        self.assertEqual(data["全局总控"]["data"][1]["eg"], "cloud队列 / cloud状态")
        self.assertIn("cloud", data["全局总控"]["desc"])
        self.assertIn("okww/m7a/okef/oknte/bgi/zod", data["云游戏聚合"]["desc"])
        self.assertEqual(data["云游戏聚合"]["data"][0]["eg"], "<游戏>登录 / 重登[别名]")
        self.assertEqual(data["主人运维"]["data"][0]["eg"], "cloud更新全部 / cloud更新")
        self.assertEqual(data["主人运维"]["data"][2]["eg"], "cloud安装 <游戏> [分支]")

        # Live game-trigger override + installed-game filtering
        with patch.object(
            help_mod,
            "_get_live_game_trigger_map",
            return_value={
                "okww": "ww",
                "m7a": "sr",
                "okef": "ef",
                "oknte": "nte",
                "bgi": "gi",
                "zzz": "zzz",
            },
        ):
            # Only installed games appear in aggregated prefixes & names
            partial_data = help_mod.get_help_data(
                icon_dir=help_mod.THEME_SPECS["红黑"].icon_dir,
                installed_game_ids=("okww", "okef", "zzz"),
            )
            self.assertEqual(partial_data["云游戏聚合"]["desc"], "<游戏> = ww/ef/zzz · 鸣潮/终末地/绝区零")
            self.assertNotIn("sr", partial_data["云游戏聚合"]["desc"])
            self.assertNotIn("gi", partial_data["云游戏聚合"]["desc"])
            self.assertTrue(partial_data["全局总控"]["data"][0]["icon"].is_file())

            # Zero installed games shows install hint
            empty_data = help_mod.get_help_data(installed_game_ids=())
            self.assertEqual(empty_data["云游戏聚合"]["desc"], "暂未安装云游戏，请主人先发送 cloud安装 <游戏>")

            # Changing installed game set auto-invalidates cache & updates rendered help data
            with patch.dict("sys.modules", {"gsuid_core.help.draw_new_plugin_help": draw_stub}):
                asyncio.run(help_mod.get_help(pm=0, installed_game_ids=("okww", "zzz")))
                self.assertFalse(calls[-1]["enable_cache"])
                self.assertEqual(calls[-1]["plugin_help"]["云游戏聚合"]["desc"], "<游戏> = ww/zzz · 鸣潮/绝区零")
                self.assertEqual(len(calls[-1]["cag_bg"]), 3)

                # Same installed set hits cache
                asyncio.run(help_mod.get_help(pm=0, installed_game_ids=("okww", "zzz")))
                self.assertTrue(calls[-1]["enable_cache"])

                # Newly installed game busts cache immediately
                asyncio.run(help_mod.get_help(pm=0, installed_game_ids=("okww", "okef", "zzz")))
                self.assertFalse(calls[-1]["enable_cache"])
                self.assertEqual(
                    calls[-1]["plugin_help"]["云游戏聚合"]["desc"],
                    "<游戏> = ww/ef/zzz · 鸣潮/终末地/绝区零",
                )

            # Banner summary text formatting
            e_all = help_mod._get_live_game_entries(None)
            self.assertEqual(help_mod._format_banner_installed_text(e_all, installed_known=False), "已支持 6 款云游戏")
            self.assertEqual(help_mod._format_banner_installed_text((), installed_known=True), "暂未安装云游戏")
            self.assertEqual(
                help_mod._format_banner_installed_text(help_mod._get_live_game_entries(("okww",)), installed_known=True),
                "鸣潮 (ww)",
            )
            self.assertEqual(
                help_mod._format_banner_installed_text(help_mod._get_live_game_entries(("okww", "zzz")), installed_known=True),
                "鸣潮 · 绝区零",
            )
            self.assertEqual(
                help_mod._format_banner_installed_text(
                    help_mod._get_live_game_entries(("okww", "okef", "oknte", "zzz")),
                    installed_known=True,
                ),
                "已安装 4 款云游戏",
            )


if __name__ == "__main__":
    unittest.main()
