"""api-audit 插件入口：把 cortexia_api_audit（接口测谎仪3.0 内核）接进对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

import os
from pathlib import Path


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _root(ctx) -> Path:
    root = getattr(ctx, "cwd", None)
    if root:
        return Path(root)
    vault = getattr(ctx, "vault_dir", None)
    return Path(vault) if vault else Path.cwd()


def _vault(ctx) -> Path:
    vault = getattr(ctx, "vault_dir", None)
    return Path(vault) if vault else _root(ctx)


def _resolve(ctx, raw: str) -> str:
    """相对路径按工作区根解析，绝对路径原样返回。"""
    p = Path(os.path.expanduser(str(raw)))
    if p.is_absolute():
        return str(p)
    return str(_root(ctx) / p)


def _default_dir(ctx, kind: str) -> str:
    return str(_vault(ctx) / ".cortexia" / "api_audit" / kind)


def _trim(rows, limit=10):
    rows = list(rows or [])
    return rows[:limit]


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    try:
        import cortexia_api_audit as audit
    except Exception as exc:  # noqa: BLE001
        return _fail(f"审计引擎不可用: {exc}")

    log_raw = str(args.get("log") or "").strip()
    if not log_raw:
        return _fail("缺少 log（日志文件路径）")
    log_path = _resolve(ctx, log_raw)
    if not os.path.isfile(log_path):
        return _fail(f"日志文件不存在: {log_path}")

    config_path = str(args.get("config") or "").strip()
    try:
        cfg = audit.load_config(_resolve(ctx, config_path) if config_path else None)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"读取配置失败: {exc}")

    try:
        if tool_name == "api_audit_run":
            write_reports = bool(args.get("write_reports", True))
            out_raw = str(args.get("output_dir") or "").strip()
            alert_raw = str(args.get("alert_dir") or "").strip()
            res = audit.analyze_log(
                log_path,
                config=cfg,
                output_dir=_resolve(ctx, out_raw) if out_raw else _default_dir(ctx, "reports"),
                alert_dir=_resolve(ctx, alert_raw) if alert_raw else _default_dir(ctx, "alerts"),
                write_reports=write_reports,
            )
            # 报告路径转成可读的绝对路径，模型可回读
            res["high_risk"] = _trim(res.get("high_risk"))
            res["suspicious"] = _trim(res.get("suspicious"))
            return _ok(**res)

        if tool_name == "api_audit_suggest":
            res = audit.suggest_log(log_path, config=cfg)
            res["endpoint_profile"] = _trim(res.get("endpoint_profile"), limit=40)
            return _ok(**res)

        return _fail(f"未知工具: {tool_name}")
    except FileNotFoundError as exc:
        return _fail(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _fail(f"审计失败: {exc}")
