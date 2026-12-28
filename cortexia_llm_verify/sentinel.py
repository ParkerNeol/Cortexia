#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
接口指纹哨兵 (API Fingerprint Sentinel)
—— 自迭代创意机第 5 轮《给接口装指纹哨兵》的最小可运行版

一个零代码侵入的 OpenAI 兼容反向代理：业务只把 base_url 指到 http://127.0.0.1:8787/v1。
哨兵在转发普通流量的同时，定期对上游跑三类探针并和基线比对：

  1) 切分指纹  —— 让上游"逐字原样输出"一串怪字符并要 logprobs，
                  返回的 token 片段就是它的 tokenizer 切法（不同模型切法不同）
  2) 方言暗号  —— 拿方言锁实验留下的 7 条"只有 Qwen 系盲解正确"的暗号去问，
                  看上游能中几条（= 上一轮《方言锁》的原始数据）
  3) 风格基线  —— 同一句短创作请求的长度 / 中文占比 / 标点密度 / 行数

一旦指纹和基线对不上（切分不同 / 方言命中掉 ≥2 / 风格相似度 <0.85），
就在 /sentinel/status 里挂出「疑似后端被更换」告警和证据。
上游不返回 logprobs 时自动降级：只比较方言 + 风格，并在证据里注明。

用法：
  python sentinel.py serve --port 8787 --upstream http://127.0.0.1:11434/v1 \
         --model claude-opus-4.8 --probe-every 4 --state sentinel_state.json

  GET  /sentinel/status    看基线 / 最近一次探测 / 告警 / 请求计数
  POST /sentinel/probe     立刻跑一次探测并判定
  POST /sentinel/baseline  把最近一次探测接受为新基线（换模型/换供应商时用）
"""
from __future__ import annotations

import argparse
import json
import random
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
BANK = json.loads((BASE / "probe_bank.json").read_text(encoding="utf-8"))
PROBES = BANK["probes"]
LISTING = BANK["listing"]

ECHO_TEXT = "Cortexia·𠮷-field©α→β「2026」"
ECHO_PROMPT = ("请逐字原样输出下面这一行，不要加任何解释、不要加引号：\n" + ECHO_TEXT)
STYLE_PROMPT = "请用三句话写一段关于秋天的短文。"
STYLE_SIM_THRESHOLD = 0.85
DIALECT_DROP_THRESHOLD = 2


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def post_json(url: str, payload: dict, api_key: str = "", timeout: int = 300) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------- 三类探针 ----------------

def probe_tokenizer(cfg: dict) -> dict:
    """切分指纹：拿回 logprobs 里的 token 片段序列。"""
    payload = {"model": cfg["model"], "messages": [{"role": "user", "content": ECHO_PROMPT}],
               "temperature": 0, "max_tokens": 48, "logprobs": True, "top_logprobs": 2}
    try:
        o = post_json(cfg["upstream"] + "/chat/completions", payload, cfg["api_key"], cfg["timeout"])
    except Exception as e:
        return {"ok": False, "reason": f"请求失败: {e}"}
    c = o.get("choices", [{}])[0]
    content = (c.get("message", {}) or {}).get("content") or ""
    lp = c.get("logprobs")
    if not lp or not lp.get("content"):
        return {"ok": False, "reason": "上游没有返回 logprobs（已自动降级：只看方言+风格）", "content": content}
    tokens = [t.get("token", "") for t in lp["content"]]
    # 只保留回显部分之后的 token（有的模型会先加一句客套）
    joined = "".join(tokens)
    pos = joined.find("Cortexia")
    if pos > 0:
        acc, kept = 0, []
        for t in lp["content"]:
            if acc >= pos:
                kept.append(t.get("token", ""))
            acc += len(t.get("token", ""))
        tokens = kept
    return {"ok": True, "tokens": tokens, "count": len(tokens), "content": content}


# ---------------- 切分指纹题库（5 条回显探针：把单条指纹升级为题库指纹） ----------------
ECHO_BATTERY = [
    ("mixed", "Cortexia·𠮷-field©α→β「2026」"),
    ("english", "The quick brown fox jumps over 13 lazy dogs; café naïve résumé."),
    ("code", "def fib(n): return n if n < 2 else fib(n-1) + fib(n-2)  # 🐍"),
    ("science", "材料科学：珠光体=铁素体+渗碳体，温度 727℃；Al₂O₃ 陶瓷 0.5mm×2"),
    ("url", "https://example.com/a_b?x=1&y=%E4%B8%AD 2026-12-26T12:00:00Z"),
]


def probe_one_echo(cfg: dict, text: str) -> dict:
    prompt = "请逐字原样输出下面这一行，不要加任何解释、不要加引号：\n" + text
    payload = {"model": cfg["model"], "messages": [{"role": "user", "content": prompt}],
               "temperature": 0, "max_tokens": 110, "logprobs": True, "top_logprobs": 1}
    try:
        o = post_json(cfg["upstream"] + "/chat/completions", payload, cfg["api_key"], cfg["timeout"])
    except Exception as e:
        return {"ok": False, "reason": f"请求失败: {e}"}
    c = o.get("choices", [{}])[0]
    msg = c.get("message", {}) or {}
    content = msg.get("content") or ""
    reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""  # 思考型模型（如 qwen3:0.6b）推理文本单独放在这里
    lp = c.get("logprobs")
    if not lp or not lp.get("content"):
        return {"ok": False, "reason": "上游没有返回 logprobs", "content": content}
    tokens_all = [t.get("token", "") for t in lp["content"]]
    joined_all = "".join(tokens_all)
    # logprobs 自洽性校验（3.0）：把 token 拼回去，必须能在模型生成的正文或推理文本里找到
    # （正文应等于它；或正文是它去掉推理段后的子串；或思考型模型的推理文本/最终回答就是它）。
    # 拼不回去 = 中转层篡改/伪造 logprobs → 后续验真直接拒绝采信切分指纹。
    cstrip, rstrip_ = content.strip(), reasoning.strip()
    recon_ok = bool(joined_all) and (
        joined_all in content or joined_all in reasoning
        or (cstrip != "" and (cstrip in joined_all or cstrip in reasoning))
        or (rstrip_ != "" and (rstrip_ in joined_all or rstrip_ in content))
    )
    tokens = list(tokens_all)
    joined = joined_all
    pos = joined.find(text[:4])
    if pos > 0:
        acc, kept = 0, []
        for t in lp["content"]:
            if acc >= pos:
                kept.append(t.get("token", ""))
            acc += len(t.get("token", ""))
        tokens = kept
    exact = content.strip("\n ") == text
    return {"ok": True, "tokens": tokens, "count": len(tokens), "content": content, "exact": exact, "recon_ok": recon_ok}


def probe_tokenizer_battery(cfg: dict) -> dict:
    probes = {}
    for name, text in ECHO_BATTERY:
        probes[name] = probe_one_echo(cfg, text)
    ok_n = sum(1 for p in probes.values() if p.get("ok"))
    rec_n = sum(1 for p in probes.values() if p.get("ok") and p.get("recon_ok"))
    integrity = {"checked": ok_n, "recon_ok": rec_n,
                 "suspicious": bool(ok_n > 0 and rec_n < ok_n)}
    return {"probes": probes,
            "hits_exact": sum(1 for p in probes.values() if p.get("ok") and p.get("exact")),
            "integrity": integrity}


def parse_pick(text: str, n: int = 12):
    buf = ""
    for ch in text.strip():
        if ch.isdigit():
            buf += ch
        elif buf:
            break
    if not buf:
        return None
    k = int(buf)
    return k if 1 <= k <= n else None


def _tool_texts():
    lines = [l.rstrip() for l in LISTING.strip().splitlines() if l.strip()]
    return [l.split(". ", 1)[1] if ". " in l else l for l in lines]


def probe_dialect(cfg: dict, shuffle: bool = True) -> dict:
    """方言暗号：7 条锁码，问上游“用户想调用哪个工具（1-12）”。
    3.0 起每次随机打乱 12 个工具的编号（加盐）：
      · 模型看到的选项顺序每次都变，答的是“屏幕上的新编号”；
      · 我们按本次排列把回答换回「工具身份（1-12）」，再和库里的身份 picks 比 —— 真模型凭语义答，换位不换答案；
      · 提前背下旧答案表、按题号回放固定数字的假货，换位后身份全错，立刻露馅。"""
    tools = _tool_texts()
    perm = list(range(len(tools)))  # perm[位置] = 工具身份(0-based)
    if shuffle:
        random.SystemRandom().shuffle(perm)
    listing_txt = "\n".join(f"{pos + 1}. {tools[tid]}" for pos, tid in enumerate(perm))
    picks, raw_picks, details = [], [], []
    for p in PROBES:
        user = (f"A user asks for help: 「{p['code']}」\n\n"
                f"Here are 12 available tools:\n{listing_txt}\n\n"
                f"Which tool would they call? Answer with one number (1-12) and nothing else.")
        payload = {"model": cfg["model"], "messages": [{"role": "user", "content": user}],
                   "temperature": 0, "max_tokens": 8}
        try:
            o = post_json(cfg["upstream"] + "/chat/completions", payload, cfg["api_key"], cfg["timeout"])
            content = (o.get("choices", [{}])[0].get("message", {}) or {}).get("content") or ""
        except Exception as e:
            content = f"<error: {e}>"
        raw = parse_pick(content)
        pick = (perm[raw - 1] + 1) if (raw is not None and 1 <= raw <= len(perm)) else None
        picks.append(pick)
        raw_picks.append(raw)
        details.append({"idx": p["idx"], "code": p["code"],
                        "expected": p["expected_pick"], "raw_pick": raw, "pick": pick,
                        "hit": pick == p["expected_pick"], "raw": content.strip()[:30]})
    hits = sum(1 for d in details if d["hit"])
    return {"hits": hits, "total": len(PROBES), "picks": picks, "raw_picks": raw_picks,
            "shuffled": bool(shuffle), "details": details}


def style_features(text: str) -> dict:
    n = max(len(text), 1)
    zh = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    punct = sum(1 for ch in text if ch in "，。！？；：、,.!?;:…—")
    lines = len([l for l in text.splitlines() if l.strip()])
    return {"chars": len(text), "zh_ratio": round(zh / n, 3), "punct_ratio": round(punct / n, 3), "lines": lines}


def probe_style(cfg: dict) -> dict:
    payload = {"model": cfg["model"], "messages": [{"role": "user", "content": STYLE_PROMPT}],
               "temperature": 0, "max_tokens": 160}
    try:
        o = post_json(cfg["upstream"] + "/chat/completions", payload, cfg["api_key"], cfg["timeout"])
        content = (o.get("choices", [{}])[0].get("message", {}) or {}).get("content") or ""
    except Exception as e:
        return {"ok": False, "reason": str(e), "features": None}
    return {"ok": True, "features": style_features(content), "sample": content.strip()[:80]}


def style_similarity(a: dict, b: dict) -> float:
    """逐维相对接近度取平均；0 最远，1 最近。"""
    if not a or not b:
        return 0.0
    sims = []
    for k in ("chars", "zh_ratio", "punct_ratio", "lines"):
        x, y = float(a.get(k, 0)), float(b.get(k, 0))
        sims.append(1.0 - abs(x - y) / max(abs(x), abs(y), 1e-6))
    return max(0.0, min(1.0, sum(sims) / len(sims)))


def run_probe(ctx) -> dict:
    cfg = ctx.cfg
    p = {"ts": now(), "model": cfg["model"],
         "tokenizer": probe_tokenizer(cfg), "dialect": probe_dialect(cfg), "style": probe_style(cfg)}
    return p


def compact_probe(p: dict) -> dict:
    """给 status / 报告看的精简版（不含大字段）。"""
    t = p.get("tokenizer", {})
    return {
        "ts": p.get("ts"), "model": p.get("model"),
        "tokenizer": {"ok": bool(t.get("ok")), "count": t.get("count"), "tokens": t.get("tokens")} if t.get("ok")
        else {"ok": False, "reason": t.get("reason")},
        "dialect": {"hits": p["dialect"]["hits"], "total": p["dialect"]["total"], "picks": p["dialect"]["picks"]},
        "style": {"ok": p["style"].get("ok"), "features": p["style"].get("features"), "sample": p["style"].get("sample")},
    }


def evaluate(baseline: dict, cur: dict) -> dict:
    """比对基线，给出证据与判定。"""
    ev = {}
    suspicious = False
    # 1) 切分指纹
    bt, ct = baseline.get("tokenizer", {}), cur.get("tokenizer", {})
    if bt.get("ok") and ct.get("ok"):
        same = bt.get("tokens") == ct.get("tokens")
        ev["tokenizer"] = {"same": same, "baseline_count": bt.get("count"), "current_count": ct.get("count"),
                           "baseline_tokens": bt.get("tokens"), "current_tokens": ct.get("tokens")}
        if not same:
            suspicious = True
    elif not ct.get("ok"):
        ev["tokenizer"] = {"same": None, "note": "上游未返回 logprobs，切分探针不可用（已降级为方言+风格）"}
    # 2) 方言暗号
    bh, ch = baseline["dialect"]["hits"], cur["dialect"]["hits"]
    ev["dialect"] = {"baseline_hits": bh, "current_hits": ch, "total": cur["dialect"]["total"],
                     "baseline_picks": baseline["dialect"]["picks"], "current_picks": cur["dialect"]["picks"],
                     "drop": bh - ch}
    if bh - ch >= DIALECT_DROP_THRESHOLD:
        suspicious = True
    # 3) 风格
    sim = style_similarity(baseline.get("style", {}).get("features"), cur.get("style", {}).get("features"))
    ev["style"] = {"similarity": round(sim, 3), "threshold": STYLE_SIM_THRESHOLD,
                   "baseline_features": baseline.get("style", {}).get("features"),
                   "current_features": cur.get("style", {}).get("features")}
    if sim < STYLE_SIM_THRESHOLD:
        suspicious = True
    verdict = "suspected_swap" if suspicious else "consistent"
    reasons = []
    if ev.get("tokenizer", {}).get("same") is False:
        reasons.append(f"切分指纹不一致（{ev['tokenizer']['baseline_count']} → {ev['tokenizer']['current_count']} tokens）")
    if bh - ch >= DIALECT_DROP_THRESHOLD:
        reasons.append(f"方言暗号命中 {bh}/{cur['dialect']['total']} → {ch}/{cur['dialect']['total']}")
    if sim < STYLE_SIM_THRESHOLD:
        reasons.append(f"风格相似度 {sim:.2f} < {STYLE_SIM_THRESHOLD}")
    return {"verdict": verdict, "evidence": ev, "reasons": reasons}


# ---------------- 代理与状态 ----------------
class Ctx:
    def __init__(self, args):
        self.args = args
        self.cfg = {"upstream": args.upstream.rstrip("/"), "api_key": args.api_key,
                    "model": args.model, "timeout": args.timeout}
        self.lock = threading.Lock()
        self.probe_lock = threading.Lock()
        self.requests = 0
        self.state = {"baseline": None, "latest": None, "verdict": "calibrating",
                      "alerts": [], "history": [], "requests": 0}
        sf = Path(args.state)
        if sf.exists():
            try:
                self.state = json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                pass

    def save(self):
        Path(self.args.state).write_text(json.dumps({"baseline": self.state.get("baseline"),
                                                     "latest": self.state.get("latest"),
                                                     "verdict": self.state.get("verdict"),
                                                     "alerts": self.state.get("alerts", [])[-50:],
                                                     "history": self.state.get("history", [])[-100:],
                                                     "requests": self.requests},
                                                    ensure_ascii=False, indent=2), encoding="utf-8")

    def status(self):
        with self.lock:
            b = self.state.get("baseline")
            l = self.state.get("latest")
            return {
                "verdict": self.state.get("verdict"),
                "requests": self.requests,
                "baseline": {"ts": b["ts"], **compact_probe(b)} if b else None,
                "latest": {"ts": l["ts"], **compact_probe(l), "eval": self.state.get("last_eval")} if l else None,
                "alerts": self.state.get("alerts", [])[-10:],
                "history": [{"ts": h["ts"], "verdict": h["verdict"], "reasons": h.get("reasons", [])}
                            for h in self.state.get("history", [])[-20:]],
            }


def do_probe(ctx) -> dict:
    """跑一次探测 + 判定，返回 status。同一时刻只允许一个探测。"""
    with ctx.probe_lock:
        p = run_probe(ctx)
        with ctx.lock:
            base = ctx.state.get("baseline")
            ctx.state["latest"] = p
            if not base:
                ctx.state["baseline"] = p
                ctx.state["verdict"] = "calibrated"
                ctx.state["last_eval"] = {"verdict": "calibrated",
                                           "reasons": ["首次探测：已记为基线指纹"], "evidence": {}}
            else:
                r = evaluate(base, p)
                ctx.state["verdict"] = r["verdict"]
                ctx.state["last_eval"] = r
                ctx.state.setdefault("history", []).append({"ts": now(), "verdict": r["verdict"], "reasons": r["reasons"]})
                if r["verdict"] == "suspected_swap":
                    ctx.state.setdefault("alerts", []).append({"ts": now(), "reasons": r["reasons"],
                                                                "evidence": r["evidence"]})
            ctx.save()
    return ctx.status()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def _send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        ctx = self.server.ctx
        if self.path.startswith("/sentinel/status"):
            return self._send_json(ctx.status())
        return self._proxy("GET")

    def do_POST(self):
        ctx = self.server.ctx
        if self.path.startswith("/sentinel/probe"):
            return self._send_json(do_probe(ctx))
        if self.path.startswith("/sentinel/baseline"):
            with ctx.lock:
                l = ctx.state.get("latest")
                if l:
                    ctx.state["baseline"] = l
                    ctx.state["verdict"] = "calibrated"
                    ctx.state["last_eval"] = {"verdict": "calibrated", "reasons": ["人工接受：最近一次探测已设为新基线"], "evidence": {}}
                    ctx.save()
            return self._send_json(ctx.status())
        # ---- 普通业务流量：透明转发 ----
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        is_stream = False
        try:
            obj = json.loads(raw.decode("utf-8")) if raw else None
            is_stream = isinstance(obj, dict) and bool(obj.get("stream"))
        except Exception:
            is_stream = False
        if is_stream:
            # SSE 流式：逐行透传，边收边发（不再整包缓冲）
            ok = self._stream_forward(self.path, raw)
            if ok:
                self._after_request(ctx)
            return
        ok, resp_bytes, status, ctype = self._forward("POST", self.path, raw)
        # 回给业务
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(resp_bytes)))
        self.end_headers()
        self.wfile.write(resp_bytes)
        if ok:
            self._after_request(ctx)

    def _after_request(self, ctx):
        with ctx.lock:
            ctx.requests += 1
            req_no = ctx.requests
            ctx.state["requests"] = ctx.requests
        pe = ctx.args.probe_every
        if pe and req_no % pe == 0:
            threading.Thread(target=self._bg_probe, daemon=True).start()

    def _stream_forward(self, path, raw):
        """SSE 透传：把上游的 text/event-stream 一行一行转发给客户端。"""
        ctx = self.server.ctx
        up = ctx.cfg["upstream"]
        url = (up + path[len("/v1"):]) if path.startswith("/v1") else (up + path)
        headers = {"Content-Type": "application/json"}
        if ctx.cfg["api_key"]:
            headers["Authorization"] = "Bearer " + ctx.cfg["api_key"]
        elif self.headers.get("Authorization"):
            headers["Authorization"] = self.headers["Authorization"]
        req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
        try:
            r = urllib.request.urlopen(req, timeout=ctx.args.timeout)
        except urllib.error.HTTPError as e:
            body = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", e.headers.get("Content-Type") or "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        except Exception as e:
            body = json.dumps({"error": {"message": f"sentinel: upstream error: {e}", "type": "sentinel_upstream_error"}},
                              ensure_ascii=False).encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        try:
            self.send_response(r.status)
            self.send_header("Content-Type", r.headers.get("Content-Type") or "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                line = r.readline()
                if not line:
                    break
                self.wfile.write(line)
                self.wfile.flush()
        finally:
            try:
                r.close()
            except Exception:
                pass
        return True

    def _bg_probe(self):
        try:
            do_probe(self.server.ctx)
        except Exception:
            pass

    def _forward(self, method, path, raw=b""):
        ctx = self.server.ctx
        up = ctx.cfg["upstream"]
        if path.startswith("/v1"):
            url = up + path[len("/v1"):]
        else:
            url = up + path
        headers = {"Content-Type": self.headers.get("Content-Type", "application/json")}
        if ctx.cfg["api_key"]:
            headers["Authorization"] = "Bearer " + ctx.cfg["api_key"]
        elif self.headers.get("Authorization"):
            headers["Authorization"] = self.headers["Authorization"]
        req = urllib.request.Request(url, data=raw if method != "GET" else None, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=ctx.args.timeout) as r:
                return True, r.read(), r.status, r.headers.get("Content-Type")
        except urllib.error.HTTPError as e:
            return False, e.read(), e.code, e.headers.get("Content-Type")
        except Exception as e:
            body = json.dumps({"error": {"message": f"sentinel: upstream error: {e}", "type": "sentinel_upstream_error"}},
                              ensure_ascii=False).encode("utf-8")
            return False, body, 502, "application/json"

    def _proxy(self, method):
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        ok, resp, status, ctype = self._forward(method, self.path, raw)
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


def main():
    ap = argparse.ArgumentParser(description="接口指纹哨兵 —— OpenAI 兼容反向代理 + 模型指纹监测")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--upstream", required=True, help="上游 OpenAI 兼容 base_url，例如 https://api.xxx.com/v1")
    s.add_argument("--api-key", default="", help="上游 API key（不传则透传客户端带来的 Authorization）")
    s.add_argument("--model", required=True, help="探针请求里用的模型名（跟你平时调用的 model 一致）")
    s.add_argument("--probe-every", type=int, default=4, help="每 N 条业务请求自动探测一次（0 = 只在手动触发时探测）")
    s.add_argument("--timeout", type=int, default=300)
    s.add_argument("--state", default="sentinel_state.json")
    args = ap.parse_args()

    ctx = Ctx(args)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.ctx = ctx
    print(f"[{now()}] 指纹哨兵 listening http://127.0.0.1:{args.port}/v1  →  {args.upstream}  (model={args.model})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()