#!/usr/bin/env python3
"""cortexia-mcp-server — Cortexia MCP 服务器

通过 Model Context Protocol (MCP) 向 Claude Code 暴露 Cortexia 核心能力。
自动注册为 .claude/settings.json 中的 mcpServers.cortexia。

用法:
    python cortexia-mcp-server.py

工具列表:
    cortexia_chain_stats    链图统计
    cortexia_chain_recall   关键词召回链尾
    cortexia_chain_add      添加链尾
    cortexia_query          组合链召回 + 知识笔记检索
    cortexia_extract        三层文本提取
    cortexia_session_finish 完结会话 + 提取
    cortexia_scaffold       项目脚手架
    cortexia_preferences    读取/更新用户偏好
"""

import asyncio
import json
import os
import sys
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# MCP SDK
# ---------------------------------------------------------------------------
from mcp.server import Server
from mcp.server.models import InitializationOptions
import mcp.server.stdio
import mcp.types as types

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()

server = Server("cortexia")


# ===========================================================================
# 延迟导入工具函数（服务器启动时不加载 Cortexia 模块）
# ===========================================================================

def _import_chain():
    """延迟导入 ChainGraph。"""
    sys.path.insert(0, str(VAULT_DIR))
    from cortexia_chain import ChainGraph
    return ChainGraph


def _import_session_extract():
    """延迟导入三层提取模块。"""
    sys.path.insert(0, str(VAULT_DIR))
    import importlib.util
    spec = importlib.util.spec_from_file_location("cortexia_session_extract",
                                                   str(VAULT_DIR / "cortexia_session_extract.py"))
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    return None


def _import_project_scaffold():
    """延迟导入脚手架模块。"""
    sys.path.insert(0, str(VAULT_DIR))
    import importlib.util
    spec = importlib.util.spec_from_file_location("cortexia_project_scaffold",
                                                   str(VAULT_DIR / "cortexia_project_scaffold.py"))
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    return None


def _import_note_search():
    """延迟导入知识笔记检索。"""
    sys.path.insert(0, str(VAULT_DIR))
    from cortexia_note_search import NoteSearcher
    return NoteSearcher


# ===========================================================================
# 工具实现
# ===========================================================================

def _run_chain_stats() -> dict:
    """链图统计。"""
    ChainGraph = _import_chain()
    cg = ChainGraph()
    stats = cg.stats()
    top = cg.get_top_heads(10)
    return {
        "stats": stats,
        "top_heads": [
            {"keyword": h["keyword"], "tail_count": h["tail_count"]}
            for h in top
        ],
    }


def _run_chain_recall(keywords: list[str], top_k: int = 5,
                       min_confidence: float = 0.6,
                       dimension: str = "",
                       include_explicit_only: bool = False) -> list[dict]:
    """关键词召回链尾。

    关键词先用 query_tokens 分词：模型传进来的常是整句（"我最近在减脂"），
    不切词就整串去匹配链首，永远命中不到。
    """
    ChainGraph = _import_chain()
    from cortexia_note_search import query_tokens, content_tokens
    cg = ChainGraph()
    tokens: list[str] = []
    for kw in keywords:
        tokens.extend(query_tokens(kw))
    if not tokens:
        return []
    content_kw: list[str] = []
    for kw in keywords:
        content_kw.extend(content_tokens(kw))
    results = cg.recall(
        tokens, top_k=top_k, min_confidence=min_confidence,
        dimensions=[dimension] if dimension else None,
        include_explicit_only=include_explicit_only,
        content_keywords=content_kw or None,
        query_text=" ".join(keywords),
    )
    return [
        {
            "tail_id": r["tail_id"],
            "title": r["tail"].title,
            "summary": r["tail"].summary[:200] if r["tail"].summary else "",
            "score": r["score"],
            "matched_keywords": r["matched_keywords"],
            "matched_dimensions": r["matched_dimensions"],
            "session_id": r["tail"].session_id,
            "created_at": r["tail"].created_at,
        }
        for r in results
    ]


def _run_chain_add(keywords: list[str], title: str = "",
                    summary: str = "", content: str = "",
                    dimension: str = "knowledge") -> dict:
    """添加链尾。"""
    ChainGraph = _import_chain()
    cg = ChainGraph()
    session_id = datetime.now().strftime("session_%Y%m%d_%H%M%S")
    tail_id = cg.add_project(keywords, session_id, title=title,
                              summary=summary, content=content,
                              dimension=dimension or "knowledge")
    return {"tail_id": tail_id, "session_id": session_id}


def _run_query(query: str, top_k: int = 5) -> dict:
    """组合链召回 + 知识笔记检索。"""
    # 链召回
    chain_results = _run_chain_recall([query], top_k=top_k)

    # 知识笔记检索（如果可用）
    cloud_results = None
    try:
        NoteSearcher = _import_note_search()
        engine = NoteSearcher(VAULT_DIR)
        notes = engine.search(query, max_results=5)
        if notes:
            cloud_results = [
                {"title": n.get("title", ""), "path": n.get("path", ""),
                 "type": n.get("type", ""), "score": n.get("score", 0)}
                for n in notes
            ]
    except Exception:
        pass

    return {
        "chain_results": chain_results,
        "cloud_results": cloud_results,
    }


def _run_extract(session_text: str, session_id: str = None,
                 tier: str = "capable") -> dict:
    """三层文本提取。"""
    mod = _import_session_extract()
    if not mod:
        return {"error": "无法加载 session_extract 模块"}

    from datetime import datetime
    sid = session_id or datetime.now().strftime("session_%Y%m%d_%H%M%S")
    try:
        results = mod.run_session_extraction(
            VAULT_DIR, session_text, session_id=sid, tier=tier,
        )
        return {
            "session_id": sid,
            "projects": [
                {
                    "name": r["project"],
                    "tail_id": r["tail_id"],
                    "session_file": str(r["session_file"]),
                    "tail_file": str(r["tail_file"]),
                    "cloud_file": str(r["cloud_file"]) if r.get("cloud_file") else None,
                }
                for r in results
            ],
        }
    except Exception as e:
        return {"error": str(e), "session_id": sid}


def _run_session_finish(session_id: str = None, tier: str = "capable") -> dict:
    """完结当前会话 + 提取。"""
    mod = _import_session_extract()
    if not mod:
        return {"error": "无法加载 session_extract 模块"}

    # 检测当前会话日志
    session_log_dir = VAULT_DIR / "project" / "_sessions"
    pending_dir = VAULT_DIR / "project" / "_pending"
    pending_dir.mkdir(parents=True, exist_ok=True)

    if session_id:
        log_file = session_log_dir / f"{session_id}.log"
    else:
        # 自动检测
        lock_file = session_log_dir / ".session_lock"
        if lock_file.exists():
            sid = lock_file.read_text(encoding="utf-8").strip()
            log_file = session_log_dir / f"{sid}.log"
            session_id = sid
        else:
            return {"error": "没有活跃的会话", "session_id": None}

    if not log_file.exists():
        return {"error": f"会话日志不存在: {log_file}", "session_id": session_id}

    # 移到 pending 并处理
    import shutil
    pending_file = pending_dir / log_file.name
    shutil.copy2(log_file, pending_file)

    try:
        results = mod.process_pending_sessions(VAULT_DIR, tier=tier, delete_after=False)
        return {
            "session_id": session_id,
            "projects_count": len(results),
            "extracted": [
                {
                    "name": r["project"],
                    "tail_id": r["tail_id"],
                    "session_file": str(r["session_file"]),
                    "tail_file": str(r["tail_file"]),
                }
                for r in results
            ],
        }
    except Exception as e:
        return {"error": str(e), "session_id": session_id}


def _run_scaffold(name: str = "", description: str = "",
                   tier: str = "capable", auto_create: bool = False) -> dict:
    """项目脚手架。"""
    mod = _import_project_scaffold()
    if not mod:
        return {"error": "无法加载 project_scaffold 模块"}

    try:
        result = mod.run_scaffold_session(
            VAULT_DIR, name, description, tier, auto_create=auto_create,
        )
        return {
            "message": result.get("message", ""),
            "created": result.get("created", False),
            "summary": result.get("summary", {}),
        }
    except Exception as e:
        return {"error": str(e)}


def _run_preferences(action: str = "read", preferences: dict = None) -> dict:
    """读取/更新用户偏好。"""
    prefs_file = VAULT_DIR / ".cortexia" / "user_preferences.yml"

    if action == "read":
        if prefs_file.exists():
            try:
                content = prefs_file.read_text(encoding="utf-8")
                return {"preferences": content, "file": str(prefs_file)}
            except Exception as e:
                return {"error": str(e)}
        return {"error": "偏好文件不存在"}

    if action == "update":
        if preferences:
            try:
                import yaml
                prefs_file.parent.mkdir(parents=True, exist_ok=True)
                with open(prefs_file, "w", encoding="utf-8") as f:
                    yaml.dump(preferences, f, allow_unicode=True,
                              default_flow_style=False, sort_keys=False)
                return {"status": "updated", "file": str(prefs_file)}
            except Exception as e:
                return {"error": str(e)}
        return {"error": "未提供 preferences 数据"}

    return {"error": f"未知 action: {action}"}


# ===========================================================================
# MCP 工具注册
# ===========================================================================

@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="cortexia_chain_stats",
            description="链图统计：查看链图节点数、引力边数、脉线数、Top 链首关键词",
            inputSchema={
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        types.Tool(
            name="cortexia_chain_recall",
            description="关键词召回链尾：根据专业术语关键词检索相关的历史链尾节点",
            inputSchema={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "关键词列表（链首），如 ['transformer', 'nlp']",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "最多返回条数（默认 5）",
                        "default": 5,
                    },
                    "min_confidence": {
                        "type": "number",
                        "description": "最低置信度 0.0-1.0（默认 0.6）",
                        "default": 0.6,
                    },
                    "dimension": {
                        "type": "string",
                        "description": "只在该维度内召回：values/social/profile/knowledge/timeline/emotion/decision/body/project（留空不限）",
                    },
                    "include_explicit_only": {
                        "type": "boolean",
                        "description": "是否包含 explicit_only 链首（情绪等敏感维度，默认 false）",
                        "default": False,
                    },
                },
                "required": ["keywords"],
            },
        ),
        types.Tool(
            name="cortexia_chain_add",
            description="添加链尾：将当前会话/讨论记入链图，更新引力和相关度",
            inputSchema={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "专业术语关键词列表（5 个左右）",
                    },
                    "title": {
                        "type": "string",
                        "description": "项目/讨论标题",
                    },
                    "summary": {
                        "type": "string",
                        "description": "简短摘要（200 字以内）",
                    },
                    "content": {
                        "type": "string",
                        "description": "完整笔记内容（可选）",
                    },
                    "dimension": {
                        "type": "string",
                        "description": "链首维度：values/social/profile/knowledge/timeline/emotion/decision/body/project（默认 knowledge）",
                        "default": "knowledge",
                    },
                },
                "required": ["keywords"],
            },
        ),
        types.Tool(
            name="cortexia_query",
            description="组合查询：同时执行链图召回和知识笔记检索，返回综合上下文",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "查询文本（自然语言）",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "最多返回条数（默认 5）",
                        "default": 5,
                    },
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="cortexia_extract",
            description="三层提取：对给定文本执行 L3（清洁记录）→ L2（尾链摘要）→ L1（云团节点）提取",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_text": {
                        "type": "string",
                        "description": "完整会话文本",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "可选会话 ID（自动生成）",
                    },
                    "tier": {
                        "type": "string",
                        "description": "LLM 层级 (fast/capable，默认 capable)",
                        "default": "capable",
                    },
                },
                "required": ["session_text"],
            },
        ),
        types.Tool(
            name="cortexia_session_finish",
            description="完结当前会话：将当前 Claude Code 会话标记为完成，运行三层提取，更新链图",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "可选会话 ID（自动检测当前会话）",
                    },
                    "tier": {
                        "type": "string",
                        "description": "LLM 层级 (fast/capable，默认 capable)",
                        "default": "capable",
                    },
                },
                "required": [],
            },
        ),
        types.Tool(
            name="cortexia_scaffold",
            description="项目脚手架：讨论项目并生成可运行的项目骨架代码",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "项目名称",
                    },
                    "description": {
                        "type": "string",
                        "description": "项目描述",
                    },
                    "tier": {
                        "type": "string",
                        "description": "LLM 层级 (fast/capable)",
                        "default": "capable",
                    },
                    "auto_create": {
                        "type": "boolean",
                        "description": "是否直接生成骨架（不询问）",
                        "default": False,
                    },
                },
                "required": ["name", "description"],
            },
        ),
        types.Tool(
            name="cortexia_preferences",
            description="读取或更新用户偏好设置",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["read", "update"],
                        "description": "操作类型：read 读取 / update 更新",
                    },
                    "preferences": {
                        "type": "object",
                        "description": "更新时的偏好数据（仅 action=update 时需要）",
                    },
                },
                "required": ["action"],
            },
        ),
    ]


@server.call_tool()
async def handle_call_tool(name: str, arguments: dict
                           ) -> list[types.TextContent]:
    try:
        result = await _dispatch_tool(name, arguments)
        return [types.TextContent(
            type="text",
            text=json.dumps(result, ensure_ascii=False, indent=2),
        )]
    except Exception as e:
        return [types.TextContent(
            type="text",
            text=json.dumps({"error": str(e)}, ensure_ascii=False, indent=2),
        )]


async def _dispatch_tool(name: str, arguments: dict) -> Any:
    """分发工具调用到对应的实现函数。"""
    if name == "cortexia_chain_stats":
        return _run_chain_stats()

    elif name == "cortexia_chain_recall":
        keywords = arguments.get("keywords", [])
        top_k = arguments.get("top_k", 5)
        min_confidence = arguments.get("min_confidence", 0.6)
        dimension = arguments.get("dimension", "")
        include_explicit_only = bool(arguments.get("include_explicit_only", False))
        return _run_chain_recall(keywords, top_k, min_confidence,
                                 dimension, include_explicit_only)

    elif name == "cortexia_chain_add":
        keywords = arguments.get("keywords", [])
        title = arguments.get("title", "")
        summary = arguments.get("summary", "")
        content = arguments.get("content", "")
        dimension = arguments.get("dimension", "knowledge")
        return _run_chain_add(keywords, title, summary, content, dimension)

    elif name == "cortexia_query":
        query = arguments.get("query", "")
        top_k = arguments.get("top_k", 5)
        return _run_query(query, top_k)

    elif name == "cortexia_extract":
        session_text = arguments.get("session_text", "")
        session_id = arguments.get("session_id")
        tier = arguments.get("tier", "capable")
        return _run_extract(session_text, session_id, tier)

    elif name == "cortexia_session_finish":
        session_id = arguments.get("session_id")
        tier = arguments.get("tier", "capable")
        return _run_session_finish(session_id, tier)

    elif name == "cortexia_scaffold":
        name_ = arguments.get("name", "")
        description = arguments.get("description", "")
        tier = arguments.get("tier", "capable")
        auto_create = arguments.get("auto_create", False)
        return _run_scaffold(name_, description, tier, auto_create)

    elif name == "cortexia_preferences":
        action = arguments.get("action", "read")
        preferences = arguments.get("preferences")
        return _run_preferences(action, preferences)

    else:
        return {"error": f"未知工具: {name}"}


# ===========================================================================
# 主入口
# ===========================================================================

async def main():
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="cortexia",
                server_version="1.0.0",
            ),
        )

if __name__ == "__main__":
    asyncio.run(main())
