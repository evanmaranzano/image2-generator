"""
本地一键启动：
- 静态托管 index.html 等
- POST /v1/chat/completions  → 反代到 https://www.packyapi.com （注入 API key）
- GET  /proxy/img?url=...    → 下载远端图片（避开浏览器 CORS / 图床 UA 拒绝）

用法：python serve.py     然后浏览器打开 http://127.0.0.1:8765/
"""
import http.server
import socketserver
import urllib.request
import urllib.error
import urllib.parse
import os
import sys
import time
import random
import webbrowser
import threading
import socket

import requests
import urllib3.util.connection as urllib3_connection

API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://www.packyapi.com").rstrip("/")
PORT = int(os.environ.get("PORT", "8765"))
ROOT = os.path.dirname(os.path.abspath(__file__))
UPSTREAM_RETRY_COUNT = 5

# 这台机器的直连出口对部分目标域名的 IPv6 握手会被重置，
# 因此本地代理强制只走 IPv4，避免 requests/Curl 默认先选到失效的 IPv6 路径。
urllib3_connection.allowed_gai_family = lambda: socket.AF_INET


def is_retryable_error(err):
    reason = getattr(err, "reason", err)
    text = str(reason)
    return "10054" in text or "Connection reset" in text or "forcibly closed" in text


def open_with_retry(req, timeout):
    last_err = None
    for attempt in range(UPSTREAM_RETRY_COUNT):
        try:
            headers = dict(req.headers)
            with requests.Session() as session:
                session.trust_env = False
                return session.request(
                    req.method,
                    req.url,
                    data=req.body,
                    headers=headers,
                    timeout=timeout,
                )
        except requests.RequestException as err:
            last_err = err
            if not is_retryable_error(err) or attempt == UPSTREAM_RETRY_COUNT - 1:
                raise
            delay = min(20.0, (2 ** attempt) + random.uniform(0.0, 0.75))
            sys.stderr.write(f"[serve] upstream retry {attempt + 1}/{UPSTREAM_RETRY_COUNT} after {delay:.2f}s\n")
            time.sleep(delay)
    raise last_err


def normalize_content_type(content_type, path):
    if not content_type:
        return "application/json"
    if path in {"/v1/images/edits"}:
        return content_type
    if content_type.startswith("application/json"):
        return "application/json"
    return content_type

ALLOWED_API_PATHS = {"/v1/chat/completions", "/v1/images/generations", "/v1/images/edits"}


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.address_string(), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self):
        if self.path in ALLOWED_API_PATHS:
            return self._proxy_api()
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/proxy/img":
            return self._proxy_img(parsed)
        if parsed.path in {"/", "/index.html"}:
            return self._serve_static_file("index.html", "text/html; charset=utf-8")
        return super().do_GET()

    def _serve_static_file(self, rel_path, content_type):
        full_path = os.path.join(ROOT, rel_path)
        try:
            with open(full_path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except FileNotFoundError:
            self.send_response(404)
            self.end_headers()

    def _proxy_api(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            headers = {
                "Authorization": f"Bearer {API_KEY}",
                "Content-Type": normalize_content_type(
                    self.headers.get("Content-Type", "application/json"),
                    self.path,
                ),
                "User-Agent": "Mozilla/5.0",
            }
            resp = open_with_retry(
                requests.Request(
                    "POST",
                    f"{BASE_URL}{self.path}",
                    data=body,
                    headers=headers,
                ).prepare(),
                timeout=300,
            )
            self.send_response(resp.status_code)
            self._cors()
            self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json; charset=utf-8"))
            self.send_header("Content-Length", str(len(resp.content)))
            self.end_headers()
            self.wfile.write(resp.content)
        except requests.RequestException as e:
            status = getattr(getattr(e, "response", None), "status_code", 502)
            data = getattr(getattr(e, "response", None), "content", None)
            if data is None:
                data = f'{{"error":"local proxy: {str(e)}"}}'.encode("utf-8")
            self.send_response(status if 400 <= status < 600 else 502)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            msg = f'{{"error":"local proxy: {str(e)}"}}'.encode("utf-8")
            self.send_response(502)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

    def _proxy_img(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        target = (qs.get("url") or [""])[0]
        if not target:
            self.send_response(400)
            self.end_headers()
            return
        try:
            r = open_with_retry(
                requests.Request("GET", target, headers={"User-Agent": "Mozilla/5.0"}).prepare(),
                timeout=120,
            )
            data = r.content
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", r.headers.get("Content-Type", "image/png"))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self.send_response(502)
            self.end_headers()
            self.wfile.write(str(e).encode())


class TServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    if not API_KEY:
        print("[serve] 错误：未设置 OPENAI_API_KEY 环境变量。")
        print("        Windows  PowerShell:  $env:OPENAI_API_KEY = 'sk-...'")
        print("        Windows  cmd:         set OPENAI_API_KEY=sk-...")
        print("        macOS / Linux:        export OPENAI_API_KEY=sk-...")
        print("        然后重新运行：python serve.py")
        sys.exit(1)
    server = TServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"[serve] {url}")
    print(f"[serve] root      = {ROOT}")
    print(f"[serve] base_url  = {BASE_URL}")
    print("[serve] Ctrl+C 退出")
    if "--no-open" not in sys.argv:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve] bye")


if __name__ == "__main__":
    main()
