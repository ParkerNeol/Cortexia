#!/usr/bin/env python3
"""test_memory_discipline.py — 记忆文件工程纪律测试

覆盖：
  - journal 原子写 / 崩溃恢复 / 中途失败保留 journal
  - WriteGuard 哈希基线、手改检测、备份、写入登记
  - 链图接入 journal 恢复与用户手改备份
  - 事实层 candidate 态：落盘、隐藏、二次出现转正、用户确认、不取代正式条目
  - 每日维护跳过硬改文件
  - 承诺文件原子写并登记哈希

运行:
    python tests/test_memory_discipline.py
"""

import json
import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))


def test_journal_atomic_and_recover(tmp_path: Path):
    """原子写、多文件事务、journal 补完、越界路径忽略。"""
    import cortexia_journal as jl
    base = tmp_path / "journal_basic"
    a = base / "a.md"
    b = base / "b.md"

    jl.atomic_write_text(a, "hello")
    assert a.read_text(encoding="utf-8") == "hello"

    jl.journal_write(base, {a: "A2", b: "B2"})
    assert a.read_text(encoding="utf-8") == "A2"
    assert b.read_text(encoding="utf-8") == "B2"
    assert jl.pending_count(base) == 0

    # 模拟进程崩溃留下的 journal：含越界路径，只恢复合法文件
    jdir = base / ".journal"
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "crash.json").write_text(json.dumps({
        "version": 1,
        "files": [
            {"path": "a.md", "content": "RECOVERED"},
            {"path": "../evil.md", "content": "x"},
        ],
    }), encoding="utf-8")
    rec = jl.recover(base)
    assert "a.md" in rec
    assert a.read_text(encoding="utf-8") == "RECOVERED"
    assert not (base.parent / "evil.md").exists()
    assert jl.pending_count(base) == 0
    print("  [OK] journal 原子写与恢复\n")


def test_journal_failure_keeps_pending(tmp_path: Path):
    """多文件中途失败：journal 保留，recover 补完剩余文件。"""
    import cortexia_journal as jl
    base = tmp_path / "journal_fail"
    a = base / "a.md"
    b = base / "b.md"

    orig = jl.atomic_write_text

    def flaky(path, text, encoding="utf-8"):
        if Path(path).name == "b.md":
            raise OSError("模拟写失败")
        return orig(path, text, encoding)

    jl.atomic_write_text = flaky
    try:
        try:
            jl.journal_write(base, {a: "A3", b: "B3"})
        except OSError:
            pass
        else:
            raise AssertionError("应抛 OSError")
        assert jl.pending_count(base) == 1
    finally:
        jl.atomic_write_text = orig

    rec = jl.recover(base)
    assert "b.md" in rec
    assert b.read_text(encoding="utf-8") == "B3"
    assert a.read_text(encoding="utf-8") == "A3"
    assert jl.pending_count(base) == 0
    print("  [OK] journal 失败保留与补完\n")


def test_writeguard_baseline_and_backup(tmp_path: Path):
    """基线登记、手改检测、重新登记、备份，以及状态外的新文件算用户所有。"""
    from cortexia_writeguard import WriteGuard
    base = tmp_path / "guard"
    base.mkdir()
    p = base / "a.md"
    p.write_text("v1", encoding="utf-8")

    g = WriteGuard(base)
    g.ensure([p])
    assert not g.is_user_modified(p)

    p.write_text("v2", encoding="utf-8")
    assert g.is_user_modified(p)

    g.record_write(p, "v2")
    assert not g.is_user_modified(p)

    p.write_text("v3", encoding="utf-8")
    bak = g.backup_user_file(p)
    assert bak is not None and bak.exists()
    assert bak.read_text(encoding="utf-8") == "v3"
    assert g.is_user_modified(p)

    p.write_text("v4", encoding="utf-8")
    g.record_write(p, "v4", user_edited=False)
    assert not g.is_user_modified(p)

    other = base / "other.md"
    other.write_text("user note", encoding="utf-8")
    assert g.is_user_modified(other)
    print("  [OK] WriteGuard 基线/手改/备份\n")


def test_chain_journal_recovery_and_user_backup(tmp_path: Path):
    """链图加载补完 journal；用户手改的数据文件在保存前备份。"""
    from cortexia_chain import ChainGraph
    data_dir = tmp_path / "chain_disc"
    cg = ChainGraph(data_dir)
    cg.add_project(["Git"], "s1", "版本控制", "学习 Git")
    heads = data_dir / "heads.json"
    orig = heads.read_text(encoding="utf-8")
    assert orig.strip() and orig.strip() != "{}"

    # 模拟崩溃：heads.json 被写坏，journal 里有完整内容
    heads.write_text("{bad", encoding="utf-8")
    jdir = data_dir / ".journal"
    jdir.mkdir(exist_ok=True)
    (jdir / "crash.json").write_text(json.dumps({
        "version": 1,
        "files": [{"path": "heads.json", "content": orig}],
    }), encoding="utf-8")
    cg2 = ChainGraph(data_dir)
    assert len(cg2.heads) >= 1
    assert json.loads(heads.read_text(encoding="utf-8"))

    # 用户手改 heads.json → 保存前备份到 .user_edits/ 再接管
    heads.write_text("{}", encoding="utf-8")
    cg3 = ChainGraph(data_dir)
    assert cg3._guard.is_user_modified(heads)
    cg3.save(force=True)
    backups = list((data_dir / ".user_edits").glob("heads.json.*.bak"))
    assert backups, "应备份用户手改的 heads.json"
    assert backups[0].read_text(encoding="utf-8") == "{}"
    print("  [OK] 链图 journal 恢复与手改备份\n")


def test_candidate_lifecycle(tmp_path: Path):
    """inferred 先当候选不进召回；二次出现转正；用户可确认转正。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "mem_cand"
    try:
        s = se.write_facts([{"text": "用户可能喜欢喝乌龙茶。", "topic": "偏好/饮品",
                             "confidence": "inferred"}])
        assert s["written"] == 1
        path = se.FACTS_DIR / "偏好" / "饮品.md"
        f = se._read_facts(path)[0]
        assert f["candidate"] is True
        # 候选不进 L1，也不在候选列表之外暴露
        assert "乌龙茶" not in se.build_facts_block(tmp_path, "饮品")
        assert len(se.list_candidates()) == 1

        # 同一事实再次出现 → 转正
        s2 = se.write_facts([{"text": "用户可能喜欢喝乌龙茶。", "topic": "偏好/饮品",
                              "confidence": "inferred"}])
        assert s2["promoted"] == 1
        assert se._read_facts(path)[0]["candidate"] is False
        assert "乌龙茶" in se.build_facts_block(tmp_path, "饮品")
        assert se.list_candidates() == []

        # 用户手动确认
        se.write_facts([{"text": "用户可能改喝绿茶。", "topic": "偏好/饮品",
                         "confidence": "inferred"}])
        cands = se.list_candidates()
        assert len(cands) == 1 and cands[0]["text"].endswith("绿茶。")
        res = se.confirm_candidates([cands[0]["id"]])
        assert res["confirmed"] == 1 and not res["missing"]
        assert se._read_facts(path)[-1]["candidate"] is False
        res2 = se.confirm_candidates(["mem_not_exist"])
        assert res2["confirmed"] == 0 and res2["missing"] == ["mem_not_exist"]
    finally:
        se.FACTS_DIR = orig
    print("  [OK] candidate 态与转正\n")


def test_candidate_does_not_supersede(tmp_path: Path):
    """候选事实不取代正式事实；stated 直接生效。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "mem_cand_supersede"
    try:
        s1 = se.write_facts([{"text": "用户养了一只狗。", "topic": "宠物/狗",
                              "confidence": "stated"}])
        assert s1["written"] == 1
        s2 = se.write_facts([{"text": "用户养了一只猫。", "topic": "宠物/狗",
                              "confidence": "inferred"}])
        assert s2["written"] == 1 and s2["superseded"] == 0
        active = se._read_facts(se.FACTS_DIR / "宠物" / "狗.md")
        texts = {f["text"]: f for f in active}
        assert texts["用户养了一只狗。"]["candidate"] is False
        assert texts["用户养了一只猫。"]["candidate"] is True

        # stated 的新事实正常取代旧正式条目
        s3 = se.write_facts([{"text": "用户养了一只兔子。", "topic": "宠物/狗",
                              "confidence": "stated"}])
        assert s3["superseded"] == 1
        active = se._read_facts(se.FACTS_DIR / "宠物" / "狗.md")
        assert all("狗" not in f["text"] for f in active)
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 候选不取代正式事实\n")


def test_maintenance_skips_user_edited(tmp_path: Path):
    """用户手改过的事实文件，每日维护不整篇改写。"""
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "mem_user_edit"
    try:
        se.write_facts([{"text": "用户每天跑步五公里。", "topic": "健康/运动",
                         "confidence": "stated"}])
        path = se.FACTS_DIR / "健康" / "运动.md"
        path.write_text(path.read_text(encoding="utf-8") + "- 我自己加的备注\n",
                        encoding="utf-8")
        s = se.daily_maintenance("2026-12-31T07:00:00")
        assert s["skipped_user_edited"] == 1
        assert "我自己加的备注" in path.read_text(encoding="utf-8")

        # 状态文件登记了事实文件哈希
        state = json.loads((se.FACTS_DIR / ".write_state.json").read_text(encoding="utf-8"))
        assert "健康/运动.md" in state
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 维护跳过用户手改文件\n")


def test_commitments_atomic_and_recorded(tmp_path: Path):
    """承诺文件原子写并登记哈希，无残留 journal。"""
    import cortexia_journal as jl
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "mem_commit_guard"
    try:
        s = se.add_commitments([{"text": "写测试", "due": "2026-12-30T23:59:00+08:00"}])
        assert s["added"] == 1
        assert jl.pending_count(se.FACTS_DIR) == 0
        state = json.loads((se.FACTS_DIR / ".write_state.json").read_text(encoding="utf-8"))
        assert "commitments.json" in state
        assert len(se.load_commitments()) == 1
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 承诺文件原子写与哈希登记\n")


def test_search_facts_hides_candidates(tmp_path: Path):
    """记忆检索不返回候选事实。"""
    import cortexia_memory_search as ms
    import cortexia_session_extract as se
    orig = se.FACTS_DIR
    se.FACTS_DIR = tmp_path / "mem_search_cand"
    try:
        se.write_facts([{"text": "用户每天喝咖啡。", "topic": "偏好/饮品",
                         "confidence": "stated"}])
        se.write_facts([{"text": "用户可能喜欢拿铁。", "topic": "偏好/饮品",
                         "confidence": "inferred"}])
        hits = ms.search_facts("咖啡 拿铁 饮品", 10)
        texts = [h.get("text", "") for h in hits]
        assert any("咖啡" in t for t in texts)
        assert not any("拿铁" in t for t in texts), texts
    finally:
        se.FACTS_DIR = orig
    print("  [OK] 检索隐藏候选事实\n")


if __name__ == "__main__":
    print("=" * 50)
    print()
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_path = Path(tmp_str)
        test_journal_atomic_and_recover(tmp_path)
        test_journal_failure_keeps_pending(tmp_path)
        test_writeguard_baseline_and_backup(tmp_path)
        test_chain_journal_recovery_and_user_backup(tmp_path)
        test_candidate_lifecycle(tmp_path)
        test_candidate_does_not_supersede(tmp_path)
        test_maintenance_skips_user_edited(tmp_path)
        test_commitments_atomic_and_recorded(tmp_path)
        test_search_facts_hides_candidates(tmp_path)
    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
