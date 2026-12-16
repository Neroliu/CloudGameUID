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

        # Custom trigger substitution
        cg_cfg.cgconfig.set_value("CGTrigger", "cloud")
        cg_cfg.cgconfig.set_value("SRATrigger", "star")
        cg_cfg.cgconfig.set_value("OKWWTrigger", "ww")
        data = help_mod.get_help_data()
        self.assertEqual(data["全局队列"]["data"][0]["eg"], "cloud队列 / cloud状态")
        self.assertEqual(data["星穹铁道 · SRA"]["data"][0]["eg"], "star扫码登录[别名]")
        self.assertEqual(data["鸣潮 · OK-WW"]["data"][0]["eg"], "ww登录[别名] (私聊)")


if __name__ == "__main__":
    unittest.main()
