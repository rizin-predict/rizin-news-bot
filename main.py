# -*- coding: utf-8 -*-
"""
Googleニュース RSS（RIZIN）で最大15件、YouTube Data API v3 で最新動画を取得する。

- Discord: WEB記事（見出し＋リンク・最大15件・2000字以内になるよう分割）→ YouTube（最大15件・同様）。`--youtube-only` で YouTube のみ
- オッズ: 既定 **`auto`** は **Best Fight Odds と（`ODDS_API_KEY` があるとき）The Odds API の両方**を Discord に送る（BFO で空の列があっても API 側に数値があることがある）。`ODDS_AUTO_SINGLE_SOURCE=1` で従来の「どちらか一方だけ」に戻せる。`ODDS_PROVIDER=bfo|the_odds_api` で単一ソース固定可
- 記事 / YouTube の配信件数は `--news-limit` / `--youtube-limit` または API・UI の JSON で指定（上限は NEWS_LIMIT_CAP / YOUTUBE_LIMIT_CAP）
- ニュースは常に RSS 上の最新15件（過去送信との重複は問わない）。同一フィード内の重複キーのみ除外
- 重複送信 OK（送信履歴ファイルは使わない）
- .env: DISCORD_WEBHOOK_URL / YOUTUBE_API_KEY。オッズ: BFO はキー不要 / 第2ソース The Odds API 用に `ODDS_API_KEY`（`auto` かつ dual 時）
"""

import difflib
import os
import pathlib
import re
import sys
import unicodedata
from datetime import datetime
from urllib.parse import urlparse

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

import feedparser
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# ── 設定 ────────────────────────────────────────────
RSS_URL     = "https://news.google.com/rss/search?q=RIZIN&hl=ja&gl=JP&ceid=JP:ja"
MAX_ITEMS   = 15
# 指定時の上限（API / UI / CLI でこれ以上は切り詰め）
NEWS_LIMIT_CAP = 50
YOUTUBE_LIMIT_CAP = 50
# Webhook content は最大2000文字。長いリダイレクトURL対策で動的分割時の目安
DISCORD_MAX_CONTENT_LENGTH = 2000
# 見出し・通番表記のぶんを除き、本文はこの文字数を目安にチャンクする
DISCORD_SAFE_CONTENT_LENGTH = 1300
# 1 行のリンク（Yahoo リダイレクト等）が Discord 全体の上限を圧迫しないよう切り詰める
DISCORD_MAX_URL_LINE_LENGTH = 1500

REPLY_LIMIT  = 120   # リプライ要約部上限(X文字数 / URL 23文字は別計算)

# 親ポスト用ハッシュタグ(コンパクト版)
PARENT_TAGS = "#RIZIN #格闘技 #MMA #総合格闘技 #RIZIN53"

# YouTube Data API v3（search.list / 最新動画）
YOUTUBE_SEARCH_QUERY = "RIZIN"
# 返す本数（除外後にこの件数になるまで API をページング）
YOUTUBE_MAX_RESULTS = 15  # 既定の YouTube 取得件数（指定なし時）
# 1回の search.list で取る上限（除外分を見込んで多めに）
YOUTUBE_SEARCH_PAGE_SIZE = 50
# 直近送信分など除外する videoId（空なら除外なし・重複許可で最新だけ取る場合は空推奨）
YOUTUBE_EXCLUDE_VIDEO_IDS: frozenset[str] = frozenset()
# Shorts/切り抜き除外
YOUTUBE_MIN_DURATION_SECONDS = 61  # 60秒以下を Short 相当として除外
YOUTUBE_EXCLUDE_TITLE_KEYWORDS = (
    "shorts",
    "#shorts",
    "切り抜き",
    "切り抜",
    "ショート",
    "#short",
)

# The Odds API v4（MMA / RIZIN オッズ）
ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports/mma_mixed_martial_arts/odds"
# 取得は既定で bookmakers のみ（ドキュメント: regions と併用時は bookmakers が優先）。BetOnline の掲載と揃えやすい。
# regions のみ取得に戻す場合は環境変数 ODDS_FETCH_MODE=regions
ODDS_REGIONS_DEFAULT = "us,eu,au"
# イベント JSON 内のどれかに「部分一致」すれば採用（The Odds API は多くの場合選手名のみで RIZIN 文字列が無い）
# 例: Landmark 系カードはサイト上は /mma/rizin-landmark-13 だが API には「Landmark」だけが載ることがある
ODDS_MATCH_KEYWORDS_DEFAULT = "RIZIN,RIZIN LANDMARK,LANDMARK"
# 表示・Discord に載せるブックのみ（キー一覧）: https://the-odds-api.com/sports-odds-data/bookmaker-apis.html
# 既定は DraftKings（MMA の掲載が出やすい）。BetOnline のみにしたい場合は環境変数で betonlineag 等
ODDS_BOOKMAKER_KEYS = "draftkings"
ODDS_MARKETS = "h2h"
ODDS_FORMAT = "decimal"
# Discord: 1 メッセージあたり最大 10 embeds
DISCORD_MAX_EMBEDS_PER_MESSAGE = 10

# ── Best Fight Odds / プロバイダ ─────────────────
# auto: 既定は BFO +（ODDS_API_KEY ありなら）The Odds API を続けて Discord 送信。
# ODDS_AUTO_SINGLE_SOURCE=1 で従来の API 優先→BFO フォールバックの単一経路に戻す。
# bfo / the_odds_api で単一ソース固定も可。
ODDS_PROVIDER_DEFAULT = "auto"
BFO_LISTING_URL = "https://www.bestfightodds.com/events/mma"
BFO_SITE_NAME = "Best Fight Odds"
BFO_SITE_URL = "https://www.bestfightodds.com"
# 表のどのスポーツブック列を優先するか（上からフォールバック）。見出しに部分一致
ODDS_BFO_BOOK_PRIORITY_DEFAULT = "FanDuel,DraftKings,Caesars,BetMGM,BetRivers,BetWay"


def clamp_news_limit(n: int | None) -> int:
    """配信する記事件数。未指定時は MAX_ITEMS。"""
    if n is None:
        return MAX_ITEMS
    try:
        v = int(n)
    except (TypeError, ValueError):
        return MAX_ITEMS
    return max(1, min(v, NEWS_LIMIT_CAP))


def clamp_youtube_limit(n: int | None) -> int:
    """配信する YouTube 件数。未指定時は YOUTUBE_MAX_RESULTS。"""
    if n is None:
        return YOUTUBE_MAX_RESULTS
    try:
        v = int(n)
    except (TypeError, ValueError):
        return YOUTUBE_MAX_RESULTS
    return max(1, min(v, YOUTUBE_LIMIT_CAP))


# ── X 文字数カウント ──────────────────────────────────
def _char_cost(ch: str) -> int:
    """Twitter weighted character count の1文字コストを返す。
    以下の範囲は 1、それ以外（日本語・絵文字など）は 2。
      U+0000-U+10FF / U+2000-U+200D / U+2010-U+201F / U+2032-U+2037
    """
    cp = ord(ch)
    if (cp <= 0x10FF
            or 0x2000 <= cp <= 0x200D
            or 0x2010 <= cp <= 0x201F
            or 0x2032 <= cp <= 0x2037):
        return 1
    return 2


def x_len(text: str) -> int:
    """X(Twitter) の正確な weighted character count を返す。
    日本語・全角記号・絵文字 = 2、英数字・基本ラテン = 1。
    """
    return sum(_char_cost(ch) for ch in text)


def trim(text: str, limit: int) -> str:
    """X文字数が limit を超えないよう末尾を '…' で切り詰める。"""
    if x_len(text) <= limit:
        return text
    result = []
    count = 0
    for ch in text:
        cost = _char_cost(ch)
        if count + cost + 2 > limit:   # '…' のコスト(2)を確保
            break
        result.append(ch)
        count += cost
    return "".join(result) + "…"


# ── RSS 取得 ─────────────────────────────────────────
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


_YAHOO_SKIP = {
    "www.yahoo.co.jp", "support.yahoo-net.jp", "search.yahoo.co.jp",
    "shopping.yahoo.co.jp", "auctions.yahoo.co.jp", "news.google.com",
    "login.yahoo.co.jp", "accounts.yahoo.co.jp",
    "chiebukuro.yahoo.co.jp", "map.yahoo.co.jp", "finance.yahoo.co.jp",
    "travel.yahoo.co.jp", "paypaymall.yahoo.co.jp", "store.yahoo.co.jp",
}


def resolve_url(entry: dict) -> str:
    """記事 URL を解決する。

    1) Google News の RSS リンクはリダイレクト先が実記事になることが多いので最優先で追う。
    2) 失敗時は Yahoo 検索のヒットから最初の有効 URL。
    3) それでもダメなら RSS の元 URL。
    """
    title = entry.get("title", "").split(" - ")[0].strip()
    fallback_url = entry.get("rss_url", entry.get("url", ""))

    if not title:
        return fallback_url

    # Google News → 実記事へのリダイレクト（Yahoo 検索の誤ヒットを防ぐ）
    if fallback_url and "news.google.com" in fallback_url:
        try:
            r = requests.get(
                fallback_url,
                headers={"User-Agent": _UA},
                timeout=15,
                allow_redirects=True,
            )
            final = r.url
            if final and "news.google.com" not in final:
                return final
        except Exception:
            pass

    try:
        r = requests.get(
            "https://search.yahoo.co.jp/search",
            params={"p": title[:50], "fr": "top_ga1_sa"},
            headers={"User-Agent": _UA},
            timeout=10,
        )
        for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"', r.text):
            url = m.group(1)
            domain = re.search(r"https?://([^/]+)", url)
            if domain and domain.group(1) not in _YAHOO_SKIP:
                return url
    except Exception:
        pass

    return fallback_url


def get_sorted_rss_entries():
    """RSS を取得し、日付の新しい順に並べたエントリ一覧を返す。"""
    headers = {"User-Agent": _UA}
    resp = requests.get(RSS_URL, headers=headers, timeout=30)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)

    def pub_time(e):
        return e.get("published_parsed") or e.get("updated_parsed") or ()

    return sorted(parsed.entries, key=pub_time, reverse=True)


def _format_date_label_jp(dt: datetime) -> str:
    """例: 2026年3月30日（月日は先頭ゼロなし）。"""
    return f"{dt.year}年{dt.month}月{dt.day}日"


def _date_label_no_year(date_label: str) -> str:
    """「2026年3月31日」→「3月31日」（年を除く）。親ポスト用。"""
    s = (date_label or "").strip()
    if not s:
        return ""
    return re.sub(r"^\d{4}年", "", s)


def _rss_entry_date_label(feed_entry) -> str:
    """RSS エントリの公開日を日本語ラベルで返す。無ければ空文字。"""
    t = feed_entry.get("published_parsed") or feed_entry.get("updated_parsed")
    if not t:
        return ""
    try:
        dt = datetime(*t[:6])
        return _format_date_label_jp(dt)
    except (TypeError, ValueError):
        return ""


def _rss_media_name(full_title: str, feed_source) -> str:
    """記事の媒体名。source.title があれば優先、なければタイトル末尾の「 - 〇〇」。"""
    if isinstance(feed_source, dict):
        t = feed_source.get("title")
        if t and str(t).strip():
            return str(t).strip()
    parts = (full_title or "").split(" - ")
    if len(parts) >= 2:
        return parts[-1].strip()
    return ""


def fetch_new_entries(sorted_entries, *, max_items: int | None = None) -> list[dict]:
    """過去送信は見ず、RSS の新しい順に最大 max_items 件（未指定時は MAX_ITEMS）。同一内容の重複キーのみ除外。"""
    limit = clamp_news_limit(max_items)
    entries = []
    seen_clean: set[str] = set()

    for e in sorted_entries:
        title = (e.get("title") or "").strip()
        url = (e.get("link") or "").strip()
        src = (e.get("source") or {}).get("href", "")
        key = dedup_key(title)

        if "rizinff.com" in src:
            continue

        if title and key not in seen_clean:
            src_obj = e.get("source") or {}
            entries.append(
                {
                    "title": title,
                    "url": url,
                    "rss_url": url,
                    "source_href": src,
                    "date_label": _rss_entry_date_label(e),
                    "media_name": _rss_media_name(title, src_obj),
                }
            )
            seen_clean.add(key)

        if len(entries) >= limit:
            break
    return entries


# ── YouTube Data API v3 ───────────────────────────────
def fetch_youtube_latest_videos(api_key: str, *, max_results: int | None = None) -> list[dict]:
    """キーワード検索で動画のみ・日付降順。除外 ID を飛ばし最大 max_results 件（未指定時は YOUTUBE_MAX_RESULTS）。"""
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    if not api_key or not str(api_key).strip():
        return []

    target_n = clamp_youtube_limit(max_results)

    try:
        youtube = build("youtube", "v3", developerKey=api_key, cache_discovery=False)
    except Exception as e:
        print(f"YouTube クライアント生成エラー: {e}")
        return []

    def _is_excluded_by_title(title: str) -> bool:
        t = (title or "").lower()
        return any(k in t for k in YOUTUBE_EXCLUDE_TITLE_KEYWORDS)

    def _parse_iso8601_duration_seconds(duration: str) -> int | None:
        # 例: PT4M13S / PT59S / PT1H2M
        m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration or "")
        if not m:
            return None
        h = int(m.group(1) or 0)
        mm = int(m.group(2) or 0)
        s = int(m.group(3) or 0)
        return h * 3600 + mm * 60 + s

    def _fetch_durations_seconds(video_ids: list[str]) -> dict[str, int | None]:
        """videos.list で duration をまとめて取得する（最大50件）。"""
        if not video_ids:
            return {}
        # videos.list は 1 回で最大 50 ID
        req = youtube.videos().list(part="contentDetails", id=",".join(video_ids))
        res = req.execute()
        out_map: dict[str, int | None] = {}
        for item in res.get("items", []):
            vid = item.get("id")
            dur = ((item.get("contentDetails") or {}).get("duration") or "").strip()
            out_map[vid] = _parse_iso8601_duration_seconds(dur)
        # 返ってこなかったIDもキーを作っておく
        for vid in video_ids:
            out_map.setdefault(vid, None)
        return out_map

    out: list[dict] = []
    next_token: str | None = None

    try:
        while len(out) < target_n:
            req = youtube.search().list(
                part="snippet",
                q=YOUTUBE_SEARCH_QUERY,
                type="video",
                order="date",
                maxResults=YOUTUBE_SEARCH_PAGE_SIZE,
                pageToken=next_token,
            )
            res = req.execute()

            items = res.get("items", [])
            # まず ID を集めて duration を一括取得（Shorts を弾くため）
            page_ids: list[str] = []
            for item in items:
                vid = (item.get("id") or {}).get("videoId")
                if vid:
                    page_ids.append(vid)
            dur_map = _fetch_durations_seconds(page_ids)

            for item in items:
                vid = (item.get("id") or {}).get("videoId")
                sn = item.get("snippet") or {}
                title = (sn.get("title") or "").strip()
                if not vid:
                    continue
                if vid in YOUTUBE_EXCLUDE_VIDEO_IDS:
                    continue
                if _is_excluded_by_title(title):
                    continue
                sec = dur_map.get(vid)
                if sec is not None and sec < YOUTUBE_MIN_DURATION_SECONDS:
                    continue

                date_label = _youtube_snippet_date_label(sn)
                channel_title = (sn.get("channelTitle") or "").strip()
                out.append(
                    {
                        "video_id": vid,
                        "title": title,
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "date_label": date_label,
                        "channel_title": channel_title,
                    }
                )
                if len(out) >= target_n:
                    break
            next_token = res.get("nextPageToken")
            if not next_token or len(out) >= target_n:
                break
    except HttpError as e:
        print(f"YouTube API エラー: {e}")
        return []
    except Exception as e:
        print(f"YouTube 取得エラー: {e}")
        return []

    return out


def _youtube_snippet_date_label(snippet: dict) -> str:
    """snippet.publishedAt (ISO8601) を「YYYY年M月D日」（ローカル日付）に。"""
    iso = (snippet or {}).get("publishedAt")
    if not iso:
        return ""
    try:
        s = iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return _format_date_label_jp(dt)
    except (TypeError, ValueError):
        return ""


def _youtube_headline_bracket(date_label: str, channel_title: str) -> str:
    """【3月31日（チャンネル名）】形式。年は _date_label_no_year で除去。"""
    md = _date_label_no_year((date_label or "").strip())
    ch = (channel_title or "").strip()
    if md and ch:
        return f"【{md}（{ch}）】"
    if md:
        return f"【{md}】"
    if ch:
        return f"【{ch}】"
    return ""


# ── 親ポスト用タイトル短縮（重複排除用） ───────────────
def short_title(full: str) -> str:
    """重複チェック用: 媒体名・接頭辞を除去して記事の核心だけ返す。"""
    core = full.split(" - ")[0].strip()
    core = re.sub(r"\s*[（(][^）)]+[）)]\s*$", "", core).strip()
    core = re.sub(r"^【[ＲR][ＩI][ＺZ][ＩI][ＮN][^】]*】\s*", "", core).strip()
    return core


def dedup_key(full: str) -> str:
    """同一記事判定用キー（! と ！ など表記ゆれを吸収）。"""
    s = unicodedata.normalize("NFKC", short_title(full))
    s = s.replace("!", "！").replace("?", "？")
    return s.strip()


# 選手名として扱わないカタカナ語（メディア・地名・一般語）
_NAME_EXCLUDE = {
    # 階級・役職・一般語
    "ライト", "バンタム", "フライ", "スーパー", "ガール", "ドクター",
    "ファイター", "ニュース", "スタッフ", "ファン", "アンバサダー",
    "リング", "ランジェリー", "マジック", "ドーム", "ブース", "グッズ",
    "オークション", "ビューイング", "パブリック", "クラブ", "コラボ",
    "シリーズ", "スタイル", "コメント", "ジャック", "ボルテージ",
    "キャスター", "ハイレグ", "ショット", "カード", "ラウンド",
    "イベント", "センター", "チャンネル", "マーケット",
    "タイトル", "チャンピオン", "キャリア", "デビュー", "リマッチ",
    "インパクト", "アナウンス", "プレゼンツ", "ダイレクト",
    # 地名・国名
    "アジア", "ベルギー", "アメリカ", "ブラジル", "ロシア", "タジキスタン",
    "ウズベキスタン", "カザフスタン", "アフリカ",
    # メディア・団体名
    "オリコン", "オリコンニュース", "スポニチ", "スポニチアネックス",
    "イーファイト", "ゴング", "ニッカン", "スポーツブル", "サンスポ",
    "ライブドアニュース", "ライブドア", "ヤフーニュース", "ブートレビュー",
    "マッチ", "リマッチ", "トーナメント", "ベテラン", "チャリチャリ",
    "シェアサイクルサービス", "コラボレーション", "インタビュー", "プレゼンツ",
    "スポーツブル", "ジャパン", "プレゼント", "アナウンス", "ダイレクト",
    "クリア", "フェイスオフ", "リーチ", "ジェリービーンズスタイル",
    "コラボリカバリーウェア", "リカバリーウェア", "ウェア", "スタイル",
    "ビジョン", "ランキング", "オファー", "スーパーファイト",
    "メニューニュース", "カップ", "ハーフ",
    "ブレイキングダウン", "ブレイキン", "ブレイク",
    "ユーチューブ", "ツイッター", "インスタ",
}


def extract_fighter_names(entries: list[dict]) -> list[str]:
    """タイトル群からカタカナの選手名を抽出して返す（重複なし・出現順）。"""
    seen: set[str] = set()
    names: list[str] = []
    for e in entries:
        for m in re.finditer(r"[ァ-ヶー]{3,}", e["title"]):
            n = m.group()
            if n not in _NAME_EXCLUDE and n not in seen:
                names.append(n)
                seen.add(n)
    return names


# ── 要約生成 ─────────────────────────────────────────
def make_summary(title: str) -> str:
    """タイトルのキーワードから120文字以内の3行解説を返す。"""
    t = title

    if "平本" in t and ("秋元" in t or "NG" in t or "東京ドーム" in t):
        s = (
            "最も熱望のカードに「現実」の壁。\n"
            "だがこの焦らしが実現の爆発力を何倍にも膨らませる。\n"
            "CEOの言葉の行間に火種はある——目を離すな！"
        )
    elif "ジョリー" in t or "平本丈" in t:
        s = (
            "カメラの外でも魂が剥き出し——それがファイターだ。\n"
            "会見後に詰め寄る姿は試合の激闘を予言している。\n"
            "RIZIN.53、ジョリーは絶対に見逃せない！"
        )
    elif "リングドクター" in t or "舞台裏" in t:
        s = (
            "リングの裏で命を守る戦士が静かに闘っている。\n"
            "一秒の判断が選手の未来を変える——もう一人の格闘家だ。\n"
            "この『見えない部分』こそRIZINのすごさ！"
        )
    elif "RIZINガール" in t or "就任" in t or "グラビア" in t:
        s = (
            "新たな顔がRIZINに新しい風を吹き込む！\n"
            "格闘技の熱気と彼女の輝きが重なり会場のボルテージが跳ね上がる。\n"
            "リングサイドに立つその日が今から楽しみでしかない！"
        )
    elif "ランジェリー" in t or "Hカップ" in t or "Ｈカップ" in t or "ショット" in t:
        s = (
            "RIZINはリングの内外で話題を独占する——これが『RIZIN力』だ。\n"
            "SNSをジャックする破壊力はさすがすぎる。\n"
            "格闘技の入口は何でもいい。気づいたらハマるのがRIZINだ！"
        )
    elif "秋元" in t and "平本蓮" in t:
        s = (
            "「やらなくていい」——その言葉を全部燃料に変えるのが本物のファイター。\n"
            "秋元強真の熱望は格闘技の純粋な魂そのもの。\n"
            "この覚悟がいつか最高の試合を生む。目を逸らすな！"
        )
    elif "広報" in t or "アンバサダー" in t or "2ショット" in t:
        s = (
            "格闘技とエンタメの融合——それがRIZINの最大の武器。\n"
            "美しすぎる2ショットがSNSを制圧し新規層を引き込む。\n"
            "彼女たちもまたRIZINという物語の主役だ！"
        )
    elif "BreakingDown" in t or "榊原" in t:
        s = (
            "群雄割拠の格闘技界で榊原CEOは何を語ったのか——その言葉は重い。\n"
            "新勢力の台頭を受け止めRIZINらしさを貫く姿勢が熱い。\n"
            "トップの哲学が揺るがない限りRIZINの炎は消えない！"
        )
    elif "神戸" in t or "ノジモフ" in t or "グスタボ" in t or "太田" in t:
        s = (
            "5月10日・神戸に全格闘技ファンよ集結せよ！\n"
            "王者の初防衛戦、復活劇、UFC帰り挑戦者——全カードに物語がある。\n"
            "このラインナップを見て興奮しない格闘技ファンはいない！"
        )
    elif "浅倉" in t or "出産" in t or "ベビ" in t:
        s = (
            "あの激闘の記憶が鮮明なファイターが今度は母として新たな戦いに挑む。\n"
            "「ベビ爆誕」——このパワーワードに込められた幸福感よ。\n"
            "浅倉カンナさん、おめでとう！新しい命に最大の祝福を！"
        )
    else:
        s = (
            "RIZINから目が離せないニュースが飛び込んできた！\n"
            "格闘技ファンなら絶対にチェックしたい情報だ。\n"
            "詳細はリンクから——読めばテンションが爆上がりする！"
        )

    # 120文字を超えていたら自動トリム
    return trim(s, REPLY_LIMIT)


def make_summaries(entries: list[dict]) -> list[str]:
    return [make_summary(e["title"]) for e in entries]


# ── 親ポスト生成 ──────────────────────────────────────
def news_row_line(e: dict) -> str:
    """1記事の見出し行（末尾の「 - 媒体名」は落とす）。Discord 送信時は ** をエスケープすること。"""
    body = (e.get("title") or "").split(" - ")[0].strip()
    dl = (e.get("date_label") or "").strip()
    media = (e.get("media_name") or "").strip()
    if dl:
        md = _date_label_no_year(dl)
        if media:
            return f"🔥 【{md}（{media}）】{body}"
        return f"🔥 【{md}】{body}"
    return f"🔥 {body}"


def make_parent_post(entries: list[dict]) -> str:
    """ターミナル用: RIZINニュース + 各行 🔥 【M月D日（媒体名）】本文（省略なし）。"""
    header = "RIZINニュース\n\n"
    row_lines = [news_row_line(e) for e in entries]

    base_post = header + "\n".join(row_lines)
    base_tags = "\n\n" + PARENT_TAGS
    name_tags = ""
    for name in extract_fighter_names(entries):
        name_tags += f" #{name}"

    return base_post + base_tags + name_tags


# ── 表示 ─────────────────────────────────────────────
SEP  = "=" * 60
SEP2 = "-" * 60


def display(entries: list[dict], summaries: list[str]) -> None:
    parent = make_parent_post(entries)
    parent_chars = x_len(parent)

    print(SEP)
    print(f"【出力形式1】親ポスト用（文字数制限なし / 全{parent_chars}文字）")
    print(SEP)
    print(parent)

    print()
    print(SEP)
    print("【出力形式2】リプライ用（要約+URL）")
    print(SEP)

    n = len(entries)
    for i, (e, s) in enumerate(zip(entries, summaries), 1):
        print()
        print(SEP2)
        print(f"  リプライ {i}/{n}")
        print(SEP2)
        print(e['url'])

    print()
    print(SEP)


def display_youtube(videos: list[dict]) -> None:
    """YouTube の見出し＋リンクをターミナルに表示する。"""
    if not videos:
        return
    n = len(videos)
    print(SEP)
    print(f"【YouTube】キーワード「{YOUTUBE_SEARCH_QUERY}」見出し{n}件＋リンク{n}件")
    print(SEP)
    print("【見出し】")
    for i, v in enumerate(videos, 1):
        head = v["title"]
        bracket = _youtube_headline_bracket(
            v.get("date_label") or "",
            v.get("channel_title") or "",
        )
        if bracket:
            print(f"  {i}. {bracket}{head}")
        else:
            print(f"  {i}. {head}")
    print("【リンク】")
    for v in videos:
        print(f"  {v['url']}")
    print()


# ── Best Fight Odds（HTML・サイト名を通知に明記）────────────────
def _odds_provider_normalized() -> str:
    v = (os.getenv("ODDS_PROVIDER") or ODDS_PROVIDER_DEFAULT).strip().lower()
    if v in ("auto", "", "default"):
        return "auto"
    if v in ("bfo", "bestfightodds", "best_fight_odds"):
        return "bfo"
    if v in ("the_odds_api", "oddsapi", "theoddsapi"):
        return "the_odds_api"
    return "auto"


def _odds_primary_book_label() -> str:
    k = (ODDS_BOOKMAKER_KEYS.split(",")[0] or "draftkings").strip().lower()
    nick = {
        "draftkings": "DraftKings",
        "fanduel": "FanDuel",
        "betonlineag": "BetOnline.ag",
        "betmgm": "BetMGM",
        "pinnacle": "Pinnacle",
    }
    return nick.get(k, k or "book")


def _odds_event_has_h2h_price(event: dict) -> bool:
    for bm in event.get("bookmakers") or []:
        if not isinstance(bm, dict):
            continue
        for mkt in bm.get("markets") or []:
            if not isinstance(mkt, dict):
                continue
            if (mkt.get("key") or "") != "h2h":
                continue
            for o in mkt.get("outcomes") or []:
                if isinstance(o, dict) and o.get("price") is not None:
                    return True
    return False


def _events_have_h2h_prices(events: list[dict]) -> bool:
    return any(_odds_event_has_h2h_price(e) for e in events if isinstance(e, dict))


def _bfo_snapshot_has_filled_odds(snapshot: dict | None) -> bool:
    if not snapshot:
        return False
    for f in snapshot.get("fights") or []:
        if not isinstance(f, dict):
            continue
        if (f.get("american_a") or "").strip() and (f.get("american_b") or "").strip():
            return True
    return False


def _select_rizin_odds_auto() -> dict:
    """The Odds API → BFO の順で、いま数値が取れる経路を選ぶ（送信はしない）。"""
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    key = (os.getenv("ODDS_API_KEY") or "").strip()
    api_events: list[dict] | None = None
    api_err: str | None = None

    if key:
        try:
            api_events = fetch_rizin_odds_events(key)
            if api_events and _events_have_h2h_prices(api_events):
                return {"final": "api", "events": api_events, "snapshot": None}
        except Exception as exc:
            api_err = str(exc)
            api_events = []

    snap: dict | None = None
    try:
        snap = fetch_bfo_rizin_snapshot()
    except Exception:
        snap = None

    if snap and _bfo_snapshot_has_filled_odds(snap):
        return {"final": "bfo", "events": None, "snapshot": snap, "note": api_err or ""}

    if api_events and len(api_events) > 0:
        return {"final": "api", "events": api_events, "snapshot": None, "note": api_err or ""}

    if snap:
        return {"final": "bfo", "events": None, "snapshot": snap, "note": api_err or ""}

    if key:
        return {"final": "api", "events": api_events or [], "snapshot": None, "note": api_err or ""}

    return {"final": "bfo", "events": None, "snapshot": None}


def _bfo_book_priority_list() -> list[str]:
    raw = (os.getenv("ODDS_BFO_BOOK_PRIORITY") or "").strip()
    if not raw:
        raw = ODDS_BFO_BOOK_PRIORITY_DEFAULT
    return [p.strip() for p in raw.split(",") if p.strip()]


def _bfo_clean_fighter_name(raw: str) -> str:
    return re.sub(r"^\s*\d+\s+", "", (raw or "").strip()).strip()


def _bfo_short_book_label(head_cell: str) -> str:
    h = (head_cell or "").split("$")[0].strip()
    return h or "?"


def _bfo_td_moneyline(tr, col_idx: int) -> str:
    tds = tr.select("td")
    if col_idx < 0 or col_idx >= len(tds):
        return ""
    sp = tds[col_idx].select_one('span[id^="oID"]')
    return (sp.get_text(strip=True) if sp else "").strip()


def _parse_american_int(s: str) -> int | None:
    if not s:
        return None
    t = re.sub(r"[^\d\-+]", "", s.replace("−", "-"))
    if not t or t in ("+", "-"):
        return None
    try:
        return int(t)
    except ValueError:
        return None


def _american_int_to_decimal(ai: int) -> float:
    if ai == 0:
        return 1.0
    if ai > 0:
        return 1.0 + ai / 100.0
    return 1.0 + 100.0 / float(-ai)


def _american_text_to_bairitsu(s: str) -> str:
    ai = _parse_american_int(s)
    if ai is None:
        return "—"
    return _decimal_price_to_bairitsu(_american_int_to_decimal(ai))


def _american_text_to_decimal_float(s: str) -> float | None:
    ai = _parse_american_int(s)
    if ai is None:
        return None
    return _american_int_to_decimal(ai)


def _bfo_header_labels(ot) -> list[str]:
    rows = ot.select("thead tr")
    if not rows:
        return []
    return [th.get_text(" ", strip=True) for th in rows[-1].select("th")]


def _bfo_env_override_event_path() -> str | None:
    """一覧が取れない・パスが変わったとき用。`/events/...` またはイベント URL 全体。"""
    raw = (os.getenv("BFO_RIZIN_EVENT_PATH") or os.getenv("BFO_RIZIN_EVENT_URL") or "").strip()
    if not raw:
        return None
    if re.match(r"^https?://", raw, re.I):
        path = (urlparse(raw).path or "").strip()
        return path if path.startswith("/events/") else None
    if raw.startswith("/events/"):
        return raw
    if raw.startswith("events/"):
        return "/" + raw
    return None


def _bfo_listing_find_rizin_event_path(html: str) -> str | None:
    """MMA 一覧 HTML から RIZIN カードの相対パスを1つ返す（見つからなければ None）。"""
    if not html:
        return None
    # 引用符どちらでも（BFO の HTML 変更に追従）
    m = re.search(r'href=(["\'])(/events/rizin[^"\']*)\1', html, re.IGNORECASE)
    if m:
        return m.group(2)
    m2 = re.search(r'href="(/events/rizin[^"]*)"', html, re.IGNORECASE)
    if m2:
        return m2.group(1)
    # 見出しは「Rizin」、slug に rizin が無いケースは稀だが、一覧 DOM を走査
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return None
    for div in soup.select("div.table-div"):
        a = div.select_one(".table-header a")
        if not a:
            continue
        href = (a.get("href") or "").strip()
        if not href.startswith("/events/"):
            continue
        h1 = a.select_one("h1")
        title = h1.get_text(strip=True) if h1 else ""
        if "rizin" in href.lower() or "rizin" in title.lower():
            return href
    return None


def _bfo_pick_book_column(heads: list[str], tr_a, tr_b, priority: list[str]) -> tuple[int, str]:
    def pair_at(idx: int) -> tuple[str, str]:
        return _bfo_td_moneyline(tr_a, idx), _bfo_td_moneyline(tr_b, idx)

    for name in priority:
        for i, h in enumerate(heads):
            if "prop" in h.lower():
                continue
            if name.lower() not in h.lower():
                continue
            oa, ob = pair_at(i)
            if oa and ob:
                return i, _bfo_short_book_label(h)

    for i, h in enumerate(heads):
        if i == 0 or "prop" in h.lower():
            continue
        oa, ob = pair_at(i)
        if oa and ob:
            return i, _bfo_short_book_label(h)
    return -1, ""


def fetch_bfo_rizin_snapshot() -> dict | None:
    """Best Fight Odds の MMA 一覧から RIZIN イベントを1つ選び、勝敗オッズを読む。"""
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    rel = _bfo_env_override_event_path()
    if not rel:
        r = requests.get(
            BFO_LISTING_URL,
            headers={"User-Agent": _UA},
            timeout=25,
        )
        r.raise_for_status()
        rel = _bfo_listing_find_rizin_event_path(r.text)
    if not rel:
        return None

    page_url = f"{BFO_SITE_URL}{rel}" if rel.startswith("/") else rel
    r2 = requests.get(page_url, headers={"User-Agent": _UA}, timeout=25)
    r2.raise_for_status()
    soup = BeautifulSoup(r2.text, "html.parser")
    title_el = soup.select_one(".table-header a h1") or soup.select_one(".table-header h1")
    event_title = title_el.get_text(strip=True) if title_el else "RIZIN"
    date_el = soup.select_one(".table-header-date")
    date_label = date_el.get_text(strip=True) if date_el else ""

    tables = soup.select("table.odds-table")
    if not tables:
        return {
            "provider": "best_fight_odds",
            "event_title": event_title,
            "event_url": page_url,
            "date_label": date_label,
            "fights": [],
            "site_name": BFO_SITE_NAME,
            "site_root_url": BFO_SITE_URL,
        }

    ot = max(tables, key=lambda x: len(x.select("thead th")))
    heads = _bfo_header_labels(ot)
    priority = _bfo_book_priority_list()
    fighter_rows: list = []
    for tr in ot.select("tbody tr"):
        th = tr.select_one('th[scope="row"]')
        if not th or not th.select_one('a[href^="/fighters/"]'):
            continue
        fighter_rows.append(tr)

    fights: list[dict] = []
    for i in range(0, len(fighter_rows) - 1, 2):
        tr_a, tr_b = fighter_rows[i], fighter_rows[i + 1]
        tha = tr_a.select_one("th")
        thb = tr_b.select_one("th")
        name_a = _bfo_clean_fighter_name(tha.get_text(" ", strip=True) if tha else "")
        name_b = _bfo_clean_fighter_name(thb.get_text(" ", strip=True) if thb else "")
        col_idx, book_label = _bfo_pick_book_column(heads, tr_a, tr_b, priority)
        oa = _bfo_td_moneyline(tr_a, col_idx) if col_idx >= 0 else ""
        ob = _bfo_td_moneyline(tr_b, col_idx) if col_idx >= 0 else ""
        fights.append(
            {
                "fighter_a": name_a,
                "fighter_b": name_b,
                "american_a": oa,
                "american_b": ob,
                "sportsbook_column": book_label or "（数値なし）",
            }
        )

    return {
        "provider": "best_fight_odds",
        "event_title": event_title,
        "event_url": page_url,
        "date_label": date_label,
        "fights": fights,
        "site_name": BFO_SITE_NAME,
        "site_root_url": BFO_SITE_URL,
    }


def build_bfo_discord_embeds(snapshot: dict) -> list[dict]:
    """Best Fight Odds スナップショットから embed を組む（サイト名・参照ブックを明記）。"""
    site = snapshot.get("site_name") or BFO_SITE_NAME
    root = snapshot.get("site_root_url") or BFO_SITE_URL
    title = (snapshot.get("event_title") or "RIZIN").replace("**", "＊＊")
    url = (snapshot.get("event_url") or "").strip()
    date_label = (snapshot.get("date_label") or "").strip()

    desc_parts = [
        f"**データ元:** [{site}]({root})（集約オッズサイト）",
        f"**カード:** [{title}]({url})" if url else f"**カード:** {title}",
    ]
    if date_label:
        desc_parts.append(f"**開催日（サイト表記）:** {date_label}")
    desc_parts.append(
        "**表示:** 〇=本命（低オッズ）△=対戦相手（高オッズ）。"
        "列は `ODDS_BFO_BOOK_PRIORITY` で優先。"
    )

    embed: dict = {
        "title": f"📊 {title}",
        "description": "\n".join(desc_parts)[:4096],
        "color": 0x2ECC71,
        "fields": [],
        "footer": {
            "text": f"{site} · 〇=本命 △=対戦相手 · アメリカン→decimal",
        },
    }

    for f in snapshot.get("fights") or []:
        fa = (f.get("fighter_a") or "?").replace("**", "＊＊")
        fb = (f.get("fighter_b") or "?").replace("**", "＊＊")
        book = (f.get("sportsbook_column") or "").replace("**", "＊＊")
        aa, ab = f.get("american_a") or "", f.get("american_b") or ""
        da = _american_text_to_decimal_float(aa)
        db = _american_text_to_decimal_float(ab)
        lines = [
            f"**参照ブック列:** {book}",
            _marufu_pair_text(fa, da, fb, db),
        ]
        if aa or ab:
            lines.append(f"_American: {aa or '—'} / {ab or '—'}_")
        embed["fields"].append(
            {
                "name": f"🥊 {fa} vs {fb}"[:256],
                "value": "\n".join(lines)[:1024],
                "inline": False,
            }
        )

    return [embed]


def send_bfo_rizin_to_discord(snapshot: dict | None, *, message_intro: str | None = None) -> None:
    """Best Fight Odds 由来のオッズを Discord に送る。"""
    import time

    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        raise ValueError(".env に DISCORD_WEBHOOK_URL が設定されていません。")

    default_intro = (
        f"📊 **RIZIN オッズ更新**（データ元: **{BFO_SITE_NAME}** · "
        "サイト掲載のスポーツブック列を1つ引用）"
    )

    if not snapshot:
        embed = {
            "title": "📊 RIZIN オッズ",
            "description": (
                f"**データ元:** [{BFO_SITE_NAME}]({BFO_SITE_URL})\n"
                "MMA 一覧から **RIZIN** イベント（`/events/…` の **rizin** スラッグ／見出し）を特定できませんでした。\n"
                "一覧がボット対策で欠ける環境では **`BFO_RIZIN_EVENT_PATH=/events/rizin-…`**（または **`BFO_RIZIN_EVENT_URL`**）の指定を試してください。"
            )[:4096],
            "color": 0x95A5A6,
            "footer": {"text": f"{BFO_SITE_NAME}（bestfightodds.com）"},
        }
        payload: dict = {"embeds": [embed]}
        if message_intro:
            payload["content"] = message_intro
        _post_discord_webhook_json(webhook_url, payload)
        print("Best Fight Odds: 該当なしを Discord に通知しました")
        return

    if not snapshot.get("fights"):
        eu = snapshot.get("event_url") or ""
        et = snapshot.get("event_title") or "RIZIN"
        embed = {
            "title": "📊 RIZIN オッズ",
            "description": (
                f"**データ元:** [{BFO_SITE_NAME}]({BFO_SITE_URL})\n"
                f"**カード:** [{et}]({eu})\n"
                "対戦表はあるが、**勝敗オッズのセルが空**か、解析できませんでした。"
            )[:4096],
            "color": 0x95A5A6,
            "footer": {"text": f"{BFO_SITE_NAME}（bestfightodds.com）"},
        }
        payload = {"embeds": [embed]}
        if message_intro:
            payload["content"] = message_intro
        _post_discord_webhook_json(webhook_url, payload)
        print("Best Fight Odds: オッズ空を Discord に通知しました")
        return

    embeds = build_bfo_discord_embeds(snapshot)
    for i in range(0, len(embeds), DISCORD_MAX_EMBEDS_PER_MESSAGE):
        chunk = embeds[i : i + DISCORD_MAX_EMBEDS_PER_MESSAGE]
        payload = {"embeds": chunk}
        if i == 0:
            payload["content"] = message_intro or default_intro
        _post_discord_webhook_json(webhook_url, payload)
        print(
            f"Best Fight Odds Discord 送信完了 ({i // DISCORD_MAX_EMBEDS_PER_MESSAGE + 1} 通目・embed {len(chunk)} 件)"
        )
        time.sleep(0.5)


def display_bfo_rizin_preview(snapshot: dict | None) -> None:
    if not snapshot:
        print(f"{BFO_SITE_NAME} の一覧に RIZIN イベントが見つかりませんでした。")
        return
    print(SEP)
    print(f"【{BFO_SITE_NAME}】{snapshot.get('event_title')}")
    print(snapshot.get("event_url") or "")
    print(f"対戦 {len(snapshot.get('fights') or [])} 件")
    print(SEP)


# ── The Odds API（MMA / RIZIN）──────────────────────────
def _odds_match_keyword_list() -> list[str]:
    """環境変数 ODDS_MATCH_KEYWORDS（カンマ区切り）または既定。比較は大文字化して部分一致。"""
    raw = (os.getenv("ODDS_MATCH_KEYWORDS") or "").strip()
    if not raw:
        raw = ODDS_MATCH_KEYWORDS_DEFAULT
    out: list[str] = []
    for part in raw.split(","):
        p = part.strip()
        if p:
            out.append(p.upper())
    return out if out else ["RIZIN"]


def _text_matches_any_keyword(s: str, keywords_upper: list[str]) -> bool:
    u = (s or "").upper()
    return any(k in u for k in keywords_upper)


def _jsonish_contains_any_keyword(obj, keywords_upper: list[str], _depth: int = 0) -> bool:
    """イベント JSON 内のいずれかの文字列に、キーワードのいずれかが部分一致するか。"""
    if _depth > 40:
        return False
    if isinstance(obj, str):
        return _text_matches_any_keyword(obj, keywords_upper)
    if isinstance(obj, dict):
        return any(
            _jsonish_contains_any_keyword(v, keywords_upper, _depth + 1) for v in obj.values()
        )
    if isinstance(obj, list):
        return any(
            _jsonish_contains_any_keyword(v, keywords_upper, _depth + 1) for v in obj
        )
    return False


def _event_matches_odds_keyword_filter(event: dict, keywords_upper: list[str]) -> bool:
    """対戦名・ブック名、またはイベント JSON 内のいずれかにマッチキーワードが含まれる試合。"""
    home = event.get("home_team") or ""
    away = event.get("away_team") or ""
    if _text_matches_any_keyword(home, keywords_upper) or _text_matches_any_keyword(
        away, keywords_upper
    ):
        return True
    for bm in event.get("bookmakers") or []:
        if not isinstance(bm, dict):
            continue
        if _text_matches_any_keyword(
            bm.get("title") or "", keywords_upper
        ) or _text_matches_any_keyword(bm.get("key") or "", keywords_upper):
            return True
    return _jsonish_contains_any_keyword(event, keywords_upper)


def _odds_norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


def _bfo_name_for_api_match(raw: str) -> str:
    """BFO 表記を API 突合用に整える（番号・括弧ニックネーム等を落とす）。"""
    t = _bfo_clean_fighter_name(raw)
    t = re.sub(r"\([^)]*\)", "", t)
    t = re.sub(r"\[[^]]*\]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _odds_name_similarity(a: str, b: str) -> float:
    x = _odds_norm_name(a)
    y = _odds_norm_name(b)
    if not x or not y:
        return 0.0
    return float(difflib.SequenceMatcher(None, x, y).ratio())


def _fighter_name_tokens(s: str) -> set[str]:
    t = _odds_norm_name(s)
    parts = re.split(r"[^\w\u3040-\u30ff\u3400-\u4dbf]+", t, flags=re.UNICODE)
    return {p for p in parts if len(p) >= 2}


def _fighter_loose_match(side: str, card_name: str) -> bool:
    """API の home/away と BFO の選手名が同一とみなせるか（API に RIZIN 表記が無いときの突合用）。"""
    s = _odds_norm_name(side)
    c = _odds_norm_name(card_name)
    if not s or not c:
        return False
    if s == c:
        return True
    if len(c) >= 3 and c in s:
        return True
    if len(s) >= 3 and s in c:
        return True
    st = _fighter_name_tokens(side)
    ct = _fighter_name_tokens(card_name)
    if st & ct:
        return True
    # BFO と API で表記がずれるとき（長いトークンが片方にのみ含まれる）
    for tok in ct:
        if len(tok) >= 4 and tok in s:
            return True
    for tok in st:
        if len(tok) >= 4 and tok in c:
            return True
    return False


def _bfo_fuzzy_ratio_min() -> float:
    raw0 = (os.getenv("ODDS_BFO_NAME_FUZZY_RATIO") or "0.82").strip().lower()
    if raw0 in ("0", "false", "no", "off"):
        return 1.0
    num = (os.getenv("ODDS_BFO_NAME_FUZZY_RATIO") or "0.82").strip() or "0.82"
    try:
        v = float(num)
    except ValueError:
        v = 0.82
    if v <= 0:
        return 1.0
    return max(0.5, min(1.0, v))


def _event_matches_bfo_fight_pair(event: dict, fa: str, fb: str) -> bool:
    h = event.get("home_team") or ""
    a = event.get("away_team") or ""
    if (
        (_fighter_loose_match(h, fa) and _fighter_loose_match(a, fb))
        or (_fighter_loose_match(h, fb) and _fighter_loose_match(a, fa))
    ):
        return True
    thr = _bfo_fuzzy_ratio_min()
    if thr >= 1.0:
        return False
    o1 = _odds_name_similarity(h, fa) >= thr and _odds_name_similarity(a, fb) >= thr
    o2 = _odds_name_similarity(h, fb) >= thr and _odds_name_similarity(a, fa) >= thr
    return o1 or o2


def _diag_count_events_with_bfo_token_overlap(feed: list, fights: list[dict]) -> int:
    """BFO 名から 3 文字以上のトークンが、feed のいずれかのイベントの対戦名に含まれる件数。"""
    tokens: set[str] = set()
    for f in fights:
        if not isinstance(f, dict):
            continue
        for k in ("fighter_a", "fighter_b"):
            raw = _bfo_name_for_api_match(f.get(k) or "")
            for t in _fighter_name_tokens(raw):
                if len(t) >= 3:
                    tokens.add(t.lower())
    if not tokens:
        return 0
    n = 0
    for e in feed:
        if not isinstance(e, dict):
            continue
        blob = _odds_norm_name(
            (e.get("home_team") or "") + " " + (e.get("away_team") or "")
        )
        if any(tok in blob for tok in tokens):
            n += 1
    return n


def _append_events_matching_bfo_snapshot(
    feed: list,
    fights: list[dict],
    allowed: frozenset[str],
    seen_ids: set[str],
    out: list[dict],
) -> None:
    """キーワードで拾えなかったとき、BFO の対戦名と API の home/away を照合して追補。

    優先ブックに行が無い場合は他ブックの h2h を表示する（`_discord_any_book_h2h`）。
    """
    for e in feed:
        if not isinstance(e, dict):
            continue
        eid = (e.get("id") or "").strip()
        if eid and eid in seen_ids:
            continue
        ok = False
        for f in fights:
            if not isinstance(f, dict):
                continue
            fa = _bfo_name_for_api_match(f.get("fighter_a") or "")
            fb = _bfo_name_for_api_match(f.get("fighter_b") or "")
            if not fa or not fb:
                continue
            if _event_matches_bfo_fight_pair(e, fa, fb):
                ok = True
                break
        if not ok:
            continue
        if eid:
            seen_ids.add(eid)
        fe = _filter_event_bookmakers_to_allowed(e, allowed)
        if not fe.get("bookmakers"):
            fe = dict(e)
            fe["_discord_any_book_h2h"] = True
        out.append(fe)


def _fetch_mma_odds_regions_feed(api_key: str) -> list[dict]:
    """bookmakers 無し・regions のみで MMA オッズ一覧（掲載試合が広い）。API クォータに注意。"""
    regions = (os.getenv("ODDS_REGIONS") or "").strip() or ODDS_REGIONS_DEFAULT
    params = {
        "apiKey": api_key,
        "markets": ODDS_MARKETS,
        "oddsFormat": ODDS_FORMAT,
        "regions": regions,
    }
    resp = requests.get(ODDS_API_BASE, params=params, timeout=25)
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


def _filter_event_bookmakers_to_allowed(event: dict, allowed: frozenset[str]) -> dict:
    """イベントの bookmakers を allowed のキーだけに絞る（表示用）。浅いコピー。"""
    out = dict(event)
    bms = []
    for bm in event.get("bookmakers") or []:
        if not isinstance(bm, dict):
            continue
        key = (bm.get("key") or "").strip().lower()
        if key and key in allowed:
            bms.append(bm)
    out["bookmakers"] = bms
    return out


def _odds_allowed_bookmaker_key_set() -> frozenset[str]:
    return frozenset(
        k.strip().lower()
        for k in ODDS_BOOKMAKER_KEYS.split(",")
        if k.strip()
    )


def fetch_rizin_odds_events(
    api_key: str,
    *,
    bookmakers: str = ODDS_BOOKMAKER_KEYS,
    bfo_snapshot: dict | None = None,
    diagnostics: dict | None = None,
) -> list[dict]:
    """The Odds API から MMA オッズを取得し、キーワードに合致する試合のみ返す（単体呼び出し可）。

    既定は `bookmakers=BetOnline` で取得（`ODDS_FETCH_MODE=regions` で従来の regions のみに切替）。
    試合の絞り込みは `ODDS_MATCH_KEYWORDS`（既定に RIZIN / Landmark 系を含む）。
    API の JSON には「RIZIN」が無く選手名のみのことが多いため、キーワードで 0 件のとき
    `bfo_snapshot`（Best Fight Odds の対戦表）があれば、選手名の突き合わせで追補する
    （`ODDS_BFO_NAME_MATCH=0` で無効化）。

    **bookmakers 指定の1回目取得では、対象ブックが付いていない試合が一覧に載らない**ことがある。
    その場合は **regions のみの追加取得**（`ODDS_BFO_BROAD_REGIONS_FALLBACK` 既定1）で広い一覧から BFO 名突合する。

    キーワードでも拾えない場合は `ODDS_EXTRA_EVENT_IDS`（The Odds API の event id カンマ区切り）で追補可能。
    その後 `bookmakers` 引数で許可したブック以外は落として返す（突合後は他ブック表示可）。
    """
    key = (api_key or "").strip()
    if not key:
        raise ValueError("api_key が空です。環境変数 ODDS_API_KEY を設定してください。")

    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    bm_arg = (bookmakers or ODDS_BOOKMAKER_KEYS).strip()
    fetch_mode = (os.getenv("ODDS_FETCH_MODE") or "").strip().lower()
    regions = (os.getenv("ODDS_REGIONS") or "").strip() or ODDS_REGIONS_DEFAULT

    params: dict = {
        "apiKey": key,
        "markets": ODDS_MARKETS,
        "oddsFormat": ODDS_FORMAT,
    }
    # The Odds API: bookmakers と regions の両方指定時は bookmakers が優先。既定は BetOnline のみ指定。
    if fetch_mode == "regions":
        params["regions"] = regions
    else:
        params["bookmakers"] = bm_arg

    keywords_upper = _odds_match_keyword_list()
    resp = requests.get(ODDS_API_BASE, params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if diagnostics is not None:
        diagnostics["primary_fetch_mode"] = "regions" if fetch_mode == "regions" else "bookmakers"
        diagnostics["primary_fetch_param"] = regions if fetch_mode == "regions" else bm_arg

    if not isinstance(data, list):
        if diagnostics is not None:
            diagnostics["mma_first_fetch_count"] = 0
        return []

    if diagnostics is not None:
        diagnostics["mma_first_fetch_count"] = sum(1 for x in data if isinstance(x, dict))

    allowed = frozenset(k.strip().lower() for k in bm_arg.split(",") if k.strip())

    out: list[dict] = []
    seen_ids: set[str] = set()
    for e in data:
        if not isinstance(e, dict):
            continue
        if not _event_matches_odds_keyword_filter(e, keywords_upper):
            continue
        eid = (e.get("id") or "").strip()
        if eid:
            seen_ids.add(eid)
        out.append(_filter_event_bookmakers_to_allowed(e, allowed))

    data2: list | None = None
    data_broad: list = []
    extra_ids = (os.getenv("ODDS_EXTRA_EVENT_IDS") or "").strip()
    if extra_ids:
        p2 = dict(params)
        p2["eventIds"] = extra_ids
        r2 = requests.get(ODDS_API_BASE, params=p2, timeout=20)
        r2.raise_for_status()
        data2 = r2.json()
        if isinstance(data2, list):
            for e in data2:
                if not isinstance(e, dict):
                    continue
                eid = (e.get("id") or "").strip()
                if eid and eid in seen_ids:
                    continue
                if eid:
                    seen_ids.add(eid)
                out.append(_filter_event_bookmakers_to_allowed(e, allowed))

    bfo_match = (os.getenv("ODDS_BFO_NAME_MATCH") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    if not out and bfo_match and bfo_snapshot:
        fights = bfo_snapshot.get("fights") or []
        if fights:
            _append_events_matching_bfo_snapshot(data, fights, allowed, seen_ids, out)
            if isinstance(data2, list):
                _append_events_matching_bfo_snapshot(data2, fights, allowed, seen_ids, out)

    broad_ok = (os.getenv("ODDS_BFO_BROAD_REGIONS_FALLBACK") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    # bookmakers 指定のときは一覧が狭いので、regions の広い一覧でもう一度 BFO 名突合する
    if (
        not out
        and broad_ok
        and bfo_match
        and bfo_snapshot
        and fetch_mode != "regions"
    ):
        fights = bfo_snapshot.get("fights") or []
        if fights:
            try:
                data_broad = _fetch_mma_odds_regions_feed(key)
            except Exception as exc:
                if diagnostics is not None:
                    diagnostics["regions_fallback_error"] = str(exc)
                data_broad = []
            if diagnostics is not None:
                diagnostics["mma_regions_feed_count"] = len(data_broad)
            _append_events_matching_bfo_snapshot(
                data_broad, fights, allowed, seen_ids, out
            )

    if diagnostics is not None:
        diagnostics["result_count"] = len(out)
        fights_d = (bfo_snapshot or {}).get("fights") or []
        diagnostics["bfo_fights_for_match"] = len(fights_d)
        if (
            fetch_mode == "regions"
            and diagnostics.get("mma_regions_feed_count") is None
        ):
            diagnostics["mma_regions_feed_count"] = diagnostics.get(
                "mma_first_fetch_count"
            )
        if not out and fights_d:
            feeds: list[list] = [[e for e in data if isinstance(e, dict)]]
            if isinstance(data2, list):
                feeds.append([e for e in data2 if isinstance(e, dict)])
            if data_broad:
                feeds.append(data_broad)
            ov_max = 0
            for fd in feeds:
                ov_max = max(ov_max, _diag_count_events_with_bfo_token_overlap(fd, fights_d))
            diagnostics["bfo_token_overlap_event_count"] = ov_max
            diagnostics["bfo_fuzzy_ratio_applied"] = _bfo_fuzzy_ratio_min()
    return out


def _fmt_commence_jp(iso: str) -> str:
    if not iso:
        return ""
    try:
        s = iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M (現地時刻)")
    except (TypeError, ValueError):
        return iso


def _decimal_price_to_bairitsu(price) -> str:
    """API の decimal オッズ（払戻倍率）を四捨五入して「〇.〇〇倍」の文字列にする。"""
    try:
        p = float(price)
        p = round(p, 2)
        return f"{p:.2f}倍"
    except (TypeError, ValueError):
        s = str(price).strip()
        return f"{s}倍" if s else "—"


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


def _h2h_decimal_pair_for_sides(
    home_team: str, away_team: str, outcomes: list,
) -> tuple[float | None, float | None]:
    """home / away に対応する decimal オッズ（名前照合、失敗時は先頭2件）。"""
    hp: float | None = None
    ap: float | None = None
    hl = _norm_name(home_team)
    al = _norm_name(away_team)
    for o in outcomes or []:
        if not isinstance(o, dict) or o.get("price") is None:
            continue
        try:
            pv = float(o["price"])
        except (TypeError, ValueError):
            continue
        n = _norm_name(o.get("name") or "")
        if not n:
            continue
        if hl and (hl == n or hl in n or n in hl):
            hp = pv
        elif al and (al == n or al in n or n in al):
            ap = pv
    if hp is not None and ap is not None:
        return hp, ap
    vals: list[float] = []
    for o in outcomes or []:
        if not isinstance(o, dict) or o.get("price") is None:
            continue
        try:
            vals.append(float(o["price"]))
        except (TypeError, ValueError):
            continue
        if len(vals) >= 2:
            break
    if hp is None and len(vals) >= 1:
        hp = vals[0]
    if ap is None:
        if len(vals) >= 2:
            ap = vals[1]
        elif len(vals) == 1 and hp is None:
            hp = vals[0]
    return hp, ap


def _marufu_pair_text(
    name_first: str,
    dec_first: float | None,
    name_second: str,
    dec_second: float | None,
) -> str:
    """2行。並びは常に第1選手→第2選手。低オッズ（本命）に〇、高オッズに△。"""
    n1 = (name_first or "?").replace("**", "＊＊")
    n2 = (name_second or "?").replace("**", "＊＊")

    def value_part(p: float | None) -> str:
        if p is None:
            return "—"
        return f"{round(float(p), 2):.2f}倍"

    if dec_first is None or dec_second is None:
        s1, s2 = "〇", "△"
    elif abs(dec_first - dec_second) < 1e-9:
        s1, s2 = "〇", "△"
    elif dec_first < dec_second:
        s1, s2 = "〇", "△"
    else:
        s1, s2 = "△", "〇"

    return f"{s1}{n1}: {value_part(dec_first)}\n{s2}{n2}: {value_part(dec_second)}"


def _outcomes_to_marufu_block(home_team: str, away_team: str, outcomes: list) -> str:
    """h2h を 〇△2行テキストに。"""
    hp, ap = _h2h_decimal_pair_for_sides(home_team, away_team, outcomes)
    h = (home_team or "?").replace("**", "＊＊")
    a = (away_team or "?").replace("**", "＊＊")
    return _marufu_pair_text(h, hp, a, ap)


def _build_single_match_embed(event: dict) -> dict:
    """Discord Embed 1 件分（1 試合）。"""
    home = (event.get("home_team") or "?").replace("**", "＊＊")
    away = (event.get("away_team") or "?").replace("**", "＊＊")
    commence = _fmt_commence_jp((event.get("commence_time") or "").strip())

    allowed = _odds_allowed_bookmaker_key_set()
    any_book = bool(event.get("_discord_any_book_h2h"))
    fields: list[dict] = []
    for bm in event.get("bookmakers") or []:
        if not isinstance(bm, dict):
            continue
        bk = (bm.get("key") or "").strip().lower()
        if not any_book and bk and bk not in allowed:
            continue
        btitle = (bm.get("title") or bm.get("key") or "book").strip()
        btitle = btitle.replace("**", "＊＊")
        for mkt in bm.get("markets") or []:
            if not isinstance(mkt, dict):
                continue
            if (mkt.get("key") or "") != "h2h":
                continue
            body = _outcomes_to_marufu_block(home, away, mkt.get("outcomes") or [])
            if not body.strip():
                continue
            # Discord field: name <=256, value <=1024
            fname = btitle[:256]
            fval = body[:1024]
            fields.append({"name": fname, "value": fval, "inline": False})
            break

    desc_parts: list[str] = []
    if commence:
        desc_parts.append(f"**開始:** {commence}")
    if not fields:
        desc_parts.append("*h2h（勝敗）オッズ行が取得できませんでした。*")
    embed: dict = {
        "title": f"🥊 {home} vs {away}",
        "color": 0xE67E22,
        "fields": fields[:25],
    }
    if desc_parts:
        embed["description"] = "\n".join(desc_parts)[:4096]
    foot = (
        "The Odds API · 優先ブック外のオッズを表示 · 〇=本命 △=対戦相手"
        if any_book
        else f"The Odds API · {_odds_primary_book_label()} · 〇=本命（低オッズ）△=対戦相手（高オッズ）"
    )
    embed["footer"] = {"text": foot}
    return embed


def build_rizin_odds_discord_embeds(events: list[dict]) -> list[dict]:
    """フィルタ済みイベントから Discord embed 辞書のリストを生成する。"""
    return [_build_single_match_embed(e) for e in events if isinstance(e, dict)]


def display_rizin_odds_preview(events: list[dict]) -> None:
    """ターミナルに RIZIN 該当試合の一覧を表示する。"""
    if not events:
        print("RIZIN に該当するオッズ試合はありませんでした。")
        return
    print(SEP)
    print(f"【RIZIN オッズプレビュー】The Odds API · {len(events)} 試合")
    print(SEP)
    for i, ev in enumerate(events, 1):
        h = ev.get("home_team") or "?"
        a = ev.get("away_team") or "?"
        print(f"  {i}. {h} vs {a}")
    print()


def _odds_api_empty_embed_title(diag: dict | None) -> str:
    """0 件 embed のタイトル。トークン重なり 0 なら結論がはっきりしているので短くする。"""
    if diag is not None and diag.get("bfo_token_overlap_event_count") == 0:
        return "📊 The Odds API — 該当なし（一覧に選手名が出ない）"
    return "📊 RIZIN オッズ（The Odds API）"


def _odds_api_empty_embed_description(bl: str, diag: dict | None) -> str:
    """The Odds API が 0 件のときの説明文（キーワードだけに依存しない）。"""
    if diag is not None and diag.get("bfo_token_overlap_event_count") == 0:
        n = diag.get("mma_first_fetch_count")
        bfo_n = diag.get("bfo_fights_for_match")
        head = []
        if n is not None:
            head.append(f"MMA 一覧 **{n}** 件を取得し、")
        if bfo_n is not None:
            head.append(f"BFO **{bfo_n}** 対戦と突合しましたが、")
        head_s = "".join(head) if head else ""
        return (
            f"{head_s}"
            "**BFO の選手名（3文字以上の断片）が、The Odds API のどの対戦名にも含まれませんでした。**\n\n"
            "**結論:** この API の MMA データには **その RIZIN カードがおそらく載っていません**（掲載地域・ブック・プロモの都合）。"
            " キーワードやファジー比較だけでは直りません。\n\n"
            "**次の一手:** the-odds-api で **event id** が取れるなら **ODDS_EXTRA_EVENT_IDS**。"
            " 無理なら **オッズは [1/2] Best Fight Odds のみ**で十分です。"
        )[:4096]

    lines = [
        "**状況:** The Odds API から、キーワード（**ODDS_MATCH_KEYWORDS**）と **BFO 対戦名の突合**のあとも、該当する試合がありませんでした。",
        "",
        "**よくある原因**",
        "・**ODDS_BOOKMAKER_KEYS** で指定したブックの行が無い試合は、初回の `bookmakers` 取得の**一覧に含まれない**ことがあります（続けて regions の広い一覧から突合しています）。",
        "・API 側の MMA に **そのカード自体が未掲載**（地域・ブック・時期による）。",
        "・BFO と API で **選手名の表記**が大きく違い、突合できない（**ODDS_BFO_NAME_FUZZY_RATIO** で緩和可）。",
        "",
    ]
    if diag:
        pmode = diag.get("primary_fetch_mode") or "?"
        pparam = diag.get("primary_fetch_param") or ""
        n0 = diag.get("mma_first_fetch_count")
        n1 = diag.get("mma_regions_feed_count")
        bfo_n = diag.get("bfo_fights_for_match")
        if n0 is not None:
            lines.append(
                f"**診断:** 初回取得 MMA 件数 **{n0}**（モード: `{pmode}` / `{pparam}`）"
            )
        if n1 is not None:
            lines.append(f"**診断:** regions 追取得の件数 **{n1}**")
        if diag.get("regions_fallback_error"):
            err = str(diag["regions_fallback_error"])[:180]
            lines.append(f"**診断:** regions 追取得エラー `{err}`")
        if bfo_n is not None:
            lines.append(f"**診断:** BFO からの対戦行 **{bfo_n}** 件を突合に使用")
        overlap = diag.get("bfo_token_overlap_event_count")
        if overlap is not None:
            lines.append(
                f"**診断:** BFO 選手名トークン（3文字以上）が API 一覧の**どこかの対戦名に現れる**イベント **{overlap}** 件"
            )
            if overlap == 0:
                lines.append(
                    "→ **解釈:** この一覧に RIZIN 側の選手が**ほぼ載っていない**可能性が高いです（The Odds API の MMA にそのカードが無い／表記が完全に別系）。"
                )
            else:
                lines.append(
                    "→ **解釈:** 名前の断片はありますが **対戦ペア**として一致しませんでした。しきい値を下げる: **ODDS_BFO_NAME_FUZZY_RATIO=0.74** など。"
                )
        fr = diag.get("bfo_fuzzy_ratio_applied")
        if fr is not None and fr < 1.0:
            lines.append(
                f"**診断:** ファジー突合しきい値 **{fr:.2f}**（無効化: **ODDS_BFO_NAME_FUZZY_RATIO=0**）"
            )
        lines.append("")
    lines.extend(
        [
            "**試すこと:** **ODDS_EXTRA_EVENT_IDS** / **ODDS_MATCH_KEYWORDS** に選手名 / **ODDS_FETCH_MODE=regions** / **ODDS_BFO_NAME_FUZZY_RATIO** の調整。",
        ]
    )
    return "\n".join(lines)[:4096]


def send_rizin_odds_to_discord(
    events: list[dict],
    *,
    message_intro: str | None = None,
    skip_empty_notification: bool = False,
    odds_empty_diagnostics: dict | None = None,
) -> None:
    """RIZIN オッズを Discord Embed で送信する。"""
    import time

    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        raise ValueError(".env に DISCORD_WEBHOOK_URL が設定されていません。")

    bl = _odds_primary_book_label()
    default_intro = f"📊 **RIZIN オッズ更新**（The Odds API · {bl} · 〇.〇〇倍表記）"

    if not events:
        if skip_empty_notification:
            print("RIZIN オッズ: The Odds API 該当なし（通知スキップ）")
            return
        embed = {
            "title": _odds_api_empty_embed_title(odds_empty_diagnostics),
            "description": _odds_api_empty_embed_description(bl, odds_empty_diagnostics),
            "color": 0x95A5A6,
            "footer": {"text": f"The Odds API · {bl}"},
        }
        payload: dict = {"embeds": [embed]}
        if message_intro:
            payload["content"] = message_intro
        _post_discord_webhook_json(webhook_url, payload)
        print("RIZIN オッズ: 該当なしを Discord に通知しました")
        return

    embeds = build_rizin_odds_discord_embeds(events)
    for i in range(0, len(embeds), DISCORD_MAX_EMBEDS_PER_MESSAGE):
        chunk = embeds[i : i + DISCORD_MAX_EMBEDS_PER_MESSAGE]
        payload: dict = {"embeds": chunk}
        if i == 0:
            payload["content"] = message_intro or default_intro
        _post_discord_webhook_json(webhook_url, payload)
        print(f"RIZIN オッズ Discord 送信完了 ({i // DISCORD_MAX_EMBEDS_PER_MESSAGE + 1} 通目・embed {len(chunk)} 件)")
        time.sleep(0.5)


def _post_discord_webhook_json(webhook_url: str, payload: dict) -> None:
    """Discord Webhook に JSON ボディ（embeds 可）を POST する。"""
    resp = requests.post(webhook_url, json=payload, timeout=15)
    resp.raise_for_status()


def _odds_auto_single_source_enabled() -> bool:
    v = (os.getenv("ODDS_AUTO_SINGLE_SOURCE") or "").strip().lower()
    return v in ("1", "true", "yes", "on")


def fetch_and_send_rizin_odds() -> dict:
    """オッズ取得 → Discord Embed 通知。

    既定 `auto` は **Best Fight Odds を常に送り**、`ODDS_API_KEY` があれば続けて **The Odds API**
    （the-odds-api.com のスポーツブック集約データ）も送る。`ODDS_AUTO_SINGLE_SOURCE=1` で
    従来の「API 優先→BFO フォールバック」の単一経路に戻せる。
    """
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    prov = _odds_provider_normalized()

    if prov == "bfo":
        try:
            snap = fetch_bfo_rizin_snapshot()
            send_bfo_rizin_to_discord(snap)
            n = len((snap or {}).get("fights") or [])
            return {
                "ok": True,
                "provider": "best_fight_odds",
                "fight_count": n,
                "source": "bestfightodds.com",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if prov == "the_odds_api":
        key = os.getenv("ODDS_API_KEY") or ""
        if not key.strip():
            return {"ok": False, "error": "ODDS_API_KEY が未設定です（the_odds_api モード）。"}
        try:
            events = fetch_rizin_odds_events(key.strip())
            send_rizin_odds_to_discord(events)
        except requests.HTTPError as e:
            return {
                "ok": False,
                "error": f"odds api http: {e.response.status_code if e.response else e}",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "event_count": len(events), "source": "the-odds-api.com"}

    # auto
    if _odds_auto_single_source_enabled():
        try:
            sel = _select_rizin_odds_auto()
            if sel["final"] == "api":
                send_rizin_odds_to_discord(sel["events"] or [])
                return {
                    "ok": True,
                    "provider": "the_odds_api",
                    "event_count": len(sel["events"] or []),
                    "source": "the-odds-api.com",
                    "mode": "auto_single",
                }
            send_bfo_rizin_to_discord(sel.get("snapshot"))
            return {
                "ok": True,
                "provider": "best_fight_odds",
                "fight_count": len((sel.get("snapshot") or {}).get("fights") or []),
                "source": "bestfightodds.com",
                "mode": "auto_single",
            }
        except requests.HTTPError as e:
            return {
                "ok": False,
                "error": f"odds api http: {e.response.status_code if e.response else e}",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    key = (os.getenv("ODDS_API_KEY") or "").strip()
    bl = _odds_primary_book_label()

    snap: dict | None = None
    try:
        snap = fetch_bfo_rizin_snapshot()
    except Exception as exc:
        print(f"Best Fight Odds: 取得エラー ({exc})")
        snap = None

    bfo_intro = (
        f"📊 **RIZIN オッズ [1/2]** — **{BFO_SITE_NAME}** "
        "（bestfightodds.com · サイト掲載のスポーツブック列を1つ引用）"
        if key
        else (
            f"📊 **RIZIN オッズ更新** — **{BFO_SITE_NAME}** "
            "（bestfightodds.com · スポーツブック列を1つ引用）"
        )
    )
    try:
        send_bfo_rizin_to_discord(snap, message_intro=bfo_intro)
    except Exception as exc:
        return {"ok": False, "error": f"bfo discord: {exc}"}

    api_n = 0
    if key:
        api_intro = (
            "📊 **RIZIN オッズ [2/2]** — **The Odds API** "
            f"（the-odds-api.com · {bl} · 〇.〇〇倍表記）"
        )
        try:
            api_diag: dict = {}
            events = fetch_rizin_odds_events(
                key, bfo_snapshot=snap, diagnostics=api_diag
            )
            api_n = len(events)
            send_rizin_odds_to_discord(
                events,
                message_intro=api_intro,
                skip_empty_notification=False,
                odds_empty_diagnostics=api_diag if not events else None,
            )
        except requests.HTTPError as e:
            print(
                f"The Odds API: HTTP エラー ({e.response.status_code if e.response else e})"
            )
        except Exception as exc:
            print(f"The Odds API: スキップ ({exc})")

    return {
        "ok": True,
        "provider": "auto_dual",
        "fight_count": len((snap or {}).get("fights") or []),
        "event_count_api": api_n,
        "sources": ["bestfightodds.com", "the-odds-api.com"] if key else ["bestfightodds.com"],
    }


# ── Discord 送信 ──────────────────────────────────────
def _discord_shorten_url_line(url: str) -> str:
    """1 メッセージ内のリンク行用。極端に長い URL は省略（クリックできない場合あり）。"""
    u = (url or "").strip()
    m = DISCORD_MAX_URL_LINE_LENGTH
    if len(u) <= m:
        return u
    return u[: m - 1] + "…"


def send_to_discord(message: str) -> None:
    """Discord Webhook に 1 件のメッセージを送信する（下位API）。"""
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        raise ValueError(".env に DISCORD_WEBHOOK_URL が設定されていません。")
    if len(message) > DISCORD_MAX_CONTENT_LENGTH:
        message = message[: DISCORD_MAX_CONTENT_LENGTH - 8] + "\n…(省略)"
    resp = requests.post(webhook_url, json={"content": message}, timeout=10)
    resp.raise_for_status()


def format_youtube_discord_block(
    videos: list[dict],
    *,
    part_index: int = 1,
    part_total: int = 1,
    index_start: int = 1,
) -> str:
    """YouTube を「見出し」「リンク」のブロックに分けて Discord 用に整形する。"""
    if not videos:
        return ""

    n = len(videos)
    sub = f"{part_index}/{part_total}" if part_total > 1 else "1/1"
    lines = [
        f"📺 **YouTube**（`{YOUTUBE_SEARCH_QUERY}` 検索・{sub}・{n}件）",
        "",
        "**【見出し】**",
    ]
    for j, v in enumerate(videos):
        i = index_start + j
        title = v["title"].replace("**", "＊＊")
        bracket = _youtube_headline_bracket(
            v.get("date_label") or "",
            v.get("channel_title") or "",
        )
        if bracket:
            # bracket は ** を含まない想定。Discord 太字は括弧ブロックのみ
            safe_b = bracket.replace("**", "＊＊")
            lines.append(f"{i}. **{safe_b}** {title}")
        else:
            lines.append(f"{i}. **{title}**")
    lines.append("")
    lines.append("**【リンク】**")
    for v in videos:
        lines.append(v["url"])
    return "\n".join(lines).strip()


def format_news_discord_block(
    entries: list[dict],
    *,
    part_index: int = 1,
    part_total: int = 1,
    index_start: int = 1,
    hashtag_entries: list[dict] | None = None,
) -> str:
    """WEB記事を「見出し」「リンク」のブロックに分けて Discord 用に整形する。"""
    if not entries:
        return ""

    n = len(entries)
    sub = f"{part_index}/{part_total}" if part_total > 1 else "1/1"
    lines = [
        f"📰 **WEB記事**（Googleニュース・{sub}・{n}件）",
        "",
        "**【見出し】**",
    ]
    for j, e in enumerate(entries):
        i = index_start + j
        line = news_row_line(e).replace("**", "＊＊")
        lines.append(f"{i}. {line}")
    lines.append("")
    lines.append("**【リンク】**")
    for e in entries:
        lines.append(_discord_shorten_url_line(e["url"]))

    out = "\n".join(lines).strip()
    if hashtag_entries is not None and part_index == 1:
        tag_lines = "\n\n" + PARENT_TAGS
        for name in extract_fighter_names(hashtag_entries):
            tag_lines += f" #{name}"
        out += tag_lines
    return out


def _chunk_news_for_discord(entries: list[dict]) -> list[list[dict]]:
    """各メッセージが Discord 文字数上限を超えないよう、件数は可変で分割する。"""
    if not entries:
        return []
    chunks: list[list[dict]] = []
    i = 0
    n = len(entries)
    safe = DISCORD_SAFE_CONTENT_LENGTH
    while i < n:
        chunk: list[dict] = []
        idx_start = i + 1
        is_first = len(chunks) == 0
        for j in range(i, n):
            trial = chunk + [entries[j]]
            text = format_news_discord_block(
                trial,
                part_index=1,
                part_total=1,
                index_start=idx_start,
                hashtag_entries=entries if is_first else None,
            )
            if len(text) > safe and chunk:
                break
            chunk = trial
        if not chunk:
            chunk = [entries[i]]
        chunks.append(chunk)
        i += len(chunk)
    return chunks


def _chunk_videos_for_discord(videos: list[dict]) -> list[list[dict]]:
    """YouTube ブロックが Discord 文字数上限を超えないよう分割する。"""
    if not videos:
        return []
    chunks: list[list[dict]] = []
    i = 0
    n = len(videos)
    safe = DISCORD_SAFE_CONTENT_LENGTH
    while i < n:
        chunk: list[dict] = []
        idx_start = i + 1
        for j in range(i, n):
            trial = chunk + [videos[j]]
            text = format_youtube_discord_block(
                trial,
                part_index=1,
                part_total=1,
                index_start=idx_start,
            )
            if len(text) > safe and chunk:
                break
            chunk = trial
        if not chunk:
            chunk = [videos[i]]
        chunks.append(chunk)
        i += len(chunk)
    return chunks


def send_news_to_discord(entries: list[dict]) -> None:
    """WEB記事を Discord に送る（5件単位を目安に、文字数で分割）。"""
    import time

    if not entries:
        return
    chunks = _chunk_news_for_discord(entries)
    part_total = len(chunks)
    offset = 0
    for idx, chunk in enumerate(chunks):
        part_index = idx + 1
        index_start = offset + 1
        offset += len(chunk)
        msg = format_news_discord_block(
            chunk,
            part_index=part_index,
            part_total=part_total,
            index_start=index_start,
            hashtag_entries=entries if part_index == 1 else None,
        )
        send_to_discord(msg)
        label = f"{part_index}/{part_total}" if part_total > 1 else "1通"
        print(f"WEB記事 Discord {label} 送信完了")
        time.sleep(0.5)


def send_youtube_to_discord(videos: list[dict]) -> None:
    """YouTube を Discord に送る（5件単位を目安に、文字数で分割）。"""
    import time

    if not videos:
        return
    chunks = _chunk_videos_for_discord(videos)
    part_total = len(chunks)
    offset = 0
    for idx, chunk in enumerate(chunks):
        part_index = idx + 1
        index_start = offset + 1
        offset += len(chunk)
        msg = format_youtube_discord_block(
            chunk,
            part_index=part_index,
            part_total=part_total,
            index_start=index_start,
        )
        send_to_discord(msg)
        label = f"{part_index}/{part_total}" if part_total > 1 else "1通"
        print(f"YouTube Discord {label} 送信完了")
        time.sleep(0.5)


def send_discord_rizin_digest(
    entries: list[dict],
    youtube_videos: list[dict],
) -> None:
    """Googleニュース（WEB記事・見出し＋リンク・最大15件）と YouTube を Discord に送る。"""
    send_news_to_discord(entries)
    if youtube_videos:
        send_youtube_to_discord(youtube_videos)


def run_digest_send(
    *,
    news_limit: int | None = None,
    youtube_limit: int | None = None,
) -> dict:
    """RSS + YouTube を取得し Discord にフル配信する（CLI / Vercel API 用）。"""
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    sorted_entries = get_sorted_rss_entries()
    entries = fetch_new_entries(sorted_entries, max_items=news_limit)
    if not entries:
        return {"ok": False, "error": "no_news"}

    youtube_videos: list[dict] = []
    yt_key = os.getenv("YOUTUBE_API_KEY") or ""
    if yt_key.strip():
        youtube_videos = fetch_youtube_latest_videos(
            yt_key, max_results=youtube_limit
        )

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as ex:
        resolved = list(ex.map(resolve_url, entries))
    for e, url in zip(entries, resolved):
        e["url"] = url

    try:
        send_discord_rizin_digest(entries, youtube_videos)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    return {
        "ok": True,
        "news_count": len(entries),
        "youtube_count": len(youtube_videos),
        "news_limit_applied": clamp_news_limit(news_limit),
        "youtube_limit_applied": clamp_youtube_limit(youtube_limit),
    }


def run_news_only_send(*, news_limit: int | None = None) -> dict:
    """Googleニュース（WEB記事）のみ取得して Discord に送る（CLI / Vercel API 用）。"""
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    sorted_entries = get_sorted_rss_entries()
    entries = fetch_new_entries(sorted_entries, max_items=news_limit)
    if not entries:
        return {"ok": False, "error": "no_news"}

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as ex:
        resolved = list(ex.map(resolve_url, entries))
    for e, url in zip(entries, resolved):
        e["url"] = url

    try:
        send_news_to_discord(entries)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "news_count": len(entries),
        "news_limit_applied": clamp_news_limit(news_limit),
    }


def run_youtube_only_send(*, youtube_limit: int | None = None) -> dict:
    """YouTube のみ取得して Discord に送る（CLI / Vercel API 用）。"""
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    yt_key = os.getenv("YOUTUBE_API_KEY") or ""
    if not yt_key.strip():
        return {"ok": False, "error": "YOUTUBE_API_KEY が未設定です。"}
    youtube_videos = fetch_youtube_latest_videos(
        yt_key, max_results=youtube_limit
    )
    if not youtube_videos:
        return {"ok": False, "error": "no_youtube"}
    try:
        send_youtube_to_discord(youtube_videos)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "youtube_count": len(youtube_videos),
        "youtube_limit_applied": clamp_youtube_limit(youtube_limit),
    }


# ── メイン ───────────────────────────────────────────
def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--send", action="store_true", help="Discord に送信して記録する")
    parser.add_argument(
        "--youtube-only",
        action="store_true",
        help="YouTube のみ取得して Discord に送る（Googleニュースは送らない）",
    )
    parser.add_argument(
        "--odds-only",
        action="store_true",
        help="オッズのみ取得して Discord に送る（既定: auto＝BFO+The Odds API 併用・ODDS_AUTO_SINGLE_SOURCE で単一経路 / ODDS_PROVIDER で切替）",
    )
    parser.add_argument(
        "--news-limit",
        type=int,
        default=None,
        metavar="N",
        help=f"配信する記事の最大件数（1〜{NEWS_LIMIT_CAP}、省略時は {MAX_ITEMS}）",
    )
    parser.add_argument(
        "--youtube-limit",
        type=int,
        default=None,
        metavar="N",
        help=f"配信する YouTube の最大件数（1〜{YOUTUBE_LIMIT_CAP}、省略時は {YOUTUBE_MAX_RESULTS}）",
    )
    args = parser.parse_args()

    load_dotenv(dotenv_path=pathlib.Path(__file__).parent / ".env")

    if args.odds_only:
        prov = _odds_provider_normalized()
        if args.send:
            try:
                r = fetch_and_send_rizin_odds()
                print(r)
                if r.get("ok"):
                    print("\nRIZIN オッズの送信が完了しました。")
                else:
                    print(f"\n失敗: {r.get('error')}")
            except Exception as exc:
                print(f"送信エラー: {exc}")
            return

        if prov == "bfo":
            print(f"{BFO_SITE_NAME} から RIZIN カードを取得中...")
            try:
                snap = fetch_bfo_rizin_snapshot()
            except Exception as exc:
                print(f"取得エラー: {exc}")
                return
            display_bfo_rizin_preview(snap)
            print("\n※ 送信: python main.py --send --odds-only")
            return

        if prov == "the_odds_api":
            key = (os.getenv("ODDS_API_KEY") or "").strip()
            if not key:
                print("ODDS_API_KEY が未設定です（the_odds_api モード）。")
                return
            print(f"The Odds API から MMA オッズを取得中（{_odds_primary_book_label()}）...")
            try:
                events = fetch_rizin_odds_events(key)
            except Exception as exc:
                print(f"取得エラー: {exc}")
                return
            display_rizin_odds_preview(events)
            print("\n※ 送信: python main.py --send --odds-only")
            return

        # auto — プレビュー
        if _odds_auto_single_source_enabled():
            print("オッズ取得（auto・単一経路: The Odds API → Best Fight Odds）...")
            try:
                sel = _select_rizin_odds_auto()
            except Exception as exc:
                print(f"取得エラー: {exc}")
                return
            if sel["final"] == "api":
                ev = sel["events"] or []
                print(f"→ 採用: The Odds API · {len(ev)} 試合（{_odds_primary_book_label()}）")
                display_rizin_odds_preview(ev)
            else:
                print(f"→ 採用: {BFO_SITE_NAME}")
                display_bfo_rizin_preview(sel.get("snapshot"))
            if sel.get("note"):
                print(f"（API 側メモ: {sel['note']}）")
            print("\n※ 送信: python main.py --send --odds-only")
            return

        print("オッズ取得（auto: Best Fight Odds + The Odds API（ODDS_API_KEY あり時））...")
        try:
            snap = fetch_bfo_rizin_snapshot()
        except Exception as exc:
            print(f"Best Fight Odds 取得エラー: {exc}")
            snap = None
        print(f"【1】{BFO_SITE_NAME}")
        display_bfo_rizin_preview(snap)
        key = (os.getenv("ODDS_API_KEY") or "").strip()
        if key:
            try:
                _diag: dict = {}
                events = fetch_rizin_odds_events(
                    key, bfo_snapshot=snap, diagnostics=_diag
                )
                print(
                    f"【2】The Odds API · {len(events)} 試合（{_odds_primary_book_label()}）"
                    " · BFO 名突合 + regions フォールバック"
                )
                if not events:
                    print(f"  （診断） {_diag}")
                display_rizin_odds_preview(events)
            except Exception as exc:
                print(f"The Odds API 取得エラー: {exc}")
        else:
            print("【2】The Odds API — ODDS_API_KEY なしのためスキップ")
        print("\n※ 送信: python main.py --send --odds-only")
        return

    if args.youtube_only:
        yt_key = os.getenv("YOUTUBE_API_KEY") or ""
        if not yt_key.strip():
            print("YOUTUBE_API_KEY が未設定です。")
            return
        nyt = clamp_youtube_limit(args.youtube_limit)
        print(f"YouTube を取得中（除外IDをスキップし最大{nyt}件）...")
        youtube_videos = fetch_youtube_latest_videos(
            yt_key, max_results=args.youtube_limit
        )
        if not youtube_videos:
            print("YouTube 動画を取得できませんでした。")
            return
        display_youtube(youtube_videos)
        if args.send:
            print("Discord に送信中（YouTube のみ）...")
            send_youtube_to_discord(youtube_videos)
            print("\nYouTube の送信が完了しました。")
        else:
            print("\n※ 確認のみ。送信するには: python main.py --send --youtube-only")
        return

    print("RSS を取得中...")
    sorted_entries = get_sorted_rss_entries()
    entries = fetch_new_entries(sorted_entries, max_items=args.news_limit)

    if not entries:
        print("新着ニュースはありませんでした。")
        return

    youtube_videos: list[dict] = []
    yt_key = os.getenv("YOUTUBE_API_KEY") or ""
    if yt_key.strip():
        nyt = clamp_youtube_limit(args.youtube_limit)
        print(f"YouTube を取得中（最大{nyt}件）...")
        youtube_videos = fetch_youtube_latest_videos(
            yt_key, max_results=args.youtube_limit
        )
    else:
        print("（YOUTUBE_API_KEY 未設定のため YouTube はスキップ）")

    print("記事URLを解決中...")
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as ex:
        resolved = list(ex.map(resolve_url, entries))
    for e, url in zip(entries, resolved):
        e["url"] = url

    print("見出しを生成中...")
    summaries = make_summaries(entries)
    display(entries, summaries)
    display_youtube(youtube_videos)

    if args.send:
        print("Discord に送信中...")
        send_discord_rizin_digest(
            entries,
            youtube_videos,
        )
        print(f"\n送信が完了しました（ニュース {len(entries)} 件）。")
    else:
        print("\n※ 確認のみ。送信するには: python main.py --send")


if __name__ == "__main__":
    main()
