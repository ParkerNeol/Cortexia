#!/usr/bin/env python3
"""pcb_route_bench —— 离线重放 STM32 板子，测布线器 A* 吞吐 / 判负延迟 / 整板耗时。

用法：
    python eval/pcb_route_bench.py                 # 默认跑 1 次，写 eval/pcb_route_report.json
    python eval/pcb_route_bench.py --runs 3        # P50 / P95 需要多次
    python eval/pcb_route_bench.py --clear-existing  # 走线过孔全拆后重布（不含既有铜皮障碍）
    python eval/pcb_route_bench.py --node-budget 60000 --net-budget 200000
    python eval/pcb_route_bench.py --print-nets     # 终端打印每个网络 expanded / 耗时

板子数据直接读 `.cortexia/pcb_incremental/state_*.json` 的 baseline.state（不连 EDA）。
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cortexia_pcb_router as pcb  # noqa: E402

STATE_DIR = ROOT / ".cortexia" / "pcb_incremental"
DEFAULT_REPORT = ROOT / "eval" / "pcb_route_report.json"


def _pick_state(path: str | None):
    if path:
        p = Path(path)
        return p, json.loads(p.read_text(encoding="utf-8"))
    best = None
    for p in sorted(STATE_DIR.glob("state_*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        st = (d.get("baseline") or {}).get("state") or {}
        board = st.get("board") or {}
        try:
            bw = float(board.get("maxX", 0)) - float(board.get("minX", 0))
            bh = float(board.get("maxY", 0)) - float(board.get("minY", 0))
        except (TypeError, ValueError):
            continue
        nets = {p.get("net") for c in st.get("components") or []
                for p in c.get("pads") or []
                if p.get("net") and p.get("net") != "GND"}
        score = (1 if "5V" in nets else 0, len(st.get("lines") or []), bw * bh)
        if best is None or score > best[0]:
            best = (score, p, d)
    if best is None:
        raise SystemExit("没有找到可用的 PCB 快照（.cortexia/pcb_incremental/state_*.json）")
    return best[1], best[2]


def _keepouts(st: dict):
    kos = []
    for comp in st.get("components") or []:
        des = comp.get("designator")
        if des == "X1":
            bb = comp.get("bbox") or {}
            if bb:
                kos.append({"box": [bb["minX"] - 40, bb["minY"] - 40,
                                    bb["maxX"] + 40, bb["maxY"] + 40]})
        if pcb._is_inductor(des or ""):
            body = pcb._inductor_body_rect(comp)
            kos.append({"box": [body["minX"], body["minY"], body["maxX"], body["maxY"]],
                        "all_nets": True})
    for fe in (st.get("cutouts") or []) + (st.get("holes") or []):
        bb = fe.get("bbox")
        if bb:
            kos.append({"box": [bb["minX"], bb["minY"], bb["maxX"], bb["maxY"]],
                        "all_nets": True})
    return kos


def _bench_opts(st: dict, args, progress):
    data = {k: st.get(k) for k in ("components", "lines", "vias", "silk")}
    data["holes"] = st.get("holes") or []
    data["cutouts"] = st.get("cutouts") or []
    opts = {
        "box": st["board"],
        "keepouts": _keepouts(st),
        "silk_boxes": [s["bbox"] for s in (st.get("silk") or []) if s.get("bbox")],
        "keep_existing": not args.clear_existing,
        "skip_nets": ("GND",),
        "nets": None,
        "progress": progress,
    }
    if args.nodes is not None:
        opts["node_budget"] = args.nodes
    if args.net_budget is not None:
        opts["net_budget"] = args.net_budget
    if args.deadline:
        opts["deadline_at"] = time.time() + args.deadline
    if args.clear_existing:
        data["lines"] = []
        data["vias"] = []
    return data, opts


def _run_once(st: dict, args):
    per_net: dict[str, dict] = {}
    active = {"net": None, "t0": None}
    events_count = {"n": 0}

    def close(now, completed=None):
        net = active["net"]
        if net and active["t0"] is not None:
            rec = per_net.setdefault(net, _net_rec(net))
            rec["elapsed_s"] += now - active["t0"]
            if completed == net:
                rec["completed"] = True
        active["net"] = None
        active["t0"] = None

    def on_progress(ev):
        now = time.perf_counter()
        events_count["n"] += 1
        detail = ev.get("detail") or {}
        msg = str(ev.get("message") or "")
        net = detail.get("net") or active["net"]
        if net and (active["net"] != net or msg.startswith("开始布线")
                    or msg.startswith("重试布线")):
            close(now)
            active["net"] = net
            active["t0"] = now
        if not net:
            return
        rec = per_net.setdefault(net, _net_rec(net))
        try:
            rec["expanded"] = max(rec["expanded"], int(detail.get("expanded") or 0))
        except (TypeError, ValueError):
            pass
        if detail.get("budget") is not None:
            rec["budget"] = int(detail["budget"])
        rec["events"] += 1
        if "完成" in msg:
            rec["reason"] = str(detail.get("reason") or "")
            rec["ok"] = detail.get("ok")
            rec["edges"] = (len(rec.get("_routes", [])) if rec.get("_routes") else None)
            rec["retried"] = bool(rec.get("retried") or "重试" in msg)
            close(now, completed=net)

    data, opts = _bench_opts(st, args, on_progress)
    t0 = time.perf_counter()
    segs, vias, stats, pads, box = pcb._build_router(data, opts)
    elapsed = time.perf_counter() - t0
    close(time.perf_counter())

    # 用 stats 兜底补全 reason / edges（progress 里已给 ok / reason）
    for name, s in stats.items():
        rec = per_net.setdefault(name, _net_rec(name))
        rec["ok"] = bool(s.get("ok"))
        rec["edges"] = int(s.get("edges") or 0)
        rec["pads"] = int(s.get("pads") or 0)
        rec["reason"] = str(s.get("reason") or rec.get("reason") or "")
        rec["expanded"] = max(rec["expanded"], int(s.get("expanded") or 0))
        if not s.get("ok"):
            rec["edges_remaining"] = int(s.get("edges_remaining") or 0)
    for rec in per_net.values():
        rec.pop("_routes", None)
        rec["elapsed_s"] = round(rec["elapsed_s"], 4)
        rec.pop("completed", None)

    failed = [r for r in per_net.values() if r.get("ok") is False]
    total_expanded = sum(int(r.get("expanded") or 0) for r in per_net.values())
    return {
        "elapsed_s": round(elapsed, 3),
        "segments": len(segs),
        "vias": len(vias),
        "stats_nets": len(stats),
        "failed_nets": sorted(r["net"] for r in failed),
        "total_expanded": total_expanded,
        "pop_per_s": round(total_expanded / elapsed, 1) if elapsed > 0 else 0.0,
        "max_failed_elapsed_s": round(max((r["elapsed_s"] for r in failed), default=0.0), 3),
        "progress_events": events_count["n"],
        "nets": per_net,
    }


def _net_rec(name: str) -> dict:
    return {"net": name, "expanded": 0, "elapsed_s": 0.0, "events": 0,
            "ok": None, "reason": "", "edges": 0, "pads": 0, "budget": None,
            "retried": False}


def _pct(values, q):
    if not values:
        return 0.0
    vals = sorted(values)
    k = max(0, min(len(vals) - 1, int(math.ceil(q * len(vals))) - 1))
    return round(vals[k], 3)


def main() -> int:
    ap = argparse.ArgumentParser(description="离线重放 PCB 布线器基准")
    ap.add_argument("--state", help="state_*.json 路径（默认自动挑 STM32 板）")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--clear-existing", action="store_true",
                    help="忽略快照里的既有走线/过孔，按清空后重布测")
    ap.add_argument("--nodes", type=int, default=None, help="单边 node_budget")
    ap.add_argument("--net-budget", type=int, default=None, help="单网络 net_budget")
    ap.add_argument("--deadline", type=float, default=None, help="整板 deadline 秒数")
    ap.add_argument("--print-nets", action="store_true")
    ap.add_argument("--json", default=str(DEFAULT_REPORT), help="报告输出路径")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    state_path, doc = _pick_state(args.state)
    st = (doc.get("baseline") or {}).get("state") or {}
    if not st.get("components"):
        raise SystemExit(f"{state_path} 没有 components 数据")
    node_budget, net_budget = pcb._router_limits(
        {"node_budget": args.nodes, "net_budget": args.net_budget}
        if (args.nodes is not None or args.net_budget is not None) else {})
    runs = []
    for i in range(max(1, args.runs)):
        res = _run_once(st, args)
        runs.append(res)
        if not args.quiet:
            print(f"run {i + 1}/{args.runs}: {res['elapsed_s']}s  "
                  f"expanded={res['total_expanded']} ({res['pop_per_s']}/s)  "
                  f"failed={len(res['failed_nets'])}/{res['stats_nets']}  "
                  f"max_fail={res['max_failed_elapsed_s']}s  "
                  f"segs={res['segments']} vias={res['vias']}")
    elapsed_list = [r["elapsed_s"] for r in runs]
    throughput_list = [r["pop_per_s"] for r in runs]
    fail_latency_list = [r["max_failed_elapsed_s"] for r in runs]
    p50 = _pct(elapsed_list, 0.50) if len(elapsed_list) > 1 else round(elapsed_list[0], 3)
    p95 = _pct(elapsed_list, 0.95) if len(elapsed_list) > 1 else round(elapsed_list[0], 3)
    last = runs[-1]
    nets_5v = last["nets"].get("5V")
    targets = {
        "throughput_ge_5000": min(throughput_list) >= 5000.0 if throughput_list else False,
        "failed_net_le_5s": max(fail_latency_list) <= 5.0 if fail_latency_list else True,
        "board_p50_le_60s": p50 <= 60.0,
        "board_p95_le_180s": p95 <= 180.0,
    }
    report = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "state_file": str(state_path),
        "board_key": doc.get("key"),
        "mode": "clear-existing" if args.clear_existing else "keep-existing",
        "node_budget": node_budget,
        "net_budget": net_budget,
        "runs": len(runs),
        "summary": {
            "elapsed_s": elapsed_list,
            "p50_s": p50,
            "p95_s": p95,
            "throughput_min": min(throughput_list) if throughput_list else 0.0,
            "throughput_median": round(statistics.median(throughput_list), 1) if throughput_list else 0.0,
            "max_failed_elapsed_s": max(fail_latency_list) if fail_latency_list else 0.0,
            "targets": targets,
            "targets_ok": all(targets.values()),
        },
        "last_run": last,
    }
    out_path = Path(args.json)
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"[warn] 报告写入失败: {exc}", file=sys.stderr)
    if not args.quiet:
        print(f"P50={p50}s P95={p95}s throughput(min/median)="
              f"{report['summary']['throughput_min']}/"
              f"{report['summary']['throughput_median']} pop/s  "
              f"targets={'OK' if report['summary']['targets_ok'] else 'FAIL ' + str(targets)}")
        if nets_5v:
            print(f"5V: ok={nets_5v.get('ok')} reason={nets_5v.get('reason')} "
                  f"expanded={nets_5v.get('expanded')} elapsed={nets_5v.get('elapsed_s')}s")
        if args.print_nets:
            nets = sorted(last["nets"].values(),
                          key=lambda r: (-r["expanded"], -r["elapsed_s"]))
            print(f"{'net':<14} {'ok':<6} {'reason':<12} {'expanded':>9} {'elapsed_s':>9} {'edges':>5}")
            for r in nets[:40]:
                print(f"{r['net']:<14} {str(r.get('ok')):<6} {r.get('reason') or '-':<12} "
                      f"{r.get('expanded', 0):>9} {r.get('elapsed_s', 0):>9} {r.get('edges', 0):>5}")
        print(f"报告: {out_path}")
    return 0 if report["summary"]["targets_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
