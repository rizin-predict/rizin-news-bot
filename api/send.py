# -*- coding: utf-8 -*-
"""Vercel: POST /api/send → ニュース + YouTube 一括。JSON: news_limit / youtube_limit 省略可。"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as rizin_main


def _get_bearer_token(headers) -> str | None:
    auth = headers.get("Authorization")
    if not auth:
        return None
    if not auth.startswith("Bearer "):
        return None
    return auth.split(" ", 1)[1].strip() or None


def _is_authorized(token: str | None) -> bool:
    if not token:
        return False
    app_secret = os.environ.get("APP_SECRET", "").strip()
    cron_secret = os.environ.get("CRON_SECRET", "").strip()
    return (app_secret and token == app_secret) or (cron_secret and token == cron_secret)


def _read_json_body(handler: BaseHTTPRequestHandler) -> dict:
    try:
        length = int(handler.headers.get("Content-Length", 0) or 0)
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()

    def do_POST(self):
        token = _get_bearer_token(self.headers)
        if not _is_authorized(token):
            self._send_json(401, {"detail": "Unauthorized"})
            return

        body = _read_json_body(self)
        nl = body.get("news_limit")
        yl = body.get("youtube_limit")
        if nl is not None:
            try:
                nl = int(nl)
            except (TypeError, ValueError):
                nl = None
        if yl is not None:
            try:
                yl = int(yl)
            except (TypeError, ValueError):
                yl = None

        result = rizin_main.run_digest_send(news_limit=nl, youtube_limit=yl)
        status = 200 if result.get("ok") else 500
        self._send_json(status, result)
