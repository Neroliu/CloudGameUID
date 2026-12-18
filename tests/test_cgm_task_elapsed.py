"""Regression: completion notices report per-task execution time, never cumulative / queue-wait time."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import time
from typing import Any
import unittest
from unittest.mock import patch

from support import load_modules
from test_cgm_client_and_session import _httpx_stub


class _FakeCGMClient:
    """Serves ``get_task`` from a scripted per-task-id list of snapshots."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]]) -> None:
        self._scripts = scripts

    async def get_task(self, task_id: str) -> dict[str, Any]:
        script = self._scripts[task_id]
        return script.pop(0) if len(script) > 1 else script[0]


class CGMTaskElapsedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_manager/schedules.py",
                "CloudGameUID/cloudgameuid_manager/bindings.py",
                "CloudGameUID/cloudgameuid_manager/client.py",
                "CloudGameUID/cloudgameuid_manager/pins.py",
                "CloudGameUID/cloudgameuid_manager/user_web.py",
                "CloudGameUID/cloudgameuid_manager/session.py",
            ],
            {"httpx": _httpx_stub()},
        )
        self.schedules_mod = loaded["CloudGameUID/cloudgameuid_manager/schedules.py"]
        self.bindings_mod = loaded["CloudGameUID/cloudgameuid_manager/bindings.py"]
        self.session_mod = loaded["CloudGameUID/cloudgameuid_manager/session.py"]

    def _tracked(self, task_id: str, alias: str, send: Any) -> Any:
        tracked = self.session_mod.TrackedCGMTask(
            cgm_task_id=task_id,
            game_id="okww",
            game_label="云·鸣潮",
            kind="run_tasks",
            user_id="777888",
            alias=alias,
            account_tag=f"okww_777888_{alias}",
            send=send,
            cmd_prefix="okww",
            is_auto_daily=True,
        )
        # Submitted ~1h ago together with every other auto-daily entry (queue wait of earlier accounts included).
        tracked.started_at = time.monotonic() - 3600.0
        return tracked

    def test_compute_task_elapsed_uses_task_own_started_and_finished(self) -> None:
        tracked = self._tracked("t1", "a", None)
        elapsed = self.session_mod.compute_task_elapsed(
            {"started_at": "2026-12-17T10:00:00Z", "finished_at": "2026-12-17T10:01:30Z"},
            tracked,
        )
        self.assertEqual(elapsed, 90.0)
        # Falls back to execution-observed time (never the submit time) and is unknown otherwise.
        self.assertIsNone(self.session_mod.compute_task_elapsed({}, tracked))
        tracked.running_since = time.monotonic() - 12.0
        fallback = self.session_mod.compute_task_elapsed({}, tracked)
        self.assertIsNotNone(fallback)
        self.assertLess(abs(fallback - 12.0), 2.0)

    async def test_two_consecutive_okww_tasks_report_independent_durations(self) -> None:
        # Both submitted at the same instant (auto-daily); #2 only starts after #1 finished, so a
        # submit-time based elapsed would double-count #1's run (cumulative) plus the queue wait.
        scripts = {
            "t1": [
                {"task_id": "t1", "status": "queued"},
                {"task_id": "t1", "status": "running", "started_at": "2026-12-17T10:00:00Z"},
                {
                    "task_id": "t1",
                    "status": "completed",
                    "started_at": "2026-12-17T10:00:00Z",
                    "finished_at": "2026-12-17T10:01:30Z",
                },
            ],
            "t2": [
                {"task_id": "t2", "status": "queued"},
                {"task_id": "t2", "status": "running", "started_at": "2026-12-17T10:01:35Z"},
                {
                    "task_id": "t2",
                    "status": "completed",
                    "started_at": "2026-12-17T10:01:35Z",
                    "finished_at": "2026-12-17T10:02:20Z",
                },
            ],
        }
        client = _FakeCGMClient(scripts)
        pushed: dict[str, list[str]] = {"t1": [], "t2": []}

        def make_send(key: str) -> Any:
            async def send(payload: Any) -> None:
                pushed[key].append(str(payload))

            send.is_group = True  # type: ignore[attr-defined]
            return send

        real_sleep = asyncio.sleep

        async def fast_sleep(_delay: float) -> None:
            await real_sleep(0)

        with tempfile.TemporaryDirectory() as tmp, patch.object(asyncio, "sleep", fast_sleep):
            mgr = self.session_mod.CGMSessionManager(
                bindings=self.bindings_mod.CGMBindingStore(Path(tmp) / "b.json"),
                schedules=self.schedules_mod.CGMGameScheduleStore(Path(tmp) / "s.json"),
            )
            try:
                first = self._tracked("t1", "main", make_send("t1"))
                second = self._tracked("t2", "alt", make_send("t2"))
                await asyncio.wait_for(mgr._watch_execution_task(client, first, poll_interval=0.0), 30)
                await asyncio.wait_for(mgr._watch_execution_task(client, second, poll_interval=0.0), 30)
            finally:
                await mgr.shutdown()

        done1 = [m for m in pushed["t1"] if "任务执行完成" in m]
        done2 = [m for m in pushed["t2"] if "任务执行完成" in m]
        self.assertEqual(len(done1), 1)
        self.assertEqual(len(done2), 1)
        self.assertIn("耗时 1分30秒", done1[0])
        self.assertIn("耗时 45秒", done2[0])
        # Not cumulative (2分15秒) and not submit-time based (1小时).
        self.assertNotIn("2分15秒", done2[0])
        self.assertNotIn("小时", done2[0])


if __name__ == "__main__":
    unittest.main()
