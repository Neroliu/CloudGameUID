from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(slots=True)
class CloudGameAdapterInfo:
    """Metadata registered by each cloud-game submodule for unified help & auto-daily."""

    game_id: str
    display_name: str
    trigger_getter: Callable[[], str]
    description: str
    enqueue_auto_daily: Callable[[], Awaitable[list[str]]]


class CloudGameRegistry:
    """Registry of cloud-game modules sharing the global CloudTaskCoordinator."""

    def __init__(self) -> None:
        self._adapters: dict[str, CloudGameAdapterInfo] = {}

    def register(self, adapter: CloudGameAdapterInfo) -> None:
        self._adapters[adapter.game_id] = adapter

    def get(self, game_id: str) -> CloudGameAdapterInfo | None:
        return self._adapters.get(game_id)

    def all_adapters(self) -> list[CloudGameAdapterInfo]:
        return list(self._adapters.values())


GLOBAL_GAME_REGISTRY = CloudGameRegistry()
