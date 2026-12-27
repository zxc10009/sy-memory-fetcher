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

# 對應你貼上的真實品項名稱（標準化後會自動去除多餘空白）
SKU_MAP = {
    # DRAM Spot Price
    "DDR5 16Gb (2Gx8) 4800/5600": ("DRAMEX_DDR5_16GB", "DRAM現貨"),
    "DDR5 16Gb (2Gx8) eTT": ("DRAMEX_DDR5_16GB_ETT", "DRAM現貨"),
    "DDR4 16Gb (2Gx8) 3200": ("DRAMEX_DDR4_16GB", "DRAM現貨"),
    "DDR4 16Gb (2Gx8) eTT": ("DRAMEX_DDR4_16GB_ETT", "DRAM現貨"),
    "DDR4 8Gb (1Gx8) 3200": ("DRAMEX_DDR4_8GB", "DRAM現貨"),
    "DDR4 8Gb (1Gx8) eTT": ("DRAMEX_DDR4_8GB_ETT", "DRAM現貨"),
    "DDR3 4Gb 512Mx8 1600/1866": ("DRAMEX_DDR3_4GB", "DRAM現貨"),
    # Module Spot Price
    "DDR5 UDIMM 16GB 4800/5600": ("DRAMEX_DDR5_UDIMM_16GB", "模組報價"),
    "DDR5 RDIMM 32GB 4800/5600": ("DRAMEX_DDR5_RDIMM_32GB", "模組報價"),
    "DDR4 UDIMM 16GB 3200": ("DRAMEX_DDR4_UDIMM_16GB", "模組報價"),
    # Flash Spot Price
    "SLC 2Gb 256MBx8": ("DRAMEX_NAND_SLC_2GB", "NAND現貨"),
    "SLC 1Gb 128MBx8": ("DRAMEX_NAND_SLC_1GB", "NAND現貨"),
    "MLC 64Gb 8GBx8": ("DRAMEX_NAND_MLC_64GB", "NAND現貨"),
    "MLC 32Gb 4GBx8": ("DRAMEX_NAND_MLC_32GB", "NAND現貨"),
    # GDDR Spot Price
    "GDDR5 8Gb": ("DRAMEX_GDDR5_8GB", "GDDR現貨"),
    "GDDR6 8Gb": ("DRAMEX_GDDR6_8GB", "GDDR現貨"),
    # Wafer Spot Price
    "512Gb TLC": ("DRAMEX_WAFER_512GB_TLC", "Wafer現貨"),
    "256Gb TLC": ("DRAMEX_WAFER_256GB_TLC", "Wafer現貨"),
    "128Gb TLC": ("DRAMEX_WAFER_128GB_TLC", "Wafer現貨"),
    # Memory Card Price
    "MicroSD 16GB": ("DRAMEX_MICROSD_16GB", "記憶卡報價"),
    "MicroSD 32GB": ("DRAMEX_MICROSD_32GB", "記憶卡報價"),
    "MicroSD 64GB": ("DRAMEX_MICROSD_64GB", "記憶卡報價"),
    "MicroSD 128GB": ("DRAMEX_MICROSD_128GB", "記憶卡報價"),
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
        if item_name not in SKU_MAP:
            continue
        if item_name in seen:
            continue

        high_val = parse_float(cols[1])
        low_val = parse_float(cols[2])
        sess_high = parse_float(cols[3])
        sess_low = parse_float(cols[4])
        sess_avg = parse_float(cols[5])
        change_pct = parse_float(cols[6])

        if sess_avg is None:
            continue

        sku_id, category = SKU_MAP[item_name]
        items.append({
            "id": sku_id,
            "name": item_name,
            "category": category,
            "high": high_val,
            "low": low_val,
            "sessionHigh": sess_high,
            "sessionLow": sess_low,
            "price": sess_avg,
            "changePct": change_pct,
        })
        seen.add(item_name)

    if not items:
        raise RuntimeError("未比對到任何 SKU 報價列")

    output = {
        "source": "DRAMeXchange",
        "url": URL,
        "fetchedAt": tw_now.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(items),
        "items": items,
    }

    out_path = "output/dramexchange_latest.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"成功抓取 {len(items)} 筆報價，已輸出至 {out_path}")

if __name__ == "__main__":
    main()
