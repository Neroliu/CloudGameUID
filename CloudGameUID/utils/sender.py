from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
import re
from types import SimpleNamespace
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


def _clean_opt_str(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip()


_CHANNEL_SOURCE_FIELDS = (
    "user_id",
    "user_type",
    "group_id",
    "bot_id",
    "bot_self_id",
    "msg_id",
    "WS_BOT_ID",
    "unified_msg_origin",
    "group_name",
)


def channel_source_from_event(ev: Any) -> dict[str, str]:
    """把 QQ 事件里推送所需的会话字段提取为可持久化的字典。"""
    if ev is None:
        return {}
    if isinstance(ev, dict):
        return {key: _clean_opt_str(ev.get(key)) for key in _CHANNEL_SOURCE_FIELDS}
    return {key: _clean_opt_str(getattr(ev, key, "")) for key in _CHANNEL_SOURCE_FIELDS}


def channel_source_to_event(source: Any) -> Any | None:
    """把保存的会话渠道字典还原成 upsert 订阅可用的事件对象。"""
    if source is None:
        return None
    if not isinstance(source, dict):
        return source
    data = {key: _clean_opt_str(source.get(key)) for key in _CHANNEL_SOURCE_FIELDS}
    if not data["user_id"] and not data["unified_msg_origin"]:
        return None
    return SimpleNamespace(**data)


def private_channel_source(source: Any, user_id: str = "") -> dict[str, str]:
    """根据来源渠道推导私聊推送目标（标准私聊 UMO: platform:FriendMessage:user_id）。"""
    data = channel_source_from_event(source)
    uid = _clean_opt_str(user_id) or data.get("user_id", "")
    umo = data.get("unified_msg_origin", "")
    data["user_id"] = uid
    data["user_type"] = "direct"
    data["group_id"] = ""
    if any(anchor in umo for anchor in (":FriendMessage:", ":PrivateMessage:")):
        return data
    platform = ""
    for anchor in (":GroupMessage:", ":GuildMessage:", ":PrivateMessage:", ":FriendMessage:"):
        idx = umo.find(anchor)
        if idx > 0:
            platform = umo[:idx]
            break
    if not platform:
        parts = umo.split(":")
        if len(parts) >= 3:
            platform = parts[0]
    if not platform:
        platform = _clean_opt_str(data.get("WS_BOT_ID")) or _clean_opt_str(data.get("bot_id"))
    if platform and uid:
        data["unified_msg_origin"] = f"{platform}:FriendMessage:{uid}"
    return data


def _get_active_bots() -> dict[str, Any]:
    try:
        from gsuid_core.gss import gss

        active = getattr(gss, "active_bot", None)
        return dict(active) if isinstance(active, dict) else {}
    except Exception:
        return {}


def _pick_active_bot(
    active_bots: Mapping[str, Any],
    *,
    ws_bot_id: str,
    bot_id: str,
    bot_self_id: str,
) -> Any | None:
    if not active_bots:
        return None
    for key in (ws_bot_id, bot_id, bot_self_id):
        if key and key in active_bots:
            return active_bots[key]
    if bot_id:
        for bot_obj in active_bots.values():
            if _clean_opt_str(getattr(bot_obj, "bot_id", None)) == bot_id:
                return bot_obj
    if len(active_bots) == 1:
        return next(iter(active_bots.values()))
    return None


def _is_valid_group_sub(row: Any) -> bool:
    user_type = _clean_opt_str(getattr(row, "user_type", None)).lower()
    group_id = _clean_opt_str(getattr(row, "group_id", None))
    return user_type != "direct" and bool(group_id)


def select_best_subscribe_row(
    rows: Sequence[Any],
    *,
    active_bots: Mapping[str, Any] | None = None,
    preferred_alias: str = "",
) -> Any | None:
    """Pick the best Subscribe row: active WS_BOT_ID > matching alias > group > newest id."""
    if not rows:
        return None
    bots = _get_active_bots() if active_bots is None else active_bots
    alias_clean = preferred_alias.strip().lower()

    def _score(item: tuple[int, Any]) -> tuple[int, int, int, int, int]:
        idx, row = item
        ws_bot_id = _clean_opt_str(getattr(row, "WS_BOT_ID", None))
        bot_id = _clean_opt_str(getattr(row, "bot_id", None))
        bot_self_id = _clean_opt_str(getattr(row, "bot_self_id", None))
        if ws_bot_id and ws_bot_id in bots:
            active_score = 2
        elif (
            (bot_id and bot_id in bots)
            or (bot_self_id and bot_self_id in bots)
            or (
                bot_id
                and any(
                    _clean_opt_str(getattr(bot_obj, "bot_id", None)) == bot_id
                    for bot_obj in bots.values()
                )
            )
        ):
            active_score = 1
        else:
            active_score = 0

        alias_score = 0
        if alias_clean:
            extra_msg = _clean_opt_str(getattr(row, "extra_message", None)).lower()
            if extra_msg == alias_clean or extra_msg.endswith(f":{alias_clean}"):
                alias_score = 1

        group_score = 1 if _is_valid_group_sub(row) else 0
        raw_id = getattr(row, "id", None)
        row_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else -1
        return (active_score, alias_score, group_score, row_id, idx)

    return max(enumerate(rows), key=_score)[1]


async def _deduplicate_subscribe_rows(
    existing: Sequence[Any],
    keeper: Any,
    *,
    sub_name: str,
    uid: str,
    subscribe_model: Any,
    logger_tag: str,
) -> bool:
    """Delete stale duplicate Subscribe rows for (sub_name, uid), keeping `keeper`."""
    if len(existing) <= 1:
        return True
    delete_row = getattr(subscribe_model, "delete_row", None)
    if not callable(delete_row):
        return False

    keeper_id = getattr(keeper, "id", None)
    all_have_distinct_ids = isinstance(keeper_id, int) and not isinstance(keeper_id, bool)
    seen_ids = {keeper_id} if all_have_distinct_ids else set()
    dup_ids: list[int] = []
    for row in existing:
        if row is keeper:
            continue
        rid = getattr(row, "id", None)
        if isinstance(rid, int) and not isinstance(rid, bool) and rid not in seen_ids:
            seen_ids.add(rid)
            dup_ids.append(rid)
        else:
            all_have_distinct_ids = False

    if all_have_distinct_ids and dup_ids:
        deleted_count = 0
        for rid in dup_ids:
            with suppress(Exception):
                await delete_row(id=rid)
                deleted_count += 1
        if deleted_count > 0:
            logger.info(
                f"[{logger_tag}] 已清理 {deleted_count} 条重复的自动每日推送订阅({sub_name}, 保留 id={keeper_id})"
            )
        return deleted_count == len(dup_ids)

    keeper_ws = getattr(keeper, "WS_BOT_ID", None)
    deleted_any = False
    for row in existing:
        if row is keeper:
            continue
        row_ws = getattr(row, "WS_BOT_ID", None)
        if row_ws != keeper_ws:
            with suppress(Exception):
                await delete_row(task_name=sub_name, uid=uid, WS_BOT_ID=row_ws)
                deleted_any = True
    return deleted_any


async def upsert_auto_daily_subscribe(
    ev: Any,
    *,
    sub_name: str,
    uid: str,
    extra_message: str,
    gs_subscribe: Any,
    subscribe_model: Any,
    logger_tag: str = "CloudGame",
    force_channel: bool = False,
) -> str:
    """Create or safely update an auto-daily Subscribe record without clobbering group or WS_BOT_ID.

    Returns the resolved push target label: ``当前群聊`` / ``沿用原群聊`` / ``私聊``；
    保存失败时返回空字符串并记录 warning，调用方不应把它当作成功标签展示。
    """
    ev_user_id = _clean_opt_str(getattr(ev, "user_id", None))
    ev_bot_id = _clean_opt_str(getattr(ev, "bot_id", None))
    ev_bot_self_id = _clean_opt_str(getattr(ev, "bot_self_id", None))
    ev_ws_bot_id = _clean_opt_str(getattr(ev, "WS_BOT_ID", None))
    ev_msg_id = _clean_opt_str(getattr(ev, "msg_id", None))
    ev_user_type = _clean_opt_str(getattr(ev, "user_type", None))
    ev_group_id = _clean_opt_str(getattr(ev, "group_id", None))
    ev_is_group = (
        ev_user_type.lower() != "direct"
        and (ev_user_type.lower() in ("group", "channel", "sub_channel") or bool(ev_group_id))
        and bool(ev_group_id)
    )
    fallback_label = "当前群聊" if ev_is_group else "私聊"

    try:
        existing_raw = await gs_subscribe.get_subscribe(sub_name, uid=uid)
        existing = list(existing_raw) if existing_raw else []
        if not existing:
            await gs_subscribe.add_subscribe(
                "single",
                sub_name,
                ev,
                extra_message=extra_message,
                uid=uid,
            )
            return fallback_label

        active_bots = _get_active_bots()
        best_existing = select_best_subscribe_row(existing, active_bots=active_bots)
        assert best_existing is not None

        if ev_is_group:
            keeper = best_existing
            target_user_type = (
                ev_user_type
                if ev_user_type.lower() in ("group", "channel", "sub_channel")
                else "group"
            )
            target_group_id: str | None = ev_group_id
            push_target = "当前群聊"
        elif force_channel:
            keeper = best_existing
            target_user_type = "direct"
            target_group_id = None
            push_target = "私聊"
        else:
            group_rows = [row for row in existing if _is_valid_group_sub(row)]
            preserved_group = (
                select_best_subscribe_row(group_rows, active_bots=active_bots)
                if group_rows
                else None
            )
            if preserved_group is not None:
                keeper = preserved_group
                target_user_type = _clean_opt_str(getattr(preserved_group, "user_type", None)) or "group"
                target_group_id = _clean_opt_str(getattr(preserved_group, "group_id", None))
                push_target = "沿用原群聊"
            else:
                keeper = best_existing
                target_user_type = "direct"
                target_group_id = None
                push_target = "私聊"

        best_ws_from_existing = _clean_opt_str(getattr(best_existing, "WS_BOT_ID", None))
        keeper_ws = _clean_opt_str(getattr(keeper, "WS_BOT_ID", None))
        if ev_ws_bot_id:
            resolved_ws = ev_ws_bot_id
        elif best_ws_from_existing and best_ws_from_existing in active_bots:
            resolved_ws = best_ws_from_existing
        else:
            resolved_ws = keeper_ws or best_ws_from_existing

        resolved_user_id = ev_user_id or _clean_opt_str(getattr(keeper, "user_id", None))
        resolved_bot_id = ev_bot_id or _clean_opt_str(getattr(keeper, "bot_id", None))
        resolved_bot_self_id = ev_bot_self_id or _clean_opt_str(getattr(keeper, "bot_self_id", None))
        resolved_msg_id = ev_msg_id or _clean_opt_str(getattr(keeper, "msg_id", None))

        update_data: dict[str, Any] = {
            "user_type": target_user_type,
            "group_id": target_group_id,
            "extra_message": extra_message,
        }
        if resolved_user_id:
            update_data["user_id"] = resolved_user_id
        if resolved_bot_id:
            update_data["bot_id"] = resolved_bot_id
        if resolved_bot_self_id:
            update_data["bot_self_id"] = resolved_bot_self_id
        if resolved_ws:
            update_data["WS_BOT_ID"] = resolved_ws
        if resolved_msg_id:
            update_data["msg_id"] = resolved_msg_id

        deduped = await _deduplicate_subscribe_rows(
            existing,
            keeper,
            sub_name=sub_name,
            uid=uid,
            subscribe_model=subscribe_model,
            logger_tag=logger_tag,
        )

        keeper_id = getattr(keeper, "id", None)
        if len(existing) > 1 and not deduped and isinstance(keeper_id, int) and not isinstance(keeper_id, bool):
            select_data: dict[str, Any] = {"id": keeper_id}
        else:
            select_data = {"task_name": sub_name, "uid": uid}

        await subscribe_model.update_data_by_data(select_data, update_data)
        return push_target
    except Exception as exc:
        logger.warning(f"[{logger_tag}] 保存自动每日推送订阅失败({uid}): {exc}")
        return ""


async def migrate_auto_daily_subscribe(
    *,
    old_sub_name: str,
    old_uid: str,
    new_sub_name: str,
    new_uid: str,
    extra_message: str,
    gs_subscribe: Any,
    subscribe_model: Any,
    logger_tag: str = "CloudGame",
) -> bool:
    """Migrate an existing auto-daily Subscribe record when account_tag rotates on relogin."""
    if not old_uid or not new_uid or (old_sub_name == new_sub_name and old_uid == new_uid):
        return False
    try:
        old_raw = await gs_subscribe.get_subscribe(old_sub_name, uid=old_uid)
        old_rows = list(old_raw) if old_raw else []
        if not old_rows:
            return False

        new_raw = await gs_subscribe.get_subscribe(new_sub_name, uid=new_uid)
        new_rows = list(new_raw) if new_raw else []
        if new_rows:
            delete_row = getattr(subscribe_model, "delete_row", None)
            if callable(delete_row):
                with suppress(Exception):
                    await delete_row(task_name=old_sub_name, uid=old_uid)
            logger.info(
                f"[{logger_tag}] 目标账号自动每日订阅已存在，已清理旧标签订阅: {old_uid} -> {new_uid}"
            )
            return True

        active_bots = _get_active_bots()
        keeper = select_best_subscribe_row(old_rows, active_bots=active_bots)
        assert keeper is not None
        await _deduplicate_subscribe_rows(
            old_rows,
            keeper,
            sub_name=old_sub_name,
            uid=old_uid,
            subscribe_model=subscribe_model,
            logger_tag=logger_tag,
        )

        await subscribe_model.update_data_by_data(
            {"task_name": old_sub_name, "uid": old_uid},
            {
                "task_name": new_sub_name,
                "uid": new_uid,
                "extra_message": extra_message,
            },
        )
        logger.info(f"[{logger_tag}] 已迁移自动每日推送订阅: {old_uid} -> {new_uid}")
        return True
    except Exception as exc:
        logger.warning(f"[{logger_tag}] 迁移自动每日推送订阅失败({old_uid} -> {new_uid}): {exc}")
        return False


async def resolve_auto_daily_subscribe_sender(
    *,
    sub_name: str,
    uid: str,
    user_id: str,
    game_task_prefix: str,
    gs_subscribe: Any,
    subscribe_model: Any,
    logger_tag: str = "CloudGame",
    account_alias: str = "",
) -> SessionSender | None:
    """Resolve the best auto-daily Subscribe sender with active-bot preference and same-game fallback."""
    active_bots = _get_active_bots()
    clean_user_id = _clean_opt_str(user_id)
    try:
        subs_raw = await gs_subscribe.get_subscribe(sub_name, uid=uid)
        subs = list(subs_raw) if subs_raw else []
        if subs:
            best = select_best_subscribe_row(subs, active_bots=active_bots)
            if best is not None:
                return make_subscribe_sender(best, logger_tag=logger_tag)

        if clean_user_id and game_task_prefix:
            candidate_rows: list[Any] = []
            select_rows = getattr(subscribe_model, "select_rows", None)
            get_all_data = getattr(subscribe_model, "get_all_data", None)
            if callable(select_rows):
                rows = await select_rows(user_id=clean_user_id)
                candidate_rows = list(rows) if rows else []
            elif callable(get_all_data):
                rows = await get_all_data()
                candidate_rows = [
                    r
                    for r in (rows or [])
                    if _clean_opt_str(getattr(r, "user_id", None)) == clean_user_id
                ]

            same_game = [
                r
                for r in candidate_rows
                if _clean_opt_str(getattr(r, "user_id", None)) == clean_user_id
                and _clean_opt_str(getattr(r, "task_name", None)).startswith(game_task_prefix)
            ]
            if same_game:
                best_fallback = select_best_subscribe_row(
                    same_game,
                    active_bots=active_bots,
                    preferred_alias=account_alias,
                )
                if best_fallback is not None:
                    logger.info(
                        f"[{logger_tag}] 未找到精确自动每日订阅({uid})，"
                        f"已回退同游戏订阅(user={clean_user_id}, fallback_uid={getattr(best_fallback, 'uid', None)})"
                    )
                    return make_subscribe_sender(best_fallback, logger_tag=logger_tag)

        logger.warning(
            f"[{logger_tag}] 未找到自动每日推送订阅记录(user={clean_user_id or '-'}, uid={uid}, task={sub_name})，"
            f"本次自动每日开始/完成通知将无法推送，请重新发送「开启自动每日」。"
        )
    except Exception as exc:
        logger.warning(f"[{logger_tag}] 读取自动每日推送订阅失败({uid}): {exc}")
    return None


def make_subscribe_sender(sub: Any, *, logger_tag: str = "CloudGame") -> SessionSender:
    """Wrap a gsuid_core Subscribe entry with @mention metadata and active_bot fallback."""
    user_id = _clean_opt_str(getattr(sub, "user_id", None))
    raw_user_type = _clean_opt_str(getattr(sub, "user_type", None)) or "group"
    group_id = _clean_opt_str(getattr(sub, "group_id", None)) or None
    bot_id = _clean_opt_str(getattr(sub, "bot_id", None))
    bot_self_id = _clean_opt_str(getattr(sub, "bot_self_id", None))
    ws_bot_id = _clean_opt_str(getattr(sub, "WS_BOT_ID", None))

    if raw_user_type.lower() == "direct":
        is_group = False
        target_type = "direct"
        target_id = user_id
    elif group_id:
        is_group = True
        low_type = raw_user_type.lower()
        target_type = low_type if low_type in ("group", "channel", "sub_channel") else "group"
        target_id = group_id
    else:
        is_group = raw_user_type.lower() == "group"
        target_type = "direct"
        target_id = user_id

    async def _send(payload: Any) -> Any:
        primary_exc: Exception | None = None
        result: Any = None
        try:
            result = await sub.send(payload)
            if result != -1:
                return result
        except Exception as exc:
            primary_exc = exc

        reason = f"异常: {primary_exc}" if primary_exc is not None else "返回 -1"
        logger.warning(
            f"[{logger_tag}] Subscribe.send 推送失败({reason})，"
            f"尝试回退 active_bot 推送(ws_bot_id={ws_bot_id or '-'}, bot_id={bot_id or '-'}, "
            f"target_type={target_type}, target_id={target_id or '-'})"
        )
        try:
            active_bots = _get_active_bots()
            active = _pick_active_bot(
                active_bots,
                ws_bot_id=ws_bot_id,
                bot_id=bot_id,
                bot_self_id=bot_self_id,
            )
            eff_bot_id = bot_id or _clean_opt_str(getattr(active, "bot_id", None))
            if active is not None and target_id and eff_bot_id:
                return await active.target_send(
                    payload,
                    target_type,
                    target_id,
                    eff_bot_id,
                    bot_self_id,
                )
            logger.warning(
                f"[{logger_tag}] active_bot 回退推送跳过：未找到可用活跃连接或目标缺失"
                f"(active_bots={list(active_bots.keys())}, target_id={target_id or '-'}, bot_id={eff_bot_id or '-'})"
            )
        except Exception as fallback_exc:
            logger.warning(f"[{logger_tag}] Subscribe active_bot 回退推送失败: {fallback_exc}")

        if primary_exc is not None:
            raise primary_exc
        return result

    return SessionSender(
        _send,
        user_id=user_id,
        is_group=is_group,
        bot_id=bot_id,
        group_id=group_id if is_group else None,
    )
