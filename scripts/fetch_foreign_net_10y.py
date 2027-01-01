"""抓取台股近 10 年外資每日買賣超（億元）並輸出為靜態 JSON。

資料來源：FinMind API v4 (dataset=TaiwanStockTotalInstitutionalInvestors)
- 若環境變數 FINMIND_TOKEN 存在，自動以 Bearer Token 帶入 Authorization header。
- 若目標檔案不存在，從 10 年前到今日拆成每 2 年一段（共 5 段）依序抓取，段與段間隔 0.5 秒。
- 若目標檔案已存在，僅抓取「最後一筆日期前推 7 天 ～ 今日」，依 date 覆蓋合併。
- 嚴禁假資料：任何 API / 網路 / 資料格式錯誤皆直接拋出例外並印出原因。
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
DATASET = "TaiwanStockTotalInstitutionalInvestors"
DEFAULT_OUTPUT_PATH = Path("data/foreign_net_10y.json")
TW_TZ = timezone(timedelta(hours=8))

TOTAL_YEARS = 10
CHUNK_YEARS = 2
CHUNK_SLEEP_SECONDS = 0.5
INCREMENTAL_LOOKBACK_DAYS = 7
REQUEST_TIMEOUT_SECONDS = 60

FOREIGN_INVESTOR_NAMES = frozenset({"Foreign_Investor", "Foreign_Dealer_Self"})


def subtract_years(d: date, years: int) -> date:
    """安全扣除指定年數，處理閏年 2/29。"""
    try:
        return d.replace(year=d.year - years)
    except ValueError:
        return d.replace(year=d.year - years, day=28)


def build_backfill_ranges(
    today: date,
    total_years: int = TOTAL_YEARS,
    chunk_years: int = CHUNK_YEARS,
) -> list[tuple[date, date]]:
    """將 [today - total_years, today] 拆成連續不重疊的區間（每段 chunk_years 年）。"""
    ranges: list[tuple[date, date]] = []
    for offset in range(0, total_years, chunk_years):
        chunk_start = subtract_years(today, total_years - offset)
        remaining = total_years - offset - chunk_years
        if remaining <= 0:
            chunk_end = today
        else:
            chunk_end = subtract_years(today, remaining) - timedelta(days=1)
        if chunk_start <= chunk_end:
            ranges.append((chunk_start, chunk_end))
    return ranges


def _to_float(value: Any, field_name: str, row_date: str, row_name: str) -> float:
    """將 API 數值欄位轉為有限浮點數；遇到 None 視為 0.0，其餘非法值拋出例外。"""
    if value is None or value == "":
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            f"FinMind 欄位型別異常：{row_date} {row_name} {field_name}={value!r}"
        ) from exc
    if not math.isfinite(num):
        raise RuntimeError(
            f"FinMind 欄位非有限數值：{row_date} {row_name} {field_name}={value!r}"
        )
    return num


def aggregate_foreign_net(rows: list[dict[str, Any]]) -> dict[str, float]:
    """依交易日加總外資（Foreign_Investor + Foreign_Dealer_Self）買賣超，換算為億元。

    - 先依 (date, name) 去重，避免重複列造成雙重計算。
    - 若某日沒有 Foreign_Dealer_Self（如 2018 年以前舊資料），一律視為 0。
    """
    deduped: dict[tuple[str, str], tuple[float, float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError(f"FinMind 回傳非預期列格式：{row!r}")
        name = row.get("name")
        if name not in FOREIGN_INVESTOR_NAMES:
            continue
        row_date = row.get("date")
        if not isinstance(row_date, str) or not row_date.strip():
            raise RuntimeError(f"FinMind 回傳缺漏或無效的 date：{row!r}")
        row_date = row_date.strip()

        buy = _to_float(row.get("buy"), "buy", row_date, str(name))
        sell = _to_float(row.get("sell"), "sell", row_date, str(name))
        deduped[(row_date, str(name))] = (buy, sell)

    daily_totals: dict[str, float] = {}
    for (row_date, _name), (buy, sell) in deduped.items():
        daily_totals[row_date] = daily_totals.get(row_date, 0.0) + (buy - sell)

    result: dict[str, float] = {}
    for d, net in daily_totals.items():
        if not math.isfinite(net):
            raise RuntimeError(f"外資買賣超加總結果非有限數值：{d} net={net!r}")
        billion = round(net / 1e8, 2)
        result[d] = 0.0 if billion == 0.0 else billion
    return result


def fetch_finmind_range(
    session: requests.Session,
    start_date: date,
    end_date: date,
    token: str | None = None,
) -> list[dict[str, Any]]:
    """呼叫 FinMind API 抓取指定日期區間的三大法人買賣超原始資料。"""
    params = {
        "dataset": DATASET,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        resp = session.get(
            FINMIND_URL,
            params=params,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"FinMind API 請求失敗 ({start_date} ~ {end_date}): {exc}"
        ) from exc

    try:
        payload = resp.json()
    except ValueError as exc:
        snippet = resp.text[:300].replace("\n", " ")
        raise RuntimeError(
            f"FinMind API 回傳非 JSON (HTTP {resp.status_code}, {start_date} ~ {end_date}): {snippet}"
        ) from exc

    if resp.status_code != 200:
        msg = payload.get("msg") if isinstance(payload, dict) else resp.text[:300]
        raise RuntimeError(
            f"FinMind API HTTP 錯誤 {resp.status_code} ({start_date} ~ {end_date}): {msg}"
        )

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"FinMind API 回傳結構異常 ({start_date} ~ {end_date}): {type(payload).__name__}"
        )

    api_status = payload.get("status")
    if api_status != 200:
        msg = payload.get("msg", "unknown error")
        raise RuntimeError(
            f"FinMind API 業務錯誤 status={api_status} ({start_date} ~ {end_date}): {msg}"
        )

    data = payload.get("data")
    if not isinstance(data, list):
        raise RuntimeError(
            f"FinMind API 回傳 data 非陣列 ({start_date} ~ {end_date}): {type(data).__name__}"
        )

    return data


def load_existing_data(path: Path) -> dict[str, float]:
    """讀取既有 JSON 並回傳 {date: foreignNetBillion} 字典。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"讀取既有檔案失敗 ({path}): {exc}") from exc

    items = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise RuntimeError(f"既有檔案格式異常或資料為空 ({path})")

    existing: dict[str, float] = {}
    for item in items:
        if not isinstance(item, dict):
            raise RuntimeError(f"既有檔案包含無效項目 ({path}): {item!r}")
        d = item.get("date")
        val = item.get("foreignNetBillion")
        if not isinstance(d, str) or not d.strip():
            raise RuntimeError(f"既有檔案包含無效 date ({path}): {item!r}")
        # 驗證日期格式
        date.fromisoformat(d.strip())
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
            raise RuntimeError(f"既有檔案包含無效 foreignNetBillion ({path}): {item!r}")
        existing[d.strip()] = float(val)
    return existing


def write_output_json(path: Path, data_map: dict[str, float], updated_at: datetime) -> None:
    """以原子寫入方式輸出靜態 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    sorted_items = [
        {"date": d, "foreignNetBillion": data_map[d]}
        for d in sorted(data_map.keys())
    ]
    payload = {
        "updatedAt": updated_at.isoformat(timespec="seconds"),
        "source": "FinMind",
        "unit": "億元",
        "data": sorted_items,
    }
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".foreign_net_", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as tmp_file:
            tmp_file.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run(output_path: Path = DEFAULT_OUTPUT_PATH) -> None:
    token = os.environ.get("FINMIND_TOKEN", "").strip() or None
    now_tw = datetime.now(TW_TZ)
    today = now_tw.date()

    with requests.Session() as session:
        if not output_path.exists():
            ranges = build_backfill_ranges(today, TOTAL_YEARS, CHUNK_YEARS)
            print(
                f"[backfill] 目標檔案不存在 ({output_path})，開始分段回補近 {TOTAL_YEARS} 年"
                f"（共 {len(ranges)} 段，每段 {CHUNK_YEARS} 年，token={'有' if token else '無'}）"
            )
            all_rows: list[dict[str, Any]] = []
            for idx, (start_d, end_d) in enumerate(ranges, start=1):
                if idx > 1:
                    time.sleep(CHUNK_SLEEP_SECONDS)
                print(f"[backfill] ({idx}/{len(ranges)}) 抓取 {start_d} ~ {end_d} ...")
                rows = fetch_finmind_range(session, start_d, end_d, token=token)
                print(f"[backfill] ({idx}/{len(ranges)}) 取得 {len(rows)} 筆原始列")
                all_rows.extend(rows)

            merged_map = aggregate_foreign_net(all_rows)
            if not merged_map:
                raise RuntimeError("回補完成後無任何外資買賣超資料，中止寫入")
        else:
            existing_map = load_existing_data(output_path)
            last_date = date.fromisoformat(max(existing_map.keys()))
            start_d = min(last_date - timedelta(days=INCREMENTAL_LOOKBACK_DAYS), today)
            print(
                f"[incremental] 既有資料共 {len(existing_map)} 筆（最後日期 {last_date}），"
                f"增量抓取 {start_d} ~ {today}（token={'有' if token else '無'}）"
            )
            rows = fetch_finmind_range(session, start_d, today, token=token)
            print(f"[incremental] 取得 {len(rows)} 筆原始列")
            new_map = aggregate_foreign_net(rows)
            if not new_map:
                print("[incremental] 本次區間無新交易日外資資料，保留既有紀錄並更新 updatedAt")
            merged_map = dict(existing_map)
            merged_map.update(new_map)

    write_output_json(output_path, merged_map, updated_at=now_tw)
    dates_sorted = sorted(merged_map.keys())
    print(
        f"[done] 已寫入 {output_path}：共 {len(dates_sorted)} 筆 "
        f"({dates_sorted[0]} ~ {dates_sorted[-1]})，最新值 {merged_map[dates_sorted[-1]]} 億元"
    )


def main() -> int:
    output_path = Path(os.environ.get("FOREIGN_NET_JSON_PATH", str(DEFAULT_OUTPUT_PATH)))
    try:
        run(output_path=output_path)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
