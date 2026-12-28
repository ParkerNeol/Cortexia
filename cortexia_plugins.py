#!/usr/bin/env python3
"""cortexia_plugins — 插件系统

插件是"能带自己代码和工具的能力包"。跟技能的区别：技能只给模型看说明书，
插件能注册新的工具函数，模型在工具循环里可以直接调用。

目录约定（按优先级，靠前的同名插件胜出）：
    plugins/<name>/plugin.json
    .cortexia/plugins/<name>/plugin.json

plugin.json：
    name        必填，kebab-case，全局唯一
    version     可选
    description 必填，一句话
    entry       可选，入口模块文件名（默认 tools.py）
    enabled     可选，false 时不加载（设置页开关写这里）
    tools       必填，工具声明列表，每项含 name/description/input_schema/risk

入口模块只要求导出一个函数：
    def execute(tool_name: str, args: dict, ctx) -> dict

ctx 是 WorkspaceToolContext，插件可以读 ctx.workspace / ctx.vault_dir。
权限由框架层统一执行（见 cortexia_workspace_tools.WorkspaceToolContext.execute_one），
插件代码内部不需要也不应该自己调 permission.check。

安全边界：插件代码就是普通 Python 模块，加载即执行。所以 plugins/ 目录
默认只放仓库自带的插件，第三方插件必须人工放进去，不做运行时沙箱。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from cortexia_workspace import VAULT_DIR

CODE_DIR = Path(__file__).resolve().parent
# 跟技能一样：代码目录（安装版只读）优先，数据目录（可写）兜底。
# 打包版首次启动会把 plugins/ 复制到 CORTEXIA_HOME/plugins，之后设置页改的是那份。
PLUGIN_ROOTS = (
    CODE_DIR / "plugins",
    VAULT_DIR / "plugins",
    VAULT_DIR / ".cortexia" / "plugins",
)
MANIFEST_NAME = "plugin.json"
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
VALID_RISK = ("readonly", "normal", "high")


class PluginError(ValueError):
    """插件清单或入口模块不合法。"""


@dataclass(frozen=True)
class PluginTool:
    name: str
    description: str
    input_schema: dict
    risk: str = "normal"
    # --- Tool Runtime Spec v2 可选元数据（docs/tool-library-spec.md 2.2）---
    effect: str | None = None
    idempotent: bool | None = None
    timeout_ms: int | None = None
    cancelable: bool | None = None
    progress: bool | None = None
    long_running: bool | None = None
    resource: str | None = None
    limits: dict | None = None
    verify: dict | None = None
    undo: dict | None = None
    cost_hint: str | None = None
    isolation: str | None = None


@dataclass
class Plugin:
    name: str
    description: str
    path: Path
    entry: Path
    tools: tuple[PluginTool, ...]
    version: str = ""
    enabled: bool = True
    error: str = ""
    _module: object = field(default=None, repr=False, compare=False)

    @property
    def ok(self) -> bool:
        return not self.error


def _validate_tool(raw: object, plugin_name: str) -> PluginTool:
    if not isinstance(raw, dict):
        raise PluginError(f"{plugin_name}: tools 项必须是对象")
    name = str(raw.get("name") or "").strip()
    if not _TOOL_NAME_RE.match(name):
        raise PluginError(f"{plugin_name}: 工具名不合法 '{name}'（小写字母开头，只含 a-z0-9_）")
    description = str(raw.get("description") or "").strip()
    if not description:
        raise PluginError(f"{plugin_name}.{name}: 缺少 description")
    schema = raw.get("input_schema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise PluginError(f"{plugin_name}.{name}: input_schema 必须是 type=object 的对象")
    risk = str(raw.get("risk") or "normal").strip()
    if risk not in VALID_RISK:
        raise PluginError(f"{plugin_name}.{name}: risk 必须是 {VALID_RISK} 之一，收到 '{risk}'")
    extra = _validate_tool_meta(raw, plugin_name, name)
    return PluginTool(name=name, description=description, input_schema=schema,
                      risk=risk, **extra)


def _validate_tool_meta(raw: dict, plugin_name: str, name: str) -> dict:
    """校验 v2 可选元数据；未出现的字段不放进返回值，保持旧 manifest 行为不变。"""
    from cortexia_tool_runtime import (
        VALID_COST_HINTS, VALID_EFFECTS, VALID_ISOLATION,
    )

    tag = f"{plugin_name}.{name}"
    out: dict = {}

    def _bad(field: str, expected: str, value) -> PluginError:
        return PluginError(f"{tag}: {field} 必须是 {expected}，收到 {value!r}")

    for field in ("idempotent", "cancelable", "progress", "long_running"):
        if field in raw and raw[field] is not None:
            if not isinstance(raw[field], bool):
                raise _bad(field, "bool", raw[field])
            out[field] = raw[field]

    for field in ("effect",):
        if field in raw and raw[field] is not None:
            val = str(raw[field]).strip()
            if val not in VALID_EFFECTS:
                raise _bad(field, f"{VALID_EFFECTS} 之一", raw[field])
            out[field] = val

    if "timeout_ms" in raw and raw["timeout_ms"] is not None:
        val = raw["timeout_ms"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or int(val) <= 0:
            raise _bad("timeout_ms", "正整数", raw["timeout_ms"])
        out["timeout_ms"] = int(val)

    if "resource" in raw and raw["resource"] is not None:
        val = raw["resource"]
        if not isinstance(val, str) or not val.strip():
            raise _bad("resource", "非空字符串", raw["resource"])
        out["resource"] = val.strip()

    if "limits" in raw and raw["limits"] is not None:
        val = raw["limits"]
        if not isinstance(val, dict):
            raise _bad("limits", "对象", raw["limits"])
        limits: dict[str, int] = {}
        for key, num in val.items():
            if isinstance(num, bool) or not isinstance(num, (int, float)) or int(num) < 0:
                raise _bad(f"limits.{key}", "非负整数", num)
            limits[str(key)] = int(num)
        out["limits"] = limits

    if "verify" in raw and raw["verify"] is not None:
        val = raw["verify"]
        if not isinstance(val, dict):
            raise _bad("verify", "对象", raw["verify"])
        kind = str(val.get("kind") or "").strip()
        if kind not in ("self", "tools", "none"):
            raise _bad("verify.kind", "self / tools / none", val.get("kind"))
        verify = dict(val)
        verify["kind"] = kind
        if kind == "tools":
            tools = verify.get("tools")
            if (not isinstance(tools, list) or not tools
                    or any(not isinstance(t, str) or not t.strip() for t in tools)):
                raise _bad("verify.tools", "非空工具名列表", tools)
            verify["tools"] = [t.strip() for t in tools]
        if "reason" in verify and not isinstance(verify["reason"], str):
            raise _bad("verify.reason", "字符串", verify["reason"])
        out["verify"] = verify

    if "undo" in raw and raw["undo"] is not None:
        val = raw["undo"]
        if not isinstance(val, dict):
            raise _bad("undo", "对象", raw["undo"])
        out["undo"] = dict(val)

    if "cost_hint" in raw and raw["cost_hint"] is not None:
        val = str(raw["cost_hint"]).strip()
        if val not in VALID_COST_HINTS:
            raise _bad("cost_hint", f"{VALID_COST_HINTS} 之一", raw["cost_hint"])
        out["cost_hint"] = val

    if "isolation" in raw and raw["isolation"] is not None:
        val = str(raw["isolation"]).strip()
        if val not in VALID_ISOLATION:
            raise _bad("isolation", f"{VALID_ISOLATION} 之一", raw["isolation"])
        out["isolation"] = val

    return out


def _parse_manifest(manifest_path: Path) -> Plugin:
    plugin_dir = manifest_path.parent
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginError(f"{manifest_path}: 无法读取 plugin.json: {exc}")

    if not isinstance(raw, dict):
        raise PluginError(f"{manifest_path}: plugin.json 顶层必须是对象")

    name = str(raw.get("name") or "").strip()
    if not _NAME_RE.match(name):
        raise PluginError(f"{manifest_path}: name 不合法 '{name}'（kebab-case）")
    if name != plugin_dir.name:
        raise PluginError(
            f"{manifest_path}: name '{name}' 必须与目录名 '{plugin_dir.name}' 一致"
        )

    description = str(raw.get("description") or "").strip()
    if not description:
        raise PluginError(f"{manifest_path}: 缺少 description")

    entry_name = str(raw.get("entry") or "tools.py").strip()
    entry = (plugin_dir / entry_name).resolve()
    try:
        entry.relative_to(plugin_dir.resolve())
    except ValueError:
        raise PluginError(f"{manifest_path}: entry 不能指向插件目录之外")

    tools_raw = raw.get("tools")
    if not isinstance(tools_raw, list) or not tools_raw:
        raise PluginError(f"{manifest_path}: tools 必须是非空列表")
    tools = tuple(_validate_tool(item, name) for item in tools_raw)

    seen: set[str] = set()
    for tool in tools:
        if tool.name in seen:
            raise PluginError(f"{manifest_path}: 工具名重复 '{tool.name}'")
        seen.add(tool.name)

    return Plugin(
        name=name,
        description=description,
        path=plugin_dir,
        entry=entry,
        tools=tools,
        version=str(raw.get("version") or "").strip(),
        enabled=raw.get("enabled", True) is not False,
    )


def _scan_root(root: Path) -> dict[str, Plugin]:
    found: dict[str, Plugin] = {}
    if not root.is_dir():
        return found
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        manifest = entry / MANIFEST_NAME
        if not manifest.is_file():
            continue
        try:
            plugin = _parse_manifest(manifest)
        except PluginError as exc:
            plugin = Plugin(
                name=entry.name,
                description="",
                path=entry,
                entry=entry,
                tools=(),
                error=str(exc),
            )
        found.setdefault(plugin.name, plugin)
    return found


def discover_plugins() -> dict[str, Plugin]:
    """扫描所有插件根目录，靠前的根目录同名插件优先。"""
    merged: dict[str, Plugin] = {}
    for root in PLUGIN_ROOTS:
        for name, plugin in _scan_root(root).items():
            merged.setdefault(name, plugin)
    return merged


def _module_name(plugin: Plugin) -> str:
    return f"cortexia_plugin_{plugin.name.replace('-', '_')}"


def load_plugin_module(plugin: Plugin):
    """动态加载插件入口模块，同一插件只加载一次。"""
    if plugin._module is not None:
        return plugin._module
    if plugin.error:
        raise PluginError(plugin.error)
    if not plugin.entry.is_file():
        raise PluginError(f"{plugin.name}: 入口模块不存在 {plugin.entry}")

    mod_name = _module_name(plugin)
    spec = importlib.util.spec_from_file_location(mod_name, plugin.entry)
    if spec is None or spec.loader is None:
        raise PluginError(f"{plugin.name}: 无法为 {plugin.entry} 创建模块规格")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(mod_name, None)
        raise PluginError(f"{plugin.name}: 加载入口模块失败: {exc}") from exc

    if not callable(getattr(module, "execute", None)):
        sys.modules.pop(mod_name, None)
        raise PluginError(f"{plugin.name}: 入口模块必须导出 execute(tool_name, args, ctx)")

    plugin._module = module
    return module


def active_plugins(plugins: dict[str, Plugin] | None = None) -> dict[str, Plugin]:
    """已启用且清单合法的插件。"""
    plugins = plugins if plugins is not None else discover_plugins()
    return {name: p for name, p in plugins.items() if p.enabled and p.ok}


def plugin_tools(plugins: dict[str, Plugin] | None = None) -> dict[str, tuple[Plugin, PluginTool]]:
    """工具名 -> (插件, 工具声明)。工具名冲突时先到先得。"""
    merged: dict[str, tuple[Plugin, PluginTool]] = {}
    for plugin in active_plugins(plugins).values():
        for tool in plugin.tools:
            merged.setdefault(tool.name, (plugin, tool))
    return merged


def plugin_tool_schemas(plugins: dict[str, Plugin] | None = None) -> list[dict]:
    """转成 Function Calling 用的 JSON Schema 列表。

    附带 meta（effect / idempotent / timeout_ms / long_running / cost_hint /
    progress / resource）供 tool_search / tool list 展示；OpenAI schema 转换
    只取 name / description / input_schema，多余键被忽略。
    """
    import cortexia_tool_runtime as runtime

    schemas: list[dict] = []
    for plugin, tool in plugin_tools(plugins).values():
        spec = runtime.resolve_tool_spec(tool.name, tool, plugin.name)
        schemas.append({
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema,
            "meta": {
                "effect": spec["effect"],
                "idempotent": spec["idempotent"],
                "timeout_ms": spec["timeout_ms"],
                "long_running": spec["long_running"],
                "progress": spec["progress"],
                "cost_hint": spec["cost_hint"],
                "resource": spec["resource"],
                "risk": spec["risk"],
                "spec_version": runtime.SPEC_VERSION if spec["v2_declared"] else runtime.LEGACY_SPEC_VERSION,
            },
        })
    return schemas


def execute_plugin_tool(
    tool_name: str,
    args: dict,
    ctx,
    plugins: dict[str, Plugin] | None = None,
) -> dict:
    """执行插件工具。未知工具返回 error，不抛异常。"""
    entry = plugin_tools(plugins).get(tool_name)
    if entry is None:
        return {"error": f"未知插件工具: {tool_name}"}
    plugin, _tool = entry
    # 必填参数预校验：模型偶尔会把参数名猜错（例如 eda_search 传 keyword 而不是 query），
    # 直接执行只会得到“缺少 query”，看不出可用参数。这里统一给出可用参数名和误写项，
    # 让下一次调用能自我纠正，而不是原样重试。
    schema = _tool.input_schema if isinstance(_tool.input_schema, dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    args_in = args if isinstance(args, dict) else {}
    missing = [str(r) for r in required if r not in args_in or args_in.get(r) is None]
    if missing:
        known = ", ".join(str(k) for k in props.keys()) or "(无)"
        unknown = [str(k) for k in args_in.keys() if props and k not in props]
        msg = f"{tool_name} 缺少必填参数：{', '.join(missing)}。可用参数：{known}。"
        if unknown:
            msg += f" 未识别参数：{', '.join(unknown)}（参数名可能写错了）。"
        msg += " 改参数后重试，不要原样重复。"
        return {"error": msg, "error_code": "INVALID_ARG", "ok": False}
    try:
        module = load_plugin_module(plugin)
    except PluginError as exc:
        return {"error": str(exc)}
    try:
        result = module.execute(tool_name, args, ctx)
    except Exception as exc:
        import cortexia_abort
        if isinstance(exc, cortexia_abort.Aborted):
            return {"error": str(exc), "aborted": True, "error_code": "ABORTED"}
        import cortexia_tool_runtime as runtime
        if isinstance(exc, runtime.ToolTimeout):
            return {"error": str(exc), "error_code": "TIMEOUT"}
        if isinstance(exc, runtime.ToolBudgetExceeded):
            return {"error": str(exc), "error_code": "BUDGET_EXCEEDED"}
        if isinstance(exc, runtime.ResourceBusy):
            return {
                "error": str(exc),
                "error_code": "BUSY",
                "resource": exc.resource,
                "holder_run_id": exc.holder_run_id,
                "holder_tool": exc.holder_tool,
            }
        return {"error": f"{plugin.name}.{tool_name} 执行失败: {exc}"}
    if not isinstance(result, dict):
        return {"error": f"{plugin.name}.{tool_name} 返回值必须是 dict，收到 {type(result).__name__}"}
    return result


def _writable_manifest(name: str) -> Path | None:
    """找一个可写的 plugin.json：优先数据目录，跳过只读的代码目录。"""
    for root in PLUGIN_ROOTS:
        manifest = root / name / MANIFEST_NAME
        if manifest.is_file():
            try:
                manifest.parent.resolve()
                if os.access(manifest.parent, os.W_OK):
                    return manifest
            except OSError:
                continue
    return None


def set_plugin_enabled(name: str, enabled: bool) -> Path:
    """改写插件目录下 plugin.json 的 enabled 字段。返回被改写的文件路径。

    打包版代码目录只读，所以优先写数据目录那份；如果插件只在只读目录里，
    复制一份到数据目录再改。
    """
    plugins = discover_plugins()
    plugin = plugins.get(name)
    if plugin is None:
        raise PluginError(f"插件不存在: {name}")

    manifest = _writable_manifest(name)
    if manifest is None:
        # 只在只读目录里：复制到可写的数据目录
        target_root = VAULT_DIR / "plugins"
        target_dir = target_root / name
        try:
            import shutil
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(plugin.path, target_dir, dirs_exist_ok=True)
        except OSError as exc:
            raise PluginError(f"无法把插件复制到可写目录: {exc}")
        manifest = target_dir / MANIFEST_NAME

    raw = json.loads(manifest.read_text(encoding="utf-8"))
    raw["enabled"] = bool(enabled)
    manifest.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def check_plugins(plugins: dict[str, Plugin] | None = None) -> list[str]:
    """静态校验：返回问题列表，空列表表示全部通过。"""
    plugins = plugins if plugins is not None else discover_plugins()
    problems: list[str] = []
    tool_owners: dict[str, str] = {}

    from cortexia_workspace_tools import WORKSPACE_TOOL_FUNCTIONS
    from cortexia_tools import TOOL_FUNCTIONS

    builtin = set(WORKSPACE_TOOL_FUNCTIONS) | set(TOOL_FUNCTIONS) | {
        "skill", "subagent", "exit_plan_mode",
    }

    for name, plugin in sorted(plugins.items()):
        if plugin.error:
            problems.append(plugin.error)
            continue
        for tool in plugin.tools:
            if tool.name in builtin:
                problems.append(f"{name}.{tool.name}: 与内置工具重名")
            owner = tool_owners.get(tool.name)
            if owner is not None:
                problems.append(f"{name}.{tool.name}: 与插件 {owner} 的工具重名")
            else:
                tool_owners[tool.name] = name
        if plugin.enabled:
            try:
                load_plugin_module(plugin)
            except PluginError as exc:
                problems.append(str(exc))
    return problems
