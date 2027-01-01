"""JSON 文件存储基类：mtime 缓存、原子替换、损坏备份，以及读取失败时的写入保护。

读取到内容损坏（JSON 解析失败或结构不符）时，先把原文件改名为 ``<name>.corrupt.<时间戳>`` 再按空库继续；
读取遇到瞬时 OSError 时保留已有缓存并进入只读降级，后续 ``_write_raw`` 直接抛 OSError 拒绝覆盖原文件，
等下一次成功读取后自动恢复可写。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import threading

from gsuid_core.logger import logger


class JsonStore:
    """线程安全的原子 JSON 存储基类，子类只需实现空库与结构校验钩子。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._cache: dict[str, object] | None = None
        self._cache_mtime_ns: int | None = None
        self._degraded = False

    def _empty_payload(self) -> dict[str, object]:
        raise NotImplementedError

    def _normalize_payload(self, raw: object) -> dict[str, object] | None:
        """校验并归一化解析结果；结构不可用时返回 None（按损坏处理）。"""
        if isinstance(raw, dict):
            return raw
        return None

    def _migrate_payload(self, payload: dict[str, object]) -> bool:
        """就地迁移 payload；返回 True 表示有改动、调用方需把结果写回磁盘。"""
        return False

    def _backup_corrupt_file(self, reason: str, mtime_ns: int | None) -> None:
        logger.error(f"[CloudGameUID] 存储 {self.path} 内容损坏（{reason}），将备份后按空库继续")
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup_path = self.path.with_name(f"{self.path.name}.corrupt.{stamp}")
        try:
            self.path.replace(backup_path)
        except OSError as exc:
            # 备份失败时不能再按空库继续：原文件仍在磁盘上，若就此恢复可写，下一次写入会用空库覆盖它。
            logger.error(
                f"[CloudGameUID] 备份损坏存储 {self.path} 失败，无法备份，已进入只读保护、拒绝写入: {exc!r}"
            )
            self._degraded = True
            self._cache = None
            self._cache_mtime_ns = None
            return
        logger.error(f"[CloudGameUID] 已将损坏存储备份为 {backup_path.name}")
        self._cache_mtime_ns = None
        self._cache = self._empty_payload()
        self._degraded = False

    def _read_raw(self, *, run_migration: bool = True) -> dict[str, object]:
        if not self.path.is_file():
            self._cache = self._empty_payload()
            self._cache_mtime_ns = None
            self._degraded = False
            return deepcopy(self._cache)
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except OSError as exc:
            self._degraded = True
            self._cache_mtime_ns = None
            logger.error(f"[CloudGameUID] 读取 {self.path} 文件状态失败，保留缓存并暂不写盘: {exc!r}")
            return deepcopy(self._cache) if self._cache is not None else self._empty_payload()
        if self._cache is not None and self._cache_mtime_ns == mtime_ns:
            return deepcopy(self._cache)
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            self._degraded = True
            self._cache_mtime_ns = None
            logger.error(f"[CloudGameUID] 读取 {self.path} 失败，保留缓存并暂不写盘: {exc!r}")
            return deepcopy(self._cache) if self._cache is not None else self._empty_payload()
        try:
            raw: object = json.loads(text)
        except ValueError as exc:
            # 备份成功时 _cache 已换成空库且 _degraded 为 False；备份失败则保持 _degraded=True（只读），
            # 因此这里不会出现「可写 + 空库」的组合去覆盖原文件。
            self._backup_corrupt_file(f"JSON 解析失败: {exc}", mtime_ns)
            return deepcopy(self._cache) if self._cache is not None else self._empty_payload()
        payload = self._normalize_payload(raw)
        if payload is None:
            # 同上：结构不符分支同样由 _backup_corrupt_file 负责只读保护。
            self._backup_corrupt_file("数据结构不符合预期", mtime_ns)
            return deepcopy(self._cache) if self._cache is not None else self._empty_payload()
        self._degraded = False
        if run_migration and self._migrate_payload(payload):
            self._write_raw(payload)
            return deepcopy(payload)
        self._cache = deepcopy(payload)
        self._cache_mtime_ns = mtime_ns
        return payload

    def _write_raw(self, payload: dict[str, object]) -> None:
        if self._degraded:
            # 读取曾失败，内存里的数据不可信；拒绝写以免用空库/旧缓存覆盖原文件。
            logger.error(f"[CloudGameUID] 存储 {self.path} 处于只读保护状态，拒绝写入以免覆盖原文件")
            raise OSError(f"存储 {self.path} 处于只读保护状态，已拒绝写入")
        tmp_path = self.path.with_suffix(f"{self.path.suffix}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(self.path)
        except OSError as exc:
            logger.error(f"[CloudGameUID] 写入 {self.path} 失败: {exc!r}")
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.debug(f"[CloudGameUID] 清理临时文件 {tmp_path} 失败: {cleanup_exc!r}")
            raise
        self._cache = deepcopy(payload)
        self._cache_mtime_ns = None
        try:
            self._cache_mtime_ns = self.path.stat().st_mtime_ns
        except OSError as exc:
            logger.warning(f"[CloudGameUID] 写入 {self.path} 后读取修改时间失败: {exc!r}")
        self._degraded = False


__all__ = ["JsonStore"]
