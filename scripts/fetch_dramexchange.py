import json
import os
import re
from datetime import datetime, timezone, timedelta
import requests
from bs4 import BeautifulSoup

URL = "https://www.dramexchange.com/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

SKU_MAP = {
    # 晶粒現貨（DRAM Spot Price）
    "DDR5 16Gb (2Gx8) 4800/5600": ("DRAMEX_DDR5_16GB", "晶粒現貨", "USD"),
    "DDR5 16Gb (2Gx8) eTT": ("DRAMEX_DDR5_16GB_ETT", "晶粒現貨", "USD"),
    "DDR4 16Gb (2Gx8) 3200": ("DRAMEX_DDR4_16GB", "晶粒現貨", "USD"),
    "DDR4 16Gb (2Gx8) eTT": ("DRAMEX_DDR4_16GB_ETT", "晶粒現貨", "USD"),
    "DDR4 8Gb (1Gx8) 3200": ("DRAMEX_DDR4_8GB", "晶粒現貨", "USD"),
    "DDR4 8Gb (1Gx8) eTT": ("DRAMEX_DDR4_8GB_ETT", "晶粒現貨", "USD"),
    "DDR3 4Gb 512Mx8 1600/1866": ("DRAMEX_DDR3_4GB", "晶粒現貨", "USD"),
    # 模組報價（Module Spot Price）
    "DDR5 UDIMM 16GB 4800/5600": ("DRAMEX_DDR5_UDIMM_16GB", "模組報價", "USD"),
    "DDR5 RDIMM 32GB 4800/5600": ("DRAMEX_DDR5_RDIMM_32GB", "模組報價", "USD"),
    "DDR4 UDIMM 16GB 3200": ("DRAMEX_DDR4_UDIMM_16GB", "模組報價", "USD"),
    # 閃存現貨（Flash Spot Price）
    "SLC 2Gb 256MBx8": ("DRAMEX_NAND_SLC_2GB", "閃存現貨", "USD"),
    "SLC 1Gb 128MBx8": ("DRAMEX_NAND_SLC_1GB", "閃存現貨", "USD"),
    "MLC 64Gb 8GBx8": ("DRAMEX_NAND_MLC_64GB", "閃存現貨", "USD"),
    "MLC 32Gb 4GBx8": ("DRAMEX_NAND_MLC_32GB", "閃存現貨", "USD"),
    # 晶圓現貨（GDDR / Wafer Spot Price）
    "GDDR5 8Gb": ("DRAMEX_GDDR5_8GB", "晶圓現貨", "USD"),
    "GDDR6 8Gb": ("DRAMEX_GDDR6_8GB", "晶圓現貨", "USD"),
    "512Gb TLC": ("DRAMEX_WAFER_512GB_TLC", "晶圓現貨", "USD"),
    "256Gb TLC": ("DRAMEX_WAFER_256GB_TLC", "晶圓現貨", "USD"),
    "128Gb TLC": ("DRAMEX_WAFER_128GB_TLC", "晶圓現貨", "USD"),
    # 記憶卡（Memory Card Price）
    "MicroSD 16GB": ("DRAMEX_MICROSD_16GB", "記憶卡", "USD"),
    "MicroSD 32GB": ("DRAMEX_MICROSD_32GB", "記憶卡", "USD"),
    "MicroSD 64GB": ("DRAMEX_MICROSD_64GB", "記憶卡", "USD"),
    "MicroSD 128GB": ("DRAMEX_MICROSD_128GB", "記憶卡", "USD"),
}

def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()

def parse_float(s: str):
    cleaned = clean_text(s).replace(",", "").replace("%", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None

def main():
    os.makedirs("output", exist_ok=True)
    tw_now = datetime.now(timezone(timedelta(hours=8)))
    date_str = tw_now.strftime("%Y-%m-%d")

    resp = requests.get(URL, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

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

        if sess_avg is None:
            continue

        sku_code, category, unit = SKU_MAP[item_name]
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
            "date": date_str,
            "source": "dramexchange",
        })
        seen.add(item_name)

    if not items:
        raise RuntimeError("未比對到任何 SKU 報價列")

    output = {
        "source": "dramexchange",
        "url": URL,
        "fetchedAt": tw_now.strftime("%Y-%m-%d %H:%M:%S"),
        "date": date_str,
        "count": len(items),
        "items": items,
    }

    out_path = "output/dramexchange_latest.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"成功抓取 {len(items)} 筆報價，已輸出至 {out_path}")

if __name__ == "__main__":
    main()
