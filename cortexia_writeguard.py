#!/usr/bin/env python3
"""cortexia_writeguard — 用户手改检测（哈希基线）

借鉴 magpie 的 memory 手改保护：每个由 Cortexia 写入的文件在状态文件
``.write_state.json`` 里记录写入时的内容哈希。下次要改写前比对当前哈希：

- 一致：是 Cortexia 上次写的样子，可以安全改写；
- 不一致：用户手改过（或在状态之外新增的文件），记为 user_edited，
  自动整理类操作跳过该文件，不覆盖用户的修改。

状态文件位置放在各自数据根目录下（如 ``memory/.write_state.json``、
``.cortexia/chain_graph/.write_state.json``），随数据一起隔离。

用法：
    from cortexia_writeguard import WriteGuard
    guard = WriteGuard(FACTS_DIR)
    guard.ensure(seed_paths)              # 首次运行采用现有文件做基线
    if guard.is_user_modified(path): ...  # 用户手改过
    guard.record_write(path, new_text)    # 写入成功后登记新哈希
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path

STATE_FILE = ".write_state.json"
BACKUP_DIR = ".user_edits"

_lock = threading.RLock()


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class WriteGuard:
    """单个数据目录的写入哈希基线管理者。"""

    def __init__(self, base_dir: Path):
        self.base = Path(base_dir)

    # -- 状态读写 -----------------------------------------------------------

    @property
    def state_path(self) -> Path:
        return self.base / STATE_FILE

    def _rel(self, path: Path) -> str | None:
        try:
            return Path(path).resolve().relative_to(self.base.resolve()).as_posix()
        except (ValueError, OSError):
            return None

    def _load(self) -> dict | None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _save(self, state: dict) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(
            f".{STATE_FILE}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    # -- 基线 ---------------------------------------------------------------

    def ensure(self, seed_paths: list[Path] | None = None) -> dict:
        """确保状态文件存在。

        首次运行（状态文件不存在）时把现有文件登记为基线，避免把历史文件
        全部误判成用户手改；状态文件已存在则不动。
        """
        with _lock:
            state = self._load()
            if state is not None:
                return state
            state = {}
            for path in seed_paths or []:
                try:
                    rel = self._rel(path)
                    if rel and Path(path).is_file():
                        state[rel] = {
                            "hash": _hash_text(Path(path).read_text(encoding="utf-8")),
                            "written_at": "",
                            "user_edited": False,
                            "origin": "baseline",
                        }
                except Exception:
                    continue
            self._save(state)
            return state

    # -- 查询 ---------------------------------------------------------------

    def is_user_modified(self, path: Path) -> bool:
        """文件是否被用户手改过（哈希偏离上次登记，或是用户新增的文件）。"""
        with _lock:
            rel = self._rel(path)
            if not rel or not Path(path).is_file():
                return False
            state = self._load()
            if state is None:
                return False
            entry = state.get(rel)
            if not isinstance(entry, dict):
                # 状态文件里没有这个文件：不是 Cortexia 写的，是用户的
                return True
            if entry.get("user_edited"):
                return True
            try:
                current = _hash_text(Path(path).read_text(encoding="utf-8"))
            except Exception:
                return False
            return current != entry.get("hash")

    def mark_user_edited(self, path: Path) -> None:
        """把文件标记为用户所有：此后自动整理一律跳过。"""
        with _lock:
            rel = self._rel(path)
            if not rel:
                return
            state = self._load()
            if state is None:
                state = {}
            entry = state.get(rel) if isinstance(state.get(rel), dict) else {}
            entry["user_edited"] = True
            entry["origin"] = "user"
            try:
                entry["hash"] = _hash_text(Path(path).read_text(encoding="utf-8"))
            except Exception:
                pass
            state[rel] = entry
            self._save(state)

    # -- 写入登记 -----------------------------------------------------------

    def record_write(self, path: Path, content: str,
                     user_edited: bool | None = None) -> None:
        """登记一次 Cortexia 写入后的新哈希。

        user_edited 为 None 时保留旧标记：即使 Cortexia 追加了新内容，
        已标记 user_edited 的文件后续自动整理仍不整篇改写它。
        显式传 False 用于"已备份用户版本后接管该文件"（链图数据）。
        """
        with _lock:
            rel = self._rel(path)
            if not rel:
                return
            state = self._load()
            if state is None:
                state = {}
            old = state.get(rel) if isinstance(state.get(rel), dict) else {}
            flag = bool(old.get("user_edited")) if user_edited is None else bool(user_edited)
            state[rel] = {
                "hash": _hash_text(content),
                "written_at": datetime.now().isoformat(timespec="seconds"),
                "user_edited": flag,
                "origin": "agent",
            }
            self._save(state)

    # -- 备份 ---------------------------------------------------------------

    def backup_user_file(self, path: Path) -> Path | None:
        """把用户手改过的文件备份到 .user_edits/ 后再继续写入（链图数据用）。"""
        with _lock:
            rel = self._rel(path)
            if not rel or not Path(path).is_file():
                return None
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = self.base / BACKUP_DIR / f"{rel.replace('/', '__')}.{stamp}.bak"
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(Path(path).read_bytes())
                self.mark_user_edited(path)
                return dest
            except Exception:
                return None
