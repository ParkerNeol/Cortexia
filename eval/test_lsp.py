#!/usr/bin/env python3
"""test_lsp.py — LSP 客户端测试（用自带的假 LSP 服务器，不依赖真实语言服务器）

覆盖：Content-Length 分帧、initialize 握手、diagnostics / definition /
references / hover / documentSymbol 的请求-响应与结果归一化、位置 1-based 换算、
找不到服务器时的清晰报错、status。

跑法：python eval/test_lsp.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT))

import cortexia_lsp as lsp

FAKE_SERVER = r'''
import json, sys

def read_message():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.strip().lower()] = v.strip()
    n = int(headers.get(b"content-length", b"0"))
    return json.loads(sys.stdin.buffer.read(n).decode("utf-8"))

def send(obj):
    body = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(("Content-Length: %d\r\n\r\n" % len(body)).encode("ascii") + body)
    sys.stdout.buffer.flush()

docs = {}

def diag_for(uri, text):
    out = []
    for i, line in enumerate(text.splitlines()):
        if "BAD" in line:
            out.append({"range": {"start": {"line": i, "character": 0},
                                  "end": {"line": i, "character": 3}},
                        "severity": 1, "source": "fake", "message": "found BAD"})
    return {"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "diagnostics": out}}

while True:
    msg = read_message()
    if msg is None:
        break
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"capabilities": {}}})
    elif method == "initialized":
        pass
    elif method == "textDocument/didOpen":
        uri = msg["params"]["textDocument"]["uri"]
        docs[uri] = msg["params"]["textDocument"]["text"]
        send(diag_for(uri, docs[uri]))
    elif method == "textDocument/didChange":
        uri = msg["params"]["textDocument"]["uri"]
        docs[uri] = msg["params"]["contentChanges"][0]["text"]
        send(diag_for(uri, docs[uri]))
    elif method == "textDocument/definition":
        uri = msg["params"]["textDocument"]["uri"]
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "uri": uri, "range": {"start": {"line": 4, "character": 4},
                                   "end": {"line": 4, "character": 7}}}})
    elif method == "textDocument/references":
        uri = msg["params"]["textDocument"]["uri"]
        loc = {"uri": uri, "range": {"start": {"line": 1, "character": 0},
                                     "end": {"line": 1, "character": 2}}}
        send({"jsonrpc": "2.0", "id": mid, "result": [loc, loc]})
    elif method == "textDocument/hover":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "contents": {"kind": "markdown", "value": "def foo() -> int"}}})
    elif method == "textDocument/documentSymbol":
        send({"jsonrpc": "2.0", "id": mid, "result": [
            {"name": "foo", "kind": 12,
             "range": {"start": {"line": 4, "character": 0}, "end": {"line": 6, "character": 0}},
             "selectionRange": {"start": {"line": 4, "character": 4}, "end": {"line": 4, "character": 7}}}]})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": mid, "result": None})
    elif method == "exit":
        break
'''


class LspClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.server = cls.root / "fake_lsp.py"
        cls.server.write_text(textwrap.dedent(FAKE_SERVER), encoding="utf-8")
        cls.doc = cls.root / "sample.py"
        cls.doc.write_text("x = 1\nfoo = 2\nBAD_LINE = 3\n", encoding="utf-8")
        # 把 python 语言服务器指向假服务器
        lsp.SERVER_CANDIDATES["python"] = [[sys.executable, str(cls.server)]]

    @classmethod
    def tearDownClass(cls):
        lsp.shutdown_all()
        cls.tmp.cleanup()

    def test_status(self):
        st = lsp.status()
        self.assertIn("servers", st)
        self.assertTrue(st["servers"]["python"]["available"])

    def test_diagnostics(self):
        res = lsp.diagnostics(str(self.doc), str(self.root))
        self.assertEqual(res["errors"], 1)
        self.assertEqual(res["diagnostics"][0]["severity"], "error")
        self.assertEqual(res["diagnostics"][0]["line"], 3)

    def test_definition(self):
        res = lsp.definition(str(self.doc), 1, 1, str(self.root))
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["locations"][0]["start_line"], 5)  # 0-based 4 -> 1-based 5
        self.assertEqual(res["locations"][0]["start_column"], 5)

    def test_references(self):
        res = lsp.references(str(self.doc), 1, 1, str(self.root))
        self.assertEqual(res["count"], 2)

    def test_hover(self):
        res = lsp.hover(str(self.doc), 1, 1, str(self.root))
        self.assertIn("def foo", res["contents"])

    def test_symbols(self):
        res = lsp.document_symbols(str(self.doc), str(self.root))
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["symbols"][0]["name"], "foo")
        self.assertEqual(res["symbols"][0]["line"], 5)

    def test_unknown_extension(self):
        with self.assertRaises(lsp.LspError):
            lsp.diagnostics(str(self.root / "a.xyz"), str(self.root))

    def test_missing_server_message(self):
        saved = lsp.SERVER_CANDIDATES.get("go")
        try:
            lsp.SERVER_CANDIDATES["go"] = [["definitely-not-a-real-lsp-binary-xyz"]]
            with self.assertRaises(lsp.LspError) as ctx:
                lsp._get_client("go", str(self.root))
            self.assertIn("没有可用", str(ctx.exception))
        finally:
            if saved is not None:
                lsp.SERVER_CANDIDATES["go"] = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
