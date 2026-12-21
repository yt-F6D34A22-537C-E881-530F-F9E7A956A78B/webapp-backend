"""market_breadth アーカイブからチャート用の時系列（足）を組み立てる純粋関数と定数。

外部通信・グローバル状態を持たない。GitHub Raw の取得・キャッシュ・日付一覧の取得は
main.py 側に置く（app/quiz.py・app/distribution.py と同じ位置付け）。
アーカイブ（data/market_breadth/YYYYMM/market_breadth_YYYYMMDD.json）の生成は
scripts/market_breadth.js が行い、本モジュールは読み取り側のみを担当する。
"""
from __future__ import annotations

from datetime import date, timedelta

TIMEFRAMES = ("1d", "1wk", "1mo")          # /chart の timeframe と同じ値
MARKET_LABELS = ("プライム", "スタンダード", "グロース")
DEFAULT_LIMIT = 120
MAX_LIMIT = 260
CONTRIB_TOP_SUM_N = 5                       # 「上位5社で◯%ポイント押し下げ」の件数
ARCHIVE_COLUMNS = ("up", "down", "flat", "unknown", "wret")  # scripts/lib/market_breadth_calc.js の COLUMNS と一致させること


def _to_date(date_key: str) -> date:
    return date(int(date_key[:4]), int(date_key[4:6]), int(date_key[6:8]))


def bar_label(date_key: str, timeframe: str) -> str:
    """足のラベル（YYYY-MM-DD）。/chart と同じ集計規則：週足は週末（金曜 W-FRI）、月足は月末（ME）。"""
    d = _to_date(date_key)
    if timeframe == "1wk":
        d = d + timedelta(days=4 - d.weekday())
    elif timeframe == "1mo":
        first_next = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        d = first_next - timedelta(days=1)
    return d.isoformat()


def pick_bar_dates(dates_desc: list[str], timeframe: str, limit: int) -> list[str]:
    """アーカイブ日付（降順）から、足ごとの代表日（その週・月で最新の日付）を新しい limit 本ぶん昇順で返す。
    週足・月足の代表日は「その週・月の最終アーカイブ日」で、進行中の週・月は最新日が代表になる。"""
    latest_by_label: dict[str, str] = {}
    for d in dates_desc:
        label = bar_label(d, timeframe)
        if label not in latest_by_label or d > latest_by_label[label]:
            latest_by_label[label] = d
    picked = sorted(latest_by_label.values())
    return picked[-limit:]


def _top_sum(rows) -> float | None:
    """寄与度の上位 CONTRIB_TOP_SUM_N 件の合計（小数3桁）。行は [コード, 銘柄名, 寄与度] で、寄与度の大きい順に並んでいる前提。"""
    if not rows:
        return None
    return round(sum(r[2] for r in rows[:CONTRIB_TOP_SUM_N]), 3)


def build_bar(archive: dict, timeframe: str, market: str, sector: str | None) -> dict | None:
    """1つのアーカイブから1本ぶんの足を作る。該当する市場・業種・足が無ければ None。
    寄与度は市場単位のため、sector を指定しても同じ市場の値を返す。"""
    period = (archive.get("periods") or {}).get(timeframe)
    if not period:
        return None
    if sector:
        row = ((period.get("sectors") or {}).get(market) or {}).get(sector)
    else:
        row = (period.get("markets") or {}).get(market)
    if not row:
        return None

    contrib = (period.get("contributors") or {}).get(market) or {}
    return {
        "time": bar_label(archive["date"], timeframe),
        "date": archive["date"],
        "base_date": period.get("base_date"),
        **dict(zip(ARCHIVE_COLUMNS, row)),
        "contrib_top_up_sum": _top_sum(contrib.get("top_up")),
        "contrib_top_down_sum": _top_sum(contrib.get("top_down")),
    }
