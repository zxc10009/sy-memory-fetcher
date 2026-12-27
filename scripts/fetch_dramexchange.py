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

def main():
    os.makedirs("output", exist_ok=True)
    tw_now = datetime.now(timezone(timedelta(hours=8)))
    diag = {
        "fetchedAt": tw_now.strftime("%Y-%m-%d %H:%M:%S"),
        "status": None,
        "title": None,
        "rowCount": 0,
        "sampleRows": [],
        "error": None,
    }
    try:
        resp = requests.get(URL, headers=HEADERS, timeout=25)
        diag["status"] = resp.status_code
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        diag["title"] = (soup.title.string or "").strip() if soup.title else ""

        rows = soup.select("tr")
        diag["rowCount"] = len(rows)
        for tr in rows[:15]:
            cols = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)).strip() for c in tr.find_all(["td", "th"])]
            if cols:
                diag["sampleRows"].append(cols[:8])
    except Exception as e:
        diag["error"] = repr(e)

    with open("output/dramexchange_diag.json", "w", encoding="utf-8") as f:
        json.dump(diag, f, ensure_ascii=False, indent=2)

    print(json.dumps({k: v for k, v in diag.items() if k != "sampleRows"}, ensure_ascii=False))
    if diag["error"] or diag["rowCount"] == 0:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
