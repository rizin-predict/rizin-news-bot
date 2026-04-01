# -*- coding: utf-8 -*-
"""
Vercel 上の FastAPI。手動配信 POST /send、定期 Cron GET /cron。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Header, HTTPException

import main as rizin_main

app = FastAPI(title="RIZIN News Bot")


def _verify_bearer(authorization: str | None) -> None:
    """APP_SECRET または CRON_SECRET のいずれかと一致すれば可（Vercel Cron は CRON_SECRET）。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ", 1)[1].strip()
    app_secret = os.environ.get("APP_SECRET", "").strip()
    cron_secret = os.environ.get("CRON_SECRET", "").strip()
    if app_secret and token == app_secret:
        return
    if cron_secret and token == cron_secret:
        return
    raise HTTPException(status_code=401, detail="Unauthorized")


@app.get("/cron")
def cron_digest(authorization: str | None = Header(None)):
    """定期実行用（Vercel Cron が GET /api/cron で叩く）。Authorization: Bearer <CRON_SECRET>"""
    _verify_bearer(authorization)
    return rizin_main.run_digest_send()


@app.post("/send")
def send_digest(authorization: str | None = Header(None)):
    """手動配信（スマホ等）。Authorization: Bearer <APP_SECRET>"""
    _verify_bearer(authorization)
    return rizin_main.run_digest_send()


@app.get("/health")
def health():
    return {"status": "ok"}

