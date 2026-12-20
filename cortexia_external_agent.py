#!/usr/bin/env python3
"""cortexia_external_agent — 外部 Agent 平台调度

把任务派给本机装好的外部 CLI agent（当前支持 CodeBuddy Code / WorkBuddy），
在后台监督执行，完成后做验收，验收通过的结果写回链图。

约定：
  - 只走平台官方 CLI，不做逆向、不自动登录；没登录时如实报「未登录」
  - 每次运行的状态落在 .cortexia/external_runs/<run_id>.json，
    原始事件流落在 <run_id>.jsonl
  - 验收优先客观检查（测试/构建/期望文件），否则交给 LLM 评审并记理由
  - 默认在独立的临时工作目录里跑，只有显式传 cwd 才碰已有工程

CLI:
    python cortexia_external_agent.py list
    python cortexia_external_agent.py status [run_id]
    python cortexia_external_agent.py accept <run_id> [--mode auto|objective|llm]
    python cortexia_external_agent.py cancel <run_id>
    python cortexia_external_agent.py dispatch "<任务>" [--platform codebuddy] [--cwd 路径]
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

import cortexia_external_agent_spec as spec

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()

RUNS_DIRNAME = "external_runs"
DEFAULT_TIMEOUT_SECONDS = 600
MIN_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 3600
MAX_RESULT_CHARS = 20000
MAX_STEPS_KEPT = 100
MAX_LOG_CHARS = 200000

_lock = threading.RLock()
_procs: dict[str, subprocess.Popen] = {}
_sdk_runs: dict[str, dict] = {}
_cancelled: set[str] = set()

ACCEPT_SYSTEM = """你是任务验收员。根据用户交给外部 agent 的任务、它的最终回答和执行过的步骤，
判断任务是否真正完成。只输出 JSON：
{"passed": true/false, "reason": "一到两句理由", "keywords": ["关键词", ...]}

规则：
- 只按任务本身的要求判断，不因为回答很详细就判通过。
- 任务要求产出文件/代码/改动，但步骤里没有对应写入动作且回答也没给出结果 → 不通过。
- keywords 给 3-5 个便于以后检索的专业术语（中英文均可）。"""

# CodeBuddy 结果里的 errors_info.category → 中文提示
_ERROR_CATEGORIES = {
    "auth": "鉴权失败（CLI 未登录或凭据过期）",
    "quota": "额度/配额用尽",
    "network": "网络错误",
    "model_service": "模型服务异常",
    "cancelled": "已取消",
    "internal": "内部错误",
}

_RESULT_SUBTYPES = {
    "error_during_execution": "执行期间出错",
    "error_max_turns": "超过最大轮次（--max-turns）",
    "error_max_budget_usd": "超过费用预算",
}


def _now_iso() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def _runs_dir(root: str | Path | None = None) -> Path:
    base = Path(root or VAULT_DIR)
    path = base / ".cortexia" / RUNS_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run_path(run_id: str, root: str | Path | None = None) -> Path:
    return _runs_dir(root) / f"{run_id}.json"


def _log_path(run_id: str, root: str | Path | None = None) -> Path:
    return _runs_dir(root) / f"{run_id}.jsonl"


def _read_state(run_id: str, root: str | Path | None = None) -> dict | None:
    path = _run_path(run_id, root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_state(run: dict, root: str | Path | None = None) -> None:
    path = _run_path(run["id"], root)
    payload = json.dumps(run, ensure_ascii=False, indent=2)
    with _lock:
        for attempt in range(6):
            tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows 上读者正打开目标文件时 replace 会失败，稍等重试
                time.sleep(0.02 * (attempt + 1))
            except OSError:
                time.sleep(0.02 * (attempt + 1))
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
        try:
            path.write_text(payload, encoding="utf-8")
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 平台适配
# ---------------------------------------------------------------------------

def _config_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "external_agents.json"


def _read_config_file(root: str | Path | None = None) -> dict:
    try:
        data = json.loads(_config_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _normalized_config(root: str | Path | None = None) -> dict:
    """读取并规整配置（兼容旧版平铺格式），始终返回 {"version", "agents"}。"""
    return spec.normalize_config(_read_config_file(root))


def _agent_for(root: str | Path | None, platform: str = "codebuddy") -> dict | None:
    return spec.find_agent(_normalized_config(root), platform)


def _primary_agent(root: str | Path | None = None) -> dict:
    """设置页默认展示的那条配置（codebuddy）。"""
    return _agent_for(root, "codebuddy") or spec.normalize_agent(
        {"id": "codebuddy", "adapter": "codebuddy_cli"})


def _config(root: str | Path | None = None) -> dict:
    """派发/构造命令时读主 agent 的平铺字段（向后兼容旧调用）。"""
    return _primary_agent(root)


# ---------------------------------------------------------------------------
# 设置页用：read / save / test
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "codebuddy_path": "",
    "model": "",
    "max_turns": 0,
    "permission_mode": "auto",
    "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
}

VALID_PERMISSION_MODES = list(spec.VALID_PERMISSION_MODES)

KNOWN_MODELS = list(spec.KNOWN_MODELS)


def _codebuddy_version(exe: str) -> str:
    if not exe:
        return ""
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return ""
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    return lines[0] if lines else ""


def _normalize_config(raw: dict) -> dict:
    """单条 agent 的规整（旧调用方兼容）：把平铺字段映射到规范 agent。"""
    agent = spec.normalize_agent({
        "id": "codebuddy",
        "adapter": "codebuddy_cli",
        "command": (raw or {}).get("codebuddy_path") or "",
        "model": (raw or {}).get("model") or "",
        "max_turns": (raw or {}).get("max_turns") or 0,
        "permission_mode": (raw or {}).get("permission_mode") or "auto",
        "timeout_seconds": (raw or {}).get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS,
        "extra_args": (raw or {}).get("extra_args") or [],
    })
    return {
        "codebuddy_path": agent["command"],
        "model": agent["model"],
        "max_turns": agent["max_turns"],
        "permission_mode": agent["permission_mode"],
        "timeout_seconds": agent["timeout_seconds"],
        "extra_args": agent["extra_args"],
    }


def get_settings(root: str | Path | None = None) -> dict:
    """返回设置页需要的完整状态：配置 + 实际探测到的 CLI。"""
    base = Path(root or VAULT_DIR)
    config = _normalized_config(base)
    primary = _primary_agent(base)
    raw = _flat_agent_view(primary)
    detected_exe = find_codebuddy(base) or ""
    if raw["codebuddy_path"] and Path(raw["codebuddy_path"]).exists():
        exe = raw["codebuddy_path"]
        source = "config"
    else:
        exe = detected_exe
        source = "auto" if detected_exe else ""

    ad_view = spec.adapter_view("codebuddy_cli") or {}
    sdk_agent = _agent_for(base, "codebuddy-sdk")
    sdk_view = spec.adapter_view("codebuddy_sdk") or {}
    return {
        "config": raw,
        "agent": {
            "id": primary.get("id", "codebuddy"),
            "name": primary.get("name", ""),
            "adapter": primary.get("adapter", "codebuddy_cli"),
            "enabled": bool(primary.get("enabled", True)),
        },
        "configPath": str(_config_path(base)),
        "resolved": {
            "executable": exe,
            "source": source,
            "available": bool(exe),
            "version": _codebuddy_version(exe),
            "headless": True,
        },
        "sdk": {
            "installed": _sdk_available(),
            "version": _sdk_version(),
            "package": SDK_DIST,
            "agentId": sdk_agent.get("id", "codebuddy-sdk") if sdk_agent else "codebuddy-sdk",
            "enabled": bool(sdk_agent.get("enabled", False)) if sdk_agent else False,
            "note": str(sdk_view.get("note") or ""),
            "missingNote": str(sdk_view.get("missingNote") or ""),
        },
        "platforms": list_platforms(base),
        "autoAccept": bool(config.get("auto_accept", False)),
        "specVersion": spec.AGENT_SPEC_VERSION,
        "adapters": spec.adapters_view(),
        "models": list(ad_view.get("models") or KNOWN_MODELS),
        "permissionModes": list(ad_view.get("permissionModes") or VALID_PERMISSION_MODES),
        "defaults": dict(DEFAULT_CONFIG),
        "loginHint": str(ad_view.get("loginHint") or ""),
    }


def _flat_agent_view(agent: dict) -> dict:
    """规范 agent → 设置页表单用的平铺字段。"""
    return {
        "codebuddy_path": agent.get("command", ""),
        "model": agent.get("model", ""),
        "max_turns": int(agent.get("max_turns") or 0),
        "permission_mode": agent.get("permission_mode", "auto"),
        "timeout_seconds": int(agent.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS),
        "extra_args": list(agent.get("extra_args") or []),
    }


def _write_config(config: dict, base: Path) -> None:
    """写配置：先备份旧文件，再写规范结构。"""
    path = _config_path(base)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            backup_dir = base / ".cortexia" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            shutil.copyfile(path, backup_dir / f"external_agents-{stamp}.json")
    except OSError:
        pass
    path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _validate_agent_commands(config: dict) -> None:
    for agent in config.get("agents", []):
        command = str(agent.get("command") or "").strip()
        if not command:
            continue
        # 只是命令名时交给 PATH 查找；带路径分隔符的要求文件存在
        if os.sep not in command and "/" not in command:
            continue
        if not _expand_candidate(command).exists():
            raise ValueError(f"{agent.get('id')}: CLI 路径不存在: {command}")


def save_settings(patch: dict, root: str | Path | None = None) -> dict:
    """保存主 agent（codebuddy）配置：只更新传入的字段，其余保留。写前备份。

    patch 也支持直接传 {"agents": [...]} 整体替换（高级用法）。
    """
    base = Path(root or VAULT_DIR)
    config = _normalized_config(base)

    if isinstance((patch or {}).get("agent_id"), str) and patch["agent_id"].strip():
        # 按 agent id 局部更新（如启停 SDK 平台）
        agent_id = patch["agent_id"].strip()
        fields = {k: v for k, v in patch.items() if k != "agent_id"}
        update_agent(agent_id, fields, base)
        return get_settings(base)

    if isinstance((patch or {}).get("agents"), (list, dict)):
        config = spec.normalize_config({"agents": patch["agents"]})
    else:
        patch = patch if isinstance(patch, dict) else {}
        allowed = {"codebuddy_path", "model", "max_turns", "permission_mode",
                   "timeout_seconds", "extra_args", "command", "env", "name",
                   "enabled"}
        for agent in config["agents"]:
            if agent.get("adapter") != "codebuddy_cli":
                continue
            for key in allowed:
                if key not in patch:
                    continue
                if key == "codebuddy_path":
                    agent["command"] = str(patch[key] or "").strip()
                elif key == "command":
                    agent["command"] = str(patch[key] or "").strip()
                elif key == "extra_args":
                    agent["extra_args"] = patch[key]
                else:
                    agent[key] = patch[key]
            # 重新规整以保证范围/枚举合法
            fixed = spec.normalize_agent(agent)
            agent.update(fixed)
            break
        config = spec.normalize_config({"agents": config["agents"]})
    if "auto_accept" in (patch or {}):
        config["auto_accept"] = bool(patch["auto_accept"])

    _validate_agent_commands(config)
    _write_config(config, base)
    return get_settings(base)


def list_agents(root: str | Path | None = None) -> dict:
    """当前配置里的全部 agent。"""
    base = Path(root or VAULT_DIR)
    return {"ok": True, "agents": _normalized_config(base)["agents"]}


def add_agent(agent: dict, root: str | Path | None = None) -> dict:
    """按规范新增一条 agent。只需 adapter（id 默认用 adapter 的 default_id）。"""
    base = Path(root or VAULT_DIR)
    config = _normalized_config(base)
    agent = agent if isinstance(agent, dict) else {}
    if not agent.get("adapter"):
        raise ValueError("新增 agent 只需要 adapter（见 external-agent spec）")
    adapter_id = str(agent["adapter"])
    if adapter_id not in spec.AGENT_ADAPTERS:
        raise ValueError(f"未知 adapter: {adapter_id}（可用: {', '.join(spec.AGENT_ADAPTERS)}）")
    normalized = spec.normalize_agent(agent)
    if any(a.get("id") == normalized["id"] for a in config["agents"]):
        raise ValueError(f"agent id 已存在: {normalized['id']}")
    default_id = (spec.AGENT_ADAPTERS.get(adapter_id) or {}).get("default_id")
    # 用新条目替换同 adapter 的默认禁用占位
    config["agents"] = [
        a for a in config["agents"]
        if not (a.get("adapter") == normalized["adapter"]
                and a.get("enabled") is False
                and a.get("command") == ""
                and a.get("id") == default_id)
    ]
    config["agents"].append(normalized)
    config = spec.normalize_config({"agents": config["agents"]})
    _validate_agent_commands(config)
    _write_config(config, base)
    return {"ok": True, "agent": spec.find_agent(config, normalized["id"]),
            "agents": config["agents"]}


def update_agent(agent_id: str, patch: dict, root: str | Path | None = None) -> dict:
    """修改一条 agent（按 id 定位）。"""
    base = Path(root or VAULT_DIR)
    agent_id = str(agent_id or (patch or {}).get("id") or "").strip()
    if not agent_id:
        raise ValueError("缺少 agent id")
    config = _normalized_config(base)
    current = next((a for a in config["agents"] if a.get("id") == agent_id), None)
    if current is None:
        raise ValueError(f"未找到 agent: {agent_id}")
    patch = patch if isinstance(patch, dict) else {}
    merged = dict(current)
    merged.update({k: v for k, v in patch.items() if v is not None})
    merged["id"] = agent_id
    config["agents"] = [
        spec.normalize_agent(merged) if a.get("id") == agent_id else a
        for a in config["agents"]
    ]
    config = spec.normalize_config({"agents": config["agents"]})
    _validate_agent_commands(config)
    _write_config(config, base)
    return {"ok": True, "agent": spec.find_agent(config, agent_id),
            "agents": config["agents"]}


def remove_agent(agent_id: str, root: str | Path | None = None) -> dict:
    """删除一条 agent。如果它是该适配器最后一条，保留一个禁用占位。"""
    base = Path(root or VAULT_DIR)
    agent_id = str(agent_id or "").strip()
    if not agent_id:
        raise ValueError("缺少 agent id")
    config = _normalized_config(base)
    target = next((a for a in config["agents"] if a.get("id") == agent_id), None)
    if target is None:
        raise ValueError(f"未找到 agent: {agent_id}")
    remaining = [a for a in config["agents"] if a.get("id") != agent_id]
    adapter_id = target.get("adapter")
    if not any(a.get("adapter") == adapter_id for a in remaining):
        placeholder_id = (spec.AGENT_ADAPTERS.get(adapter_id) or {}).get("default_id") or agent_id
        remaining.append(spec.normalize_agent(
            {"id": placeholder_id, "adapter": adapter_id, "enabled": False}))
    config = spec.normalize_config({"agents": remaining})
    _write_config(config, base)
    return {"ok": True, "removed": agent_id, "agents": config["agents"]}


def test_connection(patch: dict | None = None, root: str | Path | None = None) -> dict:
    """探测外部智能体 CLI 是否可用 + 是否已登录。

    patch 用于「还没保存时先测一下」：可传 codebuddy_path / command /
    permission_mode，支持多 agent 时也传 agent（id）。
    """
    base = Path(root or VAULT_DIR)
    agent = _primary_agent(base)
    if patch:
        patched = dict(agent)
        for key in ("codebuddy_path", "command", "permission_mode", "model",
                    "extra_args", "env", "timeout_seconds"):
            if key in patch and patch[key] is not None:
                if key == "codebuddy_path":
                    patched["command"] = str(patch[key] or "").strip()
                else:
                    patched[key] = patch[key]
        agent = spec.normalize_agent(patched)
    adapter_id = agent.get("adapter") or "codebuddy_cli"
    adapter = spec.AGENT_ADAPTERS.get(adapter_id) or {}
    if not adapter.get("headless"):
        return {"ok": False, "available": False, "version": "", "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": f"{adapter.get('title', adapter_id)} 不支持无头派发："
                         f"{adapter.get('description', '')}"}
    if str(adapter.get("kind") or "cli") == "sdk":
        return _test_sdk_connection(agent, adapter, base)
    exe = (agent.get("command") or "").strip() or (find_codebuddy(base) or "")
    if not exe or not Path(exe).exists():
        return {"ok": False, "available": False, "version": "", "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": f"找不到 {adapter.get('title', adapter_id)} CLI 可执行文件: "
                         f"{exe or '（未配置）'}"}
    version = _codebuddy_version(exe)
    probe = adapter.get("probe") or {}
    cmd = build_cli_command(agent, str(probe.get("prompt") or "只回答：ok"),
                            output_format="json", for_probe=True,
                            permission_mode=str(probe.get("permission_mode") or "plan"))
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, env=_agent_env(agent),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "available": True, "version": version, "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": "CLI 探测超时（60 秒），可稍后重试；老版本 CLI 首次调用可能较慢"}
    except OSError as exc:
        return {"ok": False, "available": True, "version": version, "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": f"启动 CLI 失败: {exc}"}
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if "Authentication required" in text or "Please use /login" in text:
        return {"ok": False, "available": True, "version": version, "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": "CLI 未登录：请在本机终端运行 codebuddy 完成 /login"}
    items: list = []
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        data = None
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = [data]
    else:
        # 容错：逐行 JSON（部分版本/包装器按行输出事件）
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                items.append(obj)
    res = next((i for i in items if isinstance(i, dict) and i.get("type") == "result"), None)
    if res is None:
        err_text = text.strip()[:300]
        return {"ok": False, "available": True, "version": version, "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": f"CLI 没有返回 result 事件（exit={proc.returncode}）: {err_text}"}
    failed = bool(res.get("is_error")) or str(res.get("subtype") or "success") != "success"
    if failed:
        return {"ok": False, "available": True, "version": version, "loggedIn": True,
                "agent": agent.get("id", ""),
                "error": f"CLI 返回失败: {res.get('subtype') or proc.returncode}"}
    return {"ok": True, "available": True, "version": version, "loggedIn": True,
            "agent": agent.get("id", ""),
            "reply": str(res.get("result") or "")[:80],
            "duration_ms": int(res.get("duration_ms") or 0)}


def _expand_candidate(template: str) -> Path | None:
    text = str(template or "").strip()
    if not text:
        return None
    if text.startswith("~"):
        text = str(Path.home()) + text[1:]
    text = os.path.expandvars(text)
    return Path(text)


def _detect_command(adapter_id: str) -> str | None:
    """按 adapter 声明的命令名 / 候选路径自动探测可执行文件。"""
    adapter = spec.AGENT_ADAPTERS.get(adapter_id) or {}
    for name in adapter.get("command_names") or ():
        found = shutil.which(name)
        if found:
            return found
    for template in adapter.get("command_candidates") or ():
        candidate = _expand_candidate(template)
        if candidate and candidate.exists():
            return str(candidate)
    return None


def _resolve_on_path(text: str) -> str | None:
    """command 字段可能是绝对路径，也可能只是命令名（codebuddy / cbc）。"""
    text = str(text or "").strip()
    if not text:
        return None
    candidate = _expand_candidate(text)
    if candidate and candidate.exists():
        return str(candidate)
    if os.sep not in text and "/" not in text:
        return shutil.which(text)
    return None


def _agent_command_path(agent: dict, root: str | Path | None = None) -> str | None:
    return _resolve_on_path(str(agent.get("command") or "")) or _detect_command(
        str(agent.get("adapter") or ""))


def find_codebuddy(root: str | Path | None = None) -> str | None:
    agent = _agent_for(root, "codebuddy")
    if agent:
        found = _agent_command_path(agent, root)
        if found:
            return found
    return _detect_command("codebuddy_cli")


def find_trae(root: str | Path | None = None) -> str | None:
    agent = _agent_for(root, "trae")
    if agent and agent.get("adapter") == "trae_cli":
        found = _agent_command_path(agent, root)
        if found:
            return found
    return _detect_command("trae_cli")


def list_platforms(root: str | Path | None = None) -> list[dict]:
    """按规范配置列出外部智能体平台与可用状态。"""
    base = Path(root or VAULT_DIR)
    config = _normalized_config(base)
    out: list[dict] = []
    for agent in config.get("agents", []):
        adapter_id = str(agent.get("adapter") or "")
        adapter = spec.AGENT_ADAPTERS.get(adapter_id) or {}
        headless = bool(adapter.get("headless"))
        enabled = bool(agent.get("enabled", True))
        is_sdk = str(adapter.get("kind") or "cli") == "sdk"
        if is_sdk:
            command = ""
            sdk_ready = _sdk_available()
            available = bool(headless and enabled and sdk_ready)
        else:
            command = _agent_command_path(agent, base) if headless else _resolve_on_path(
                str(agent.get("command") or ""))
            available = bool(headless and enabled and command)
        if not headless:
            note = str(adapter.get("note") or adapter.get("description") or "")
        elif is_sdk and not _sdk_available():
            note = str(adapter.get("missing_note") or f"未安装 {SDK_DIST}")
        elif not is_sdk and not command:
            note = str(adapter.get("missing_note") or "未找到可执行文件")
        elif not enabled:
            note = "已在设置中禁用"
        else:
            note = str(adapter.get("note") or "")
        out.append({
            "name": str(agent.get("id") or adapter_id),
            "title": str(agent.get("name") or adapter.get("title") or agent.get("id")),
            "available": available,
            "enabled": enabled,
            "adapter": adapter_id,
            "kind": str(adapter.get("kind") or "cli"),
            "command": command or "",
            "headless": headless,
            "note": note,
        })
    return out


# ---------------------------------------------------------------------------
# 调度
# ---------------------------------------------------------------------------

def _build_prompt(task: str, context: str = "") -> str:
    parts = [task.strip()]
    if context.strip():
        parts.append(f"补充上下文：\n{context.strip()}")
    parts.append(
        "要求：独立完成，不要向人提问；信息不足时做合理假设并在最终回答里说明。"
        "最终回答直接给结论，涉及文件时写出路径。"
    )
    return "\n\n".join(parts)


def _scratch_dir(run_id: str, root: Path) -> Path:
    path = root / ".cortexia" / RUNS_DIRNAME / "workspaces" / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resolve_cwd(cwd: str | None, run_id: str, root: Path) -> Path:
    if cwd and str(cwd).strip():
        candidate = Path(str(cwd).strip()).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve()
        if not candidate.is_dir():
            raise ValueError(f"工作目录不存在: {candidate}")
        return candidate
    return _scratch_dir(run_id, root)


def _agent_env(agent: dict) -> dict[str, str]:
    env = dict(os.environ)
    extra = agent.get("env")
    if isinstance(extra, dict):
        for key, value in extra.items():
            if str(key).strip():
                env[str(key)] = str(value)
    return env


def build_cli_command(agent: dict, prompt: str,
                      extra_args: list[str] | None = None,
                      exe: str | None = None,
                      model: str | None = None,
                      max_turns: int | None = None,
                      output_format: str | None = None,
                      for_probe: bool = False,
                      permission_mode: str | None = None) -> list[str]:
    """按规范 agent 配置构造 CLI 命令行。

    adapter=codebuddy_cli 目前支持：
      - 默认：--output-format stream-json（逐行事件，用于派发）
      - for_probe=True：--output-format json（一次性结果，用于测试连接）
    """
    command = exe or str(agent.get("command") or "").strip()
    if not command:
        command = _detect_command(str(agent.get("adapter") or "")) or ""
    adapter_id = str(agent.get("adapter") or "codebuddy_cli")
    if adapter_id != "codebuddy_cli":
        raise ValueError(f"adapter {adapter_id} 暂不支持构造命令")
    fmt = output_format or ("json" if for_probe else "stream-json")
    cmd = [
        command, "-p", prompt,
        "--output-format", fmt,
        "--no-session-persistence",
        "--permission-mode", str(permission_mode or agent.get("permission_mode") or "auto"),
    ]
    if not for_probe:
        chosen_model = str(model or agent.get("model") or "").strip()
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        turns = max_turns or agent.get("max_turns")
        try:
            turns = int(turns) if turns else 0
        except (TypeError, ValueError):
            turns = 0
        if turns > 0:
            cmd.extend(["--max-turns", str(turns)])
        custom = agent.get("extra_args")
        if isinstance(custom, list):
            cmd.extend(str(x) for x in custom)
    if extra_args:
        cmd.extend(extra_args)
    return cmd


def _codebuddy_command(exe: str, prompt: str, extra_args: list[str] | None,
                       root: str | Path | None = None,
                       model: str | None = None,
                       max_turns: int | None = None) -> list[str]:
    """兼容旧调用：按主 codebuddy agent 构造 stream-json 命令。"""
    agent = _primary_agent(root)
    return build_cli_command(
        agent, prompt, extra_args=extra_args, exe=exe,
        model=model, max_turns=max_turns,
    )


# ---------------------------------------------------------------------------
# SDK 适配器（codebuddy_sdk）：装一个 pip 包即可，不用配 CLI 路径
# ---------------------------------------------------------------------------

SDK_MODULE = "codebuddy_agent_sdk"
SDK_DIST = "codebuddy-agent-sdk"


def _sdk_available() -> bool:
    try:
        return importlib.util.find_spec(SDK_MODULE) is not None
    except Exception:
        return False


def _sdk_version() -> str:
    try:
        from importlib.metadata import version
        return version(SDK_DIST)
    except Exception:
        return ""


def _sdk_extra_args(extra_args: list) -> dict:
    """把 ['--effort', 'low', '--verbose'] 转成 SDK 的 extra_args dict。"""
    out: dict[str, str | None] = {}
    items = [str(x).strip() for x in extra_args if str(x).strip()]
    index = 0
    while index < len(items):
        flag = items[index]
        if not flag.startswith("--"):
            index += 1
            continue
        key = flag[2:].strip()
        value = None
        if index + 1 < len(items) and not items[index + 1].startswith("--"):
            value = items[index + 1]
            index += 1
        if key:
            out[key] = value
        index += 1
    return out


def _sdk_apply_message(msg, run: dict) -> None:
    """把 SDK 消息映射成与 CLI 事件流相同的 run 字段。"""
    name = type(msg).__name__
    if name == "AssistantMessage":
        for block in getattr(msg, "content", None) or []:
            if type(block).__name__ == "ToolUseBlock" and len(run["steps"]) < MAX_STEPS_KEPT:
                tool = str(getattr(block, "name", "") or "")
                run["steps"].append({
                    "tool": tool,
                    "input": _summarize_tool(tool, getattr(block, "input", None) or {}),
                })
    elif name == "ResultMessage":
        run["result_event"] = True
        run["session_id"] = str(getattr(msg, "session_id", "") or run.get("session_id") or "")
        run["is_error"] = bool(getattr(msg, "is_error", False))
        run["result_subtype"] = str(getattr(msg, "subtype", "") or "")
        run["duration_ms"] = int(getattr(msg, "duration_ms", 0) or 0)
        run["num_turns"] = int(getattr(msg, "num_turns", 0) or 0)
        usage = getattr(msg, "usage", None)
        if usage is not None:
            run["usage"] = {
                "input_tokens": getattr(usage, "input_tokens", 0),
                "output_tokens": getattr(usage, "output_tokens", 0),
                "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", None),
                "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", None),
            }
        cost = getattr(msg, "total_cost_usd", None)
        if isinstance(cost, (int, float)):
            run["total_cost_usd"] = float(cost)
        errors = getattr(msg, "errors", None)
        if isinstance(errors, list) and errors:
            run["result_errors"] = [str(e) for e in errors[:3]]
        text = getattr(msg, "result", None)
        if isinstance(text, str):
            run["result"] = text[:MAX_RESULT_CHARS]
    elif name == "SystemMessage":
        data = getattr(msg, "data", None) or {}
        if isinstance(data, dict) and data.get("type") == "system":
            sid = data.get("session_id")
            if sid and not run.get("session_id"):
                run["session_id"] = str(sid)
    elif name == "ErrorMessage":
        run["error"] = str(getattr(msg, "error", "") or "SDK 返回错误")


def _sdk_build_options(agent: dict, cwd: Path, *, for_probe: bool = False,
                       prompt: str | None = None):
    import codebuddy_agent_sdk as sdk

    kwargs: dict = {
        "cwd": str(cwd),
        "permission_mode": str(agent.get("permission_mode") or "auto"),
        "persist_session": False,
    }
    model = str(agent.get("model") or "").strip()
    if model:
        kwargs["model"] = model
    if not for_probe:
        try:
            turns = int(agent.get("max_turns") or 0)
        except (TypeError, ValueError):
            turns = 0
        if turns > 0:
            kwargs["max_turns"] = turns
        cmd_override = str(agent.get("command") or "").strip()
        if cmd_override:
            kwargs["codebuddy_code_path"] = cmd_override
    env = {str(k): str(v) for k, v in (agent.get("env") or {}).items() if str(k).strip()}
    if env:
        kwargs["env"] = env
    if not for_probe:
        extra = _sdk_extra_args(agent.get("extra_args") or [])
        if extra:
            kwargs["extra_args"] = extra
    return sdk.CodeBuddyAgentOptions(**kwargs)


def _run_sdk_process(run_id: str, agent: dict, prompt: str, cwd: Path,
                     timeout: int, root: Path) -> None:
    """后台线程：用 codebuddy-agent-sdk 跑一次任务。"""
    run = _read_state(run_id, root)
    if run is None:
        return
    log_file = _log_path(run_id, root)
    outcome = {"aborted": False, "timed_out": False, "error": ""}
    try:
        import codebuddy_agent_sdk as sdk
    except Exception as exc:
        run["status"] = "failed"
        run["error"] = f"未安装 {SDK_DIST}（pip install {SDK_DIST}）: {exc}"
        run["finished_at"] = _now_iso()
        _write_state(run, root)
        return

    async def _main() -> None:
        options = _sdk_build_options(agent, cwd)

        async def _consume() -> None:
            async for msg in sdk.query(prompt=prompt, options=options):
                _sdk_apply_message(msg, run)
                try:
                    with log_file.open("a", encoding="utf-8") as log:
                        log.write(json.dumps(
                            {"type": type(msg).__name__, "repr": repr(msg)[:1000]},
                            ensure_ascii=False) + "\n")
                except OSError:
                    pass
                _write_state(run, root)

        task = asyncio.ensure_future(_consume())
        loop = asyncio.get_running_loop()
        with _lock:
            _sdk_runs[run_id] = {"loop": loop, "task": task}

        async def _watch_abort() -> None:
            import cortexia_abort
            while not task.done():
                if cortexia_abort.is_aborted() or run_id in _cancelled:
                    outcome["aborted"] = True
                    task.cancel()
                    return
                await asyncio.sleep(0.5)

        watcher = asyncio.ensure_future(_watch_abort())
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except asyncio.TimeoutError:
            outcome["timed_out"] = True
        except asyncio.CancelledError:
            # 被 abort watcher 或 ext_cancel 取消
            pass
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if name == "ExecutionError":
                errors = getattr(exc, "errors", None) or []
                run["is_error"] = True
                run["result_event"] = True
                run["result_subtype"] = str(getattr(exc, "subtype", "") or "error_during_execution")
                run["result_errors"] = [str(e) for e in errors[:3]] or [str(exc)]
            elif name == "AuthenticationError":
                run["auth_required"] = True
            elif name == "CLINotFoundError":
                outcome["error"] = f"SDK 内置 CLI 找不到: {exc}"
            run["error"] = run.get("error") or f"{name}: {exc}"
        finally:
            watcher.cancel()
            with _lock:
                _sdk_runs.pop(run_id, None)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_main())
    except Exception as exc:  # noqa: BLE001
        outcome["error"] = outcome["error"] or f"{type(exc).__name__}: {exc}"
    finally:
        try:
            loop.close()
        except Exception:
            pass

    run["finished_at"] = _now_iso()
    with _lock:
        was_cancelled = run_id in _cancelled
        _cancelled.discard(run_id)
    if outcome["aborted"] or was_cancelled:
        run["status"] = "cancelled"
        run["error"] = run.get("error") or "已中止"
    elif outcome["timed_out"]:
        run["status"] = "timeout"
        run["error"] = f"外部 agent 超过 {timeout} 秒未结束，已终止"
    elif (run.get("is_error") or run.get("auth_required")
          or not run.get("result_event")
          or str(run.get("result_subtype") or "success") not in ("", "success")
          or outcome["error"]):
        run["status"] = "failed"
        if not run.get("error"):
            reason = _yield_failure_reason(run, None) or outcome["error"]
            run["error"] = (f"外部 agent 返回失败: {reason}" if reason
                            else "外部 agent 返回失败")
    else:
        run["status"] = "succeeded"
    run["acceptance"] = {"status": "pending", "method": "", "reason": "", "checks": []}
    with _lock:
        _write_state(run, root)
        _sdk_runs.pop(run_id, None)
    _maybe_auto_accept(run_id, root)


def _test_sdk_connection(agent: dict, adapter: dict, base: Path) -> dict:
    if not _sdk_available():
        return {"ok": False, "available": False, "version": "", "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": f"未安装 {SDK_DIST}（pip install {SDK_DIST}）"}
    version = _sdk_version()
    probe = adapter.get("probe") or {}

    async def _probe():
        import codebuddy_agent_sdk as sdk

        options = _sdk_build_options(agent, base, for_probe=True)
        options.permission_mode = str(probe.get("permission_mode") or "plan")
        options.max_turns = 2
        async for msg in sdk.query(
                prompt=str(probe.get("prompt") or "只回答：ok"), options=options):
            if type(msg).__name__ == "ResultMessage":
                return msg
        return None

    try:
        result = asyncio.run(asyncio.wait_for(_probe(), timeout=60))
    except asyncio.TimeoutError:
        return {"ok": False, "available": True, "version": version, "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": "SDK 探测超时（60 秒），可稍后重试"}
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if name == "AuthenticationError" or "Authentication" in str(exc):
            return {"ok": False, "available": True, "version": version, "loggedIn": False,
                    "agent": agent.get("id", ""),
                    "error": "CLI 未登录：请在本机终端运行 codebuddy 完成 /login"}
        if name == "CLINotFoundError":
            return {"ok": False, "available": False, "version": version, "loggedIn": False,
                    "agent": agent.get("id", ""),
                    "error": f"SDK 内置 CLI 不可用: {exc}"}
        return {"ok": False, "available": True, "version": version, "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": f"SDK 探测失败: {name}: {exc}"}
    if result is None:
        return {"ok": False, "available": True, "version": version, "loggedIn": False,
                "agent": agent.get("id", ""),
                "error": "SDK 没有返回 ResultMessage"}
    failed = bool(getattr(result, "is_error", False)) or str(
        getattr(result, "subtype", "success")) != "success"
    if failed:
        return {"ok": False, "available": True, "version": version, "loggedIn": True,
                "agent": agent.get("id", ""),
                "error": f"CLI 返回失败: {getattr(result, 'subtype', None)}"}
    return {"ok": True, "available": True, "version": version, "loggedIn": True,
            "agent": agent.get("id", ""),
            "reply": str(getattr(result, "result", "") or "")[:80],
            "duration_ms": int(getattr(result, "duration_ms", 0) or 0)}


def _summarize_tool(name: str, tool_input: dict) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in ("file_path", "command", "path", "pattern", "query", "prompt"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            text = value.strip().replace("\n", " ")
            return text[:120]
    try:
        return json.dumps(tool_input, ensure_ascii=False)[:120]
    except (TypeError, ValueError):
        return ""


def _parse_codebuddy_event(event: dict, run: dict) -> None:
    """从一条 stream-json 事件里提取进度和最终结果。"""
    kind = event.get("type")
    if kind == "assistant":
        message = event.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_use" and len(run["steps"]) < MAX_STEPS_KEPT:
                    run["steps"].append({
                        "tool": str(item.get("name") or ""),
                        "input": _summarize_tool(
                            str(item.get("name") or ""), item.get("input") or {}),
                    })
    elif kind == "result":
        run["result_event"] = True
        run["session_id"] = str(event.get("session_id") or run.get("session_id") or "")
        run["is_error"] = bool(event.get("is_error"))
        run["result_subtype"] = str(event.get("subtype") or "")
        run["duration_ms"] = int(event.get("duration_ms") or 0)
        run["num_turns"] = int(event.get("num_turns") or 0)
        if isinstance(event.get("usage"), dict):
            run["usage"] = event["usage"]
        if isinstance(event.get("total_cost_usd"), (int, float)):
            run["total_cost_usd"] = float(event["total_cost_usd"])
        errors = event.get("errors")
        if isinstance(errors, list) and errors:
            run["result_errors"] = [str(e) for e in errors[:3]]
        infos = event.get("errors_info")
        if isinstance(infos, list) and infos:
            run["error_categories"] = [
                str(i.get("category")) for i in infos
                if isinstance(i, dict) and i.get("category")
            ][:3]
        denials = event.get("permission_denials")
        if isinstance(denials, list):
            run["permission_denials"] = denials[:10]
        text = event.get("result")
        if isinstance(text, str):
            run["result"] = text[:MAX_RESULT_CHARS]


def _yield_failure_reason(run: dict, returncode) -> str:
    """把结果 subtype / errors_info 拼成用户能看懂的失败原因。"""
    parts: list[str] = []
    subtype = str(run.get("result_subtype") or "")
    if subtype and subtype != "success":
        parts.append(_RESULT_SUBTYPES.get(subtype, f"subtype={subtype}"))
    cats = run.get("error_categories") or []
    for cat in cats:
        parts.append(_ERROR_CATEGORIES.get(cat, str(cat)))
    if run.get("result_errors"):
        parts.append("；".join(run["result_errors"][:2]))
    if not parts:
        if run.get("auth_required"):
            parts.append("CodeBuddy CLI 未登录：请在本机终端运行 codebuddy 完成 /login 后再试")
        elif not run.get("result_event"):
            parts.append("没有收到 result 事件（CLI 可能提前退出或输出格式异常）")
        elif returncode not in (0, None):
            parts.append(f"exit={returncode}")
    return "；".join(parts)


def _run_process(run_id: str, cmd: list[str], cwd: Path, timeout: int,
                 root: Path, env: dict | None = None) -> None:
    """后台线程：跑子进程，逐行解析事件，更新状态文件。"""
    run = _read_state(run_id, root)
    if run is None:
        return
    log_file = _log_path(run_id, root)
    timed_out = False
    aborted = False

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _kill() -> None:
        proc = _procs.get(run_id)
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                # .cmd 包装的子进程要连同子进程树一起结束，否则管道不关、读取循环卡住
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=creationflags,
        )
    except OSError as exc:
        run["status"] = "failed"
        run["error"] = f"启动外部 agent 失败: {exc}"
        run["finished_at"] = _now_iso()
        _write_state(run, root)
        return

    with _lock:
        _procs[run_id] = proc
        run["pid"] = proc.pid
        _write_state(run, root)

    def _watchdog() -> None:
        nonlocal timed_out
        deadline = time.time() + timeout
        while proc.poll() is None:
            if time.time() >= deadline:
                timed_out = True
                _kill()
                return
            try:
                import cortexia_abort
                if cortexia_abort.is_aborted():
                    nonlocal aborted
                    aborted = True
                    _kill()
                    return
            except Exception:
                pass
            time.sleep(0.5)

    timer = threading.Thread(target=_watchdog, daemon=True)
    timer.start()

    try:
        with log_file.open("a", encoding="utf-8") as log:
            log_bytes = 0
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        if ("Authentication required" in line
                                or "Please use /login" in line):
                            run["auth_required"] = True
                        if log_bytes < MAX_LOG_CHARS:
                            chunk = line[:4000] + "\n"
                            log.write(chunk)
                            log_bytes += len(chunk)
                        continue
                    if isinstance(event, dict):
                        _parse_codebuddy_event(event, run)
                    if log_bytes < MAX_LOG_CHARS:
                        chunk = json.dumps(event, ensure_ascii=False)[:4000] + "\n"
                        log.write(chunk)
                        log_bytes += len(chunk)
                    _write_state(run, root)
                    try:
                        import cortexia_abort
                        if cortexia_abort.is_aborted():
                            aborted = True
                            _kill()
                    except Exception:
                        pass
        proc.wait()
    except Exception as exc:  # noqa: BLE001 - 读取失败也要落状态
        run["error"] = f"读取外部 agent 输出失败: {exc}"

    run["exit_code"] = proc.returncode
    run["finished_at"] = _now_iso()
    with _lock:
        was_cancelled = run_id in _cancelled
        _cancelled.discard(run_id)
    if aborted or was_cancelled:
        run["status"] = "cancelled"
        run["error"] = run.get("error") or "已中止"
    elif timed_out:
        run["status"] = "timeout"
        run["error"] = f"外部 agent 超过 {timeout} 秒未结束，已终止"
    elif (run.get("is_error") or run.get("auth_required")
          or not run.get("result_event")
          or str(run.get("result_subtype") or "success") not in ("", "success")
          or (proc.returncode not in (0, None) and not run.get("result"))):
        run["status"] = "failed"
        if not run.get("error"):
            reason = _yield_failure_reason(run, proc.returncode)
            run["error"] = (f"外部 agent 返回失败: {reason}" if reason
                            else f"外部 agent 返回失败（exit={proc.returncode}）")
    else:
        run["status"] = "succeeded"
    run["acceptance"] = {"status": "pending", "method": "", "reason": "", "checks": []}
    # 先写最终状态再从 _procs 移除，避免 status() 在这个窗口把运行误判成 interrupted
    with _lock:
        _write_state(run, root)
        _procs.pop(run_id, None)
    _maybe_auto_accept(run_id, root)


def _auto_accept_enabled(root: Path, platform: str = "") -> bool:
    """配置里 auto_accept 打开时，运行结束自动验收（默认关闭，先观察）。"""
    raw = _read_config_file(root)
    enabled = bool(raw.get("auto_accept"))
    if not enabled and isinstance(raw.get("agents"), list):
        # 规范结构下也允许把 auto_accept 写在某条 agent 上
        for item in raw["agents"]:
            if isinstance(item, dict) and item.get("auto_accept"):
                enabled = True
                break
    if not enabled:
        return False
    if platform:
        agent = _agent_for(root, platform)
        if agent is not None and agent.get("auto_accept") is False:
            return False
    return True


def _maybe_auto_accept(run_id: str, root: Path) -> None:
    """运行结束后按配置自动验收；失败只记日志，不影响运行记录。"""
    try:
        run = _read_state(run_id, root)
        if run is None or run.get("status") != "succeeded":
            return
        if not _auto_accept_enabled(root, str(run.get("platform") or "")):
            return
        accept(run_id, mode="auto", root=root)
    except Exception as exc:  # noqa: BLE001 - 自动验收失败不能影响运行状态
        print(f"  [external-agent] 自动验收失败 {run_id}: {type(exc).__name__}: {exc}",
              flush=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return True


def _reconcile(run: dict, root: Path) -> bool:
    """发现状态是 running 但进程已经不在了（API 重启等），改成 interrupted。"""
    if run.get("status") != "running":
        return False
    run_id = run.get("id")
    if run_id in _procs or run_id in _sdk_runs:
        return False
    if run.get("adapter") == "codebuddy_sdk":
        # SDK 运行靠线程/事件循环，没有 pid；本进程里也没登记 → 监督进程早已不在
        run["status"] = "interrupted"
        run["error"] = run.get("error") or "监督进程已不在（后端重启或崩溃），无法确认执行结果"
        run["finished_at"] = run.get("finished_at") or _now_iso()
        _write_state(run, root)
        return True
    pid = int(run.get("pid") or 0)
    if pid <= 0 or _pid_alive(pid):
        return False
    run["status"] = "interrupted"
    run["error"] = run.get("error") or "监督进程已不在（后端重启或崩溃），无法确认执行结果"
    run["finished_at"] = run.get("finished_at") or _now_iso()
    _write_state(run, root)
    return True


def dispatch(task: str, platform: str = "codebuddy", cwd: str | None = None,
             context: str = "", timeout_seconds: int | None = None,
             model: str | None = None, max_turns: int | None = None,
             root: str | Path | None = None,
             session_id: str = "") -> dict:
    """派发一个任务给外部 agent，后台执行，立即返回 run_id。

    session_id 是发起派发的 Cortexia 会话（工作台按它过滤），与 run 记录里的
    session_id（外部 CLI 自己的会话标识）分开存：前者写 `origin_session_id`，
    后者在结果事件里回填。
    """
    task = (task or "").strip()
    if not task:
        return {"ok": False, "error": "任务描述为空"}
    base = Path(root or VAULT_DIR).resolve()
    agent = _agent_for(base, platform)
    if agent is None:
        return {"ok": False, "error": f"未配置该外部智能体: {platform}（先在设置页添加）"}
    adapter_id = str(agent.get("adapter") or "")
    adapter = spec.AGENT_ADAPTERS.get(adapter_id)
    if adapter is None:
        return {"ok": False, "error": f"未知适配器: {adapter_id}"}
    if not adapter.get("headless"):
        return {"ok": False, "error": f"{agent.get('name') or adapter_id} 暂不支持无头派发："
                                      f"{adapter.get('description', '')}"}
    if not agent.get("enabled", True):
        return {"ok": False, "error": f"外部智能体 {platform} 已禁用（在设置页启用）"}

    is_sdk = str(adapter.get("kind") or "cli") == "sdk"
    if is_sdk:
        if not _sdk_available():
            return {"ok": False, "error": f"未安装 {SDK_DIST}（pip install {SDK_DIST}）"}
    else:
        exe = _agent_command_path(agent, base)
        if not exe:
            return {"ok": False, "error": f"找不到 {agent.get('name') or platform} 的可执行文件"
                                          f"（在设置页填写 CLI 路径，或先安装/登录）"}

    run_id = f"ext_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    try:
        work_dir = _resolve_cwd(cwd, run_id, base)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    try:
        timeout = int(timeout_seconds or agent.get("timeout_seconds")
                      or DEFAULT_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SECONDS
    timeout = max(MIN_TIMEOUT_SECONDS, min(timeout, MAX_TIMEOUT_SECONDS))

    prompt = _build_prompt(task, context)
    if model or max_turns:
        agent = dict(agent)
        if model:
            agent["model"] = str(model)
        if max_turns:
            agent["max_turns"] = int(max_turns)
    cmd = None
    if not is_sdk:
        cmd = build_cli_command(agent, prompt, exe=exe,
                                model=model, max_turns=max_turns)
    run = {
        "id": run_id,
        "platform": str(agent.get("id") or platform),
        "adapter": adapter_id,
        "task": task,
        "context": context,
        "cwd": str(work_dir),
        "status": "running",
        "model": str(model or agent.get("model") or ""),
        "created_at": _now_iso(),
        "finished_at": "",
        "pid": 0,
        "session_id": "",
        "origin_session_id": str(session_id or "").strip(),
        "result": "",
        "error": "",
        "exit_code": None,
        "duration_ms": 0,
        "num_turns": 0,
        "steps": [],
        "log_path": str(_log_path(run_id, base)),
        "acceptance": {"status": "pending", "method": "", "reason": "", "checks": []},
        "write_back": {"done": False, "tail_id": ""},
    }
    _write_state(run, base)
    if is_sdk:
        with _lock:
            _sdk_runs[run_id] = {"loop": None, "task": None}  # 占位，防止 reconcile 误判
        thread = threading.Thread(
            target=_run_sdk_process, args=(run_id, agent, prompt, work_dir, timeout, base),
            name=f"external-agent-sdk-{run_id}", daemon=True,
        )
    else:
        thread = threading.Thread(
            target=_run_process, args=(run_id, cmd, work_dir, timeout, base,
                                       _agent_env(agent)),
            name=f"external-agent-{run_id}", daemon=True,
        )
    thread.start()
    return {"ok": True, "run_id": run_id, "status": "running",
            "platform": str(agent.get("id") or platform), "adapter": adapter_id,
            "cwd": str(work_dir), "log_path": run["log_path"]}


def status(run_id: str | None = None, root: str | Path | None = None) -> dict | list:
    """查一个运行的状态，或不传 run_id 时列最近的运行。"""
    base = Path(root or VAULT_DIR)
    if run_id:
        run = _read_state(run_id, base)
        if run is None:
            return {"ok": False, "error": f"未找到运行: {run_id}"}
        _reconcile(run, base)
        return {"ok": True, "run": run}
    runs: list[dict] = []
    for path in sorted(_runs_dir(base).glob("ext_*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("id"):
            _reconcile(data, base)
            runs.append(data)
    runs.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return {"ok": True, "runs": runs[:50]}


def _run_summary(run: dict) -> dict:
    """工作台卡片用的精简视图（不含结果正文和完整步骤）。"""
    steps = run.get("steps") or []
    last_step = steps[-1] if steps else {}
    return {
        "id": run.get("id", ""),
        "platform": run.get("platform", ""),
        "task": str(run.get("task") or "")[:200],
        "status": run.get("status", ""),
        "started_at": run.get("created_at", ""),
        "finished_at": run.get("finished_at", ""),
        "steps_count": len(steps),
        "last_step": {
            "tool": last_step.get("tool", ""),
            "input": last_step.get("input", ""),
        } if last_step else None,
        "session_id": run.get("origin_session_id", ""),
        "acceptance": run.get("acceptance", {}),
    }


def active_runs(session_id: str | None = None,
                root: str | Path | None = None) -> list[dict]:
    """列出 status == running 的运行（工作台轮询用）。

    session_id 传了就只返回该会话派发的；不传返回全部。顺手对每条做
    _reconcile，进程已经不在的会在这里被改成 interrupted 并排除掉。
    """
    base = Path(root or VAULT_DIR)
    out: list[dict] = []
    for path in sorted(_runs_dir(base).glob("ext_*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("id"):
            continue
        if data.get("status") != "running":
            continue
        _reconcile(data, base)
        if data.get("status") != "running":
            continue
        if session_id and data.get("origin_session_id") != session_id:
            continue
        out.append(_run_summary(data))
    out.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    return out


def result(run_id: str, root: str | Path | None = None) -> dict:
    """取一次运行的最终结果摘要。"""
    data = status(run_id, root)
    if not isinstance(data, dict) or not data.get("ok"):
        return data if isinstance(data, dict) else {"ok": False, "error": "读取失败"}
    run = data["run"]
    return {
        "ok": True,
        "run_id": run.get("id"),
        "status": run.get("status"),
        "result": run.get("result", ""),
        "error": run.get("error", ""),
        "steps": run.get("steps", []),
        "acceptance": run.get("acceptance", {}),
        "write_back": run.get("write_back", {}),
        "log_path": run.get("log_path", ""),
    }


def _cancel_sdk_run(run_id: str) -> bool:
    """通知 SDK 运行线程取消（在事件循环里 cancel 当前 task）。"""
    with _lock:
        entry = _sdk_runs.get(run_id)
        if entry is None:
            return False
        _cancelled.add(run_id)
        loop = entry.get("loop")
        task = entry.get("task")
    try:
        if loop is not None and task is not None and not loop.is_closed():
            loop.call_soon_threadsafe(task.cancel)
        return True
    except Exception:
        return False


def _kill_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        os.kill(pid, 15)


def cancel(run_id: str, root: str | Path | None = None) -> dict:
    base = Path(root or VAULT_DIR)
    run = _read_state(run_id, base)
    if run is None:
        return {"ok": False, "error": f"未找到运行: {run_id}"}
    if run.get("status") != "running":
        return {"ok": False, "error": f"当前状态是 {run.get('status')}，不能取消"}
    if _cancel_sdk_run(run_id):
        return {"ok": True, "run_id": run_id, "status": "cancelling"}
    with _lock:
        proc = _procs.get(run_id)
        if proc is not None and proc.poll() is None:
            _cancelled.add(run_id)
    if proc is not None and proc.poll() is None:
        try:
            _kill_tree(proc.pid)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        return {"ok": True, "run_id": run_id, "status": "cancelling"}
    pid = int(run.get("pid") or 0)
    if pid > 0:
        try:
            with _lock:
                _cancelled.add(run_id)
            _kill_tree(pid)
            return {"ok": True, "run_id": run_id, "status": "cancelling"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"终止进程失败: {exc}"}
    return {"ok": False, "error": "找不到正在运行的进程"}


# ---------------------------------------------------------------------------
# 验收与写回
# ---------------------------------------------------------------------------

def _objective_checks(run: dict, expect_files: list[str] | None,
                      timeout_seconds: int = 300) -> dict | None:
    """尽量用客观检查判断：期望文件存在性、工程测试/构建。没有可做的检查返回 None。"""
    checks: list[dict] = []
    cwd = Path(str(run.get("cwd") or "")).resolve()
    if not cwd.is_dir():
        return None

    for name in expect_files or []:
        target = cwd / str(name)
        checks.append({
            "kind": "file_exists", "name": str(name), "passed": target.exists(),
        })
    if checks and any(not c["passed"] for c in checks):
        return {"passed": False, "method": "objective", "checks": checks,
                "reason": "期望文件缺失: " + ", ".join(
                    c["name"] for c in checks if not c["passed"])}

    try:
        import cortexia_project_probe as probe
    except Exception:
        probe = None
    if probe is not None:
        for action in ("test", "build"):
            try:
                planned = probe.plan(cwd, action=action, depth=0, base=cwd)
            except Exception:
                planned = {"ok": False}
            if not planned.get("ok"):
                continue
            project_rel = str(planned.get("project") or ".")
            project_root = cwd if project_rel == "." else cwd / project_rel
            try:
                ran = probe.run_steps(
                    planned["steps"], project_root, timeout_seconds=timeout_seconds)
            except Exception as exc:  # noqa: BLE001
                checks.append({"kind": action, "passed": False,
                               "detail": f"执行失败: {exc}"})
                return {"passed": False, "method": "objective", "checks": checks,
                        "reason": f"{action} 执行失败: {exc}"}
            checks.append({
                "kind": action,
                "ecosystem": planned.get("ecosystem"),
                "passed": bool(ran.get("ok")),
                "duration_seconds": ran.get("duration_seconds"),
            })
            if not ran.get("ok"):
                failed = next(
                    (s for s in ran.get("steps", []) if s.get("exit_code") not in (0, None)),
                    {})
                tail = (str(failed.get("stderr") or failed.get("stdout") or ""))[-400:]
                return {"passed": False, "method": "objective", "checks": checks,
                        "reason": f"{action} 未通过" + (f": {tail.strip()}" if tail.strip() else "")}
            return {"passed": True, "method": "objective", "checks": checks,
                    "reason": f"{action} 通过"}
    if checks:
        return {"passed": True, "method": "objective", "checks": checks,
                "reason": "期望文件都存在"}
    return None


def _llm_review(run: dict, call_llm=None) -> dict | None:
    """没有客观检查时的 LLM 评审；LLM 不可用返回 None。"""
    steps_text = "\n".join(
        f"- {s.get('tool')} {s.get('input')}" for s in (run.get("steps") or [])[:60]
    ) or "（无）"
    user = (
        f"任务：\n{run.get('task', '')}\n\n"
        f"执行过的步骤：\n{steps_text}\n\n"
        f"外部 agent 的最终回答：\n{run.get('result', '')[:6000]}\n\n"
        "只输出 JSON。"
    )
    raw = ""
    try:
        if call_llm is not None:
            out = call_llm(ACCEPT_SYSTEM, user)
            raw = out if isinstance(out, str) else ""
        else:
            import cortexia_llm_ops as llm_ops
            raw_result = llm_ops.call_operation("external.accept", ACCEPT_SYSTEM, user)
            if isinstance(raw_result, str):
                raw = raw_result
    except Exception:
        raw = ""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


_FALLBACK_STOP = {
    "txt", "md", "json", "jsonl", "yaml", "yml", "py", "js", "ts", "tsx", "jsx",
    "html", "css", "csv", "exe", "cmd", "bat", "log", "zip",
    "file", "files", "done", "create", "write", "read", "then", "and", "the",
    "with", "for", "answer", "output", "result", "task", "ok", "yes", "no",
    "当前", "目录", "创建", "然后", "只回答", "回答", "内容", "这个", "那个",
    "一下", "帮我", "请", "里面", "文件", "给我", "一个", "的话",
}


def _fallback_keywords(task: str, extra: str = "") -> list[str]:
    """没拿到 LLM 关键词时的规则兜底：去掉文件名/动词，并丢掉长词的二元组碎片。"""
    text = f"{task} {extra}".strip()
    try:
        from cortexia_note_search import rule_query_tokens
        tokens = rule_query_tokens(text)
    except Exception:
        tokens = []
    all_tokens = [str(t).strip() for t in tokens if str(t).strip()]
    cleaned: list[str] = []
    seen: set[str] = set()
    for tok in all_tokens:
        low = tok.lower()
        if low in seen or low in _FALLBACK_STOP:
            continue
        if tok.isascii():
            if len(tok) < 3:
                continue
        elif len(tok) < 2:
            continue
        seen.add(low)
        cleaned.append(tok)
    # 二元组碎片是长词的一部分就跳过，长词本身已经代表这个概念
    kept: list[str] = []
    for tok in cleaned:
        if len(tok) == 2 and any(tok in other and other != tok for other in all_tokens):
            continue
        kept.append(tok)
        if len(kept) >= 5:
            break
    return kept or ["外部任务"]


def _write_back(run: dict, keywords: list[str], root: Path) -> dict:
    """验收通过后把结论写进链图，以后能召回。"""
    try:
        from cortexia_chain import ChainGraph
        cg = ChainGraph(data_dir=root / ".cortexia" / "chain_graph")
        result_text = str(run.get("result") or "").strip()
        summary = result_text[:280] or run.get("task", "")[:120]
        tail_id = cg.add_project(
            keywords=keywords[:5] or ["外部任务"],
            session_id=f"external:{run['id']}",
            title=(run.get("task") or "外部任务")[:60],
            summary=summary,
            content=(
                f"# 外部任务 {run['id']}\n\n"
                f"平台: {run.get('platform')}\n"
                f"任务: {run.get('task')}\n\n"
                f"## 结果\n{result_text[:12000]}"
            ),
        )
        return {"done": True, "tail_id": tail_id, "keywords": keywords[:5]}
    except Exception as exc:  # noqa: BLE001 - 写回失败不影响验收结论
        return {"done": False, "tail_id": "", "error": str(exc)}


def accept(run_id: str, mode: str = "auto", expect_files: list[str] | None = None,
           write_back: bool = True, keywords: list[str] | None = None,
           call_llm=None, root: str | Path | None = None) -> dict:
    """验收一次已结束运行。mode: auto / objective / llm / manual。"""
    base = Path(root or VAULT_DIR)
    run = _read_state(run_id, base)
    if run is None:
        return {"ok": False, "error": f"未找到运行: {run_id}"}
    if run.get("status") == "running":
        return {"ok": False, "error": "任务还在运行，结束后再验收", "status": "running"}
    if run.get("status") in ("failed", "timeout", "cancelled", "interrupted"):
        verdict = {
            "status": "failed", "method": "status",
            "reason": f"运行未成功（{run.get('status')}）: {run.get('error') or ''}".strip(),
            "checks": [],
        }
        run["acceptance"] = verdict
        _write_state(run, base)
        return {"ok": True, "run_id": run_id, "acceptance": verdict,
                "write_back": run.get("write_back", {})}

    verdict: dict | None = None
    if mode in ("auto", "objective"):
        verdict = _objective_checks(run, expect_files)
        if verdict is not None:
            verdict = {**verdict, "status": "passed" if verdict.get("passed") else "failed"}
    if verdict is None and mode in ("auto", "llm"):
        data = _llm_review(run, call_llm=call_llm)
        if data is not None:
            passed = bool(data.get("passed"))
            verdict = {
                "status": "passed" if passed else "failed",
                "method": "llm",
                "reason": str(data.get("reason") or ""),
                "checks": [],
                "keywords": [str(k) for k in (data.get("keywords") or []) if str(k).strip()],
            }
        else:
            verdict = {
                "status": "needs_review", "method": "manual",
                "reason": "没有可用的客观检查，LLM 评审也不可用；请人工看日志和结果",
                "checks": [],
            }
    if verdict is None:
        verdict = {
            "status": "needs_review", "method": "manual",
            "reason": "未配置验收方式，等待人工确认", "checks": [],
        }

    run["acceptance"] = verdict
    if verdict["status"] == "passed" and write_back and not run.get("write_back", {}).get("done"):
        chosen = [str(k).strip() for k in (keywords or []) if str(k).strip()]
        chosen = chosen or verdict.get("keywords") or _fallback_keywords(
            run.get("task", ""), str(run.get("result") or "")[:200])
        run["write_back"] = _write_back(run, chosen, base)
    _write_state(run, base)
    return {"ok": True, "run_id": run_id, "acceptance": verdict,
            "write_back": run.get("write_back", {})}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="外部 agent 调度")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("list", help="列出本机可用的外部 agent 平台")
    sub.add_parser("spec", help="输出配置规范（schema + adapter 元数据，JSON）")
    sub.add_parser("agents", help="列出配置里的全部 agent（JSON）")
    p_status = sub.add_parser("status", help="查看运行状态或列表")
    p_status.add_argument("run_id", nargs="?", default=None)
    p_runs = sub.add_parser("runs", help="列出运行记录（JSON；--active 只列进行中）")
    p_runs.add_argument("--session", default=None, help="只列该会话派发的运行")
    p_runs.add_argument("--active", action="store_true", help="只列 status=running 的运行")
    p_dispatch = sub.add_parser("dispatch", help="派发任务并等它跑完")
    p_dispatch.add_argument("task")
    p_dispatch.add_argument("--platform", default="codebuddy")
    p_dispatch.add_argument("--cwd", default=None)
    p_dispatch.add_argument("--context", default="")
    p_dispatch.add_argument("--timeout", type=int, default=None)
    p_dispatch.add_argument("--accept", action="store_true", help="跑完后自动验收")
    p_accept = sub.add_parser("accept", help="验收一次已结束运行")
    p_accept.add_argument("run_id")
    p_accept.add_argument("--mode", default="auto",
                          choices=["auto", "objective", "llm", "manual"])
    p_accept.add_argument("--no-write-back", action="store_true")
    p_cancel = sub.add_parser("cancel", help="取消正在运行的运行")
    p_cancel.add_argument("run_id")

    args = parser.parse_args(argv)
    if args.cmd == "list":
        for item in list_platforms():
            mark = "可用" if item["available"] else "不可用"
            print(f"  [{mark}] {item['name']}  {item['title']}")
            print(f"         {item['command'] or '-'}")
            print(f"         {item['note']}")
        return 0
    if args.cmd == "spec":
        print(json.dumps(spec.spec_view(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "agents":
        print(json.dumps(list_agents(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "runs":
        session = (args.session or "").strip() or None
        if args.active:
            runs = active_runs(session, root=None)
        else:
            data = status(None)
            runs = data.get("runs", []) if isinstance(data, dict) else []
            if session:
                runs = [r for r in runs if r.get("origin_session_id") == session]
        print(json.dumps({"ok": True, "runs": runs}, ensure_ascii=False))
        return 0
    if args.cmd == "status":
        data = status(args.run_id)
        if args.run_id:
            if not data.get("ok"):
                print(data.get("error"))
                return 1
            run = data["run"]
            print(f"  {run['id']}  [{run['status']}]  {run.get('platform')}")
            print(f"  任务: {run.get('task', '')[:120]}")
            acc = run.get("acceptance") or {}
            if acc.get("status"):
                print(f"  验收: {acc.get('status')}（{acc.get('method')}）{acc.get('reason', '')}")
            if run.get("result"):
                print(f"  结果: {str(run['result'])[:500]}")
            if run.get("error"):
                print(f"  错误: {run['error']}")
        else:
            for run in data.get("runs", []):
                print(f"  {run['id']}  [{run['status']}]  {run.get('task', '')[:60]}")
        return 0
    if args.cmd == "dispatch":
        out = dispatch(args.task, platform=args.platform, cwd=args.cwd,
                       context=args.context, timeout_seconds=args.timeout)
        if not out.get("ok"):
            print(out.get("error"))
            return 1
        run_id = out["run_id"]
        print(f"  已派发 {run_id}，等待完成…")
        deadline = time.time() + MAX_TIMEOUT_SECONDS
        while time.time() < deadline:
            cur = _read_state(run_id)
            if cur and cur.get("status") != "running":
                break
            time.sleep(2)
        summary = result(run_id)
        print(f"  状态: {summary.get('status')}")
        print(f"  结果: {str(summary.get('result') or '')[:800]}")
        if summary.get("error"):
            print(f"  错误: {summary['error']}")
        if args.accept and summary.get("status") == "succeeded":
            acc = accept(run_id)
            print(f"  验收: {json.dumps(acc.get('acceptance'), ensure_ascii=False)}")
        return 0
    if args.cmd == "accept":
        out = accept(args.run_id, mode=args.mode, write_back=not args.no_write_back)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1
    if args.cmd == "cancel":
        out = cancel(args.run_id)
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("ok") else 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
