from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import pandas as pd
import requests
import json
import base64
from io import BytesIO
import warnings
import re
import os
import time
import unicodedata
import random
import threading
from collections import OrderedDict
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from app.heuristics_scoring import calc_heuristics_score
from app.bollinger import BB_PERIOD, BB_ZONES, DEFAULT_BB_ZONE, calc_bb_area, calc_bb_position, is_in_bb_zone
from app.symbol_search import parse_codes, normalize_name, MAX_CODES, MAX_NAME_LENGTH, MAX_RESULTS
from app.short_entry import parse_stage_filter, build_item, sort_items
from app.bottom_entry import (parse_bottom_stage_filter, build_bottom_item, sort_bottom_items,
                              parse_bottom_filters, match_bottom_filters, archive_outdated)
from app.distribution import (parse_distribution_filters, match_distribution_filters,
                              build_distribution_item, sort_distribution_items, limit_distribution_items,
                              archive_outdated as distribution_archive_outdated)
from app.quiz import (
    QUIZ_JUDGE_DAYS, QUIZ_MAX_ATTEMPTS, build_filters, pick_candidates, filter_answerable,
    format_date_key, judge_direction, calc_change_pct, evaluate_guess,
)
from app.market_breadth import (
    TIMEFRAMES as BREADTH_TIMEFRAMES, MARKET_LABELS as BREADTH_MARKET_LABELS,
    DEFAULT_LIMIT as BREADTH_DEFAULT_LIMIT, MAX_LIMIT as BREADTH_MAX_LIMIT,
    pick_bar_dates, build_bar,
)

import yfinance as yf
warnings.filterwarnings("ignore")

app = FastAPI()

# ============================
# CORS 設定
# ============================
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://yt-f6d34a22-537c-e881-530f-f9e7a956a78b.github.io"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ============================
# GitHub Token（環境変数から取得）
# ============================
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")

def github_headers():
    """GitHub API 用ヘッダ（Token があれば付与）"""
    headers = {}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"token {GITHUB_TOKEN}"
    return headers

# ============================
# 相場ノート機能：書き込みの共通基盤（2026-09 に復習ページとして追加。2026-12 に相場ノートへ併合）
# ============================
# 保存先はフロントエンド（webapp-frontend）リポジトリの data/notes.json・data/notes_user.json・
# assets/notes/（画像）。お気に入りモード（data/favorites.json）も、本節のトークン・合言葉・
# 汎用ヘルパーを共用している。
#
# 権限分離の方針（2026-09 更新）：
# 既存の GITHUB_TOKEN は batches リポジトリの読み取り専用（Raw取得・trees API）
# として使い続け、変更しない。相場ノート機能の書き込み（Contents APIでの
# コミット）には、webapp-frontend リポジトリへの Contents: Read and write
# 権限のみを持つ別トークンを新たに発行し、REVIEW_GITHUB_TOKEN として設定する。
# こうすることで、既存の読み取り専用トークンに書き込み権限を付与する必要が
# なくなり、万一 REVIEW_GITHUB_TOKEN が漏洩しても被害範囲を
# webapp-frontend リポジトリのみに限定できる（最小権限の原則）。
REVIEW_GITHUB_TOKEN = os.getenv("REVIEW_GITHUB_TOKEN")


def review_github_headers():
    """
    相場ノート機能（notes.json / notes_user.json / assets/notes/）とお気に入り機能
    （favorites.json）で共用する GitHub API 用ヘッダ。既存の github_headers()
    （GITHUB_TOKEN・batches用）とは意図的に分離している。
    """
    headers = {}
    if REVIEW_GITHUB_TOKEN:
        headers["Authorization"] = f"token {REVIEW_GITHUB_TOKEN}"
    return headers


REVIEW_API_SECRET = os.getenv("REVIEW_API_SECRET")

# NOTE: batches リポジトリ（BASE_URL）とは別のリポジトリ。
# オーナー名・ブランチ名は既知の GitHub Pages 配信URL
# （https://yt-f6d34a22-537c-e881-530f-f9e7a956a78b.github.io/webapp-frontend/）
# から推測したものであり、実際のデフォルトブランチ名が main と異なる場合は
# REVIEW_NOTES_REPO_BRANCH を実態に合わせて修正すること（推測箇所）。
REVIEW_NOTES_REPO_OWNER = "yt-f6d34a22-537c-e881-530f-f9e7a956a78b"
REVIEW_NOTES_REPO_NAME = "webapp-frontend"
REVIEW_NOTES_REPO_BRANCH = "main"
# しおり・メモ（2026-12：学びの棚の data/review_notes.json から名称変更。旧データは破棄）。
# ノート本体（data/notes.json）とは別ファイルにしている。しおり・メモの更新は頻度が高く、
# 大きなノート本体の書き込みと sha が競合しないようにするため。
NOTES_USER_PATH = "data/notes_user.json"

NOTES_USER_CONTENTS_API = (
    f"https://api.github.com/repos/{REVIEW_NOTES_REPO_OWNER}/{REVIEW_NOTES_REPO_NAME}"
    f"/contents/{NOTES_USER_PATH}"
)

NOTES_USER_DEFAULT = {"bookmarks": [], "memos": {}}


def _require_review_secret(x_review_secret: str | None):
    """
    書き込み系エンドポイント（/notes/*・/favorites）共通の簡易認可チェック。

    NOTE: フロントエンドはビルド工程を持たない静的サイト（GitHub Pages）のため、
    notes-api.js に合言葉を直接書いてコミットすると、誰でもページのソースを見れば
    値が分かってしまう（＝実質無認可と同じになる）。そのため、この合言葉は
    ソースにハードコードせず、notes-api.js 側で初回操作時に prompt() で入力させ
    ブラウザの localStorage にのみ保持する方式を前提とする（詳細は
    notes-api.js の getSecret() を参照）。あくまで「URLを知っているだけの
    第三者による誤操作・いたずら書き込み」を防ぐための最低限の措置であり、
    本格的な認証（ログイン等）の代替ではない点に留意すること。
    """
    if not REVIEW_API_SECRET:
        # サーバー側で未設定のまま公開されると無防備な書き込みエンドポイントに
        # なってしまうため、未設定時は機能ごと拒否する（安全側に倒す）
        raise HTTPException(status_code=503, detail="review write endpoint is not configured")
    if not x_review_secret or x_review_secret != REVIEW_API_SECRET:
        raise HTTPException(status_code=401, detail="invalid or missing X-Review-Secret header")


def _get_github_json_for_write(contents_api: str, branch: str, default: dict, headers: dict):
    """
    GitHub Contents API から、書き込み対象JSONの最新内容と sha を取得する汎用ヘルパー。
    - Raw URL（CDNキャッシュあり）ではなく Contents API を使うのは、更新の競合を
      避けるため sha が常に最新である必要があるため。
    - ファイルが存在しない場合（初回書き込み前）は 404 になるため、その場合は
      default のコピーと sha=None を返す（新規作成として扱う）。
    - headers は呼び出し元がどのトークン（github_headers() /
      review_github_headers() など）を使うかを決めて渡す。
    """
    resp = requests.get(contents_api, headers=headers, params={"ref": branch})
    if resp.status_code == 404:
        return json.loads(json.dumps(default)), None  # default を書き換えないよう deep copy
    resp.raise_for_status()
    payload = resp.json()
    content = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
    return content, payload["sha"]


def _put_github_json_file(contents_api: str, branch: str, content: dict, sha: str | None, message: str, headers: dict):
    """
    JSONコンテンツを GitHub Contents API 経由でコミットする汎用ヘルパー。
    sha が None（ファイル新規作成）の場合は sha を省略して送信する。
    headers は呼び出し元が指定したトークンのヘッダをそのまま使う。
    """
    body = {
        "message": message,
        "content": base64.b64encode(
            json.dumps(content, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("utf-8"),
        "branch": branch,
    }
    if sha:
        body["sha"] = sha
    resp = requests.put(contents_api, headers=headers, json=body)
    resp.raise_for_status()
    return resp.json()


def _get_notes_user_for_write():
    return _get_github_json_for_write(
        NOTES_USER_CONTENTS_API, REVIEW_NOTES_REPO_BRANCH, NOTES_USER_DEFAULT,
        headers=review_github_headers(),
    )


def _put_notes_user_file(content: dict, sha: str | None, message: str):
    return _put_github_json_file(
        NOTES_USER_CONTENTS_API, REVIEW_NOTES_REPO_BRANCH, content, sha, message,
        headers=review_github_headers(),
    )


class BookmarkRequest(BaseModel):
    entry_id: str
    bookmarked: bool


# ============================
# 相場ノート機能：ノートの管理（2026-12 追加。2026-09 の復習ページの章管理を併合）
# ============================
# data/notes.json（webapp-frontend リポジトリ）にノート（大分類・中分類・小分類＝タイトル・出典・本文）を
# 持つ。追加・編集・削除は POST /notes/entry・DELETE /notes/entry。読み取りは、フロントエンドが
# GitHub Raw から直接行う（GET は設けていない）。
# 本文は構造化ブロック（p / list / steps / table / image / callout）で、フロントエンドは textContent のみで
# 描画する。ここでの検証は、その描画の前提（型・長さ・https のみの出典URL・画像パスの形式）を
# サーバー側でも守るための多重防御であり、フロントエンド（notes-dom.js の toSafeNotesImagePath、
# notes-markup.js）と規則が二重になっている。規則を変えるときは両方を直すこと。
NOTES_PATH = "data/notes.json"

NOTES_CONTENTS_API = (
    f"https://api.github.com/repos/{REVIEW_NOTES_REPO_OWNER}/{REVIEW_NOTES_REPO_NAME}"
    f"/contents/{NOTES_PATH}"
)

# data/notes.json がまだ存在しない場合（初回稼働時）の初期コンテンツ
NOTES_DEFAULT = {"version": 1, "updatedAt": "", "entries": []}

# ノートの id は一度使ったら変更しないこと（しおり・メモが id で紐付いているため、
# 変更すると既存のしおり・メモが孤立する）。
NOTES_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,59}$")
NOTES_IMAGE_SRC_PATTERN = re.compile(r"^\.\./assets/notes/[A-Za-z0-9._-]+$")  # notes-dom.js と同じ規則
NOTES_URL_PATTERN = re.compile(r"^https://\S+$")

# 実データの最大値（major 7・minor 32・title 31・段落 102・箇条書き 83・表セル 63 文字）を十分に上回る値
NOTES_MAX_MAJOR_LENGTH = 50
NOTES_MAX_MINOR_LENGTH = 80
NOTES_MAX_TITLE_LENGTH = 120
NOTES_MAX_BLOCKS = 300
NOTES_MAX_TEXT_LENGTH = 3000        # 段落・補足
NOTES_MAX_ITEM_LENGTH = 1500        # 箇条書き・手順の1項目
NOTES_MAX_ITEMS = 200
NOTES_MAX_CELL_LENGTH = 1000
NOTES_MAX_TABLE_ROWS = 200
NOTES_MAX_TABLE_COLUMNS = 20
NOTES_MAX_IMAGE_TEXT_LENGTH = 300   # 代替文・キャプション
NOTES_MAX_SOURCE_NAME_LENGTH = 100
NOTES_MAX_SOURCE_URL_LENGTH = 500
NOTES_MAX_MEMO_LENGTH = 5000
NOTES_CALLOUT_TONES = {"info", "caution"}

# 画像（assets/notes/ へコミットする。base64 を JSON に埋め込む旧方式は廃止）
NOTES_IMAGE_DIR = "assets/notes"
NOTES_IMAGE_MAX_BYTES = 2 * 1024 * 1024   # notes-image.js の IMAGE_MAX_BYTES と同じ値（二重管理）
NOTES_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif"}
NOTES_IMAGE_SIGNATURES = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
}


def _get_notes_for_write():
    return _get_github_json_for_write(
        NOTES_CONTENTS_API, REVIEW_NOTES_REPO_BRANCH, NOTES_DEFAULT,
        headers=review_github_headers(),
    )


def _put_notes_file(content: dict, sha: str | None, message: str):
    return _put_github_json_file(
        NOTES_CONTENTS_API, REVIEW_NOTES_REPO_BRANCH, content, sha, message,
        headers=review_github_headers(),
    )


def _today_jst() -> str:
    return (datetime.utcnow() + timedelta(hours=9)).strftime("%Y-%m-%d")


def _cleanup_orphaned_notes_user_data(entry_id: str):
    """
    ノート削除時に、対応する notes_user.json 側の孤立データ（しおり・メモ）を
    あわせて削除する。

    ノート本体（notes.json）としおり・メモ（notes_user.json）は別ファイルのため、
    ノートの削除コミットとは別にもう一度コミットが発生する
    （1回のAPI呼び出しで2回コミットされる点に留意）。

    このクリーンアップ自体が失敗してもノートの削除そのものは取り消さない
    （呼び出し元 delete_note_entry() は、このクリーンアップの成否に関わらず
    削除は成功として扱い、クリーンアップ結果は付随情報としてレスポンスに含めるのみ）。
    """
    try:
        content, sha = _get_notes_user_for_write()
        bookmarks = content.get("bookmarks", [])
        memos = content.get("memos", {})

        bookmark_removed = entry_id in bookmarks
        memo_removed = entry_id in memos

        if not bookmark_removed and not memo_removed:
            return {"bookmark_removed": False, "memo_removed": False}

        if bookmark_removed:
            content["bookmarks"] = [b for b in bookmarks if b != entry_id]
        if memo_removed:
            memos.pop(entry_id, None)
            content["memos"] = memos

        _put_notes_user_file(
            content,
            sha,
            message=f"chore(notes): cleanup orphaned data for deleted entry {entry_id}",
        )
        return {"bookmark_removed": bookmark_removed, "memo_removed": memo_removed}
    except Exception as e:
        # クリーンアップの失敗は削除操作全体の失敗にはしない。
        # 呼び出し元のレスポンスに含め、必要なら /notes/bookmark・/notes/memo で個別に整理できる。
        return {"error": str(e)}


class NoteSourceRequest(BaseModel):
    name: str
    url: str | None = None


class NoteEntryRequest(BaseModel):
    id: str
    major: str
    minor: str = ""   # 中分類は任意（2026-12）。空文字なら、目次では大分類の直下に表示される
    title: str
    source: NoteSourceRequest | None = None
    blocks: list[dict]


class MemoRequest(BaseModel):
    entry_id: str
    memo: str


class NoteImageRequest(BaseModel):
    mime: str
    data_base64: str


class NoteOrderRequest(BaseModel):
    ids: list[str]


def _note_text(value, label: str, max_length: int, required: bool = True) -> str:
    """文字列の検証。前後の空白は除く。不正なら ValueError（呼び出し元がエラー応答にする）。"""
    if not isinstance(value, str):
        raise ValueError(f"{label} は文字列で指定してください")
    text = value.strip()
    if required and not text:
        raise ValueError(f"{label} が空です")
    if len(text) > max_length:
        raise ValueError(f"{label} は {max_length} 文字以内にしてください")
    return text


def _note_items(value, label: str, max_length: int) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > NOTES_MAX_ITEMS:
        raise ValueError(f"{label} は 1〜{NOTES_MAX_ITEMS} 件の配列で指定してください")
    return [_note_text(item, label, max_length) for item in value]


def _validate_note_block(block: dict) -> dict:
    """
    本文ブロック1つを検証し、既知のキーだけで作り直して返す（余計なキーは捨てる）。
    type を増やす場合は、フロントエンドの BLOCK_RENDERERS・notes-markup.js とあわせて追加する。
    """
    block_type = block.get("type")
    if block_type == "p":
        return {"type": "p", "text": _note_text(block.get("text"), "段落", NOTES_MAX_TEXT_LENGTH)}
    if block_type in ("list", "steps"):
        return {"type": block_type, "items": _note_items(block.get("items"), "項目", NOTES_MAX_ITEM_LENGTH)}
    if block_type == "table":
        head = block.get("head")
        rows = block.get("rows")
        if not isinstance(head, list) or not head or len(head) > NOTES_MAX_TABLE_COLUMNS:
            raise ValueError("表の見出し行が不正です")
        if not isinstance(rows, list) or not rows or len(rows) > NOTES_MAX_TABLE_ROWS:
            raise ValueError("表の行が不正です")
        if any(not isinstance(row, list) or len(row) != len(head) for row in rows):
            raise ValueError("表の各行の列数が見出し行と一致しません")
        return {
            "type": "table",
            "head": [_note_text(c, "表のセル", NOTES_MAX_CELL_LENGTH, required=False) for c in head],
            "rows": [[_note_text(c, "表のセル", NOTES_MAX_CELL_LENGTH, required=False) for c in row] for row in rows],
        }
    if block_type == "image":
        src = block.get("src")
        if not isinstance(src, str) or not NOTES_IMAGE_SRC_PATTERN.match(src):
            raise ValueError("画像のパスが不正です（../assets/notes/ 直下のファイルのみ指定できます）")
        image = {"type": "image", "src": src,
                 "alt": _note_text(block.get("alt", ""), "画像の代替文", NOTES_MAX_IMAGE_TEXT_LENGTH, required=False)}
        caption = _note_text(block.get("caption", ""), "画像のキャプション", NOTES_MAX_IMAGE_TEXT_LENGTH, required=False)
        if caption:
            image["caption"] = caption
        return image
    if block_type == "callout":
        tone = block.get("tone", "info")
        if tone not in NOTES_CALLOUT_TONES:
            raise ValueError("補足の種別が不正です")
        return {"type": "callout", "tone": tone, "text": _note_text(block.get("text"), "補足", NOTES_MAX_TEXT_LENGTH)}
    raise ValueError("未対応のブロック種別です")


def _validate_note_entry(payload: NoteEntryRequest) -> dict:
    """ノート1件を検証し、保存形式（キー順は data/notes.json と同じ）の dict を返す。不正なら ValueError。"""
    if not NOTES_ID_PATTERN.match(payload.id):
        raise ValueError("id は英数字・ハイフン・アンダースコアの60文字以内で指定してください")
    if not payload.blocks or len(payload.blocks) > NOTES_MAX_BLOCKS:
        raise ValueError(f"本文は 1〜{NOTES_MAX_BLOCKS} ブロックで指定してください")

    entry = {
        "id": payload.id,
        "major": _note_text(payload.major, "大分類", NOTES_MAX_MAJOR_LENGTH),
        "minor": _note_text(payload.minor, "中分類", NOTES_MAX_MINOR_LENGTH, required=False),
        "title": _note_text(payload.title, "小分類（タイトル）", NOTES_MAX_TITLE_LENGTH),
    }
    if payload.source is not None:
        source = {"name": _note_text(payload.source.name, "発信者名", NOTES_MAX_SOURCE_NAME_LENGTH)}
        url = (payload.source.url or "").strip()
        if url:
            if len(url) > NOTES_MAX_SOURCE_URL_LENGTH or not NOTES_URL_PATTERN.match(url):
                raise ValueError("出典URLは https:// で始まるURLで指定してください")
            source["url"] = url
        entry["source"] = source
    entry["blocks"] = [_validate_note_block(block) for block in payload.blocks]
    return entry


def _decode_note_image(payload: NoteImageRequest) -> tuple[bytes, str]:
    """画像の検証（形式・サイズ・先頭バイト）。(バイト列, 拡張子) を返す。不正なら ValueError。"""
    extension = NOTES_IMAGE_EXTENSIONS.get(payload.mime)
    if extension is None:
        raise ValueError("画像は png / jpeg / gif のみ保存できます")
    try:
        data = base64.b64decode(payload.data_base64, validate=True)
    except Exception:
        raise ValueError("画像データを読み取れませんでした")
    if not data or len(data) > NOTES_IMAGE_MAX_BYTES:
        raise ValueError(f"画像は {NOTES_IMAGE_MAX_BYTES // 1024 // 1024}MB 以内にしてください")
    if not data.startswith(NOTES_IMAGE_SIGNATURES[payload.mime]):
        raise ValueError("画像の内容が指定された形式と一致しません")
    return data, extension


# ============================
# お気に入りモード：条件の保存（2026-09 追加）
# ============================
# 既存の復習ページ機能（review_notes.json 等）と同じ Contents API の仕組みを
# 踏襲し、data/favorites.json（webapp-frontend リポジトリ）へ保存する。
# 書き込みトークン（REVIEW_GITHUB_TOKEN）・簡易認可（X-Review-Secret /
# REVIEW_API_SECRET）・汎用ヘルパー（_get_github_json_for_write /
# _put_github_json_file）はすべて review 機能のものをそのまま再利用しており、
# 新規のトークン・環境変数は発行していない（_require_review_secret も共用のため、
# 合言葉は review 機能と共通の1つになる）。
FAVORITES_PATH = "data/favorites.json"

FAVORITES_CONTENTS_API = (
    f"https://api.github.com/repos/{REVIEW_NOTES_REPO_OWNER}/{REVIEW_NOTES_REPO_NAME}"
    f"/contents/{FAVORITES_PATH}"
)

FAVORITES_DEFAULT = {}

# お気に入り登録できるモード。1モードにつき条件は1つのみ保持し、
# 同じモードへの再登録は上書きする（要件：各モードと条件は1対1）。
# 対象外のモードとその理由：
# - compare：CSVファイルを保存できないことと、比較元・比較先という他モードと
#   異なる2日付モデルを持つため（未対応。今回のスコープ外）。
# - symbolSearch：基準日が常に最新日で、保存すべき「条件」が検索語そのものである
#   ため、お気に入り（条件を保存して一括実行する機能）の対象外とした。
# heuristics・shortEntry・bottomEntry・distribution は対象（screening.js の
# updateTableHeader/showResults が表の id を引数で受け取る形に汎用化済みのため、
# heuristics の2行ヘッダもお気に入りの各セクションへそのまま描画できる）。
ALLOWED_FAVORITE_MODES = {
    "ratio", "date", "dateDown", "block", "marginBb",
    "shortEntry", "bottomEntry", "distribution", "heuristics",
}


def _get_favorites_for_write():
    return _get_github_json_for_write(
        FAVORITES_CONTENTS_API, REVIEW_NOTES_REPO_BRANCH, FAVORITES_DEFAULT,
        headers=review_github_headers(),
    )


def _put_favorites_file(content: dict, sha: str | None, message: str):
    return _put_github_json_file(
        FAVORITES_CONTENTS_API, REVIEW_NOTES_REPO_BRANCH, content, sha, message,
        headers=review_github_headers(),
    )


class FavoriteUpsertRequest(BaseModel):
    mode: str
    params: dict

# ============================
# 外部ファイル URL（Raw）
# ============================
BASE_URL = "https://raw.githubusercontent.com/yt-F6D34A22-537C-E881-530F-F9E7A956A78B/batches/refs/heads/main/data/"

EXCEL_URL = BASE_URL + "data_j.xlsx"
RAW_HEURISTICS_PREFIX = BASE_URL + "heuristics/"
RAW_OHLCV_PREFIX = BASE_URL + "ohlcv/"  # ohlcv_YYYYMMDD.json 形式（2026-07、data.json を置き換え）
MARKET_CAP_JSON_URL = BASE_URL + "market_cap.json"  # {コード: 発行済株式数} 形式（2026-07 追加）
RAW_MARGIN_PREFIX = BASE_URL + "margin/"  # margin_YYYYMMDD.json 形式（scripts/margin.js が生成する信用取引データの日次アーカイブ）
RAW_SHORT_ENTRY_PREFIX = BASE_URL + "short_entry/"  # short_entry_YYYYMMDD.json 形式（scripts/short_entry.js が生成する空売りエントリー検出の日次アーカイブ）
RAW_BOTTOM_ENTRY_PREFIX = BASE_URL + "bottom_entry/"  # bottom_entry_YYYYMMDD.json 形式（scripts/bottom_entry.js が生成する買い目線の下げ止まり検出の日次アーカイブ）
RAW_DISTRIBUTION_PREFIX = BASE_URL + "distribution/"  # distribution_YYYYMMDD.json 形式（scripts/distribution.js が生成する売り抜け検出の日次アーカイブ）
RAW_MARKET_BREADTH_PREFIX = BASE_URL + "market_breadth/"  # market_breadth_YYYYMMDD.json 形式（scripts/market_breadth.js が生成する市場別・業種別の騰落と寄与度の日次アーカイブ）

# ============================
# GitHub API URL（BASE_URL から抽出）
# ============================
# BASE_URL 例:
# https://raw.githubusercontent.com/<USER>/<REPO>/<BRANCH...>/data/
m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/(.+?)/data/", BASE_URL)
if not m:
    raise ValueError("Invalid BASE_URL format")

repo_user = m.group(1)
repo_name = m.group(2)
branch = m.group(3)

# GitHub trees API（全ファイル一覧を1回で取得）
GIT_TREE_API = f"https://api.github.com/repos/{repo_user}/{repo_name}/git/trees/{branch}?recursive=1"

# ============================
# データ読み込み
# ============================
ticker_list = []
market_cap_json = {}    # {コード: 発行済株式数}。2026-07 追加（時価総額列のため）
trading_dates_cache = []  # /trading_dates 用（3か月分の市場開場日。起動時に1回だけ取得）

# ------------------------------------------------------------------
# OHLCV（旧 data.json）: 固定N日ウィンドウを常駐させる方式を廃止し、
# リクエストされた日付分だけをオンデマンドで取得・キャッシュする
# （2026-07、OHLCV_WINDOW_DAYS 廃止に伴う変更。フロントエンド側の日付選択肢は
#   アーカイブの全期間から広く選べるようにする一方、バックエンドは実際に
#   扱うファイルだけに通信量を絞ることを目的とする）。
# ------------------------------------------------------------------
_ohlcv_dates_cache: list[str] = []        # 降順（新しい日付が先頭）。data/ohlcv/**/ohlcv_YYYYMMDD.json の一覧
_ohlcv_dates_cache_at: float = 0.0
OHLCV_DATES_CACHE_TTL_SEC = 300  # 5分。GitHub trees API のレート制限に配慮しつつ、
                                  # 当日分アーカイブの出現をほどよい遅延で反映する

_ohlcv_content_cache: dict[str, tuple[dict, float]] = {}  # date -> (data, fetched_at)
OHLCV_TODAY_CACHE_TTL_SEC = 300  # 5分。当日分は fetch.js により1日に複数回上書きされ得るため、
                                  # 恒久的に不変な過去日分とは別に短いTTLを設ける

# ------------------------------------------------------------------
# margin アーカイブ（margin_bb モード用）：常に「最新1日分」のみを保持する。
# margin_YYYYMMDD.json は1ファイル＝1日分で書いた後は不変（scripts/margin.js の
# writeMarginArchive）のため、最新日付が変わらない限り再取得しない。
# 過去日分は参照しない（要件：検索条件の日付ではなく最新の信用取引データを使う）ため、
# _ohlcv_content_cache のように日付ごとに蓄積せず、メモリ使用量は一定。
# ------------------------------------------------------------------
_margin_latest_cache: dict = {"date": None, "issues": {}, "meta": {}, "checked_at": 0.0}
MARGIN_LATEST_CACHE_TTL_SEC = 300  # 5分。margin.yml の更新は1日2回（JST 19:07 / 22:07）のみ

def load_ticker_list():
    global ticker_list
    try:
        resp = requests.get(EXCEL_URL)
        resp.raise_for_status()
        df = pd.read_excel(BytesIO(resp.content))
        ticker_list = df.to_dict(orient="records")
    except Exception as e:
        print("Failed to load ticker list:", e)
        ticker_list = []

def list_ohlcv_dates() -> list[str]:
    """
    GitHub trees API から data/ohlcv/**/ohlcv_YYYYMMDD.json を抽出し、
    降順（新しい日付が先頭）で返す。/heuristics_dates と同一パターン。
    """
    try:
        resp = requests.get(GIT_TREE_API, headers=github_headers())
        resp.raise_for_status()
        tree = resp.json().get("tree", [])
        dates = [
            m.group(1)
            for item in tree
            if (m := re.match(r"data/ohlcv/\d{6}/ohlcv_(\d{8})\.json$", item.get("path", "")))
        ]
        return sorted(dates, reverse=True)
    except Exception as e:
        print("Failed to list ohlcv dates:", e)
        return []

def get_ohlcv_dates() -> list[str]:
    """
    ohlcv アーカイブの日付一覧をTTLキャッシュ付きで返す（全期間・フル履歴）。
    /dates（プルダウン用。フロントエンドに広い選択肢を提供する）と、
    ratio/date_ranking モードの「対象日・直前営業日」解決の両方から使う。
    """
    global _ohlcv_dates_cache, _ohlcv_dates_cache_at
    if not _ohlcv_dates_cache or (time.time() - _ohlcv_dates_cache_at) > OHLCV_DATES_CACHE_TTL_SEC:
        dates = list_ohlcv_dates()
        if dates:
            _ohlcv_dates_cache = dates
            _ohlcv_dates_cache_at = time.time()
    return _ohlcv_dates_cache

def load_ohlcv_dates():
    """起動時に1回、日付一覧のキャッシュを温めておく（load_ticker_list() 等と同じ位置付け）。"""
    get_ohlcv_dates()

def fetch_ohlcv_file(date: str) -> dict:
    """1日分の ohlcv_YYYYMMDD.json（{コード: {o,h,l,c,v}}}）を取得する。"""
    try:
        resp = requests.get(f"{RAW_OHLCV_PREFIX}{date[:6]}/ohlcv_{date}.json")
        resp.raise_for_status()
        return json.loads(resp.text)
    except Exception as e:
        print(f"Failed to load ohlcv_{date}.json:", e)
        return {}

def get_ohlcv_for_date(date: str) -> dict:
    """
    指定日の ohlcv_YYYYMMDD.json をプロセス内キャッシュ付きで取得する。
    過去日分は恒久的に不変（fetch.js は当日以外を上書きしない）ため無期限にキャッシュしてよいが、
    当日（JST）分だけは1日に複数回上書きされ得るため OHLCV_TODAY_CACHE_TTL_SEC で再取得する。
    """
    today_jst = (datetime.utcnow() + timedelta(hours=9)).strftime("%Y%m%d")
    cached = _ohlcv_content_cache.get(date)
    if cached:
        data, fetched_at = cached
        if date != today_jst or (time.time() - fetched_at) < OHLCV_TODAY_CACHE_TTL_SEC:
            return data
    data = fetch_ohlcv_file(date)
    _ohlcv_content_cache[date] = (data, time.time())
    return data

def resolve_ratio_dates(target_date: str | None) -> tuple[str | None, str | None]:
    """
    ratio モード専用：target_date が有効なアーカイブ日ならその日と直前の営業日を、
    無効／未指定ならアーカイブ内の最新2営業日を返す
    （旧 data.json 版の「target_date が見つからない場合は最新2日にフォールバックする」
    挙動をそのまま踏襲する）。
    """
    dates = get_ohlcv_dates()
    if target_date and target_date in dates:
        idx = dates.index(target_date)
        if idx + 1 >= len(dates):
            return None, None
        return dates[idx], dates[idx + 1]
    if len(dates) < 2:
        return None, None
    return dates[0], dates[1]

def resolve_date_ranking_dates(target_date: str) -> tuple[str | None, str | None]:
    """
    date_ranking モード専用：target_date が有効なアーカイブ日ならその日と直前の営業日を返す。
    旧 data.json 版と同様、フォールバックは行わない（見つからなければ (None, None)）。
    """
    dates = get_ohlcv_dates()
    if target_date not in dates:
        return None, None
    idx = dates.index(target_date)
    if idx + 1 >= len(dates):
        return None, None
    return target_date, dates[idx + 1]

def list_margin_dates() -> list[str]:
    """
    GitHub trees API から data/margin/**/margin_YYYYMMDD.json を抽出し、
    降順（新しい日付が先頭）で返す。list_ohlcv_dates() と同一パターン。
    """
    try:
        resp = requests.get(GIT_TREE_API, headers=github_headers())
        resp.raise_for_status()
        tree = resp.json().get("tree", [])
        dates = [
            m.group(1)
            for item in tree
            if (m := re.match(r"data/margin/\d{6}/margin_(\d{8})\.json$", item.get("path", "")))
        ]
        return sorted(dates, reverse=True)
    except Exception as e:
        print("Failed to list margin dates:", e)
        return []

def fetch_margin_file(date: str) -> tuple[dict, dict]:
    """
    1日分の margin_YYYYMMDD.json を取得する。戻り値は (issues, meta)。失敗時は ({}, {})。
    2026-09追加：/margin_info が信用残の基準日（meta.jpx_weekly_base_date /
    meta.jpx_daily_base_date）を参照する必要が生じたため、従来 issues のみを
    返していたところを meta も合わせて返すよう拡張した（本関数は get_latest_margin()
    からのみ呼ばれる内部ヘルパーであり、公開APIではないため戻り値の拡張とした）。
    """
    try:
        resp = requests.get(f"{RAW_MARGIN_PREFIX}{date[:6]}/margin_{date}.json", headers=github_headers())
        resp.raise_for_status()
        payload = json.loads(resp.text)
        return payload.get("issues", {}), payload.get("meta", {})
    except Exception as e:
        print(f"Failed to load margin_{date}.json:", e)
        return {}, {}

def get_latest_margin() -> tuple[str | None, dict]:
    """
    最新の margin アーカイブ（日付, issues）を TTL キャッシュ付きで返す。
    取得に失敗した場合は、保持している直前のキャッシュ（初回失敗時は (None, {})）を返す。
    起動時（load_ticker_list() 等と同じ位置）に1回呼び出してキャッシュを温める。
    戻り値（date, issues のタプル）は margin_bb モードが利用しているため変更しない。
    meta（基準日情報）は同じ _margin_latest_cache に保持し、get_latest_margin_meta() から
    別途取得する（2026-09追加。/margin_info が利用する）。
    """
    cache = _margin_latest_cache
    if cache["issues"] and (time.time() - cache["checked_at"]) < MARGIN_LATEST_CACHE_TTL_SEC:
        return cache["date"], cache["issues"]

    dates = list_margin_dates()
    if not dates:
        return cache["date"], cache["issues"]

    latest = dates[0]
    if latest != cache["date"] or not cache["issues"]:
        issues, meta = fetch_margin_file(latest)
        if not issues:
            return cache["date"], cache["issues"]
        cache["date"], cache["issues"], cache["meta"] = latest, issues, meta

    cache["checked_at"] = time.time()
    return cache["date"], cache["issues"]

def get_latest_margin_meta() -> dict:
    """
    get_latest_margin() と同じキャッシュ（_margin_latest_cache）から meta
    （jpx_weekly_base_date・jpx_daily_base_date・kubun_base_date）のみを取り出す。
    本関数単体では外部通信・TTL判定を行わないため、同一リクエスト内で先に
    get_latest_margin() を呼び出しキャッシュを温めてから使うこと。
    """
    return _margin_latest_cache["meta"]

def load_market_cap():
    """
    銘柄ごとの発行済株式数（{コード: 株数}）を market_cap.json から読み込む。
    発行済株式数は株式分割・自己株買い等がなければ短期間では変化しないため、
    ohlcv アーカイブ（日次更新。2026-07、data.json から変更）とは別に、
    低頻度（週次を想定）で更新される市場データを想定している。生成は scripts/fetch_market_cap.py・
    .github/workflows/market_cap.yml を参照。
    時価総額そのもの（円建ての金額）ではなく株数を保持するのは、
    日々変動する終値と組み合わせて時価総額を都度計算するため
    （時価総額を直接保存すると、株価が動くたびに再生成が必要になり非効率）。
    """
    global market_cap_json
    try:
        resp = requests.get(MARKET_CAP_JSON_URL)
        resp.raise_for_status()
        market_cap_json = json.loads(resp.text)
    except Exception as e:
        print("Failed to load market_cap.json:", e)
        market_cap_json = {}

def calc_market_cap(code: str, price) -> float | None:
    """
    銘柄コードと株価から時価総額（円）を算出する。
    発行済株式数が market_cap_json に存在しない、または price が不正な場合は None を返す
    （フロント側は None を「-」として表示する）。
    """
    try:
        shares = market_cap_json.get(str(code))
        if not shares or price is None:
            return None
        return round(shares * price, 0)
    except Exception:
        return None

def load_trading_dates():
    """
    直近3か月の市場開場日一覧を取得し、trading_dates_cache に格納する。
    yfinance によるYahoo Financeへの外部通信は数秒〜十数秒かかることがあり、
    これをリクエスト処理のたびに行うと、Renderのコールドスタート（dyno起動）に
    かかる時間と合算してタイムアウトしてしまう不具合があった（2026-07 修正）。
    load_ticker_list() / load_ohlcv_dates() と同様に、起動時（モジュール読み込み時）に
    1回だけ実行してキャッシュし、/trading_dates はキャッシュを返すだけにする。
    """
    global trading_dates_cache
    try:
        index_symbol = "^N225"
        df = yf.download(index_symbol, period="3mo", interval="1d", progress=False)
        if df.empty:
            print("Failed to load trading dates: empty data")
            trading_dates_cache = []
            return

        df.index = pd.to_datetime(df.index, errors="coerce")
        df = df.dropna(how="all")

        trading_dates_cache = sorted(df.index.strftime("%Y%m%d").tolist(), reverse=True)
    except Exception as e:
        print("Failed to load trading dates:", e)
        trading_dates_cache = []

load_ticker_list()
load_ohlcv_dates()
load_market_cap()
load_trading_dates()
get_latest_margin()  # margin_bb モード用（最新の信用取引データ）

# ============================
# ユーティリティ
# ============================
def parse_exclude_markets(exclude_markets: str) -> set:
    """カンマ区切りの除外市場文字列を set に変換する"""
    if not exclude_markets:
        return set()
    return {m.strip() for m in exclude_markets.split(",") if m.strip()}

def get_market_segment(ticker_row: dict) -> str | None:
    """
    ticker_list の1行から「市場・商品区分」を取得して返す（例：「プライム（内国株式）」「ETF・ETN」）。
    列が無い・欠損（pd.read_excel 由来の NaN）・空文字の場合は None を返す。
    画面表示用の短縮・絞り込み（プライム／スタンダード／グロースのみ表示）は
    フロントエンド（screening.js の MARKET_SEGMENT_LABELS）の責務とし、
    API は元の区分名をそのまま返す（CSV 出力でも元の区分名を使うため）。
    """
    value = ticker_row.get("市場・商品区分")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()

# compare モード：銘柄ごとの終値取得（yfinance 通信）を並列実行する際の
# 最大同時実行数。大きくしすぎると Yahoo Finance 側のレート制限に
# 抵触しやすくなるため、あえて小さめの値に固定している。
COMPARE_FETCH_MAX_WORKERS = 8

def fetch_close_price(code: str, date: str) -> float | None:
    """
    指定銘柄コードの指定日（YYYYMMDD）の終値を取得する。
    compare モードは ohlcv アーカイブ（ratio/date_ranking/heuristics/block が参照する
    日次OHLCV）を経由せず、常に yfinance から個別取得する設計を維持している
    （2026-07、data.json の恒久アーカイブ化後も本方針は変更していない）。
    """
    try:
        symbol = f"{code}.T"
        target = pd.to_datetime(date, format="%Y%m%d")
        # 土日祝を跨ぐ可能性を考慮し前後の余裕を持たせて取得
        df = yf.download(
            symbol,
            start=target - pd.Timedelta(days=7),
            end=target + pd.Timedelta(days=1),
            interval="1d",
            progress=False,
        )
        if df.empty:
            return None

        if isinstance(df.columns, pd.MultiIndex):
            try:
                df = df.xs(symbol, level=1, axis=1)
            except Exception:
                pass

        df.index = pd.to_datetime(df.index, errors="coerce")
        df = df.dropna(subset=["Close"])

        match = df[df.index.strftime("%Y%m%d") == date]
        if match.empty:
            return None

        return round(float(match["Close"].iloc[0]), 2)

    except Exception:
        return None

def fetch_close_prices_range(code: str, from_date: str, to_date: str) -> dict[str, float]:
    """
    指定銘柄コードの from_date〜to_date（両端含む）の終値を、
    yfinance から1回の呼び出しでまとめて取得する。
    compare モードの all_market_days=true（全営業日比較）専用。
    fetch_close_price(code, date) を対象日数ぶんループすると
    銘柄数×対象日数の外部通信が発生し、Yahoo Finance のレート制限や
    Renderのタイムアウトを招くリスクが高いため、範囲取得1回に集約する
    （/trading_dates が同様の理由でキャッシュ化された経緯と同じ配慮）。
    取得失敗時は空 dict を返す。
    """
    try:
        symbol = f"{code}.T"
        start = pd.to_datetime(from_date, format="%Y%m%d")
        end = pd.to_datetime(to_date, format="%Y%m%d") + pd.Timedelta(days=1)

        df = yf.download(symbol, start=start, end=end, interval="1d", progress=False)
        if df.empty:
            return {}

        if isinstance(df.columns, pd.MultiIndex):
            try:
                df = df.xs(symbol, level=1, axis=1)
            except Exception:
                pass

        df.index = pd.to_datetime(df.index, errors="coerce")
        df = df.dropna(subset=["Close"])

        return {
            d: round(float(c), 2)
            for d, c in zip(df.index.strftime("%Y%m%d"), df["Close"])
        }
    except Exception:
        return {}

def _fetch_compare_prices(code: str, from_date: str, to_date: str, all_market_days: bool):
    """
    compare モード：1銘柄ぶんの終値取得（I/O部分のみ）。
    ThreadPoolExecutor から並列に呼び出されることを前提とした関数のため、
    ticker_list 照合や予測ロジックなど、外部通信を伴わない処理は含めない
    （それらは呼び出し側で従来通り直列に行う）。
    戻り値: (from_close, close_map)
      - all_market_days=False: close_map は {to_date: to_close}（取得失敗時は空 dict）
      - all_market_days=True : close_map は fetch_close_prices_range の結果
    """
    from_close = fetch_close_price(code, from_date)

    if all_market_days:
        close_map = fetch_close_prices_range(code, from_date, to_date)
    else:
        to_close = fetch_close_price(code, to_date)
        close_map = {to_date: to_close} if to_close is not None else {}

    return from_close, close_map

# ============================
# block モード（超大口検出）
# ============================
# 銘柄ごとの1分足取得（yfinance 通信）を並列実行する際の最大同時実行数。
# compare モードと同様、Yahoo Finance 側のレート制限を考慮して小さめに固定する。
BLOCK_FETCH_MAX_WORKERS = 8

# 単一バーの推定売買代金がこの金額（円）以上の場合に「超大口の可能性あり」と判定する
# デフォルト値（歩み値ベースの目視判断で使われていた「1億円」を踏襲）
BLOCK_TRADE_DEFAULT_THRESHOLD_YEN = 100_000_000

# 一次スクリーニング（日次売買代金ランキング）で1分足取得の対象とする候補数の既定値。
# 大きくするほど検出漏れは減るが、1分足取得（外部通信）の回数が比例して増える。
BLOCK_CANDIDATE_DEFAULT_LIMIT = 50

# 1分足が取得できるのは直近7日程度という Yahoo Finance 側の制約があるため、
# target_date はこの制約に収まる日付のみ受け付ける。
# trading_dates_cache は降順（新しい日付が先頭）なので、
# 先頭から数件が「1分足取得が期待できる」対象日となる。
# 7日ではなく6営業日としているのは、Yahoo側の「直近7日」が暦日ベースであるのに対し
# trading_dates_cache は営業日ベースのため、境界付近での取得失敗（休日を挟んで
# 7営業日 > 7暦日 になるケース）を避けるための安全マージン。
BLOCK_RECENT_TRADABLE_DAYS = 6

def fetch_1m_bars(code: str, target_date: str) -> pd.DataFrame | None:
    """
    指定銘柄コードの指定日（YYYYMMDD）の1分足（Open/High/Low/Close/Volume）を取得する。
    yfinance の 1分足は Yahoo Finance 側の制約により直近7日程度しか取得できない
    （BLOCK_RECENT_TRADABLE_DAYS を参照）。取得失敗・データなしの場合は None を返す。
    """
    try:
        symbol = f"{code}.T"
        target = pd.to_datetime(target_date, format="%Y%m%d")
        df = yf.download(
            symbol,
            start=target,
            end=target + pd.Timedelta(days=1),
            interval="1m",
            progress=False,
        )
        if df.empty:
            return None

        if isinstance(df.columns, pd.MultiIndex):
            try:
                df = df.xs(symbol, level=1, axis=1)
            except Exception:
                pass

        df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
        if df.empty:
            return None

        return df
    except Exception:
        return None

def detect_block_bars(df: pd.DataFrame, threshold_yen: float) -> pd.DataFrame:
    """
    1分足DataFrameから、単一バーの推定売買代金が threshold_yen 以上のバーを抽出する。
    歩み値（個々の約定）は取得できないため、「出来高 × バー内の代表値
    （高値・安値・終値の平均＝いわゆる typical price）」を1分間の約定代金の近似値として扱う。
    該当バーがなければ空のDataFrameを返す。
    """
    typical_price = (df["High"] + df["Low"] + df["Close"]) / 3
    bar_value = df["Volume"] * typical_price

    hits = df[bar_value >= threshold_yen].copy()
    if hits.empty:
        return hits

    hits["bar_value"] = bar_value[bar_value >= threshold_yen]
    hits["price_change_pct"] = (hits["Close"] - hits["Open"]) / hits["Open"] * 100
    return hits

def _fetch_block_detection(code: str, target_date: str, threshold_yen: float):
    """
    block モード：1銘柄ぶんの1分足取得・検出処理（I/O部分を含む）。
    ThreadPoolExecutor から並列に呼び出されることを前提とした関数。
    該当バーがなければ None を返す（超大口の兆候なし＝結果に含めない）。
    """
    df = fetch_1m_bars(code, target_date)
    if df is None:
        return None

    hits = detect_block_bars(df, threshold_yen)
    if hits.empty:
        return None

    # 単一バーの推定売買代金が最大の1本を代表値として採用する
    max_row = hits.loc[hits["bar_value"].idxmax()]

    # 価格変化率の絶対値が大きい（値を飛ばして約定させた）ほど「顕在的な大口」、
    # 小さい（値をほぼ動かさずに吸収した）ほど「潜在的な大口（吸収）」寄りと解釈する。
    # 0.3% は目視判断の目安として置いた暫定値であり、確定的な閾値ではない。
    trade_type = "値飛ばし" if abs(max_row["price_change_pct"]) >= 0.3 else "吸収"

    return {
        "検出件数": int(len(hits)),
        "最大売買代金": round(float(max_row["bar_value"]), 0),
        "検出時刻": max_row.name.strftime("%H:%M"),
        "価格変化率": round(float(max_row["price_change_pct"]), 2),
        "タイプ": trade_type,
    }

# ============================
# margin_bb モード（信用需給悪化 × ボリンジャーバンド）
# ============================
# 信用倍率（JPX信用倍率＝買残/売残）の下限の既定値
MARGIN_BB_DEFAULT_RATIO = 5.0

# 買残（JPX信用買残。単位：株）の最低値の既定値。
# 売残0の銘柄は信用倍率が算出できず null になるため（倍率＝∞として扱い除外しない）、
# 買残がごく少量の銘柄が混入しないよう、買残の下限で足切りする。
MARGIN_BB_DEFAULT_MIN_BUY_BALANCE = 100_000

# BB算出に必要な過去日の日次OHLCV（ohlcv_YYYYMMDD.json）を並列取得する際の最大同時実行数
# （GitHub Raw への同時接続数を抑えるため、他モードと同じ 8 に固定）
MARGIN_BB_FETCH_MAX_WORKERS = 8

def get_ohlcv_window(target_date: str, days: int) -> list[dict]:
    """
    ohlcv アーカイブ上の target_date を先頭とする直近 days 営業日ぶんの日次OHLCVを、
    新しい順（先頭が target_date）のリストで返す。
    未キャッシュの日付は並列取得する（キャッシュ済みなら外部通信なし）。
    アーカイブに target_date が無い・履歴が days 日に満たない・取得に失敗した日がある場合は ValueError。
    """
    dates = get_ohlcv_dates()
    if target_date not in dates:
        raise ValueError(f"target_date {target_date} is not in ohlcv archive")

    idx = dates.index(target_date)
    window_dates = dates[idx: idx + days]
    if len(window_dates) < days:
        raise ValueError(f"ohlcv history is insufficient: {len(window_dates)} of {days} days")

    with ThreadPoolExecutor(max_workers=min(MARGIN_BB_FETCH_MAX_WORKERS, len(window_dates))) as executor:
        window = list(executor.map(get_ohlcv_for_date, window_dates))

    # fetch_ohlcv_file() は失敗時に空 dict を返し、get_ohlcv_for_date() はそれを
    # そのままキャッシュしてしまう（過去日分は無期限）。一時的な通信失敗が
    # 次回以降も残らないよう、空だった日付のキャッシュを破棄して再取得できるようにする。
    failed = [d for d, data in zip(window_dates, window) if not data]
    for d in failed:
        _ohlcv_content_cache.pop(d, None)
    if failed:
        raise ValueError(f"failed to load ohlcv files: {', '.join(failed)}")

    return window

# ============================
# /dates（プルダウン用）
# ============================
@app.get("/dates")
def get_dates():
    try:
        dates = get_ohlcv_dates()
        if not dates:
            return {"error": "no ohlcv date data"}
        return {"status": "ok", "dates": dates}
    except Exception as e:
        return {"error": "failed to load dates", "detail": str(e)}

# ============================
# /trading_dates（compare モードの比較元日付用）
# ============================
@app.get("/trading_dates")
def get_trading_dates():
    """
    直近3か月の市場開場日一覧を返す。
    ohlcv アーカイブ（旧 data.json）は日付ごとに恒久保存されているが、
    compare モードの比較元日付セレクタには「市場が開いていた日」という
    暦カレンダー情報そのものが必要なため、
    起動時（モジュール読み込み時）に load_trading_dates() で1回だけ取得した
    trading_dates_cache を返す（2026-07 修正。以前はリクエスト毎に
    yfinance へ問い合わせていたが、Renderのコールドスタート時に
    起動遅延と外部通信時間が合算してタイムアウトする不具合があったため、
    /dates（get_ohlcv_dates()）と同じ「起動時に1回だけ取得してキャッシュする」
    方式に統一した）。
    ただし、起動時の取得自体が外部通信の失敗で空振りした場合、リトライが
    一切行われず、プロセスが再起動されるまで永久に失敗し続ける不具合が
    あったため、2026-07 にキャッシュが空の場合のみリクエスト時にその場で
    再取得を試みるフォールバックを追加した。これにより、キャッシュ済みの
    通常時は高速な応答を維持しつつ、起動時取得が失敗した場合でも
    次のリクエストで自己回復できるようにしている
    （元々の「コールドスタート時のみ失敗し、その後のリロードでは
    正常に取得できる」という挙動に近い形に戻している）。
    """
    global trading_dates_cache
    try:
        if not trading_dates_cache:
            load_trading_dates()
        if not trading_dates_cache:
            return {"error": "no trading date data"}
        return {"status": "ok", "dates": trading_dates_cache}
    except Exception as e:
        return {"error": "failed to load trading dates", "detail": str(e)}

# ============================
# /heuristics_dates
# ============================
@app.get("/heuristics_dates")
def get_heuristics_dates():
    """
    GitHub trees API を1回だけ叩き、
    data/heuristics/**/heuristics_YYYYMMDD.json を抽出。
    エラー時は詳細を返却する。
    Token を付与して rate limit を回避。
    """
    try:
        resp = requests.get(GIT_TREE_API, headers=github_headers())
        if resp.status_code != 200:
            return {
                "error": "GitHub API error",
                "status": resp.status_code,
                "detail": resp.text
            }

        tree = resp.json().get("tree", [])
        dates = []

        for item in tree:
            path = item.get("path", "")
            # data/heuristics/202606/heuristics_20260615.json
            m = re.match(r"data/heuristics/\d{6}/heuristics_(\d{8})\.json$", path)
            if m:
                dates.append(m.group(1))

        return {
            "status": "ok",
            "dates": sorted(dates, reverse=True)
        }

    except Exception as e:
        return {"error": "exception", "detail": str(e)}

# ============================
# /short_entry_dates
# ============================
@app.get("/short_entry_dates")
def get_short_entry_dates():
    """
    GitHub trees API を1回だけ叩き、
    data/short_entry/**/short_entry_YYYYMMDD.json を抽出（/heuristics_dates と同一パターン）。
    エラー時は詳細を返却する。
    Token を付与して rate limit を回避。
    """
    try:
        resp = requests.get(GIT_TREE_API, headers=github_headers())
        if resp.status_code != 200:
            return {
                "error": "GitHub API error",
                "status": resp.status_code,
                "detail": resp.text
            }

        tree = resp.json().get("tree", [])
        dates = []

        for item in tree:
            path = item.get("path", "")
            # data/short_entry/202610/short_entry_20261023.json
            m = re.match(r"data/short_entry/\d{6}/short_entry_(\d{8})\.json$", path)
            if m:
                dates.append(m.group(1))

        return {
            "status": "ok",
            "dates": sorted(dates, reverse=True)
        }

    except Exception as e:
        return {"error": "exception", "detail": str(e)}

# ============================
# /bottom_entry_dates
# ============================
@app.get("/bottom_entry_dates")
def get_bottom_entry_dates():
    """
    GitHub trees API を1回だけ叩き、
    data/bottom_entry/**/bottom_entry_YYYYMMDD.json を抽出（/short_entry_dates と同一パターン）。
    エラー時は詳細を返却する。
    Token を付与して rate limit を回避。
    """
    try:
        resp = requests.get(GIT_TREE_API, headers=github_headers())
        if resp.status_code != 200:
            return {
                "error": "GitHub API error",
                "status": resp.status_code,
                "detail": resp.text
            }

        tree = resp.json().get("tree", [])
        dates = []

        for item in tree:
            path = item.get("path", "")
            # data/bottom_entry/202610/bottom_entry_20261023.json
            m = re.match(r"data/bottom_entry/\d{6}/bottom_entry_(\d{8})\.json$", path)
            if m:
                dates.append(m.group(1))

        return {
            "status": "ok",
            "dates": sorted(dates, reverse=True)
        }

    except Exception as e:
        return {"error": "exception", "detail": str(e)}

# ============================
# /distribution_dates
# ============================
@app.get("/distribution_dates")
def get_distribution_dates():
    """
    GitHub trees API を1回だけ叩き、
    data/distribution/**/distribution_YYYYMMDD.json を抽出（/bottom_entry_dates と同一パターン）。
    エラー時は詳細を返却する。
    Token を付与して rate limit を回避。
    """
    try:
        resp = requests.get(GIT_TREE_API, headers=github_headers())
        if resp.status_code != 200:
            return {
                "error": "GitHub API error",
                "status": resp.status_code,
                "detail": resp.text
            }

        tree = resp.json().get("tree", [])
        dates = []

        for item in tree:
            path = item.get("path", "")
            # data/distribution/202610/distribution_20261023.json
            m = re.match(r"data/distribution/\d{6}/distribution_(\d{8})\.json$", path)
            if m:
                dates.append(m.group(1))

        return {
            "status": "ok",
            "dates": sorted(dates, reverse=True)
        }

    except Exception as e:
        return {"error": "exception", "detail": str(e)}

# ============================
# 市場騰落（market_breadth。2026-12 追加）
#   GET /market_breadth_dates   アーカイブの日付一覧（降順）
#   GET /market_breadth         指定日のアーカイブ（日足・週足・月足それぞれの市場別／業種別／市場への寄与度）
#   GET /market_breadth_series  チャート用の時系列（timeframe は /chart と同じ 1d / 1wk / 1mo）
# アーカイブは scripts/market_breadth.js が生成する。本ブロックは読み取り専用で、集計・算出は行わない
# （足の組み立ては app/market_breadth.py）。
# ============================
MARKET_BREADTH_DATE_PATTERN = re.compile(r"^\d{8}$")
MARKET_BREADTH_DATES_CACHE_TTL_SEC = 300      # 5分（get_ohlcv_dates と同じ）
MARKET_BREADTH_LATEST_CACHE_TTL_SEC = 300     # 最新日のアーカイブは1日に複数回上書きされ得るため短い TTL で再取得する
MARKET_BREADTH_ARCHIVE_CACHE_MAX = 400        # 1ファイル約17KB。過去日は不変のため LRU で保持する
MARKET_BREADTH_FETCH_MAX_WORKERS = 8
MARKET_BREADTH_SECTOR_MAX_LENGTH = 20

_market_breadth_dates_cache: list[str] = []   # 降順
_market_breadth_dates_cache_at: float = 0.0
_market_breadth_archive_cache: "OrderedDict[str, tuple[dict, float]]" = OrderedDict()  # date -> (data, fetched_at)
_market_breadth_archive_cache_lock = threading.Lock()

def list_market_breadth_dates() -> list[str] | None:
    """GitHub trees API から data/market_breadth/**/market_breadth_YYYYMMDD.json を抽出し降順で返す。
    取得に失敗した場合は None（アーカイブが0件の場合の空リストと区別する）。"""
    try:
        resp = requests.get(GIT_TREE_API, headers=github_headers())
        resp.raise_for_status()
        tree = resp.json().get("tree", [])
        dates = [
            m.group(1)
            for item in tree
            if (m := re.match(r"data/market_breadth/\d{6}/market_breadth_(\d{8})\.json$", item.get("path", "")))
        ]
        return sorted(dates, reverse=True)
    except Exception as e:
        print("Failed to list market_breadth dates:", e)
        return None

def get_market_breadth_dates() -> list[str] | None:
    """アーカイブの日付一覧を TTL キャッシュ付きで返す。取得に失敗した場合は直前のキャッシュを返し、
    一度も取得できていなければ None（0件の場合の空リストと区別する）。"""
    global _market_breadth_dates_cache, _market_breadth_dates_cache_at
    if _market_breadth_dates_cache_at == 0.0 or (time.time() - _market_breadth_dates_cache_at) > MARKET_BREADTH_DATES_CACHE_TTL_SEC:
        dates = list_market_breadth_dates()
        if dates is not None:
            _market_breadth_dates_cache = dates
            _market_breadth_dates_cache_at = time.time()
        elif _market_breadth_dates_cache_at == 0.0:
            return None
    return _market_breadth_dates_cache

def get_market_breadth_archive(date: str) -> dict:
    """1日分の market_breadth アーカイブを LRU キャッシュ付きで取得する（失敗時は空 dict。失敗はキャッシュしない）。"""
    dates = get_market_breadth_dates()
    is_latest = bool(dates) and date == dates[0]
    with _market_breadth_archive_cache_lock:
        cached = _market_breadth_archive_cache.get(date)
        if cached and (not is_latest or (time.time() - cached[1]) < MARKET_BREADTH_LATEST_CACHE_TTL_SEC):
            _market_breadth_archive_cache.move_to_end(date)
            return cached[0]

    try:  # 通信はロックの外で行う
        resp = requests.get(
            f"{RAW_MARKET_BREADTH_PREFIX}{date[:6]}/market_breadth_{date}.json",
            headers=github_headers(), timeout=30,
        )
        resp.raise_for_status()
        data = json.loads(resp.text)
    except Exception as e:
        print(f"Failed to load market_breadth_{date}.json:", e)
        return {}

    with _market_breadth_archive_cache_lock:
        _market_breadth_archive_cache[date] = (data, time.time())
        _market_breadth_archive_cache.move_to_end(date)
        while len(_market_breadth_archive_cache) > MARKET_BREADTH_ARCHIVE_CACHE_MAX:
            _market_breadth_archive_cache.popitem(last=False)
    return data

@app.get("/market_breadth_dates")
def market_breadth_dates():
    dates = get_market_breadth_dates()
    if dates is None:
        return {"error": "failed to list market_breadth dates"}
    return {"status": "ok", "dates": dates}

@app.get("/market_breadth")
def market_breadth(target_date: str):
    # target_date は一覧に含まれる日付のみ許可する（URL の組み立てに任意の文字列を使わない）
    dates = get_market_breadth_dates()
    if dates is None:
        return {"error": "failed to list market_breadth dates"}
    if not MARKET_BREADTH_DATE_PATTERN.match(target_date) or target_date not in dates:
        return {"error": "invalid target_date", "detail": "market_breadth アーカイブに存在する日付（YYYYMMDD）を指定してください。"}
    data = get_market_breadth_archive(target_date)
    if not data:
        return {"error": "failed to load market_breadth"}
    return {"status": "ok", "data": data}

@app.get("/market_breadth_series")
def market_breadth_series(
    timeframe: str = "1d",
    market: str = "プライム",
    sector: str | None = None,
    limit: int = BREADTH_DEFAULT_LIMIT,
):
    if timeframe not in BREADTH_TIMEFRAMES:
        return {"error": "invalid timeframe"}
    if market not in BREADTH_MARKET_LABELS:
        return {"error": "invalid market", "detail": "プライム / スタンダード / グロース のいずれかを指定してください。"}
    if sector is not None and (not sector.strip() or len(sector) > MARKET_BREADTH_SECTOR_MAX_LENGTH):
        return {"error": "invalid sector"}
    if not 1 <= limit <= BREADTH_MAX_LIMIT:
        return {"error": "invalid limit", "detail": f"1〜{BREADTH_MAX_LIMIT} で指定してください。"}

    dates = get_market_breadth_dates()
    if dates is None:
        return {"error": "failed to list market_breadth dates"}
    picked = pick_bar_dates(dates, timeframe, limit)
    if not picked:
        return {"error": "no data"}
    with ThreadPoolExecutor(max_workers=MARKET_BREADTH_FETCH_MAX_WORKERS) as executor:
        archives = list(executor.map(get_market_breadth_archive, picked))
    bars = [bar for a in archives if a and (bar := build_bar(a, timeframe, market, sector))]
    if not bars:
        return {"error": "no data"}
    return {"status": "ok", "timeframe": timeframe, "market": market, "sector": sector, "bars": bars}

# ============================
# /screening（ratio + date_ranking + heuristics）
# ============================
@app.get("/screening")
def screening(
    mode: str = "ratio",
    volume_ratio: float = 5,
    shadow_ratio: float = 5,
    min_volume: float = 1_000_000,  # ratio モード用：出来高（当日）の最低条件
    target_date: str = None,
    exclude_markets: str = None,  # カンマ区切りで除外する市場・商品区分
    codes: str = None,            # heuristics 絞り込み／compare 対象銘柄（カンマ区切り）
    from_date: str = None,        # compare モード用：比較元日付
    to_date: str = None,          # compare モード用：比較先日付
    source_mode: str = None,      # compare モード用：CSV元モード（ratio/date/heuristics/空）
    all_market_days: bool = False,  # compare モード用：true の場合、比較元日付を基準に
                                     # 比較先日付までの全市場開場日と比較する
                                     # （既定 false ＝従来通りの2点比較。省略時は無改修で動作）
    threshold_yen: float = None,    # block モード用：単一バーの推定売買代金の検出閾値（円）
    candidate_limit: int = None,    # block モード用：1分足取得の対象とする候補数（日次売買代金上位）
    margin_ratio: float = None,     # margin_bb モード用：信用倍率（JPX信用倍率＝買残/売残）の下限（省略時 MARGIN_BB_DEFAULT_RATIO）
    min_buy_balance: float = None,  # margin_bb モード用：買残（JPX信用買残・株）の最低値（省略時 MARGIN_BB_DEFAULT_MIN_BUY_BALANCE）
    bb_zone: str = None,            # margin_bb モード用：ボリンジャーバンドのエリア（BB_ZONES のキー。省略時 DEFAULT_BB_ZONE＝+3σ以上）
    ranking_direction: str = "up",  # date_ranking モード用：up＝値上がり率（降順）／down＝値下がり率（昇順）
                                     # 省略時 up のため、本パラメータを送信しない既存の呼び出しは従来と同一の挙動
    name: str = None,               # symbol_search モード用：銘柄名（あいまい検索）。証券コードは既存の codes を共用
    stage: str = None,              # short_entry / bottom_entry モード用：all（監視＋エントリー）／entry（エントリーのみ）。省略時 all
    min_drop: str = None,           # bottom_entry モード用：高値からの下落率の下限（％）。省略時 15
    min_climax_ratio: str = None,   # bottom_entry モード用：投げ売り時の出来高倍率の下限（倍）。省略時 3
    min_climax_drop: str = None,    # bottom_entry モード用：投げ売り直前の急落率の下限（％）。省略時 10
    max_retest_vol: str = None,     # bottom_entry モード用：再テスト時の出来高（投げ売り日比）の上限（％）。省略時 50
    bottom: str = None,             # bottom_entry モード用：対象の底（all＝2番底・3番底／2／3）。省略時 all
    min_vol_ratio: str = None,      # distribution モード用：判定日の出来高倍率（直前50日平均比）の下限（倍）。省略時 2
    min_body_drop: str = None,      # distribution モード用：実体下落率（始値→終値）の下限（％）。省略時 3
    max_high_gap: str = None,       # distribution モード用：前日終値の直近高値からの乖離の許容幅（％）。省略時 10
    min_rise: str = None,           # distribution モード用：直前上昇率の下限（％）。省略時 20
    min_market_cap: str = None,     # distribution モード用：時価総額（円）の下限。省略時 0（指定なし）
):
    results = []

    # ----------------------------
    # モード A：出来高 × 上髭
    # ----------------------------
    if mode == "ratio":
        try:
            exclude_set = parse_exclude_markets(exclude_markets)

            today_key, prev_key = resolve_ratio_dates(target_date)
            if not today_key or not prev_key:
                return {"status": "ok", "data": []}

            today_data = get_ohlcv_for_date(today_key)
            prev_data = get_ohlcv_for_date(prev_key)

            for row in ticker_list:
                code = str(row["コード"])
                name = row["銘柄名"]
                symbol = code

                # 除外市場フィルタ（heuristics モードと同一ロジック）
                market = str(row.get("市場・商品区分", ""))
                if exclude_set and market in exclude_set:
                    continue

                today = today_data.get(symbol)
                prev = prev_data.get(symbol)

                if not today or not prev:
                    continue

                try:
                    prev_vol = prev.get("v")
                    today_vol = today.get("v")

                    if not prev_vol or prev_vol <= 0:
                        continue

                    vol_ratio_val = today_vol / prev_vol

                    high = today.get("h")
                    open_ = today.get("o")
                    close = today.get("c")

                    if high is None or open_ is None or close is None:
                        continue

                    upper_shadow = high - max(open_, close)
                    real_body = abs(close - open_)

                    if real_body <= 0:
                        continue

                    shadow_ratio_val = upper_shadow / real_body

                    if vol_ratio_val >= volume_ratio and shadow_ratio_val >= shadow_ratio and today_vol >= min_volume:
                        # 前日比（出来高）：(当日出来高 - 前日出来高) / 前日出来高 * 100
                        # vol_ratio_val（当日出来高 / 前日出来高）から導出できるが、
                        # 列見出し「出来高（前日出来高 / 前日比%）」の意味に合わせて
                        # 明示的に前日比（％）として算出する
                        vol_change_pct = (today_vol - prev_vol) / prev_vol * 100

                        results.append({
                            "コード": code,
                            "銘柄名": name,
                            "市場区分": get_market_segment(row),
                            "時価総額": calc_market_cap(code, close),
                            "終値": close,
                            "出来高": int(today_vol),
                            "前日出来高": int(prev_vol),
                            "出来高前日比": round(vol_change_pct, 2),
                            "売買代金": round(today_vol * close, 0),
                            "上髭": round(upper_shadow, 2),
                            "実体": round(real_body, 2),
                            "上髭実体比": round(shadow_ratio_val, 4),
                        })

                except Exception:
                    continue

            results.sort(key=lambda x: x["コード"])
            return {"status": "ok", "data": results}

        except Exception as e:
            return {"error": "ratio screening failed", "detail": str(e)}

    # ----------------------------
    # モード B：値上がり率ランキング
    # ----------------------------
    elif mode == "date_ranking":
        if not target_date:
            return {"error": "target_date is required"}

        if ranking_direction not in ("up", "down"):
            return {"error": "invalid ranking_direction", "detail": "ranking_direction は up または down を指定してください。"}

        try:
            today_key, prev_key = resolve_date_ranking_dates(target_date)
            if not today_key or not prev_key:
                return {"status": "ok", "data": []}

            today_data = get_ohlcv_for_date(today_key)
            prev_data = get_ohlcv_for_date(prev_key)

            for row in ticker_list:
                code = str(row["コード"])
                name = row["銘柄名"]
                symbol = code

                today = today_data.get(symbol)
                prev = prev_data.get(symbol)

                if not today or not prev:
                    continue

                try:
                    today_close = today.get("c")
                    prev_close = prev.get("c")

                    if not prev_close or prev_close <= 0:
                        continue

                    change_rate = (today_close - prev_close) / prev_close * 100

                    # 出来高・売買代金（2026-12 追加）。売買代金は ratio モードと同じ定義（出来高×終値）。
                    # 出来高が欠損している銘柄もランキングからは除外せず（順位は値上がり率のみで決まる）、
                    # 出来高・売買代金の両方を None にする（画面は「-」を表示する）。
                    today_vol = today.get("v")
                    has_volume = isinstance(today_vol, (int, float)) and today_vol >= 0

                    results.append({
                        "コード": code,
                        "銘柄名": name,
                        "市場区分": get_market_segment(row),
                        "時価総額": calc_market_cap(code, today_close),
                        "値上がり率": round(change_rate, 2),
                        "当日終値": today_close,
                        "前日終値": prev_close,
                        "出来高": int(today_vol) if has_volume else None,
                        "売買代金": round(today_vol * today_close, 0) if has_volume else None,
                        "日付": target_date
                    })

                except Exception:
                    continue

            # ranking_direction=down（値下がり率ランキング）は同じ「値上がり率」（符号付き騰落率）の
            # 昇順＝下落率の大きい順。出力フィールド名は互換性のため「値上がり率」のまま（値は負になる）。
            results.sort(key=lambda x: x["値上がり率"], reverse=(ranking_direction == "up"))
            return {"status": "ok", "data": results[:100]}

        except Exception as e:
            return {"error": "date_ranking failed", "detail": str(e)}

    # ----------------------------
    # モード C：heuristics
    # ----------------------------
    elif mode == "heuristics":
        if not target_date:
            return {"error": "target_date is required"}

        try:
            exclude_set = parse_exclude_markets(exclude_markets)

            yyyymm = target_date[:6]
            raw_url = f"{RAW_HEURISTICS_PREFIX}{yyyymm}/heuristics_{target_date}.json"

            resp = requests.get(raw_url, headers=github_headers())
            if resp.status_code != 200:
                return {
                    "error": "heuristics file not found",
                    "status": resp.status_code,
                    "url": raw_url
                }

            raw_dict = json.loads(resp.text)

            array_data = []
            for code, tech in raw_dict.items():
                code_str = str(code)

                # 銘柄名・市場区分の取得
                ticker_row = next(
                    (r for r in ticker_list if str(r["コード"]) == code_str),
                    None
                )
                if ticker_row is None:
                    continue

                # 除外市場フィルタ
                market = str(ticker_row.get("市場・商品区分", ""))
                if exclude_set and market in exclude_set:
                    continue

                name = ticker_row["銘柄名"]
                score = calc_heuristics_score(tech)

                # 時価総額の算出には ohlcv_YYYYMMDD.json（ratio/date_ranking モードと共通の
                # 日次OHLCV。2026-07、data.json から変更）の target_date 時点の終値を用いる
                # （heuristics JSON 自体は終値を含まないため）
                day_data = get_ohlcv_for_date(target_date)
                price_for_cap = day_data.get(code_str, {}).get("c")

                array_data.append({
                    "コード":       code_str,
                    "銘柄名":       name,
                    "市場区分":     get_market_segment(ticker_row),
                    "時価総額":     calc_market_cap(code_str, price_for_cap),
                    "アップスコア": score["up"],
                    "ダウンスコア": score["down"],
                    "applied_up_rules":   score.get("applied_up_rules", []),
                    "applied_down_rules": score.get("applied_down_rules", []),
                    **tech
                })

            # 証券コードによる絞り込み（指定時は上位20件制限を行わず全件返却）
            codes_filter = [c.strip() for c in (codes or "").split(",") if c.strip()]

            if codes_filter:
                filtered = [d for d in array_data if d["コード"] in codes_filter]
                # その証券コードのトレンド（アップ/ダウンスコアの大きい方）を設定
                for d in filtered:
                    d["トレンド"] = "up" if d["アップスコア"] >= d["ダウンスコア"] else "down"

                return {
                    "status": "ok",
                    "target_date": target_date,
                    "data": {
                        "up":   [d for d in filtered if d["トレンド"] == "up"],
                        "down": [d for d in filtered if d["トレンド"] == "down"],
                    }
                }

            top_up   = sorted(array_data, key=lambda x: x["アップスコア"], reverse=True)[:20]
            top_down = sorted(array_data, key=lambda x: x["ダウンスコア"], reverse=True)[:20]

            return {
                "status": "ok",
                "target_date": target_date,
                "data": {
                    "up":   top_up,
                    "down": top_down,
                }
            }

        except Exception as e:
            return {"error": "heuristics failed", "detail": str(e)}

    # ----------------------------
    # モード D：CSV/証券コード比較
    # ----------------------------
    elif mode == "compare":
        if not from_date or not to_date:
            return {"error": "from_date and to_date are required"}

        try:
            codes_list = [c.strip() for c in (codes or "").split(",") if c.strip()]
            if not codes_list:
                return {"error": "codes is required"}

            # source_mode に応じた予測ロジックの切替
            # - ratio（出来高×上髭）: 全件「上昇」予測
            # - date（値上がり率ランキング）: 予測なし
            # - heuristics: from_date 時点の heuristics JSON からトレンドを取得
            # - 証券コード直接入力（source_mode未指定）: 予測なし
            heuristics_trend_map = {}
            if source_mode == "heuristics":
                yyyymm = from_date[:6]
                raw_url = f"{RAW_HEURISTICS_PREFIX}{yyyymm}/heuristics_{from_date}.json"
                resp = requests.get(raw_url, headers=github_headers())
                if resp.status_code == 200:
                    raw_dict = json.loads(resp.text)
                    for code, tech in raw_dict.items():
                        score = calc_heuristics_score(tech)
                        heuristics_trend_map[str(code)] = (
                            "up" if score["up"] >= score["down"] else "down"
                        )

            # 全営業日比較モード（all_market_days=true）の対象日付一覧。
            # 比較元日付（from_date）自身は含めない（差分が常に0になるため）。
            # #compareFromDate・#compareToDateSelect の選択肢自体が
            # /trading_dates（＝この trading_dates_cache）から構築されているため、
            # 範囲内の日付はキャッシュのみで求まり、追加の外部通信は発生しない。
            all_market_dates = []
            if all_market_days:
                all_market_dates = sorted(
                    d for d in trading_dates_cache
                    if from_date < d <= to_date
                )
                if not all_market_dates:
                    return {"error": "no trading days between from_date and to_date"}

            # ticker_list 照合を先に済ませ、無効な証券コードには
            # yfinance への通信を発生させない（従来の挙動を踏襲）
            valid_codes = []
            code_name_map = {}
            code_market_map = {}   # コード → 市場区分（銘柄名と同様に ticker_list から1回で取得）
            for code in codes_list:
                ticker_row = next(
                    (r for r in ticker_list if str(r["コード"]) == code),
                    None
                )
                if ticker_row is None:
                    continue
                valid_codes.append(code)
                code_name_map[code] = ticker_row["銘柄名"]
                code_market_map[code] = get_market_segment(ticker_row)

            # 銘柄ごとの終値取得（yfinance 通信）を並列実行する。
            # 直列ループだと「1銘柄あたりの通信時間 × 銘柄数」がそのまま
            # レスポンス時間になっていたが、各銘柄の取得は互いに独立しているため
            # ThreadPoolExecutor で並列化することでレスポンス時間を短縮できる。
            # 結果は codes_list の順序を保つため、一旦 price_data に集約してから
            # valid_codes の順で結果を組み立てる（futures の完了順=結果の並び順にはしない）。
            price_data = {}
            if valid_codes:
                with ThreadPoolExecutor(
                    max_workers=min(COMPARE_FETCH_MAX_WORKERS, len(valid_codes))
                ) as executor:
                    futures = {
                        executor.submit(
                            _fetch_compare_prices, code, from_date, to_date, all_market_days
                        ): code
                        for code in valid_codes
                    }
                    for future in as_completed(futures):
                        code = futures[future]
                        try:
                            price_data[code] = future.result()
                        except Exception:
                            # 1銘柄の取得失敗が他銘柄に波及しないよう、
                            # 個別に失敗扱い（取得できなかった場合と同じ状態）にする
                            price_data[code] = (None, {})

            for code in valid_codes:
                name = code_name_map[code]
                market_segment = code_market_map[code]
                from_close, close_map = price_data.get(code, (None, {}))

                if from_close is None:
                    results.append({
                        "コード": code,
                        "銘柄名": name,
                        "市場区分": market_segment,
                        "時価総額": None,
                        "error": "終値データを取得できませんでした",
                    })
                    continue

                # 時価総額は比較元日付時点の株価（比較元終値）を基準に算出する。
                # コードごとに一定の値のため、対象日ループの外で1回だけ計算する。
                market_cap = calc_market_cap(code, from_close)

                if source_mode == "ratio":
                    prediction = "up"
                elif source_mode == "heuristics":
                    prediction = heuristics_trend_map.get(code)
                else:
                    # "date"（値上がり率ランキング）または証券コード直接入力
                    prediction = None

                # ------------------------------
                # 全営業日比較モード
                # ------------------------------
                if all_market_days:
                    for target_date in all_market_dates:
                        to_close = close_map.get(target_date)
                        if to_close is None:
                            # 比較元終値・予測は取得済みのため、対象日の終値のみ欠落した
                            # 状態として結果に含める（フロントの横持ち表示で比較元終値の
                            # 固定列を空白にしないため。2026-07 追加）
                            results.append({
                                "コード": code,
                                "銘柄名": name,
                                "市場区分": market_segment,
                                "時価総額": market_cap,
                                "比較先日付": target_date,
                                "比較元終値": from_close,
                                "予測": prediction,
                                "error": "終値データを取得できませんでした",
                            })
                            continue

                        diff_yen = round(to_close - from_close, 2)
                        diff_pct = round((to_close - from_close) / from_close * 100, 2) if from_close else None

                        results.append({
                            "コード": code,
                            "銘柄名": name,
                            "市場区分": market_segment,
                            "時価総額": market_cap,
                            "比較先日付": target_date,
                            "比較元終値": from_close,
                            "比較先終値": to_close,
                            "増減円": diff_yen,
                            "増減率": diff_pct,
                            "予測": prediction,
                        })
                    continue

                # ------------------------------
                # 既存：単一比較モード（挙動変更なし）
                # ------------------------------
                to_close = close_map.get(to_date)

                if to_close is None:
                    # 比較元終値・予測は取得済みのため、比較先終値のみ欠落した状態として
                    # 結果に含める（フロントの横持ち表示で比較元終値の固定列を
                    # 空白にしないため。2026-07 追加）
                    results.append({
                        "コード": code,
                        "銘柄名": name,
                        "市場区分": market_segment,
                        "時価総額": market_cap,
                        "比較元終値": from_close,
                        "予測": prediction,
                        "error": "終値データを取得できませんでした",
                    })
                    continue

                diff_yen = round(to_close - from_close, 2)
                diff_pct = round((to_close - from_close) / from_close * 100, 2) if from_close else None

                results.append({
                    "コード": code,
                    "銘柄名": name,
                    "市場区分": market_segment,
                    "時価総額": market_cap,
                    "比較元終値": from_close,
                    "比較先終値": to_close,
                    "増減円": diff_yen,
                    "増減率": diff_pct,
                    "予測": prediction,
                })

            return {"status": "ok", "data": results}

        except Exception as e:
            return {"error": "compare failed", "detail": str(e)}

    # ----------------------------
    # モード E：超大口検出（block）
    # ----------------------------
    elif mode == "block":
        if not target_date:
            return {"error": "target_date is required"}

        # 1分足は直近7日程度しか取得できない（Yahoo Finance 側の制約）ため、
        # 対象外の日付は1分足取得を試みる前に弾く（詳細は BLOCK_RECENT_TRADABLE_DAYS を参照）
        recent_tradable_dates = set(trading_dates_cache[:BLOCK_RECENT_TRADABLE_DAYS])
        if target_date not in recent_tradable_dates:
            return {
                "error": "target_date is out of range for 1-minute data",
                "detail": "1分足データは直近の取引日のみ取得可能です。直近の日付を選択してください。",
            }

        try:
            exclude_set = parse_exclude_markets(exclude_markets)
            threshold = threshold_yen if threshold_yen else BLOCK_TRADE_DEFAULT_THRESHOLD_YEN
            limit = candidate_limit if candidate_limit else BLOCK_CANDIDATE_DEFAULT_LIMIT

            # ------------------------------
            # 一次スクリーニング：日次売買代金（出来高×終値）による候補絞り込み
            # get_ohlcv_for_date(target_date) は ohlcv_YYYYMMDD.json 1ファイル分のみを
            # 取得する（未キャッシュの場合はGitHub Rawへの1回のHTTP取得が発生するが、
            # 全銘柄ぶんの1分足取得に比べれば軽量。2026-07、data.json 常駐方式から変更）。
            # 全銘柄（約4000銘柄）に対して毎回1分足を取得するのは非現実的
            # （Yahoo Finance のレート制限・応答時間の両面で）なため、
            # まずこの安価な処理で候補を上位 limit 件に絞り込む。
            # ------------------------------
            candidates = []
            day_data = get_ohlcv_for_date(target_date)
            for row in ticker_list:
                code = str(row["コード"])
                name = row["銘柄名"]

                market = str(row.get("市場・商品区分", ""))
                if exclude_set and market in exclude_set:
                    continue

                day = day_data.get(code)
                if not day:
                    continue

                volume = day.get("v")
                close = day.get("c")
                if not volume or not close:
                    continue

                candidates.append({
                    "コード": code,
                    "銘柄名": name,
                    "市場区分": get_market_segment(row),
                    "日次売買代金": volume * close,
                    "終値": close,
                })

            candidates.sort(key=lambda x: x["日次売買代金"], reverse=True)
            candidates = candidates[:limit]

            if not candidates:
                return {"status": "ok", "data": []}

            # ------------------------------
            # 二次検査：候補銘柄のみ1分足を並列取得し、単一バーの売買代金を検査する
            # ------------------------------
            results = []
            with ThreadPoolExecutor(
                max_workers=min(BLOCK_FETCH_MAX_WORKERS, len(candidates))
            ) as executor:
                futures = {
                    executor.submit(
                        _fetch_block_detection, c["コード"], target_date, threshold
                    ): c
                    for c in candidates
                }
                for future in as_completed(futures):
                    cand = futures[future]
                    try:
                        detection = future.result()
                    except Exception:
                        detection = None

                    if detection is None:
                        continue  # 該当バーなし（超大口の兆候なし）＝結果に含めない

                    results.append({
                        "コード": cand["コード"],
                        "銘柄名": cand["銘柄名"],
                        "市場区分": cand["市場区分"],
                        "時価総額": calc_market_cap(cand["コード"], cand["終値"]),
                        "日次売買代金": round(cand["日次売買代金"], 0),
                        **detection,
                    })

            results.sort(key=lambda x: x["最大売買代金"], reverse=True)
            return {"status": "ok", "data": results}

        except Exception as e:
            return {"error": "block screening failed", "detail": str(e)}

    # ----------------------------
    # モード F：信用需給悪化 × ボリンジャーバンド（margin_bb）
    # ----------------------------
    elif mode == "margin_bb":
        if not target_date:
            return {"error": "target_date is required"}

        zone_key = bb_zone or DEFAULT_BB_ZONE
        if zone_key not in BB_ZONES:
            return {"error": "invalid bb_zone", "detail": f"bb_zone は {', '.join(BB_ZONES)} のいずれかを指定してください。"}

        ratio_min = margin_ratio if margin_ratio is not None else MARGIN_BB_DEFAULT_RATIO
        if ratio_min <= 0:
            return {"error": "invalid margin_ratio", "detail": "margin_ratio は 0 より大きい数値を指定してください。"}

        buy_min = min_buy_balance if min_buy_balance is not None else MARGIN_BB_DEFAULT_MIN_BUY_BALANCE
        if buy_min < 0:
            return {"error": "invalid min_buy_balance", "detail": "min_buy_balance は 0 以上の数値を指定してください。"}

        try:
            exclude_set = parse_exclude_markets(exclude_markets)

            # 信用取引データは検索条件の日付（target_date）ではなく、常に最新の margin アーカイブを参照する（要件）
            margin_date, margin_issues = get_latest_margin()
            if not margin_issues:
                return {"error": "margin data not found"}

            # BB算出用：target_date を先頭とする直近 BB_PERIOD 営業日の日次OHLCV（新しい順）
            window = get_ohlcv_window(target_date, BB_PERIOD)

            hits = []  # (並び替えキー, 結果要素)
            for row in ticker_list:
                code = str(row["コード"])

                # 除外市場フィルタ（ratio / heuristics / block モードと同一ロジック）
                market = str(row.get("市場・商品区分", ""))
                if exclude_set and market in exclude_set:
                    continue

                issue = margin_issues.get(code)
                if not issue:
                    continue

                # 買残の下限（欠損の銘柄は対象外）
                buy = issue.get("JPX信用買残")
                sell = issue.get("JPX信用売残")
                if buy is None or buy < buy_min:
                    continue

                # 需給悪化：信用倍率が閾値以上。
                # 倍率 null は「売残0」（買残あり）の場合のみ倍率∞として条件を満たすものとして扱い、
                # 売残も欠損している（倍率を判断できない）銘柄は除外する
                ratio = issue.get("JPX信用倍率")
                if ratio is None:
                    if sell != 0:
                        continue
                elif ratio < ratio_min:
                    continue

                # 終値列（古い→新しい）。1日でも欠損があれば calc_bb_position が None を返す
                closes = [(day.get(code) or {}).get("c") for day in reversed(window)]
                position = calc_bb_position(closes)
                if position is None or not is_in_bb_zone(position, zone_key):
                    continue

                margin_status = issue.get("制度信用") or {}
                sell_ok = margin_status.get("売り建て")
                buy_ok = margin_status.get("買い建て")
                # 並び順：制度信用「売り建て」が○（True）の銘柄が先頭 → 次に「買い建て」が○（True）の銘柄が先頭
                # → BBエリア（σ帯）の降順 → 信用倍率の降順（∞＝売残0 が最上位）
                # 値が None（情報なし）の銘柄は ○ ではないため、False と同じ扱い（後方）とする
                sort_key = (
                    sell_ok is True,
                    buy_ok is True,
                    calc_bb_area(position),
                    float("inf") if ratio is None else ratio,
                )
                hits.append((sort_key, {
                    "コード": code,
                    "銘柄名": row["銘柄名"],
                    "市場区分": get_market_segment(row),
                    "時価総額": calc_market_cap(code, closes[-1]),
                    "終値": closes[-1],
                    "BB位置": round(position, 2),
                    "信用倍率": ratio,          # 売残0 の場合は null（JSON は ∞ を表現できないため）
                    "信用買残": buy,
                    "信用売残": sell,
                    "制度信用買い建て": margin_status.get("買い建て"),
                    "制度信用売り建て": margin_status.get("売り建て"),
                    "規制": issue.get("規制") or [],
                }))

            hits.sort(key=lambda h: h[0], reverse=True)
            return {
                "status": "ok",
                "target_date": target_date,
                "margin_date": margin_date,  # 参照した信用取引データ（最新アーカイブ）の日付
                "data": [h[1] for h in hits],
            }

        except Exception as e:
            return {"error": "margin_bb screening failed", "detail": str(e)}

    # ----------------------------
    # モード G：銘柄検索（symbol_search）
    #   証券コード（完全一致・カンマ区切り）または銘柄名（あいまい）のいずれかに合致する銘柄を、
    #   margin_bb と同一の項目で返す。margin_bb と異なり、信用倍率・買残・BB位置による絞り込みは行わず、
    #   信用データ・日足が欠損している銘柄も欠損値（null）のまま結果に含める。
    # ----------------------------
    elif mode == "symbol_search":
        if not target_date:
            return {"error": "target_date is required"}

        # --- 入力検証（公開 API のため、形式・件数・長さをサーバー側で制限する） ---
        code_list, invalid_codes = parse_codes(codes)
        if invalid_codes:
            return {"error": "invalid codes", "detail": ",".join(invalid_codes)[:100]}
        if len(code_list) > MAX_CODES:
            return {"error": "too many codes", "detail": f"codes は {MAX_CODES} 件以内で指定してください。"}
        if name and len(name) > MAX_NAME_LENGTH:
            return {"error": "name is too long", "detail": f"name は {MAX_NAME_LENGTH} 文字以内で指定してください。"}
        name_query = normalize_name(name)
        if not code_list and not name_query:
            return {"error": "codes or name is required"}

        try:
            # --- 検索：コードと銘柄名は OR 条件（いずれかに合致すれば対象） ---
            code_set = set(code_list)
            found_codes = set()   # codes のうち ticker_list に存在したもの（該当なしコードの通知用）
            matched = []          # (並び替えキー, コード, ticker_list の行)
            for row in ticker_list:
                code = str(row["コード"])
                by_code = code in code_set
                by_name = bool(name_query) and name_query in normalize_name(row["銘柄名"])
                if not (by_code or by_name):
                    continue
                if by_code:
                    found_codes.add(code)
                # 並び順：コード指定の該当銘柄（指定順）→ 銘柄名のみの該当銘柄（コード昇順）
                sort_key = (0, code_list.index(code)) if by_code else (1, code)
                matched.append((sort_key, code, row))

            matched.sort(key=lambda m: m[0])
            truncated = len(matched) > MAX_RESULTS
            matched = matched[:MAX_RESULTS]
            not_found_codes = [c for c in code_list if c not in found_codes]

            if not matched:  # 0件なら信用データ・日足の取得（外部通信）を省く
                return {
                    "status": "ok",
                    "target_date": target_date,
                    "margin_date": None,
                    "truncated": False,
                    "not_found_codes": not_found_codes,
                    "data": [],
                }

            # 信用取引データは margin_bb と同様、常に最新の margin アーカイブを参照する
            margin_date, margin_issues = get_latest_margin()
            if not margin_issues:
                return {"error": "margin data not found"}

            # BB算出用：target_date を先頭とする直近 BB_PERIOD 営業日の日次OHLCV（新しい順）
            window = get_ohlcv_window(target_date, BB_PERIOD)

            results = []
            for _, code, row in matched:
                # 終値列（古い→新しい）。1日でも欠損があれば calc_bb_position が None を返す
                closes = [(day.get(code) or {}).get("c") for day in reversed(window)]
                position = calc_bb_position(closes)

                issue = margin_issues.get(code) or {}   # 信用データが無い銘柄は空 dict（信用関連はすべて null）
                margin_status = issue.get("制度信用") or {}
                results.append({
                    "コード": code,
                    "銘柄名": row["銘柄名"],
                    "市場区分": get_market_segment(row),
                    "時価総額": calc_market_cap(code, closes[-1]),
                    "終値": closes[-1],
                    "BB位置": round(position, 2) if position is not None else None,
                    "信用倍率": issue.get("JPX信用倍率"),   # 売残0 は null（margin_bb と同じ表現）
                    "信用買残": issue.get("JPX信用買残"),
                    "信用売残": issue.get("JPX信用売残"),   # null なら「信用データなし」（フロントが倍率 null と区別する）
                    "制度信用買い建て": margin_status.get("買い建て"),
                    "制度信用売り建て": margin_status.get("売り建て"),
                    "規制": issue.get("規制") or [],
                })

            return {
                "status": "ok",
                "target_date": target_date,
                "margin_date": margin_date,   # 参照した信用取引データ（最新アーカイブ）の日付
                "truncated": truncated,
                "not_found_codes": not_found_codes,
                "data": results,
            }

        except Exception as e:
            return {"error": "symbol_search failed", "detail": str(e)}

    # ----------------------------
    # モード H：空売りエントリー検出（short_entry）
    #   scripts/short_entry.js が生成した short_entry_YYYYMMDD.json（日次アーカイブ）を読み、
    #   ヘッド・アンド・ショルダーズ・トップ後の「50日線での反発失敗」を監視／エントリーとして返す。
    #   検出は生成側（Actions）で済んでおり、ここでは ohlcv の再計算を行わない
    #   （時価総額の算出に使う終値も JSON 内の close を用いるため、ohlcv ファイルの取得も不要）。
    # ----------------------------
    elif mode == "short_entry":
        if not target_date:
            return {"error": "target_date is required"}
        if not re.fullmatch(r"\d{8}", target_date):
            return {"error": "invalid target_date", "detail": "target_date は YYYYMMDD 形式で指定してください。"}

        stage_filter, stage_error = parse_stage_filter(stage)
        if stage_error:
            return {"error": "invalid stage", "detail": stage_error}

        try:
            exclude_set = parse_exclude_markets(exclude_markets)

            raw_url = f"{RAW_SHORT_ENTRY_PREFIX}{target_date[:6]}/short_entry_{target_date}.json"
            resp = requests.get(raw_url, headers=github_headers(), timeout=30)
            if resp.status_code != 200:
                return {"error": "short_entry file not found", "status": resp.status_code}

            raw_dict = json.loads(resp.text).get("data", {})
            ticker_by_code = {str(r["コード"]): r for r in ticker_list}

            items = []
            for code, sig in raw_dict.items():
                code_str = str(code)

                ticker_row = ticker_by_code.get(code_str)
                if ticker_row is None:
                    continue

                # 除外市場フィルタ（他モードと同一ロジック）
                market = str(ticker_row.get("市場・商品区分", ""))
                if exclude_set and market in exclude_set:
                    continue

                # 表示対象：entry の場合はエントリー日の銘柄のみ（all は監視を含む）
                if stage_filter == "entry" and sig.get("stage") != "entry":
                    continue

                items.append(build_item(
                    code_str,
                    ticker_row["銘柄名"],
                    get_market_segment(ticker_row),
                    calc_market_cap(code_str, sig.get("close")),
                    sig,
                ))

            return {
                "status": "ok",
                "target_date": target_date,
                "data": sort_items(items),
            }

        except Exception as e:
            return {"error": "short_entry screening failed", "detail": str(e)}

    # ----------------------------
    # モード I：買い目線の下げ止まり検出（bottom_entry）
    #   scripts/bottom_entry.js が生成した bottom_entry_YYYYMMDD.json（日次アーカイブ）を読み、
    #   投げ売り後の2番底・3番底の確認（接近／底確認中／エントリー）を返す。
    #   検出は生成側（Actions）で済んでおり、ここでは ohlcv の再計算を行わない
    #   （時価総額の算出に使う終値も JSON 内の close を用いるため、ohlcv ファイルの取得も不要）。
    # ----------------------------
    elif mode == "bottom_entry":
        if not target_date:
            return {"error": "target_date is required"}
        if not re.fullmatch(r"\d{8}", target_date):
            return {"error": "invalid target_date", "detail": "target_date は YYYYMMDD 形式で指定してください。"}

        stage_filter, stage_error = parse_bottom_stage_filter(stage)
        if stage_error:
            return {"error": "invalid stage", "detail": stage_error}

        try:
            exclude_set = parse_exclude_markets(exclude_markets)

            raw_url = f"{RAW_BOTTOM_ENTRY_PREFIX}{target_date[:6]}/bottom_entry_{target_date}.json"
            resp = requests.get(raw_url, headers=github_headers(), timeout=30)
            if resp.status_code != 200:
                return {"error": "bottom_entry file not found", "status": resp.status_code}

            loaded = json.loads(resp.text)
            archive_params = loaded.get("meta", {}).get("params", {})
            if archive_outdated(archive_params):
                return {"error": "bottom_entry archive is outdated",
                        "detail": "画面条件の絞り込みに必要な指標値が無い版のアーカイブです。bottom_entry.yml を range モードで再実行してください。"}

            # 画面のスクリーニング条件（アーカイブの指標値での絞り込み。下限はアーカイブの meta.params）
            filters, filter_error = parse_bottom_filters(
                {"min_drop": min_drop, "min_climax_ratio": min_climax_ratio, "min_climax_drop": min_climax_drop,
                 "max_retest_vol": max_retest_vol, "bottom": bottom},
                archive_params,
            )
            if filter_error:
                return {"error": "invalid filter", "detail": filter_error}

            raw_dict = loaded.get("data", {})
            ticker_by_code = {str(r["コード"]): r for r in ticker_list}

            items = []
            for code, sig in raw_dict.items():
                code_str = str(code)

                ticker_row = ticker_by_code.get(code_str)
                if ticker_row is None:
                    continue

                # 除外市場フィルタ（他モードと同一ロジック）
                market = str(ticker_row.get("市場・商品区分", ""))
                if exclude_set and market in exclude_set:
                    continue

                # 表示対象：entry の場合はエントリー日の銘柄のみ（all は監視を含む）
                if stage_filter == "entry" and sig.get("stage") != "entry":
                    continue

                # 画面のスクリーニング条件（下落率・出来高倍率・直前の急落・再テスト時の出来高・対象の底）
                if not match_bottom_filters(sig, filters):
                    continue

                items.append(build_bottom_item(
                    code_str,
                    ticker_row["銘柄名"],
                    get_market_segment(ticker_row),
                    calc_market_cap(code_str, sig.get("close")),
                    sig,
                ))

            return {
                "status": "ok",
                "target_date": target_date,
                "data": sort_bottom_items(items),
            }

        except Exception as e:
            return {"error": "bottom_entry screening failed", "detail": str(e)}

    # ----------------------------
    # モード J：売り抜け検出（distribution）
    #   scripts/distribution.js が生成した distribution_YYYYMMDD.json（日次アーカイブ）を読み、
    #   高値圏で出来高を伴う大陰線が出現した銘柄（大口の売り抜けの可能性）を返す。
    #   検出は生成側（Actions）で済んでおり、ここでは ohlcv の再計算を行わない
    #   （時価総額の算出に使う終値も JSON 内の close を用いるため、ohlcv ファイルの取得も不要）。
    # ----------------------------
    elif mode == "distribution":
        if not target_date:
            return {"error": "target_date is required"}
        if not re.fullmatch(r"\d{8}", target_date):
            return {"error": "invalid target_date", "detail": "target_date は YYYYMMDD 形式で指定してください。"}

        try:
            exclude_set = parse_exclude_markets(exclude_markets)

            raw_url = f"{RAW_DISTRIBUTION_PREFIX}{target_date[:6]}/distribution_{target_date}.json"
            resp = requests.get(raw_url, headers=github_headers(), timeout=30)
            if resp.status_code != 200:
                return {"error": "distribution file not found", "status": resp.status_code}

            loaded = json.loads(resp.text)
            archive_params = loaded.get("meta", {}).get("params", {})
            if distribution_archive_outdated(archive_params):
                return {"error": "distribution archive is outdated",
                        "detail": "画面条件の絞り込みに必要な指標値が無い版のアーカイブです。distribution.yml を range モードで再実行してください。"}

            # 画面のスクリーニング条件（アーカイブの指標値での絞り込み。範囲の片側はアーカイブの meta.params）
            filters, filter_error = parse_distribution_filters(
                {"min_vol_ratio": min_vol_ratio, "min_body_drop": min_body_drop,
                 "max_high_gap": max_high_gap, "min_rise": min_rise, "min_market_cap": min_market_cap},
                archive_params,
            )
            if filter_error:
                return {"error": "invalid filter", "detail": filter_error}

            raw_dict = loaded.get("data", {})
            ticker_by_code = {str(r["コード"]): r for r in ticker_list}

            items = []
            for code, sig in raw_dict.items():
                code_str = str(code)

                ticker_row = ticker_by_code.get(code_str)
                if ticker_row is None:
                    continue

                # 除外市場フィルタ（他モードと同一ロジック）
                market = str(ticker_row.get("市場・商品区分", ""))
                if exclude_set and market in exclude_set:
                    continue

                if not match_distribution_filters(sig, filters):
                    continue

                # 時価総額の下限（アーカイブには含めず、他モードと同じ calc_market_cap で都度算出する。
                # 算出できない銘柄は、下限指定時は対象外）
                market_cap = calc_market_cap(code_str, sig.get("close"))
                if filters["min_market_cap"] > 0 and (market_cap is None or market_cap < filters["min_market_cap"]):
                    continue

                items.append(build_distribution_item(
                    code_str,
                    ticker_row["銘柄名"],
                    get_market_segment(ticker_row),
                    market_cap,
                    sig,
                ))

            items, truncated = limit_distribution_items(sort_distribution_items(items))
            return {
                "status": "ok",
                "target_date": target_date,
                "truncated": truncated,  # 件数上限（DISTRIBUTION_MAX_RESULTS）で打ち切った場合 true
                "data": items,
            }

        except Exception as e:
            return {"error": "distribution screening failed", "detail": str(e)}

    else:
        return {"error": "invalid mode"}

# ============================
# /margin_info（チャートモーダルの信用取引パネル用。2026-09 追加）
# ============================
MARGIN_INFO_CODE_PATTERN = re.compile(r"^[0-9A-Z]{4}$")  # margin.js の [0-9A-Z]{4}0 と同じ4桁


def _resolve_margin_base_date(issue: dict, meta: dict) -> str | None:
    """
    銘柄ごとの信用残の基準日を返す。情報源が「日々公表」の銘柄は
    meta.jpx_daily_base_date、「通常公表」の銘柄は meta.jpx_weekly_base_date を
    参照する（backend.margin.archive.meta.purpose を参照）。
    抽出失敗時（meta にキーが無い・値が null）は None を返す。
    """
    key = "jpx_daily_base_date" if issue.get("情報源") == "日々公表" else "jpx_weekly_base_date"
    return meta.get(key)


@app.get("/margin_info")
def margin_info(code: str):
    """
    銘柄1件ぶんの信用取引状況（信用残・前週比・信用倍率・制度信用の建て可否・規制）を返す。
    信用取引データは検索条件の日付ではなく、常に最新の margin アーカイブ
    （get_latest_margin）を参照する（margin_bb モードと同じ方針。dataFlow.marginBbScreening を参照）。
    銘柄名・時価総額は返さない（呼び出し元のチャートモーダルが既に保持しているため。
    screening.js の openChartModal(ticker, name, index) を参照）。
    """
    normalized = unicodedata.normalize("NFKC", code or "").strip().upper()
    if not MARGIN_INFO_CODE_PATTERN.fullmatch(normalized):
        return {"error": "invalid code", "detail": "証券コードは英数字4桁で指定してください。"}

    margin_date, margin_issues = get_latest_margin()
    if not margin_date:
        return {"error": "margin data not found"}

    issue = margin_issues.get(normalized)
    if issue is None:
        # 貸借区分 '0'・取得不可の銘柄は margin.js が出力対象から除外するため、
        # 「対象外」は異常ではなく正常な状態として found=False で返す。
        return {"status": "ok", "code": normalized, "margin_date": margin_date, "found": False}

    meta = get_latest_margin_meta()
    margin_status = issue.get("制度信用") or {}
    return {
        "status": "ok",
        "code": normalized,
        "margin_date": margin_date,   # 参照した最新 margin アーカイブの日付（銘柄個別の基準日は data.基準日 を参照）
        "found": True,
        "data": {
            "信用買残": issue.get("JPX信用買残"),
            "信用買残前週比": issue.get("JPX信用買残前週比"),
            "信用売残": issue.get("JPX信用売残"),
            "信用売残前週比": issue.get("JPX信用売残前週比"),
            "信用倍率": issue.get("JPX信用倍率"),   # 売残0の場合は null（margin_bb と同じ表現。∞は表現不可）
            "制度信用買い建て": margin_status.get("買い建て"),
            "制度信用売り建て": margin_status.get("売り建て"),
            "規制": issue.get("規制") or [],
            "情報源": issue.get("情報源"),
            "基準日": _resolve_margin_base_date(issue, meta),
        },
    }


# /chart：yfinance の日足の最新側を ohlcv アーカイブの値で上書き・補完する最大日数
# （アーカイブの新しい日付から数えた日数。2026-10 追加）
CHART_ARCHIVE_OVERLAY_MAX_DAYS = 5

def overlay_archive_on_daily(df: pd.DataFrame, ticker: str) -> tuple[pd.DataFrame, list[str]]:
    """
    /chart 用：yfinance から取得した日足 df の最新側を、ohlcv アーカイブ（ohlcv_YYYYMMDD.json）の
    値で上書き・補完する（2026-10 追加）。
    スクリーニングは ohlcv アーカイブの当日分を使う一方、チャートは yfinance の日足を使っており、
    yfinance 側のデータ反映にラグがあると、スクリーニング結果とチャートの最新足が乖離することがあった。
    その乖離を防ぐため、アーカイブの新しい日付から最大 CHART_ARCHIVE_OVERLAY_MAX_DAYS 日分のうち、
      ・アーカイブの最新日付（スクリーニングが使う日付）：yfinance の値の有無にかかわらず上書き／追加
      ・yfinance の最終日付以降の日付：yfinance に無い日を補完（最終日付自身は上書き）
    を行う。過去側の日付には触れない。
    アーカイブの当日分は get_ohlcv_for_date() の TTL（OHLCV_TODAY_CACHE_TTL_SEC）でキャッシュされる。
    取得失敗・銘柄なし・値に null を含む場合は、その日付は yfinance の値のまま（何もしない）。
    予期しない例外が起きても /chart を失敗させず、元の df をそのまま返す。
    戻り値: (補正後の df, アーカイブの値で上書き・補完した日付（YYYY-MM-DD）のリスト)
    """
    try:
        dates = get_ohlcv_dates()  # 降順（新しい日付が先頭）
        if not dates or df.empty:
            return df, []

        yf_last = df.index.max().strftime("%Y%m%d")
        latest = dates[0]
        targets = [d for d in dates[:CHART_ARCHIVE_OVERLAY_MAX_DAYS] if d >= yf_last or d == latest]

        out = df.copy()
        overlaid = []
        for d in sorted(targets):
            data = get_ohlcv_for_date(d)
            if not data:
                # 取得失敗が空 dict のまま無期限キャッシュされないよう破棄する（get_ohlcv_window() と同じ考え方）
                _ohlcv_content_cache.pop(d, None)
                continue

            entry = data.get(str(ticker))
            if not entry:
                continue

            values = [entry.get(k) for k in ("o", "h", "l", "c", "v")]
            if any(v is None for v in values):
                continue

            ts = pd.Timestamp(d)
            if out.index.tz is not None:
                ts = ts.tz_localize(out.index.tz)
            out.loc[ts, ["Open", "High", "Low", "Close", "Volume"]] = [float(v) for v in values]
            overlaid.append(ts.strftime("%Y-%m-%d"))

        if overlaid:
            out = out.sort_index()
        return out, overlaid
    except Exception as e:
        print(f"Failed to overlay ohlcv archive on chart ({ticker}):", e)
        return df, []

# ============================
# /chart（週足・月足は日足から生成）
# ============================
@app.get("/chart")
def chart(ticker: str, timeframe: str = "1d", end_date: str = None):
    # end_date（YYYY-MM-DD。2026-10 追加。値動きクイズ用）：指定した日付「以前」のバーだけを返す。
    # 省略時は従来と完全に同一の挙動（最新までのデータ）。
    end_ts = None
    if end_date is not None:
        try:
            end_ts = pd.Timestamp(datetime.strptime(end_date, "%Y-%m-%d"))
        except ValueError:
            return {"error": "invalid end_date", "detail": "end_date は YYYY-MM-DD 形式で指定してください。"}

    try:
        symbol = f"{ticker}.T"

        # 日足を長期間取得
        df = yf.download(symbol, period="6000d", interval="1d", progress=False)
        if df.empty:
            return {"error": "no data"}

        if isinstance(df.columns, pd.MultiIndex):
            try:
                df = df.xs(symbol, level=1, axis=1)
            except Exception:
                pass

        df.index = pd.to_datetime(df.index, errors="coerce")
        df = df.dropna(subset=["Open", "High", "Low", "Close"])

        # 最新側を ohlcv アーカイブの値で上書き・補完する（2026-10 追加）。
        # 週足・月足は下で日足から生成するため、その前に適用して最新の週・月にも反映させる。
        df, overlay_dates = overlay_archive_on_daily(df, ticker)

        # end_date 指定時は、アーカイブ補正の後・週足/月足の生成の前に切り詰める
        # （2026-10 追加）。補正の前に切り詰めると、補正処理が end_date より後の
        # アーカイブ日付を追加してしまうため、順序はこの位置で固定すること。
        # 週足・月足は切り詰め後の日足から生成するため、最終の週・月も end_date までの
        # 部分足になり、end_date より後の値動きが混ざらない。
        if end_ts is not None:
            if df.index.tz is not None:
                end_ts = end_ts.tz_localize(df.index.tz)
            df = df[df.index <= end_ts]
            if df.empty:
                return {"error": "no data"}

        # 日足の最終バーがアーカイブ由来か（レスポンスの latest_source。1wk/1mo でも日足の最終バーを指す）
        latest_source = (
            "ohlcv_archive"
            if (not df.empty and df.index.max().strftime("%Y-%m-%d") in overlay_dates)
            else "yfinance"
        )

        # ---- 週足（W-FRI）----
        df_week = df.resample("W-FRI").agg({
            "Open": "first",
            "High": "max",
            "Low": "min",
            "Close": "last",
            "Volume": "sum"
        }).dropna(subset=["Open", "Close"])

        # ---- 月足（ME：Month-End）----
        df_month = df.resample("ME").agg({
            "Open": "first",
            "High": "max",
            "Low": "min",
            "Close": "last",
            "Volume": "sum"
        }).dropna(subset=["Open", "Close"])

        # ---- timeframe に応じて返す ----
        if timeframe == "1d":
            df_out = df.tail(200)
        elif timeframe == "1wk":
            df_out = df_week.tail(200)
        elif timeframe == "1mo":
            df_out = df_month.tail(200)
        else:
            return {"error": "invalid timeframe"}

        df_out.index = df_out.index.strftime("%Y-%m-%d")

        return {
            "status": "ok",
            "Open": df_out["Open"].to_dict(),
            "High": df_out["High"].to_dict(),
            "Low": df_out["Low"].to_dict(),
            "Close": df_out["Close"].to_dict(),
            "Volume": df_out["Volume"].to_dict(),
            # 2026-10 追加（既存キーは変更なし）：日足の最終バーの取得元と、アーカイブで上書き・補完した日付
            "latest_source": latest_source,
            "overlay_dates": overlay_dates,
        }

    except Exception as e:
        return {"error": "chart failed", "detail": str(e)}

# ============================
# 値動きクイズ（2026-10 追加）
#   GET /quiz/dates    出題日として選べる日付の一覧（降順）と判定日数
#   GET /quiz/question 条件に合う銘柄をランダムに1問出題（答えは返さない）
#   GET /quiz/answer   回答の正誤判定（出題日の終値と、アーカイブ上で judge_days 日後の終値を比較）
# 出題・判定はいずれも ohlcv アーカイブ（ohlcv_YYYYMMDD.json）と market_cap.json、
# 銘柄一覧（ticker_list）のみを使う（スクリーニングと同じデータソース）。
# チャート表示は既存の /chart（end_date 指定）を使う。
# ============================

# 値動きクイズ専用の ohlcv 取得キャッシュ（最大 QUIZ_OHLCV_CACHE_MAX 日分の LRU）。
# 既存の _ohlcv_content_cache は日付ごとに無期限で蓄積する設計のため、日付をランダムに
# 引くクイズで使うと Render（無料枠・低メモリ）でメモリが際限なく増える恐れがある。
# クイズが引く日付は出題可能日（最新から judge_days 日より前）に限られ、内容は不変のため
# TTL は不要。取得失敗（空 dict）はキャッシュしない。
QUIZ_OHLCV_CACHE_MAX = 6
_quiz_ohlcv_cache: "OrderedDict[str, dict]" = OrderedDict()
_quiz_ohlcv_cache_lock = threading.Lock()

def get_ohlcv_for_quiz(date: str) -> dict:
    """値動きクイズ用に1日分の ohlcv を取得する（LRU キャッシュ。失敗時は空 dict）。"""
    with _quiz_ohlcv_cache_lock:
        if date in _quiz_ohlcv_cache:
            _quiz_ohlcv_cache.move_to_end(date)
            return _quiz_ohlcv_cache[date]

    data = fetch_ohlcv_file(date)  # 通信はロックの外で行う
    if data:
        with _quiz_ohlcv_cache_lock:
            _quiz_ohlcv_cache[date] = data
            _quiz_ohlcv_cache.move_to_end(date)
            while len(_quiz_ohlcv_cache) > QUIZ_OHLCV_CACHE_MAX:
                _quiz_ohlcv_cache.popitem(last=False)
    return data

def quiz_judge_date_key(dates: list[str], target_date: str) -> str | None:
    """
    アーカイブ日付一覧（降順）上で、target_date より QUIZ_JUDGE_DAYS 日後の日付を返す。
    target_date が一覧に無い、または後ろに十分な日付が無い（＝判定できない）場合は None。
    """
    if target_date not in dates:
        return None
    judge_index = dates.index(target_date) - QUIZ_JUDGE_DAYS
    return dates[judge_index] if judge_index >= 0 else None

QUIZ_DATE_KEY_PATTERN = re.compile(r"^\d{8}$")
QUIZ_CODE_PATTERN = re.compile(r"^[0-9A-Z]{4}$")

@app.get("/quiz/dates")
def quiz_dates():
    """出題日として選べる日付（YYYYMMDD・降順）。最新の judge_days 日分は判定できないため除く。"""
    try:
        dates = get_ohlcv_dates()
        eligible = dates[QUIZ_JUDGE_DAYS:]
        if not eligible:
            return {"error": "no ohlcv date data"}
        return {"status": "ok", "dates": eligible, "judge_days": QUIZ_JUDGE_DAYS}
    except Exception as e:
        return {"error": "failed to load quiz dates", "detail": str(e)}

@app.get("/quiz/question")
def quiz_question(
    target_date: str = None,        # 出題日（YYYYMMDD）。省略時は出題可能日からランダム
    min_volume: float = None,       # 出来高（株）の下限。省略時は絞り込まない
    min_trade_value: float = None,  # 売買金額（円。終値×出来高）の下限。省略時は絞り込まない
    market_cap_band: str = None,    # 時価総額帯（app.quiz.MARKET_CAP_BANDS のキー）。省略時は絞り込まない
    symbol: str = None,             # 証券コード（カンマ区切り可）または銘柄名。省略時は絞り込まない
):
    filters, message = build_filters(min_volume, min_trade_value, market_cap_band, symbol)
    if message:
        return {"error": "invalid parameter", "detail": message}

    try:
        dates = get_ohlcv_dates()  # 降順（新しい日付が先頭）
        eligible = dates[QUIZ_JUDGE_DAYS:]
        if not eligible:
            return {"error": "no ohlcv date data"}

        if target_date:
            if not QUIZ_DATE_KEY_PATTERN.fullmatch(target_date) or target_date not in eligible:
                return {"error": "invalid target_date", "detail": "指定した日付は出題できません。"}
            attempts = [target_date]
        else:
            attempts = random.sample(eligible, min(QUIZ_MAX_ATTEMPTS, len(eligible)))

        loaded_any = False
        for date_key in attempts:
            day_data = get_ohlcv_for_quiz(date_key)
            if not day_data:
                continue
            loaded_any = True

            candidates = pick_candidates(ticker_list, day_data, market_cap_json, filters)
            if not candidates:
                continue  # 判定日ファイルの取得（外部通信）は候補があるときだけ行う

            judge_key = quiz_judge_date_key(dates, date_key)
            judge_data = get_ohlcv_for_quiz(judge_key) if judge_key else {}
            candidates = filter_answerable(candidates, judge_data)
            if not candidates:
                continue

            picked = random.choice(candidates)
            return {
                "status": "ok",
                "question": {
                    "code": picked["code"],
                    "name": picked["name"],
                    "target_date": format_date_key(date_key),
                    "judge_days": QUIZ_JUDGE_DAYS,
                    "candidate_count": len(candidates),
                },
            }

        if not loaded_any:
            return {"error": "failed to load ohlcv"}
        # 条件に合う銘柄が無かった（エラーではない）。フロントは条件を緩めるよう案内する。
        return {"status": "ok", "question": None}

    except Exception as e:
        return {"error": "quiz question failed", "detail": str(e)}

@app.get("/quiz/answer")
def quiz_answer(code: str, target_date: str, guess: str):
    code = (code or "").strip().upper()
    if not QUIZ_CODE_PATTERN.fullmatch(code):
        return {"error": "invalid code"}
    if not QUIZ_DATE_KEY_PATTERN.fullmatch(target_date or ""):
        return {"error": "invalid target_date"}
    if guess not in ("up", "down"):
        return {"error": "invalid guess", "detail": "guess は up または down を指定してください。"}

    try:
        dates = get_ohlcv_dates()
        judge_key = quiz_judge_date_key(dates, target_date)
        if not judge_key:
            return {"error": "invalid target_date", "detail": "指定した日付は判定できません。"}

        day_data = get_ohlcv_for_quiz(target_date)
        judge_data = get_ohlcv_for_quiz(judge_key)
        if not day_data or not judge_data:
            return {"error": "failed to load ohlcv"}

        base_close = (day_data.get(code) or {}).get("c")
        judge_close = (judge_data.get(code) or {}).get("c")
        if not base_close or not judge_close or base_close <= 0 or judge_close <= 0:
            return {"error": "price not found", "detail": "判定に必要な終値が見つかりませんでした。"}

        direction = judge_direction(base_close, judge_close)
        return {
            "status": "ok",
            "code": code,
            "target_date": format_date_key(target_date),
            "judge_date": format_date_key(judge_key),   # フロントはこの日付までチャートを延ばして答えを見せる
            "judge_days": QUIZ_JUDGE_DAYS,
            "base_close": base_close,
            "judge_close": judge_close,
            "change_pct": calc_change_pct(base_close, judge_close),
            "direction": direction,                      # up / down / flat
            "guess": guess,
            "correct": evaluate_guess(direction, guess),  # true / false / null（同値＝引き分け）
        }
    except Exception as e:
        return {"error": "quiz answer failed", "detail": str(e)}

# ============================
# /notes/bookmark（相場ノート：しおりの追加／解除）
# ============================
@app.post("/notes/bookmark")
def set_note_bookmark(
    payload: BookmarkRequest,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """
    しおりの追加／解除。
    - bookmarked=true : entry_id を bookmarks に追加（重複しても1件のみ保持）
    - bookmarked=false: entry_id を bookmarks から削除
    """
    _require_review_secret(x_review_secret)
    if not NOTES_ID_PATTERN.match(payload.entry_id):
        return {"error": "invalid entry_id", "detail": "entry_id が不正です。"}
    try:
        content, sha = _get_notes_user_for_write()
        bookmarks = set(content.get("bookmarks", []))
        if payload.bookmarked:
            bookmarks.add(payload.entry_id)
        else:
            bookmarks.discard(payload.entry_id)
        content["bookmarks"] = sorted(bookmarks)

        _put_notes_user_file(
            content,
            sha,
            message=f"chore(notes): update bookmark {payload.entry_id}={payload.bookmarked}",
        )
        return {"status": "ok", "bookmarks": content["bookmarks"]}
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to update bookmark", "detail": str(e)}

# ============================
# /notes/memo（相場ノート：ノートごとのメモ保存）
# ============================
@app.post("/notes/memo")
def set_note_memo(
    payload: MemoRequest,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """
    ノートごとのメモを全文置き換えで保存する。
    空文字（前後空白のみ含む）で送信された場合は該当ノートのメモを削除する。
    """
    _require_review_secret(x_review_secret)
    if not NOTES_ID_PATTERN.match(payload.entry_id):
        return {"error": "invalid entry_id", "detail": "entry_id が不正です。"}
    if len(payload.memo) > NOTES_MAX_MEMO_LENGTH:
        return {"error": "memo too long", "detail": f"メモは {NOTES_MAX_MEMO_LENGTH} 文字以内にしてください。"}
    try:
        content, sha = _get_notes_user_for_write()
        memos = content.get("memos", {})
        if payload.memo.strip() == "":
            memos.pop(payload.entry_id, None)
        else:
            memos[payload.entry_id] = payload.memo
        content["memos"] = memos

        _put_notes_user_file(
            content,
            sha,
            message=f"chore(notes): update memo for {payload.entry_id}",
        )
        return {"status": "ok", "memos": content["memos"]}
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to update memo", "detail": str(e)}

# ============================
# /notes/entry（相場ノート：ノートの追加・更新・削除）
# ============================
@app.post("/notes/entry")
def upsert_note_entry(
    payload: NoteEntryRequest,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """
    ノートの追加・更新（upsert）。
    - payload.id が既存のノートと一致する場合：そのノートを全項目で上書き（並び順は維持）
    - 一致しない場合：新しいノートとして末尾に追加
    ノートの id は一度使ったら変更しないこと（しおり・メモが id で紐付いているため、
    id を変更すると既存のしおり・メモが孤立する）。
    応答は保存したノート1件と更新日（data/notes.json は大きいため全件は返さない）。
    """
    _require_review_secret(x_review_secret)
    try:
        entry = _validate_note_entry(payload)
    except ValueError as e:
        return {"error": "invalid note", "detail": str(e)}
    try:
        content, sha = _get_notes_for_write()
        entries = content.get("entries", [])

        index = next((i for i, e in enumerate(entries) if e.get("id") == entry["id"]), None)
        if index is not None:
            entries[index] = entry
        else:
            entries.append(entry)
        content["entries"] = entries
        content.setdefault("version", 1)
        content["updatedAt"] = _today_jst()

        _put_notes_file(
            content,
            sha,
            message=f"chore(notes): upsert entry {entry['id']}",
        )
        return {"status": "ok", "entry": entry, "updatedAt": content["updatedAt"]}
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to upsert note", "detail": str(e)}


@app.delete("/notes/entry")
def delete_note_entry(
    entry_id: str,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """
    ノートの削除。
    NOTE: 削除に成功すると、notes_user.json 側に残っている当該 entry_id の
    しおり・メモも自動的にあわせて削除する（_cleanup_orphaned_notes_user_data）。
    このクリーンアップが失敗した場合でもノートそのものの削除は成功として扱い、
    レスポンスの "cleanup" にエラー内容を含める（手動で /notes/bookmark・
    /notes/memo を使って個別に整理することも可能）。
    """
    _require_review_secret(x_review_secret)
    try:
        content, sha = _get_notes_for_write()
        entries = content.get("entries", [])
        remaining = [e for e in entries if e.get("id") != entry_id]
        if len(remaining) == len(entries):
            return {"error": "note not found", "detail": entry_id}
        content["entries"] = remaining
        content["updatedAt"] = _today_jst()

        _put_notes_file(
            content,
            sha,
            message=f"chore(notes): delete entry {entry_id}",
        )

        cleanup_result = _cleanup_orphaned_notes_user_data(entry_id)

        return {
            "status": "ok",
            "updatedAt": content["updatedAt"],
            "cleanup": cleanup_result,
        }
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to delete note", "detail": str(e)}

# ============================
# /notes/order（相場ノート：並び順の保存）
# ============================
@app.post("/notes/order")
def reorder_note_entries(
    payload: NoteOrderRequest,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """
    ノートの並び順を保存する（2026-12 追加）。
    - payload.ids は、新しい順に並べた「全ノートの id」。大分類・中分類は「配列内で初めて登場した順」で
      決まるため、フロントエンドは大分類・中分類・ノートの並び替え結果を1本の id 配列にして送る。
    - 現在の notes.json のノート一覧と過不足・重複がある場合（別の端末で追加・削除された等）は、
      何も書き込まずエラーを返す（並び替えで他の変更を巻き戻したり、ノートを消したりしないため）。
    - ノートの内容そのものは変更しない（配列の並べ替えのみ）。
    """
    _require_review_secret(x_review_secret)
    try:
        content, sha = _get_notes_for_write()
        entries = content.get("entries", [])
        by_id = {e.get("id"): e for e in entries}

        if (
            len(payload.ids) != len(entries)
            or len(set(payload.ids)) != len(payload.ids)
            or set(payload.ids) != set(by_id)
        ):
            return {
                "error": "order mismatch",
                "detail": "ノートの一覧が変わっています。ページを再読み込みしてから、もう一度並び替えてください。",
            }

        content["entries"] = [by_id[entry_id] for entry_id in payload.ids]
        content["updatedAt"] = _today_jst()

        _put_notes_file(
            content,
            sha,
            message="chore(notes): reorder entries",
        )
        return {"status": "ok", "updatedAt": content["updatedAt"]}
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to reorder notes", "detail": str(e)}

# ============================
# /notes/image（相場ノート：画像の保存）
# ============================
@app.post("/notes/image")
def upload_note_image(
    payload: NoteImageRequest,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """
    画像を assets/notes/ へコミットし、本文の image ブロックの src に使うパスを返す。
    - ファイル名はサーバーで決める（日時＋乱数。クライアント指定の名前・パスは使わない。
      パストラバーサルや既存ファイルの上書きを避けるため）。
    - 形式・サイズ・先頭バイトを検証する。
    - 画像はコミット後、GitHub Pages に反映されるまで表示できない（反映待ちがある）。
    """
    _require_review_secret(x_review_secret)
    try:
        _, extension = _decode_note_image(payload)
    except ValueError as e:
        return {"error": "invalid image", "detail": str(e)}
    try:
        file_name = f"{(datetime.utcnow() + timedelta(hours=9)).strftime('%Y%m%d-%H%M%S')}-{random.randrange(16 ** 4):04x}.{extension}"
        contents_api = (
            f"https://api.github.com/repos/{REVIEW_NOTES_REPO_OWNER}/{REVIEW_NOTES_REPO_NAME}"
            f"/contents/{NOTES_IMAGE_DIR}/{file_name}"
        )
        # 新規ファイルのため sha は付けない（同名が既にあれば GitHub が 422 を返し、上書きされない）
        resp = requests.put(
            contents_api,
            headers=review_github_headers(),
            json={
                "message": f"chore(notes): add image {file_name}",
                "content": payload.data_base64,
                "branch": REVIEW_NOTES_REPO_BRANCH,
            },
        )
        resp.raise_for_status()
        return {"status": "ok", "path": f"../{NOTES_IMAGE_DIR}/{file_name}"}
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to upload image", "detail": str(e)}

# ============================
# /favorites（お気に入りモード：条件の保存・解除）
# ============================
@app.post("/favorites")
def upsert_favorite(
    payload: FavoriteUpsertRequest,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """
    モード1つぶんのお気に入り条件を保存（上書き）する。
    同じ mode への再登録は既存の条件を置き換える（1モード1条件）。
    target_date は保存しない（実行のたびに最新日付を使うため。screening.js を参照）。
    読み取りは data/favorites.json を GitHub Raw から直接取得する
    （review_notes.json 等と同じ方針。/favorites に GET は設けていない）。
    """
    _require_review_secret(x_review_secret)
    if payload.mode not in ALLOWED_FAVORITE_MODES:
        return {
            "error": "invalid mode",
            "detail": f"mode は {', '.join(sorted(ALLOWED_FAVORITE_MODES))} のいずれかを指定してください。",
        }
    try:
        content, sha = _get_favorites_for_write()
        content[payload.mode] = payload.params
        _put_favorites_file(
            content,
            sha,
            message=f"chore(favorites): update {payload.mode}",
        )
        return {"status": "ok", "favorites": content}
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to update favorite", "detail": str(e)}


@app.delete("/favorites")
def delete_favorite(
    mode: str,
    x_review_secret: str | None = Header(default=None, alias="X-Review-Secret"),
):
    """指定モードのお気に入り条件を削除する。"""
    _require_review_secret(x_review_secret)
    if mode not in ALLOWED_FAVORITE_MODES:
        return {
            "error": "invalid mode",
            "detail": f"mode は {', '.join(sorted(ALLOWED_FAVORITE_MODES))} のいずれかを指定してください。",
        }
    try:
        content, sha = _get_favorites_for_write()
        if mode not in content:
            return {"error": "favorite not found", "detail": mode}
        content.pop(mode)
        _put_favorites_file(
            content,
            sha,
            message=f"chore(favorites): remove {mode}",
        )
        return {"status": "ok", "favorites": content}
    except HTTPException:
        raise
    except requests.HTTPError as e:
        return {"error": "github write failed", "detail": str(e)}
    except Exception as e:
        return {"error": "failed to delete favorite", "detail": str(e)}
