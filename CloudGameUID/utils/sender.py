from __future__ import annotations

from collections.abc import Awaitable, Callable
import re
from typing import Any

from gsuid_core.logger import logger

try:
    from gsuid_core.segment import MessageSegment
except Exception:  # pragma: no cover
    MessageSegment = None  # type: ignore[assignment]

SendFunc = Callable[[Any], Awaitable[Any]]

_INVALID_CHARS_RE = re.compile(r'[\\/:*?"<>|\s]+')


def is_bot_owner(user_pm: int | None) -> bool:
    return isinstance(user_pm, int) and user_pm <= 1


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}小时{minutes}分{secs}秒"
    if minutes:
        return f"{minutes}分{secs}秒"
    return f"{secs}秒"


def sanitize_token(value: str, fallback: str = "user", max_len: int = 32) -> str:
    cleaned = _INVALID_CHARS_RE.sub("_", value.strip()).strip("_.")
    return cleaned[:max_len] or fallback


class SessionSender:
    """Callable async sender carrying target metadata for @mention & fallback push."""

    def __init__(
        self,
        func: SendFunc,
        *,
        user_id: str = "",
        is_group: bool = False,
        bot_id: str = "",
        group_id: str | None = None,
    ) -> None:
        self._func = func
        self.user_id = str(user_id)
        self.is_group = bool(is_group)
        self.bot_id = str(bot_id)
        self.group_id = group_id

    async def __call__(self, payload: Any) -> Any:
        return await self._func(payload)


def build_at_payload(user_id: str, text: str, *, include_at: bool = True) -> Any:
    """Prefix text with MessageSegment.at(user_id) when in group chat."""
    uid = str(user_id or "").strip()
    if not include_at or not uid:
        return text
    if MessageSegment is not None:
        return [MessageSegment.at(uid), MessageSegment.text(f"\n{text}")]
    return f"@{uid}\n{text}"


async def safe_send(
    send: SendFunc | None,
    payload: Any,
    *,
    logger_tag: str = "CloudGame",
) -> None:
    if send is None:
        return
    try:
        await send(payload)
    except Exception as exc:
        logger.warning(f"[{logger_tag}] 主动推送消息失败: {exc}")


async def send_at_user(
    send: SendFunc | None,
    user_id: str,
    text: str,
    *,
    logger_tag: str = "CloudGame",
    force_at: bool | None = None,
) -> None:
    """Send text notification and @mention the user in group chats."""
    if send is None:
        return
    if force_at is not None:
        include_at = force_at
    else:
        include_at = bool(getattr(send, "is_group", True))
    payload = build_at_payload(user_id, text, include_at=include_at)
    await safe_send(send, payload, logger_tag=logger_tag)


def make_session_sender(bot: Any, ev: Any, *, logger_tag: str = "CloudGame") -> SessionSender:
    """Build a resilient background sender: try bot.send first, fallback to active WS bot."""
    bot_id = getattr(ev, "bot_id", None)
    bot_self_id = getattr(ev, "bot_self_id", None)
    ws_bot_id = getattr(ev, "WS_BOT_ID", None)
    user_type = getattr(ev, "user_type", "group")
    group_id = getattr(ev, "group_id", None)
    user_id = str(getattr(ev, "user_id", "") or "")
    is_group = user_type == "group" or bool(group_id)
    target_id = group_id if is_group else user_id

    async def _send(payload: Any) -> Any:
        try:
            return await bot.send(payload)
        except Exception as primary_exc:
            logger.warning(f"[{logger_tag}] bot.send 发送失败，尝试回退 active_bot 推送: {primary_exc}")
            try:
                from gsuid_core.gss import gss  # noqa: PLC0415

                active = None
                for key in (ws_bot_id, bot_id, bot_self_id):
                    if key and key in gss.active_bot:
                        active = gss.active_bot[key]
                        break
                if active is None and len(gss.active_bot) == 1:
                    active = next(iter(gss.active_bot.values()))
                if active is not None and target_id:
                    return await active.target_send(
                        payload,
                        "group" if is_group else "direct",
                        target_id,
                        bot_id,
                        bot_self_id,
                    )
            except Exception as fallback_exc:
                logger.warning(f"[{logger_tag}] active_bot 回退推送失败: {fallback_exc}")
            raise primary_exc

    return SessionSender(
        _send,
        user_id=user_id,
        is_group=is_group,
        bot_id=str(bot_id or ""),
        group_id=str(group_id) if group_id else None,
    )


def make_subscribe_sender(sub: Any) -> SessionSender:
    """Wrap a gsuid_core Subscribe entry so group @mention metadata is preserved."""
    user_id = str(getattr(sub, "user_id", "") or "")
    user_type = str(getattr(sub, "user_type", "group") or "group")
    group_id = getattr(sub, "group_id", None)
    is_group = user_type == "group" or bool(group_id)
    return SessionSender(
        sub.send,
        user_id=user_id,
        is_group=is_group,
        bot_id=str(getattr(sub, "bot_id", "") or ""),
        group_id=str(group_id) if group_id else None,
    )
