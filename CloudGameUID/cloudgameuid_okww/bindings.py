from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
from pathlib import Path
import threading
from typing import Any

from ..utils.sender import sanitize_token


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def build_account_tag(user_id: str, alias: str) -> str:
    safe_uid = sanitize_token(str(user_id), "qq")
    safe_alias = sanitize_token(alias, "default")
    return f"okww_{safe_uid}_{safe_alias}"


@dataclass(slots=True)
class OKWWBoundAccount:
    alias: str
    account_tag: str
    bound_at: str
    last_login_at: str
    session_valid: bool = False
    auto_daily: bool = False
    auto_daily_order: int = 0
    tasks: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OKWWBoundAccount | None:
        alias = str(raw.get("alias") or "").strip()
        account_tag = str(raw.get("account_tag") or "").strip()
        if not alias or not account_tag:
            return None
        bound_at = str(raw.get("bound_at") or "")
        last_login_at = str(raw.get("last_login_at") or bound_at)
        raw_valid = raw.get("session_valid")
        session_valid = bool(raw_valid) if isinstance(raw_valid, bool) else bool(last_login_at)
        auto_daily = bool(raw.get("auto_daily", False))
        raw_order = raw.get("auto_daily_order", 0)
        auto_daily_order = int(raw_order) if isinstance(raw_order, int) else 0
        raw_tasks = raw.get("tasks")
        tasks = (
            [str(t).strip() for t in raw_tasks if str(t).strip()]
            if isinstance(raw_tasks, list)
            else []
        )
        return cls(
            alias=alias,
            account_tag=account_tag,
            bound_at=bound_at,
            last_login_at=last_login_at,
            session_valid=session_valid,
            auto_daily=auto_daily,
            auto_daily_order=auto_daily_order,
            tasks=tasks,
        )


class OKWWBindingStore:
    """Thread-safe JSON persistence mapping QQ users to OK-WW cloud account tags."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def _read_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"users": {}, "queue_seq": 0}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"users": {}, "queue_seq": 0}
        if not isinstance(payload, dict) or not isinstance(payload.get("users"), dict):
            return {"users": {}, "queue_seq": 0}
        if not isinstance(payload.get("queue_seq"), int):
            payload["queue_seq"] = 0
        return payload

    def _write_raw(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(f"{self.path.suffix}.tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(self.path)

    def _parse_user_entry(self, entry: Any) -> tuple[list[OKWWBoundAccount], str]:
        if not isinstance(entry, dict):
            return [], ""
        raw_accounts = entry.get("accounts")
        accounts: list[OKWWBoundAccount] = []
        if isinstance(raw_accounts, list):
            for item in raw_accounts:
                if isinstance(item, dict):
                    account = OKWWBoundAccount.from_dict(item)
                    if account is not None:
                        accounts.append(account)
        active_alias = str(entry.get("active_alias") or "").strip()
        aliases = {acc.alias for acc in accounts}
        if active_alias not in aliases:
            active_alias = accounts[0].alias if accounts else ""
        return accounts, active_alias

    @staticmethod
    def _resolve_in_accounts(
        accounts: list[OKWWBoundAccount],
        active_alias: str,
        selector: str | None = None,
    ) -> OKWWBoundAccount | None:
        if not accounts:
            return None
        if selector is None or not selector.strip():
            for account in accounts:
                if account.alias == active_alias:
                    return account
            return accounts[0]

        query = selector.strip()
        if query.isdigit():
            index = int(query) - 1
            if 0 <= index < len(accounts):
                return accounts[index]

        query_lower = query.lower()
        for account in accounts:
            if account.alias.lower() == query_lower or account.account_tag.lower() == query_lower:
                return account
        return None

    def list_accounts(self, user_id: str) -> tuple[list[OKWWBoundAccount], str]:
        key = str(user_id)
        with self._lock:
            payload = self._read_raw()
            return self._parse_user_entry(payload["users"].get(key))

    def get_active_account(self, user_id: str) -> OKWWBoundAccount | None:
        accounts, active_alias = self.list_accounts(user_id)
        for account in accounts:
            if account.alias == active_alias:
                return account
        return accounts[0] if accounts else None

    def resolve_account(
        self,
        user_id: str,
        selector: str | None = None,
    ) -> OKWWBoundAccount | None:
        accounts, active_alias = self.list_accounts(user_id)
        return self._resolve_in_accounts(accounts, active_alias, selector)

    def allocate_alias_and_tag(
        self,
        user_id: str,
        requested_alias: str | None = None,
    ) -> tuple[str, str]:
        accounts, _ = self.list_accounts(user_id)
        existing_by_lower = {acc.alias.lower(): acc for acc in accounts}
        if requested_alias and requested_alias.strip():
            cleaned = sanitize_token(requested_alias, "账号", max_len=24)
            if cleaned.lower() in existing_by_lower:
                existing = existing_by_lower[cleaned.lower()]
                return existing.alias, existing.account_tag
            return cleaned, build_account_tag(user_id, cleaned)

        index = 1
        while f"账号{index}".lower() in existing_by_lower:
            index += 1
        alias = f"账号{index}"
        return alias, build_account_tag(user_id, alias)

    def bind_account(
        self,
        user_id: str,
        alias: str,
        account_tag: str,
        *,
        set_active: bool = True,
        session_valid: bool = True,
    ) -> OKWWBoundAccount:
        key = str(user_id)
        now = _now_iso()
        with self._lock:
            payload = self._read_raw()
            accounts, active_alias = self._parse_user_entry(payload["users"].get(key))
            updated: OKWWBoundAccount | None = None
            for idx, existing in enumerate(accounts):
                if (
                    existing.alias.lower() == alias.lower()
                    or existing.account_tag.lower() == account_tag.lower()
                ):
                    updated = OKWWBoundAccount(
                        alias=alias,
                        account_tag=account_tag,
                        bound_at=existing.bound_at or now,
                        last_login_at=now,
                        session_valid=session_valid,
                        auto_daily=existing.auto_daily,
                        auto_daily_order=existing.auto_daily_order,
                        tasks=list(existing.tasks),
                    )
                    accounts[idx] = updated
                    break
            if updated is None:
                updated = OKWWBoundAccount(
                    alias=alias,
                    account_tag=account_tag,
                    bound_at=now,
                    last_login_at=now,
                    session_valid=session_valid,
                )
                accounts.append(updated)

            new_active = updated.alias if set_active or not active_alias else active_alias
            payload["users"][key] = {
                "active_alias": new_active,
                "accounts": [asdict(acc) for acc in accounts],
            }
            self._write_raw(payload)
            return updated

    def touch_login(
        self,
        user_id: str,
        account_tag: str,
        *,
        session_valid: bool | None = True,
    ) -> None:
        key = str(user_id)
        now = _now_iso()
        with self._lock:
            payload = self._read_raw()
            accounts, active_alias = self._parse_user_entry(payload["users"].get(key))
            changed = False
            for acc in accounts:
                if acc.account_tag == account_tag:
                    acc.last_login_at = now
                    if session_valid is not None:
                        acc.session_valid = session_valid
                    changed = True
                    break
            if changed:
                payload["users"][key] = {
                    "active_alias": active_alias,
                    "accounts": [asdict(acc) for acc in accounts],
                }
                self._write_raw(payload)

    def set_session_valid(self, user_id: str, account_tag: str, valid: bool) -> None:
        key = str(user_id)
        with self._lock:
            payload = self._read_raw()
            accounts, active_alias = self._parse_user_entry(payload["users"].get(key))
            changed = False
            for acc in accounts:
                if acc.account_tag == account_tag:
                    acc.session_valid = valid
                    if valid:
                        acc.last_login_at = _now_iso()
                    changed = True
                    break
            if changed:
                payload["users"][key] = {
                    "active_alias": active_alias,
                    "accounts": [asdict(acc) for acc in accounts],
                }
                self._write_raw(payload)

    def set_tasks(
        self,
        user_id: str,
        selector: str | None,
        tasks: list[str],
    ) -> OKWWBoundAccount | None:
        key = str(user_id)
        cleaned = [t.strip() for t in tasks if t.strip()]
        with self._lock:
            payload = self._read_raw()
            accounts, active_alias = self._parse_user_entry(payload["users"].get(key))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None
            target.tasks = cleaned
            payload["users"][key] = {
                "active_alias": active_alias,
                "accounts": [asdict(acc) for acc in accounts],
            }
            self._write_raw(payload)
            return target

    def set_auto_daily(
        self,
        user_id: str,
        selector: str | None,
        *,
        enabled: bool,
    ) -> tuple[OKWWBoundAccount | None, str]:
        key = str(user_id)
        with self._lock:
            payload = self._read_raw()
            accounts, active_alias = self._parse_user_entry(payload["users"].get(key))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None, "not_found"
            if enabled and not target.session_valid:
                return target, "session_invalid"

            target.auto_daily = enabled
            if enabled:
                if target.auto_daily_order <= 0:
                    next_seq = int(payload.get("queue_seq", 0)) + 1
                    payload["queue_seq"] = next_seq
                    target.auto_daily_order = next_seq
            else:
                target.auto_daily_order = 0

            payload["users"][key] = {
                "active_alias": active_alias,
                "accounts": [asdict(acc) for acc in accounts],
            }
            self._write_raw(payload)
            return target, "ok"

    def list_auto_daily_queue(
        self, *, only_valid_session: bool = True
    ) -> list[tuple[str, OKWWBoundAccount]]:
        items: list[tuple[int, str, OKWWBoundAccount]] = []
        for user_id, (accounts, _) in self.all_bindings().items():
            for acc in accounts:
                if not acc.auto_daily:
                    continue
                if only_valid_session and not acc.session_valid:
                    continue
                items.append((acc.auto_daily_order, user_id, acc))
        items.sort(key=lambda entry: (entry[0] or 10**9, entry[1], entry[2].alias))
        return [(user_id, acc) for _, user_id, acc in items]

    def switch_account(self, user_id: str, selector: str) -> OKWWBoundAccount | None:
        key = str(user_id)
        with self._lock:
            payload = self._read_raw()
            accounts, active_alias = self._parse_user_entry(payload["users"].get(key))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None
            payload["users"][key] = {
                "active_alias": target.alias,
                "accounts": [asdict(acc) for acc in accounts],
            }
            self._write_raw(payload)
            return target

    def unbind_account(self, user_id: str, selector: str) -> OKWWBoundAccount | None:
        key = str(user_id)
        with self._lock:
            payload = self._read_raw()
            accounts, active_alias = self._parse_user_entry(payload["users"].get(key))
            target = self._resolve_in_accounts(accounts, active_alias, selector)
            if target is None:
                return None
            remaining = [acc for acc in accounts if acc.account_tag != target.account_tag]
            if remaining:
                new_active = (
                    active_alias
                    if any(acc.alias == active_alias for acc in remaining)
                    else remaining[0].alias
                )
                payload["users"][key] = {
                    "active_alias": new_active,
                    "accounts": [asdict(acc) for acc in remaining],
                }
            else:
                payload["users"].pop(key, None)
            self._write_raw(payload)
            return target

    def all_bindings(self) -> dict[str, tuple[list[OKWWBoundAccount], str]]:
        with self._lock:
            payload = self._read_raw()
            result: dict[str, tuple[list[OKWWBoundAccount], str]] = {}
            for user_id, entry in payload["users"].items():
                accounts, active_alias = self._parse_user_entry(entry)
                if accounts:
                    result[str(user_id)] = (accounts, active_alias)
            return result
