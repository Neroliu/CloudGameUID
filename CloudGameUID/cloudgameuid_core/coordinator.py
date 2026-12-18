from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
import time
from typing import Any

from gsuid_core.logger import logger

from ..utils.sender import (
    SendFunc,
    format_duration,
    is_bot_owner,
    mask_user_id,
    safe_send,
    send_at_user,
)

AbortFunc = Callable[[str], Awaitable[str | None]]
ExecuteFunc = Callable[["CloudTaskContext"], Awaitable[None]]


@dataclass(slots=True)
class CloudTaskEntry:
    game_id: str
    game_label: str
    session_type: str
    session_label: str
    user_id: str
    alias: str
    account_key: str
    execute: ExecuteFunc
    send: SendFunc | None = None
    abort: AbortFunc | None = None
    is_auto_daily: bool = False
    task_id: int = 0
    queued_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    stop_reason: str = ""
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    _started_event: asyncio.Event = field(default_factory=asyncio.Event)
    _startup_payload: Any = None
    _startup_reported: bool = False


class CloudTaskContext:
    """Execution context handed to a game module's `execute` callback."""

    def __init__(
        self,
        coordinator: CloudTaskCoordinator,
        entry: CloudTaskEntry,
        *,
        was_queued: bool,
    ) -> None:
        self.coordinator = coordinator
        self.entry = entry
        self.was_queued = was_queued

    @property
    def cancel_event(self) -> asyncio.Event:
        return self.entry.cancel_event

    @property
    def is_cancelled(self) -> bool:
        return self.entry.cancel_event.is_set()

    def set_abort(self, abort_fn: AbortFunc | None) -> None:
        self.entry.abort = abort_fn

    async def report_started(self, payload: Any = None) -> None:
        """Signal startup completion.

        - If started immediately (`was_queued=False`), hands `payload` back to `enqueue()`
          so the command handler can reply directly.
        - If dequeued after waiting (`was_queued=True`), proactively pushes `payload` to
          the task's `send` callback.
        """
        if not self.entry._startup_reported:
            self.entry._startup_reported = True
            self.entry._startup_payload = payload
            self.entry._started_event.set()
            if self.was_queued and payload is not None:
                await self._push(payload)
        elif payload is not None:
            await self._push(payload)

    async def _push(self, payload: Any) -> None:
        """Proactively push text payloads with @user in groups (task-start notices); rich payloads as-is."""
        if isinstance(payload, str):
            await send_at_user(
                self.entry.send,
                self.entry.user_id,
                payload,
                logger_tag=self.entry.game_label,
            )
        else:
            await safe_send(self.entry.send, payload, logger_tag=self.entry.game_label)

    async def skip_game_auto_daily(self, reason: str) -> int:
        """Circuit-break remaining queued auto-daily tasks for the same game only."""
        return await self.coordinator.skip_auto_daily_for_game(self.entry.game_id, reason)


@dataclass(slots=True)
class EnqueueResult:
    accepted: bool
    status: str  # "started" | "queued" | "already_running" | "already_queued"
    task_id: int = 0
    position: int = 0
    reply: Any = ""


class CloudTaskCoordinator:
    """Global single-concurrency FIFO task queue shared by all cloud games."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._seq = 0
        self._active: CloudTaskEntry | None = None
        self._active_task: asyncio.Task[None] | None = None
        self._queue: deque[CloudTaskEntry] = deque()

    @property
    def active_entry(self) -> CloudTaskEntry | None:
        return self._active

    @property
    def pending_entries(self) -> list[CloudTaskEntry]:
        return list(self._queue)

    def _find_duplicate_locked(self, game_id: str, account_key: str) -> tuple[str, int, CloudTaskEntry] | None:
        if not account_key:
            return None
        if (
            self._active is not None
            and self._active.game_id == game_id
            and self._active.account_key == account_key
        ):
            return "running", 0, self._active
        for idx, item in enumerate(self._queue, start=1):
            if item.game_id == game_id and item.account_key == account_key:
                return "queued", idx, item
        return None

    def _start_entry_locked(self, entry: CloudTaskEntry, *, was_queued: bool) -> None:
        entry.started_at = time.monotonic()
        self._active = entry
        self._active_task = asyncio.create_task(self._run_entry(entry, was_queued=was_queued))

    async def enqueue(
        self,
        entry: CloudTaskEntry,
        *,
        wait_startup: bool = True,
        startup_timeout: float = 30.0,
    ) -> EnqueueResult:
        async with self._lock:
            dup = self._find_duplicate_locked(entry.game_id, entry.account_key)
            if dup is not None:
                kind, pos, existing = dup
                if kind == "running":
                    return EnqueueResult(
                        accepted=False,
                        status="already_running",
                        task_id=existing.task_id,
                        position=0,
                        reply=(
                            f"⏳ [{existing.game_label}] 账号【{existing.alias}】当前正在执行"
                            f"{existing.session_label}，请等待完成后再试。"
                        ),
                    )
                return EnqueueResult(
                    accepted=False,
                    status="already_queued",
                    task_id=existing.task_id,
                    position=pos,
                    reply=(
                        f"⏳ [{existing.game_label}] 账号【{existing.alias}】已在共享队列中等待"
                        f"（当前第 {pos} 位，任务 #{existing.task_id}），请勿重复提交。"
                    ),
                )

            self._seq += 1
            entry.task_id = self._seq
            entry.queued_at = time.monotonic()

            if self._active is None and not self._queue:
                self._start_entry_locked(entry, was_queued=False)
                started_immediately = True
                position = 0
                active_desc = ""
            else:
                self._queue.append(entry)
                started_immediately = False
                position = len(self._queue)
                active_desc = self._describe_active_locked()

        if not started_immediately:
            auto_tag = "[自动每日] " if entry.is_auto_daily else ""
            reply = (
                f"⏳ 当前共享队列正忙（正在执行：{active_desc}）。\n"
                f"📌 你的 {auto_tag}[{entry.game_label}] {entry.session_label}（{entry.alias}）"
                f"已加入排队，当前第 {position} 位（任务 #{entry.task_id}），轮到时将自动执行并通知你。"
            )
            return EnqueueResult(
                accepted=True,
                status="queued",
                task_id=entry.task_id,
                position=position,
                reply=reply,
            )

        if wait_startup:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(entry._started_event.wait(), timeout=startup_timeout)

        return EnqueueResult(
            accepted=True,
            status="started",
            task_id=entry.task_id,
            position=0,
            reply=entry._startup_payload,
        )

    def _describe_active_locked(self) -> str:
        active = self._active
        if active is None:
            return "空闲"
        auto_tag = "[自动每日]" if active.is_auto_daily else ""
        return f"[{active.game_label}] {auto_tag}{active.session_label}（{active.alias}）"

    async def _run_entry(self, entry: CloudTaskEntry, *, was_queued: bool) -> None:
        ctx = CloudTaskContext(self, entry, was_queued=was_queued)
        try:
            await entry.execute(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"[CloudQueue] 任务 #{entry.task_id} ({entry.game_label}) 执行异常: {exc}")
            err_msg = f"❌ [{entry.game_label}] {entry.session_label}（{entry.alias}）执行异常：{exc}"
            if not entry._startup_reported:
                await ctx.report_started(err_msg)
            else:
                await send_at_user(entry.send, entry.user_id, err_msg, logger_tag=entry.game_label)
        finally:
            if not entry._startup_reported:
                entry._startup_reported = True
                entry._started_event.set()
            entry.done_event.set()
            await self._on_entry_finished(entry)

    async def _on_entry_finished(self, entry: CloudTaskEntry) -> None:
        async with self._lock:
            if self._active is not entry:
                return
            self._active = None
            self._active_task = None
            if self._queue:
                next_entry = self._queue.popleft()
                self._start_entry_locked(next_entry, was_queued=True)

    async def stop_current(
        self,
        *,
        user_id: str,
        user_pm: int | None,
        game_id: str | None = None,
        advance_queue: bool = True,
    ) -> tuple[bool, str]:
        """Stop the currently running task (owner can force-interrupt ANY game/user)."""
        uid = str(user_id)
        owner = is_bot_owner(user_pm)

        async with self._lock:
            active = self._active
            active_task = self._active_task
            if active is None:
                return False, "ℹ️ 当前共享队列中没有正在执行的任务。"

            if game_id and active.game_id != game_id:
                return (
                    False,
                    f"ℹ️ 当前正在执行的是 [{active.game_label}] {active.session_label}（{active.alias}），"
                    "并非当前游戏任务，未予停止。\n"
                    "如需停止该任务，请使用对应游戏的停止指令或全局指令（如 cg强停）。",
                )

            if active.user_id != uid and not owner:
                return (
                    False,
                    f"⏳ 当前正在执行其他用户的 [{active.game_label}] {active.session_label}，"
                    "仅本人或 Bot 主人可停止。",
                )

            is_admin_interrupt = active.user_id != uid
            reason = "admin_interrupt" if is_admin_interrupt else "owner_stop"
            active.stop_reason = reason
            active.cancel_event.set()

            # Detach before awaiting abort/cancel so _on_entry_finished won't double-pump
            self._active = None
            self._active_task = None

        abort_note = ""
        if active.abort is not None:
            try:
                note = await active.abort(reason)
                if note:
                    abort_note = str(note)
            except Exception as exc:
                logger.warning(f"[CloudQueue] 中断回调异常 (#{active.task_id}): {exc}")

        if active_task is not None and not active_task.done():
            active_task.cancel()
            with suppress(asyncio.CancelledError):
                await active_task

        active.done_event.set()

        if is_admin_interrupt:
            await send_at_user(
                active.send,
                active.user_id,
                f"⚠️ 你的 [{active.game_label}] {active.session_label}（{active.alias}）已被管理员强制中断。",
                logger_tag=active.game_label,
            )

        next_note = ""
        if advance_queue:
            async with self._lock:
                if self._active is None and self._queue:
                    next_entry = self._queue.popleft()
                    self._start_entry_locked(next_entry, was_queued=True)
                    next_note = (
                        f"\n▶️ 已自动推进队列，开始执行：[{next_entry.game_label}] "
                        f"{next_entry.session_label}（{next_entry.alias}）。"
                    )

        if is_admin_interrupt:
            base = (
                f"⚡ 已强制中断 QQ {active.user_id} 的 [{active.game_label}] "
                f"{active.session_label}（{active.alias}）。"
            )
        else:
            base = f"⏹️ 已停止你的 [{active.game_label}] {active.session_label}（{active.alias}）。"

        extra = f"\n{abort_note}" if abort_note else ""
        return True, f"{base}{extra}{next_note}"

    async def cancel_queued(
        self,
        *,
        user_id: str,
        user_pm: int | None,
        selector: str | None = None,
        game_id: str | None = None,
    ) -> tuple[bool, str]:
        """Cancel queued task(s) owned by caller, or any queued task by index/#id for owner."""
        uid = str(user_id)
        owner = is_bot_owner(user_pm)
        query = (selector or "").strip()

        async with self._lock:
            if not self._queue:
                return False, "📭 当前共享队列中没有等待中的任务。"

            removed: list[CloudTaskEntry] = []
            if query:
                target_idx: int | None = None
                if query.startswith("#") and query[1:].isdigit():
                    tid = int(query[1:])
                    for idx, item in enumerate(self._queue):
                        if item.task_id == tid:
                            target_idx = idx
                            break
                elif query.isdigit():
                    idx = int(query) - 1
                    if 0 <= idx < len(self._queue):
                        target_idx = idx

                if target_idx is None:
                    return False, f"❌ 未在共享队列中找到排队任务「{query}」。"

                candidate = self._queue[target_idx]
                if game_id and candidate.game_id != game_id:
                    return (
                        False,
                        f"❌ 该排队项属于 [{candidate.game_label}]，请使用对应游戏或全局指令取消。",
                    )
                if candidate.user_id != uid and not owner:
                    return False, "❌ 仅允许取消自己的排队任务，或由 Bot 主人取消。"

                del self._queue[target_idx]
                removed.append(candidate)
            else:
                kept: deque[CloudTaskEntry] = deque()
                for item in self._queue:
                    match_user = item.user_id == uid
                    match_game = (game_id is None) or (item.game_id == game_id)
                    if match_user and match_game:
                        removed.append(item)
                    else:
                        kept.append(item)
                self._queue = kept

        if not removed:
            return False, "📭 共享队列中没有属于你的等待中任务。"

        for item in removed:
            item.stop_reason = "cancelled"
            item.cancel_event.set()
            item.done_event.set()
            if item.user_id != uid:
                await send_at_user(
                    item.send,
                    item.user_id,
                    f"⚠️ 你排队的 [{item.game_label}] {item.session_label}（{item.alias}）已被管理员移出队列。",
                    logger_tag=item.game_label,
                )

        if len(removed) == 1:
            it = removed[0]
            return True, f"✅ 已取消排队任务 #{it.task_id}：[{it.game_label}] {it.session_label}（{it.alias}）。"
        return True, f"✅ 已取消 {len(removed)} 个排队任务。"

    async def clear_queue(
        self,
        *,
        user_id: str,
        user_pm: int | None,
        stop_active: bool = False,
    ) -> str:
        """Owner-only: clear all pending tasks, optionally force-stopping the active task too."""
        if not is_bot_owner(user_pm):
            return "❌ 仅 Bot 主人可清空共享队列。"

        async with self._lock:
            dropped = list(self._queue)
            self._queue.clear()

        for item in dropped:
            item.stop_reason = "admin_clear"
            item.cancel_event.set()
            item.done_event.set()
            if item.user_id != str(user_id) and not item.is_auto_daily:
                await send_at_user(
                    item.send,
                    item.user_id,
                    f"⚠️ 管理员已清空云游戏共享队列，你排队的 [{item.game_label}] {item.session_label}（{item.alias}）已取消。",
                    logger_tag=item.game_label,
                )

        parts: list[str] = []
        if stop_active and self._active is not None:
            _, stop_msg = await self.stop_current(
                user_id=user_id,
                user_pm=user_pm,
                advance_queue=False,
            )
            parts.append(stop_msg)

        if dropped:
            parts.append(f"🧹 已清空共享队列中 {len(dropped)} 个等待任务。")
        elif not parts:
            parts.append("📭 当前共享队列本就为空。")
        return "\n".join(parts)

    async def skip_auto_daily_for_game(self, game_id: str, reason: str) -> int:
        """Remove remaining queued auto-daily entries for a single game (e.g. maintenance)."""
        async with self._lock:
            kept: deque[CloudTaskEntry] = deque()
            skipped: list[CloudTaskEntry] = []
            for item in self._queue:
                if item.game_id == game_id and item.is_auto_daily:
                    skipped.append(item)
                else:
                    kept.append(item)
            self._queue = kept

        for item in skipped:
            item.stop_reason = "maintenance_skip"
            item.cancel_event.set()
            item.done_event.set()
            await send_at_user(
                item.send,
                item.user_id,
                f"⚠️ [自动每日] [{item.game_label}] 检测到服务端维护（{reason}），已自动跳过账号【{item.alias}】的本次队列执行。",
                logger_tag=item.game_label,
            )
        return len(skipped)

    def is_occupied_by_other(self, user_id: str, user_pm: int | None, *, game_id: str | None = None) -> tuple[bool, str]:
        """Check whether readonly inspection (screenshot/logs) should be blocked."""
        if is_bot_owner(user_pm):
            return False, ""
        active = self._active
        if active is None:
            return False, ""
        if active.user_id == str(user_id):
            return False, ""
        if game_id and active.game_id != game_id:
            return False, ""
        return (
            True,
            f"⏳ 当前由其他用户正在执行 [{active.game_label}] {active.session_label}，请等待完成后再查看。",
        )

    async def shutdown(self, *, abort_timeout: float = 10.0) -> None:
        """Gracefully cancel pending and active cloud tasks on Core shutdown or plugin reload."""
        async with self._lock:
            dropped = list(self._queue)
            self._queue.clear()
            active = self._active
            active_task = self._active_task
            self._active = None
            self._active_task = None

        for item in dropped:
            item.stop_reason = "shutdown"
            item.cancel_event.set()
            item.done_event.set()

        if active is not None:
            active.stop_reason = "shutdown"
            active.cancel_event.set()
            if active.abort is not None:
                with suppress(Exception):
                    await asyncio.wait_for(active.abort("shutdown"), timeout=abort_timeout)
            if active_task is not None and not active_task.done():
                active_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await active_task
            active.done_event.set()

    def format_queue_text(
        self,
        *,
        cmd_prefix: str = "cg",
        viewer_user_id: str | None = None,
        is_owner: bool = False,
    ) -> str:
        def _display_qq(target_uid: str) -> str:
            if is_owner or (viewer_user_id is not None and str(target_uid) == str(viewer_user_id)):
                return str(target_uid)
            return mask_user_id(target_uid)

        active = self._active
        pending = list(self._queue)
        lines = ["🎮 云游戏全局共享队列状态"]
        if active is not None:
            elapsed = format_duration(time.monotonic() - (active.started_at or active.queued_at))
            auto_tag = "[自动每日]" if active.is_auto_daily else ""
            lines.append(
                f"▶️ 正在执行：#{active.task_id} [{active.game_label}] {auto_tag}{active.session_label}"
                f" | 账号：{active.alias} | QQ {_display_qq(active.user_id)} | 已运行 {elapsed}"
            )
        else:
            lines.append("🟢 当前状态：空闲（无运行中任务）")

        if pending:
            lines.append(f"📋 等待队列（共 {len(pending)} 项）：")
            for idx, item in enumerate(pending, start=1):
                auto_tag = "[自动每日]" if item.is_auto_daily else ""
                lines.append(
                    f"{idx}. #{item.task_id} [{item.game_label}] {auto_tag}{item.session_label}"
                    f" | 账号：{item.alias} | QQ {_display_qq(item.user_id)}"
                )
            lines.append(f"💡 发送 {cmd_prefix}取消[序号] 可取消排队，主人发送 {cmd_prefix}强停 可中断当前任务。")
        else:
            lines.append("📋 等待队列：空")
        return "\n".join(lines)


GLOBAL_COORDINATOR = CloudTaskCoordinator()
