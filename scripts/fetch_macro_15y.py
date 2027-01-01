"""抓取近 15 年美國與台灣總經／利率指標並輸出為靜態 JSON（data/macro_15y.json）。

資料來源（全數公開免 API Key，嚴禁 FinMind 與任何假資料）：
1. FRED 公開 CSV（日頻，近 15 年；'.' 或空值轉為 null）：
   - wti     : DCOILWTICO   （WTI 輕原油，美元/桶）
   - brent   : DCOILBRENTEU （布蘭特原油，美元/桶）
   - us2y    : DGS2         （美國 2 年期公債殖利率，%）
   - us10y   : DGS10        （美國 10 年期公債殖利率，%）
   - fedRate : DFEDTARU     （聯準會目標利率上限，%）
2. 台灣央行（CBC）重貼現率調整歷史（twRateChanges）：
   - https://www.cbc.gov.tw/tw/lp-640-1-1-20.html
3. 國發會（NDC）／data.gov.tw 景氣指標及燈號（twBusinessSignal，月頻）：
   - https://data.gov.tw/api/v2/rest/dataset/6099 -> ZIP 內「景氣指標與燈號.csv」
   - 燈號判定：38~45 紅、32~37 黃紅、23~31 綠、17~22 黃藍、9~16 藍
4. 行政院主計總處（DGBAS）SDMX-JSON 季度實質 GDP（twGdpYoy，季頻 YoY %）：
   - https://nstatdb.dgbas.gov.tw/dgbasAll/webMain.aspx?sdmx/A018102060/2.14
   - 連鎖實質值（2021 為參考年，未季節調整）計算實質 GDP 年增率 YoY (%)

容錯機制：
- 每個資料源獨立 try/except；若某來源當日維護失敗，保留舊 data/macro_15y.json 的該欄位資料，
  並將錯誤原因記錄在 errors 陣列中，避免整個腳本中斷或清空既有資料。
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sys
import tempfile
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

DEFAULT_OUTPUT_PATH = Path("data/macro_15y.json")
TW_TZ = timezone(timedelta(hours=8))
LOOKBACK_YEARS = 15
REQUEST_TIMEOUT_SECONDS = 30

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
REQUEST_MAX_RETRIES = 3

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start_date}"
FRED_SERIES: dict[str, str] = {
    "wti": "DCOILWTICO",
    "brent": "DCOILBRENTEU",
    "us2y": "DGS2",
    "us10y": "DGS10",
    "fedRate": "DFEDTARU",
}
FRED_CPI_SERIES: dict[str, str] = {
    "cpiYoy": "CPIAUCSL",
    "coreCpiYoy": "CPILFESL",
}
CPI_LOOKBACK_YEARS = 16

YAHOO_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    "?interval=1d&period1={period1}&period2={period2}"
)
DXY_SYMBOL = "DX-Y.NYB"
DXY_MIN, DXY_MAX, DXY_DECIMALS = 60.0, 140.0, 2

USDTWD_SYMBOL = "TWD=X"
USDTWD_FRED_FALLBACK = "DEXTAUS"
USDTWD_MIN, USDTWD_MAX, USDTWD_DECIMALS = 20.0, 45.0, 3

COPPER_SYMBOL = "HG=F"
COPPER_MIN, COPPER_MAX, COPPER_DECIMALS = 1.0, 15.0, 3

GOLD_SYMBOL = "GC=F"
GOLD_MIN, GOLD_MAX, GOLD_DECIMALS = 800.0, 10000.0, 1

SILVER_SYMBOL = "SI=F"
SILVER_MIN, SILVER_MAX, SILVER_DECIMALS = 5.0, 200.0, 2

DAILY_FIELDS: tuple[str, ...] = (
    "wti",
    "brent",
    "us2y",
    "us10y",
    "fedRate",
    "dxy",
    "usdTwd",
    "copper",
    "gold",
    "silver",
)

CBC_DISCOUNT_RATE_URL = "https://www.cbc.gov.tw/tw/lp-640-1-1-20.html"
NDC_DATASET_API_URL = "https://data.gov.tw/api/v2/rest/dataset/6099"
DGBAS_GDP_SDMX_URL = (
    "https://nstatdb.dgbas.gov.tw/dgbasAll/webMain.aspx"
    "?sdmx/A018102060/2.14&startTime={start_q}&endTime={end_q}"
)

SOURCES_META = {
    "us": "FRED / Yahoo Finance",
    "tw": "CBC / NDC / DGBAS",
}


def subtract_years(d: date, years: int) -> date:
    """安全扣除指定年數，處理閏年 2/29。"""
    try:
        return d.replace(year=d.year - years)
    except ValueError:
        return d.replace(year=d.year - years, day=28)


def _create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Connection": "close"})
    return session


def _get_with_retry(
    session: requests.Session,
    url: str,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
    max_retries: int = REQUEST_MAX_RETRIES,
) -> requests.Response:
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = session.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
    assert last_exc is not None
    raise last_exc


def _parse_optional_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text or text == ".":
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value


def score_to_light(score: int | float) -> str:
    """依國發會分數區間判定景氣對策信號燈號。"""
    if 38 <= score <= 45:
        return "紅"
    if 32 <= score <= 37:
        return "黃紅"
    if 23 <= score <= 31:
        return "綠"
    if 17 <= score <= 22:
        return "黃藍"
    if 9 <= score <= 16:
        return "藍"
    raise ValueError(f"景氣對策信號分數超出有效區間 (9~45): {score}")


def parse_fred_csv(csv_text: str, cutoff_iso: str) -> dict[str, float]:
    """解析單一 FRED CSV 內容，過濾 >= cutoff_iso 且值有效的列。"""
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader, None)
    if not header or len(header) < 2:
        raise ValueError("FRED CSV 缺少標題列")

    result: dict[str, float] = {}
    for row in reader:
        if len(row) < 2:
            continue
        obs_date = row[0].strip()
        if not obs_date or obs_date < cutoff_iso:
            continue
        # 驗證日期格式為 YYYY-MM-DD
        try:
            date.fromisoformat(obs_date)
        except ValueError:
            continue
        val = _parse_optional_float(row[1])
        if val is not None:
            result[obs_date] = val
    return result


def fetch_fred_series(
    session: requests.Session,
    series_id: str,
    cutoff_iso: str,
) -> dict[str, float]:
    """抓取單一 FRED 公開 CSV 序列。"""
    url = FRED_CSV_URL.format(series_id=series_id, start_date=cutoff_iso)
    resp = _get_with_retry(session, url)
    data = parse_fred_csv(resp.text, cutoff_iso=cutoff_iso)
    if not data:
        raise RuntimeError(f"FRED 序列 {series_id} 過濾後無任何有效資料")
    return data


def _merge_daily_records(
    cutoff_iso: str,
    existing_daily: list[dict[str, Any]],
    fetched_series: dict[str, dict[str, float]],
    failed_fields: set[str],
) -> list[dict[str, Any]]:
    """合併各日頻欄位（FRED + Yahoo Finance）成陣列；失敗欄位保留舊值，不清空既有資料。"""
    old_by_date: dict[str, dict[str, Any]] = {}
    for row in existing_daily:
        if isinstance(row, dict):
            d = row.get("date")
            if isinstance(d, str) and d >= cutoff_iso:
                old_by_date[d] = row

    all_dates: set[str] = set()
    for field_data in fetched_series.values():
        all_dates.update(field_data.keys())
    if failed_fields:
        all_dates.update(old_by_date.keys())

    merged: list[dict[str, Any]] = []
    for d in sorted(all_dates):
        entry: dict[str, Any] = {"date": d}
        has_any_value = False
        old_row = old_by_date.get(d, {})
        for field in DAILY_FIELDS:
            if field in failed_fields:
                val = old_row.get(field)
            else:
                val = fetched_series.get(field, {}).get(d)
            if val is not None:
                has_any_value = True
            entry[field] = val
        if has_any_value:
            merged.append(entry)
    return merged


def parse_yahoo_chart(
    payload: dict[str, Any],
    cutoff_iso: str,
    min_val: float,
    max_val: float,
    decimals: int,
    filter_weekends: bool = False,
) -> dict[str, float]:
    """解析 Yahoo Finance Chart API v8 回應，執行數值防呆與週末過濾。"""
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        err = chart.get("error")
        raise RuntimeError(f"Yahoo Finance 回傳空 result：{err}")

    first = results[0] or {}
    timestamps = first.get("timestamp") or []
    indicators = first.get("indicators") or {}
    quotes = indicators.get("quote") or []
    closes = (quotes[0].get("close") if quotes else None) or []

    data: dict[str, float] = {}
    for ts, close in zip(timestamps, closes):
        if ts is None or close is None:
            continue
        try:
            val = float(close)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val) or not (min_val <= val <= max_val):
            continue
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).date()
        if filter_weekends and dt.weekday() >= 5:
            continue
        iso = dt.isoformat()
        if iso < cutoff_iso:
            continue
        data[iso] = round(val, decimals)

    if not data:
        raise RuntimeError("Yahoo Finance 過濾後無任何有效資料")
    return data


def fetch_yahoo_daily_series(
    session: requests.Session,
    symbol: str,
    cutoff_iso: str,
    now_ts: int,
    min_val: float,
    max_val: float,
    decimals: int,
    filter_weekends: bool = False,
) -> dict[str, float]:
    """抓取 Yahoo Finance 日頻收盤價序列。"""
    period1 = now_ts - CPI_LOOKBACK_YEARS * 366 * 86400
    url = YAHOO_CHART_URL.format(symbol=symbol, period1=period1, period2=now_ts)
    resp = _get_with_retry(session, url)
    return parse_yahoo_chart(
        resp.json(),
        cutoff_iso=cutoff_iso,
        min_val=min_val,
        max_val=max_val,
        decimals=decimals,
        filter_weekends=filter_weekends,
    )


def fetch_usd_twd_with_fallback(
    session: requests.Session,
    cutoff_iso: str,
    now_ts: int,
) -> tuple[dict[str, float], str]:
    """抓取 USD/TWD 匯率：優先 Yahoo Finance `TWD=X`，失敗自動備援 FRED `DEXTAUS`。"""
    try:
        data = fetch_yahoo_daily_series(
            session,
            symbol=USDTWD_SYMBOL,
            cutoff_iso=cutoff_iso,
            now_ts=now_ts,
            min_val=USDTWD_MIN,
            max_val=USDTWD_MAX,
            decimals=USDTWD_DECIMALS,
            filter_weekends=True,
        )
        return data, f"Yahoo/{USDTWD_SYMBOL}"
    except Exception as yf_exc:
        print(
            f"[WARN] Yahoo {USDTWD_SYMBOL} 失敗，改用備援 FRED {USDTWD_FRED_FALLBACK}：{yf_exc}",
            file=sys.stderr,
        )
        raw = fetch_fred_series(session, USDTWD_FRED_FALLBACK, cutoff_iso=cutoff_iso)
        cleaned: dict[str, float] = {}
        for d, val in raw.items():
            if not (USDTWD_MIN <= val <= USDTWD_MAX):
                continue
            if date.fromisoformat(d).weekday() >= 5:
                continue
            cleaned[d] = round(val, USDTWD_DECIMALS)
        if not cleaned:
            raise RuntimeError(
                f"Yahoo {USDTWD_SYMBOL} 失敗且備援 FRED {USDTWD_FRED_FALLBACK} 無有效資料"
            ) from yf_exc
        return cleaned, f"FRED/{USDTWD_FRED_FALLBACK}"


def _prev_month_str(month_str: str) -> str:
    """回傳指定 YYYY-MM 的嚴格前一個日曆月份（處理跨年 01 -> 上年 12）。"""
    year_str, mm_str = month_str.split("-")
    year, month = int(year_str), int(mm_str)
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def compute_cpi_changes(
    index_by_date: dict[str, float],
    cutoff_month: str,
) -> dict[str, dict[str, float | None]]:
    """將月頻 CPI 指數序列換算為 YoY (%) 與 MoM (%)，僅保留 >= cutoff_month 的月份。

    MoM 嚴格檢查連續相鄰日曆月份；若缺前一個月則回傳 None。
    """
    by_month: dict[str, float] = {}
    for d, val in index_by_date.items():
        if val <= 0:
            continue
        by_month[d[:7]] = val

    result: dict[str, dict[str, float | None]] = {}
    for month_str in sorted(by_month.keys()):
        if month_str < cutoff_month:
            continue
        curr_val = by_month[month_str]
        year_str, mm_str = month_str.split("-")
        prev_year_month = f"{int(year_str) - 1:04d}-{mm_str}"
        prev_year_val = by_month.get(prev_year_month)
        yoy = (
            round((curr_val / prev_year_val - 1.0) * 100.0, 2)
            if prev_year_val is not None and prev_year_val > 0
            else None
        )

        prev_month = _prev_month_str(month_str)
        prev_month_val = by_month.get(prev_month)
        mom = (
            round((curr_val / prev_month_val - 1.0) * 100.0, 2)
            if prev_month_val is not None and prev_month_val > 0
            else None
        )

        if yoy is not None or mom is not None:
            result[month_str] = {"yoy": yoy, "mom": mom}

    if not result:
        raise RuntimeError("CPI YoY/MoM 計算後無任何有效資料")
    return result


def compute_cpi_yoy(index_by_date: dict[str, float], cutoff_month: str) -> dict[str, float]:
    """相容既有介面：僅回傳 {YYYY-MM: yoy}。"""
    changes = compute_cpi_changes(index_by_date, cutoff_month=cutoff_month)
    yoy_only = {m: float(v["yoy"]) for m, v in changes.items() if v["yoy"] is not None}
    if not yoy_only:
        raise RuntimeError("CPI YoY 計算後無任何有效資料")
    return yoy_only


def _merge_us_cpi_records(
    cutoff_month: str,
    existing_cpi: list[dict[str, Any]],
    fetched_cpi: dict[str, dict[str, dict[str, float | None]]],
    failed_series: set[str],
) -> list[dict[str, Any]]:
    """合併美國整體與核心 CPI 的 YoY/MoM 月頻序列；失敗欄位保留舊值。"""
    old_by_month: dict[str, dict[str, Any]] = {}
    for row in existing_cpi:
        if isinstance(row, dict):
            m = row.get("month")
            if isinstance(m, str) and m >= cutoff_month:
                old_by_month[m] = row

    all_months: set[str] = set()
    for series_data in fetched_cpi.values():
        all_months.update(series_data.keys())
    if failed_series:
        all_months.update(old_by_month.keys())

    merged: list[dict[str, Any]] = []
    for m in sorted(all_months):
        old_row = old_by_month.get(m, {})
        if "cpiYoy" in failed_series:
            cpi_yoy = old_row.get("cpiYoy")
            cpi_mom = old_row.get("cpiMom")
        else:
            entry_h = fetched_cpi.get("cpiYoy", {}).get(m, {})
            cpi_yoy = entry_h.get("yoy")
            cpi_mom = entry_h.get("mom")

        if "coreCpiYoy" in failed_series:
            core_yoy = old_row.get("coreCpiYoy")
            core_mom = old_row.get("coreCpiMom")
        else:
            entry_c = fetched_cpi.get("coreCpiYoy", {}).get(m, {})
            core_yoy = entry_c.get("yoy")
            core_mom = entry_c.get("mom")

        if any(v is not None for v in (cpi_yoy, core_yoy, cpi_mom, core_mom)):
            merged.append(
                {
                    "month": m,
                    "cpiYoy": cpi_yoy,
                    "coreCpiYoy": core_yoy,
                    "cpiMom": cpi_mom,
                    "coreCpiMom": core_mom,
                }
            )
    return merged


def parse_cbc_discount_rate_html(html: str, cutoff_iso: str) -> list[dict[str, Any]]:
    """解析台灣央行重貼現率歷史 HTML 表格。

    回傳依日期遞增排序的變動序列，並保留一筆早於 cutoff_iso 的最近紀錄，
    確保可完整覆蓋近 15 年任一日的生效重貼現率。
    """
    soup = BeautifulSoup(html, "html.parser")
    rows_parsed: dict[str, float] = {}

    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if len(cells) < 2:
                continue
            raw_date, raw_rate = cells[0], cells[1]
            # 支援西元 YYYY/M/D 或 YYYY-MM-DD
            m = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})$", raw_date.strip())
            if not m:
                continue
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                iso_date = date(year, month, day).isoformat()
            except ValueError:
                continue
            rate = _parse_optional_float(raw_rate.replace("%", ""))
            if rate is not None:
                rows_parsed[iso_date] = rate

    if not rows_parsed:
        raise RuntimeError("CBC 重貼現率頁面未解析到任何有效資料")

    sorted_dates = sorted(rows_parsed.keys())
    in_range = [d for d in sorted_dates if d >= cutoff_iso]
    before_range = [d for d in sorted_dates if d < cutoff_iso]
    selected = ([before_range[-1]] if before_range else []) + in_range
    return [{"date": d, "rate": rows_parsed[d]} for d in selected]


def fetch_cbc_discount_rates(
    session: requests.Session,
    cutoff_iso: str,
) -> list[dict[str, Any]]:
    """抓取台灣央行重貼現率歷史變動序列。"""
    resp = _get_with_retry(session, CBC_DISCOUNT_RATE_URL)
    resp.encoding = resp.apparent_encoding or "utf-8"
    return parse_cbc_discount_rate_html(resp.text, cutoff_iso=cutoff_iso)


def _decode_csv_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp950"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_ndc_business_signal_csv(csv_text: str, cutoff_month: str) -> list[dict[str, Any]]:
    """解析國發會「景氣指標與燈號.csv」內容，輸出每月分數與燈號。"""
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise RuntimeError("NDC 景氣指標 CSV 缺少標題列")

    def _find_col(*keywords: str) -> str | None:
        for name in reader.fieldnames or []:
            clean = name.strip().strip('"')
            if all(k in clean for k in keywords):
                return name
        return None

    date_col = _find_col("Date") or _find_col("日期")
    score_col = _find_col("景氣對策信號", "分數")
    if not date_col or not score_col:
        raise RuntimeError(
            f"NDC 景氣指標 CSV 找不到必要欄位 (Date / 綜合分數): {reader.fieldnames}"
        )

    by_month: dict[str, dict[str, Any]] = {}
    for row in reader:
        raw_date = (row.get(date_col) or "").strip()
        m = re.match(r"^(\d{4})[-/]?(\d{2})$", raw_date)
        if not m:
            continue
        month_str = f"{m.group(1)}-{m.group(2)}"
        if month_str < cutoff_month:
            continue

        raw_score = (row.get(score_col) or "").strip()
        if not raw_score:
            continue
        try:
            score_float = float(raw_score)
        except ValueError:
            continue
        if not math.isfinite(score_float):
            continue
        score_int = int(round(score_float))
        try:
            light = score_to_light(score_int)
        except ValueError:
            continue

        by_month[month_str] = {
            "month": month_str,
            "score": score_int,
            "light": light,
        }

    if not by_month:
        raise RuntimeError("NDC 景氣指標 CSV 過濾後無任何有效資料")

    return [by_month[m] for m in sorted(by_month.keys())]


def fetch_ndc_business_signal(
    session: requests.Session,
    cutoff_month: str,
) -> list[dict[str, Any]]:
    """透過 data.gov.tw API 取得國發會景氣指標及燈號 ZIP 並解析。"""
    meta_resp = _get_with_retry(session, NDC_DATASET_API_URL)
    meta_json = meta_resp.json()

    distributions = (meta_json.get("result") or {}).get("distribution") or []
    zip_url: str | None = None
    for dist in distributions:
        fmt = str(dist.get("resourceFormat") or "").upper()
        url = str(dist.get("resourceDownloadUrl") or "").strip()
        if url and (fmt == "ZIP" or ".zip" in url.lower()):
            zip_url = url
            break
    if not zip_url and distributions:
        zip_url = str(distributions[0].get("resourceDownloadUrl") or "").strip() or None
    if not zip_url:
        raise RuntimeError("data.gov.tw dataset 6099 未提供下載網址")

    zip_resp = _get_with_retry(session, zip_url)

    with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
        target_name: str | None = None
        for name in zf.namelist():
            if name.lower().endswith(".csv") and "景氣指標與燈號" in name and "schema" not in name.lower():
                target_name = name
                break
        if not target_name:
            raise RuntimeError(
                f"NDC ZIP 內找不到「景氣指標與燈號.csv」，現有檔案：{zf.namelist()}"
            )
        csv_text = _decode_csv_bytes(zf.read(target_name))

    return parse_ndc_business_signal_csv(csv_text, cutoff_month=cutoff_month)


def parse_dgbas_gdp_yoy(payload: dict[str, Any], cutoff_quarter: str) -> list[dict[str, Any]]:
    """解析主計總處 SDMX-JSON（A018102060/2.14）並計算每季實質 GDP 年增率 YoY (%)。"""
    data = payload.get("data") or {}
    structure = data.get("structure") or {}
    obs_dims = (structure.get("dimensions") or {}).get("observation") or []
    if not obs_dims:
        raise RuntimeError("DGBAS SDMX-JSON 缺少 observation 維度")
    periods = [str(v.get("id") or "") for v in (obs_dims[0].get("values") or [])]

    data_sets = data.get("dataSets") or []
    if not data_sets:
        raise RuntimeError("DGBAS SDMX-JSON 缺少 dataSets")
    series_map = data_sets[0].get("series") or {}
    if not series_map:
        raise RuntimeError("DGBAS SDMX-JSON 缺少 series")

    first_series = next(iter(series_map.values()))
    observations = first_series.get("observations") or {}

    gdp_by_quarter: dict[str, float] = {}
    for idx_str, val_list in observations.items():
        try:
            idx = int(idx_str)
            quarter = periods[idx]
        except (ValueError, IndexError):
            continue
        if not re.match(r"^\d{4}-Q[1-4]$", quarter):
            continue
        if not val_list or val_list[0] is None:
            continue
        try:
            val = float(val_list[0])
        except (TypeError, ValueError):
            continue
        # 主計總處以 0 代表尚未公布之未來季
        if not math.isfinite(val) or val <= 0:
            continue
        gdp_by_quarter[quarter] = val

    result: list[dict[str, Any]] = []
    for quarter in sorted(gdp_by_quarter.keys()):
        if quarter < cutoff_quarter:
            continue
        year_str, q_str = quarter.split("-")
        prev_quarter = f"{int(year_str) - 1}-{q_str}"
        prev_val = gdp_by_quarter.get(prev_quarter)
        if prev_val is None or prev_val <= 0:
            continue
        yoy = round((gdp_by_quarter[quarter] / prev_val - 1.0) * 100.0, 2)
        result.append({"quarter": quarter, "yoy": yoy})

    if not result:
        raise RuntimeError("DGBAS 實質 GDP 年增率計算後無任何有效資料")
    return result


def fetch_dgbas_gdp_yoy(
    session: requests.Session,
    cutoff_date: date,
    today: date,
) -> list[dict[str, Any]]:
    """抓取主計總處未季調實質 GDP 季度數列並計算 YoY (%)。"""
    # 多抓 1 年以利計算起點年度各季的 YoY
    start_q = f"{cutoff_date.year - 1}Q1"
    end_q = f"{today.year + 1}Q4"
    cutoff_q_num = (cutoff_date.month - 1) // 3 + 1
    cutoff_quarter = f"{cutoff_date.year}-Q{cutoff_q_num}"

    url = DGBAS_GDP_SDMX_URL.format(start_q=start_q, end_q=end_q)
    resp = _get_with_retry(session, url)
    payload = resp.json()
    return parse_dgbas_gdp_yoy(payload, cutoff_quarter=cutoff_quarter)


def load_existing_macro(path: Path) -> dict[str, Any]:
    """讀取既有 macro_15y.json（若不存在或損毀則回傳空結構）。"""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[WARN] 無法讀取既有檔案 {path}，改視為空基準：{exc}", file=sys.stderr)
        return {}
    return raw if isinstance(raw, dict) else {}


def write_output_json(path: Path, payload: dict[str, Any]) -> None:
    """以原子寫入方式輸出 JSON 檔案。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".macro_15y_", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as tmp_file:
            tmp_file.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run(output_path: Path = DEFAULT_OUTPUT_PATH) -> dict[str, Any]:
    now_tw = datetime.now(TW_TZ)
    now_ts = int(now_tw.timestamp())
    today = now_tw.date()
    cutoff_date = subtract_years(today, LOOKBACK_YEARS)
    cutoff_iso = cutoff_date.isoformat()
    cutoff_month = f"{cutoff_date.year:04d}-{cutoff_date.month:02d}"
    cutoff_16y_iso = subtract_years(today, CPI_LOOKBACK_YEARS).isoformat()

    existing = load_existing_macro(output_path)
    existing_daily = existing.get("daily") if isinstance(existing.get("daily"), list) else []
    existing_us_cpi = existing.get("usCpi") if isinstance(existing.get("usCpi"), list) else []
    errors: list[str] = []

    with _create_session() as session:
        # 1. FRED 5 大日頻序列（單源單欄隔離容錯）
        fetched_daily: dict[str, dict[str, float]] = {}
        failed_daily: set[str] = set()
        for field, series_id in FRED_SERIES.items():
            try:
                series_data = fetch_fred_series(session, series_id, cutoff_iso=cutoff_iso)
                fetched_daily[field] = series_data
                latest_d = max(series_data.keys())
                print(
                    f"[FRED:{field}/{series_id}] 取得 {len(series_data)} 筆"
                    f"（最新 {latest_d} = {series_data[latest_d]}）"
                )
            except Exception as exc:
                failed_daily.add(field)
                msg = f"FRED {field} ({series_id}) 抓取失敗：{exc}"
                errors.append(msg)
                print(f"[WARN] {msg}", file=sys.stderr)

        # 1b. Yahoo Finance 美元指數 (dxy)
        try:
            dxy_data = fetch_yahoo_daily_series(
                session,
                symbol=DXY_SYMBOL,
                cutoff_iso=cutoff_iso,
                now_ts=now_ts,
                min_val=DXY_MIN,
                max_val=DXY_MAX,
                decimals=DXY_DECIMALS,
                filter_weekends=False,
            )
            fetched_daily["dxy"] = dxy_data
            latest_d = max(dxy_data.keys())
            print(
                f"[Yahoo:dxy/{DXY_SYMBOL}] 取得 {len(dxy_data)} 筆"
                f"（最新 {latest_d} = {dxy_data[latest_d]}）"
            )
        except Exception as exc:
            failed_daily.add("dxy")
            msg = f"Yahoo dxy ({DXY_SYMBOL}) 抓取失敗：{exc}"
            errors.append(msg)
            print(f"[WARN] {msg}", file=sys.stderr)

        # 1c. 美元／台幣匯率 (usdTwd，Yahoo 優先、FRED DEXTAUS 備援)
        try:
            twd_data, twd_source = fetch_usd_twd_with_fallback(
                session, cutoff_iso=cutoff_iso, now_ts=now_ts
            )
            fetched_daily["usdTwd"] = twd_data
            latest_d = max(twd_data.keys())
            print(
                f"[{twd_source}:usdTwd] 取得 {len(twd_data)} 筆"
                f"（最新 {latest_d} = {twd_data[latest_d]}）"
            )
        except Exception as exc:
            failed_daily.add("usdTwd")
            msg = f"usdTwd ({USDTWD_SYMBOL} / {USDTWD_FRED_FALLBACK}) 抓取失敗：{exc}"
            errors.append(msg)
            print(f"[WARN] {msg}", file=sys.stderr)

        # 1d. Yahoo Finance 紐約銅期貨 (copper)、紐約黃金期貨 (gold) 與紐約白銀期貨 (silver)
        for field, symbol, min_val, max_val, decimals in (
            ("copper", COPPER_SYMBOL, COPPER_MIN, COPPER_MAX, COPPER_DECIMALS),
            ("gold", GOLD_SYMBOL, GOLD_MIN, GOLD_MAX, GOLD_DECIMALS),
            ("silver", SILVER_SYMBOL, SILVER_MIN, SILVER_MAX, SILVER_DECIMALS),
        ):
            try:
                commodity_data = fetch_yahoo_daily_series(
                    session,
                    symbol=symbol,
                    cutoff_iso=cutoff_iso,
                    now_ts=now_ts,
                    min_val=min_val,
                    max_val=max_val,
                    decimals=decimals,
                    filter_weekends=True,
                )
                fetched_daily[field] = commodity_data
                latest_d = max(commodity_data.keys())
                print(
                    f"[Yahoo:{field}/{symbol}] 取得 {len(commodity_data)} 筆"
                    f"（最新 {latest_d} = {commodity_data[latest_d]}）"
                )
            except Exception as exc:
                failed_daily.add(field)
                msg = f"Yahoo {field} ({symbol}) 抓取失敗：{exc}"
                errors.append(msg)
                print(f"[WARN] {msg}", file=sys.stderr)

        daily = _merge_daily_records(
            cutoff_iso=cutoff_iso,
            existing_daily=existing_daily,
            fetched_series=fetched_daily,
            failed_fields=failed_daily,
        )

        # 2. 台灣央行重貼現率（twRateChanges）
        try:
            tw_rate_changes = fetch_cbc_discount_rates(session, cutoff_iso=cutoff_iso)
            print(
                f"[CBC:twRateChanges] 取得 {len(tw_rate_changes)} 筆調整紀錄"
                f"（最新 {tw_rate_changes[-1]['date']} = {tw_rate_changes[-1]['rate']}%）"
            )
        except Exception as exc:
            tw_rate_changes = (
                existing.get("twRateChanges")
                if isinstance(existing.get("twRateChanges"), list)
                else []
            )
            msg = f"CBC 重貼現率抓取失敗（保留舊值 {len(tw_rate_changes)} 筆）：{exc}"
            errors.append(msg)
            print(f"[WARN] {msg}", file=sys.stderr)

        # 3. 國發會景氣對策信號（twBusinessSignal）
        try:
            tw_business_signal = fetch_ndc_business_signal(session, cutoff_month=cutoff_month)
            print(
                f"[NDC:twBusinessSignal] 取得 {len(tw_business_signal)} 筆月資料"
                f"（最新 {tw_business_signal[-1]['month']} = {tw_business_signal[-1]['score']} 分 {tw_business_signal[-1]['light']}）"
            )
        except Exception as exc:
            tw_business_signal = (
                existing.get("twBusinessSignal")
                if isinstance(existing.get("twBusinessSignal"), list)
                else []
            )
            msg = f"NDC 景氣對策信號抓取失敗（保留舊值 {len(tw_business_signal)} 筆）：{exc}"
            errors.append(msg)
            print(f"[WARN] {msg}", file=sys.stderr)

        # 4. 主計總處實質 GDP 年增率（twGdpYoy）
        try:
            tw_gdp_yoy = fetch_dgbas_gdp_yoy(session, cutoff_date=cutoff_date, today=today)
            print(
                f"[DGBAS:twGdpYoy] 取得 {len(tw_gdp_yoy)} 筆季資料"
                f"（最新 {tw_gdp_yoy[-1]['quarter']} = {tw_gdp_yoy[-1]['yoy']}%）"
            )
        except Exception as exc:
            tw_gdp_yoy = (
                existing.get("twGdpYoy")
                if isinstance(existing.get("twGdpYoy"), list)
                else []
            )
            msg = f"DGBAS 實質 GDP 年增率抓取失敗（保留舊值 {len(tw_gdp_yoy)} 筆）：{exc}"
            errors.append(msg)
            print(f"[WARN] {msg}", file=sys.stderr)

        # 5. 美國整體／核心 CPI 年增率與月增率（usCpi，往前抓 16 年以計算近 15 年 YoY/MoM）
        fetched_cpi: dict[str, dict[str, dict[str, float | None]]] = {}
        failed_cpi: set[str] = set()
        for field, series_id in FRED_CPI_SERIES.items():
            try:
                raw_index = fetch_fred_series(session, series_id, cutoff_iso=cutoff_16y_iso)
                changes_map = compute_cpi_changes(raw_index, cutoff_month=cutoff_month)
                fetched_cpi[field] = changes_map
                latest_m = max(changes_map.keys())
                latest_entry = changes_map[latest_m]
                print(
                    f"[FRED:{field}/{series_id}] 取得 {len(changes_map)} 筆月資料"
                    f"（最新 {latest_m}：YoY={latest_entry['yoy']}% / MoM={latest_entry['mom']}%）"
                )
            except Exception as exc:
                failed_cpi.add(field)
                msg = f"FRED {field} ({series_id}) 抓取失敗：{exc}"
                errors.append(msg)
                print(f"[WARN] {msg}", file=sys.stderr)

        us_cpi = _merge_us_cpi_records(
            cutoff_month=cutoff_month,
            existing_cpi=existing_us_cpi,
            fetched_cpi=fetched_cpi,
            failed_series=failed_cpi,
        )

    payload: dict[str, Any] = {
        "updatedAt": now_tw.isoformat(timespec="seconds"),
        "sources": dict(SOURCES_META),
        "daily": daily,
        "twRateChanges": tw_rate_changes,
        "twBusinessSignal": tw_business_signal,
        "twGdpYoy": tw_gdp_yoy,
        "usCpi": us_cpi,
        "errors": errors,
    }
    write_output_json(output_path, payload)
    print(
        f"[done] 已寫入 {output_path}："
        f"daily={len(daily)} / twRateChanges={len(tw_rate_changes)} / "
        f"twBusinessSignal={len(tw_business_signal)} / twGdpYoy={len(tw_gdp_yoy)} / "
        f"usCpi={len(us_cpi)} / errors={len(errors)}"
    )
    return payload


def main() -> int:
    output_path = Path(os.environ.get("MACRO_JSON_PATH", str(DEFAULT_OUTPUT_PATH)))
    try:
        payload = run(output_path=output_path)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    has_any_data = any(
        bool(payload.get(k))
        for k in ("daily", "twRateChanges", "twBusinessSignal", "twGdpYoy", "usCpi")
    )
    if not has_any_data and payload.get("errors"):
        print("[ERROR] 所有資料源皆抓取失敗且無既有資料可保留", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
