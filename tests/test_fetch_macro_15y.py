import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import fetch_macro_15y as fm


class TestFetchMacro15Y(unittest.TestCase):
    def test_score_to_light_bands(self):
        self.assertEqual(fm.score_to_light(45), "紅")
        self.assertEqual(fm.score_to_light(38), "紅")
        self.assertEqual(fm.score_to_light(37), "黃紅")
        self.assertEqual(fm.score_to_light(32), "黃紅")
        self.assertEqual(fm.score_to_light(31), "綠")
        self.assertEqual(fm.score_to_light(23), "綠")
        self.assertEqual(fm.score_to_light(22), "黃藍")
        self.assertEqual(fm.score_to_light(17), "黃藍")
        self.assertEqual(fm.score_to_light(16), "藍")
        self.assertEqual(fm.score_to_light(9), "藍")
        with self.assertRaises(ValueError):
            fm.score_to_light(8)
        with self.assertRaises(ValueError):
            fm.score_to_light(46)

    def test_parse_fred_csv(self):
        csv_text = "\n".join(
            [
                "observation_date,DCOILWTICO",
                "2010-12-31,91.38",
                "2026-12-28,82.42",
                "2026-12-29,.",
                "2026-12-30,",
                "2026-12-31,80.90",
            ]
        )
        parsed = fm.parse_fred_csv(csv_text, cutoff_iso="2012-01-01")
        self.assertEqual(
            parsed,
            {
                "2026-12-28": 82.42,
                "2026-12-31": 80.90,
            },
        )

    def test_parse_cbc_discount_rate_html(self):
        html = """
        <table>
          <tr><th>調整日期</th><th>重貼現率</th></tr>
          <tr><td>2026/12/18</td><td>2.125</td></tr>
          <tr><td>2024/3/22</td><td>2</td></tr>
          <tr><td>2011/7/1</td><td>1.875</td></tr>
          <tr><td>2009/2/19</td><td>1.25</td></tr>
        </table>
        """
        result = fm.parse_cbc_discount_rate_html(html, cutoff_iso="2012-01-01")
        self.assertEqual(
            result,
            [
                {"date": "2011-07-01", "rate": 1.875},
                {"date": "2024-03-22", "rate": 2.0},
                {"date": "2026-12-18", "rate": 2.125},
            ],
        )

    def test_parse_ndc_business_signal_csv(self):
        csv_text = "\n".join(
            [
                '"Date","景氣對策信號綜合分數","景氣對策信號"',
                "201112,18,黃藍",
                "202610,40,紅",
                "202611,34,黃紅",
                "202612,,",
            ]
        )
        result = fm.parse_ndc_business_signal_csv(csv_text, cutoff_month="2012-01")
        self.assertEqual(
            result,
            [
                {"month": "2026-10", "score": 40, "light": "紅"},
                {"month": "2026-11", "score": 34, "light": "黃紅"},
            ],
        )

    def test_parse_dgbas_gdp_yoy(self):
        payload = {
            "data": {
                "structure": {
                    "dimensions": {
                        "observation": [
                            {
                                "values": [
                                    {"id": "2025-Q3"},
                                    {"id": "2026-Q3"},
                                    {"id": "2026-Q4"},
                                ]
                            }
                        ]
                    }
                },
                "dataSets": [
                    {
                        "series": {
                            "0:0": {
                                "observations": {
                                    "0": [6566310],
                                    "1": [7511169],
                                    "2": [0],
                                }
                            }
                        }
                    }
                ],
            }
        }
        result = fm.parse_dgbas_gdp_yoy(payload, cutoff_quarter="2026-Q1")
        self.assertEqual(result, [{"quarter": "2026-Q3", "yoy": 14.39}])

    def test_parse_yahoo_chart_dxy_and_usdtwd(self):
        # 2026-12-26 is Saturday (weekend), 2026-12-31 is Thursday
        ts_thu = int(fm.datetime(2026, 12, 31, 0, 0, tzinfo=fm.timezone.utc).timestamp())
        ts_sat = int(fm.datetime(2026, 12, 26, 0, 0, tzinfo=fm.timezone.utc).timestamp())
        payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": [ts_sat, ts_thu],
                        "indicators": {"quote": [{"close": [31.5, 32.7854]}]},
                    }
                ]
            }
        }
        twd = fm.parse_yahoo_chart(
            payload,
            cutoff_iso="2012-01-01",
            min_val=20.0,
            max_val=45.0,
            decimals=3,
            filter_weekends=True,
        )
        self.assertEqual(twd, {"2026-12-31": 32.785})

        dxy_payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": [ts_sat, ts_thu],
                        "indicators": {"quote": [{"close": [150.0, 108.424]}]},
                    }
                ]
            }
        }
        dxy = fm.parse_yahoo_chart(
            dxy_payload,
            cutoff_iso="2012-01-01",
            min_val=60.0,
            max_val=140.0,
            decimals=2,
            filter_weekends=False,
        )
        self.assertEqual(dxy, {"2026-12-31": 108.42})

    def test_parse_yahoo_chart_copper_gold_and_silver(self):
        # 2026-12-26 is Saturday (weekend), 2026-12-30 is Wednesday, 2026-12-31 is Thursday
        ts_sat = int(fm.datetime(2026, 12, 26, 0, 0, tzinfo=fm.timezone.utc).timestamp())
        ts_wed = int(fm.datetime(2026, 12, 30, 0, 0, tzinfo=fm.timezone.utc).timestamp())
        ts_thu = int(fm.datetime(2026, 12, 31, 0, 0, tzinfo=fm.timezone.utc).timestamp())

        copper_payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": [ts_sat, ts_wed, ts_thu],
                        "indicators": {"quote": [{"close": [4.0, 16.0, 4.1854]}]},
                    }
                ]
            }
        }
        copper = fm.parse_yahoo_chart(
            copper_payload,
            cutoff_iso="2012-01-01",
            min_val=fm.COPPER_MIN,
            max_val=fm.COPPER_MAX,
            decimals=fm.COPPER_DECIMALS,
            filter_weekends=True,
        )
        self.assertEqual(copper, {"2026-12-31": 4.185})

        gold_payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": [ts_sat, ts_wed, ts_thu],
                        "indicators": {"quote": [{"close": [2600.0, 500.0, 2641.24]}]},
                    }
                ]
            }
        }
        gold = fm.parse_yahoo_chart(
            gold_payload,
            cutoff_iso="2012-01-01",
            min_val=fm.GOLD_MIN,
            max_val=fm.GOLD_MAX,
            decimals=fm.GOLD_DECIMALS,
            filter_weekends=True,
        )
        self.assertEqual(gold, {"2026-12-31": 2641.2})

        silver_payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": [ts_sat, ts_wed, ts_thu],
                        "indicators": {"quote": [{"close": [30.0, 250.0, 29.854]}]},
                    }
                ]
            }
        }
        silver = fm.parse_yahoo_chart(
            silver_payload,
            cutoff_iso="2012-01-01",
            min_val=fm.SILVER_MIN,
            max_val=fm.SILVER_MAX,
            decimals=fm.SILVER_DECIMALS,
            filter_weekends=True,
        )
        self.assertEqual(silver, {"2026-12-31": 29.85})

    def test_usdtwd_fallback_to_fred_dextaus(self):
        with (
            patch.object(fm, "fetch_yahoo_daily_series", side_effect=RuntimeError("YF down")),
            patch.object(
                fm,
                "fetch_fred_series",
                return_value={
                    "2026-12-26": 32.0,  # Saturday -> filtered
                    "2026-12-30": 15.0,  # out of range -> filtered
                    "2026-12-31": 32.7854,
                },
            ),
        ):
            data, src = fm.fetch_usd_twd_with_fallback(None, "2012-01-01", 1800000000)
        self.assertEqual(src, "FRED/DEXTAUS")
        self.assertEqual(data, {"2026-12-31": 32.785})

    def test_compute_cpi_yoy(self):
        index = {
            "2011-11-01": 226.23,
            "2012-11-01": 230.22,
            "2025-11-01": 315.49,
            "2025-12-01": 316.00,
            "2026-01-01": 317.00,
            "2026-10-01": 323.39,
            "2026-11-01": 324.17,
        }
        yoy = fm.compute_cpi_yoy(index, cutoff_month="2012-01")
        self.assertEqual(yoy, {"2012-11": 1.76, "2026-11": 2.75})

        changes = fm.compute_cpi_changes(index, cutoff_month="2012-01")
        # 2012-11 has no 2012-10 -> mom must be None
        self.assertEqual(changes["2012-11"], {"yoy": 1.76, "mom": None})
        # Year boundary 2026-01 uses 2025-12
        self.assertEqual(changes["2026-01"], {"yoy": None, "mom": 0.32})
        # Normal consecutive month 2026-11 uses 2026-10
        self.assertEqual(changes["2026-11"], {"yoy": 2.75, "mom": 0.24})

    def test_fault_isolation_preserves_existing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "macro_15y.json"
            existing = {
                "updatedAt": "2026-12-31T08:00:00+08:00",
                "sources": {"us": "FRED / Yahoo Finance", "tw": "CBC / NDC / DGBAS"},
                "daily": [
                    {
                        "date": "2026-12-30",
                        "wti": 71.0,
                        "brent": 75.0,
                        "us2y": 4.2,
                        "us10y": 4.5,
                        "fedRate": 4.25,
                        "dxy": 107.1,
                        "usdTwd": 32.99,
                        "copper": 4.185,
                        "gold": 2641.2,
                        "silver": 29.85,
                    }
                ],
                "twRateChanges": [{"date": "2026-12-18", "rate": 2.125}],
                "twBusinessSignal": [{"month": "2026-11", "score": 39, "light": "紅"}],
                "twGdpYoy": [{"quarter": "2026-Q3", "yoy": 14.39}],
                "usCpi": [
                    {
                        "month": "2026-11",
                        "cpiYoy": 2.75,
                        "coreCpiYoy": 3.31,
                        "cpiMom": 0.24,
                        "coreCpiMom": 0.31,
                    }
                ],
                "errors": [],
            }
            out_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")

            def fake_fred(_session, series_id, cutoff_iso):
                if series_id == "DCOILWTICO":
                    return {"2026-12-30": 72.5}
                if series_id == "CPIAUCSL":
                    return {"2025-11-01": 100.0, "2026-10-01": 102.5, "2026-11-01": 103.0}
                raise RuntimeError(f"simulated outage for {series_id}")

            with (
                patch.object(fm, "fetch_fred_series", side_effect=fake_fred),
                patch.object(fm, "fetch_yahoo_daily_series", side_effect=RuntimeError("YF down")),
                patch.object(fm, "fetch_usd_twd_with_fallback", side_effect=RuntimeError("TWD down")),
                patch.object(fm, "fetch_cbc_discount_rates", side_effect=RuntimeError("CBC down")),
                patch.object(fm, "fetch_ndc_business_signal", return_value=[{"month": "2026-12", "score": 38, "light": "紅"}]),
                patch.object(fm, "fetch_dgbas_gdp_yoy", side_effect=RuntimeError("DGBAS down")),
            ):
                result = fm.run(output_path=out_path)

            # wti updated, other daily fields preserved
            self.assertEqual(result["daily"][0]["wti"], 72.5)
            self.assertEqual(result["daily"][0]["brent"], 75.0)
            self.assertEqual(result["daily"][0]["fedRate"], 4.25)
            self.assertEqual(result["daily"][0]["dxy"], 107.1)
            self.assertEqual(result["daily"][0]["usdTwd"], 32.99)
            self.assertEqual(result["daily"][0]["copper"], 4.185)
            self.assertEqual(result["daily"][0]["gold"], 2641.2)
            self.assertEqual(result["daily"][0]["silver"], 29.85)
            # CBC & DGBAS preserved old values
            self.assertEqual(result["twRateChanges"], existing["twRateChanges"])
            self.assertEqual(result["twGdpYoy"], existing["twGdpYoy"])
            # NDC updated to fresh value
            self.assertEqual(result["twBusinessSignal"], [{"month": "2026-12", "score": 38, "light": "紅"}])
            # usCpi: cpiYoy/cpiMom updated, coreCpiYoy/coreCpiMom preserved
            self.assertEqual(
                result["usCpi"],
                [
                    {
                        "month": "2026-11",
                        "cpiYoy": 3.0,
                        "coreCpiYoy": 3.31,
                        "cpiMom": 0.49,
                        "coreCpiMom": 0.31,
                    }
                ],
            )
            # errors recorded
            self.assertGreaterEqual(len(result["errors"]), 9)
            self.assertTrue(any("CBC" in e for e in result["errors"]))
            self.assertTrue(any("DGBAS" in e for e in result["errors"]))
            self.assertTrue(any("CPILFESL" in e for e in result["errors"]))


if __name__ == "__main__":
    unittest.main()
