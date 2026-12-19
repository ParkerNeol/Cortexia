#!/usr/bin/env python3
"""cortexia-session — Cortexia 交互式对话会话

启动一个持续对话环境：

- 每次输入都会检索已有知识笔记 + 对抗融合后回答
- 对话中学习你的偏好（风格、关注点），持久化到下一轮
- 自动压缩旧对话，避免上下文膨胀
- 退出后自动处理：笔记提取 + 反思内化

用法:
    python cortexia-session.py
    python cortexia-session.py --project "项目名"
"""

import sys, os, json, re, yaml, atexit
from datetime import datetime, date
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
sys.path.insert(0, str(CODE_DIR))

# ---------------------------------------------------------------------------
# WikiLink 验证
# ---------------------------------------------------------------------------

_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")
_FAKE_NOTE_RE = re.compile(r"`((?:\d{4}-\d{2}-\d{2}-|[^\s`]+/)[^`]+?)`")


def _strip_dead_wikilinks(text: str, vault_dir: Path = VAULT_DIR) -> str:
    def _wikilink_replacer(m: re.Match) -> str:
        link = m.group(1).strip()
        stem = link.split("|")[0].strip()
        candidates = [vault_dir / f"{stem}.md", vault_dir / "知识" / f"{stem}.md", vault_dir / "经验" / f"{stem}.md"]
        if any(cp.exists() for cp in candidates):
            return m.group(0)
        display = link.split("|")[1].strip() if "|" in link else stem
        return display

    def _backtick_replacer(m: re.Match) -> str:
        stem = m.group(1).strip()
        candidates = [vault_dir / f"{stem}.md", vault_dir / "知识" / f"{stem}.md", vault_dir / "经验" / f"{stem}.md"]
        if any(cp.exists() for cp in candidates):
            return m.group(0)
        return stem

    text = _WIKILINK_RE.sub(_wikilink_replacer, text)
    text = _FAKE_NOTE_RE.sub(_backtick_replacer, text)
    text = _check_knowledge_gap(text)
    return text


_KNOWLEDGE_GAP_RE = re.compile(r"\[知识缺口[：:]\s*([^\]]+)\]")


def _check_knowledge_gap(text: str) -> str:
    m = _KNOWLEDGE_GAP_RE.search(text)
    if not m:
        return text
    gap_topics = m.group(1).strip()
    text = _KNOWLEDGE_GAP_RE.sub("", text).strip()
    gap_msg = (
        f"\n\n{_DIM}[知识缺口]{_RST} 我对 \033[93m{gap_topics}\033[0m 的了解还不够充分。"
        f"\n如果你有相关的文章或笔记，可以放进 \033[93m待处理/\033[0m 目录，"
        f"然后对我说「处理文件」，我提取后就能更好地回答这类问题了。"
    )
    return text + gap_msg


_DIM = "\033[2m"
_RST = "\033[0m"
_DIM_RST = _DIM + _RST


def dim(text: str) -> str:
    return f"{_DIM}{text}{_RST}"


# ---------------------------------------------------------------------------
# Log capture
# ---------------------------------------------------------------------------

import io as _io


class _LogCapture:
    _SKIP_PREFIXES = ("[brain]", "[plan]", "[wrench]", "[ok]", "[LLM]")
    def __init__(self):
        self._buf: _io.StringIO = _io.StringIO()
        self._active = False
    def start(self):
        if self._active:
            return
        self._active = True
        self._buf = _io.StringIO()
    def stop(self):
        if not self._active:
            return
        self._active = False
    @property
    def text(self) -> str:
        return self._buf.getvalue()
    def write(self, text: str):
        self._buf.write(text)
        line = text.rstrip()
        stripped = line.lstrip()
        if line and not any(stripped.startswith(p) for p in self._SKIP_PREFIXES):
            _orig_stdout_write(text)
            _orig_stdout_flush()
    def flush(self):
        _orig_stdout_flush()


_logcap = _LogCapture()
_orig_stdout_write = sys.stdout.write
_orig_stdout_flush = sys.stdout.flush


def _captured_write(text: str):
    if _logcap._active:
        _logcap.write(text)
    else:
        _orig_stdout_write(text)


def _captured_flush():
    if _logcap._active:
        _logcap.flush()
    else:
        _orig_stdout_flush()


sys.stdout.write = _captured_write
sys.stdout.flush = _captured_flush


# ---------------------------------------------------------------------------
# Auto-start Ollama
# ---------------------------------------------------------------------------

def _ensure_ollama(cfg: dict) -> None:
    backends = cfg.get("llm_backends", [])
    has_local = any("localhost" in b.get("endpoint", "") or "127.0.0.1" in b.get("endpoint", "") for b in backends)
    if not has_local:
        return
    try:
        import requests
        r = requests.get("http://localhost:11434/", timeout=2)
        if r.status_code == 200:
            return
    except Exception:
        pass
    import subprocess
    import time
    print("  [Ollama] 检测到本地后端但服务未启动，正在自动拉起...")
    try:
        subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    except FileNotFoundError:
        for path in [r"D:\software\ollama\ollama", r"C:\Program Files\Ollama\ollama",
                     r"C:\Program Files (x86)\Ollama\ollama",
                     os.path.expanduser("~\\AppData\\Local\\Ollama\\ollama")]:
            if os.path.exists(path):
                subprocess.Popen([path, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
                break
        else:
            print("  [Ollama] 未找到 Ollama，请手动安装或启动")
            return
    for i in range(10):
        time.sleep(1)
        try:
            r = requests.get("http://localhost:11434/", timeout=2)
            if r.status_code == 200:
                print(f"{_DIM}  [Ollama] 服务已启动（{i+1}秒）{_RST}")
                return
        except Exception:
            pass
    print("  [Ollama] 启动超时，请手动运行 ollama serve")


# ---------------------------------------------------------------------------
# Module imports
# ---------------------------------------------------------------------------

import importlib.util
_spec = importlib.util.spec_from_file_location("cx", str(CODE_DIR / "cortexia-ai.py"))
cx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cx)

from cortexia_intent import parse_intent, needs_tool_execution
from cortexia_engine import execute_with_tools
from cortexia_chain import ChainGraph
from cortexia_note_search import NoteSearcher
from cortexia_session_extract import run_session_extraction
from cortexia_build_skill import (
    cmd_build,
    cmd_rebuild,
    is_brainstorming,
    get_brainstorm_system_extension,
    BRAINSTORM_SYSTEM_PROMPT,
)
from cortexia_project_scaffold import cmd_scaffold

CONFIG_DIR = VAULT_DIR / ".cortexia"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
PREFS_FILE = CONFIG_DIR / "user_preferences.yml"

# ---- 语义响应缓存 ----
_response_cache = {}
_response_cache_max = 500
_response_cache_threshold = 0.75


def _cache_extract_kw(text: str) -> set:
    import re as _re
    kw = set()
    for w in _re.findall(r'[a-zA-Z0-9_]{2,}', text):
        kw.add(w.lower())
    for seq in _re.findall(r'[一-鿿]+', text):
        if len(seq) >= 2:
            for i in range(len(seq) - 1):
                kw.add(seq[i:i+2])
    return kw


def _cache_find_hit(query: str, project: str = "") -> str | None:
    qkw = _cache_extract_kw(query)
    if not qkw:
        return None
    best_key, best_sim = None, 0.0
    for key, entry in list(_response_cache.items()):
        if entry.get("project") != (project or ""):
            continue
        ckw = entry["kw"]
        if not ckw:
            continue
        inter = len(qkw & ckw)
        union = len(qkw | ckw)
        sim = inter / max(union, 1)
        if sim > best_sim:
            best_sim = sim
            best_key = key
    if best_key and best_sim >= _response_cache_threshold:
        _response_cache[best_key]["hits"] += 1
        return _response_cache[best_key]["response"]
    return None


def _cache_store(query: str, project: str, response: str):
    _response_cache[query] = {
        "response": response,
        "kw": _cache_extract_kw(query),
        "project": project or "",
        "time": __import__("time").time(),
        "hits": 1,
    }
    if len(_response_cache) > _response_cache_max:
        oldest = min(_response_cache.items(), key=lambda x: x[1]["time"])
        if oldest[0] in _response_cache:
            del _response_cache[oldest[0]]


_old_config = Path.home() / ".cortexia"
if not PREFS_FILE.exists() and _old_config.exists():
    import shutil
    try:
        shutil.copytree(str(_old_config), str(CONFIG_DIR), dirs_exist_ok=True)
    except Exception:
        pass

note_searcher = NoteSearcher(VAULT_DIR)
cx._quiet_mode = True

try:
    from cortexia_portrait import PortraitAggregator
except ImportError:
    PortraitAggregator = None


# ---------------------------------------------------------------------------
# UserPreferenceStore
# ---------------------------------------------------------------------------

class UserPreferenceStore:
    DEFAULTS = {
        "communication_style": "自然",
        "max_response_lines": None,
        "focus_areas": [],
        "avoid_topics": [],
        "suppressed_hints": [],
        "custom_rules": [],
        "learned_rules": [],
        "detail_level": 3,
        "formality": 3,
        "structure": "结论优先",
        "example_style": "类比",
        "proactiveness": "适度",
    }

    DIRECT_PATTERNS = [
        (r"(简洁|简短|精炼|浓缩|少说废话)", "communication_style", "简洁"),
        (r"(详细|具体|展开|多说一点|深入)", "communication_style", "详细"),
        (r"(技术|底层|原理|实现细节)", "communication_style", "技术优先"),
        (r"不超过(\d+)行", "max_response_lines", None),
        (r"别(超|过|多于)(\d+)行", "max_response_lines", None),
        (r"(短一点|少说点|别太长|精简)", "max_response_lines", 5),
        (r"(直接说结论|别给过程|只要结果|结论优先)", "structure", "结论优先"),
        (r"(分析一下|一步步|推理过程|展开分析)", "structure", "分析优先"),
        (r"(给几个方案|对比一下|有哪些选择)", "structure", "选项优先"),
        (r"(给代码|写个例子|代码示例)", "example_style", "代码"),
        (r"(打个比方|举个例子|类比)", "example_style", "类比"),
        (r"(数据说话|看数据|给数据)", "example_style", "数据"),
        (r"(正式一点|书面|严谨)", "formality", 4),
        (r"(随意|随便|口语|轻松)", "formality", 2),
        (r"(多说点|讲详细|全面)", "detail_level", 4),
        (r"(简短|概括|一句话)", "detail_level", 2),
        (r"(主动一点|多问问|追问)", "proactiveness", "主动"),
        (r"(被动|我说了你再说|别主动|少问)", "proactiveness", "被动"),
        (r"(适可而止|适度)", "proactiveness", "适度"),
    ]

    def __init__(self):
        self.prefs = self._load()
        self._session_rules = []

    def _load(self) -> dict:
        if PREFS_FILE.exists():
            try:
                with open(PREFS_FILE, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
                    merged = self.DEFAULTS.copy()
                    merged.update(data)
                    return merged
            except Exception:
                pass
        return self.DEFAULTS.copy()

    def _save(self):
        with open(PREFS_FILE, "w", encoding="utf-8") as f:
            yaml.dump(self.prefs, f, allow_unicode=True, default_flow_style=False)

    def detect_direct(self, text: str, session_id: str):
        learned = []
        for pattern, field, value in self.DIRECT_PATTERNS:
            m = re.search(pattern, text)
            if not m:
                continue
            if field == "max_response_lines" and value is None:
                for g in m.groups():
                    if g and g.isdigit():
                        value = int(g)
                        break
            if self.prefs.get(field) != value:
                self.prefs[field] = value
                self.prefs["learned_rules"].append({"trigger": m.group(0), "effect": f"{field}={value}", "source": session_id})
                self._session_rules.append(self.prefs["learned_rules"][-1])
                learned.append((field, value))
        if learned:
            self._save()
        return learned

    def apply_llm_updates(self, updates: list[dict], session_id: str):
        changed = False
        mutable = ["custom_rules", "suppressed_hints", "avoid_topics", "focus_areas"]
        for upd in updates:
            action = upd.get("action")
            field = upd.get("field")
            value = upd.get("value", "").strip()
            trigger = upd.get("trigger", value)
            if field not in mutable:
                continue
            if action == "add" and value:
                if value not in self.prefs[field]:
                    self.prefs[field].append(value)
                    self.prefs["learned_rules"].append({"trigger": trigger, "effect": f"{field}={value}", "source": session_id})
                    self._session_rules.append(self.prefs["learned_rules"][-1])
                    changed = True
            elif action == "remove" and value:
                old_len = len(self.prefs[field])
                self.prefs[field] = [r for r in self.prefs[field] if str(value) not in str(r)]
                if len(self.prefs[field]) < old_len:
                    self.prefs["learned_rules"].append({"trigger": trigger, "effect": f"{field}=取消{value}", "source": session_id})
                    changed = True
        if changed:
            self._save()
        return changed

    def get_injection_text(self) -> str:
        parts = []
        style = self.prefs.get("communication_style", "自然")
        if style == "简洁":
            parts.append("- 只给结论，不要推理过程或双视角分析，除非用户追问原因")
        elif style == "详细":
            parts.append("- 回答风格：详细，可以展示完整的分析过程和推理步骤")
        elif style == "技术优先":
            parts.append("- 回答风格：技术优先，重点展开底层原理和实现细节")
        elif style != "自然":
            parts.append(f"- 回答风格：{style}")
        dl = self.prefs.get("detail_level", 3)
        if dl <= 1:
            parts.append("- 只给结论，一句话说完，不要任何分析过程")
        elif dl <= 2:
            parts.append("- 回答要简短，只给核心结论和必要说明")
        elif dl >= 5:
            parts.append("- 极度详尽，不省略任何分析步骤")
        elif dl >= 4:
            parts.append("- 回答要详细，展示完整的推理过程和细节")
        fm = self.prefs.get("formality", 3)
        if fm <= 1:
            parts.append("- 语气随意自然，像朋友聊天一样")
        elif fm <= 2:
            parts.append("- 语气轻松，不要太正式")
        elif fm >= 5:
            parts.append("- 非常正式，精确专业")
        elif fm >= 4:
            parts.append("- 语气正式严谨，用书面语")
        struct = self.prefs.get("structure", "结论优先")
        if struct == "结论优先":
            parts.append("- 先给结论再展开说明")
        elif struct == "分析优先":
            parts.append("- 先逐步分析，最后给出结论")
        elif struct == "选项优先":
            parts.append("- 先列出多个方案/选项供选择，再详细说明")
        ex = self.prefs.get("example_style", "类比")
        if ex == "代码":
            parts.append("- 优先用代码示例来说明观点")
        elif ex == "数据":
            parts.append("- 优先用数据/指标来说话")
        elif ex == "案例":
            parts.append("- 优先用真实案例来说明")
        pro = self.prefs.get("proactiveness", "适度")
        if pro == "被动":
            parts.append("- 只回答问题，不要主动追问或建议")
        elif pro == "主动":
            parts.append("- 主动追问相关细节，给出扩展建议")
        if self.prefs.get("max_response_lines"):
            parts.append(f"- 回答控制在 {self.prefs['max_response_lines']} 行以内")
        if self.prefs.get("focus_areas"):
            parts.append(f"- 重点关注领域：{'、'.join(self.prefs['focus_areas'])}")
        if self.prefs.get("avoid_topics"):
            parts.append(f"- 避免话题：{'、'.join(self.prefs['avoid_topics'])}")
        if self.prefs.get("custom_rules"):
            for rule in self.prefs["custom_rules"][-5:]:
                parts.append(f"- 记住：{rule}")
        return "\n".join(parts)

    def print_summary(self):
        print(f"\n{'=' * 50}")
        print("  学习到的偏好")
        print(f"{'=' * 50}")
        print(f"  风格: detail={self.prefs.get('detail_level',3)} formality={self.prefs.get('formality',3)}")
        print(f"  结构: {self.prefs.get('structure','结论优先')} 示例: {self.prefs.get('example_style','类比')}")
        print(f"  主动性: {self.prefs.get('proactiveness','适度')}")
        for k, v in self.prefs.items():
            if k == "learned_rules":
                if v:
                    print(f"  学习规则 ({len(v)} 条):")
                    for r in v[-5:]:
                        print(f"    「{r['trigger']}」→ {r['effect']}")
            elif k not in ("detail_level", "formality", "structure", "example_style", "proactiveness"):
                if v:
                    print(f"  {k}: {v}")
        print()


# ---------------------------------------------------------------------------
# ConversationCompressor
# ---------------------------------------------------------------------------

class ConversationCompressor:
    COMPRESS_INTERVAL = 10
    KEEP_LATEST = 5

    def __init__(self, cfg, tier="fast"):
        self.cfg = cfg
        self.tier = tier
        self.summary = None
        self.compressed_count = 0

    def should_compress(self, exchange_count: int) -> bool:
        uncompressed = exchange_count - self.compressed_count
        return uncompressed >= self.COMPRESS_INTERVAL

    def compress(self, messages: list[dict], exchange_count: int) -> list[dict]:
        compress_end = exchange_count - self.KEEP_LATEST
        if compress_end <= self.compressed_count + 1:
            return messages
        to_compress, keep = [], []
        for m in messages:
            if m.get("exchange_num", 0) > self.compressed_count and m.get("exchange_num", 0) <= compress_end:
                to_compress.append(m)
            elif m.get("exchange_num", 0) > compress_end:
                keep.append(m)
        if not to_compress:
            return messages
        conv_text = "\n".join(f"[{m['role']}] {m['content'][:300]}" for m in to_compress)
        prompt = (
            f"以下是多轮对话的历史记录。请将其中有价值的信息提炼成摘要。\n\n"
            f"关注：关键决策、用户偏好变化、待办事项、经验引用。\n"
            f"丢弃：寒暄、重复、无关内容。\n"
            f"格式自由，用你认为合适的方式呈现。\n\n"
            f"对话记录：\n{conv_text}"
        )
        try:
            summary_text = cx.call_llm_with_failover(self.cfg, self.tier, "你擅长提炼对话中的关键信息。", prompt).strip()
            if not summary_text:
                return messages
            summary_msg = {
                "role": "system",
                "content": f"[前情摘要（第 {self.compressed_count + 1} 轮~第 {compress_end} 轮）]\n{summary_text}",
                "timestamp": datetime.now().isoformat(),
                "exchange_num": compress_end,
                "is_summary": True,
            }
            old_compressed = self.compressed_count
            self.summary = summary_text
            self.compressed_count = compress_end
            result = [summary_msg] + keep
            compressed_rounds = compress_end - old_compressed
            if compressed_rounds > 0:
                print(f"\n{_DIM}  [压缩] 已压缩 {compressed_rounds} 轮对话{_RST}")
            return result
        except Exception as e:
            print(f"  压缩失败: {e}")
            return messages

    def is_compressed(self, exchange_num: int) -> bool:
        return exchange_num <= self.compressed_count and self.compressed_count > 0


# ---------------------------------------------------------------------------
# SessionState
# ---------------------------------------------------------------------------

class SessionState:
    def __init__(self, project_name: str = None):
        self.project_name = project_name
        self.session_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.messages = []
        self.started_at = datetime.now()
        self.extracted_count = 0
        self.exchange_count = 0
        self.signal_counts = {}
        self.log_dir = VAULT_DIR / "project" / "_sessions"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_dir / f"session_{self.session_id}.md"
        with open(self.log_file, "w", encoding="utf-8") as f:
            f.write(f"# 会话 {self.session_id}\n")
            f.write(f"日期: {date.today().isoformat()}\n")
            if project_name:
                f.write(f"项目: {project_name}\n")
            f.write("\n---\n")
        cfg = cx.get_config()
        self.cfg = cfg
        self.tier = "capable"
        _ensure_ollama(cfg)
        self.prefs = UserPreferenceStore()
        try:
            # 新体系：链图自动初始化，无需预建索引
            ChainGraph()
        except Exception:
            pass
        self.note_searcher = note_searcher
        self.portrait_text = self._load_portrait()
        self.compressor = ConversationCompressor(self.cfg, self.tier)
        self.observer = SessionObserver()
        self.last_cloud_result = None
        self.show_timings = False
        self.primary_model = None
        self.brainstorming = False        # /build 头脑风暴模式
        self._pre_brainstorm_project = None  # 进入头脑风暴前的项目名
        self._built_project = False           # /build 是否创建了项目（决定是否三层提取）

    def add_message(self, role: str, content: str, exchange_num: int = None):
        self.messages.append({
            "role": role,
            "content": content,
            "timestamp": datetime.now().isoformat(),
            "exchange_num": exchange_num or self.exchange_count + 1,
        })
        self.exchange_count += 1

    def get_context(self) -> str:
        parts = []
        if self.compressor.summary:
            parts.append(f"[会话摘要]\n{self.compressor.summary}\n")
        recent = [m for m in self.messages if not m.get("is_summary")]
        recent = recent[-6:]
        for m in recent:
            label = "你说" if m["role"] == "user" else "Cortexia"
            parts.append(f"{label}：{m['content'][:600]}")
        return "\n".join(parts)

    def print_status(self):
        elapsed = datetime.now() - self.started_at
        mins = int(elapsed.total_seconds() / 60)
        print(f"\n{'=' * 50}")
        print("  会话状态")
        print(f"{'=' * 50}")
        print(f"  时长: {mins} 分钟")
        print(f"  消息数: {self.exchange_count}")
        print(f"  已压缩: {self.compressor.compressed_count} 轮")
        print(f"  提取笔记: {self.extracted_count}")
        if self.project_name:
            print(f"  项目: {self.project_name}")
        print(f"  日志: {self.log_file.name}")
        if self.signal_counts:
            print(f"  信号: {', '.join(f'{k}x{v}' for k,v in self.signal_counts.items())}")
        print()

    def _load_portrait(self) -> str:
        if PortraitAggregator is None:
            return ""
        try:
            agg = PortraitAggregator(VAULT_DIR)
            return agg.get_active_portrait()
        except Exception:
            return ""


# ---------------------------------------------------------------------------
# Signal detection (deprecated)
# ---------------------------------------------------------------------------

def detect_signals(text: str) -> list[dict]:
    return []


# ---------------------------------------------------------------------------
# generate_response — 核心回答生成
# ---------------------------------------------------------------------------

def generate_response(session: SessionState, user_text: str, on_token: callable = None) -> tuple[str, dict]:
    NL = "\n"
    conv_context = session.get_context()
    pref_text = session.prefs.get_injection_text()
    prefs_dict = session.prefs.prefs
    cloud_context = {
        "project": session.project_name,
        "preferences": prefs_dict,
        "energy": prefs_dict.get("energy", "高"),
    }

    import time as _time_mod
    _pc = _time_mod.perf_counter
    _T0 = _pc()

    intent = parse_intent(user_text, call_llm_fn=lambda p: cx.call_llm_with_failover(session.cfg, "primary", "你只输出 JSON，不回答任何其他问题。", p))
    _T_last = _pc()

    COMPLEXITY_KW = ["分析", "对比", "为什么", "如何实现", "差异", "优缺点",
                     "原理", "源码", "架构", "设计模式", "重构", "优化",
                     "比较", "影响", "机制", "流程", "方案"]
    _has_complex_kw = any(kw in user_text for kw in COMPLEXITY_KW)
    _is_short_simple = len(user_text.strip()) < 30 and intent.confidence >= 0.7
    session.tier = "primary"

    # Quick LLM-assisted refinement for ambiguous cases
    # 当置信度偏低且原分类是 query/chat 或无明确分类时，用能力更强的 LLM 重判
    if intent.confidence < 0.7 and (intent.task_type in ("query", "chat") or intent.confidence < 0.5):
        try:
            refine_prompt = (
                "你是一个意图分析器。判断用户消息属于哪一类，输出 JSON（只输出 JSON）：\n"
                '{"task_type": "query|action|analysis|modification|creation|chat", '
                '"action": "check|list|read|search|execute|create|edit|delete|analyze|process|unknown", '
                '"target": "操作目标", "needs_tools": true/false, "confidence": 0.0~1.0}\n\n'
                "置信度校准：如果 target 为空或很模糊（如\"任务\"\"东西\"\"这个\"\"文件\"\"信息\"），"
                "confidence 不应超过 0.65。\n"
                f"用户消息：{user_text}"
            )
            refine_result = cx.call_llm_with_failover(session.cfg, "capable",
                                                       "你只输出 JSON，不回答其他问题。", refine_prompt).strip()
            if refine_result:
                import json as _json
                if refine_result.startswith("```"):
                    refine_result = refine_result.split("\n", 1)[1] if "\n" in refine_result else refine_result[3:]
                    refine_result = refine_result.rsplit("\n```", 1)[0] if "\n```" in refine_result else refine_result
                refined = _json.loads(refine_result)
                # 只有原置信度极低（<0.5）时才覆盖 task_type/needs_tools
                if intent.confidence < 0.5:
                    intent.task_type = refined.get("task_type", intent.task_type)
                    intent.action = refined.get("action", intent.action)
                    intent.target = refined.get("target", intent.target)
                    intent.needs_tools = refined.get("needs_tools", intent.needs_tools)
                refined_conf = refined.get("confidence", 0.5)
                # 如果 target 模糊，cap 置信度不超过 0.65
                VAGUE_TARGETS = ("任务", "东西", "这个", "那个", "那里", "这里", "文件", "信息", "")
                if refined.get("target", "").strip() in VAGUE_TARGETS:
                    refined_conf = min(refined_conf, 0.65)
                intent.confidence = max(intent.confidence, refined_conf)
        except Exception:
            pass

    should_use_tools = needs_tool_execution(intent)

    # ---- 置信度分级执行策略 ----
    # ≥0.8 direct  → 直接执行
    # 0.6-0.8 review → 执行 + 复核
    # <0.6 clarify  → 反问澄清
    need_review = False
    need_clarify = False
    if should_use_tools and intent.task_type not in ("chat",):
        if intent.confidence < 0.6:
            need_clarify = True
            should_use_tools = False
        elif intent.confidence < 0.8:
            need_review = True

    # ---- 语义响应缓存 ----
    if not should_use_tools and not need_clarify:
        cached_resp = _cache_find_hit(user_text, session.project_name)
        if cached_resp:
            cloud_result = session.note_searcher.retrieve(user_text)
            return _strip_dead_wikilinks(cached_resp), cloud_result

    # ---- 低置信度反问澄清 ----
    if need_clarify:
        clarify_prompt = (
            "用户说了一句话，我不太确定他想让我做什么。\n"
            f"用户说：{user_text}\n\n"
            f"我初步猜测可能是：{intent.action}/{intent.target or '?'}\n"
            "但置信度较低。请生成一个简短的澄清式反问，"
            "让用户确认或补充信息。语气友好，不要太长。\n"
            "格式要求：不要使用 ** 加粗，用 [重要] 代替 **重要**。项目符号必须用 - 。"
        )
        try:
            response = cx.call_llm_with_failover(
                session.cfg, session.tier,
                "你是一个友好的 AI 助手，当不确定用户意图时会礼貌地反问澄清。",
                clarify_prompt
            ).strip()
        except Exception:
            response = f"我没完全理解你的意思。你是想让我处理 [{intent.target or '这个'}] 相关的事情吗？"
        if getattr(session, "show_timings", False):
            print(f"{_DIM}  [timing] 生成回答合计: {_pc() - _T0:.3f}s{_RST}")
        return _strip_dead_wikilinks(response), cloud_context

    # ---- 工具执行路径 ----
    if should_use_tools:
        _logcap.start()
        print(f"\n{_DIM}  [brain] 检测到操作请求: {intent.task_type}/{intent.action}{_RST}")

        def _llm_wrapper(prompt: str) -> str:
            return cx.call_llm_with_failover(session.cfg, session.tier,
                                              "你是一个任务规划器，只输出 JSON，不要其他内容。", prompt) or "{}"

        try:
            tool_results = execute_with_tools(
                vault_dir=VAULT_DIR,
                user_message=user_text,
                intent=intent,
                call_llm_fn=_llm_wrapper,
                auto_yes=False,
            )
        except Exception as e:
            print(f"\n{_DIM}  [warn] 工具执行出错: {e}{_RST}")
            print(f"{_DIM}  [brain] 已降级到正常问答模式{_RST}")
            tool_results = None

        _logcap.stop()
        session._last_oplog = _logcap.text

        if tool_results:
            _T_llm_start = _pc()
            # 工具执行结果本身就是回答，跳过笔记检索
            cloud_result = {"notes": [], "main_cloud": None, "clouds": []}
            tool_context = conv_context + NL + NL + tool_results
            if getattr(session, "show_timings", False):
                print(f"{_DIM}  [timing] 笔记检索: {_pc() - _T_llm_start:.1f}s{_RST}")
            notes = cloud_result.get("notes", [])
            notes_text = ""
            if notes:
                lines_list = []
                for n in notes[:3]:
                    tags_str = ""
                    if n.get("tags"):
                        tags_str = " " + " ".join(f"#{t}" for t in n["tags"][:3])
                    lines_list.append(f"- [[{n['title']}]]{tags_str} [{n['type']}]")
                notes_text = NL + "相关知识：" + NL + NL.join(lines_list)

            # 第二步：LLM 生成回答
            print(f"{_DIM}  [LLM] 正在生成回答（最长等待 30 秒）...{_RST}")
            final_prompt = (
                "你基于工具执行的**实际结果**来回答用户。\n"
                "不要说自己没有权限或无法操作，你刚刚已经成功执行了工具。\n"
                "直接给出基于执行结果的回答。\n\n"
                "对话上下文：" + NL + tool_context[:2000] + NL + NL
                + "用户消息：" + user_text + NL
                + notes_text + NL + NL
                + "工具执行结果如上所示。请根据这些结果回答用户。\n"
                + "重要格式要求：禁止使用 * 和 ** 加粗。项目符号必须用 - 。用 → 指示关系。\n"
                + "如果执行中出现了错误，请如实说明错误原因。\n"
                + "如果执行成功，请总结结果。"
            )

            # 置信度中等（0.6-0.8）时加复核提示
            if need_review:
                confirm_note = (
                    f"\n\n注意：你对意图判断的置信度中等（{intent.confidence:.0%}）。"
                    f"请在回答末尾另起一行，用「[复核] 我理解你是要我「{intent.action} {intent.target[:30]}」，对吗？」"
                    f"让用户确认。"
                )
                final_prompt += confirm_note

            import concurrent.futures as _cf
            _llm_future = _cf.ThreadPoolExecutor(max_workers=1).submit(
                cx.call_llm_with_failover,
                session.cfg, session.tier,
                "你是一个能调用工具执行操作的 AI 助手。回答要简洁直接。",
                final_prompt
            )
            try:
                response = _llm_future.result(timeout=30).strip()
            except _cf.TimeoutError:
                response = "抱歉，生成回答超时了（超过 30 秒）。后端响应较慢，请稍后重试。"
            except Exception as e:
                response = f"抱歉，生成回答时出错: {e}"

            if getattr(session, "show_timings", False):
                print(f"{_DIM}  [timing] 生成回答合计: {_pc() - _T0:.3f}s{_RST}")
            return _strip_dead_wikilinks(response), cloud_result

    # ---- 正常查询路径 ----
    cloud_result = session.note_searcher.retrieve(user_text)
    notes = cloud_result.get("notes", [])
    notes_text = ""
    if notes:
        lines_list = []
        for n in notes[:5]:
            tags_str = ""
            if n.get("tags"):
                tags_str = " " + " ".join(f"#{t}" for t in n["tags"][:3])
            lines_list.append(f"- [[{n['title']}]]{tags_str} [{n['type']}] (置信度: {n.get('confidence', '?')}, 评分: {n['score']:.2f})")
        notes_text = NL + "检索到的相关内容：" + NL + NL.join(lines_list)

    # ---- 链图回忆（高置信度时注入） ----
    chain_context = ""
    recalled_tail_ids: set[str] = set()
    try:
        cg = ChainGraph()
        from cortexia_note_search import query_tokens, content_tokens
        chain_kw = query_tokens(user_text)
        if chain_kw:
            _explicit_signals = ("情绪", "心理", "焦虑", "抑郁", "创伤", "难过",
                                 "崩溃", "压力", "害怕", "恐惧", "孤独", "内耗", "心情")
            recall_results = cg.recall(
                chain_kw, top_k=4, min_confidence=0.6,
                include_explicit_only=any(sig in user_text for sig in _explicit_signals),
                content_keywords=content_tokens(user_text),
                query_text=user_text,
            )
            if recall_results:
                chain_lines = []
                for r in recall_results:
                    recalled_tail_ids.add(r["tail_id"])
                    matched = ", ".join(r["matched_keywords"][:3])
                    chain_lines.append(
                        f"- [{r['score']:.0%}] {r['tail'].title}  ← {matched}"
                    )
                chain_context = NL + "[链式记忆]（历史项目回忆，仅供参考）：" + NL + NL.join(chain_lines)
    except Exception:
        pass  # 链图回忆失败不阻塞主流程

    if getattr(session, "show_timings", False):
        print(f"{_DIM}  [timing] 笔记检索: {_pc() - _T_last:.3f}s{_RST}")
    _T_last = _pc()

    web_context = ""
    should_search = False
    if len(user_text.strip()) >= 5:
        if not notes:
            should_search = True
        elif notes and notes[0].get("score", 0) < 0.2:
            should_search = True
    if should_search:
        search_query = user_text
        web_results = cx.web_search(search_query, max_results=5)
        if web_results:
            web_lines = []
            for i, r in enumerate(web_results[:4], 1):
                web_lines.append(f"  {i}. {r['title']}")
                web_lines.append(f"     摘要：{r['snippet'][:200]}")
            web_context = NL + "[网络搜索结果]（遇到不确定的信息请注明来源，不要编造）：" + NL + NL.join(web_lines)

    if getattr(session, "show_timings", False):
        print(f"{_DIM}  [timing] 网络搜索: {_pc() - _T_last:.3f}s{_RST}")
    _T_last = _pc()

    portrait_text = getattr(session, 'portrait_text', '')
    behavior_text = _load_behavior_rules()

    # Active portrait probing
    if PortraitAggregator is not None:
        try:
            agg = PortraitAggregator(VAULT_DIR)
            grouped = agg.load_all()
            missing = [cat for cat in PortraitAggregator.CATEGORIES if not grouped.get(cat)]
            if missing and session.exchange_count > 3:
                probe_hint = (
                    "当前画像缺少以下维度: " + "、".join(missing) + "。"
                    "如果对话自然发展到相关话题，可以自然地问一句用户的偏好，"
                    "但不要生硬地切换话题，也不要在单次对话中问超过一个。"
                )
                if portrait_text:
                    portrait_text += "\n" + probe_hint
                else:
                    portrait_text = "已知用户画像信息：\n" + probe_hint
        except Exception:
            pass

    state_for_prompt = {
        "has_preferences": bool(pref_text),
        "has_knowledge": bool(notes),
        "has_portrait": bool(portrait_text),
        "has_project": bool(session.project_name),
        "has_web": bool(web_context),
        "has_behavior": bool(behavior_text),
    }
    selected_prompts = cx.select_prompts(state_for_prompt, user_text)
    dynamic_vars = {}
    if pref_text:
        dynamic_vars["prompt-preference"] = "[用户偏好]" + NL + pref_text
    if portrait_text:
        dynamic_vars["prompt-portrait"] = "[用户画像]" + NL + portrait_text
    if behavior_text:
        dynamic_vars["prompt-behavior"] = "[行为规则]" + NL + behavior_text
    if session.project_name:
        dynamic_vars["prompt-project"] = "[项目上下文]" + NL + "当前项目: " + session.project_name
    system_prompt = cx.build_prompt_from_clouds(selected_prompts, dynamic_vars)

    if behavior_text and portrait_text:
        system_prompt += (
            "\n\n[优先级规则]\n"
            "行为规则 > 用户画像。严格遵守行为规则中的具体指令，"
            "不要在正文中分析或评论任何冲突。"
        )

    # 头脑风暴模式：注入发散思维提示词
    if is_brainstorming(session):
        system_prompt += NL + BRAINSTORM_SYSTEM_PROMPT

    user_prompt = (
        "对话上下文：" + NL + conv_context + NL + NL
        + "用户最新消息：" + user_text + NL
        + notes_text + NL
        + chain_context + NL
        + web_context + NL + NL
        + "请综合你的分析能力（记忆经验 + 网络知识），给出有帮助的回答。\n"
        + "重要格式要求：不要使用 ** 加粗，用 [重要] 代替 **重要**。项目符号必须用 - 。用 → 指示关系。"
        + (NL + "注意：网络搜索结果仅供参考，不确定的信息请如实说明。" if web_context else "")
    )

    if getattr(session, "show_timings", False):
        print(f"{_DIM}  [timing] prompt构建: {_pc() - _T_last:.3f}s{_RST}")
    _T_last = _pc()

    # ---- Chat fast path ----
    if intent.task_type == "chat":
        try:
            response = cx.call_llm_with_failover(
                session.cfg, session.tier,
                "你是一个友好的AI助手。回答简洁自然，不要提及知识库、检索等内部信息。",
                "对话上下文：" + str(conv_context) + "\n\n用户消息：" + str(user_text),
                on_token=on_token,
                primary_override=session.primary_model or "",
            ).strip()
        except Exception as e:
            response = f"抱歉，遇到了错误: {e}"
        if response and not response.startswith("ERROR:"):
            _cache_store(user_text, session.project_name, response)
        if getattr(session, "show_timings", False):
            print(f"{_DIM}  [timing] LLM (chat): {_pc() - _T_last:.3f}s{_RST}")
        if getattr(session, "show_timings", False):
            print(f"{_DIM}  [timing] 生成回答合计: {_pc() - _T0:.3f}s{_RST}")
        return _strip_dead_wikilinks(response), cloud_result

    # ---- Knowledge response ----
    system_prompt_tool = system_prompt + (
        "\n\n=== 文件工具能力 ===\n"
        "你有以下工具可以直接操作文件，当用户要求执行操作时请使用它们：\n"
        "- read: 读取文件内容\n"
        "- write: 创建全新文件\n"
        "- edit: 通过 SEARCH/REPLACE 编辑已有文件\n"
        "- glob: 按模式搜索文件名\n"
        "- grep: 按正则搜索文件内容\n"
        "- bash: 执行 shell 命令\n"
        "- search_vault: 搜索知识库笔记\n"
        "- search_experience: 搜索历史经验\n"
        "- read_cloud: 查看知识领域目录\n"
        "- web_search: 搜索网络获取最新信息\n"
        "- web_fetch: 获取网页内容\n"
        "- mcp_call: 调用 MCP 服务器的工具\n"
        "- mcp_list: 列出所有 MCP 工具\n"
        "- search_academic: 搜索学术论文（arXiv + Semantic Scholar）\n"
        "- fetch_paper: 获取论文详细信息（引用、参考文献、TLDR）\n"
        "- graph_add_edge: 为知识图谱添加实体关系\n"
        "- graph_query: 查询知识图谱（邻居/路径/统计）\n"
        "- graph_context: 编译知识图谱上下文\n"
        "- review: 调用第二 LLM 做跨模型审稿（代码审查/想法评审/对抗性质疑）\n"
        "- review_config: 检查审稿系统配置\n"
        "- ingest_paper: 摄入论文（arXiv URL/ID/PDF → 提取元数据+文本+生成笔记+图谱关联）\n"
        "- check_novelty: 新颖性检测（多源检索 + 第二 LLM 评估研究想法的新颖性）\n"
        "\n"
        "重要：当用户让你处理文件时，主动使用这些工具执行操作，不要说自己没有权限。"
        "\n"
        "规则：不要编造不存在的笔记引用，包括 [[Wikilink]] 和 `反引号笔记名` 两种形式。"
        "只有确认该笔记文件确实在知识库中存在时，才引用它。"
        "不确定时用纯文字代替，例如写「赫布学习」而不是 [[赫布学习]] 或 `2026-06-24-赫布学习`。"
        "\n"
        "知识缺口规则：如果检索到的笔记不足以支撑高质量回答，或你对自己回答的把握不大，"
        "请在回答末尾另起一行标注 [知识缺口：缺少×××方面的资料]。"
        "这样用户就知道需要补充什么文章来增强你的知识库。"
    )

    fmt_rule = ("\n\n重要格式要求："
                "不要使用 ** 加粗，用 [重要] 代替 **重要**。项目符号必须用 - （短横线加空格）。"
                "用 → 指示从属或因果关系，避免过多格式嵌套。")
    system_prompt_tool += fmt_rule

    usage_mode = getattr(intent, "usage_mode", "") if intent else ""
    if usage_mode:
        _usage_instructions = {
            "step_chain": '\n\n用户问的是具体操作步骤。[核心信息] 部分要按操作流程组织，每步给出：做什么、预期结果、易错点。重点在「怎么做」而非「是什么」。[可选：建议/提醒] 中补充验证方法和前置条件。',
            "troubleshoot": '\n\n用户遇到了问题需要排查。[核心信息] 部分要按排查树组织，从最常见原因→较少见原因→极端情况逐层分析，每个原因给出判断方法和解决方案。信息不足时在 [可选：建议/提醒] 中说明还需要什么信息。',
            "compare": '\n\n用户在对比选型。[核心信息] 部分要包含对比矩阵，列出关键维度的差异。[可选：建议/提醒] 部分根据用户场景给出明确建议和理由。',
            "cross_domain": '\n\n用户需要跨领域设计方案。[核心信息] 部分要综合各领域的模式/方法论，给出组合思路。[可选：建议/提醒] 部分补充实施路径和潜在风险。',
            "feasibility": '\n\n用户在做可行性评估。[核心信息] 部分要包含：适用性判断、量化分析（成本/数据/时间/收益）、风险与替代方案。不要只罗列优点。[可选：建议/提醒] 中补充分阶段建议。',
            "analysis": '\n\n用户需要量化分析。[核心信息] 中给出评估维度、指标和估算方法。数据不足时说明需要收集什么。[可选：建议/提醒] 部分给出结论和建议。',
        }
        instruction = _usage_instructions.get(usage_mode, "")
        if instruction:
            system_prompt_tool += instruction

    try:
        response = cx.call_llm_with_failover(
            session.cfg, session.tier,
            system_prompt_tool, user_prompt,
            on_token=on_token,
            primary_override=session.primary_model or "",
        ).strip()
    except Exception as e:
        response = f"抱歉，遇到了错误: {e}"

    if response and not response.startswith("ERROR:"):
        _cache_store(user_text, session.project_name, response)
    if getattr(session, "show_timings", False):
        print(f"{_DIM}  [timing] LLM (tool): {_pc() - _T_last:.3f}s{_RST}")
    if getattr(session, "show_timings", False):
        print(f"{_DIM}  [timing] 生成回答合计: {_pc() - _T0:.3f}s{_RST}")
    return _strip_dead_wikilinks(response), cloud_result


# ---------------------------------------------------------------------------
# _analyze_turn
# ---------------------------------------------------------------------------

def _analyze_turn(session: SessionState, user_text: str) -> dict:
    mutable = ["custom_rules", "suppressed_hints", "avoid_topics", "focus_areas"]
    has_rules = any(session.prefs.prefs.get(f, []) for f in mutable)
    observer_has_history = len(session.observer.signal_events) > 2 if hasattr(session, 'observer') else False
    pref_lines = []
    for f in mutable:
        vals = session.prefs.prefs.get(f, [])
        if vals:
            pref_lines.append(f"- {f}: {'、'.join(vals[-5:])}")
    prompt = (
        "你是一个会话分析器。分析用户的当前消息，输出 JSON（只输出 JSON，不要其他内容）：\n\n"
        + ("用户当前规则：\n" + "\n".join(pref_lines) + "\n\n" if pref_lines else "")
        + "用户消息：" + user_text + "\n\n"
        + "判断以下几项（没有就留空）：\n"
        + "1. 用户是否在设定新的自定义规则？如「记下来：我养了一只猫」→ add custom_rules\n"
        + "2. 用户是否在否定/修正已有规则？如「我没有养猫」→ remove custom_rules, value=养猫\n"
        + "3. 用户是否在避免某个话题？如「不想聊政治」→ add avoid_topics, value=政治\n"
        + "4. 用户是否在抑制系统提示？如「不要输出匹配度提示」→ add suppressed_hints, value=匹配度\n"
        + "5. 用户消息表达出哪种状态？（决策点/经验激活/情绪标记/突破时刻/失败挫败/无）\n\n"
        + "6. " + ("用户已有多轮对话，是否有值得注意的重复模式？" if observer_has_history else "忽略此项") + "\n\n"
        + "输出格式：\n"
        + '{"preferences": [{"action": "add"/"remove", "field": "custom_rules", "value": "养猫", "trigger": "我没有养猫"}],\n'
        + ' "signals": ["决策点"],\n'
        + ' "observer_note": ""}'
    )
    try:
        result = cx.call_llm_with_failover(
            session.cfg, session.tier, "你只输出 JSON，不回答任何其他问题。", prompt,
            primary_override=session.primary_model or "",
        ).strip()
        if result.startswith("```"):
            result = result.split("\n", 1)[1] if "\n" in result else result[3:]
            result = result.rsplit("\n```", 1)[0] if "\n```" in result else result
        data = json.loads(result)
        return {"preferences": data.get("preferences", []), "signals": data.get("signals", []), "observer_note": data.get("observer_note", "")}
    except Exception:
        return {"preferences": [], "signals": [], "observer_note": ""}


# ---------------------------------------------------------------------------
# save_exchange
# ---------------------------------------------------------------------------

def save_exchange(session: SessionState, user_text: str, response: str):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"\n\n### 第 {session.exchange_count} 轮 ({timestamp})\n\n**你**：{user_text}\n\n**Cortexia**：{response}\n"
    with open(session.log_file, "a", encoding="utf-8") as f:
        f.write(entry)


# ---------------------------------------------------------------------------
# post_process
# ---------------------------------------------------------------------------

def post_process(session: SessionState):
    print(f"\n{'=' * 50}")
    print("  会话结束，正在后处理...")
    print(f"{'=' * 50}\n")
    full_text = "\n".join(f"{'用户' if m['role'] == 'user' else 'AI'}: {m['content']}" for m in session.messages if m["role"] in ("user", "assistant"))
    if not full_text:
        print("无消息，跳过处理。")
        return
    print("正在从对话中提取笔记...")
    try:
        user_prompt = cx._EXTRACTION_USER_PROMPT.format(extracted_text=full_text[:8000])
        result = cx.call_llm_with_failover(session.cfg, session.tier, cx._EXTRACTION_SYSTEM_PROMPT, user_prompt).strip()
        if result and result != "NO_EXPERIENCE_FOUND":
            blocks = cx.parse_multi_type_result(result)
            if blocks:
                for nt, fm, body in blocks:
                    title = fm.get("title", "") or "untitled"
                    slug = cx.slugify(title)
                    note_path = cx.write_typed_note(nt, fm, body, slug, VAULT_DIR)
                    print(f"{_DIM}  [{nt}] {note_path}{_RST}")
                    session.extracted_count += 1
    except Exception as e:
        print(f"  提取笔记失败: {e}")
    print("\n正在生成会话总结...")
    try:
        response = cx.call_llm_with_failover(
            session.cfg, session.tier,
            "你是一位对话分析师。请严格按以下格式输出。",
            f"从以下对话提炼关键内容。\n\n{full_text[:4000]}\n\n"
            f"先写一段总结（主题、讨论了什么、经验引用、偏好变化）。\n"
            f"然后在末尾添加一个 ## 相关笔记 小节，"
            f"列出本次对话涉及的 3-5 个核心话题作为 [[wikilinks]]：\n\n"
            f"# 会话总结\n\n"
            f"{{总结内容}}\n\n"
            f"## 相关笔记\n"
            f"- [[话题A]]\n- [[话题B]]\n"
        )
        print(f"\n{response}")
        wiki_links = cx.extract_wikilinks(response)
        topic = wiki_links[0] if wiki_links else "会话"
        slug = cx.slugify(topic)
        memory_dir = VAULT_DIR / "会话记忆"
        memory_dir.mkdir(parents=True, exist_ok=True)
        memory_file = memory_dir / f"{date.today().isoformat()}-{slug}.md"
        if "## 相关笔记" not in response and wiki_links:
            response += "\n\n## 相关笔记\n"
            for link in wiki_links[:5]:
                response += f"- [[{link}]]\n"
        memory_file.write_text(
            f"---\ntype: 会话记忆\ndate: {date.today().isoformat()}\n"
            f"messages: {session.exchange_count}\n"
            f"extracted: {session.extracted_count}\n"
            f"---\n\n{response.strip()}\n", encoding="utf-8"
        )
        print(f"\n总结已保存: {memory_file}")
    except Exception as e:
        print(f"  生成总结失败: {e}")
    if session.project_name:
        slug = cx.slugify(session.project_name)
        project_dir = VAULT_DIR / "项目" / slug
        if project_dir.exists():
            cx._update_project_stats(project_dir, {"total_messages": session.exchange_count, "extracted_notes": session.extracted_count})
            print(f"项目 [{session.project_name}] 统计已更新。")
    if session.prefs._session_rules:
        print(f"\n本轮学到 {len(session.prefs._session_rules)} 条偏好:")
        for r in session.prefs._session_rules:
            print(f"  「{r['trigger']}」→ {r['effect']}")

    # ------------------------------------------------------------------
    # 三层提取：仅当通过 /build 创建项目后执行
    # ------------------------------------------------------------------
    if getattr(session, '_built_project', False):
        print(f"\n{_DIM}正在执行三层会话提取（/build 项目）...{_RST}")
        try:
            extraction_results = run_session_extraction(
                vault_dir=VAULT_DIR,
                session_text=full_text,
                session_id=session.log_file.name if hasattr(session, 'log_file') else None,
                tier=session.tier,
                session_ref=str(session.log_file) if hasattr(session, 'log_file') else "",
            )
            if extraction_results:
                for r in extraction_results:
                    print(f"  [三层提取] 项目: {r['project']}")
                    print(f"    Layer 3: {r['session_file']}")
                    print(f"    Layer 2: {r['tail_file']}")
                    if r['cloud_file']:
                        print(f"    Layer 1: {r['cloud_file']}")
            else:
                print(f"  [三层提取] 无项目结构，跳过")
        except Exception as e:
            print(f"  [三层提取] 执行失败: {e}")
    else:
        # 普通会话：仅做轻量关键词提取到 ChainGraph（不做三层提取）
        print(f"\n{_DIM}正在更新链图关键词...{_RST}")
        try:
            cg = ChainGraph()
            kw_prompt = (
                "你是一个专业术语提取专家。从下面的对话内容中，"
                "提取最多5个最核心的专业术语或技术概念作为关键词。\n"
                "要求：\n"
                "1. 必须是具体的专业术语（如「transformer」「Git rebase」「马尔可夫链」），不是笼统类别\n"
                "2. 按重要性从高到低排列\n"
                "3. 如果对话没有实质内容，返回空列表\n"
                "4. 每个关键词标注维度，可选值：\n"
                "   values=价值观/原则, social=人物/关系, profile=用户偏好, "
                "knowledge=知识/技术, timeline=事件/阶段, emotion=情绪/心理, "
                "decision=决策/复盘, body=身体/生活, project=项目\n"
                "5. 只输出 JSON：{\"keywords\": [{\"keyword\": \"词1\", \"dimension\": \"knowledge\"}, ...]}\n"
            )
            kw_result = cx.call_llm_with_failover(
                session.cfg, session.tier, kw_prompt,
                f"对话内容：\n{full_text[:6000]}"
            ).strip()
            import re as _re_chain
            _kw_json = _re_chain.search(r'\{.*\}', kw_result, _re_chain.S)
            if _kw_json:
                kw_data = json.loads(_kw_json.group())
                raw_keywords = kw_data.get("keywords", [])[:5]
                # 兼容旧格式（纯字符串）与新格式（{keyword, dimension}）
                keywords, dims = [], []
                for item in raw_keywords:
                    if isinstance(item, dict):
                        k = str(item.get("keyword", "")).strip()
                        if k:
                            keywords.append(k)
                            dims.append(str(item.get("dimension", "")))
                    elif isinstance(item, str) and item.strip():
                        keywords.append(item.strip())
                        dims.append("")
                if keywords:
                    first_line = full_text.split("\n")[0] if full_text else ""
                    title = first_line[:80] if len(first_line) > 10 else " + ".join(keywords[:3])
                    tail_id = cg.add_project(
                        keywords=keywords,
                        session_id=session.log_file.name if hasattr(session, 'log_file') else f"session-{date.today().isoformat()}",
                        title=title,
                        summary="",
                        content=full_text[:2000],
                    )
                    # 按 LLM 给出的维度修正新建链首（已存在的链首保持原维度）
                    for kw, dim in zip(keywords, dims):
                        if not dim:
                            continue
                        for hid, h in cg.heads.items():
                            if h.keyword.lower() == kw.lower() and h.dimension == "knowledge":
                                cg.set_head_dimension(hid, dim)
                    cg.save()
                    # 脉线：用会话全文召回一次，把实际相关的旧链尾与新链尾连起来。
                    # 比"链首关键词出现在全文里"更准：召回走的是同一套打分，
                    # 只连真正相关的链尾。
                    referenced_tails = set()
                    try:
                        from cortexia_note_search import query_tokens, content_tokens
                        recall_results = cg.recall(
                            query_tokens(full_text), top_k=10, min_confidence=0.3,
                            content_keywords=content_tokens(full_text),
                        )
                        for r in recall_results:
                            if r["tail_id"] != tail_id and not r["tail"].is_note:
                                referenced_tails.add(r["tail_id"])
                    except Exception:
                        pass
                    for old_tid in referenced_tails:
                        cg.add_pulse(old_tid, tail_id)
                    print(f"  [链图] 已添加链尾 «{title}»（轻量提取）"
                          + (f"，脉线 {len(referenced_tails)} 条" if referenced_tails else ""))
                else:
                    print(f"  [链图] 无实质内容，跳过")
            else:
                print(f"  [链图] 关键词解析失败，跳过")
        except Exception as e:
            print(f"  [链图] 更新失败: {e}")

    elapsed = datetime.now() - session.started_at
    mins = int(elapsed.total_seconds() / 60)
    print(f"\n{'=' * 50}")
    print(f"{_DIM}  [OK] 会话处理完成{_RST}")
    print(f"  时长: {mins} 分钟")
    print(f"  消息: {session.exchange_count}")
    print(f"  压缩: {session.compressor.compressed_count} 轮")
    print(f"  提取: {session.extracted_count} 条")
    print(f"  新偏好: {len(session.prefs._session_rules)} 条")
    print(f"  日志: {session.log_file.name}")
    print(f"{'=' * 50}")


# ---------------------------------------------------------------------------
# SessionObserver
# ---------------------------------------------------------------------------

class SessionObserver:
    def __init__(self):
        self.turn_count = 0
        self.signal_events = []
        self.confidence_log = {}

    def track(self, turn_num, search_result, signals):
        self.turn_count = turn_num
        for s in signals:
            self.signal_events.append({"turn": turn_num, "type": s["type"], "keyword": s.get("keyword", "")})
        for n in search_result.get("notes", []):
            title, conf = n.get("title", ""), n.get("confidence")
            if title and conf is not None:
                self.confidence_log.setdefault(title, []).append((turn_num, conf))


# ---------------------------------------------------------------------------
# _narrative_observer
# ---------------------------------------------------------------------------

def _narrative_observer(session) -> str:
    obs = session.observer
    lines = ["\n  当前观察:\n"]

    # 链图观察
    if ChainGraph:
        try:
            cg = ChainGraph()
            s = cg.stats()
            if s["tails_count"] > 0:
                lines.append(f"  链图: {s['heads_count']} 关键词, {s['tails_count']} 项目")
                top = cg.get_top_heads(3)
                if top:
                    lines.append(f"  活跃关键词: {'、'.join(t['keyword'] for t in top)}")
        except Exception:
            pass

    # 检索到的知识笔记：按目录统计关注领域
    domain_hits: dict[str, int] = {}
    for title, log in obs.confidence_log.items():
        if log:
            domain_hits[title] = len(log)
    if domain_hits:
        top_notes = sorted(domain_hits.items(), key=lambda x: -x[1])[:3]
        lines.append("  本轮反复命中的笔记: " + "、".join(t for t, _ in top_notes))
        lines.append("")
    conf_items = []
    for title, log in obs.confidence_log.items():
        if log:
            latest_conf = log[-1][1]
            conf_items.append(f"  - {title} {latest_conf}")
    if conf_items:
        lines.append("  置信度:")
        lines.extend(conf_items[:3])
        lines.append("")
    decision_count = len([e for e in obs.signal_events if e["type"] == "决策点"])
    if decision_count >= 3:
        lines.append("  建议: 输入 fuse 对当前话题做对抗分析\n")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# _why_hud
# ---------------------------------------------------------------------------

def _why_hud(cloud_result) -> str:
    if not cloud_result:
        return "  (暂无检索记录)"
    lines = ["\n  -- 检索诊断 ---"]
    notes = cloud_result.get("notes", [])
    if notes:
        lines.append(f"  {len(notes)} 条命中:")
        for n in notes[:5]:
            conf = n.get("confidence", "?")
            score = n.get("score", 0)
            lines.append(
                f"    [[{n['title']}]]  {n.get('type', '?')} | 评分 {score:.2f} | 置信度 {conf}"
            )
    else:
        lines.append("  没有命中任何笔记")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Praise detection
# ---------------------------------------------------------------------------

_PRAISE_KEYWORDS = {
    "可以", "不错", "nice", "good", "perfect", "很好", "好",
    "厉害", "对了", "没错", "棒", "赞", "牛逼", "挺不错",
    "可以了", "懂了", "明白了", "真棒", "太棒了",
    "完美", "非常好", "真不错", "确实可以", "挺好",
    "ok", "great", "excellent", "awesome", "cool",
    "解决了", "搞定了", "成功了",
}


def _detect_praise_intensity(user_text: str) -> tuple[bool, float]:
    text = user_text.strip().lower()
    tokens = set(re.findall(r'[\w一-鿿]+', text))
    if not tokens:
        return False, 0.0
    if tokens.issubset(_PRAISE_KEYWORDS):
        return True, 0.8
    praise_count = sum(1 for t in tokens if t in _PRAISE_KEYWORDS)
    ratio = praise_count / len(tokens)
    if ratio >= 0.5:
        return True, 0.5 + 0.3 * ratio
    negation = {"不", "没", "不是", "不行", "不好", "错", "不对"}
    if tokens & negation:
        return False, 0.0
    return False, 0.0


def _detect_criticism(user_text: str) -> tuple[bool, float]:
    text = user_text.strip()
    strong_neg = ["不对", "错了", "不好", "不行", "没用", "差", "不是这样",
                  "别", "不要", "不该", "停止", "换一种", "重新"]
    weak_neg = ["太啰嗦", "太复杂", "太简单", "不准确", "不完整", "跑题",
                "没帮助", "不满意", "不是我要的", "再说"]
    score = 0.0
    for kw in strong_neg:
        if kw in text:
            score += 0.3
    for kw in weak_neg:
        if kw in text:
            score += 0.15
    praise_words = {"好", "不错", "有用", "对", "棒", "赞", "厉害", "清楚", "明白"}
    praise_count = sum(1 for w in praise_words if w in text)
    score -= praise_count * 0.1
    score = max(0.0, min(1.0, score))
    return score >= 0.2, score


def _record_last_exchange_as_experience(session: SessionState, praise_text: str, intensity: float):
    prev_user, prev_response = "", ""
    for m in reversed(session.messages):
        if m["role"] == "assistant" and not prev_response:
            prev_response = m["content"]
        elif m["role"] == "user" and prev_response and not prev_user:
            prev_user = m["content"]
            break
    if not prev_user or not prev_response:
        return
    prompt = (
        "你是一个经验提取器。用户刚刚给出了积极反馈，说明上一轮的回答很有帮助。\n\n"
        "用户的问题：\n" + prev_user + "\n\n"
        "你的回答：\n" + prev_response[:1500] + "\n\n"
        f"用户反馈：{praise_text}\n\n"
        "请提取这条经验，输出严格的 JSON（不要其他内容）：\n"
        '{\n  "title": "简短标题（10字内）",\n  "domain": ["领域1"],\n'
        '  "problem": "用户原本的问题是什么",\n  "solution": "回答中的核心方案",\n'
        '  "confidence": <0.0~1.0, 根据反馈强度和回答质量>,\n  "tags": ["标签1", "标签2"]\n}'
    )
    try:
        result = cx.call_llm_with_failover(session.cfg, session.tier, "你只输出 JSON，不回答其他问题。", prompt).strip()
        if result.startswith("```"):
            result = result.split("\n", 1)[1] if "\n" in result else result[3:]
            result = result.rsplit("\n```", 1)[0] if "\n```" in result else result
        data = json.loads(result)
        title = data.get("title", "").strip() or "经验原子"
        domain = data.get("domain", ["未分类"])
        problem = data.get("problem", prev_user[:100])
        solution = data.get("solution", prev_response[:200])
        confidence = data.get("confidence", intensity)
        tags = data.get("tags", [])
        confidence = max(0.3, min(0.95, confidence * 0.7 + intensity * 0.3))
        domain_str = f"domain: [{', '.join(domain)}]"
        tags_str = f"pattern_tag: [{', '.join(tags)}]" if tags else "pattern_tag: [-]"
        body = (
            f"---\ntype: 经验\n{domain_str}\nconfidence: {confidence:.2f}\n"
            f"activation_count: 1\nmood: 正向\nenergy: 中\n"
            f'trigger: "{problem[:100]}"\n{tags_str}\n---\n\n'
            f"# 经验原子: {title}\n\n## 情境\n> {problem}\n\n## 方案\n> {solution}\n\n## 来源\n- 会话反馈：{praise_text}\n"
        )
        slug = cx.slugify(title)[:20] or "experience"
        note_path = cx.write_typed_note("经验", {
            "type": "经验", "domain": domain, "confidence": confidence,
            "activation_count": 1, "mood": "正向", "energy": "中",
            "trigger": problem[:100], "pattern_tag": tags if tags else ["-"],
        }, body, slug, VAULT_DIR)
        session.prefs.prefs["learned_rules"].append({
            "trigger": praise_text, "effect": f"经验={title} (confidence={confidence:.0%})",
            "source": session.session_id,
        })
        session.prefs._save()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# _analyze_feedback / behavior rules
# ---------------------------------------------------------------------------

def _analyze_feedback(session: SessionState, user_text: str, is_praise: bool, intensity: float):
    prev_user, prev_response = "", ""
    for m in reversed(session.messages):
        if m["role"] == "assistant" and not prev_response:
            prev_response = m["content"]
        elif m["role"] == "user" and prev_response and not prev_user:
            prev_user = m["content"]
            break
    if not prev_user or not prev_response:
        return
    sentiment = "赞美" if is_praise else "批评"
    prompt = (
        "你是一个交互分析师。分析用户对上一轮回答的反馈。\n\n"
        f"用户的问题：{prev_user[:500]}\n\n"
        f"你的回答：{prev_response[:800]}\n\n"
        f"用户反馈（{sentiment}，强度{intensity:.1f}）：{user_text[:300]}\n\n"
        "请输出严格 JSON（不要其他内容）：\n"
        '{\n  "what_worked": "这次回答中什么特质被肯定了（留空如果被批评）",\n'
        '  "what_failed": "这次回答中什么特质被否定了（留空如果被赞美）",\n'
        '  "style_adjustment": {"detail_level": 0, "formality": 0, "structure": "", "example_style": ""},\n'
        '  "behavior_rule": {"rule": "", "trigger": ""}\n}\n'
        "注意：\n- style_adjustment: detail_level/formality 填+1或-1; structure/example_style 填新值或留空\n"
        "- behavior_rule: 如果用户给出了明确指令则填写，否则留空"
    )
    try:
        result = cx.call_llm_with_failover(session.cfg, session.tier, "你只输出 JSON，不回答其他问题。", prompt).strip()
        if result.startswith("```"):
            result = result.split("\n", 1)[1] if "\n" in result else result[3:]
            result = result.rsplit("\n```", 1)[0] if "\n```" in result else result
        data = json.loads(result)
        adj = data.get("style_adjustment", {})
        if adj.get("detail_level"):
            current = session.prefs.prefs.get("detail_level", 3)
            session.prefs.prefs["detail_level"] = max(1, min(5, current + adj["detail_level"]))
        if adj.get("formality"):
            current = session.prefs.prefs.get("formality", 3)
            session.prefs.prefs["formality"] = max(1, min(5, current + adj["formality"]))
        if adj.get("structure"):
            session.prefs.prefs["structure"] = adj["structure"]
        if adj.get("example_style"):
            session.prefs.prefs["example_style"] = adj["example_style"]
        session.prefs._save()
        br = data.get("behavior_rule", {})
        if br.get("rule") and br.get("trigger"):
            _write_behavior_rule(br["rule"], br["trigger"], session.session_id, 1.0 if is_praise else 0.8)
    except Exception:
        pass


def _write_behavior_rule(rule: str, trigger: str, source: str, confidence: float = 0.8):
    rules_dir = VAULT_DIR / "元笔记" / "行为规则"
    rules_dir.mkdir(parents=True, exist_ok=True)
    slug = cx.slugify(rule)[:30] or "behavior-rule"
    date_str = date.today().isoformat()
    filename = f"{date_str}-{slug}.md"
    path = rules_dir / filename
    if path.exists():
        path = rules_dir / f"{date_str}-{slug}-{int(datetime.now().timestamp())}.md"
    content = (
        f"---\ntype: 行为规则\ntrigger: \"{trigger[:200]}\"\n"
        f"effect: \"{rule[:200]}\"\nsource: \"{source}\"\n"
        f"confidence: {confidence:.1f}\nactive: true\ndate: {date_str}\n---\n\n"
        f"# 行为规则: {rule[:50]}\n\n## 触发条件\n> {trigger}\n\n## 规则内容\n> {rule}\n\n## 来源\n- {source}\n"
    )
    path.write_text(content, encoding="utf-8")


def _load_behavior_rules(vault_dir: Path = None) -> str:
    if vault_dir is None:
        vault_dir = VAULT_DIR
    rules_dir = vault_dir / "元笔记" / "行为规则"
    if not rules_dir.exists():
        return ""
    rules = sorted(rules_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    parts = []
    for rp in rules[:5]:
        try:
            text = rp.read_text(encoding="utf-8")
            m = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', text, re.DOTALL)
            if not m:
                continue
            fm_text = m.group(1)
            fm = {}
            for line in fm_text.split('\n'):
                if ':' in line:
                    k, v = line.split(':', 1)
                    fm[k.strip()] = v.strip().strip('"')
            if fm.get("active", "true").lower() == "false":
                continue
            rule = fm.get("effect", "")
            trigger = fm.get("trigger", "")
            if rule:
                parts.append(f"- {rule}（触发: {trigger[:60]}）")
        except Exception:
            continue
    if not parts:
        return ""
    return "请遵守以下行为规则：\n" + "\n".join(parts)


# ---------------------------------------------------------------------------
# Session REPL helpers
# ---------------------------------------------------------------------------

def _session_prompt(portrait_text: str = "", log_count: int = 0) -> str:
    """Display prompt, with TAB completion for slash commands."""
    _ = portrait_text  # reserved
    _ = log_count
    try:
        import readline as _rl
    except ImportError:
        try:
            import pyreadline3 as _rl
        except ImportError:
            try:
                import pyreadline as _rl
            except ImportError:
                _rl = None
    if _rl:
        _COMMANDS = ["/exit", "/save", "/status", "/prefs", "/log", "/why",
                     "/observer", "/compress", "/timing", "/model",
                     "/build", "/rebuild", "/scaffold", "/link", "/voice", "/help"]
        def _completer(text, state):
            if text.startswith("/"):
                options = [c for c in _COMMANDS if c.startswith(text)]
                return options[state] if state < len(options) else None
            return None
        _rl.set_completer(_completer)
        _rl.parse_and_bind("tab: complete")
    return input("你 > ").strip()


# ---------------------------------------------------------------------------
# main — REPL loop
# ---------------------------------------------------------------------------

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Cortexia 交互式会话")
    parser.add_argument("--project", "-p", default=None, help="关联项目名")
    args = parser.parse_args()
    session = SessionState(project_name=args.project)

    def _cleanup():
        if hasattr(session, 'messages') and session.messages:
            post_process(session)
            session.messages = []
    atexit.register(_cleanup)

    prefs = session.prefs
    if prefs.prefs.get("learned_rules"):
        print(f"\n[*] 已加载 {len(prefs.prefs['learned_rules'])} 条偏好（来自历史会话）")
        for r in prefs.prefs["learned_rules"][-3:]:
            print(f"   「{r['trigger']}」→ {r['effect']}")
    print()
    print("╔" + "═" * 50 + "╗")
    print("║  Cortexia 交互式会话")
    print("║")
    print("║  [*] 偏好自动学习（跨会话持久）")
    print("║  [压缩] 旧对话自动压缩（避免膨胀）")
    print("║  [学术] 论文搜索 / 摄入 / 新颖性检测")
    print("║  [图谱] 知识图谱 + 可视化")
    print("║  [审稿] 跨模型代码/想法审查")
    print("║")
    print("║  /exit       结束并处理会话")
    print("║  /prefs      查看已学到的偏好")
    print("║  /compress   手动压缩旧对话")
    print("║  /status     查看会话状态")
    print("║  /help       显示完整功能手册")
    if session.project_name:
        print(f"║  项目: {session.project_name}")
    print("╚" + "═" * 50 + "╝")
    print()

    try:
        while True:
            try:
                try:
                    user_input = _session_prompt(session.portrait_text, session.extracted_count)
                except Exception:
                    user_input = input("你 > ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break

            if not user_input:
                continue

            # ---- Voice input ----
            if user_input.strip().lower() in ("/voice", "/v"):
                try:
                    from cortexia_voice import VoiceInput
                    _vi = VoiceInput(model_dir=str(VAULT_DIR / "minimind-o-master" / "model" / "SenseVoiceSmall"))
                    _text = _vi.record_and_transcribe()
                    if _text:
                        print(f"\n  识别: {_text}")
                        user_input = _text
                    else:
                        print("  [voice] 未识别到语音")
                        continue
                except ImportError:
                    print("  [voice] 需要 cortexia_voice.py 和 funasr")
                    continue
                except Exception as e:
                    print(f"{_DIM}  [voice] 错误: {e}{_RST}")
                    continue

            # ---- Internal commands ----
            if user_input.startswith("/"):
                cmd = user_input[1:].lower().split()[0] if user_input[1:] else ""

                if cmd in ("exit", "quit"):
                    break

                elif cmd == "save":
                    print("  [OK] 已保存到:", session.log_file.name)
                    continue

                elif cmd == "status":
                    session.print_status()
                    continue

                elif cmd == "prefs":
                    session.prefs.print_summary()
                    continue

                elif cmd == "log":
                    oplog = getattr(session, '_last_oplog', '')
                    if oplog:
                        print(f"\n{_DIM}--- 操作日志 ---{_RST}")
                        print(oplog)
                    else:
                        print("  (当前会话暂无操作日志)")
                    continue

                elif cmd == "why":
                    if session.last_cloud_result:
                        print(_why_hud(session.last_cloud_result))
                    else:
                        print("  (暂无检索诊断数据)")
                    continue

                elif cmd == "observer":
                    print(_narrative_observer(session))
                    continue

                elif cmd == "compress":
                    session.messages = session.compressor.compress(session.messages, session.exchange_count)
                    continue

                elif cmd == "timing":
                    session.show_timings = not session.show_timings
                    print(f"  [timing] {'开启' if session.show_timings else '关闭'}")
                    continue

                elif cmd == "model":
                    new_model = user_input[6:].strip()
                    if new_model:
                        session.primary_model = new_model
                        print(f"  [模型] 切换为主力模型: {new_model}")
                    else:
                        print(f"  [模型] 当前主力模型: {session.primary_model or '(使用配置默认值)'}")
                    continue

                elif cmd == "build":
                    result = cmd_build(session, VAULT_DIR, session.tier)
                    print(result)
                    continue

                elif cmd == "rebuild":
                    query = user_input[8:].strip()  # /rebuild <项目名>
                    result = cmd_rebuild(VAULT_DIR, query=query, tier=session.tier)
                    print(result)
                    continue

                elif cmd == "scaffold":
                    # /scaffold 项目名 - 描述
                    rest = user_input[9:].strip()
                    name = ""
                    desc = ""
                    if rest:
                        parts = rest.split(" - ", 1)
                        name = parts[0].strip()
                        if len(parts) > 1:
                            desc = parts[1].strip()
                    import cortexia_project_scaffold as sc
                    sc.run_scaffold_session(
                        VAULT_DIR, name, desc, session.tier,
                    )
                    continue

                elif cmd == "link":
                    print("  [link] 自动补互链功能已随旧云团移除，暂不可用")
                    continue

                elif cmd in ("help", "h", "指令", "command", "commands"):
                    print("""\n命令列表:
  /exit          退出并结束会话
  /save          保存当前对话到日志
  /status        查看会话状态
  /prefs         查看学习到的偏好
  /log           查看诊断日志
  /why           查看检索诊断
  /observer      查看观察者叙事
  /compress      手动压缩旧对话
  /timing        开关执行耗时显示
  /model <name>  切换主力模型
  /build          头脑风暴模式：新建项目，解除约束发散思维
  /rebuild <项目>  链尾维护：更新已有项目的三层提取数据
  /scaffold [项目]  项目脚手架：讨论并生成可运行的项目骨架
  /link          自动补互链
  /voice, /v     语音输入
  /help, /h      显示此帮助
                    """)
                    continue

                # Unknown command
                print(f"  未知命令 /{cmd}")
                continue

            # ---- Analyze user input for preferences / signals ----
            prefs_learned = session.prefs.detect_direct(user_input, session.session_id)
            if prefs_learned:
                for f, v in prefs_learned:
                    print(f"{_DIM}  [偏好] {f} → {v}{_RST}")

            # ---- Praise / criticism detection ----
            if session.messages:
                is_praise, intensity = _detect_praise_intensity(user_input)
                if is_praise:
                    _record_last_exchange_as_experience(session, user_input, intensity)
                else:
                    is_criticism, crit_intensity = _detect_criticism(user_input)
                    if is_criticism:
                        _analyze_feedback(session, user_input, False, crit_intensity)

            # ---- Generate response ----
            if session.compressor.should_compress(session.exchange_count):
                session.messages = session.compressor.compress(session.messages, session.exchange_count)

            session.add_message("user", user_input)

            try:
                response, cloud_result = generate_response(session, user_input)
            except Exception as e:
                response = f"抱歉，生成回答时出错: {e}"
                cloud_result = {}

            print(response)
            session.add_message("assistant", response)
            session.last_cloud_result = cloud_result

            # ---- Observer tracking ----
            try:
                analysis = _analyze_turn(session, user_input)
                if analysis.get("preferences"):
                    session.prefs.apply_llm_updates(analysis["preferences"], session.session_id)
                signals = analysis.get("signals", [])
                for s in signals:
                    session.signal_counts[s] = session.signal_counts.get(s, 0) + 1
                if cloud_result:
                    session.observer.track(session.exchange_count, cloud_result, signals)
            except Exception:
                pass

            save_exchange(session, user_input, response)

    except KeyboardInterrupt:
        print("\n\n已中断，正在清理...")
    finally:
        atexit.unregister(_cleanup)
        _cleanup()


if __name__ == "__main__":
    main()
