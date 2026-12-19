#!/usr/bin/env python3
"""Cortexia Web UI — 本地 Web 界面 + 后台自动化"""
import json, os, re, sys, threading, time as _time, random
from datetime import datetime, date
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

VAULT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(VAULT_DIR))

import importlib.util
_spec = importlib.util.spec_from_file_location("cx", str(VAULT_DIR / "cortexia-ai.py"))
cx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cx)


class WatchdogThread(threading.Thread):
    def __init__(self, vault_dir, interval=30):
        super().__init__(daemon=True)
        self.vault_dir = vault_dir
        self.interval = interval
        self.running = False
        self.stats = {"processed": 0, "extracted": 0, "skipped": 0, "last_run": "-"}

    def run(self):
        self.running = True
        ingest_dir = self.vault_dir / "待处理"
        ingest_dir.mkdir(parents=True, exist_ok=True)
        seen = set(f.name for f in cx.list_ingest_files(self.vault_dir))
        while self.running:
            current = set()
            for f in sorted(ingest_dir.iterdir()):
                if f.is_file() and f.suffix.lower() in {".md", ".txt", ".pdf", ".docx"}:
                    current.add(f.name)
                    if f.name not in seen:
                        self._process(f)
            seen = current
            _time.sleep(self.interval)

    def _process(self, f):
        try:
            cfg = cx.get_config()
            text = cx.extract_text_from_file(f)
            if not text or len(text) < 50:
                cx.move_to_processed(f, self.vault_dir)
                self.stats["skipped"] += 1
                self.stats["processed"] += 1
                return
            up = cx._EXTRACTION_USER_PROMPT.format(extracted_text=text)
            r = cx.call_llm_with_failover(cfg, "fast", cx._EXTRACTION_SYSTEM_PROMPT, up).strip()
            if r != "NO_EXPERIENCE_FOUND":
                for nt, fm, body in cx.parse_multi_type_result(r):
                    slug = cx.slugify(fm.get("title", "") or f.stem)
                    cx.write_typed_note(nt, fm, body, slug, self.vault_dir)
                    self.stats["extracted"] += 1
            cx.move_to_processed(f, self.vault_dir)
            self.stats["processed"] += 1
            self.stats["last_run"] = datetime.now().strftime("%H:%M:%S")
        except Exception:
            pass

    def stop(self):
        self.running = False


watchdog = None

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cortexia 副脑</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,"Microsoft YaHei",sans-serif;background:#1a1a2e;color:#eee;min-height:100vh}
.header{background:#16213e;padding:16px 24px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #0f3460}
.header h1{font-size:22px;color:#e94560}
.header .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.header .dot.running{background:#4ecca3}
.header .dot.stopped{background:#e94560}
.main{max-width:960px;margin:0 auto;padding:20px}
.card{background:#16213e;border-radius:10px;padding:20px;margin-bottom:16px;border:1px solid #0f3460}
.card h3{color:#e94560;margin-bottom:12px;font-size:15px}
textarea{width:100%;min-height:120px;background:#0f3460;border:1px solid #1a1a4e;border-radius:8px;color:#eee;padding:12px;font-size:14px;resize:vertical;font-family:inherit}
.btn{background:#e94560;color:#fff;border:none;padding:10px 20px;border-radius:6px;cursor:pointer;font-size:14px;margin-right:8px;margin-top:4px}
.btn:hover{background:#d63851}
.btn.s{background:#0f3460}.btn.s:hover{background:#1a1a4e}
#dropZone{border:2px dashed #0f3460;border-radius:10px;padding:30px;text-align:center;color:#888;cursor:pointer;transition:.2s}
#dropZone:hover,#dropZone.drag{border-color:#e94560;color:#e94560}
.recent-list{list-style:none}
.recent-list li{padding:8px 0;border-bottom:1px solid #0f3460;display:flex;align-items:center;gap:8px}
.recent-list .badge{font-size:11px;padding:2px 8px;border-radius:10px;white-space:nowrap}
.badge-经验{background:#e94560;color:#fff}.badge-想法{background:#4ecca3;color:#000}.badge-知识{background:#003460;color:#fff}.badge-创新{background:#ffd700;color:#000}.badge-画像{background:#8b5cf6;color:#fff}
.toast{position:fixed;bottom:20px;right:20px;background:#4ecca3;color:#000;padding:12px 24px;border-radius:8px;display:none;z-index:100;font-weight:bold}
input[type=file]{display:none}
.stats-row{display:flex;gap:20px;flex-wrap:wrap}
.stat-item{text-align:center}.stat-item .num{font-size:28px;font-weight:bold;color:#e94560}.stat-item .label{font-size:12px;color:#888}
</style>
</head>
<body>
<div class="header">
  <h1>&#x1f9e0; Cortexia 副脑</h1>
  <div style="font-size:13px;color:#888">
    <span class="dot running" id="statusDot"></span>
    <span id="statusText">运行中</span>
  </div>
</div>
<div class="main">
  <div class="card">
    <h3>&#x1f4dd; 快速记录</h3>
    <textarea id="chatInput" placeholder="在这里输入任何内容，AI 会自动分析并写入 Obsidian。"></textarea>
    <div>
      <button class="btn" onclick="doChat()">&#x26a1; 立即提取</button>
      <button class="btn s" onclick="document.getElementById('chatInput').value=''">清空</button>
    </div>
  </div>
  <div class="card">
    <h3>&#x1f4c2; 文件上传</h3>
    <div id="dropZone" onclick="document.getElementById('fileInput').click()">
      <div style="font-size:36px">&#x1f4ce;</div>
      <p>拖拽文件到此处，或点击选择</p>
      <p style="font-size:12px">支持 .md .txt .pdf .docx</p>
    </div>
    <input type="file" id="fileInput" multiple accept=".md,.txt,.pdf,.docx" onchange="uploadFiles()">
    <div id="uploadStatus" style="margin-top:8px;font-size:13px;color:#888"></div>
  </div>
  <div class="card">
    <h3>&#x1f4ca; 状态</h3>
    <div class="stats-row" id="statsRow">
      <div class="stat-item"><div class="num">-</div><div class="label">待处理</div></div>
      <div class="stat-item"><div class="num">-</div><div class="label">今日提取</div></div>
      <div class="stat-item"><div class="num">-</div><div class="label">总笔记</div></div>
      <div class="stat-item"><div class="num">-</div><div class="label">上次处理</div></div>
    </div>
  </div>
  <div class="card">
    <h3>&#x1f550; 最近笔记</h3>
    <ul class="recent-list" id="reList"><li style="color:#888">加载中...</li></ul>
  </div>
  <div class="card">
    <h3>&#x1f527; 快捷操作</h3>
    <button class="btn" onclick="doAction('auto-review')">&#x1f4cb; 自动复盘</button>
    <button class="btn s" onclick="doAction('pattern-extract')">&#x1f50d; 模式提取</button>
    <button class="btn s" onclick="doAction('wander')">&#x1f5fa; 漫游</button>
    <button class="btn s" onclick="doAction('promote-list')">&#x2b06; 查看待升级</button>
  </div>
</div>
<div class="toast" id="toast"></div>
<script>
const API='/api';
function toast(m,ms){if(!ms)ms=3000;var t=document.getElementById('toast');t.textContent=m;t.style.display='block';setTimeout(function(){t.style.display='none'},ms)}
async function doChat(){var t=document.getElementById('chatInput').value.trim();if(!t||t.length<20){toast('请输入至少20字');return}toast('分析中...');try{var r=await fetch(API+'/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t})});var d=await r.json();if(d.error){toast('错误: '+d.error);return}if(!d.count){toast('无提取内容');return}document.getElementById('chatInput').value='';toast('提取了 '+d.count+' 条');loadRecent();loadStats()}catch(e){toast('失败: '+e.message)}}
async function uploadFiles(){var f=document.getElementById('fileInput').files;if(!f.length)return;var s=document.getElementById('uploadStatus');for(var i=0;i<f.length;i++){s.textContent='上传中: '+f[i].name+'...';var fd=new FormData();fd.append('file',f[i]);try{var r=await fetch(API+'/upload',{method:'POST',body:fd});var d=await r.json();s.textContent=d.error?f[i].name+': '+d.error:f[i].name+': 完成'}catch(e){s.textContent=f[i].name+': 失败'}await new Promise(function(r){setTimeout(r,500)})}document.getElementById('fileInput').value='';loadRecent();loadStats()}
async function doAction(c){toast('执行中...');try{var r=await fetch(API+'/'+c,{method:'POST'});var d=await r.json();toast(d.message||'完成');if(c==='promote-list'&&d.candidates){var l=document.getElementById('reList');if(!d.candidates.length){l.innerHTML='<li style="color:#888">无待升级</li>';return}l.innerHTML=d.candidates.map(function(n){return '<li style="font-size:13px">'+n.title+'</li>'}).join('')}}catch(e){toast('失败')}}
async function loadStats(){try{var r=await fetch(API+'/status');var d=await r.json();document.getElementById('statsRow').innerHTML='<div class="stat-item"><div class="num">'+d.pending_files+'</div><div class="label">待处理</div></div><div class="stat-item"><div class="num">'+d.today_extracted+'</div><div class="label">今日提取</div></div><div class="stat-item"><div class="num">'+d.total_notes+'</div><div class="label">总笔记</div></div><div class="stat-item"><div class="num">'+d.last_run+'</div><div class="label">上次处理</div></div>'}catch(e){}}
async function loadRecent(){try{var r=await fetch(API+'/recent');var d=await r.json();var l=document.getElementById('reList');if(!d.notes||!d.notes.length){l.innerHTML='<li style="color:#888">暂无笔记</li>';return}l.innerHTML=d.notes.map(function(n){return '<li><span class="badge badge-'+n.type+'">'+n.type+'</span> '+n.date+' '+n.title+'</li>'}).join('')}catch(e){}}
document.getElementById('dropZone').addEventListener('dragover',function(e){e.preventDefault();e.target.classList.add('drag')});
document.getElementById('dropZone').addEventListener('dragleave',function(e){e.target.classList.remove('drag')});
document.getElementById('dropZone').addEventListener('drop',function(e){e.preventDefault();e.target.classList.remove('drag');var inp=document.getElementById('fileInput');inp.files=e.dataTransfer.files;uploadFiles()});
loadStats();loadRecent();setInterval(function(){loadStats();loadRecent()},30000);
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length) if length else b""

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_PAGE.encode("utf-8"))
        elif p == "/api/status":
            self._status()
        elif p == "/api/recent":
            self._recent()
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        p = urlparse(self.path).path
        if p == "/api/chat":
            self._chat()
        elif p == "/api/upload":
            self._upload()
        elif p == "/api/auto-review":
            t = threading.Thread(
                target=lambda: cx.cmd_auto_review(
                    type("Args", (), {"week": None, "full": True})(), VAULT_DIR
                ), daemon=True
            )
            t.start()
            self._json({"message": "自动复盘已启动"})
        elif p == "/api/pattern-extract":
            t = threading.Thread(
                target=lambda: cx.cmd_pattern_extract(
                    type("Args", (), {"domain": None, "limit": 10})(), VAULT_DIR
                ), daemon=True
            )
            t.start()
            self._json({"message": "模式提取已启动"})
        elif p == "/api/wander":
            self._wander()
        elif p == "/api/promote-list":
            self._promote_list()
        else:
            self._json({"error": "not found"}, 404)

    def _status(self):
        pending = len(cx.list_ingest_files(VAULT_DIR))
        tde = 0
        total = 0
        for sub in [VAULT_DIR / "经验", VAULT_DIR / "知识", VAULT_DIR / "元笔记" / "个人画像"]:
            if sub.exists():
                for f in sub.rglob("*.md"):
                    total += 1
                    try:
                        if datetime.fromtimestamp(f.stat().st_mtime).date() == date.today():
                            tde += 1
                    except Exception:
                        pass
        wd = globals().get("watchdog")
        self._json({
            "pending_files": pending,
            "today_extracted": tde,
            "total_notes": total,
            "last_run": wd.stats.get("last_run", "-") if wd else "-",
            "watchdog_running": wd.running if wd else False,
        })

    def _recent(self):
        notes = []
        for sub in [VAULT_DIR / "经验", VAULT_DIR / "知识", VAULT_DIR / "元笔记" / "个人画像"]:
            if not sub.exists():
                continue
            for f in sorted(sub.rglob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:15]:
                try:
                    text = f.read_text(encoding="utf-8-sig")[:2000]
                    fm, _ = cx.parse_frontmatter(text)
                    t = fm.get("type", "?")
                    notes.append({"type": t, "date": f.stem[:10], "title": f.stem[11:] if len(f.stem) > 11 else f.stem})
                except Exception:
                    pass
        notes.sort(key=lambda n: n["date"], reverse=True)
        self._json({"notes": notes[:20]})

    def _chat(self):
        try:
            body = json.loads(self._body().decode("utf-8"))
            text = body.get("text", "").strip()
        except Exception:
            self._json({"error": "invalid json"}, 400)
            return
        if len(text) < 20:
            self._json({"error": "文本过短"}, 400)
            return
        cfg = cx.get_config()
        up = cx._EXTRACTION_USER_PROMPT.format(extracted_text=text)
        r = cx.call_llm_with_failover(cfg, "fast", cx._EXTRACTION_SYSTEM_PROMPT, up).strip()
        if r == "NO_EXPERIENCE_FOUND":
            self._json({"count": 0, "notes": [], "summary": "无"})
            return
        blocks = cx.parse_multi_type_result(r)
        if not blocks:
            self._json({"error": "解析失败"}, 500)
            return
        labels = {"经验": "经验", "想法": "想法", "知识": "知识", "创新": "创新", "画像": "画像"}
        extracted = []
        for nt, fm, body_block in blocks:
            title = fm.get("title", "") or fm.get("topic", "") or "untitled"
            slug = cx.slugify(title)
            cx.write_typed_note(nt, fm, body_block, slug, VAULT_DIR)
            extracted.append(labels.get(nt, nt))
        self._json({"count": len(extracted), "notes": extracted, "summary": ", ".join(extracted)})

    def _upload(self):
        ct = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ct:
            self._json({"error": "需要 multipart"}, 400)
            return
        body = self._body()
        boundary = ct.split("boundary=")[1].encode()
        parts = body.split(b"--" + boundary)
        count = 0
        for part in parts:
            if b"Content-Disposition" not in part:
                continue
            hdr_end = part.find(b"\r\n\r\n")
            if hdr_end == -1:
                continue
            hdr_raw = part[:hdr_end].decode("utf-8", errors="replace")
            file_data = part[hdr_end + 4:]
            if file_data.endswith(b"\r\n"):
                file_data = file_data[:-2]
            if file_data.endswith(b"--"):
                continue
            fn = re.search(r'filename="([^"]+)"', hdr_raw)
            if not fn:
                continue
            fname = fn.group(1)
            dest = VAULT_DIR / "待处理" / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{fname}"
            (VAULT_DIR / "待处理").mkdir(parents=True, exist_ok=True)
            dest.write_bytes(file_data)
            text = cx.extract_text_from_file(dest)
            if text and len(text) >= 50:
                cfg = cx.get_config()
                up = cx._EXTRACTION_USER_PROMPT.format(extracted_text=text)
                r = cx.call_llm_with_failover(cfg, "fast", cx._EXTRACTION_SYSTEM_PROMPT, up).strip()
                if r != "NO_EXPERIENCE_FOUND":
                    for nt, fm, body_block in cx.parse_multi_type_result(r):
                        slug = cx.slugify(fm.get("title", "") or dest.stem)
                        cx.write_typed_note(nt, fm, body_block, slug, VAULT_DIR)
                        count += 1
            cx.move_to_processed(dest, VAULT_DIR)
        self._json({"count": count, "message": f"上传完成，提取了{count}条笔记"})

    def _wander(self):
        try:
            cfg = cx.get_config()
            all_notes = []
            for d in [VAULT_DIR / "经验", VAULT_DIR / "知识"]:
                if d.exists():
                    all_notes.extend(list(d.rglob("*.md")))
            if not all_notes:
                self._json({"message": "没有可漫游的笔记"})
                return
            start = random.choice(all_notes)
            _, body = cx.parse_frontmatter(start.read_text(encoding="utf-8"))
            links = re.findall(r'\[\[([^\]]+)\]\]', body)
            path_desc = start.stem
            if links:
                path_desc += " -> " + " -> ".join(links[:3])
            result = cx.call_llm_with_failover(cfg, "capable",
                "你擅长发现跨领域联系。",
                f"笔记：{start.stem}\n内容：{body[:1000]}\n漫游：{path_desc}\n请发现跨领域模式。"
            )
            out = VAULT_DIR / "元笔记" / "意外发现" / f"{date.today().strftime('%Y-%m-%d')}_wander_{cx.slugify(start.stem)}.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                f"---\ntype: 意外发现\ndate: {date.today().isoformat()}\npath: {path_desc}\n---\n\n# 意外发现\n\n{result}",
                encoding="utf-8"
            )
            self._json({"message": f"漫游路径: {path_desc}"})
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def _promote_list(self):
        candidates = []
        d = VAULT_DIR / "经验"
        if d.exists():
            for f in d.rglob("*.md"):
                fm, _ = cx.parse_frontmatter(f.read_text(encoding="utf-8")[:2000])
                if fm.get("type") != "经验":
                    continue
                ac = int(fm.get("activation_count", 0))
                cf = float(fm.get("confidence", 0))
                if ac >= 3 and cf >= 0.7:
                    candidates.append({
                        "file": str(f.relative_to(VAULT_DIR)),
                        "title": f.stem,
                        "activation_count": ac,
                        "confidence": cf,
                    })
        self._json({"candidates": candidates, "count": len(candidates)})


def main():
    global watchdog
    port = 8899
    print("=" * 40)
    print("  Cortexia副脑 Web 界面")
    print("=" * 40)
    print(f"  打开: http://localhost:{port}")
    print("  按 Ctrl+C 停止")
    print("=" * 40)
    watchdog = WatchdogThread(VAULT_DIR, interval=30)
    watchdog.start()
    print("  后台监控已启动 (每30秒扫描)")
    print()
    import webbrowser
    try:
        webbrowser.open(f"http://localhost:{port}")
    except Exception:
        pass
    server = HTTPServer(("0.0.0.0", port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  正在停止...")
        watchdog.stop()
        server.shutdown()
        print("  停止。")


if __name__ == "__main__":
    main()
