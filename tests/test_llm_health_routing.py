#!/usr/bin/env python3
"""test_llm_health_routing.py — LLM 路由健康状态与候选链测试

覆盖：
- 失败按错误类型冷却（鉴权立即冷却、普通错误连续失败后冷却），成功清零
- healthy_first：冷却中的后端排到最后，其余保持原顺序
- _hedged_call：主模型失败 → 副模型失败 → 继续启动后备链上的下一个
- call_operation：配置的主/副都失效时继续级联到其它启用后端
- meter.record 把成败写进健康状态
- cortexia-ai 的 failover / 工具循环后端排序会跳过冷却中的后端

运行:
    python -I tests/test_llm_health_routing.py
"""

import importlib.util
import os
import sys
import tempfile
import time
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_llm_health as health
import cortexia_llm_ops as ops

os.environ.pop("CORTEXIA_LLM_HEALTH", None)


def _fresh_state() -> Path:
    path = Path(tempfile.mkdtemp()) / "llm_health.json"
    health.STATE_PATH = path
    health.close_handlers()
    return path


def _backend(name, priority=1, model=None, supports_image=False, multimodal=False):
    model = model or f"{name}-m"
    return {
        "name": name,
        "type": "openai_compat",
        "endpoint": f"http://{name}/v1",
        "api_key": "k",
        "priority": priority,
        "enabled": True,
        "models": [{
            "id": model, "tier": "fast", "kind": "chat",
            "supports_image": supports_image, "multimodal": multimodal,
        }],
    }


def test_health_cooldown_lifecycle():
    _fresh_state()
    # 鉴权失败：一次就冷却
    health.record("mag", "quwork", False, error="HTTP 403 Forbidden")
    assert not health.is_healthy("mag", "quwork")
    assert health.cooldown_remaining("mag", "quwork") > 100
    # 普通错误：第一次不冷却，第二次开始冷却
    health.record("book", "sage", False, error="连接超时")
    assert health.is_healthy("book", "sage")
    health.record("book", "sage", False, error="连接超时")
    assert not health.is_healthy("book", "sage")
    # 成功清零
    health.record("book", "sage", True, ms=1200)
    assert health.is_healthy("book", "sage")
    snap = {f"{e['backend']}|{e['model']}": e for e in health.snapshot()["entries"]}
    assert snap["mag|quwork"]["last_error_kind"] == "auth", snap
    assert snap["book|sage"]["failures"] == 0, snap
    assert snap["book|sage"]["ema_ms"] == 1200, snap
    print("  [OK] 健康状态冷却/清零")


def test_healthy_first_orders_cooldown_last():
    _fresh_state()
    health.record("b", "bm", False, error="HTTP 401 Unauthorized")
    items = [("a", "am"), ("b", "bm"), ("c", "cm")]
    ordered = health.healthy_first(items)
    assert ordered == [("a", "am"), ("c", "cm"), ("b", "bm")], ordered
    # 冷却到期后恢复原序
    health.record("b", "bm", True)
    assert health.healthy_first(items) == items
    print("  [OK] 冷却后端排最后")


def test_hedged_call_cascades_through_dead_fallbacks():
    calls = []

    def fail(name):
        def fn():
            calls.append(name)
            return "ERROR: " + name
        return fn

    def good(name):
        def fn():
            calls.append(name)
            return "value-from-" + name
        return fn

    started = time.monotonic()
    out = ops._hedged_call(fail("primary"), fail("fallback"),
                           hedge_seconds=0.05, deadline_seconds=3.0,
                           extra_fallbacks=[good("third"), good("fourth")])
    elapsed = time.monotonic() - started
    assert out == "value-from-third", out
    assert "fourth" not in calls, calls
    assert elapsed < 1.5, elapsed
    print("  [OK] 后备链死掉后继续级联下一个")


def test_hedged_call_hedge_then_cascade():
    calls = []

    def slow():
        calls.append("slow")
        time.sleep(0.6)
        return "late"

    def fail():
        calls.append("dead")
        return "ERROR: 403"

    def good():
        calls.append("good")
        return "fast-ok"

    started = time.monotonic()
    out = ops._hedged_call(slow, fail, hedge_seconds=0.05, deadline_seconds=3.0,
                           extra_fallbacks=[good])
    elapsed = time.monotonic() - started
    assert out == "fast-ok", out
    assert elapsed < 0.5, elapsed
    print("  [OK] hedge 触发后备用链继续接力")


def test_operation_candidates_order_and_health():
    _fresh_state()
    cfg = {
        "primary_backend": "a",
        "llm_backends": [
            _backend("a", priority=1),
            _backend("b", priority=2),
            _backend("c", priority=3),
            dict(_backend("off", priority=0), enabled=False),
        ],
    }
    sel = {"backend": "a", "model": "a-m",
           "fallback_backend": "b", "fallback_model": "b-m"}
    plan = ops._operation_candidates(cfg, sel, "")
    names = [(b["name"], m) for b, m in plan]
    assert names == [("a", "a-m"), ("b", "b-m"), ("c", "c-m")], names
    # 副模型鉴权失败 → 排到最后，其它健康后端顶上来
    health.record("b", "b-m", False, error="HTTP 403 Forbidden")
    plan = ops._operation_candidates(cfg, sel, "")
    names = [(b["name"], m) for b, m in plan]
    assert names == [("a", "a-m"), ("c", "c-m"), ("b", "b-m")], names
    print("  [OK] 候选链顺序与冷却重排")


def test_backstop_tier_sits_between_fallback_and_other_backends():
    _fresh_state()
    cfg = {
        "primary_backend": "a",
        "llm_backends": [
            _backend("a", priority=1),
            _backend("b", priority=2),
            _backend("c", priority=3),
            _backend("d", priority=9),
        ],
    }
    sel = {
        "backend": "a", "model": "a-m",
        "fallback_backend": "b", "fallback_model": "b-m",
        "backstop_backend": "d", "backstop_model": "d-m",
    }
    names = [(b["name"], m) for b, m in ops._operation_candidates(cfg, sel, "")]
    assert names == [("a", "a-m"), ("b", "b-m"), ("d", "d-m"), ("c", "c-m")], names
    # 兜底模型冷却中 → 排到最后
    health.record("d", "d-m", False, error="HTTP 403 Forbidden")
    names = [(b["name"], m) for b, m in ops._operation_candidates(cfg, sel, "")]
    assert names == [("a", "a-m"), ("b", "b-m"), ("c", "c-m"), ("d", "d-m")], names
    # 没有显式兜底模型时顺序不变
    names = [
        (b["name"], m)
        for b, m in ops._operation_candidates(
            cfg, {"backend": "a", "model": "a-m", "fallback_backend": "b", "fallback_model": "b-m"}, ""
        )
    ]
    assert names == [("a", "a-m"), ("b", "b-m"), ("c", "c-m"), ("d", "d-m")], names
    print("  [OK] 兜底模型位于副模型与其它后端之间")


def test_call_operation_cascades_through_backstop():
    _fresh_state()
    cfg = {
        "primary_backend": "a",
        "llm_backends": [_backend("a", 1), _backend("b", 2), _backend("c", 3), _backend("d", 9)],
        "llm_operations_enabled": True,
        "llm_operations": {
            "router.route": {
                "backend": "a", "model": "a-m",
                "fallback_backend": "b", "fallback_model": "b-m",
                "backstop_backend": "d", "backstop_model": "d-m",
                "hedge_seconds": 0.05, "deadline_seconds": 3.0,
            },
        },
    }
    tried = []

    def fake_call(backend, model, system, user):
        tried.append((backend.get("name"), model))
        if backend.get("name") in ("a", "b", "d"):
            return "ERROR: HTTP 403 Forbidden"
        return "route-from-c"

    orig = (ops.get_config, ops.enabled, ops._call_backend)
    ops.get_config = lambda: cfg
    ops.enabled = lambda: True
    ops._call_backend = fake_call
    try:
        out = ops.call_operation("router.route", "sys", "user")
    finally:
        ops.get_config, ops.enabled, ops._call_backend = orig
    assert out == "route-from-c", out
    assert tried[:3] == [("a", "a-m"), ("b", "b-m"), ("d", "d-m")], tried
    print("  [OK] call_operation 经兜底模型再级联其它后端")


def test_call_operation_cascades_to_other_backends():
    _fresh_state()
    cfg = {
        "primary_backend": "a",
        "llm_backends": [_backend("a", 1), _backend("b", 2), _backend("c", 3)],
        "llm_operations_enabled": True,
        "llm_operations": {
            "router.route": {
                "backend": "a", "model": "a-m",
                "fallback_backend": "b", "fallback_model": "b-m",
                "hedge_seconds": 0.05, "deadline_seconds": 3.0,
            },
        },
    }
    tried = []

    def fake_call(backend, model, system, user):
        tried.append((backend.get("name"), model))
        if backend.get("name") in ("a", "b"):
            return "ERROR: HTTP 403 Forbidden"
        return "route-from-c"

    orig = (ops.get_config, ops.enabled, ops._call_backend)
    ops.get_config = lambda: cfg
    ops.enabled = lambda: True
    ops._call_backend = fake_call
    try:
        out = ops.call_operation("router.route", "sys", "user")
    finally:
        ops.get_config, ops.enabled, ops._call_backend = orig
    assert out == "route-from-c", out
    assert ("c", "c-m") in tried, tried
    print("  [OK] call_operation 跨后端级联")


def test_meter_record_updates_health():
    _fresh_state()
    import cortexia_llm_meter as meter

    orig = (meter._append_usage, meter._session_entries)
    meter._append_usage = lambda entry: None
    meter._session_entries = None
    try:
        meter.record(backend="mag", model="quwork", tier="fast", ok=False,
                     started_at=time.time() - 0.2, error="HTTP 403 Forbidden")
        meter.record(backend="book", model="sage", tier="fast", ok=True,
                     started_at=time.time() - 0.2, prompt_tokens=1,
                     completion_tokens=1)
    finally:
        meter._append_usage, meter._session_entries = orig
    assert not health.is_healthy("mag", "quwork")
    assert health.is_healthy("book", "sage")
    print("  [OK] meter.record 写入健康状态")


_MAIN = None


def _main():
    global _MAIN
    if _MAIN is None:
        spec = importlib.util.spec_from_file_location(
            "_cx_main_health", VAULT_DIR / "cortexia-ai.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MAIN = module
    return _MAIN


def test_failover_skips_cooled_backend():
    _fresh_state()
    cx = _main()
    cfg = {
        "primary_backend": "b",
        "llm_backends": [_backend("a", 1), _backend("b", 2)],
    }
    health.record("b", "b-m", False, error="HTTP 403 Forbidden")
    order = []

    def fake_call(system_prompt, user_prompt, api_key, btype="openai", extra="",
                  **kwargs):
        order.append(kwargs.get("backend_name"))
        return "OK-" + str(kwargs.get("backend_name"))

    orig = cx.call_llm
    cx.call_llm = fake_call
    try:
        out = cx.call_llm_with_failover(cfg, "sys", "user")
    finally:
        cx.call_llm = orig
    assert out == "OK-a", out
    assert order == ["a"], order
    print("  [OK] failover 把冷却中的主后端排后")


def test_select_call_backends_skips_cooled_chosen():
    _fresh_state()
    cx = _main()
    cfg = {"llm_backends": [_backend("a", 1), _backend("b", 2)]}
    health.record("a", "a-m", False, error="HTTP 403 Forbidden")
    chosen = cx._select_call_backends(cfg, False, "a", "a-m")
    names = [b["name"] for b in chosen]
    assert names == ["b", "a"], names
    print("  [OK] 工具循环选定的冷却后端让位给健康后端")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
