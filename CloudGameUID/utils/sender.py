from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
import re
from typing import Any

from gsuid_core.logger import logger

try:
    from gsuid_core.segment import MessageSegment
except ImportError:  # pragma: no cover
    MessageSegment = None  # type: ignore[assignment]

SendFunc = Callable[[Any], Awaitable[Any]]

_INVALID_CHARS_RE = re.compile(r'[\\/:*?"<>|\s]+')


def is_bot_owner(user_pm: int | None) -> bool:
    return isinstance(user_pm, int) and user_pm <= 1


def mask_user_id(user_id: str) -> str:
    """Mask a user ID for non-owner public display (e.g. 123456789 -> 12***89)."""
    raw = str(user_id or "").strip()
    if len(raw) <= 4:
        return "***"
    if len(raw) <= 6:
        return f"{raw[0]}***{raw[-1]}"
    return f"{raw[:2]}***{raw[-2:]}"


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


def build_command_regex(
    triggers: Sequence[str],
    subcommands: Sequence[str],
    *,
    allow_bare_triggers: Sequence[str] = (),
    exclude_subcommands: Sequence[str] = (),
) -> str:
    """Compile a narrow, anchored regex matching only configured trigger + subcommand combinations.

    Never matches arbitrary chat text (avoiding global `^[\\s\\S]+$` traps that block AI Core).
    If `exclude_subcommands` is provided, negative lookaheads prevent shorter prefixes in
    `subcommands` from shadowing longer subcommands belonging to another SV.
    """
    clean_triggers = list(dict.fromkeys(t.strip() for t in triggers if t and t.strip()))
    bare_set = {t.strip().lower() for t in allow_bare_triggers if t and t.strip()}
    excluded = [e.strip() for e in exclude_subcommands if e and e.strip()]

    sub_list = sorted(
        {s.strip() for s in subcommands if s and s.strip()},
        key=len,
        reverse=True,
    )
    ascii_subs = [s for s in sub_list if s.isascii()]
    non_ascii_subs = [s for s in sub_list if not s.isascii()]

    def _sub_pattern(items: list[str]) -> str:
        parts: list[str] = []
        for item in items:
            escaped = re.escape(item)
            low_item = item.lower()
            block_suffixes = sorted(
                {
                    e[len(item) :]
                    for e in excluded
                    if len(e) > len(item) and e.lower().startswith(low_item)
                },
                key=len,
                reverse=True,
            )
            neg_lookahead = (
                f"(?!{'|'.join(re.escape(suf) for suf in block_suffixes)})"
                if block_suffixes
                else ""
            )
            if item.isascii():
                parts.append(f"{escaped}{neg_lookahead}(?![A-Za-z0-9])")
            else:
                parts.append(f"{escaped}{neg_lookahead}")
        return "|".join(parts)

    all_sub_pat = _sub_pattern(sub_list)
    non_ascii_pat = _sub_pattern(non_ascii_subs)
    ascii_pat = _sub_pattern(ascii_subs)

    branches: list[str] = []
    for trig in clean_triggers:
        esc_trig = re.escape(trig)
        allow_bare = trig.lower() in bare_set
        sub_branches: list[str] = []
        if allow_bare:
            sub_branches.append(r"\s*")
        if trig.isascii():
            # ASCII trigger: require whitespace before ASCII subcommands, allow spaceless Chinese subcommands
            if non_ascii_pat:
                sub_branches.append(rf"\s*(?:{non_ascii_pat})[\s\S]*")
            if ascii_pat:
                sub_branches.append(rf"\s+(?:{ascii_pat})[\s\S]*")
        elif all_sub_pat:
            sub_branches.append(rf"\s*(?:{all_sub_pat})[\s\S]*")

        if sub_branches:
            branches.append(f"(?:{esc_trig}(?:{'|'.join(sub_branches)}))")

    if not branches:
        return r"(?!)"
    return rf"(?i)^\s*(?P<raw>(?:{'|'.join(branches)}))$"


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
    """Build a resilient background sender: try bot.send first, then matched active WS bot."""
    raw_bot_id = getattr(ev, "bot_id", None)
    raw_bot_self_id = getattr(ev, "bot_self_id", None)
    raw_ws_bot_id = getattr(ev, "WS_BOT_ID", None)
    bot_id = str(raw_bot_id).strip() if isinstance(raw_bot_id, str) and raw_bot_id.strip() else ""
    bot_self_id = (
        str(raw_bot_self_id).strip()
        if isinstance(raw_bot_self_id, str) and raw_bot_self_id.strip()
        else ""
    )
    ws_bot_id = (
        str(raw_ws_bot_id).strip() if isinstance(raw_ws_bot_id, str) and raw_ws_bot_id.strip() else ""
    )
    user_type = str(getattr(ev, "user_type", "group") or "group")
    raw_group_id = getattr(ev, "group_id", None)
    group_id = str(raw_group_id).strip() if raw_group_id else None
    user_id = str(getattr(ev, "user_id", "") or "").strip()
    is_group = user_type == "group" or bool(group_id)
    target_id = group_id if is_group else user_id

    async def _send(payload: Any) -> Any:
        try:
            return await bot.send(payload)
        except Exception as primary_exc:
            logger.warning(f"[{logger_tag}] bot.send 发送失败，尝试回退已匹配的 active_bot 推送: {primary_exc}")
            try:
                from gsuid_core.gss import gss

                active = None
                for key in (ws_bot_id, bot_id, bot_self_id):
                    if key and key in gss.active_bot:
                        active = gss.active_bot[key]
                        break
                if active is not None and target_id and bot_id and bot_self_id:
                    return await active.target_send(
                        payload,
                        "group" if is_group else "direct",
                        target_id,
                        bot_id,
                        bot_self_id,
                    )
            except Exception as fallback_exc:
                logger.warning(f"[{logger_tag}] active_bot 回退推送失败: {fallback_exc}")
            raise

    return SessionSender(
        _send,
        user_id=user_id,
        is_group=is_group,
        bot_id=bot_id,
        group_id=group_id,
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
