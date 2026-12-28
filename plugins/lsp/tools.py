"""lsp 插件：语言服务器代码智能。

核心逻辑在 cortexia_lsp.py。这里做路径解析（工作区内）、参数校验与分发。
权限由框架层按 manifest 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

import cortexia_lsp as lsp
from cortexia_workspace import WorkspaceViolation


def _fail(message: str, **payload) -> dict:
    return {"ok": False, "error": message, **payload}


def _as_pos_int(value, name: str) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是正整数，收到 {value!r}")
    if n < 1:
        raise ValueError(f"{name} 必须 >= 1，收到 {n}")
    return n


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    root = str(ctx.workspace.root)
    try:
        if tool_name == "lsp_status":
            return {"ok": True, **lsp.status()}

        if tool_name == "lsp_stop":
            return {"ok": True, **lsp.shutdown_all()}

        # 其余都要 path
        path = ctx.workspace.resolve(args.get("path") or "", must_exist=True)
        path = str(path)

        if tool_name == "lsp_diagnostics":
            return {"ok": True, **lsp.diagnostics(path, root)}

        if tool_name in ("lsp_definition", "lsp_references", "lsp_hover"):
            line = _as_pos_int(args.get("line"), "line")
            column = _as_pos_int(args.get("column"), "column")
            if tool_name == "lsp_definition":
                return {"ok": True, **lsp.definition(path, line, column, root)}
            if tool_name == "lsp_hover":
                return {"ok": True, **lsp.hover(path, line, column, root)}
            include_decl = args.get("include_declaration", True)
            return {"ok": True, **lsp.references(path, line, column, root,
                                                 include_declaration=bool(include_decl))}

        if tool_name == "lsp_symbols":
            return {"ok": True, **lsp.document_symbols(path, root)}

        return _fail(f"lsp 不认识工具: {tool_name}")
    except lsp.LspError as exc:
        return _fail(str(exc))
    except WorkspaceViolation as exc:
        return _fail(str(exc))
    except FileNotFoundError as exc:
        return _fail(str(exc))
    except ValueError as exc:
        return _fail(str(exc))
