"""本地 webhook 接收端：把收到的报文追加到文件，用于验证通知链路。

用法：python tests/recv_webhook.py 9911 out.jsonl
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    out = "webhook.jsonl"

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8", "replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        with open(self.out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(body, ensure_ascii=False) + "\n")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # 静默
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9911
    Handler.out = sys.argv[2] if len(sys.argv) > 2 else "webhook.jsonl"
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()