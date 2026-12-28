#!/usr/bin/env python3
"""cortexia_spark — 火花（Spark）· Cortexia 的创新能力

把原「自迭代创意机」改进为可用模块：随机锁定一个方向 → LLM 产出一批候选构想 →
自评（wow/novelty/feasibility）→ 按分数选优淘汰 → 把上一代精英回灌做变异/杂交 →
循环到「眼前一亮」或达到最大轮数。胜出与全部候选落盘成可回顾的火花库。

相对原型的三处改进：
1. LLM 改走 Cortexia 自己的调度（llm_ops / session_extract._call_llm），不再绑死
   某个 CLI 可执行文件的绝对路径；
2. 方向和观众从配置来（.cortexia/spark.json），可跟用户兴趣/画像对齐，不写死；
3. 火花库持久化 + 去重 + 检索，节拍到期时自动跑一轮并投递一条「新火花」。

与节拍（cortexia_drive_beat）的关系：节拍 live 模式下按 spark.beat.interval_hours
定期在后台跑一轮，结果走 outbox 推送；observe 模式只记「would_spark」不烧钱。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox

DEFAULT_DIRECTIONS = [
    {"key": "research", "name": "研究方向",
     "desc": "材料/物理/计算/数学交叉，可验证的小发现、小模型、可视化模拟，或对旧现象的新解释。"},
    {"key": "tool", "name": "效率工具方向",
     "desc": "解决电脑使用/学习/写作/编程具体痛点的小工具，强调立刻上手、能跑通。"},
    {"key": "language", "name": "语言方向",
     "desc": "语言学习、翻译、写作表达、文字游戏、造词造语言、人机交流方式等与语言有关的创意。"},
    {"key": "systems", "name": "记忆与代理方向",
     "desc": "第二大脑/Agent/本地模型集群的机制创新：记忆、召回、调度、自进化、人机协作。"},
]

DEFAULT_AUDIENCE = (
    "21 岁材料科学大四，自学编程，正在用 Claude Code 开发本地 Agent（Cortexia）和自训练小模型集群；"
    "喜欢具体、能跑通、能当场演示、带一点反直觉的东西；讨厌空泛大词和重基建。"
)

DEFAULT_CONFIG = {
    "enabled": True,
    "rounds": 3,
    "candidates": 4,
    "converge_wow": 9.5,
    "aim": "",
    "tier": "capable",
    "max_keep": 60,
    "directions": DEFAULT_DIRECTIONS,
    "audience": DEFAULT_AUDIENCE,
    "beat": {"enabled": True, "interval_hours": 24, "push": True},
}

SCHEMA = (
    '{"candidates":[{"title":"标题(不超过14字)","one_liner":"一句话是什么",'
    '"pitch":"2-3句话说明核心机制或洞见","demo":"最小可体验原型怎么做(具体技术路径)",'
    '"why_wow":"为什么让人眼前一亮","scores":{"novelty":0到10,"feasibility":0到10,"wow":0到10},'
    '"critic":"最挑剔的批评：最容易在哪翻车"}]}'
)


# ---------------------------------------------------------------------------
# 路径与配置
# ---------------------------------------------------------------------------

def spark_dir(root: str | Path | None = None) -> Path:
    return Path(root or outbox.VAULT_DIR) / ".cortexia" / "spark"


def ideas_path(root: str | Path | None = None) -> Path:
    return spark_dir(root) / "ideas.json"


def state_path(root: str | Path | None = None) -> Path:
    return spark_dir(root) / "state.json"


def config_path(root: str | Path | None = None) -> Path:
    return Path(root or outbox.VAULT_DIR) / ".cortexia" / "spark.json"


def load_config(root: str | Path | None = None) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    p = config_path(root)
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
        except Exception:
            pass
    return cfg


def ensure_config(root: str | Path | None = None) -> Path:
    p = config_path(root)
    if not p.exists():
        outbox.atomic_write_json(p, load_config(root))
    return p


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------

def _default_call_llm(system: str, user: str, tier: str = "capable") -> str:
    try:
        import cortexia_llm_ops as llm_ops
        if llm_ops.enabled():
            text = llm_ops.call_operation("spark.generate", system, user)
            if text:
                return text
    except Exception:
        pass
    try:
        from cortexia_session_extract import _call_llm
        return _call_llm(system, user, tier=tier)
    except Exception:
        return ""


SYSTEM = ("你是一台创意引擎里的「变异 + 评审算子」：产出发散但落地的构想，并诚实地给自己打分，"
          "不虚高、不灌水，批评要指出最可能翻车处。")


# ---------------------------------------------------------------------------
# Prompt 与解析
# ---------------------------------------------------------------------------

def build_prompt(direction: dict, round_no: int, max_rounds: int, history: list,
                 all_titles: list, audience: str, aim: str = "") -> str:
    L = []
    L.append(f"方向（已随机锁定）：{direction['name']} —— {direction['desc']}")
    L.append(f"轮次：第 {round_no} 轮 / 最多 {max_rounds} 轮")
    L.append("历史已用过的标题（不要重复）：" + ("；".join(all_titles) if all_titles else "（无，这是第 1 轮）"))
    if aim:
        L.append("\n【本轮目标升级——必须遵守】\n" + aim)
    L.append(f"\n【观众画像】{audience}")
    L.append("亮眼 = 意外（之前没想到）× 有用或有美感 × 60 秒内能做出可体验原型。")
    L.append("每个构想说清：一句话是什么、最小 demo 怎么做、为什么亮、最容易在哪翻车。\n")
    n = max(2, min(int(4), 4))
    if round_no == 1 or not history:
        L.append(f"本轮是第 1 轮：原创 {n} 个差异尽量大的候选（至少覆盖 3 种子思路），评分要有区分度。")
    else:
        prev = sorted(history[-1]["candidates"], key=lambda c: c["_composite"], reverse=True)
        elites = prev[:2]
        L.append(f"上一代最强（第 {history[-1]['round']} 轮）：")
        for c in elites:
            L.append(f"- 《{c['title']}》(综合 {c['_composite']:.2f}, wow {c['scores']['wow']})：{c['pitch']}  批评：{c['critic']}")
        L.append("以上一代为起点进化：(a) 对最强精英加码变异（保留内核，把最大胆处再推进一步）；"
                 f"(b) 也可杂交或从批评里长出新解。产出 {n} 个整体更强的新候选，评分有区分度、别虚高。")
    L.append("\n只输出一个合法 JSON 对象，不要解释、不要 markdown 代码块。结构：\n" + SCHEMA)
    return "\n".join(L)


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def parse_candidates(raw_text: str) -> list[dict]:
    text = _strip_fences(raw_text)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise ValueError("LLM 输出里找不到 JSON: " + text[:200])
        obj = json.loads(m.group(0))
    cands = obj.get("candidates") or obj.get("items") or []
    if not isinstance(cands, list) or not cands:
        raise ValueError("JSON 里没有 candidates 数组")
    out = []
    for c in cands:
        sc = c.get("scores") or {}

        def num(k, d=5.0):
            try:
                return max(0.0, min(10.0, float(sc.get(k, d))))
            except Exception:
                return d

        nov, fea, wow = num("novelty"), num("feasibility"), num("wow")
        out.append({
            "title": str(c.get("title", "未命名")).strip(),
            "one_liner": str(c.get("one_liner", "")).strip(),
            "pitch": str(c.get("pitch", "")).strip(),
            "demo": str(c.get("demo", "")).strip(),
            "why_wow": str(c.get("why_wow", "")).strip(),
            "scores": {"novelty": nov, "feasibility": fea, "wow": wow},
            "critic": str(c.get("critic", "")).strip(),
            "_composite": round(0.50 * wow + 0.25 * nov + 0.25 * fea, 2),
        })
    return out


# ---------------------------------------------------------------------------
# 库
# ---------------------------------------------------------------------------

def load_ideas(root: str | Path | None = None) -> dict:
    p = ideas_path(root)
    if not p.exists():
        return {"updated_at": "", "ideas": [], "runs": []}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        d.setdefault("ideas", [])
        d.setdefault("runs", [])
        return d
    except Exception:
        return {"updated_at": "", "ideas": [], "runs": []}


def _save_ideas(store: dict, root: str | Path | None, keep: int) -> None:
    store["ideas"] = (store.get("ideas") or [])[-int(keep):]
    store["runs"] = (store.get("runs") or [])[-20:]
    store["updated_at"] = outbox.to_iso(outbox.now_cst())
    outbox.atomic_write_json(ideas_path(root), store)


def _read_state(root: str | Path | None) -> dict:
    p = state_path(root)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"last_run_at": "", "last_title": ""}


def _write_state(state: dict, root: str | Path | None) -> None:
    outbox.atomic_write_json(state_path(root), state)


# ---------------------------------------------------------------------------
# 火花专区（收藏）：用户把感兴趣的火花存下来，便于后续开发
# ---------------------------------------------------------------------------

def saved_path(root: str | Path | None = None) -> Path:
    return spark_dir(root) / "saved.json"


def load_saved(root: str | Path | None = None) -> dict:
    p = saved_path(root)
    if not p.exists():
        return {"version": 1, "updated_at": "", "items": []}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, list):  # 容忍裸数组
            d = {"version": 1, "updated_at": "", "items": d}
        d.setdefault("items", [])
        return d
    except Exception:
        return {"version": 1, "updated_at": "", "items": []}


def _save_saved(store: dict, root: str | Path | None) -> None:
    store["updated_at"] = outbox.to_iso(outbox.now_cst())
    store["items"] = (store.get("items") or [])[:500]
    outbox.atomic_write_json(saved_path(root), store)


def _resolve_idea(ref, root: str | Path | None) -> dict | None:
    """按 id / 标题关键词 / 空（取最新）解析出一条火花。"""
    if isinstance(ref, dict):
        return ref
    ideas = load_ideas(root).get("ideas") or []
    if not ideas:
        return None
    ref = ("" if ref is None else str(ref)).strip()
    if ref.lower() in ("", "latest", "last", "最新"):
        return ideas[-1]
    for it in reversed(ideas):
        if str(it.get("id")) == ref:
            return it
    # 序号（1 = 最新一条，与 --list 倒序展示一致）
    if ref.isdigit():
        newest_first = list(reversed(ideas))
        idx = int(ref)
        if 1 <= idx <= len(newest_first):
            return newest_first[idx - 1]
    low = ref.lower()
    for it in reversed(ideas):
        if low in str(it.get("title", "")).lower() or low in str(it.get("created_at", "")).lower():
            return it
    return None


def save_to_zone(ref=None, root: str | Path | None = None,
                 note: str = "", origin: str = "") -> dict:
    """把一条火花收藏进火花专区。

    ref 可以是 idea dict、id、标题关键词；留空收藏最近一条。
    已收藏过（同 idea_id）不重复存，返回 already=True。
    """
    idea = _resolve_idea(ref, root)
    if not idea:
        return {"ok": False, "error": "没找到对应火花（火花库为空或 ref 不匹配）"}
    store = load_saved(root)
    idea_id = str(idea.get("id") or "")
    for it in store.get("items") or []:
        if idea_id and str(it.get("idea_id")) == idea_id:
            return {"ok": True, "already": True, "item": it}
    entry = {
        "save_id": f"saved_{idea_id or datetime.now().strftime('%Y%m%d_%H%M%S')}",
        "idea_id": idea_id,
        "saved_at": outbox.to_iso(outbox.now_cst()),
        "origin": origin,
        "note": note or "",
        "title": idea.get("title", ""),
        "direction": idea.get("direction", ""),
        "direction_name": idea.get("direction_name", ""),
        "one_liner": idea.get("one_liner", ""),
        "pitch": idea.get("pitch", ""),
        "demo": idea.get("demo", ""),
        "why_wow": idea.get("why_wow", ""),
        "critic": idea.get("critic", ""),
        "scores": idea.get("scores") or {},
        "composite": idea.get("composite"),
        "created_at": idea.get("created_at", ""),
    }
    store.setdefault("items", []).insert(0, entry)
    _save_saved(store, root)
    return {"ok": True, "already": False, "item": entry}


def remove_from_zone(ref: str, root: str | Path | None = None) -> dict:
    """按 save_id 或 idea_id 从火花专区移除。"""
    ref = str(ref or "").strip()
    store = load_saved(root)
    items = store.get("items") or []
    kept = [it for it in items if ref not in (str(it.get("save_id")), str(it.get("idea_id")))]
    if len(kept) == len(items):
        return {"ok": False, "error": "没找到该收藏"}
    store["items"] = kept
    _save_saved(store, root)
    return {"ok": True, "removed": len(items) - len(kept)}


def list_saved(root: str | Path | None = None, limit: int = 100) -> list[dict]:
    return (load_saved(root).get("items") or [])[:limit]


# ---------------------------------------------------------------------------
# 跑一轮
# ---------------------------------------------------------------------------

def run_round(root: str | Path | None = None, direction_key: str = "",
              rounds: int | None = None, candidates: int | None = None,
              aim: str = "", llm=None, now: datetime | None = None,
              spin: bool = False) -> dict:
    cfg = load_config(root)
    llm = llm or _default_call_llm
    dirs = cfg.get("directions") or DEFAULT_DIRECTIONS
    if direction_key:
        direction = next((d for d in dirs if d["key"] == direction_key), None)
        if direction is None:
            raise ValueError(f"未知方向 {direction_key!r}，可选: {[d['key'] for d in dirs]}")
    else:
        direction = dirs[outbox.now_cst().toordinal() % len(dirs)] if not spin else dirs[_rand(len(dirs))]

    max_rounds = int(rounds or cfg.get("rounds", 3))
    converge = float(cfg.get("converge_wow", 9.5))
    aim = aim or cfg.get("aim", "")
    audience = cfg.get("audience") or DEFAULT_AUDIENCE
    tier = cfg.get("tier", "capable")

    store = load_ideas(root)
    seen_titles = [i.get("title", "") for i in store.get("ideas", [])]

    history: list = []
    all_titles: list = list(seen_titles)
    winner = None
    for r in range(1, max_rounds + 1):
        prompt = build_prompt(direction, r, max_rounds, history, all_titles, audience, aim)
        raw = llm(SYSTEM, prompt, tier)
        if not raw:
            raise RuntimeError("LLM 没有返回内容（检查主模型是否可用）")
        cands = parse_candidates(raw)
        cands.sort(key=lambda c: c["_composite"], reverse=True)
        history.append({"round": r, "candidates": cands, "best": cands[0]["title"],
                        "best_score": cands[0]["_composite"]})
        for c in cands:
            all_titles.append(c["title"])
        top = cands[0]
        winner = top
        if top["scores"]["wow"] >= converge:
            break

    now = outbox.as_cst(now) or outbox.now_cst()
    ts = outbox.to_iso(now)
    store = load_ideas(root)
    best_overall = max((h["candidates"][0] for h in history), key=lambda c: c["_composite"])
    idea_id = f"spark_{now.strftime('%Y%m%d_%H%M%S')}"
    record = {
        "id": idea_id, "created_at": ts, "direction": direction["key"], "direction_name": direction["name"],
        "title": best_overall["title"], "one_liner": best_overall["one_liner"], "pitch": best_overall["pitch"],
        "demo": best_overall["demo"], "why_wow": best_overall["why_wow"], "critic": best_overall["critic"],
        "scores": best_overall["scores"], "composite": best_overall["_composite"],
        "rounds": len(history),
    }
    store["ideas"].append(record)
    store["runs"].append({"id": idea_id, "at": ts, "direction": direction["key"],
                          "rounds": len(history), "winner": best_overall["title"],
                          "score": best_overall["_composite"]})
    _save_ideas(store, root, int(cfg.get("max_keep", 60)))
    state = _read_state(root)
    state["last_run_at"] = ts
    state["last_title"] = best_overall["title"]
    _write_state(state, root)

    return {"idea": record, "direction": direction["name"],
            "rounds": history, "winner": best_overall, "converged": winner["scores"]["wow"] >= converge}


def _rand(n: int) -> int:
    try:
        import random
        return random.SystemRandom().randrange(n)
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# 节拍集成
# ---------------------------------------------------------------------------

def should_run(now: datetime | None = None, root: str | Path | None = None, cfg: dict | None = None) -> bool:
    cfg = cfg or load_config(root)
    beat = cfg.get("beat") or {}
    if not cfg.get("enabled", True) or not beat.get("enabled", True):
        return False
    now = outbox.as_cst(now) or outbox.now_cst()
    last = outbox.parse_iso(_read_state(root).get("last_run_at", ""))
    interval = timedelta(hours=float(beat.get("interval_hours", 24)))
    return last is None or now - last >= interval


def run_and_push(root: str | Path | None = None, now: datetime | None = None) -> dict:
    """节拍后台用：跑一轮火花并把胜出构想入 outbox。"""
    cfg = load_config(root)
    try:
        res = run_round(root=root, now=now, spin=True)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    idea = res["idea"]
    item = None
    if (cfg.get("beat") or {}).get("push", True):
        body = format_idea_markdown(idea)
        try:
            item = outbox.enqueue("spark", f"spark:{idea['id']}", f"火花 · {idea['title']}", body,
                                 priority="low", root=root, now=now,
                                 data={"idea_id": idea.get("id")})
        except Exception:
            item = None
    return {"idea": idea, "outbox_id": (item or {}).get("id")}


def format_idea(idea: dict) -> str:
    sc = idea.get("scores") or {}
    return "\n".join([
        f"方向：{idea.get('direction_name') or idea.get('direction')}",
        f"一句话：{idea.get('one_liner')}",
        f"机制：{idea.get('pitch')}",
        f"最小 demo：{idea.get('demo')}",
        f"亮眼点：{idea.get('why_wow')}",
        f"最容易翻车：{idea.get('critic')}",
        f"评分：wow {sc.get('wow')} / 新 {sc.get('novelty')} / 可行 {sc.get('feasibility')}（综合 {idea.get('composite')}）",
    ])


def format_idea_markdown(idea: dict) -> str:
    """用于推送/展示的 markdown：带标题、字段分行、段落留空行，企业微信能正确换行。"""
    sc = idea.get("scores") or {}
    direction = idea.get("direction_name") or idea.get("direction") or ""
    lines = [f"**火花 · {idea.get('title') or '未命名'}**", ""]
    lines.append(f"**方向**：{direction}　**综合**：{idea.get('composite')}"
                 f"（wow {sc.get('wow')} / 新 {sc.get('novelty')} / 可行 {sc.get('feasibility')}）")
    for label, key in (("一句话", "one_liner"), ("机制", "pitch"),
                       ("最小 demo", "demo"), ("亮眼点", "why_wow"),
                       ("最容易翻车", "critic")):
        val = str(idea.get(key) or "").strip()
        if val:
            lines.append("")
            lines.append(f"**{label}**：{val}")
    return "\n".join(lines).strip()


def list_ideas(root: str | Path | None = None, limit: int = 10) -> list[dict]:
    ideas = load_ideas(root).get("ideas") or []
    return list(reversed(ideas))[:limit]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    import argparse
    ap = argparse.ArgumentParser(description="火花 · 创新能力")
    ap.add_argument("--direction", default="", help="research/tool/language/systems，留空随机")
    ap.add_argument("--rounds", type=int, default=0)
    ap.add_argument("--aim", default="")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--spin", action="store_true", help="随机锁定方向")
    ap.add_argument("--saved", action="store_true", help="查看火花专区（已收藏）")
    ap.add_argument("--save", nargs="?", const="latest", default=None,
                    help="把某条火花收藏进火花专区：序号/标题/id/时间，默认最新一条")
    ap.add_argument("--note", default="", help="收藏备注")
    ap.add_argument("--unsave", default=None, metavar="REF", help="从火花专区移除")
    args = ap.parse_args()
    if args.list:
        for i in list_ideas(limit=20):
            print(f"[{i.get('created_at')}] {i.get('title')}  ({i.get('composite')}) — {i.get('one_liner')}")
        return
    if args.saved:
        items = list_saved(limit=50)
        if not items:
            print("火花专区：空")
        for it in items:
            note = f"  备注：{it['note']}" if it.get("note") else ""
            print(f"[{it.get('saved_at')}] {it.get('title')}  ({it.get('composite')}) — {it.get('one_liner')}{note}")
        return
    if args.unsave:
        res = remove_from_zone(args.unsave)
        print("已移除" if res.get("removed") else "没找到要移除的火花", res.get("title") or "")
        return
    if args.save is not None:
        res = save_to_zone(args.save, note=args.note, origin="cli")
        if res.get("ok"):
            print(("已收藏" if not res.get("already") else "已在专区") + "：",
                  res.get("item", {}).get("title"))
        else:
            print("收藏失败：", res.get("error"))
        return
    res = run_round(direction_key=args.direction, rounds=args.rounds or None,
                    aim=args.aim, spin=args.spin or not args.direction)
    print("方向:", res["direction"], "轮次:", res["idea"]["rounds"])
    print(format_idea(res["idea"]))


if __name__ == "__main__":
    main()
