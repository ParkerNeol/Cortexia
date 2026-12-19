"""
cortexia_changelog.py — 变更日志系统（系统记忆）

实现 Karpathy 自进化知识库模板中的 changelog.md 概念。
记录所有 AI 对知识库的操作：摄取、升级、复盘、融合、体检等。
"""

from datetime import date, datetime
from pathlib import Path
from typing import Optional


CHANGELOG_FILENAME = "changelog.md"
HEADER = "# 变更日志（系统记忆）\n\n> AI 每次重大操作追加一行。下次据此判断什么是新的。\n"


def _now_str() -> str:
    """返回当前时间字符串 YYYY-MM-DD HH:MM"""
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _today_str() -> str:
    return date.today().strftime("%Y-%m-%d")


class Changelog:
    """管理 vault 根目录的 changelog.md 文件。"""

    def __init__(self, vault_dir: Path):
        self.path = Path(vault_dir) / CHANGELOG_FILENAME
        self._ensure_exists()

    def _ensure_exists(self) -> None:
        """如果 changelog.md 不存在则创建。"""
        if not self.path.exists():
            self.path.write_text(HEADER, encoding="utf-8")

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def append(
        self,
        operation: str,
        description: str,
        files: Optional[list[str]] = None,
    ) -> None:
        """追加一条操作记录到 changelog.md。

        格式: - YYYY-MM-DD HH:MM | operation | description | files

        Args:
            operation: 操作类型（ingest, promote, activate, review, fuse, novelty, graph, health-check, pattern-extract）
            description: 操作简述
            files: 涉及的文件列表（可选）
        """
        ts = _now_str()
        files_str = f" | {'; '.join(files)}" if files else ""
        line = f"- {ts} | {operation} | {description}{files_str}\n"
        # 追加到文件末尾
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line)

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def _parse_entries(self) -> list[dict]:
        """解析 changelog.md 全部条目，返回列表（最新在前）。"""
        text = self.path.read_text(encoding="utf-8")
        entries = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith(">"):
                continue
            if line.startswith("- "):
                line = line[2:]
            parts = [p.strip() for p in line.split("|", 3)]
            if len(parts) >= 3:
                entries.append({
                    "timestamp": parts[0],
                    "operation": parts[1],
                    "description": parts[2],
                    "files": parts[3] if len(parts) > 3 else "",
                })
        entries.reverse()  # 最新在前
        return entries

    def show(self, limit: int = 20) -> list[dict]:
        """显示最近 N 条操作。"""
        return self._parse_entries()[:limit]

    def since(self, date_str: str) -> list[dict]:
        """返回指定日期（含）之后的操作。"""
        entries = self._parse_entries()
        return [e for e in entries if e["timestamp"].startswith(date_str)]

    def stats(self) -> dict[str, int]:
        """返回各操作类型的计数。"""
        counts: dict[str, int] = {}
        for e in self._parse_entries():
            op = e["operation"]
            counts[op] = counts.get(op, 0) + 1
        return counts

    # ------------------------------------------------------------------
    # 打印
    # ------------------------------------------------------------------

    def print_log(self, entries: list[dict]) -> None:
        """格式化打印条目列表。"""
        if not entries:
            print("（无记录）")
            return
        print(f"{'时间':<18} {'操作':<16} {'描述'}")
        print("-" * 80)
        for e in entries:
            print(f"{e['timestamp']:<18} {e['operation']:<16} {e['description']}")

    def print_stats(self, counts: dict[str, int]) -> None:
        """格式化打印统计。"""
        if not counts:
            print("（无记录）")
            return
        total = sum(counts.values())
        print(f"总计 {total} 条操作\n")
        print(f"{'操作类型':<16} {'次数':<6}")
        print("-" * 25)
        for op, cnt in sorted(counts.items(), key=lambda x: -x[1]):
            print(f"{op:<16} {cnt:<6}")
        print(f"{'─' * 25}")
        print(f"{'合计':<16} {total:<6}")


# ------------------------------------------------------------------
# CLI 入口（被 cortexia-ai.py 调用）
# ------------------------------------------------------------------

def cmd_changelog(args, vault_dir: Path) -> None:
    """cortexia-ai changelog 子命令入口。"""
    clog = Changelog(vault_dir)

    sub = getattr(args, "changelog_command", "show")

    if sub == "since":
        day = getattr(args, "date", _today_str())
        entries = clog.since(day)
        print(f"\n[日志] {day} 以来的操作（共 {len(entries)} 条）：\n")
        clog.print_log(entries)

    elif sub == "stats":
        counts = clog.stats()
        print("\n[统计] 操作统计：")
        clog.print_stats(counts)

    else:  # show (default)
        limit = getattr(args, "limit", 20)
        entries = clog.show(limit)
        print(f"\n[日志] 最近 {len(entries)} 条操作：\n")
        clog.print_log(entries)
