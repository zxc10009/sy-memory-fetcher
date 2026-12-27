import json
import os
import re
from datetime import datetime, timezone, timedelta
import requests
from bs4 import BeautifulSoup

URL = "https://www.dramexchange.com/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

SKU_MAP = {
    "DDR5 16Gb (2Gx8) 4800/5600": ("DRAMEX_DDR5_16GB_SPOT", "晶粒現貨"),
    "DDR5 16Gb (2Gx8) eTT": ("DRAMEX_DDR5_16GB_ETT", "晶粒現貨"),
    "DDR4 16Gb (2Gx8) 3200": ("DRAMEX_DDR4_16GB_SPOT", "晶粒現貨"),
    "DDR4 16Gb (2Gx8) eTT": ("DRAMEX_DDR4_16GB_ETT", "晶粒現貨"),
    "DDR4 8Gb (1Gx8) 3200": ("DRAMEX_DDR4_8GB_SPOT", "晶粒現貨"),
    "DDR4 8Gb (1Gx8) eTT": ("DRAMEX_DDR4_8GB_ETT", "晶粒現貨"),
    "DDR3 4Gb 512Mx8 1600/1866": ("DRAMEX_DDR3_4GB_SPOT", "晶粒現貨"),
    "DDR5 UDIMM 16GB 4800/5600": ("DRAMEX_DDR5_UDIMM_16GB", "模組報價"),
    "DDR5 RDIMM 32GB 4800/5600": ("DRAMEX_DDR5_RDIMM_32GB", "模組報價"),
    "DDR4 UDIMM 16GB 3200": ("DRAMEX_DDR4_UDIMM_16GB", "模組報價"),
    "SLC 2Gb 256MBx8": ("DRAMEX_SLC_2GB", "閃存現貨"),
    "SLC 1Gb 128MBx8": ("DRAMEX_SLC_1GB", "閃存現貨"),
    "MLC 64Gb 8GBx8": ("DRAMEX_MLC_64GB", "閃存現貨"),
    "MLC 32Gb 4GBx8": ("DRAMEX_MLC_32GB", "閃存現貨"),
    "512Gb TLC": ("DRAMEX_WAFER_512GB_TLC", "晶圓現貨"),
    "256Gb TLC": ("DRAMEX_WAFER_256GB_TLC", "晶圓現貨"),
    "128Gb TLC": ("DRAMEX_WAFER_128GB_TLC", "晶圓現貨"),
    "MicroSD 16GB": ("DRAMEX_MICROSD_16GB", "記憶卡"),
    "MicroSD 32GB": ("DRAMEX_MICROSD_32GB", "記憶卡"),
    "MicroSD 64GB": ("DRAMEX_MICROSD_64GB", "記憶卡"),
    "MicroSD 128GB": ("DRAMEX_MICROSD_128GB", "記憶卡"),
}

def main():
    resp = requests.get(URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    tw_now = datetime.now(timezone(timedelta(hours=8)))
    today_str = tw_now.strftime("%Y-%m-%d")

    items = []
    for tr in soup.select("tr"):
        cols = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cols) < 6:
            continue
        name = re.sub(r"\s+", " ", cols[0]).strip()
        if name not in SKU_MAP:
            continue
        try:
            avg_val = float(cols[-2].replace(",", ""))
            chg_str = cols[-1].replace("%", "").replace("+", "").strip()
            chg_val = float(chg_str) if chg_str not in ("", "-", "--") else 0.0
        except ValueError:
            continue

        sku, category = SKU_MAP[name]
        items.append({
            "sku": sku,
            "label": name,
            "category": category,
            "unit": "USD",
            "avg": avg_val,
            "changePct": chg_val,
            "source": "dramexchange",
            "stale": False,
            "date": today_str
        })

    if not items:
        raise RuntimeError("未抓到任何報價列，可能網頁結構變更或被阻擋")

    os.makedirs("output", exist_ok=True)
    with open("output/dramexchange_latest.json", "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    print(f"成功輸出 {len(items)} 筆報價")

if __name__ == "__main__":
    main()
