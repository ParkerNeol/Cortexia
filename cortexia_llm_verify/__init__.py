"""cortexia_llm_verify — LLM 接口验真（接口测谎仪3.0 指纹哨兵内核）

给一个 OpenAI 兼容端点做「验明正身」：它宣称背后是某个模型，实际是不是？
用三类指纹比对参考库——切分指纹（5 条回显题库 + logprobs）、方言暗号、
风格基线——并按 3.0 的硬锚规则给出判定：identified / uncertain / unknown / degraded。

零第三方依赖（仅标准库）。核心逻辑复用本包内 sentinel.py（探针）与
verify.py（比对与判定），不要在这里重写检测规则。

对外：
    verify_endpoint(base_url, model, api_key="", library=None, timeout=600, enroll=None) -> dict
    library_info(path=None) -> dict
    load_library(path=None) -> dict

注意：验真要能被端点接受才有意义——端点必须 OpenAI 兼容、且最好返回 logprobs
（不返回时自动降级为「方言+风格」旁证，verdict=degraded，不点名身份）。
本地小模型冷启动慢，一次完整验真通常 2~10 分钟。
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import sentinel as S
from . import verify as V

PKG_DIR = Path(__file__).resolve().parent
DEFAULT_LIBRARY = PKG_DIR / "library.json"


def load_library(path: Optional[str] = None) -> dict:
    p = Path(path) if path else DEFAULT_LIBRARY
    return json.loads(p.read_text(encoding="utf-8"))


def library_info(path: Optional[str] = None) -> dict:
    p = Path(path) if path else DEFAULT_LIBRARY
    lib = load_library(p)
    return {
        "library": str(p),
        "models": list((lib.get("models") or {}).keys()),
        "built_at": lib.get("built_at"),
        "battery_built_at": lib.get("battery_built_at"),
        "upstream": lib.get("upstream"),
    }


def _trim_row(r: dict) -> dict:
    return {k: r.get(k) for k in (
        "model", "total", "tokenizer_sim", "tokenizer_exact", "anchor",
        "anchor_strict", "anchor_tolerant", "anchor_count_eq", "anchor_seq_min",
    )} | {"dialect_sim": r.get("dialect_sim"), "style_sim": r.get("style_sim")}


def verify_endpoint(
    base_url: str,
    model: str,
    api_key: str = "",
    library: Optional[str] = None,
    timeout: int = 600,
    enroll: Optional[str] = None,
) -> dict:
    """对端点做一次完整验真。

    enroll 非空时：把本次指纹以该名字写进（可写的）library 文件（logprobs 自洽校验
    未过则拒绝入库）。返回精简后的结果字典。
    """
    base_url = (base_url or "").strip().rstrip("/")
    model = (model or "").strip()
    if not base_url or not model:
        raise ValueError("必须提供 base_url 和 model")

    lib_path = Path(library) if library else DEFAULT_LIBRARY
    lib = load_library(lib_path)
    cfg = {"upstream": base_url, "api_key": api_key or "", "model": model, "timeout": int(timeout or 600)}

    t0 = time.time()
    cur: dict = {"ts": datetime.now().isoformat(timespec="seconds"), "alias": model, "base_url": base_url}
    cur_battery = S.probe_tokenizer_battery(cfg)
    cur["tokenizer_battery"] = cur_battery
    cur["tokenizer"] = cur_battery["probes"].get("mixed") or {}
    integ = cur_battery.get("integrity") or {}
    cur["logprobs_integrity"] = integ
    cur["logprobs_suspicious"] = bool(integ.get("suspicious"))
    cur["dialect"] = S.probe_dialect(cfg)
    cur["style"] = S.probe_style(cfg)
    cur["elapsed_s"] = round(time.time() - t0, 1)
    digest = V.fingerprint_digest(cur)

    rows = V.compare(cur, lib)
    if not rows:
        result = {
            "ts": cur["ts"], "engine_version": "3.0", "alias": model, "base_url": base_url,
            "verdict": "unknown", "matched": None,
            "reason": "参考指纹库为空，无法比对；先用 llm_verify_enroll 收录可信端点的指纹",
            "claimed_in_library": False, "logprobs_suspicious": cur["logprobs_suspicious"],
            "fingerprint_sha256": digest, "best_match": None, "ranking": [],
            "elapsed_s": cur["elapsed_s"],
        }
    else:
        j = V.judge(cur, rows)
        top = rows[0]
        result = {
            "ts": cur["ts"], "engine_version": "3.0", "alias": model, "base_url": base_url,
            "claimed_in_library": model in (lib.get("models") or {}),
            "verdict": j["verdict"], "matched": j["matched"], "reason": j["reason"],
            "logprobs_integrity": cur.get("logprobs_integrity"),
            "logprobs_suspicious": cur["logprobs_suspicious"],
            "fingerprint_sha256": digest,
            "best_match": _trim_row(top),
            "ranking": [_trim_row(r) for r in rows[:5]],
            "elapsed_s": cur["elapsed_s"],
        }

    if enroll:
        if cur["logprobs_suspicious"]:
            result["enrolled"] = None
            result["enroll_rejected"] = "本次 logprobs 自洽校验未过（疑似伪造），不写入指纹库"
        elif not cur["tokenizer"].get("ok"):
            result["enrolled"] = None
            result["enroll_rejected"] = "未拿到切分指纹（上游未返回 logprobs 或请求失败），无法建档；请确认端点可达且返回 logprobs"
        else:
            lib.setdefault("models", {})[enroll] = {
                "tokenizer": cur["tokenizer"],
                "tokenizer_battery": cur.get("tokenizer_battery"),
                "dialect": cur["dialect"],
                "style": cur["style"],
                "elapsed_s": cur["elapsed_s"],
                "enrolled_from": f"{base_url} (别名 {model}) @ {cur['ts']}",
            }
            Path(lib_path).write_text(json.dumps(lib, ensure_ascii=False, indent=2), encoding="utf-8")
            result["enrolled"] = enroll
            result["library"] = str(lib_path)
    return result
