"""Load CloudGameUID modules in isolation without starting gsuid_core."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def stub_module(name: str, **attributes) -> ModuleType:
    module = ModuleType(name)
    module.__dict__.update(attributes)
    return module


class DummyLogger:
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass

    def exception(self, *args, **kwargs):
        pass


class DummyMessageSegment:
    @staticmethod
    def at(user_id: str):
        return {"type": "at", "data": str(user_id)}

    @staticmethod
    def text(content: str):
        return {"type": "text", "data": content}

    @staticmethod
    def image(data):
        return {"type": "image", "data": data}

    @staticmethod
    def node(content_list):
        return {"type": "node", "data": list(content_list)}


def load_modules(relative_paths: list[str], stubs: dict[str, ModuleType] | None = None) -> dict[str, ModuleType]:
    """Load one or more repo modules with package hierarchy & gsuid_core stubs."""
    modules: dict[str, ModuleType] = dict(stubs or {})
    modules.setdefault("gsuid_core.logger", stub_module("gsuid_core.logger", logger=DummyLogger()))
    modules.setdefault(
        "gsuid_core.segment",
        stub_module("gsuid_core.segment", MessageSegment=DummyMessageSegment),
    )

    for imported in list(modules):
        components = imported.split(".")
        for index in range(1, len(components)):
            package = ".".join(components[:index])
            if package not in modules and package not in sys.modules:
                mod = stub_module(package)
                mod.__path__ = []
                modules[package] = mod

    loaded: dict[str, ModuleType] = {}
    with patch.dict(sys.modules, modules):
        for rel in relative_paths:
            path = ROOT / rel
            parts = Path(rel).with_suffix("").parts
            if parts[-1] == "__init__":
                name = ".".join(parts[:-1])
                is_pkg = True
            else:
                name = ".".join(parts)
                is_pkg = False

            for index in range(1, len(parts)):
                package = ".".join(parts[:index])
                if package not in sys.modules:
                    mod = stub_module(package)
                    mod.__path__ = [str(ROOT.joinpath(*parts[:index]))]
                    sys.modules[package] = mod

            spec = importlib.util.spec_from_file_location(name, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            if is_pkg:
                module.__path__ = [str(path.parent)]
            sys.modules[name] = module
            spec.loader.exec_module(module)
            loaded[rel] = module
    return loaded
