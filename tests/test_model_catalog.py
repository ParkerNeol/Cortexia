#!/usr/bin/env python3
"""test_model_catalog.py — 供应商多模型配置测试

覆盖：旧配置推导、models 数组展开、按 tier 选模型、视觉能力判断、主力模型选择。

运行:
    python tests/test_model_catalog.py
"""

import importlib.util
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_llm_ops as ops

_MAIN = None


def _main():
    global _MAIN
    if _MAIN is None:
        spec = importlib.util.spec_from_file_location("_cx_main_cat", VAULT_DIR / "cortexia-ai.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MAIN = module
    return _MAIN


def _cfg() -> dict:
    return {
        "llm_backends": [
            {
                "name": "alpha",
                "type": "openai_compat",
                "endpoint": "http://alpha",
                "api_key": "k",
                "tier": "fast",
                "priority": 1,
                "enabled": True,
                "models": [
                    {"id": "alpha-fast", "tier": "fast",
                     "supports_image": False, "multimodal": False},
                    {"id": "alpha-capable", "tier": "capable",
                     "supports_image": True, "multimodal": True},
                ],
            },
            {
                "name": "beta",
                "type": "openai_compat",
                "endpoint": "http://beta",
                "api_key": "k",
                "tier": "capable",
                "priority": 2,
                "enabled": True,
                "models": [
                    {"id": "beta-capable", "tier": "capable",
                     "supports_image": False, "multimodal": False},
                ],
            },
        ]
    }


def test_provider_models_from_array():
    cx = _main()
    models = cx._provider_models(_cfg()["llm_backends"][0])
    assert [m["id"] for m in models] == ["alpha-fast", "alpha-capable"], models
    assert models[1]["supports_image"] is True, models


def test_provider_models_legacy():
    cx = _main()
    provider = {
        "model": "m1",
        "tier": "capable",
        "supports_vision": True,
        "model_map": {"fast": "m2", "capable": "m1"},
    }
    models = cx._provider_models(provider)
    assert models[0]["id"] == "m1", models
    assert models[0]["tier"] == "capable", models
    fast = next(m for m in models if m["id"] == "m2")
    assert fast["tier"] == "fast", fast
    assert fast["supports_image"] is True, fast


def test_get_backends_for_tier_expands_models():
    cx = _main()
    cfg = _cfg()
    all_backends = cx.get_backends_for_tier(cfg)
    assert [e["model"] for e in all_backends] == [
        "alpha-fast", "alpha-capable", "beta-capable",
    ], all_backends
    alpha = next(e for e in all_backends if e["model"] == "alpha-capable")
    assert alpha["supports_vision"] is True, alpha


def test_select_call_backends_prefers_configured_op():
    cx = _main()
    cfg = _cfg()
    default = cx._select_call_backends(cfg)
    assert default[0]["model"] == "alpha-fast", default
    picked = cx._select_call_backends(cfg,
                                      backend_name="beta", model="beta-capable")
    assert picked[0]["model"] == "beta-capable", picked
    assert any(e["model"] == "alpha-fast" for e in picked[1:]), picked
    synth = cx._select_call_backends(cfg,
                                     backend_name="beta", model="beta-other")
    assert synth[0]["model"] == "beta-other", synth
    vision = cx._select_call_backends(cfg, requires_vision=True,
                                      backend_name="beta", model="beta-capable")
    assert vision and all(e.get("supports_vision") for e in vision), vision
    assert "beta-capable" not in [e["model"] for e in vision], vision
    # 选中的后端自己能看图时，带图请求仍然优先用它，不被优先级更靠前的视觉后端顶掉
    vision_pref = cx._select_call_backends(cfg, requires_vision=True,
                                           backend_name="alpha", model="alpha-capable")
    assert [e["model"] for e in vision_pref] == ["alpha-capable"], vision_pref


def test_tier_fallback_to_all_models():
    cx = _main()
    cfg = {
        "llm_backends": [{
            "name": "a", "type": "openai_compat", "tier": "capable",
            "enabled": True, "priority": 1,
            "models": [{"id": "c", "tier": "capable", "supports_image": False}],
        }]
    }
    assert [e["model"] for e in cx.get_backends_for_tier(cfg)] == ["c"]


def test_config_has_vision_backend_per_model():
    cx = _main()
    assert cx.config_has_vision_backend(_cfg()) is True
    cfg = {
        "llm_backends": [{
            "name": "a", "type": "openai_compat", "enabled": True, "priority": 1,
            "models": [{"id": "c", "tier": "capable", "supports_image": False}],
        }]
    }
    assert cx.config_has_vision_backend(cfg) is False


def test_primary_prefers_capable_model():
    cx = _main()
    primary = cx.get_primary_backend(_cfg())
    assert primary["name"] == "alpha", primary
    assert primary["model"] == "alpha-fast", primary
    assert primary["supports_vision"] is False, primary


def test_ops_backend_model_from_models():
    backend = {
        "name": "x",
        "models": [
            {"id": "f", "tier": "fast"},
            {"id": "c", "tier": "capable"},
        ],
    }
    assert ops._backend_model(backend) == "f"
    assert ops._backend_model(backend, "vision") == ""


def test_openai_chat_url_does_not_double_append():
    cx = _main()
    assert cx._openai_chat_url("https://api.test/v1") == "https://api.test/v1/chat/completions"
    assert cx._openai_chat_url("https://api.test/v1/chat/completions") == "https://api.test/v1/chat/completions"
    assert cx._openai_chat_url("https://api.test/a/completions") == "https://api.test/a/completions"


def test_model_type_and_max_tokens_override():
    cx = _main()
    cfg = {
        "llm_backends": [{
            "name": "tele",
            "type": "anthropic",
            "endpoint": "https://api.test/v1",
            "api_key": "k",
            "enabled": True,
            "priority": 1,
            "models": [{
                "id": "vl-model",
                "tier": "capable",
                "supports_image": True,
                "multimodal": True,
                "type": "openai_compat",
                "max_tokens": 4096,
            }],
        }]
    }
    entry = cx.get_backends_for_tier(cfg)[0]
    assert entry["type"] == "openai_compat", entry
    assert entry["max_tokens"] == 4096, entry
    assert entry["supports_vision"] is True, entry


def test_model_variable_resolution():
    cfg = {
        "llm_backends": [{"name": "alpha", "enabled": True, "models": [{"id": "m1"}, {"id": "m2"}]}],
        "llm_operations": {
            "chat.answer": {"model_variable": "强"},
            "router.route": {
                "model_variable": "快",
                "fallback_model_variable": "备",
                "backstop_model_variable": "兜",
            },
        },
        "llm_model_variables": {
            "强": {"backend": "alpha", "model": "m2"},
            "快": {"backend": "alpha", "model": "m1"},
            "备": {"backend": "alpha", "model": "m2"},
            "兜": {"backend": "beta", "model": "m3"},
        },
    }
    sel = ops.resolve("chat.answer", cfg)
    assert sel["backend"] == "alpha" and sel["model"] == "m2", sel
    assert sel["model_variable"] == "强"
    assert ops.operation_configured("chat.answer", cfg) is True

    fb = ops.resolve("router.route", cfg)
    assert fb["backend"] == "alpha" and fb["model"] == "m1", fb
    assert fb["fallback_backend"] == "alpha" and fb["fallback_model"] == "m2", fb
    assert fb["fallback_model_variable"] == "备"
    assert fb["backstop_backend"] == "beta" and fb["backstop_model"] == "m3", fb
    assert fb["backstop_model_variable"] == "兜"


def test_model_variable_explicit_override_and_missing():
    cfg = {
        "llm_operations": {
            "chat.answer": {"model_variable": "强", "backend": "beta", "model": "override"},
            "router.route": {"model_variable": "不存在"},
        },
        "llm_model_variables": {"强": {"backend": "alpha", "model": "m2"}},
    }
    sel = ops.resolve("chat.answer", cfg)
    assert sel["backend"] == "beta" and sel["model"] == "override", sel
    assert sel["model_variable"] == "强"

    missing = ops.resolve("router.route", cfg)
    assert missing["backend"] == "" and missing["model"] == "", missing
    assert ops.operation_configured("router.route", cfg) is False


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
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
