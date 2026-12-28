"""llm-verify 插件入口：把 cortexia_llm_verify（接口测谎仪3.0 指纹哨兵内核）接进对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _vault(ctx) -> Path:
    vault = getattr(ctx, "vault_dir", None)
    return Path(vault) if vault else Path.cwd()


def _resolve(ctx, raw: str) -> str:
    p = Path(os.path.expanduser(str(raw)))
    if p.is_absolute():
        return str(p)
    root = getattr(ctx, "cwd", None) or _vault(ctx)
    return str(Path(root) / p)


def _vault_library(ctx) -> Path:
    return _vault(ctx) / ".cortexia" / "llm_verify" / "library.json"


def _pick_library(ctx, arg: str) -> str:
    """读取用：arg > 用户库 > 内置库（不写盘）。"""
    if arg:
        return _resolve(ctx, arg)
    vp = _vault_library(ctx)
    if vp.exists():
        return str(vp)
    import cortexia_llm_verify as V
    return str(V.DEFAULT_LIBRARY)


def _ensure_writable_library(ctx, arg: str) -> str:
    """写入用：arg > 用户库（不存在则从内置库初始化副本）。"""
    if arg:
        return _resolve(ctx, arg)
    vp = _vault_library(ctx)
    if not vp.exists():
        import cortexia_llm_verify as V
        vp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(V.DEFAULT_LIBRARY, vp)
    return str(vp)


def _resolve_provider(ctx, provider: str, model: str):
    """从 .cortexia/config.json 里按供应商名解析出 OpenAI 兼容的 (base_url, api_key, model)。"""
    cfg_path = _vault(ctx) / ".cortexia" / "config.json"
    if not cfg_path.exists():
        raise FileNotFoundError(f"找不到 Cortexia 配置: {cfg_path}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    backends = cfg.get("llm_backends") or []
    name = provider.strip().lower()
    backend = next((b for b in backends if (b.get("name") or "").lower() == name), None)
    if backend is None:
        # 也允许用 model id 当 provider 名
        for b in backends:
            for m in b.get("models") or []:
                if (m.get("id") or "") == provider:
                    backend = b
                    model = model or m.get("id")
                    break
            if backend:
                break
    if backend is None:
        raise KeyError(f"没有名为 {provider!r} 的供应商；已配置: {[b.get('name') for b in backends]}")

    models = backend.get("models") or []
    mobj = next((m for m in models if m.get("id") == model), None) if model else None
    if mobj is None:
        chat = [m for m in models if (m.get("kind") or "chat") == "chat" and m.get("tier") != "embedding"]
        mobj = chat[0] if chat else (models[0] if models else None)

    import cortexia_llm_config as LLC
    api = LLC.resolve_api(backend, mobj)
    if api.get("type") != "openai_compat":
        raise ValueError(
            f"供应商 {backend.get('name')} 走的是 {api.get('type')} 协议，验真仪只支持 OpenAI 兼容端点；"
            f"请显式传 base_url（OpenAI 兼容地址）"
        )
    base_url = api.get("endpoint") or backend.get("endpoint") or ""
    api_key = backend.get("api_key") or ""
    model_id = (mobj or {}).get("id") or model or ""
    return base_url, api_key, model_id


def _endpoint_params(ctx, args):
    provider = str(args.get("provider") or "").strip()
    base_url = str(args.get("base_url") or "").strip()
    model = str(args.get("model") or "").strip()
    api_key = str(args.get("api_key") or "").strip()
    if provider:
        p_base, p_key, p_model = _resolve_provider(ctx, provider, model)
        base_url = base_url or p_base
        api_key = api_key or p_key
        model = model or p_model
    if not base_url or not model:
        raise ValueError("需要 base_url + model，或直接用 provider")
    return base_url, api_key, model


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    try:
        import cortexia_llm_verify as V
    except Exception as exc:  # noqa: BLE001
        return _fail(f"验真引擎不可用: {exc}")

    if tool_name == "llm_verify_library":
        try:
            lib = _pick_library(ctx, str(args.get("library") or "").strip())
            return _ok(**V.library_info(lib))
        except Exception as exc:  # noqa: BLE001
            return _fail(f"读取指纹库失败: {exc}")

    try:
        base_url, api_key, model = _endpoint_params(ctx, args)
    except Exception as exc:  # noqa: BLE001
        return _fail(str(exc))

    try:
        timeout = int(args.get("timeout") or 600)
    except (TypeError, ValueError):
        timeout = 600
    timeout = max(5, min(timeout, 900))

    if tool_name == "llm_verify":
        lib = _pick_library(ctx, str(args.get("library") or "").strip())
        try:
            res = V.verify_endpoint(base_url, model, api_key=api_key, library=lib, timeout=timeout)
            return _ok(**res)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"验真失败: {exc}")

    if tool_name == "llm_verify_enroll":
        name = str(args.get("name") or "").strip()
        if not name:
            return _fail("缺少 name（收录到库里的名字）")
        lib = _ensure_writable_library(ctx, str(args.get("library") or "").strip())
        try:
            res = V.verify_endpoint(base_url, model, api_key=api_key, library=lib, timeout=timeout, enroll=name)
            return _ok(**res)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"收录失败: {exc}")

    return _fail(f"未知工具: {tool_name}")
