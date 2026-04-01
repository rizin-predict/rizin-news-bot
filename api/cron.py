# -*- coding: utf-8 -*-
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


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        token = _get_bearer_token(self.headers)
        if not _is_authorized(token):
            self._send_json(401, {"detail": "Unauthorized"})
            return

        result = rizin_main.run_digest_send()
        self._send_json(200, result)

