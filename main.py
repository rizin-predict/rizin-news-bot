# -*- coding: utf-8 -*-
"""
Googleニュース RSS（RIZIN）で最大15件、YouTube Data API v3 で最新動画を取得する。

- Discord: WEB記事（見出し＋リンク・最大15件・2000字以内になるよう分割）→ YouTube（最大15件・同様）。`--youtube-only` で YouTube のみ
- ニュースは常に RSS 上の最新15件（過去送信との重複は問わない）。同一フィード内の重複キーのみ除外
- 重複送信 OK（送信履歴ファイルは使わない）
- .env: DISCORD_WEBHOOK_URL / YOUTUBE_API_KEY
"""

import os
import pathlib
import re
import sys
import unicodedata
from datetime import datetime

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

import feedparser
import requests
from dotenv import load_dotenv

# ── 設定 ────────────────────────────────────────────
RSS_URL     = "https://news.google.com/rss/search?q=RIZIN&hl=ja&gl=JP&ceid=JP:ja"
MAX_ITEMS   = 15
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
YOUTUBE_MAX_RESULTS = 15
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


def fetch_new_entries(sorted_entries) -> list[dict]:
    """過去送信は見ず、RSS の新しい順に最大 MAX_ITEMS 件。同一内容の重複キーのみ除外。"""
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

        if len(entries) >= MAX_ITEMS:
            break
    return entries


# ── YouTube Data API v3 ───────────────────────────────
def fetch_youtube_latest_videos(api_key: str) -> list[dict]:
    """キーワード検索で動画のみ・日付降順。除外 ID を飛ばし最大 YOUTUBE_MAX_RESULTS 件。"""
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    if not api_key or not str(api_key).strip():
        return []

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
        while len(out) < YOUTUBE_MAX_RESULTS:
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
                if len(out) >= YOUTUBE_MAX_RESULTS:
                    break
            next_token = res.get("nextPageToken")
            if not next_token or len(out) >= YOUTUBE_MAX_RESULTS:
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


def run_digest_send() -> dict:
    """RSS + YouTube を取得し Discord にフル配信する（CLI / Vercel API 用）。"""
    load_dotenv(dotenv_path=pathlib.Path(__file__).resolve().parent / ".env")
    sorted_entries = get_sorted_rss_entries()
    entries = fetch_new_entries(sorted_entries)
    if not entries:
        return {"ok": False, "error": "no_news"}

    youtube_videos: list[dict] = []
    yt_key = os.getenv("YOUTUBE_API_KEY") or ""
    if yt_key.strip():
        youtube_videos = fetch_youtube_latest_videos(yt_key)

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
    args = parser.parse_args()

    load_dotenv(dotenv_path=pathlib.Path(__file__).parent / ".env")

    if args.youtube_only:
        yt_key = os.getenv("YOUTUBE_API_KEY") or ""
        if not yt_key.strip():
            print("YOUTUBE_API_KEY が未設定です。")
            return
        print("YouTube を取得中（除外IDをスキップし最大15件）...")
        youtube_videos = fetch_youtube_latest_videos(yt_key)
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
    entries = fetch_new_entries(sorted_entries)

    if not entries:
        print("新着ニュースはありませんでした。")
        return

    youtube_videos: list[dict] = []
    yt_key = os.getenv("YOUTUBE_API_KEY") or ""
    if yt_key.strip():
        print("YouTube を取得中...")
        youtube_videos = fetch_youtube_latest_videos(yt_key)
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
