#!/usr/bin/env python3
"""cortexia_llm_drift — LLM 供应商漂移监测（验真接进主动式防线）

对一个 OpenAI 兼容供应商做「轻量指纹巡检」：每隔一段时间打一次切分回显探针 +
风格基线，和建档时的指纹比对。tokenizer 切分一变（换模型/降级/套壳），立即
判定漂移，走 outbox 主动告警。需要点名具体是谁时再调一次完整验真
（cortexia_llm_verify），那一步慢，但这里的巡检只要 1~2 个请求。

分工：
- 巡检（drift）：快、便宜、频繁，只判「变没变」；
- 验真（verify）：慢、准、按需，判「变成谁了」。

状态落在 .cortexia/llm_drift_state.json。配置在 .cortexia/proactive.json 的
llm_drift 段（见 DEFAULT_CONFIG）。

命令行（不进 cortexia-ai.py，避免动大文件）：
    python cortexia_llm_drift.py status
    python cortexia_llm_drift.py providers
    python cortexia_llm_drift.py check            # 巡检一个到期供应商
    python cortexia_llm_drift.py check --all      # 巡检全部
    python cortexia_llm_drift.py verify <供应商名>  # 对该供应商跑完整验真
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox

DEFAULT_CONFIG = {
    "enabled": True,
    "interval_hours": 12,
    "providers": [],          # 空 = 自动选所有 OpenAI 兼容的 chat 供应商
    "timeout_s": 8,           # 单请求超时（秒）；巡检要快，别用 600
    "style": True,            # 是否附加风格基线（多 1 个请求）
    "style_drop": 0.72,       # 风格相似度低于此判漂移
    "alert": True,
    "max_per_tick": 1,
}

_STATE_NAME = "llm_drift_state.json"


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------

def state_path(root: str | Path | None = None) -> Path:
    return Path(root or outbox.VAULT_DIR) / ".cortexia" / _STATE_NAME


def _config_file(root: str | Path | None = None) -> Path:
    return Path(root or outbox.VAULT_DIR) / ".cortexia" / "config.json"


def load_config(root: str | Path | None = None) -> dict:
    """从 proactive.json 的 llm_drift 段取配置，套默认值。"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = outbox.load_config(root).get("llm_drift") or {}
        if isinstance(raw, dict):
            cfg.update(raw)
    except Exception:
        pass
    return cfg


def _read_state(root: str | Path | None = None) -> dict:
    p = state_path(root)
    if not p.exists():
        return {"cursor": 0, "providers": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"cursor": 0, "providers": {}}
        data.setdefault("cursor", 0)
        data.setdefault("providers", {})
        return data
    except Exception:
        return {"cursor": 0, "providers": {}}


def _write_state(state: dict, root: str | Path | None = None) -> None:
    outbox.atomic_write_json(state_path(root), state)


# ---------------------------------------------------------------------------
# 供应商解析
# ---------------------------------------------------------------------------

def _load_cortexia_config(root: str | Path | None = None) -> dict:
    p = _config_file(root)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _chat_model(backend: dict):
    models = backend.get("models") or []
    chat = [m for m in models if (m.get("kind") or "chat") == "chat" and m.get("tier") != "embedding"]
    return chat[0] if chat else (models[0] if models else None)


def iter_openai_providers(config: dict):
    """产出所有 OpenAI 兼容的 chat 供应商名。"""
    for b in config.get("llm_backends") or []:
        try:
            import cortexia_llm_config as LLC
            api = LLC.resolve_api(b, _chat_model(b))
        except Exception:
            continue
        if api.get("type") == "openai_compat" and b.get("name"):
            yield b.get("name")


def resolve_provider(config: dict, name: str, model: str = "") -> dict:
    """按供应商名解析出 {name, base_url, api_key, model}；非 OpenAI 兼容会抛错。"""
    backends = config.get("llm_backends") or []
    backend = next((b for b in backends if (b.get("name") or "").lower() == (name or "").lower()), None)
    if backend is None:
        raise KeyError(f"没有名为 {name!r} 的供应商；已配置: {[b.get('name') for b in backends]}")
    mobj = None
    if model:
        mobj = next((m for m in backend.get("models") or [] if m.get("id") == model), None)
    if mobj is None:
        mobj = _chat_model(backend)
    import cortexia_llm_config as LLC
    api = LLC.resolve_api(backend, mobj)
    if api.get("type") != "openai_compat":
        raise ValueError(f"供应商 {name} 走 {api.get('type')} 协议，验真/巡检只支持 OpenAI 兼容端点")
    return {
        "name": backend.get("name"),
        "base_url": (api.get("endpoint") or backend.get("endpoint") or "").rstrip("/"),
        "api_key": backend.get("api_key") or "",
        "model": (mobj or {}).get("id") or model or "",
    }


def _target_providers(root: str | Path | None, dcfg: dict) -> list[str]:
    config = _load_cortexia_config(root)
    if not config:
        return []
    wanted = dcfg.get("providers") or []
    if wanted:
        return list(wanted)
    return list(iter_openai_providers(config))


# ---------------------------------------------------------------------------
# 轻量指纹
# ---------------------------------------------------------------------------

def _fingerprint(tokens: list, style: dict | None) -> str:
    payload = {"tokens": tokens, "style": style}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _name_by_echo(tokens: list, library: dict) -> tuple:
    """拿单条回显 token 在参考库里找最像的模型（offline，不发请求）。返回 (name, sim)。"""
    try:
        import cortexia_llm_verify as V
        from cortexia_llm_verify import verify as VV
    except Exception:
        return (None, 0.0)
    best, best_sim = None, 0.0
    for name, m in (library.get("models") or {}).items():
        lib_tokens = None
        bat = (m.get("tokenizer_battery") or {}).get("probes") or {}
        if bat.get("mixed", {}).get("tokens"):
            lib_tokens = bat["mixed"]["tokens"]
        elif (m.get("tokenizer") or {}).get("tokens"):
            lib_tokens = m["tokenizer"]["tokens"]
        if not lib_tokens:
            continue
        sim = VV.seq_boundary_sim(tokens, lib_tokens)
        if sim > best_sim:
            best, best_sim = name, sim
    return (best, round(best_sim, 3))


def probe_once(base_url: str, api_key: str, model: str, timeout: int, want_style: bool) -> dict:
    """一次轻量巡检：回显切分 + 可选风格。不发 dialect 那 7 个请求。"""
    import cortexia_llm_verify.sentinel as S

    cfg = {"upstream": base_url, "api_key": api_key, "model": model, "timeout": int(timeout)}
    mixed_text = "Cortexia·𠮷-field©α→β「2026」"
    echo = S.probe_one_echo(cfg, mixed_text)
    out = {"ok": bool(echo.get("ok")), "tokens": echo.get("tokens") if echo.get("ok") else None,
           "reason": echo.get("reason", ""), "style": None}
    if want_style:
        st = S.probe_style(cfg)
        out["style"] = st.get("features") if st.get("ok") else None
    return out


# ---------------------------------------------------------------------------
# 巡检一个供应商
# ---------------------------------------------------------------------------

def check_provider(name: str, root: str | Path | None = None, now: datetime | None = None,
                   dcfg: dict | None = None, push_alert: bool = True) -> dict:
    now = outbox.as_cst(now) or outbox.now_cst()
    dcfg = dcfg or load_config(root)
    config = _load_cortexia_config(root)
    try:
        target = resolve_provider(config, name)
    except Exception as exc:  # noqa: BLE001
        return {"provider": name, "error": str(exc)}

    state = _read_state(root)
    prov = state["providers"].setdefault(name, {"baseline": None, "history": []})

    probe = probe_once(target["base_url"], target["api_key"], target["model"],
                       int(dcfg.get("timeout_s", 8)), bool(dcfg.get("style", True)))
    library = {}
    try:
        import cortexia_llm_verify as V
        library = V.load_library(dcfg.get("library")) if dcfg.get("library") else V.load_library()
    except Exception:
        library = {}
    cur_model, cur_sim = _name_by_echo(probe["tokens"], library) if probe.get("ok") else (None, 0.0)
    fp = _fingerprint(probe.get("tokens") or [], probe.get("style"))

    entry = {
        "at": outbox.to_iso(now),
        "ok": probe.get("ok"),
        "tokens_count": len(probe.get("tokens") or []),
        "model_guess": cur_model,
        "model_sim": cur_sim,
        "fingerprint": fp[:16],
        "style": probe.get("style"),
        "reason": probe.get("reason", ""),
    }

    baseline = prov.get("baseline")
    verdict = "calibrated"
    reasons: list[str] = []
    style_sim = None
    if baseline is None:
        if not probe.get("ok"):
            verdict = "unreachable"
            reasons.append(probe.get("reason") or "探针失败")
        else:
            prov["baseline"] = {"tokens": probe["tokens"], "style": probe.get("style"),
                                "model_guess": cur_model, "at": outbox.to_iso(now), "fingerprint": fp}
            verdict = "calibrated"
            reasons.append("首次巡检：已记为基线指纹")
    elif not probe.get("ok"):
        verdict = "unreachable"
        reasons.append(probe.get("reason") or "探针失败（可能限流/宕机，暂不判漂移）")
    else:
        base_tokens = baseline.get("tokens") or []
        token_changed = bool(base_tokens) and probe.get("tokens") != base_tokens
        model_changed = bool(baseline.get("model_guess")) and cur_model and cur_model != baseline.get("model_guess")
        style_drift = False
        if dcfg.get("style", True) and baseline.get("style") and probe.get("style"):
            import cortexia_llm_verify.sentinel as S
            style_sim = round(S.style_similarity(baseline["style"], probe["style"]), 3)
            style_drift = style_sim < float(dcfg.get("style_drop", 0.72))
        if token_changed or model_changed or style_drift:
            verdict = "drift"
            if token_changed:
                reasons.append(f"切分指纹变了（{len(base_tokens)} → {len(probe.get('tokens') or [])} tokens）")
            if model_changed:
                reasons.append(f"识别结果变了（{baseline.get('model_guess')} → {cur_model}）")
            if style_drift:
                reasons.append(f"风格相似度 {style_sim} 低于阈值")
        else:
            verdict = "consistent"
            reasons.append("指纹一致")

    prov["history"] = (prov.get("history") or [])[-30:] + [{**entry, "verdict": verdict, "reasons": reasons}]
    prov["last_probe_at"] = outbox.to_iso(now)
    prov["last_verdict"] = verdict
    prov["last_model_guess"] = cur_model
    prov["last_style_sim"] = style_sim
    prov["baseline_model"] = (prov.get("baseline") or {}).get("model_guess")
    prov["last_reasons"] = reasons
    if verdict == "drift":
        prov["drift_count"] = int(prov.get("drift_count", 0)) + 1
        prov["last_drift_at"] = outbox.to_iso(now)

    _write_state(state, root)

    alert_item = None
    if verdict == "drift" and push_alert and dcfg.get("alert", True):
        alert_item = _push_drift_alert(name, reasons, entry, root, now)

    return {"provider": name, "verdict": verdict, "reasons": reasons, "model_guess": cur_model,
            "baseline_model": prov.get("baseline_model"), "alert_id": (alert_item or {}).get("id")}


def _push_drift_alert(name, reasons, entry, root, now) -> dict | None:
    body = "\n".join([
        f"供应商 {name} 的接口指纹和建档基线对不上了，疑似被换模型/降级/套壳：",
        *[f"- {r}" for r in reasons],
        "",
        f"当前识别：{entry.get('model_guess') or '未知'}（相似 {entry.get('model_sim')}）",
        f"指纹摘要：{entry.get('fingerprint')}",
        "可跑完整验真确认到底变成了谁：python cortexia_llm_drift.py verify " + name,
    ])
    key = f"llm_drift:{name}:{(entry.get('model_guess') or 'unknown')}:{now.strftime('%Y%m%d')}"
    try:
        return outbox.enqueue("llm_drift", key, f"LLM 供应商漂移：{name}", body,
                             priority="high", root=root, now=now)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 完整验真（按需，慢）
# ---------------------------------------------------------------------------

def verify_provider(name: str, root: str | Path | None = None, model: str = "",
                    enroll: str = "", root_now: datetime | None = None) -> dict:
    now = outbox.as_cst(root_now) or outbox.now_cst()
    config = _load_cortexia_config(root)
    try:
        target = resolve_provider(config, name, model=model)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    import cortexia_llm_verify as V
    lib = V.DEFAULT_LIBRARY
    state = _read_state(root)
    prov = state["providers"].setdefault(name, {"baseline": None, "history": []})
    try:
        res = V.verify_endpoint(target["base_url"], target["model"], api_key=target["api_key"],
                                library=str(lib), timeout=600, enroll=(enroll or None))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"验真失败: {exc}"}
    prov["last_verify"] = {"at": outbox.to_iso(now), "verdict": res.get("verdict"),
                           "matched": res.get("matched"), "reason": res.get("reason"),
                           "fingerprint": res.get("fingerprint_sha256", "")[:16]}
    prov["last_probe_at"] = outbox.to_iso(now)
    _write_state(state, root)
    return {"ok": True, **res}


# ---------------------------------------------------------------------------
# 守护进程入口
# ---------------------------------------------------------------------------

def due_providers(root: str | Path | None, dcfg: dict, now: datetime, state: dict) -> list[str]:
    interval = timedelta(hours=float(dcfg.get("interval_hours", 12)))
    names = _target_providers(root, dcfg)
    due = []
    for name in names:
        prov = (state.get("providers") or {}).get(name) or {}
        last = outbox.parse_iso(prov.get("last_probe_at", ""))
        if last is None or now - last >= interval:
            due.append(name)
    return due


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, dry_run: bool = False) -> dict:
    now = outbox.as_cst(now) or outbox.now_cst()
    dcfg = load_config(root)
    if not dcfg.get("enabled", True):
        return {"enabled": False}
    state = _read_state(root)
    due = due_providers(root, dcfg, now, state)
    if dry_run:
        return {"dry_run": True, "due": due, "targets": _target_providers(root, dcfg)}
    if not due:
        return {"due": 0, "targets": len(_target_providers(root, dcfg))}
    n = max(1, int(dcfg.get("max_per_tick", 1)))
    cursor = int(state.get("cursor", 0))
    picked = [due[(cursor + i) % len(due)] for i in range(min(n, len(due)))]
    state["cursor"] = (cursor + len(picked)) % max(1, len(due))
    _write_state(state, root)
    results = []
    for name in picked:
        try:
            results.append(check_provider(name, root=root, now=now, dcfg=dcfg))
        except Exception as exc:  # noqa: BLE001
            results.append({"provider": name, "error": f"{type(exc).__name__}: {exc}"})
    return {"checked": results, "due_after": max(0, len(due) - len(picked))}


# ---------------------------------------------------------------------------
# 状态汇总（health-check 用）
# ---------------------------------------------------------------------------

def status(root: str | Path | None = None) -> dict:
    dcfg = load_config(root)
    state = _read_state(root)
    providers = []
    config = _load_cortexia_config(root)
    targets = _target_providers(root, dcfg)
    for name in targets:
        prov = (state.get("providers") or {}).get(name) or {}
        lv = prov.get("last_verify") or {}
        providers.append({
            "name": name,
            "last_probe_at": prov.get("last_probe_at"),
            "last_verdict": prov.get("last_verdict"),
            "baseline_model": prov.get("baseline_model"),
            "last_model_guess": prov.get("last_model_guess"),
            "drift_count": prov.get("drift_count", 0),
            "last_drift_at": prov.get("last_drift_at"),
            "last_verify": lv or None,
            "last_reasons": prov.get("last_reasons") or [],
        })
    drifted = [p for p in providers if p.get("last_verdict") == "drift"]
    return {
        "enabled": bool(dcfg.get("enabled", True)),
        "interval_hours": dcfg.get("interval_hours"),
        "configured_providers": len(config.get("llm_backends") or []),
        "targets": len(targets),
        "providers": providers,
        "drifted": [p["name"] for p in drifted],
    }


def format_status(st: dict) -> str:
    lines = ["[接口验真 · 供应商漂移]"]
    if not st.get("enabled"):
        lines.append("  已关闭（proactive.json → llm_drift.enabled=false）")
        return "\n".join(lines)
    lines.append(f"  监测 {st.get('targets', 0)} 个 OpenAI 兼容供应商，间隔 {st.get('interval_hours')}h；"
                 f"已发现漂移 {len(st.get('drifted') or [])} 个")
    provs = st.get("providers") or []
    if not provs:
        lines.append("  还没有巡检记录（守护进程到期后会跑，或手动 python cortexia_llm_drift.py check）")
        return "\n".join(lines)
    for p in provs:
        tag = {"drift": "⚠ 漂移", "consistent": "一致", "calibrated": "已建档",
               "unreachable": "探针失败", None: "未检"}.get(p.get("last_verdict"), p.get("last_verdict"))
        extra = ""
        if p.get("baseline_model") and p.get("last_model_guess") and p["baseline_model"] != p["last_model_guess"]:
            extra = f"（{p['baseline_model']} → {p['last_model_guess']}）"
        elif p.get("last_model_guess"):
            extra = f"（{p['last_model_guess']}）"
        lines.append(f"  - {p['name']}: {tag}{extra}  最近巡检 {p.get('last_probe_at') or '-'}"
                     + (f"  漂移 {p['drift_count']} 次" if p.get('drift_count') else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="LLM 供应商漂移监测")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("providers")
    c = sub.add_parser("check")
    c.add_argument("--all", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("name")
    v.add_argument("--model", default="")
    v.add_argument("--enroll", default="")
    args = ap.parse_args()

    if args.cmd == "status":
        print(format_status(status()))
    elif args.cmd == "providers":
        config = _load_cortexia_config(None)
        print("OpenAI 兼容供应商：", list(iter_openai_providers(config)))
    elif args.cmd == "check":
        dcfg = load_config(None)
        if args.all:
            state = _read_state(None)
            for name in _target_providers(None, dcfg):
                print(check_provider(name, dcfg=dcfg))
        else:
            print(run())
    elif args.cmd == "verify":
        res = verify_provider(args.name, model=args.model, enroll=args.enroll)
        print(json.dumps({k: res.get(k) for k in ("ok", "verdict", "matched", "reason",
                                                  "fingerprint_sha256", "enrolled", "error")},
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
