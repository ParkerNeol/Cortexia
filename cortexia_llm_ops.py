#!/usr/bin/env python3
"""cortexia_llm_ops — LLM 操作登记与按操作选模型

所有本该靠语义判断、却被写死成关键词/正则/打分公式的动作，统一在这里登记成
一个"操作"（op key）。每个操作可以在 .cortexia/config.json 的 llm_operations
里单独指定用哪个后端、哪个模型：

    "llm_operations_enabled": true,
    "llm_operations": {
        "router.route":    {"backend": "至园科技", "model": ""},
        "style.check":     {"backend": "", "model": ""},
        # 用刻意很慢的模型时，把 hedge/deadline 调大，让它先跑完再考虑备用
        "note.rerank":     {"backend": "", "model": "",
                            "hedge_seconds": 20, "deadline_seconds": 90},
        ...
    }

约定：
  - backend 为空 → 按默认模型调度（llm_backends 里按优先级选模型）
  - model 为空   → 用该后端自己的默认模型
  - 任何一步失败 / 未开启 → 调用方拿到空字符串，退回原来的确定性实现。
    这是"稳定性不倒退"的保证：LLM 只是更好的路径，不是唯一路径。

开关：
  - 环境变量 CORTEXIA_LLM_OPS=off / 0 / false → 全部关闭（测试、离线用）
  - 配置里 "llm_operations_enabled": false → 全部关闭

调用示例：
    from cortexia_llm_ops import call_operation_json
    data = call_operation_json("router.route", SYSTEM, user_text)
    if data: ...   # 否则走原关键词逻辑
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# 慢模型不该被直接废掉：先等主力 hedge 秒，没回来才并行启动备用后端，
# 谁先给出有效结果用谁；只有到了 deadline 还没结果才退回调用方的规则实现。
# 用刻意很慢的模型时，把该操作的 hedge_seconds 调大（或设成接近 deadline），
# 就能让它先跑完，而不是被备用后端抢先。
DEFAULT_HEDGE_SECONDS = 8.0
DEFAULT_DEADLINE_SECONDS = 45.0

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
CONFIG_PATH = VAULT_DIR / ".cortexia" / "config.json"

# ---------------------------------------------------------------------------
# 操作登记表
# ---------------------------------------------------------------------------
# recommend: basic（基础模型即可）/ balanced（中档更稳）/ strong（建议用好模型）
# modality: 操作对模型模态的要求，空=任意对话模型；vision=需要图像理解；
#           embedding=向量模型；chat=需要对话/推理能力
# 调用方永远只传 key，具体用哪个模型由配置决定。

OPERATIONS: list[dict[str, Any]] = [
    # ---- 主流程 ----
    {
        "key": "tools.loop",
        "label": "工具循环",
        "group": "主流程",
        "description": "模型自主调用工具的多轮循环用哪个后端/模型。只影响带工具的对话；主回答由「主回答」操作控制。"
                       "必须支持 function calling，留空则按默认模型调度。",
        "recommend": "strong",
        "recommend_text": "工具循环要稳定地选工具、读结果、失败后换做法，建议用函数调用能力强的模型。",
        "modality": "chat",
        "latency_sensitive": True,
        "hedge_seconds": 8,
        "deadline_seconds": 60,
    },
    # ---- 对话主流程 ----
    {
        "key": "chat.answer",
        "label": "主回答",
        "group": "对话主流程",
        "description": "不带工具调用时的主回答模型；带工具时由「工具循环」接管。留空按默认模型调度。",
        "recommend": "strong",
        "recommend_text": "主回答要稳定、准确，建议用能力强、指令遵循稳定的模型。",
        "modality": "chat",
        "latency_sensitive": True,
        "hedge_seconds": 8,
        "deadline_seconds": 60,
    },
    {
        "key": "chat.compact",
        "label": "上下文压缩",
        "group": "对话主流程",
        "description": "工具循环上下文过长时，把中间对话压成检查点摘要。",
        "recommend": "basic",
        "recommend_text": "固定模板摘要，基础模型足够；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 40,
    },
    {
        "key": "task.report",
        "label": "任务阶段汇报",
        "group": "主流程",
        "description": "长程任务完成一个小阶段时，把成果和下一步生成一句口语化汇报。建议用 basic/fast，失败退回模板。",
        "recommend": "basic",
        "recommend_text": "一句话播报，基础模型足够；即时性比质量重要，可慢可快。",
        "modality": "chat",
        "latency_sensitive": True,
        "hedge_seconds": 5,
        "deadline_seconds": 20,
    },
    {
        "key": "session.extract",
        "label": "三层提取",
        "group": "会话整理",
        "description": "会话结束后提取 L3 清洁会话、L2 尾链摘要和 L1 云团节点。",
        "recommend": "balanced",
        "recommend_text": "提取质量决定长期记忆，建议中档以上模型；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 90,
    },
    {
        "key": "note.ingest",
        "label": "笔记摄取",
        "group": "会话整理",
        "description": "把待处理文件提取成结构化知识笔记并写入知识目录。",
        "recommend": "balanced",
        "recommend_text": "长文档结构化提取，建议中档以上模型；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 90,
    },
    # ---- 主动式 ----
    {
        "key": "brief.summary",
        "label": "晨报摘要",
        "group": "主动式",
        "description": "生成晨报里的“昨天干了啥”和今日日程摘要。",
        "recommend": "basic",
        "recommend_text": "固定 JSON 摘要，基础模型足够；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 40,
    },
    {
        "key": "schedule.extract",
        "label": "日程抽取",
        "group": "主动式",
        "description": "聊天后置抽取用户提到的日程、改期、取消和稍后/静音。",
        "recommend": "basic",
        "recommend_text": "结构化事件抽取，基础模型足够；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 40,
    },
    {
        "key": "watch.filter",
        "label": "信息源筛选",
        "group": "主动式",
        "description": "扫描 RSS/网页信息源后，按兴趣筛选并生成摘要。",
        "recommend": "basic",
        "recommend_text": "短条目筛选和摘要，基础模型足够；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 40,
    },
    {
        "key": "worker.capture",
        "label": "对话未决问题抽取",
        "group": "主动式",
        "description": "对话结束后从这一轮里找出值得空闲时段自主调研的问题，生成后台任务。",
        "recommend": "basic",
        "recommend_text": "只做短对话判断和 JSON 抽取，基础模型足够；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 30,
    },
    {
        "key": "experience.review",
        "label": "经验归纳",
        "group": "主动式",
        "description": "每日把工具失败记录归纳成可执行规则。",
        "recommend": "basic",
        "recommend_text": "固定规则格式归纳，基础模型足够；后台跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 60,
    },
    # ---- 记忆维护 ----
    {
        "key": "dream.consolidate",
        "label": "记忆整合",
        "group": "记忆维护",
        "description": "夜间合并重复事实、找出矛盾，输出变更计划和报告。",
        "recommend": "balanced",
        "recommend_text": "要判断两条事实是否同一件事，建议中档以上；夜间跑，可慢。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 90,
    },
    {
        "key": "insights.facets",
        "label": "会话切面",
        "group": "记忆维护",
        "description": "把一段会话压成目标类型、结果、摩擦点和沟通风格，用于使用洞察。",
        "recommend": "basic",
        "recommend_text": "固定字段的结构化判断，基础模型足够；按需批量跑。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 40,
    },
    {
        "key": "insights.narrative",
        "label": "使用洞察分析",
        "group": "记忆维护",
        "description": "根据会话切面统计写一段使用模式分析。",
        "recommend": "balanced",
        "recommend_text": "要写出真实模式而不是复述数字，建议中档以上。",
        "modality": "chat",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 60,
    },
    # ---- 会话入口 ----
    {
        "key": "router.route",
        "label": "消息路由",
        "group": "会话入口",
        "description": "判断一条消息该走寒暄/画像/回忆/知识/默认哪条路，决定记忆策略和工具集。",
        "recommend": "basic",
        "recommend_text": "短文本枚举分类，基础模型足够。",
        "hedge_seconds": 5,
    },
    {
        "key": "intent.parse",
        "label": "意图解析",
        "group": "会话入口",
        "description": "解析用户是在问问题、要执行操作、要修改还是闲聊，以及运用模式。",
        "recommend": "basic",
        "recommend_text": "结构化枚举输出，基础模型足够。",
        "hedge_seconds": 5,
    },
    {
        "key": "intent.hardware_flow",
        "label": "硬件流程判定",
        "group": "会话入口",
        "description": "判断当前请求是不是硬件设计长流程（建工程/选型/原理图/PCB/导出）或它的续接，决定给硬件额度与长流程提醒。",
        "recommend": "basic",
        "recommend_text": "单布尔判断，基础模型足够；拿不准按 false。",
        "hedge_seconds": 5,
        "deadline_seconds": 20,
    },
    {
        "key": "problem.classify",
        "label": "问题类型分类",
        "group": "会话入口",
        "description": "把查询分成事实/操作/诊断/决策/创造五类，决定要不要调用设备操作。",
        "recommend": "basic",
        "recommend_text": "五分类判断，基础模型足够；拿不准时宁可保守。",
    },
    # ---- 召回检索 ----
    {
        "key": "note.tokens",
        "label": "查询分词",
        "group": "召回检索",
        "description": "把整句查询抽成语义关键词，替代中文二元组+停用词切词。",
        "recommend": "basic",
        "recommend_text": "抽关键词任务简单，基础模型足够。",
    },
    {
        "key": "note.rerank",
        "label": "笔记重排",
        "group": "召回检索",
        "description": "对关键词粗排出来的候选笔记，按与查询的真实相关度重新排序。",
        "recommend": "balanced",
        "recommend_text": "需要理解语义相关性，建议用中档以上模型。",
    },
    {
        "key": "chain.concepts",
        "label": "链图概念抽取",
        "group": "召回检索",
        "description": "从口语化查询里抽出能对上链首的专业概念（想前女友 → 情绪/关系）。",
        "recommend": "basic",
        "recommend_text": "概念映射，基础模型足够。",
    },
    {
        "key": "chain.rerank",
        "label": "链尾重排",
        "group": "召回检索",
        "description": "对召回候选链尾按与查询的相关度重新排序。",
        "recommend": "balanced",
        "recommend_text": "相关度判断较微妙，建议用中档以上模型。",
    },
    {
        "key": "memory.semantic_recall",
        "label": "语义召回",
        "group": "召回检索",
        "description": "把链尾标题和摘要喂给模型，按语义挑出与新话题相关的记忆。",
        "recommend": "balanced",
        "recommend_text": "可选增强，失败不影响回答；慢模型可用 hedge 并行备用后端。",
        "hedge_seconds": 3,
        "deadline_seconds": 20,
    },
    {
        "key": "memory.hub_classify",
        "label": "记忆分面",
        "group": "召回检索",
        "description": "把一批记忆归档到生活面（身体/形象/情感/学业/技术/生活），无关键词表。",
        "recommend": "balanced",
        "recommend_text": "需要语义归类，用中档以上模型；写入时后台跑，可慢。",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 60,
    },
    {
        "key": "memory.hub_query",
        "label": "查询分面",
        "group": "召回检索",
        "description": "判断一条查询属于哪个已有生活面，用于同簇记忆提示。",
        "recommend": "basic",
        "recommend_text": "短文本多分类，基础模型足够；只从已有面里选。",
        "hedge_seconds": 3,
        "deadline_seconds": 15,
    },
    {
        "key": "memory.hub_normalize",
        "label": "分面合并",
        "group": "召回检索",
        "description": "合并同义的生活面名称，避免 cluster 越建越碎。",
        "recommend": "balanced",
        "recommend_text": "后台维护，可用慢模型。",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 60,
    },
    {
        "key": "memory.query_gate",
        "label": "记忆闸门",
        "group": "召回检索",
        "description": "判断消息是否进入情绪话题、是否在指出助手忘记；替代两套关键词表。",
        "recommend": "basic",
        "recommend_text": "两个布尔判断，基础模型足够；拿不准按 false。",
        "hedge_seconds": 3,
        "deadline_seconds": 12,
    },
    # ---- 写作 ----
    {
        "key": "style.level",
        "label": "回答档位判定",
        "group": "写作",
        "description": "判定这条回答该用 L1 一句话 / L2 要点 / L3 长文哪一档。",
        "recommend": "basic",
        "recommend_text": "三档判断，基础模型足够。",
        "hedge_seconds": 3,
    },
    {
        "key": "style.check",
        "label": "回答合规检查",
        "group": "写作",
        "description": "检查回答是否复述提问、垫场、强行总结、夹带没被问的建议。",
        "recommend": "balanced",
        "recommend_text": "语义判断，错判会误改回答，建议用中档以上模型。",
        "hedge_seconds": 5,
    },
    {
        "key": "style.rewrite",
        "label": "回答重写",
        "group": "写作",
        "description": "合规检查命中后，按问题清单把回答重写一次。",
        "recommend": "basic",
        "recommend_text": "按清单改写，基础模型足够。",
        "hedge_seconds": 3,
        "deadline_seconds": 20,
    },
    # ---- 会话整理 ----
    {
        "key": "session.format",
        "label": "会话格式规范化",
        "group": "会话整理",
        "description": "识别第三方会话记录里谁是用户/助手，统一成标准日志格式。",
        "recommend": "balanced",
        "recommend_text": "解析错会污染知识库，建议用中档以上模型。",
        "latency_sensitive": False,
    },
    {
        "key": "note.domain",
        "label": "笔记学科归类",
        "group": "会话整理",
        "description": "把一篇笔记归到计算机/物理/光学/数学/电子等学科领域。",
        "recommend": "basic",
        "recommend_text": "学科分类任务简单，基础模型足够。",
        "latency_sensitive": False,
    },
    {
        "key": "chain.dimension",
        "label": "链首维度标注",
        "group": "会话整理",
        "description": "给链首标注 emotion/decision/body/social/values 等维度。",
        "recommend": "balanced",
        "recommend_text": "维度会进入长期画像，建议用中档以上模型。",
        "latency_sensitive": False,
    },
    # ---- 维护 ----
    {
        "key": "health.linkfix",
        "label": "断链修复",
        "group": "维护",
        "description": "把笔记里的断链 [[x]] 匹配到内容最相近的实际文件。",
        "recommend": "basic",
        "recommend_text": "从候选里选最相近的，基础模型足够。",
        "latency_sensitive": False,
    },
    # ---- 推送 ----
    {
        "key": "push.interest",
        "label": "推送兴趣画像",
        "group": "推送",
        "description": "从偏好、记忆和链图热门里归纳用户想关注的推送方向。",
        "recommend": "basic",
        "recommend_text": "归纳兴趣方向，基础模型足够。",
        "latency_sensitive": False,
    },
    {
        "key": "trigger.extract",
        "label": "条件触发器抽取",
        "group": "推送",
        "description": "判断用户是否要求「条件成立时提醒我」，并生成 check(ctx) 脚本。",
        "recommend": "balanced",
        "recommend_text": "要写可执行脚本，用中档以上模型；后台抽取，可慢。",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 45,
    },
    # ---- 记忆维护 ----
    {
        "key": "session.memory",
        "label": "会话内记忆",
        "group": "记忆维护",
        "description": "会话途中把最近几轮压成结构化笔记，供长会话续接和崩溃恢复。",
        "recommend": "basic",
        "recommend_text": "固定四节的结构化摘要，基础模型足够；后台跑，慢一点没关系。",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 40,
    },
    {
        "key": "skill.improve",
        "label": "技能改进建议",
        "group": "记忆维护",
        "description": "检查技能正文是否需要按用户最近的流程要求更新，只产出待审建议。",
        "recommend": "balanced",
        "recommend_text": "要分辨一次性回答和通用流程偏好，建议中档以上。",
        "latency_sensitive": False,
        "hedge_seconds": 10,
        "deadline_seconds": 60,
    },
    {
        "key": "away.summary",
        "label": "离开回来摘要",
        "group": "记忆维护",
        "description": "用户离开一段时间回来时，用一两句话接上刚才的任务和下一步。",
        "recommend": "basic",
        "recommend_text": "只写一两句续接，基础模型足够。",
        "latency_sensitive": True,
        "hedge_seconds": 5,
        "deadline_seconds": 30,
    },
    # ---- 多模态 ----
    {
        "key": "vision.recognize",
        "label": "图片识别",
        "group": "多模态",
        "description": "主模型能看图时作为 vision_assist 工具在复杂图片（如地图、表格、图表）上辅助理解；主模型看不到图时作为前置识别。留空则只用主模型直连或本地 OCR。",
        "recommend": "strong",
        "recommend_text": "要看清文字、图表和界面元素，建议用视觉能力强的模型。",
        "modality": "vision",
        "latency_sensitive": True,
        "hedge_seconds": 10,
        "deadline_seconds": 60,
    },
    {
        "key": "vision.ground",
        "label": "界面定位",
        "group": "多模态",
        "description": "UIA 和 OCR 都定位不到时，让视觉模型在截图里找目标元素的坐标。只回答位置，不做规划。",
        "recommend": "balanced",
        "recommend_text": "需要看懂图标和界面布局，建议用有视觉能力的模型。",
        "modality": "vision",
        "latency_sensitive": True,
        "hedge_seconds": 6,
        "deadline_seconds": 20,
    },
    {
        "key": "vision.verify",
        "label": "操作验证",
        "group": "多模态",
        "description": "对比操作前后的截图，判断预期界面状态是否达成。只在 UIA 状态 diff 和 OCR 文本 diff 都判不了时使用。",
        "recommend": "balanced",
        "recommend_text": "前后对比判断，中档视觉模型足够。",
        "modality": "vision",
        "latency_sensitive": True,
        "hedge_seconds": 6,
        "deadline_seconds": 20,
    },
    {
        "key": "macro.supervise",
        "label": "桌面任务督导",
        "group": "多模态",
        "description": "复合桌面任务每 3 步看一次界面，判断方向是否正确、是否完成、下一步做什么。只输出结构化指令，不直接操作。",
        "recommend": "strong",
        "recommend_text": "要同时看懂界面和任务进度，建议用视觉能力强、指令遵循稳定的模型。",
        "modality": "vision",
        "latency_sensitive": True,
        "hedge_seconds": 8,
        "deadline_seconds": 25,
    },
    {
        "key": "external.accept",
        "label": "外部代理验收",
        "group": "主流程",
        "description": "外部 agent 交回结果后，按任务本身判断是否真正完成，并给出 3-5 个检索关键词。",
        "recommend": "balanced",
        "recommend_text": "要对照任务要求判断结果是否完成、有没有偷工减料，建议中档以上模型。",
        "latency_sensitive": False,
        "hedge_seconds": 8,
        "deadline_seconds": 45,
    },
]

_OP_BY_KEY = {op["key"]: op for op in OPERATIONS}

# ---------------------------------------------------------------------------
# 惰性加载 cortexia-ai.py（含连字符，需要 importlib）
# ---------------------------------------------------------------------------

_ai_mod = None
_ai_load_error: Optional[str] = None


def _ai():
    global _ai_mod, _ai_load_error
    if _ai_mod is not None:
        return _ai_mod
    if _ai_load_error is not None:
        return None
    import importlib.util

    path = CODE_DIR / "cortexia-ai.py"
    if not path.exists():
        _ai_load_error = "cortexia-ai.py 不存在"
        return None
    spec = importlib.util.spec_from_file_location("cortexia_ai_module", str(path))
    if not spec or not spec.loader:
        _ai_load_error = "无法创建模块 spec"
        return None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001
        _ai_load_error = str(e)
        return None
    _ai_mod = mod
    return _ai_mod


def get_config() -> dict:
    mod = _ai()
    if mod and hasattr(mod, "get_config"):
        try:
            return mod.get_config() or {}
        except Exception:
            return {}
    return {}


# ---------------------------------------------------------------------------
# 开关与解析
# ---------------------------------------------------------------------------


def _running_tests() -> bool:
    """单元测试环境默认关掉 LLM，避免测试依赖真实网络。"""
    if "pytest" in sys.modules:
        return True
    prog = os.path.basename(sys.argv[0] or "")
    return prog.startswith("test_") or prog.startswith("test-")


def enabled() -> bool:
    """LLM 操作是否可用。任一关闭信号都返回 False。"""
    flag = os.environ.get("CORTEXIA_LLM_OPS", "").strip().lower()
    if flag in ("off", "0", "false", "no", "disable", "disabled"):
        return False
    # 没显式设置时，测试进程默认关闭；显式 on 可覆盖
    if not flag and _running_tests():
        return False
    cfg = get_config()
    if not cfg:
        return False
    if cfg.get("llm_operations_enabled") is False:
        return False
    return bool(cfg.get("llm_backends"))


def _op(key: str) -> Optional[dict]:
    return _OP_BY_KEY.get(key)


# 模型变量：给一组模型起别名，操作里引用变量名而不是写死 backend/model。
# 换模型时只改变量指向，所有引用它的操作一起跟着变。
# 存储在 config.json 的 llm_model_variables：
#     "llm_model_variables": {
#         "强模型":  {"backend": "至园科技", "model": "deepseek-v4-pro"},
#         "快模型":  {"backend": "本地 Lumen", "model": "qwen3:8b"}
#     }
# 操作条目里用 "model_variable" / "fallback_model_variable" 引用，
# resolve() 读取时展开成 backend/model；变量被删或指向失效时按空处理（走默认模型）。
MODEL_VARIABLES_KEY = "llm_model_variables"


def _model_variables(cfg: dict) -> dict[str, dict[str, str]]:
    raw = cfg.get(MODEL_VARIABLES_KEY)
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for name, item in raw.items():
        if not isinstance(item, dict):
            continue
        out[str(name)] = {
            "backend": str(item.get("backend") or "").strip(),
            "model": str(item.get("model") or "").strip(),
        }
    return out


def get_model_variables() -> dict[str, dict[str, str]]:
    """给设置页用：当前所有模型变量。"""
    return _model_variables(_read_config_file())


def set_model_variable(name: str, backend: str = "", model: str = "") -> dict:
    """新增或更新一个模型变量，返回写入后的变量。"""
    name = str(name or "").strip()
    if not name:
        raise ValueError("变量名不能为空")
    cfg = _read_config_file()
    variables = _model_variables(cfg)
    variables[name] = {"backend": str(backend or "").strip(), "model": str(model or "").strip()}
    cfg[MODEL_VARIABLES_KEY] = variables
    _write_config_file(cfg)
    return variables[name]


def delete_model_variable(name: str) -> bool:
    """删除模型变量。引用它的操作 resolve 时按空处理，走默认模型。"""
    name = str(name or "").strip()
    if not name:
        return False
    cfg = _read_config_file()
    variables = _model_variables(cfg)
    if name not in variables:
        return False
    variables.pop(name)
    cfg[MODEL_VARIABLES_KEY] = variables
    _write_config_file(cfg)
    return True


def _selection(key: str, cfg: dict) -> dict:
    """读取某操作的模型选择，缺省返回空（= 用默认模型）。"""
    ops = cfg.get("llm_operations")
    if isinstance(ops, dict):
        raw = ops.get(key)
        if isinstance(raw, dict):
            return raw
    return {}


def resolve(key: str, cfg: Optional[dict] = None) -> dict:
    """返回主模型 / 副模型 / 兜底模型三级的最终取值。

    条目里写了 *_model_variable 时，变量的 backend/model 作为基底，
    条目里显式写的 backend/model 覆盖变量（JSON 手改等场景）。
    """
    cfg = cfg if cfg is not None else get_config()
    sel = _selection(key, cfg)
    variables = _model_variables(cfg)
    var = variables.get(str(sel.get("model_variable") or "").strip(), {})
    fb_var = variables.get(str(sel.get("fallback_model_variable") or "").strip(), {})
    bs_var = variables.get(str(sel.get("backstop_model_variable") or "").strip(), {})
    return {
        "key": key,
        "backend": str(sel.get("backend") or "").strip() or var.get("backend", ""),
        "model": str(sel.get("model") or "").strip() or var.get("model", ""),
        "fallback_backend": str(sel.get("fallback_backend") or "").strip()
        or fb_var.get("backend", ""),
        "fallback_model": str(sel.get("fallback_model") or "").strip()
        or fb_var.get("model", ""),
        "backstop_backend": str(sel.get("backstop_backend") or "").strip()
        or bs_var.get("backend", ""),
        "backstop_model": str(sel.get("backstop_model") or "").strip()
        or bs_var.get("model", ""),
        "model_variable": str(sel.get("model_variable") or "").strip(),
        "fallback_model_variable": str(sel.get("fallback_model_variable") or "").strip(),
        "backstop_model_variable": str(sel.get("backstop_model_variable") or "").strip(),
        "hedge_seconds": sel.get("hedge_seconds"),
        "deadline_seconds": sel.get("deadline_seconds"),
    }


def _find_backend(cfg: dict, name: str) -> Optional[dict]:
    if not name:
        return None
    for b in cfg.get("llm_backends", []):
        if isinstance(b, dict) and b.get("name") == name and b.get("enabled", True):
            return b
    return None


def _model_modality(model: dict) -> str:
    try:
        import cortexia_llm_config as llm_cfg
        return llm_cfg.model_modality(model)
    except Exception:
        return str((model or {}).get("modality") or "text")


def _modality_ok(modality: str, requirement: str) -> bool:
    try:
        import cortexia_llm_config as llm_cfg
        return llm_cfg.modality_supports(modality, requirement)
    except Exception:
        req = str(requirement or "").strip().lower()
        if not req or req == "chat":
            return modality != "embedding"
        if req == "vision":
            return modality in ("multimodal", "image_understand", "image_both")
        return True


def _find_model(backend: dict, model_id: str) -> Optional[dict]:
    if not isinstance(backend, dict) or not model_id:
        return None
    raw = backend.get("models")
    if isinstance(raw, list):
        mod = _ai()
        if mod is not None and hasattr(mod, "_provider_models"):
            for item in mod._provider_models(backend):
                if item.get("id") == model_id:
                    return item
        for item in raw:
            if isinstance(item, dict) and str(item.get("id") or "") == model_id:
                return item
    return None


def _backend_model(backend: dict, requirement: str = "") -> str:
    """选模型：优先 models 数组里第一个符合模态要求的，其次 model_map，最后默认 model。"""
    mod = _ai()
    raw_models = backend.get("models")
    if (isinstance(raw_models, list) and raw_models
            and mod is not None and hasattr(mod, "_provider_models")):
        models = mod._provider_models(backend)
        if requirement:
            models = [item for item in models
                      if _modality_ok(_model_modality(item), requirement)]
        if models:
            return str(models[0].get("id") or "")
        if requirement:
            return ""

    mm = backend.get("model_map")
    if isinstance(mm, dict):
        for k in ("default", "primary", "fast", "capable"):
            v = mm.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return str(backend.get("model") or "")


def _resolve_op_model(backend: dict, model: str,
                      requirement: str) -> str:
    """操作指定的模型；没指定或模态不符合要求时，在合规模型里挑。"""
    if model:
        item = _find_model(backend, model)
        if item is None or _modality_ok(_model_modality(item), requirement):
            return model
    return _backend_model(backend, requirement)


def _default_backend(cfg: dict, requirement: str = "") -> Optional[dict]:
    """没配置操作模型时的默认后端：第一个启用的、有合规模型的供应商。"""
    for b in cfg.get("llm_backends", []):
        if not isinstance(b, dict) or b.get("enabled", True) is False:
            continue
        if _backend_model(b, requirement):
            return b
    return None


def _default_model(cfg: dict, requirement: str = "") -> str:
    """默认模型：优先 primary_backend 的合规模型，否则第一个可用供应商的。"""
    primary = cfg.get("primary_backend")
    if primary:
        b = _find_backend(cfg, primary)
        if b:
            model = _backend_model(b, requirement)
            if model:
                return model
    b = _default_backend(cfg, requirement)
    return _backend_model(b, requirement) if b else ""


def _call_backend(backend: dict, model: str, system: str, user) -> str:
    mod = _ai()
    if not mod or not hasattr(mod, "call_llm"):
        return ""
    btype = backend.get("type", "openai_compat")
    max_tokens = 0
    item: Optional[dict] = None
    if hasattr(mod, "_provider_models"):
        for candidate in mod._provider_models(backend):
            if candidate.get("id") != model:
                continue
            item = candidate
            if candidate.get("type"):
                btype = candidate["type"]
            try:
                max_tokens = int(candidate.get("max_tokens") or 0)
            except (TypeError, ValueError):
                max_tokens = 0
            break
    # 供应商可以有多套 API 格式，端点/协议按模型选的那套解析
    api: dict = {}
    try:
        import cortexia_llm_config as llm_cfg

        api = llm_cfg.resolve_api(backend, item or {"id": model})
    except Exception:
        api = {}
    if api.get("type") and not (item and item.get("type")):
        btype = api["type"]
    endpoint = api.get("endpoint") or backend.get("endpoint", "")
    auth_header = api.get("auth_header") or backend.get("auth_header", "")
    auth_prefix = api.get("auth_prefix")
    if auth_prefix is None:
        auth_prefix = backend.get("auth_prefix", None)
    if not max_tokens:
        try:
            max_tokens = int(backend.get("max_tokens") or 0)
        except (TypeError, ValueError):
            max_tokens = 0
    extra = f"{endpoint}|{model}" if btype in ("openai", "openai_compat") else ""
    try:
        return mod.call_llm(
            system,
            user,
            backend.get("api_key", ""),
            btype,
            extra,
            auth_header=auth_header,
            auth_prefix=auth_prefix,
            model_override=model,
            endpoint_override=endpoint,
            backend_name=backend.get("name", ""),
            max_tokens_override=max_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - 调用失败记健康状态，按失败文本返回
        try:
            import cortexia_llm_health as _health

            _health.record(backend.get("name", ""), model, False,
                           error=str(exc))
        except Exception:
            pass
        return f"ERROR: {exc}"


# ---------------------------------------------------------------------------
# 调用
# ---------------------------------------------------------------------------


def _hedged_call(primary, fallback, hedge_seconds: float,
                 deadline_seconds: float, extra_fallbacks: Optional[list] = None) -> str:
    """先跑主力；hedge 秒内没回来就并行跑备用，谁先出有效结果用谁。

    fallback / extra_fallbacks 组成后备链：主力失败、或者某个后备失败，都立刻
    启动链上的下一个候选，不会因为第一个备用死了就直接空手而归。
    全部候选都失败、或到 deadline 仍无有效结果才返回空串。
    """
    chain: list = []
    if primary is not None:
        chain.append(primary)
    if fallback is not None:
        chain.append(fallback)
    for fn in extra_fallbacks or []:
        if fn is not None:
            chain.append(fn)
    if not chain:
        return ""

    results: queue.Queue = queue.Queue()
    started = time.monotonic()
    try:
        import cortexia_llm_meter as meter
        sink = meter.get_event_sink()
        # stage 是线程本地的，新线程不会自动带上，需从父线程继承
        parent_stage = meter.get_stage()
    except Exception:
        meter = None
        sink = None
        parent_stage = ""

    def worker(fn):
        if meter is not None:
            try:
                if sink is not None:
                    meter.set_event_sink(sink)
                meter.set_stage(parent_stage)
            except Exception:
                pass
        try:
            value = fn()
        except Exception:  # noqa: BLE001 - 失败按空结果处理
            value = ""
        results.put(str(value or ""))

    state = {"started": 0, "pending": 0}

    def start_next() -> bool:
        if state["started"] >= len(chain):
            return False
        fn = chain[state["started"]]
        state["started"] += 1
        state["pending"] += 1
        threading.Thread(target=worker, args=(fn,), daemon=True).start()
        return True

    start_next()
    fallback_armed = len(chain) <= 1

    while state["pending"] > 0:
        elapsed = time.monotonic() - started
        remaining = deadline_seconds - elapsed
        if remaining <= 0:
            return ""
        wait = remaining
        if not fallback_armed:
            wait = min(wait, max(0.0, hedge_seconds - elapsed))
        if wait <= 0:
            fallback_armed = True
            start_next()
            continue
        try:
            value = results.get(timeout=wait)
        except queue.Empty:
            if not fallback_armed and state["started"] < len(chain):
                fallback_armed = True
                start_next()
            continue
        state["pending"] -= 1
        if value and not value.startswith("ERROR:"):
            return value
        # 这个候选失败了 → 立刻启动链上的下一个，不必等 hedge
        if state["started"] < len(chain):
            fallback_armed = True
            start_next()
    return ""


def operation_configured(key: str, cfg: Optional[dict] = None) -> bool:
    """操作是否显式指定了有效的后端/模型（或能展开出值的模型变量）。用于判断可选增强要不要启用。"""
    cfg = cfg if cfg is not None else get_config()
    sel = resolve(key, cfg)
    if (sel.get("backend") or sel.get("model")
            or sel.get("fallback_backend") or sel.get("fallback_model")
            or sel.get("backstop_backend") or sel.get("backstop_model")):
        return True
    variables = _model_variables(cfg)
    return bool(
        str(sel.get("model_variable") or "") in variables
        or str(sel.get("fallback_model_variable") or "") in variables
        or str(sel.get("backstop_model_variable") or "") in variables
    )


def _operation_candidates(cfg: dict, sel: dict, requirement: str) -> list[tuple[dict, str]]:
    """操作候选链：配置的主模型 → 副模型 → 兜底模型 → 其它启用后端。

    重复的（供应商, 模型）只留一次。最后按健康状态稳定排序：不在冷却中的
    排前面（保持上面的顺序），冷却中的排后面；全都冷却时按原顺序兜底。
    """
    cands: list[tuple[dict, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(backend: Optional[dict], model: str) -> None:
        if not backend or not model:
            return
        key = (str(backend.get("name") or ""), str(model))
        if key in seen:
            return
        seen.add(key)
        cands.append((backend, model))

    backend = _find_backend(cfg, sel.get("backend", ""))
    if backend:
        model = _resolve_op_model(backend, sel.get("model", ""), requirement)
        add(backend, model)
    fallback_backend = _find_backend(cfg, sel.get("fallback_backend", ""))
    if fallback_backend:
        fb_model = _resolve_op_model(
            fallback_backend, sel.get("fallback_model", ""), requirement)
        add(fallback_backend, fb_model)
    backstop_backend = _find_backend(cfg, sel.get("backstop_backend", ""))
    if backstop_backend:
        bs_model = _resolve_op_model(
            backstop_backend, sel.get("backstop_model", ""), requirement)
        add(backstop_backend, bs_model)

    primary_name = str(cfg.get("primary_backend") or "")
    others: list[tuple[dict, str, int]] = []
    for index, provider in enumerate(cfg.get("llm_backends") or []):
        if not isinstance(provider, dict) or provider.get("enabled", True) is False:
            continue
        model = _resolve_op_model(provider, "", requirement)
        if not model:
            continue
        try:
            prio = int(provider.get("priority", 99))
        except (TypeError, ValueError):
            prio = 99
        is_primary = bool(primary_name and str(provider.get("name") or "") == primary_name)
        others.append((provider, model, (0 if is_primary else 1, prio, index)))
    others.sort(key=lambda item: item[2])
    for provider, model, _index in others:
        add(provider, model)

    if not cands:
        return []
    try:
        import cortexia_llm_health as health

        return health.healthy_first(
            cands, key=lambda item: (str(item[0].get("name") or ""), str(item[1] or "")))
    except Exception:
        return cands


def call_operation(key: str, system: str, user,
                   requires_vision: bool = False) -> str:
    """调用某个操作对应的模型。关闭/失败/超过 deadline 返回空字符串。

    user 可以是字符串，也可以是 OpenAI 风格的 content parts（带图调用）。
    requires_vision=True 时，走默认模型的分支只会选视觉后端。

    路由：主模型 → 显式副模型 → 显式兜底模型 → 其它启用后端（按优先级），健康的后端排前面；
    任何一个失败就立刻启用链上的下一个，直到 deadline。
    """
    if not enabled():
        return ""
    cfg = get_config()
    if not cfg:
        return ""
    sel = resolve(key, cfg)
    op = _op(key) or {}

    try:
        hedge = float(sel.get("hedge_seconds") or op.get("hedge_seconds")
                      or sel.get("timeout_seconds") or op.get("timeout_seconds")
                      or DEFAULT_HEDGE_SECONDS)
    except (TypeError, ValueError):
        hedge = DEFAULT_HEDGE_SECONDS
    try:
        deadline = float(sel.get("deadline_seconds") or op.get("deadline_seconds")
                         or DEFAULT_DEADLINE_SECONDS)
    except (TypeError, ValueError):
        deadline = DEFAULT_DEADLINE_SECONDS
    deadline = max(deadline, hedge)

    # 流式事件里标出这是哪个模型操作；调用结束恢复原来的阶段
    previous_stage = ""
    meter = None
    try:
        import cortexia_llm_meter as meter

        previous_stage = meter.get_stage()
        meter.set_stage(f"操作 {op.get('label') or key}（{key}）")
    except Exception:
        meter = None

    try:
        mod = _ai()
        requirement = str(op.get("modality") or "")
        if requires_vision and not requirement:
            requirement = "vision"

        plan = _operation_candidates(cfg, sel, requirement)
        if not plan:
            return ""
        fns = [
            (lambda b=backend, m=model: _call_backend(b, m, system, user))
            for backend, model in plan
        ]
        # 第一候选是主模型，其余都作为后备链（含配置的副模型和兜底后端）
        return _hedged_call(fns[0], None, hedge, deadline, extra_fallbacks=fns[1:])
    finally:
        if meter is not None:
            try:
                meter.set_stage(previous_stage)
            except Exception:
                pass


def _extract_json(raw: str) -> Any:
    """从模型输出里抠出第一个 JSON 对象/数组。解析失败返回 None。"""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        if "```" in text:
            text = text.rsplit("```", 1)[0]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except Exception:
                continue
    try:
        return json.loads(text)
    except Exception:
        return None


def call_operation_json(key: str, system: str, user,
                        requires_vision: bool = False) -> Any:
    """调用操作并解析 JSON。关闭/失败返回 None。"""
    return _extract_json(call_operation(
        key, system, user, requires_vision=requires_vision))


# ---------------------------------------------------------------------------
# 配置读写（CLI / 设置页共用）
# ---------------------------------------------------------------------------


def _read_config_file() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_config_file(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        if CONFIG_PATH.exists():
            backup_dir = CONFIG_PATH.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            shutil.copyfile(CONFIG_PATH, backup_dir / f"config-{stamp}.json")
    except Exception:
        pass
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def list_operations() -> list[dict]:
    """给设置页用：每个操作 + 当前选择。"""
    cfg = _read_config_file()
    out = []
    for op in OPERATIONS:
        sel = _selection(op["key"], cfg)
        out.append({
            **op,
            "modality": str(op.get("modality") or ""),
            "backend": str(sel.get("backend") or ""),
            "model": str(sel.get("model") or ""),
            "fallback_backend": str(sel.get("fallback_backend") or ""),
            "fallback_model": str(sel.get("fallback_model") or ""),
            "backstop_backend": str(sel.get("backstop_backend") or ""),
            "backstop_model": str(sel.get("backstop_model") or ""),
            "model_variable": str(sel.get("model_variable") or ""),
            "fallback_model_variable": str(sel.get("fallback_model_variable") or ""),
            "backstop_model_variable": str(sel.get("backstop_model_variable") or ""),
            "latency_sensitive": op.get("latency_sensitive", True),
        })
    return out


def set_operation(key: str, backend: str = "", model: str = "",
                  fallback_backend: str = "", fallback_model: str = "",
                  model_variable: str = "", fallback_model_variable: str = "",
                  backstop_backend: str = "", backstop_model: str = "",
                  backstop_model_variable: str = "") -> dict:
    """写入某个操作的模型选择。返回写入后的条目。"""
    if key not in _OP_BY_KEY:
        raise KeyError(f"未知操作: {key}")
    cfg = _read_config_file()
    ops = cfg.get("llm_operations")
    if not isinstance(ops, dict):
        ops = {}
    entry: dict[str, Any] = {}
    if backend.strip():
        entry["backend"] = backend.strip()
    if model.strip():
        entry["model"] = model.strip()
    if fallback_backend.strip():
        entry["fallback_backend"] = fallback_backend.strip()
    if fallback_model.strip():
        entry["fallback_model"] = fallback_model.strip()
    if model_variable.strip():
        entry["model_variable"] = model_variable.strip()
    if fallback_model_variable.strip():
        entry["fallback_model_variable"] = fallback_model_variable.strip()
    if backstop_backend.strip():
        entry["backstop_backend"] = backstop_backend.strip()
    if backstop_model.strip():
        entry["backstop_model"] = backstop_model.strip()
    if backstop_model_variable.strip():
        entry["backstop_model_variable"] = backstop_model_variable.strip()
    if entry:
        # 保留条目里不在表单上的字段（hedge_seconds / deadline_seconds 等）
        old = ops.get(key) if isinstance(ops.get(key), dict) else {}
        for field in ("hedge_seconds", "deadline_seconds"):
            if field in old and field not in entry:
                entry[field] = old[field]
        ops[key] = entry
    else:
        ops.pop(key, None)
    cfg["llm_operations"] = ops
    cfg.setdefault("llm_operations_enabled", True)
    _write_config_file(cfg)
    return resolve(key, cfg)


def set_all(selections: dict[str, dict]) -> None:
    """批量写入（设置页保存用）。selections: {key: {backend, model, fallback_*, model_variable, ...}}。"""
    cfg = _read_config_file()
    old_ops = cfg.get("llm_operations") if isinstance(cfg.get("llm_operations"), dict) else {}
    ops = {}
    for key, sel in selections.items():
        if key not in _OP_BY_KEY or not isinstance(sel, dict):
            continue
        entry: dict[str, Any] = {}
        for field in (
            "backend",
            "model",
            "fallback_backend",
            "fallback_model",
            "model_variable",
            "fallback_model_variable",
            "backstop_backend",
            "backstop_model",
            "backstop_model_variable",
        ):
            value = str(sel.get(field) or "").strip()
            if value:
                entry[field] = value
        # hedge/deadline 不在设置页表单里，保存时沿用旧值，避免被清掉
        old = old_ops.get(key) if isinstance(old_ops.get(key), dict) else {}
        for field in ("hedge_seconds", "deadline_seconds"):
            if sel.get(field) not in (None, ""):
                entry[field] = sel[field]
            elif old.get(field) not in (None, ""):
                entry[field] = old[field]
        if entry:
            ops[key] = entry
    cfg["llm_operations"] = ops
    cfg.setdefault("llm_operations_enabled", True)
    _write_config_file(cfg)


if __name__ == "__main__":
    # 便捷入口：python cortexia_llm_ops.py [list|enable|disable]
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        print(json.dumps({
            "enabled": enabled(),
            "operations": list_operations(),
            "model_variables": get_model_variables(),
        }, ensure_ascii=False, indent=2))
    elif cmd in ("enable", "disable"):
        cfg = _read_config_file()
        cfg["llm_operations_enabled"] = cmd == "enable"
        _write_config_file(cfg)
        print(f"llm_operations_enabled = {cfg['llm_operations_enabled']}")
    else:
        print("用法: python cortexia_llm_ops.py [list|enable|disable]")
