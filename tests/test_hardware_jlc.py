#!/usr/bin/env python3
"""test_hardware_jlc.py — hardware-design 自带的 jlc 计算/ERC 脚本冒烟测试

只验证成对自检：正例必须干净、反例必须报错（防止检查器永远返回 0）。
"""

import json
import subprocess
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
JLC = VAULT_DIR / "skills" / "hardware-design" / "jlc"
SCHEM = str(JLC / "scripts" / "schem.py")
RULES = str(JLC / "scripts" / "rules.py")


def _run(script, *args):
    return subprocess.run(
        [sys.executable, script, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(VAULT_DIR), timeout=60,
    )


def test_rules_width():
    r = _run(RULES, "width", "--current", "3", "--copper", "1oz")
    assert r.returncode == 0, r.stderr
    assert "1.5mm" in r.stdout and "3.2A" in r.stdout, r.stdout


def test_calc_i2c_rejects_4k7():
    r = _run(SCHEM, "calc", "i2c", "--vcc", "3.3", "--mode", "fast", "--cb-pf", "200")
    assert r.returncode == 0, r.stderr
    assert "967Ω" in r.stdout and "1771Ω" in r.stdout, r.stdout


def test_erc_good_netlist_clean():
    r = _run(SCHEM, "erc", str(JLC / "examples" / "netlist.example.json"), "--json")
    data = json.loads(r.stdout)
    assert data.get("counts", {}).get("FAIL", 0) == 0, data.get("counts")


def test_erc_bad_netlist_reports_fail():
    r = _run(SCHEM, "erc", str(JLC / "examples" / "netlist.bad.json"), "--json")
    data = json.loads(r.stdout)
    assert data.get("counts", {}).get("FAIL", 0) == 4, data.get("counts")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("全部通过")
