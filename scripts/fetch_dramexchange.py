import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Union
import requests
from bs4 import BeautifulSoup

URL = "https://www.dramexchange.com/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
DEFAULT_MIN_EXPECTED_ITEMS = 18
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

# (sku_code, SY策略 category, unit, 對應的區塊前綴)
SKU_MAP = {
    # 晶粒現貨（DRAM Spot Price）
    "DDR5 16Gb (2Gx8) 4800/5600": ("DRAMEX_DDR5_16GB", "晶粒現貨", "USD", "DRAM Spot Price"),
    "DDR5 16Gb (2Gx8) eTT": ("DRAMEX_DDR5_16GB_ETT", "晶粒現貨", "USD", "DRAM Spot Price"),
    "DDR4 16Gb (2Gx8) 3200": ("DRAMEX_DDR4_16GB", "晶粒現貨", "USD", "DRAM Spot Price"),
    "DDR4 16Gb (2Gx8) eTT": ("DRAMEX_DDR4_16GB_ETT", "晶粒現貨", "USD", "DRAM Spot Price"),
    "DDR4 8Gb (1Gx8) 3200": ("DRAMEX_DDR4_8GB", "晶粒現貨", "USD", "DRAM Spot Price"),
    "DDR4 8Gb (1Gx8) eTT": ("DRAMEX_DDR4_8GB_ETT", "晶粒現貨", "USD", "DRAM Spot Price"),
    "DDR3 4Gb 512Mx8 1600/1866": ("DRAMEX_DDR3_4GB", "晶粒現貨", "USD", "DRAM Spot Price"),
    # 模組報價（Module Spot Price）
    "DDR5 UDIMM 16GB 4800/5600": ("DRAMEX_DDR5_UDIMM_16GB", "模組報價", "USD", "Module Spot Price"),
    "DDR5 RDIMM 32GB 4800/5600": ("DRAMEX_DDR5_RDIMM_32GB", "模組報價", "USD", "Module Spot Price"),
    "DDR4 UDIMM 16GB 3200": ("DRAMEX_DDR4_UDIMM_16GB", "模組報價", "USD", "Module Spot Price"),
    # 閃存現貨（Flash Spot Price）
    "SLC 2Gb 256MBx8": ("DRAMEX_NAND_SLC_2GB", "閃存現貨", "USD", "Flash Spot Price"),
    "SLC 1Gb 128MBx8": ("DRAMEX_NAND_SLC_1GB", "閃存現貨", "USD", "Flash Spot Price"),
    "MLC 64Gb 8GBx8": ("DRAMEX_NAND_MLC_64GB", "閃存現貨", "USD", "Flash Spot Price"),
    "MLC 32Gb 4GBx8": ("DRAMEX_NAND_MLC_32GB", "閃存現貨", "USD", "Flash Spot Price"),
    # 晶圓現貨（GDDR / Wafer Spot Price）
    "GDDR5 8Gb": ("DRAMEX_GDDR5_8GB", "晶圓現貨", "USD", "GDDR Spot Price"),
    "GDDR6 8Gb": ("DRAMEX_GDDR6_8GB", "晶圓現貨", "USD", "GDDR Spot Price"),
    "512Gb TLC": ("DRAMEX_WAFER_512GB_TLC", "晶圓現貨", "USD", "Wafer Spot Price"),
    "256Gb TLC": ("DRAMEX_WAFER_256GB_TLC", "晶圓現貨", "USD", "Wafer Spot Price"),
    "128Gb TLC": ("DRAMEX_WAFER_128GB_TLC", "晶圓現貨", "USD", "Wafer Spot Price"),
    # 記憶卡（Memory Card Price）
    "MicroSD 16GB": ("DRAMEX_MICROSD_16GB", "記憶卡", "USD", "Memory Card Price"),
    "MicroSD 32GB": ("DRAMEX_MICROSD_32GB", "記憶卡", "USD", "Memory Card Price"),
    "MicroSD 64GB": ("DRAMEX_MICROSD_64GB", "記憶卡", "USD", "Memory Card Price"),
    "MicroSD 128GB": ("DRAMEX_MICROSD_128GB", "記憶卡", "USD", "Memory Card Price"),
}

SECTION_LABELS = [
    "DRAM Spot Price",
    "Module Spot Price",
    "Flash Spot Price",
    "GDDR Spot Price",
    "LPDDR Spot Price",
    "Wafer Spot Price",
    "eMMC Spot Price",
    "Memory Card Price",
]


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_float(s: str) -> Optional[float]:
    cleaned = clean_text(s).replace(",", "").replace("%", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_last_update_date(text: str, ref_date: Union[datetime, int]) -> Optional[str]:
    # 支援如 "Last Update: Dec.24 2026 18:10 (GMT+8)" 或 "Last Update:Dec.14 2026 14:40"
    m = re.search(
        r"Last\s*Update\s*:?\s*([A-Za-z]+)\.?\s*(\d{1,2})(?:,?\s*(\d{4}))?",
        text,
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    month = MONTH_MAP.get(m.group(1).lower())
    if not month:
        return None
    day = int(m.group(2))

    ref_dt = ref_date if isinstance(ref_date, datetime) else None
    ref_year = ref_dt.year if ref_dt else int(ref_date)
    explicit_year = m.group(3)
    year = int(explicit_year) if explicit_year else ref_year

    try:
        parsed_dt = datetime(year, month, day)
    except ValueError:
        return None

    # 若網頁未附年份且解析日期落在未來超過 7 天（如 1 月初顯示去年 12 月報價），自動退回前一年
    if not explicit_year and ref_dt is not None:
        if parsed_dt.date() > (ref_dt.date() + timedelta(days=7)):
            try:
                parsed_dt = datetime(year - 1, month, day)
            except ValueError:
                return None

    return parsed_dt.strftime("%Y-%m-%d")


def extract_section_dates(soup: BeautifulSoup, ref_date: Union[datetime, int]) -> dict:
    section_dates = {}
    # 優先從包含各區塊標題與 Last Update 的文字節點／容器擷取
    candidates = []
    for el in soup.find_all(["div", "td", "table", "section", "p", "span"]):
        txt = clean_text(el.get_text(" ", strip=True))
        if "last update" in txt.lower() and len(txt) < 2500:
            candidates.append(txt)

    for label in SECTION_LABELS:
        pattern = re.compile(
            rf"{re.escape(label)}.{{0,120}}?Last\s*Update\s*:?\s*([A-Za-z]+\.?\s*\d{{1,2}}(?:,?\s*\d{{4}})?)",
            flags=re.IGNORECASE,
        )
        for txt in candidates:
            m = pattern.search(txt)
            if m:
                parsed = parse_last_update_date(f"Last Update: {m.group(1)}", ref_date)
                if parsed:
                    section_dates[label] = parsed
                    break
    return section_dates


def fetch_html(url: str = URL, retries: int = 3, timeout: int = 25, backoff: float = 2.0) -> str:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            if resp.status_code in RETRYABLE_STATUS_CODES:
                raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            resp.raise_for_status()
            if len(resp.text.strip()) < 500:
                raise RuntimeError(f"目標網頁回應內容異常過短 ({len(resp.text)} bytes)")
            return resp.text
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                sleep_sec = backoff * attempt
                print(f"抓取失敗 (第 {attempt}/{retries} 次)：{exc}，{sleep_sec:.1f} 秒後重試...")
                time.sleep(sleep_sec)
    raise RuntimeError(f"連續 {retries} 次抓取 DRAMeXchange 失敗：{last_err}") from last_err


def parse_snapshot(html: str, tw_now: datetime, min_expected_items: int = DEFAULT_MIN_EXPECTED_ITEMS) -> dict:
    fallback_date = tw_now.strftime("%Y-%m-%d")
    soup = BeautifulSoup(html, "html.parser")
    section_dates = extract_section_dates(soup, tw_now)

    items = []
    seen = set()

    for tr in soup.select("tr"):
        cols = [clean_text(c.get_text(" ", strip=True)) for c in tr.find_all("td")]
        if len(cols) < 7:
            continue

        item_name = cols[0]
        if item_name not in SKU_MAP or item_name in seen:
            continue

        high_val = parse_float(cols[1])
        low_val = parse_float(cols[2])
        sess_high = parse_float(cols[3])
        sess_low = parse_float(cols[4])
        sess_avg = parse_float(cols[5])
        change_pct = parse_float(cols[6])

        if sess_avg is None or sess_avg <= 0:
            continue
        if (high_val is not None and high_val < 0) or (low_val is not None and low_val < 0):
            continue

        sku_code, category, unit, section_label = SKU_MAP[item_name]
        item_date = section_dates.get(section_label) or fallback_date

        items.append({
            "sku": sku_code,
            "label": item_name,
            "category": category,
            "unit": unit,
            "avg": sess_avg,
            "high": high_val,
            "low": low_val,
            "sessionHigh": sess_high,
            "sessionLow": sess_low,
            "changePct": change_pct,
            "date": item_date,
            "source": "dramexchange",
        })
        seen.add(item_name)

    if len(items) < min_expected_items:
        missing = [name for name in SKU_MAP if name not in seen]
        raise RuntimeError(
            f"抓取筆數不足：僅取得 {len(items)} 筆（最低門檻 {min_expected_items} 筆），"
            f"已保留舊資料不覆寫。缺漏 SKU ({len(missing)}): {missing[:10]}"
        )

    if len(items) < len(SKU_MAP):
        missing = [name for name in SKU_MAP if name not in seen]
        print(f"⚠️ 警告：本次取得 {len(items)}/{len(SKU_MAP)} 筆報價，缺漏項目：{missing}")

    unique_dates = sorted({it["date"] for it in items})
    return {
        "source": "dramexchange",
        "url": URL,
        "fetchedAt": tw_now.strftime("%Y-%m-%d %H:%M:%S"),
        "date": unique_dates[-1] if unique_dates else fallback_date,
        "sectionDates": section_dates,
        "count": len(items),
        "items": items,
    }


def write_json_atomic(out_path: str, payload: dict) -> None:
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{out_path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        # 讀回驗證 JSON 結構完整後再原子取代正式檔
        with open(tmp_path, "r", encoding="utf-8") as f:
            verified = json.load(f)
        if not isinstance(verified.get("items"), list) or len(verified["items"]) != payload["count"]:
            raise RuntimeError("暫存 JSON 驗證失敗，取消取代舊檔")
        os.replace(tmp_path, out_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def main():
    out_path = os.environ.get("DRAMEX_JSON_PATH", "output/dramexchange_latest.json")
    min_expected = int(os.environ.get("MIN_EXPECTED_ITEMS", str(DEFAULT_MIN_EXPECTED_ITEMS)))
    tw_now = datetime.now(timezone(timedelta(hours=8)))

    html = fetch_html(URL)
    output = parse_snapshot(html, tw_now, min_expected_items=min_expected)
    write_json_atomic(out_path, output)

    print(
        f"成功抓取 {output['count']} 筆報價，區塊日期：{output['sectionDates']}，"
        f"已原子寫入 {out_path}"
    )


if __name__ == "__main__":
    main()
