"""component-hub 插件入口：把元器件库管理系统的 REST 接口暴露成对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
服务地址和项目目录读 `.cortexia/component_hub.json`，默认 127.0.0.1:5000。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

DEFAULT_PROJECT_DIR = "workspace/项目/component-hub"
DEFAULT_PORT = 5000


def _root(ctx) -> Path:
    return Path(getattr(ctx, "vault_dir", None) or ".")


def _config(root: Path) -> dict:
    data = {}
    path = root / ".cortexia" / "component_hub.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {
        "project_dir": data.get("project_dir") or DEFAULT_PROJECT_DIR,
        "port": int(data.get("port") or DEFAULT_PORT),
        "auto_start": bool(data.get("auto_start", True)),
    }


def _base(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str, code: str = "") -> dict:
    out = {"ok": False, "error": message}
    if code:
        out["error_code"] = code
    return out


class _ServiceError(RuntimeError):
    pass


def _request(base: str, method: str, path: str, payload=None, timeout: float = 15.0):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return resp.status, {"raw": raw.decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = {"message": raw.decode("utf-8", "replace")}
        return exc.code, body
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise _ServiceError(str(exc)) from exc


def _healthy(base: str) -> bool:
    try:
        status, _ = _request(base, "GET", "/api/data/health", timeout=1.0)
        return status == 200
    except _ServiceError:
        return False


def _ensure_server(root: Path) -> str:
    cfg = _config(root)
    base = _base(cfg["port"])
    if _healthy(base):
        return base
    if not cfg["auto_start"]:
        raise _ServiceError("component-hub 服务未启动，且配置里 auto_start=false")

    project = root / cfg["project_dir"]
    if not (project / "server.js").exists():
        raise _ServiceError(f"找不到 component-hub 项目目录: {project}")
    node = shutil.which("node")
    if not node:
        raise _ServiceError("找不到 node，无法启动 component-hub 服务")

    log_dir = root / ".cortexia" / "component_hub"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "server.log"
    env = os.environ.copy()
    env["CH_PORT"] = str(cfg["port"])
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    with open(log_path, "ab") as log:
        subprocess.Popen(
            [node, "server.js"],
            cwd=str(project),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=flags,
        )
    deadline = time.time() + 12
    while time.time() < deadline:
        if _healthy(base):
            return base
        time.sleep(0.4)
    raise _ServiceError("component-hub 服务启动超时，日志: " + str(log_path))


def _call(ctx, method: str, path: str, payload=None, timeout: float = 15.0):
    root = _root(ctx)
    base = _ensure_server(root)
    return _request(base, method, path, payload, timeout)


def _query(params: dict) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "", [])}
    return urllib.parse.urlencode(clean)


def _summarize(item: dict) -> dict:
    return {k: item.get(k) for k in (
        "id", "name", "model", "brand", "productCode", "category", "subCategory",
        "value", "stock", "threshold", "price", "location", "status"
    )}


_CAMEL = {
    "product_code": "productCode",
    "sub_category": "subCategory",
    "auto_location": "auto_location",
}


def _camel(payload: dict) -> dict:
    out = {}
    for key, value in payload.items():
        if value is None:
            continue
        out[_CAMEL.get(key, key)] = value
    return out


def _resolve_components(ctx, args: dict) -> list[dict]:
    if args.get("id"):
        return [{"id": args["id"]}]
    keyword = args.get("product_code") or args.get("model")
    if not keyword:
        return []
    status, data = _call(ctx, "GET", "/api/components?" + _query({"query": keyword, "page_size": 200}))
    if status != 200 or not data.get("success"):
        return []
    items = data.get("items") or []
    if args.get("product_code"):
        exact = [i for i in items if str(i.get("productCode") or "").lower() == str(args["product_code"]).lower()]
        if exact:
            return exact
    if args.get("model"):
        exact = [i for i in items if str(i.get("model") or "").lower() == str(args["model"]).lower()]
        if exact:
            return exact
    return items


def _single_target(ctx, args: dict) -> tuple[dict | None, dict | None]:
    matches = _resolve_components(ctx, args)
    if not matches:
        return None, _fail("没有找到匹配的元器件，请给出 id 或更精确的 model/product_code")
    if len(matches) > 1:
        return None, _fail(
            "匹配到多个元器件，请用 id 指定："
            + ", ".join(f"{m.get('name')}({m.get('id')})" for m in matches[:8])
        )
    return matches[0], None


def _stock_items(ctx, items) -> tuple[list | None, dict | None]:
    resolved = []
    for item in items or []:
        quantity = int(item.get("quantity") or 0)
        if quantity <= 0:
            return None, _fail("quantity 必须大于 0")
        if item.get("id"):
            resolved.append({"id": item["id"], "quantity": quantity})
            continue
        matches = _resolve_components(ctx, item)
        if len(matches) != 1:
            return None, _fail(f"无法唯一定位: {item.get('model') or item.get('product_code')}")
        resolved.append({"id": matches[0]["id"], "quantity": quantity})
    if not resolved:
        return None, _fail("items 不能为空")
    return resolved, None


def _lcsc_error(status: int, data) -> str:
    if isinstance(data, dict):
        msg = data.get("message") or data.get("msg") or data.get("error")
        if msg:
            return f"HTTP {status}: {msg}"
    return f"HTTP {status}"


def _codes(args: dict) -> list[str]:
    raw = args.get("codes") or args.get("product_codes") or args.get("product_code") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(c).strip() for c in raw if str(c).strip()]


_WRITE_TOOLS = {
    "ch_add", "ch_update", "ch_delete", "ch_bulk", "ch_checkout", "ch_inbound",
    "ch_import_order", "ch_import_xlsx", "ch_settings_set", "ch_credentials",
    "ch_export", "ch_lcsc_bom_submit", "ch_lcsc_enquiry", "ch_lcsc_pre_order",
}


def _execute_inner(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    try:
        if tool_name == "ch_status":
            status, data = _call(ctx, "GET", "/api/state")
            if status != 200:
                return _fail(data.get("message") or f"HTTP {status}")
            stats = data.get("stats") or {}
            return _ok(revision=data.get("revision"), components=stats.get("count"),
                       low_stock=stats.get("low_stock"), total_value=stats.get("total_value"))

        if tool_name == "ch_search":
            params = {
                "query": args.get("query"),
                "category": args.get("category"),
                "sub_category": args.get("sub_category") or args.get("subCategory"),
                "low_stock": "1" if args.get("low_stock") else None,
                "page": args.get("page") or 1,
                "page_size": min(200, int(args.get("page_size") or 20)),
            }
            status, data = _call(ctx, "GET", "/api/components?" + _query(params))
            if status != 200:
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(total=data.get("total"), items=[_summarize(i) for i in data.get("items") or []])

        if tool_name == "ch_get":
            target, err = _single_target(ctx, args)
            if err:
                return err
            status, data = _call(ctx, "GET", "/api/components/" + urllib.parse.quote(str(target["id"])))
            if status != 200:
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(component=data.get("component"))

        if tool_name == "ch_add":
            payload = _camel({k: args.get(k) for k in (
                "name", "model", "brand", "product_code", "category", "sub_category",
                "location", "auto_location", "stock", "price", "threshold", "notes"
            )})
            if not payload.get("name"):
                return _fail("缺少 name")
            status, data = _call(ctx, "POST", "/api/components", payload)
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(component=data.get("component"), revision=data.get("revision"))

        if tool_name == "ch_update":
            target, err = _single_target(ctx, args)
            if err:
                return err
            payload = _camel({k: args.get(k) for k in (
                "name", "brand", "location", "threshold", "price", "notes", "product_code", "model"
            )})
            if args.get("stock_delta") is not None:
                payload["stock_delta"] = int(args["stock_delta"])
            if args.get("set_stock") is not None:
                payload["stock"] = int(args["set_stock"])
            if not payload:
                return _fail("没有要修改的字段")
            status, data = _call(ctx, "PATCH", "/api/components/" + urllib.parse.quote(str(target["id"])), payload)
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(component=data.get("component"), stock_change=data.get("stock_change"),
                       revision=data.get("revision"))

        if tool_name == "ch_delete":
            target, err = _single_target(ctx, args)
            if err:
                return err
            status, data = _call(ctx, "DELETE", "/api/components/" + urllib.parse.quote(str(target["id"])))
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(deleted=target.get("name") or target["id"], revision=data.get("revision"))

        if tool_name == "ch_bulk":
            ids = [str(i) for i in args.get("ids") or []]
            if not ids:
                return _fail("缺少 ids")
            payload = {"ids": ids}
            if args.get("remove"):
                payload["remove"] = True
            else:
                patch = _camel(args.get("patch") or {})
                if not patch:
                    return _fail("remove=false 时必须给 patch")
                payload["patch"] = patch
            status, data = _call(ctx, "POST", "/api/components/bulk", payload)
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(updated=data.get("updated"), removed=data.get("removed"), revision=data.get("revision"))

        if tool_name in ("ch_checkout", "ch_inbound"):
            items, err = _stock_items(ctx, args.get("items"))
            if err:
                return err
            payload = {
                "type": "checkout" if tool_name == "ch_checkout" else "inbound",
                "items": items,
                "note": args.get("note") or "",
            }
            status, data = _call(ctx, "POST", "/api/stock/batch", payload)
            if status != 200 or not data.get("success"):
                detail = data.get("details")
                message = data.get("message") or f"HTTP {status}"
                if detail:
                    message += "；" + "; ".join(str(d) for d in detail[:5])
                return _fail(message)
            return _ok(changes=data.get("changes"), revision=data.get("revision"))

        if tool_name == "ch_low_stock":
            status, data = _call(ctx, "GET", "/api/low-stock")
            if status != 200:
                return _fail(data.get("message") or f"HTTP {status}")
            limit = int(args.get("limit") or 50)
            return _ok(count=data.get("count"), items=[_summarize(i) for i in (data.get("items") or [])[:limit]])

        if tool_name == "ch_stats":
            days = int(args.get("days") or 7)
            status, data = _call(ctx, "GET", f"/api/stats?days={days}")
            if status != 200:
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(stats=data.get("stats"))

        if tool_name == "ch_lcsc_search":
            keyword = str(args.get("query") or args.get("keyword") or "").strip()
            if not keyword:
                return _fail("缺少 query")
            payload = {"keyword": keyword}
            for key in ("currPage", "pageSize"):
                if args.get(key) is not None:
                    payload[key] = int(args[key])
            status, data = _call(ctx, "POST", "/api/lcsc/product/search", payload)
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_detail":
            if not args.get("product_id"):
                return _fail("缺少 product_id")
            status, data = _call(ctx, "POST", "/api/lcsc/product/basic", {"productId": args["product_id"]})
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_price":
            codes = _codes(args)
            if not codes:
                return _fail("缺少 codes（立创料号列表，如 C8728）")
            status, data = _call(ctx, "POST", "/api/lcsc/price", {"productCodeList": codes})
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_stock":
            codes = _codes(args)
            if not codes:
                return _fail("缺少 codes（立创料号列表，如 C8728）")
            status, data = _call(ctx, "POST", "/api/lcsc/stock", {"productCodeList": codes})
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_bom_search":
            querys = args.get("querys") or args.get("queries") or []
            if isinstance(querys, str):
                querys = [querys]
            querys = [str(q).strip() for q in querys if str(q).strip()]
            if not querys:
                return _fail("缺少 querys（型号列表）")
            status, data = _call(ctx, "POST", "/api/lcsc/bom/search", {"querys": querys})
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_bom_submit":
            payload = {}
            if args.get("file_path"):
                payload["file_path"] = args["file_path"]
            elif args.get("base64"):
                payload["base64"] = args["base64"]
            else:
                return _fail("缺少 file_path 或 base64")
            if args.get("file_name"):
                payload["file_name"] = args["file_name"]
            if args.get("meta"):
                payload["meta"] = args["meta"]
            status, data = _call(ctx, "POST", "/api/lcsc/bom/submit", payload, timeout=120.0)
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_bom_result":
            if not args.get("bom_uuid"):
                return _fail("缺少 bom_uuid")
            status, data = _call(ctx, "POST", "/api/lcsc/bom/result", {"bomUuid": args["bom_uuid"]})
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_enquiry":
            action = str(args.get("action") or "create").lower()
            if action == "create":
                payload = {}
                for key in ("productId", "productCode", "expectNumber", "expectPrice"):
                    if args.get(key) is not None:
                        payload[key] = args[key]
                if not payload.get("productId") and not payload.get("productCode"):
                    return _fail("create 需要 productId 或 productCode")
                status, data = _call(ctx, "POST", "/api/lcsc/enquiry/create", payload)
            elif action == "info":
                if not args.get("before_enquiry_code"):
                    return _fail("info 需要 before_enquiry_code")
                status, data = _call(ctx, "POST", "/api/lcsc/enquiry/info",
                                     {"beforeEnquiryCode": args["before_enquiry_code"]})
            elif action == "pre_order":
                if not args.get("before_enquiry_code"):
                    return _fail("pre_order 需要 before_enquiry_code")
                status, data = _call(ctx, "POST", "/api/lcsc/enquiry/pre-order",
                                     {"beforeEnquiryCode": args["before_enquiry_code"]})
            else:
                return _fail("action 只支持 create / info / pre_order")
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_lcsc_pre_order":
            products = args.get("products") or []
            if not isinstance(products, list) or not products:
                return _fail("缺少 products（每项含 productCode 或 productId + purchaseNumber）")
            cleaned = []
            for item in products:
                if not isinstance(item, dict):
                    return _fail("products 每项必须是对象")
                if not item.get("productCode") and not item.get("productId"):
                    return _fail("products 每项需要 productCode 或 productId")
                if not item.get("purchaseNumber"):
                    return _fail("products 每项需要 purchaseNumber")
                cleaned.append({k: item[k] for k in ("productId", "productCode", "purchaseNumber") if item.get(k) is not None})
            status, data = _call(ctx, "POST", "/api/lcsc/order/pre-order", {"productList": cleaned})
            if status != 200:
                return _fail(_lcsc_error(status, data))
            return _ok(data=data)

        if tool_name == "ch_orders":
            if args.get("order_code"):
                status, data = _call(ctx, "POST", "/api/lcsc/order/detail", {"orderCode": args["order_code"]})
            else:
                params = _query({"page": args.get("page") or 1, "page_size": args.get("page_size") or 10})
                status, data = _call(ctx, "GET", "/api/lcsc/orders?" + params)
            if status != 200:
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(data=data)

        if tool_name == "ch_import_order":
            if not args.get("order_code"):
                return _fail("缺少 order_code")
            payload = {
                "order_code": args["order_code"],
                "strategy": args.get("strategy") or "inbound",
                "dry_run": bool(args.get("dry_run", True)),
            }
            status, data = _call(ctx, "POST", "/api/lcsc/import", payload, timeout=180.0)
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(result=data)

        if tool_name == "ch_import_xlsx":
            if not args.get("path"):
                return _fail("缺少 path")
            payload = {
                "path": args["path"],
                "strategy": args.get("strategy") or "inbound",
                "dry_run": bool(args.get("dry_run", True)),
            }
            status, data = _call(ctx, "POST", "/api/lcsc/import-xlsx", payload, timeout=120.0)
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(result=data)

        if tool_name == "ch_settings_get":
            status, data = _call(ctx, "GET", "/api/settings")
            if status != 200:
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(settings=data.get("settings"))

        if tool_name == "ch_settings_set":
            patch = args.get("patch")
            if not isinstance(patch, dict) or not patch:
                return _fail("缺少 patch")
            status, data = _call(ctx, "PATCH", "/api/settings", patch)
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(settings=data.get("settings"))

        if tool_name == "ch_credentials":
            payload = {k: args.get(k) for k in ("appId", "accessKey", "secretKey") if args.get(k)}
            if len(payload) < 3:
                return _fail("appId / accessKey / secretKey 都要提供")
            status, data = _call(ctx, "POST", "/api/credentials", payload)
            if status != 200 or not data.get("success"):
                return _fail(data.get("message") or f"HTTP {status}")
            return _ok(configured=data.get("configured"))

        if tool_name == "ch_export":
            fmt = (args.get("format") or "csv").lower()
            if fmt not in ("json", "csv"):
                return _fail("format 只支持 json / csv")
            root = _root(ctx)
            rel = args.get("path") or f"workspace/exports/components-{datetime.now():%Y%m%d-%H%M}.{fmt}"
            target = (root / rel).resolve()
            try:
                target.relative_to(root.resolve())
            except ValueError:
                return _fail("导出路径必须落在 Cortexia 根目录内")
            status, data = _call(ctx, "POST", "/api/export", {"format": fmt}, timeout=30.0)
            if status != 200:
                if isinstance(data, dict):
                    return _fail(data.get("message") or f"HTTP {status}")
                return _fail(f"HTTP {status}")
            content = data.get("raw") if isinstance(data, dict) else None
            if content is None:
                content = json.dumps(data, ensure_ascii=False, indent=2)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return _ok(path=str(target.relative_to(root.resolve())), format=fmt, bytes=len(content.encode("utf-8")))

        return _fail(f"未知工具: {tool_name}")
    except _ServiceError as exc:
        msg = str(exc)
        code = "TIMEOUT" if ("timed out" in msg.lower() or "超时" in msg) else "EXTERNAL_UNAVAILABLE"
        return _fail(f"component-hub 服务不可用: {exc}", code)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"{type(exc).__name__}: {exc}")


def _classify_error(message: str) -> str:
    text = str(message or "")
    low = text.lower()
    if any(k in text for k in ("HTTP 409", "HTTP 423", "HTTP 429")) or any(
            k in low for k in ("busy", "locked", "in use")) or any(
            k in text for k in ("占用", "正在执行", "忙碌")):
        return "BUSY"
    if "HTTP 5" in text:
        return "EXTERNAL_ERROR"
    return ""


def _finalize(tool_name: str, result: dict, ctx) -> dict:
    import cortexia_tool_runtime as tool_runtime

    if not isinstance(result, dict):
        return {"ok": False, "error": f"{tool_name} 返回格式异常",
                "error_code": "INTERNAL"}
    if result.get("ok"):
        evidence: list[dict] = []
        artifacts: list[dict] = []
        status = "success"
        summary = f"{tool_name} 完成"
        if tool_name == "ch_export" and result.get("path"):
            rel = str(result["path"])
            try:
                target = _root(ctx) / rel
                size = target.stat().st_size
                ok = size > 0
            except OSError:
                size, ok = 0, False
            evidence.append({"kind": "file", "ok": ok, "path": rel, "bytes": size})
            artifacts.append({"kind": "file", "path": rel, "bytes": size})
            if not ok:
                status = "partial"
                result["ok"] = False
                result["error_code"] = "VERIFY_FAILED"
                result["error"] = f"导出文件不存在或为空: {rel}"
                summary = result["error"]
            else:
                summary = f"已导出 {rel}（{size} 字节）"
        else:
            evidence.append({"kind": "self", "ok": True, "tool": tool_name,
                             "service": "component-hub"})
        result[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status=status, summary=summary[:200], evidence=evidence,
            artifacts=artifacts)
    else:
        msg = str(result.get("error") or f"{tool_name} 失败")
        code = str(result.get("error_code") or "").strip()
        if not code:
            code = tool_runtime.infer_error_code(msg) or _classify_error(msg) or "INTERNAL"
        if code == "INTERNAL":
            code = _classify_error(msg) or "INTERNAL"
        result["error_code"] = code
        result[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status="timeout" if code == "TIMEOUT" else "failed",
            summary=msg[:200],
            evidence=[{"kind": "self", "ok": False, "tool": tool_name,
                       "error_code": code}],
            error={"category": tool_runtime.error_info(code)["category"],
                   "retryable": tool_runtime.error_info(code)["retryable"],
                   "reason": msg[:500]})
    return result


def execute(tool_name: str, args: dict, ctx) -> dict:
    import cortexia_tool_runtime as tool_runtime

    args = args or {}
    try:
        lock_timeout = 5.0
        try:
            rem = ctx.remaining_ms()
            if rem is not None:
                lock_timeout = max(0.05, min(5.0, rem / 1000.0))
        except Exception:
            pass
        lock_cm = (ctx.lock("component-hub:write", mode="exclusive", timeout_s=lock_timeout)
                   if tool_name in _WRITE_TOOLS and hasattr(ctx, "lock")
                   else contextlib.nullcontext())
        with lock_cm:
            result = _execute_inner(tool_name, args, ctx)
    except tool_runtime.ResourceBusy as exc:
        result = _fail(f"component-hub 正被占用: {exc}", "BUSY")
    except Exception as exc:  # noqa: BLE001
        result = _fail(f"{type(exc).__name__}: {exc}", "INTERNAL")
    return _finalize(tool_name, result, ctx)
