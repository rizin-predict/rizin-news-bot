# -*- coding: utf-8 -*-
"""
ローカル検証用の FastAPI 定義（例: uvicorn api.index:app）。

本番 Vercel は `api/*.py` がファイル名ごとに 1 ルートになるため、
実際のエンドポイントは api/send.py, api/news.py, api/youtube.py, api/odds.py, api/cron.py を参照。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import Body, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

import main as rizin_main

app = FastAPI(title="RIZIN News Bot")


class NewsBody(BaseModel):
    news_limit: int | None = Field(
        default=None,
        ge=1,
        le=rizin_main.NEWS_LIMIT_CAP,
    )


class YoutubeBody(BaseModel):
    youtube_limit: int | None = Field(
        default=None,
        ge=1,
        le=rizin_main.YOUTUBE_LIMIT_CAP,
    )


class DigestBody(BaseModel):
    news_limit: int | None = Field(
        default=None,
        ge=1,
        le=rizin_main.NEWS_LIMIT_CAP,
    )
    youtube_limit: int | None = Field(
        default=None,
        ge=1,
        le=rizin_main.YOUTUBE_LIMIT_CAP,
    )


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
def send_digest(
    authorization: str | None = Header(None),
    body: DigestBody = Body(default_factory=DigestBody),
):
    """従来どおり: ニュース + YouTube のフル配信。JSON で件数指定可（省略時は既定値）。"""
    _verify_bearer(authorization)
    return rizin_main.run_digest_send(
        news_limit=body.news_limit,
        youtube_limit=body.youtube_limit,
    )


@app.post("/news")
def send_news_only(
    authorization: str | None = Header(None),
    body: NewsBody = Body(default_factory=NewsBody),
):
    """最新記事（Googleニュース）のみ Discord に配信。`news_limit` で件数（省略時は既定）。"""
    _verify_bearer(authorization)
    return rizin_main.run_news_only_send(news_limit=body.news_limit)


@app.post("/youtube")
def send_youtube_only(
    authorization: str | None = Header(None),
    body: YoutubeBody = Body(default_factory=YoutubeBody),
):
    """最新 YouTube のみ Discord に配信。`youtube_limit` で件数（省略時は既定）。"""
    _verify_bearer(authorization)
    return rizin_main.run_youtube_only_send(youtube_limit=body.youtube_limit)


@app.post("/odds")
def send_odds_only(authorization: str | None = Header(None)):
    """最新オッズのみ（既定 auto: BFO + The Odds API）。Authorization: Bearer <APP_SECRET>"""
    _verify_bearer(authorization)
    return rizin_main.fetch_and_send_rizin_odds()


@app.get("/health")
def health():
    return {"status": "ok"}

