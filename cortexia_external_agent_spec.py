#!/usr/bin/env python3
"""cortexia_external_agent_spec — 外部智能体配置规范（Spec v1）

规范文档见 docs/external-agent-spec.md。核心是把「一个外部智能体」描述成
一条标准化的 agent 配置：

    {
      "id": "codebuddy",
      "name": "WorkBuddy（CodeBuddy Code CLI）",
      "adapter": "codebuddy_cli",   # 适配器类型：决定怎么启动、怎么解析事件流
      "enabled": true,
      "command": "",                # CLI 可执行文件路径；空 = 按 adapter 自动探测
      "model": "",
      "permission_mode": "auto",
      "max_turns": 0,
      "timeout_seconds": 600,
      "extra_args": [],
      "env": {}
    }

配置文件 .cortexia/external_agents.json：

    {"version": 1, "agents": [ {...} ]}

旧版平铺配置（codebuddy_path / model / max_turns / permission_mode /
timeout_seconds / extra_args，没有 agents 字段）读取时自动升级为一条
adapter=codebuddy_cli 的 codebuddy 配置；写回统一用新结构。
"""

from __future__ import annotations

import re

AGENT_SPEC_VERSION = 1

# 约束（与 cortexia_external_agent 共用）
DEFAULT_TIMEOUT_SECONDS = 600
MIN_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 3600
MAX_TURNS_LIMIT = 200

VALID_PERMISSION_MODES = (
    "auto", "default", "acceptEdits", "plan", "bypassPermissions", "dontAsk",
)

KNOWN_MODELS = [
    "", "default-model", "deepseek-v4.1-flash", "glm-5.3", "glm-5.3-flash",
    "kimi-k3", "kimi-k2.6", "kimi-k2.8-preview", "hy4-preview", "hy3",
    "minimax-m3-pay", "minimax-m2.7",
]

AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")

# 适配器声明：新增平台只需要在 AGENT_ADAPTERS 里加一项，或在 config 里引用已有 adapter。
# kind: "cli" = 子进程调用；"sdk" = 本进程内 Python 包调用（不需要 command）
AGENT_ADAPTERS: dict[str, dict] = {
    "codebuddy_cli": {
        "kind": "cli",
        "title": "WorkBuddy（CodeBuddy Code CLI）",
        "description": "通过 codebuddy CLI 的 -p 非交互模式派发任务，"
                       "支持 --output-format stream-json 进度与结果验收",
        "headless": True,
        "default_id": "codebuddy",
        "command_names": ("codebuddy", "cbc"),
        "command_candidates": (
            "%LOCALAPPDATA%/codebuddy/bin/codebuddy.exe",
            "~/.local/bin/codebuddy",
            "~/.codebuddy/bin/codebuddy",
        ),
        "models": KNOWN_MODELS,
        "permission_modes": VALID_PERMISSION_MODES,
        "defaults": {
            "model": "",
            "permission_mode": "auto",
            "max_turns": 0,
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
            "extra_args": [],
            "env": {},
        },
        "probe": {
            "prompt": "只回答：ok",
            "permission_mode": "plan",
        },
        "login_hint": "首次使用请在本机终端运行一次 `codebuddy` 并完成 /login；"
                      "登录态由 CLI 保存在 ~/.codebuddy，Cortexia 不保存密码或 token。",
        "note": "支持 -p 非交互 + stream-json 进度，用前需在本机 CLI 登录过一次",
        "missing_note": "未找到 codebuddy / cbc 可执行文件",
    },
    "codebuddy_sdk": {
        "kind": "sdk",
        "package": "codebuddy-agent-sdk",
        "title": "WorkBuddy（CodeBuddy Agent SDK）",
        "description": "通过 Python 包 codebuddy-agent-sdk 调用 CodeBuddy；"
                       "装包即用（包内自带 headless 二进制），复用 ~/.codebuddy 登录态",
        "headless": True,
        "default_id": "codebuddy-sdk",
        "default_enabled": True,
        "command_names": (),
        "command_candidates": (),
        "models": KNOWN_MODELS,
        "permission_modes": VALID_PERMISSION_MODES,
        "defaults": {
            "model": "",
            "permission_mode": "auto",
            "max_turns": 0,
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
            "extra_args": [],
            "env": {},
        },
        "probe": {
            "prompt": "只回答：ok",
            "permission_mode": "plan",
        },
        "login_hint": "需要本机已登录过 codebuddy（复用 ~/.codebuddy 登录态）；"
                      "也可在 env 里配 CODEBUDDY_API_KEY + CODEBUDDY_INTERNET_ENVIRONMENT=internal。",
        "note": "SDK 方式：一个 pip 包即可（自带 headless 二进制），不需要配置 CLI 路径",
        "missing_note": "未安装 codebuddy-agent-sdk（pip install codebuddy-agent-sdk）",
    },
    "trae_cli": {
        "kind": "cli",
        "title": "Trae CN",
        "description": "Trae CN 的 CLI 只能打开 IDE 窗口（chat 子命令需要桌面界面），"
                       "不支持无头派发",
        "headless": False,
        "default_id": "trae",
        "command_names": ("trae-cn", "trae"),
        "command_candidates": (),
        "models": [],
        "permission_modes": [],
        "defaults": {
            "model": "",
            "permission_mode": "auto",
            "max_turns": 0,
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
            "extra_args": [],
            "env": {},
        },
        "login_hint": "",
        "note": "Trae CN 的 CLI 只能打开 IDE 窗口（chat 子命令需要桌面界面），"
                "暂不支持无头派发",
        "missing_note": "未找到 trae-cn / trae 可执行文件",
    },
}

_DEFAULT_AGENT_FIELDS = {
    "model": "",
    "permission_mode": "auto",
    "max_turns": 0,
    "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
    "extra_args": [],
    "env": {},
}


def _clamp_int(value, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(number, maximum))


def _as_bool(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    if value is None:
        return default
    return bool(value)


def adapter_view(adapter_id: str) -> dict | None:
    """给 UI / CLI 看的适配器元数据（不含检测与执行逻辑）。"""
    spec = AGENT_ADAPTERS.get(adapter_id)
    if not spec:
        return None
    return {
        "id": adapter_id,
        "kind": str(spec.get("kind") or "cli"),
        "package": str(spec.get("package") or ""),
        "title": spec.get("title", adapter_id),
        "description": spec.get("description", ""),
        "headless": bool(spec.get("headless")),
        "models": list(spec.get("models") or []),
        "permissionModes": list(spec.get("permission_modes") or []),
        "defaults": dict(spec.get("defaults") or _DEFAULT_AGENT_FIELDS),
        "loginHint": spec.get("login_hint", ""),
        "note": spec.get("note", ""),
        "missingNote": spec.get("missing_note", ""),
    }


def adapters_view() -> list[dict]:
    return [adapter_view(aid) for aid in AGENT_ADAPTERS]


def normalize_agent(raw: dict, default_adapter: str | None = None,
                    index: int = 0) -> dict:
    """把一条 agent 配置规整成合法结构。不认识 adapter 时保留型号，
    headless=False 由上层拒绝派发，不静默吞掉。"""
    raw = raw if isinstance(raw, dict) else {}
    adapter_id = str(raw.get("adapter") or raw.get("type")
                     or default_adapter or "codebuddy_cli").strip()
    spec = AGENT_ADAPTERS.get(adapter_id) or {}
    defaults = spec.get("defaults") or _DEFAULT_AGENT_FIELDS
    defaults = {**_DEFAULT_AGENT_FIELDS, **defaults}

    agent_id = str(raw.get("id") or spec.get("default_id")
                   or adapter_id or f"agent{index + 1}").strip().lower()
    if not AGENT_ID_RE.match(agent_id):
        agent_id = re.sub(r"[^a-z0-9_-]", "-", agent_id).strip("-")[:40] or f"agent{index + 1}"
    name = str(raw.get("name") or raw.get("title")
               or spec.get("title") or agent_id).strip()

    command = str(raw.get("command") or raw.get("path") or "").strip()
    model = str(raw.get("model") if raw.get("model") is not None
                else defaults.get("model", "")).strip()
    permission_mode = str(raw.get("permission_mode")
                          or defaults.get("permission_mode") or "auto").strip()
    allowed_modes = spec.get("permission_modes") or []
    if allowed_modes and permission_mode not in allowed_modes:
        permission_mode = str(defaults.get("permission_mode") or "auto")

    max_turns = _clamp_int(
        raw.get("max_turns", defaults.get("max_turns", 0)),
        0, 0, MAX_TURNS_LIMIT,
    )
    timeout = _clamp_int(
        raw.get("timeout_seconds", defaults.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
        DEFAULT_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS,
    )

    extra_args = raw.get("extra_args")
    if not isinstance(extra_args, list):
        extra_args = list(defaults.get("extra_args") or [])
    extra_args = [str(x).strip() for x in extra_args if str(x).strip()]

    env = raw.get("env")
    if not isinstance(env, dict):
        env = dict(defaults.get("env") or {})
    env = {str(k).strip(): str(v) for k, v in env.items() if str(k).strip()}

    return {
        "id": agent_id,
        "name": name,
        "adapter": adapter_id,
        "enabled": _as_bool(raw.get("enabled", True), True),
        "command": command,
        "model": model,
        "permission_mode": permission_mode,
        "max_turns": max_turns,
        "timeout_seconds": timeout,
        "extra_args": extra_args,
        "env": env,
    }


def _legacy_agents(raw: dict) -> list[dict]:
    """旧版平铺配置 → agents 列表。"""
    agents = [normalize_agent({
        "id": "codebuddy",
        "adapter": "codebuddy_cli",
        "command": raw.get("codebuddy_path") or "",
        "model": raw.get("model") or "",
        "max_turns": raw.get("max_turns") or 0,
        "permission_mode": raw.get("permission_mode") or "auto",
        "timeout_seconds": raw.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS,
        "extra_args": raw.get("extra_args") or [],
    })]
    if raw.get("trae_path"):
        agents.append(normalize_agent({
            "id": "trae",
            "adapter": "trae_cli",
            "command": str(raw.get("trae_path") or ""),
        }))
    return agents


def _ensure_default_adapters(agents: list[dict]) -> list[dict]:
    """配置里没出现的适配器补一条默认占位，保证平台清单稳定。

    `default_enabled=True` 的适配器（如 SDK 适配器：装包即用）默认启用，
    其余补禁用占位。
    """
    present = {a.get("adapter") for a in agents}
    out = list(agents)
    for adapter_id, spec in AGENT_ADAPTERS.items():
        if adapter_id in present:
            continue
        default = normalize_agent({
            "id": spec.get("default_id") or adapter_id,
            "adapter": adapter_id,
            "enabled": bool(spec.get("default_enabled", False)),
        })
        out.append(default)
    return out


def normalize_config(raw: dict) -> dict:
    """把配置文件内容规整为 {"version": 1, "agents": [...]}。

    兼容三种输入：
      1. {"agents": [...]}（当前规范）
      2. {"agents": {id: {...}}}（map 形式，自动补 id）
      3. 旧版平铺字段（codebuddy_path / model / ...）
      4. 空配置 / 非法值 → 默认 agents（codebuddy + trae 占位）
    顶层 auto_accept 原样保留（运行结束自动验收，默认关闭）。
    """
    raw = raw if isinstance(raw, dict) else {}
    agents_raw = raw.get("agents")
    agents: list[dict] = []
    if isinstance(agents_raw, list):
        for index, item in enumerate(agents_raw):
            if isinstance(item, dict):
                agents.append(normalize_agent(item, index=index))
    elif isinstance(agents_raw, dict):
        for agent_id, item in agents_raw.items():
            if isinstance(item, dict):
                agents.append(normalize_agent({**item, "id": item.get("id") or agent_id}))
    elif any(key in raw for key in (
            "codebuddy_path", "model", "max_turns", "permission_mode",
            "timeout_seconds", "extra_args", "trae_path")):
        agents = _legacy_agents(raw)

    # 去重 id
    seen: set[str] = set()
    unique: list[dict] = []
    for agent in agents:
        base_id = agent["id"]
        suffix = 2
        while agent["id"] in seen:
            agent["id"] = f"{base_id}-{suffix}"
            suffix += 1
        seen.add(agent["id"])
        unique.append(agent)
    if not unique:
        unique = [normalize_agent({"id": "codebuddy", "adapter": "codebuddy_cli"})]
    unique = _ensure_default_adapters(unique)
    config = {"version": AGENT_SPEC_VERSION, "agents": unique}
    if "auto_accept" in raw:
        config["auto_accept"] = _as_bool(raw.get("auto_accept"), False)
    return config


def find_agent(config: dict, agent_id: str | None = None) -> dict | None:
    """按 id 找 agent；不传 id 用默认 codebuddy。"""
    agents = config.get("agents") if isinstance(config, dict) else None
    if not isinstance(agents, list):
        return None
    wanted = str(agent_id or "codebuddy")
    for agent in agents:
        if agent.get("id") == wanted:
            return agent
    if wanted == "codebuddy":
        # 配置里只有自定义 id 的 codebuddy_cli 时，回退到第一个该适配器
        for agent in agents:
            if agent.get("adapter") == "codebuddy_cli":
                return agent
    return None


def spec_view() -> dict:
    """机器可读的规范（供 `external-agent spec` 和脚本查询）。"""
    agent_props = {
        "id": {"type": "string", "pattern": AGENT_ID_RE.pattern,
               "description": "agent 唯一标识，派发时的 platform 值"},
        "name": {"type": "string", "description": "展示名称"},
        "adapter": {"type": "string", "enum": list(AGENT_ADAPTERS),
                    "description": "适配器：决定怎么启动 CLI、解析事件流和探测登录"},
        "enabled": {"type": "boolean", "default": True},
        "command": {"type": "string", "default": "",
                    "description": "CLI 路径；空表示按 adapter 自动探测"},
        "model": {"type": "string", "default": "",
                  "description": "模型 ID；空用 CLI 默认"},
        "permission_mode": {"type": "string", "enum": list(VALID_PERMISSION_MODES),
                            "default": "auto"},
        "max_turns": {"type": "integer", "minimum": 0, "maximum": MAX_TURNS_LIMIT,
                      "default": 0, "description": "0 = 不限制；对应 --max-turns"},
        "timeout_seconds": {"type": "integer", "minimum": MIN_TIMEOUT_SECONDS,
                            "maximum": MAX_TIMEOUT_SECONDS,
                            "default": DEFAULT_TIMEOUT_SECONDS},
        "extra_args": {"type": "array", "items": {"type": "string"}, "default": [],
                       "description": "追加到 CLI 参数末尾"},
        "env": {"type": "object", "additionalProperties": {"type": "string"},
                "default": {}, "description": "追加到子进程环境变量"},
    }
    return {
        "name": "cortexia-external-agent-spec",
        "version": AGENT_SPEC_VERSION,
        "configFile": ".cortexia/external_agents.json",
        "schema": {
            "type": "object",
            "properties": {
                "version": {"type": "integer", "const": AGENT_SPEC_VERSION},
                "agents": {"type": "array", "items": {"$ref": "#/agent"}},
                "auto_accept": {"type": "boolean", "default": False,
                                "description": "运行结束后自动验收并写回链图（默认关闭）"},
            },
            "agent": {
                "type": "object",
                "required": ["id", "adapter"],
                "properties": agent_props,
            },
        },
        "adapters": adapters_view(),
        "protocol": {
            "transport": "cli-subprocess",
            "outputEventTypes": ["system", "assistant", "user", "result"],
            "resultFields": [
                "subtype", "is_error", "result", "session_id", "duration_ms",
                "num_turns", "usage", "total_cost_usd", "errors", "errors_info",
                "permission_denials",
            ],
            "resultSubtypes": ["success", "error_during_execution",
                               "error_max_turns", "error_max_budget_usd"],
            "errorCategories": ["auth", "quota", "network", "model_service",
                                "cancelled", "internal"],
        },
        "runStatuses": ["running", "succeeded", "failed", "timeout",
                        "cancelled", "interrupted"],
        "acceptanceStatuses": ["pending", "passed", "failed", "needs_review"],
        "acceptanceMethods": ["objective", "llm", "status", "manual"],
        "runRecord": {
            "path": ".cortexia/external_runs/<run_id>.json",
            "logPath": ".cortexia/external_runs/<run_id>.jsonl",
        },
    }
