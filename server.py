#!/usr/bin/env python3
"""Run the local dashboard, or submit a window through its normal HTTP entry point."""
import argparse
import fcntl
import json
import logging
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from adspower import AdsError, Worker
import documents
import ein
import confirmations
from workspace import Conflict, HOME, Invalid, Store

WEB = Path(__file__).resolve().parent / "web"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/imports.js": ("imports.js", "text/javascript; charset=utf-8"),
    "/data.js": ("data.js", "text/javascript; charset=utf-8"),
    "/ein.js": ("ein.js", "text/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}


def number_param(params, key, default=1):
    value = params.get(key, [str(default)])[0]
    if not re.fullmatch(r"[0-9]{1,18}", value) or int(value) < 1:
        raise Invalid("页码或工作表编号无效。")
    return int(value)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Query strings, URLs and credentials do not belong in request logs.

    def respond(self, code, body, mime="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        for key, value in {
            "Content-Type": mime, "Content-Length": str(len(body)), "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
        }.items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def route(self):
        port = self.server.server_port
        host = self.headers.get("Host")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self.respond(403, {"error": "仅支持本机访问。"})
        store, worker = self.server.store, self.server.worker
        path = urlsplit(self.path)
        if self.command == "GET":
            if path.path in ASSETS:
                name, mime = ASSETS[path.path]
                return self.respond(200, (WEB / name).read_bytes(), mime)
            if path.path == "/api/overview":
                return self.respond(200, store.overview())
            if path.path == "/api/applications/defaults":
                return self.respond(200, ein.DEFAULTS)
            if path.path == "/api/confirmation-storage":
                return self.respond(200, confirmations.settings(store))
            match = re.fullmatch(r"/api/applications/([0-9]{1,18})/confirmation", path.path)
            if match:
                try:
                    content = confirmations.read_confirmation(store, int(match[1]))
                except confirmations.ConfirmationError as exc:
                    raise documents.DocumentError(str(exc)) from None
                return self.respond(200, content, "application/pdf")
            match = re.fullmatch(r"/api/data/(fedex|hissn)", path.path)
            if match:
                params = parse_qs(path.query)
                return self.respond(200, documents.document_data(store, match[1], number_param(params, "page"),
                    number_param(params, "size", documents.PAGE_SIZE)))
            match = re.fullmatch(r"/api/data/hissn/([0-9]{1,18})/([0-9]{1,18})/name", path.path)
            if match:
                return self.respond(200, documents.identity_name(store, int(match[1]), int(match[2])))
            if path.path == "/api/imports":
                return self.respond(200, documents.history(store, number_param(parse_qs(path.query), "page")))
            match = re.fullmatch(r"/api/imports/([0-9]{1,18})", path.path)
            if match:
                params = parse_qs(path.query)
                return self.respond(200, documents.preview(store, int(match[1]),
                    number_param(params, "sheet") if "sheet" in params else None, number_param(params, "page")))
            if path.path == "/api/groups":
                try:
                    return self.respond(200, {"groups": worker.groups()})
                except AdsError as exc:
                    return self.respond(502, {"error": str(exc)})
            if path.path == "/api/health":
                try:
                    worker.health()
                except (AdsError, RuntimeError) as exc:
                    return self.respond(200, {"online": False, "message": str(exc)})
                return self.respond(200, {"online": True, "message": "本地 API 已连接"})
            if path.path == "/api/windows":
                params = parse_qs(path.query)
                page = params.get("page", ["1"])[0]
                if not page.isascii() or not page.isdecimal() or len(page) > 9:
                    raise Invalid("页码无效。")
                return self.respond(200, store.records(params.get("q", [""])[0],
                    params.get("state", [""])[0], int(page)))
        if self.command == "POST":
            if self.headers.get("Origin") not in (None, "http://" + host):
                return self.respond(403, {"error": "请求来源无效。"})
            match = re.fullmatch(r"/api/imports/(fedex|hissn)", path.path)
            if match:
                if self.headers.get_content_type() != "application/octet-stream":
                    return self.respond(415, {"error": "请上传 Excel 工作簿。"})
                length = self.headers.get("Content-Length", "")
                if not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > documents.MAX_FILE:
                    return self.respond(413, {"error": "单个文件上限为 32 MB，请拆分后上传。"})
                content = self.rfile.read(int(length))
                if len(content) != int(length):
                    raise Invalid("文件接收不完整，请重新上传。")
                result = documents.import_file(store, match[1], unquote(self.headers.get("X-Filename", "")), content)
                return self.respond(200 if result["duplicate"] else 201, result)
            if self.headers.get_content_type() != "application/json":
                return self.respond(403, {"error": "请求来源或格式无效。"})
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or len(length) > 5 or int(length) > 16384:
                return self.respond(413, {"error": "请求过大或缺少长度。"})
            try:
                data = json.loads(self.rfile.read(int(length)))
            except (ValueError, UnicodeError):
                raise Invalid("JSON 数据无效。") from None
            if not isinstance(data, dict):
                raise Invalid("请求须为 JSON 对象。")
            match = re.fullmatch(r"/api/data/hissn/([0-9]{1,18})/([0-9]{1,18})/name", path.path)
            if match:
                return self.respond(200, documents.update_identity_name(store, int(match[1]), int(match[2]), data))
            if path.path == "/api/settings":
                store.configure(data)
                return self.respond(200, store.overview())
            if path.path == "/api/applications":
                result = ein.queue_batch(store, data)
                worker.signal.set()
                return self.respond(202, result)
            if path.path == "/api/confirmation-storage":
                endpoint, token = data.get("endpoint", ""), data.get("token", "")
                if not isinstance(endpoint, str) or not isinstance(token, str) or len(endpoint) > 4096:
                    raise Invalid("确认信服务器配置无效。")
                try:
                    confirmations.configure(store, endpoint, token, data.get("clear_token") is True)
                except confirmations.ConfirmationError as exc:
                    raise Invalid(str(exc)) from None
                worker.signal.set()
                return self.respond(200, confirmations.settings(store))
            match = re.fullmatch(r"/api/applications/([0-9]{1,18})/upload", path.path)
            if match:
                try:
                    confirmations.queue_upload(store, int(match[1]))
                except (confirmations.ConfirmationError, OSError) as exc:
                    raise documents.DocumentError(str(exc)) from None
                worker.signal.set()
                return self.respond(202, {"id": int(match[1])})
            match = re.fullmatch(r"/api/applications/([0-9]{1,18})/download", path.path)
            if match:
                ein.queue_download(store, int(match[1]))
                worker.signal.set()
                return self.respond(202, {"id": int(match[1])})
            if path.path == "/api/windows":
                jid = store.reserve(data.get("request_id"), data.get("revision"))
                worker.signal.set()
                return self.respond(202, {"id": jid})
            match = re.fullmatch(r"/api/windows/([0-9]{1,18})/retry", path.path)
            if match:
                store.retry(int(match[1]))
                worker.signal.set()
                return self.respond(202, {"id": int(match[1])})
        self.respond(404, {"error": "未找到此页面。"})

    def dispatch(self):
        try:
            self.route()
        except (Conflict, documents.NameConflict) as exc:
            self.respond(409, {"error": str(exc)})
        except (Invalid, documents.DocumentError) as exc:
            self.respond(400, {"error": str(exc)})
        except RuntimeError as exc:
            self.respond(503, {"error": str(exc)})
        except Exception as exc:
            logging.error("HTTP handler failed: %s", type(exc).__name__)
            self.respond(500, {"error": "本地服务处理失败，请稍后重试。"})

    do_GET = do_POST = dispatch


def serve(port, directory):
    store = Store(directory)
    with (directory / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("此数据库已有运行中的服务。") from None
        with ThreadingHTTPServer(("127.0.0.1", port), Handler) as http:
            store.recover()
            http.store, http.worker = store, Worker(store)
            threading.Thread(target=http.worker.run, daemon=True).start()
            print(f"序窗 http://127.0.0.1:{http.server_port}", flush=True)
            http.serve_forever()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=["serve", "start"], default="serve")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--data-dir", type=Path, default=HOME)
    parser.add_argument("--request-id", help="重复提交同一标识只创建一次")
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.port, args.data_dir)
        return
    http = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{args.port}"
    with http.open(base + "/api/overview", timeout=5) as r:
        revision = json.load(r)["revision"]
    request = Request(base + "/api/windows", headers={"Content-Type": "application/json"},
                      data=json.dumps(dict(request_id=args.request_id or str(uuid.uuid4()), revision=revision)).encode())
    with http.open(request, timeout=10) as r:
        print("已提交窗口任务 #" + str(json.load(r)["id"]))


if __name__ == "__main__":
    main()
