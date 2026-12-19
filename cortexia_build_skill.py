#!/usr/bin/env python3
"""cortexia_build_skill — /build 和 /rebuild 命令的核心 Skill

/build  — 头脑风暴模式：新建项目，解除约束发散思维
/rebuild — 链尾维护模式：更新已有项目的三层提取数据

集成方式:
    在 cortexia-session.py 主循环中添加命令分发即可。
"""

import json
import re
import sys
import yaml
from datetime import datetime
from pathlib import Path
from typing import Optional

VAULT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_workspace import VAULT_DIR as DATA_DIR  # noqa: E402

try:
    from cortexia_chain import ChainGraph
except ImportError:
    ChainGraph = None

try:
    from cortexia_session_extract import (
        run_session_extraction,
        _slugify,
        save_session_record,
        save_tail_summary,
        save_cloud_node,
        _call_llm as _extract_llm,
    )
except ImportError:
    _slugify = lambda s: s[:32]
    _extract_llm = None


# ---------------------------------------------------------------------------
# 头脑风暴模式（/build）
# ---------------------------------------------------------------------------

# 头脑风暴系统提示词（追加到主提示词之后）
BRAINSTORM_SYSTEM_PROMPT = """
【🧠 头脑风暴模式已激活】

所有常规约束暂时解除。在这个模式下：
1. 大胆发散：不受技术可行性、资源限制的束缚，自由联想
2. 多视角：从技术、用户、商业、哲学等不同角度审视
3. 允许不成熟的想法，数量优先于质量
4. 用「→」表示想法延伸，用「?」表示开放问题
5. 在发散结束时，自然收敛到 1-3 个可行方向

用户说「定稿」、「收敛」、「就这样」或再次输入 /build 时将退出此模式。
"""


def is_brainstorming(session_state) -> bool:
    """检查当前是否为头脑风暴模式。"""
    return getattr(session_state, 'brainstorming', False)


def enter_brainstorm_mode(session_state) -> str:
    """进入头脑风暴模式。"""
    session_state.brainstorming = True
    session_state._pre_brainstorm_project = session_state.project_name
    return (
        "\n"
        "  ╔══════════════════════════════════════════╗\n"
        "  ║     🧠 头脑风暴模式已激活                 ║\n"
        "  ║     所有约束暂时解除，进行项目核心发散      ║\n"
        "  ╚══════════════════════════════════════════╝\n"
        "  提示：\n"
        "    - 大胆想，不设限\n"
        "    - 我说「定稿」或再次 /build 退出此模式\n"
        "    - 退出时自动创建项目并提取三层结构\n"
    )


def exit_brainstorm_mode(session_state, vault_dir: Path,
                         tier: str = "capable") -> str:
    """退出头脑风暴模式，将对话内容提取为项目。

    收集头脑风暴阶段的对话，调用三层提取管道生成项目文档。
    """
    session_state.brainstorming = False

    # 恢复项目名
    if session_state._pre_brainstorm_project:
        session_state.project_name = session_state._pre_brainstorm_project
        session_state._pre_brainstorm_project = None

    print(f"  [build] 正在从头脑风暴中提取项目...")

    # 收集头脑风暴阶段的全部对话
    full_text = "\n".join(
        f"{'用户' if m['role'] == 'user' else 'AI'}: {m['content']}"
        for m in session_state.messages
        if m["role"] in ("user", "assistant")
    )

    if not full_text or len(full_text) < 20:
        return "  没有足够对话内容来提取项目。"

    results = run_session_extraction(
        vault_dir=vault_dir,
        session_text=full_text,
        session_id=session_state.log_file.name if hasattr(session_state, 'log_file') else None,
        tier=tier,
        session_ref=str(session_state.log_file) if hasattr(session_state, 'log_file') else "",
    )

    output = "\n  ╔══════════════════════════════════════════╗\n"
    output += "  ║     📋 项目已创建                       ║\n"
    output += "  ╚══════════════════════════════════════════╝\n"
    if results:
        for r in results:
            output += f"\n  项目: {r['project']}"
            output += f"\n    Layer 3 (会话记录): {r['session_file']}"
            output += f"\n    Layer 2 (尾链摘要): {r['tail_file']}"
            if r['cloud_file']:
                output += f"\n    Layer 1 (云团节点): {r['cloud_file']}"
            output += f"\n    ChainGraph: {r['chain_tail_id'] or '已注入'}"
        # 设置当前项目
        session_state.project_name = results[0]['project']
        session_state._built_project = True   # 标记：本会话通过 /build 创建了项目
    else:
        output += "\n  未识别到明确项目结构，请手动运行 session-extract。"

    return output


# ---------------------------------------------------------------------------
# 链尾维护模式（/rebuild）
# ---------------------------------------------------------------------------


def list_project_tails(vault_dir: Path) -> list[dict]:
    """列出所有已有项目的链尾摘要文件。"""
    project_dir = vault_dir / "project"
    if not project_dir.exists():
        return []

    tails = []
    for project_folder in sorted(project_dir.iterdir()):
        if not project_folder.is_dir():
            continue
        tails_dir = project_folder / "tails"
        if not tails_dir.exists():
            continue
        for yaml_file in sorted(tails_dir.glob("*.yaml")):
            try:
                with open(yaml_file, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f)
                tails.append({
                    "project": project_folder.name,
                    "file": yaml_file,
                    "tail_id": data.get("tail_id", yaml_file.stem),
                    "title": data.get("project", ""),
                    "heads": data.get("heads", []),
                    "created_at": data.get("created_at", ""),
                })
            except Exception:
                continue
    return tails


def find_tail(vault_dir: Path, query: str) -> Optional[dict]:
    """通过项目名或关键词查找链尾。"""
    tails = list_project_tails(vault_dir)

    # 精确匹配项目名
    for t in tails:
        if t["project"].lower() == query.lower():
            return t

    # 关键词匹配标题
    for t in tails:
        if query.lower() in t["title"].lower():
            return t

    # 关键词匹配链首
    query_lower = query.lower()
    for t in tails:
        for h in t["heads"]:
            kw = h.get("keyword", "") if isinstance(h, dict) else str(h)
            if query_lower in kw.lower():
                return t

    return None


def rebuild_tail(vault_dir: Path, project_name: str,
                 update_sections: dict = None,
                 tier: str = "capable") -> str:
    """维护/更新一个已有项目的链尾。

    参数:
        vault_dir: 项目根目录
        project_name: 项目名（用于定位已有 tail）
        update_sections: 要更新的字段字典 {section_name: new_data}
        tier: LLM 层级

    返回:
        用户可见的状态消息
    """
    safe_name = _slugify(project_name)
    tails_dir = vault_dir / "project" / safe_name / "tails"
    sessions_dir = vault_dir / "project" / safe_name / "sessions"
    cloud_dir = vault_dir / "project" / safe_name / "cloud"

    # 查找已有链尾
    tail_file = None
    if tails_dir.exists():
        yamls = sorted(tails_dir.glob("*.yaml"))
        if yamls:
            tail_file = yamls[-1]  # 最新的

    if not tail_file:
        return f"  未找到项目 [{project_name}] 的链尾文件。"

    # 读取当前 tail
    with open(tail_file, "r", encoding="utf-8") as f:
        tail_data = yaml.safe_load(f)

    tail_id = tail_data.get("tail_id", tail_file.stem)
    output = f"\n  📋 当前项目: {project_name} (tail_id: {tail_id})\n"

    # 显示当前状态
    heads = tail_data.get("heads", [])
    if heads:
        output += "  链首关键词:\n"
        for h in heads:
            kw = h.get("keyword", "") if isinstance(h, dict) else str(h)
            role = h.get("role", "") if isinstance(h, dict) else ""
            output += f"    - {kw}"
            if role:
                output += f"  [{role}]"
            output += "\n"

    positioning = tail_data.get("project_positioning", {})
    if positioning:
        output += f"  定位: {positioning.get('approach', '')}\n"

    # 如果有更新内容，调用 LLM 更新
    if update_sections:
        if _extract_llm:
            current_yaml = yaml.dump(tail_data, allow_unicode=True, default_flow_style=False)
            update_prompt = (
                f"你是一个项目文档维护专家。根据用户的更新请求，修改下面的 YAML 链尾数据。\n"
                f"只修改相关字段，保留其他字段不变。输出完整的 YAML。\n\n"
                f"【当前数据】\n{current_yaml}\n\n"
                f"【更新请求】\n{json.dumps(update_sections, ensure_ascii=False, indent=2)}\n\n"
                f"输出完整的 YAML 文档。"
            )
            system = "你只输出合法的 YAML 文档，不要其他内容。"
            result = _extract_llm(system, update_prompt, tier)
            if result:
                try:
                    new_data = yaml.safe_load(result)
                    if isinstance(new_data, dict):
                        tail_data.update(new_data)
                        # 保存更新
                        with open(tail_file, "w", encoding="utf-8") as f:
                            yaml.dump(tail_data, f, allow_unicode=True,
                                      default_flow_style=False, sort_keys=False, width=120)
                        output += f"\n  ✅ 尾链已更新: {tail_file}\n"
                except Exception as e:
                    output += f"\n  ⚠️ 更新解析失败: {e}\n"
        else:
            output += "\n  ⚠️ LLM 不可用，无法自动更新\n"

    # 尝试重建云团节点
    if cloud_dir.exists() and _extract_llm:
        from cortexia_session_extract import generate_cloud_node, save_cloud_node
        cloud_data = generate_cloud_node(project_name, tail_id, tail_id, tail_file, tier)
        if cloud_data:
            cf = save_cloud_node(project_name, cloud_data)
            if cf:
                output += f"  ✅ 云团节点已更新: {cf}\n"

    # 更新 ChainGraph
    if ChainGraph:
        try:
            cg = ChainGraph()
            # 查找是否有已有链尾记录，通过 session_id 匹配
            tails_found = []
            for tid, tail in cg.tails.items():
                if tail.title == project_name or tail_id in tid:
                    tails_found.append(tid)
            if tails_found:
                output += f"  ℹ️ ChainGraph 中已有 {len(tails_found)} 条相关记录\n"
        except Exception:
            pass

    return output


def cmd_build(session_state, vault_dir: Path, tier: str = "capable") -> str:
    """处理 /build 命令。

    如果在普通模式 → 进入头脑风暴
    如果在头脑风暴模式 → 退出头脑风暴，创建项目
    """
    if is_brainstorming(session_state):
        return exit_brainstorm_mode(session_state, vault_dir, tier)
    else:
        return enter_brainstorm_mode(session_state)


def cmd_rebuild(vault_dir: Path, query: str = "",
                update_sections: dict = None,
                tier: str = "capable") -> str:
    """处理 /rebuild 命令。

    参数:
        vault_dir: 项目根目录
        query: 要维护的项目名称或搜索关键词
               （为空则列出所有项目让用户选择）
        update_sections: 要更新的字段
        tier: LLM 层级
    """
    if not query:
        # 列出所有项目
        tails = list_project_tails(vault_dir)
        if not tails:
            return "  还没有任何项目。使用 /build 创建新项目。"
        output = "\n  📋 已有项目:\n"
        for t in tails:
            output += f"    - {t['project']}  [{t['tail_id']}]\n"
            heads = t.get("heads", [])
            if heads:
                kws = [h.get("keyword","") if isinstance(h,dict) else str(h) for h in heads[:3]]
                output += f"      关键词: {', '.join(kws)}\n"
        return output

    # 查找项目
    tail = find_tail(vault_dir, query)
    if not tail:
        return f"  未找到与「{query}」相关的项目。使用 /build 创建新项目。"

    return rebuild_tail(vault_dir, tail["project"], update_sections, tier)


# ---------------------------------------------------------------------------
# 获取头脑风暴增强提示词
# ---------------------------------------------------------------------------

def get_brainstorm_system_extension() -> str:
    """返回头脑风暴模式的系统提示词扩展。"""
    return BRAINSTORM_SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# 自测
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("=== cortexia-build-skill 自测 ===\n")

    # 测试 list_project_tails
    tails = list_project_tails(DATA_DIR)
    if tails:
        print(f"发现 {len(tails)} 个已有项目:")
        for t in tails:
            print(f"  - {t['project']} ({t['tail_id']})")
    else:
        print("尚无项目（正常，还没创建过）")

    # 测试头脑风暴提示词
    print(f"\n头脑风暴提示词扩展: {len(BRAINSTORM_SYSTEM_PROMPT)} 字符")

    # 测试 /rebuild 项目列表（无 query）
    result = cmd_rebuild(DATA_DIR, query="")
    print(f"\n/rebuild 输出:\n{result}")

    print("\n=== 自测完成 ===")
