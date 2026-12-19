#!/usr/bin/env python3
"""test_outbox.py — 出站队列与防打扰策略单元测试

运行:
    python tests/test_outbox.py
"""

import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _cfg(**extra):
    return ob._deep_merge(ob.DEFAULT_CONFIG, extra)


def test_quiet_hours_hold_until_morning():
    root = _tmp()
    cfg = _cfg()
    now = datetime(2026, 12, 8, 23, 30, tzinfo=ob.CST)
    item = ob.enqueue("reminder", "evt:1:night", "提醒", "- 明天找导师",
                      root=root, now=now, cfg=cfg)
    assert item is not None
    assert ob.parse_iso(item["not_before"]) == datetime(2026, 12, 9, 7, 30, tzinfo=ob.CST)
    assert ob.pending_for("wecom", now=now, root=root, cfg=cfg) == []

    morning = datetime(2026, 12, 9, 7, 31, tzinfo=ob.CST)
    assert len(ob.pending_for("wecom", now=morning, root=root, cfg=cfg)) == 1
    print("  [OK] 静默时段挂起到次日\n")


def test_dedupe_key_only_enqueues_once():
    root = _tmp()
    cfg = _cfg()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    first = ob.enqueue("weather", "weather:x:rain", "天气", "有雨",
                       root=root, now=now, cfg=cfg)
    second = ob.enqueue("weather", "weather:x:rain", "天气", "有雨",
                        root=root, now=now, cfg=cfg)
    assert first is not None
    assert second is None
    assert len(ob.pending_for("wecom", now=now, root=root, cfg=cfg)) == 1
    print("  [OK] 去重键只入队一次\n")


def test_daily_cap_blocks_extra():
    root = _tmp()
    cfg = _cfg(daily_caps={"reminder": 2})
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    assert ob.enqueue("reminder", "a", "t", "a", root=root, now=now, cfg=cfg)
    assert ob.enqueue("reminder", "b", "t", "b", root=root, now=now, cfg=cfg)
    assert ob.enqueue("reminder", "c", "t", "c", root=root, now=now, cfg=cfg) is None
    print("  [OK] 每日配额\n")


def test_ack_lifecycle_and_channel_independence():
    root = _tmp()
    cfg = _cfg()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    item = ob.enqueue("reminder", "evt:2", "提醒", "去开会",
                      root=root, now=now, cfg=cfg)
    assert item["channels"] == ["wecom", "desktop"]

    assert ob.ack(item["id"], "wecom", root=root)
    assert ob.pending_for("wecom", now=now, root=root, cfg=cfg) == []
    assert len(ob.pending_for("desktop", now=now, root=root, cfg=cfg)) == 1

    assert ob.ack(item["id"], "desktop", root=root)
    assert ob.pending_for("desktop", now=now, root=root, cfg=cfg) == []
    assert not (ob.outbox_dir(root) / f"{item['id']}.json").exists()
    print("  [OK] ack 生命周期\n")


def test_mute_prefix_blocks_matching_keys():
    root = _tmp()
    cfg = _cfg()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    ob.mute("evt:", hours=24, root=root)
    assert ob.enqueue("reminder", "evt:9:slot", "t", "b",
                      root=root, now=now, cfg=cfg) is None
    print("  [OK] 前缀静音\n")


def test_snooze_blocks_then_expires():
    root = _tmp()
    cfg = _cfg()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    ob.snooze("evt:3", hours=1, root=root, now=now)
    assert ob.enqueue("reminder", "evt:3", "t", "b",
                      root=root, now=now, cfg=cfg) is None
    later = now + timedelta(hours=2)
    assert ob.enqueue("reminder", "evt:3", "t", "b",
                      root=root, now=later, cfg=cfg) is not None
    print("  [OK] 稍后提醒到期恢复\n")


def test_recent_chat_delays_non_high_priority():
    root = _tmp()
    cfg = _cfg()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    ob.mark_chat(now, root=root)
    item = ob.enqueue("digest", "digest:day", "摘要", "内容",
                      priority="normal", root=root, now=now, cfg=cfg)
    assert ob.parse_iso(item["not_before"]) == now + timedelta(minutes=10)

    high = ob.enqueue("weather", "weather:high", "预警", "大风",
                      priority="high", root=root, now=now, cfg=cfg)
    assert ob.parse_iso(high["not_before"]) == now
    print("  [OK] 聊天感知延后\n")


def test_dry_run_items_are_shadowed():
    root = _tmp()
    cfg = _cfg(dry_run=True)
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    item = ob.enqueue("digest", "digest:x", "摘要", "内容",
                      root=root, now=now, cfg=cfg)
    assert item["shadow"] is True
    assert ob.pending_for("wecom", now=now, root=root, cfg=cfg) == []
    assert len(ob.pending_for("wecom", now=now, root=root,
                              cfg=cfg, include_shadow=True)) == 1
    print("  [OK] 演练模式\n")


def test_cleanup_removes_expired_items():
    root = _tmp()
    cfg = _cfg()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    item = ob.enqueue("reminder", "evt:4", "t", "b",
                      expires_at=now + timedelta(hours=1),
                      root=root, now=now, cfg=cfg)
    later = now + timedelta(hours=2)
    result = ob.cleanup(now=later, root=root)
    assert result["removed_items"] == 1
    assert not (ob.outbox_dir(root) / f"{item['id']}.json").exists()
    print("  [OK] 清理过期消息\n")


def test_shadow_key_does_not_block_real_delivery():
    root = _tmp()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)
    dry = ob.enqueue("digest", "digest:y", "摘要", "内容",
                     root=root, now=now, cfg=_cfg(dry_run=True))
    assert dry is not None and dry["shadow"] is True

    real = ob.enqueue("digest", "digest:y", "摘要", "内容",
                      root=root, now=now, cfg=_cfg())
    assert real is not None and real["shadow"] is False
    assert len(ob.pending_for("wecom", now=now, root=root,
                              cfg=_cfg())) == 1
    print("  [OK] 演练不挡真实投递\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  出站队列 — 单元测试")
    print("=" * 50)
    print()

    test_quiet_hours_hold_until_morning()
    test_dedupe_key_only_enqueues_once()
    test_daily_cap_blocks_extra()
    test_ack_lifecycle_and_channel_independence()
    test_mute_prefix_blocks_matching_keys()
    test_snooze_blocks_then_expires()
    test_recent_chat_delays_non_high_priority()
    test_dry_run_items_are_shadowed()
    test_shadow_key_does_not_block_real_delivery()
    test_cleanup_removes_expired_items()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
