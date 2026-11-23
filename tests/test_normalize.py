import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.normalize import (  # noqa: E402
    compute_curtailment_proxy,
    compute_grid_stress,
    finalize,
    hour_timestamp,
    ingest_admie_table,
    ingest_admie_wide,
    ingest_entsoe_flow,
    henex_hourly_aggregate,
    merge_hourly_records,
    mtu_timestamp,
    new_record,
    resolve_date,
)
from src.alerts import evaluate_record  # noqa: E402
from datetime import date, timedelta  # noqa: E402


class TestNormalize(unittest.TestCase):
    def test_hour_timestamp_athens_default(self):
        # ADMIE/HEnEx publish local Athens time; winter EET = UTC+2
        self.assertEqual(hour_timestamp("2026-11-18", 1), "2026-11-17T22:00:00Z")
        self.assertEqual(hour_timestamp("2026-11-18", 24), "2026-11-18T21:00:00Z")
        # summer EEST = UTC+3
        self.assertEqual(hour_timestamp("2026-06-15", 1), "2026-06-14T21:00:00Z")
        # explicit UTC stays UTC
        self.assertEqual(hour_timestamp("2026-11-18", 1, "UTC"), "2026-11-18T00:00:00Z")

    def test_hour_timestamp_dst_spring_23h(self):
        # 2026-03-29: clocks jump 03:00 EET -> 04:00 EEST; day has 23 local hours
        self.assertEqual(hour_timestamp("2026-03-29", 1), "2026-03-28T22:00:00Z")
        self.assertEqual(hour_timestamp("2026-03-29", 3), "2026-03-29T00:00:00Z")
        self.assertEqual(hour_timestamp("2026-03-29", 4), "2026-03-29T01:00:00Z")
        self.assertEqual(hour_timestamp("2026-03-29", 23), "2026-03-29T20:00:00Z")

    def test_hour_timestamp_dst_autumn_25h(self):
        # 2026-10-25: clocks fall back; day has 25 local hours
        self.assertEqual(hour_timestamp("2026-10-25", 1), "2026-10-24T21:00:00Z")
        self.assertEqual(hour_timestamp("2026-10-25", 25), "2026-10-25T21:00:00Z")

    def test_mtu_timestamp(self):
        self.assertEqual(mtu_timestamp("2026-11-17", 1), "2026-11-16T22:00:00Z")
        self.assertEqual(mtu_timestamp("2026-11-17", 5), "2026-11-16T23:00:00Z")
        self.assertEqual(mtu_timestamp("2026-11-17", 96), "2026-11-17T21:45:00Z")
        # DST autumn: MTU 97 would be the 25th hour; 96 MTUs of a 25h day end 21:45Z
        self.assertEqual(mtu_timestamp("2026-10-25", 96), "2026-10-25T20:45:00Z")

    def test_henex_hourly_aggregate(self):
        # 15-minute MTU rows like the real EL-DAM_Results sheet (local Athens time)
        rows = [
            {"DELIVERY_MTU": "2026-11-17 13:00:00", "MCP": 40.0, "TOTAL_TRADES": 100.0},
            {"DELIVERY_MTU": "2026-11-17 13:15:00", "MCP": 44.0, "TOTAL_TRADES": 120.0},
            {"DELIVERY_MTU": "2026-11-17 14:00:00", "MCP": 50.0, "TOTAL_TRADES": 90.0},
        ]
        recs = henex_hourly_aggregate(rows, "2026-11-17", "https://www.enexgroup.gr/x.xlsx")
        self.assertEqual(len(recs), 2)
        # 13:00 Athens (EET, UTC+2) = 11:00 UTC
        self.assertEqual(recs[0]["timestamp"], "2026-11-17T11:00:00Z")
        self.assertAlmostEqual(recs[0]["pricing"]["henexMCP_EUR_MWh"], 42.0)
        self.assertAlmostEqual(recs[0]["pricing"]["henexMinMCP_EUR_MWh"], 40.0)
        self.assertEqual(recs[0]["pricing"]["henexNegativeMTUCount"], 0)
        self.assertAlmostEqual(recs[0]["henexVolumeMWh"], 220.0)
        self.assertIn("HEnEx", recs[0]["sources"])

    def test_henex_negative_quarter_not_hidden(self):
        rows = [
            {"DELIVERY_MTU": "2026-11-17 13:00:00", "MCP": -10.0},
            {"DELIVERY_MTU": "2026-11-17 13:15:00", "MCP": 5.0},
            {"DELIVERY_MTU": "2026-11-17 13:30:00", "MCP": 8.0},
            {"DELIVERY_MTU": "2026-11-17 13:45:00", "MCP": 12.0},
        ]
        recs = henex_hourly_aggregate(rows, "2026-11-17", "u")
        self.assertEqual(len(recs), 1)
        self.assertAlmostEqual(recs[0]["pricing"]["henexMCP_EUR_MWh"], 3.75)
        self.assertAlmostEqual(recs[0]["pricing"]["henexMinMCP_EUR_MWh"], -10.0)
        self.assertEqual(recs[0]["pricing"]["henexNegativeMTUCount"], 1)

    def test_admie_wide_ingestion(self):
        # ADMIE wide .xls layout: label row, 'Date' header row with hours 1..25, data rows
        rows = [
            [None, "NET LOAD WITHOUT CRETE (MWh)"] + [None] * 24,
            ["Date"] + list(range(1, 26)),
            ["17-11-2026", 4196, 3887] + [None] * 23,
        ]
        records = {}
        n = ingest_admie_wide(rows, "RealTimeSCADASystemLoad", "https://www.admie.gr/f.xls", records)
        self.assertEqual(n, 2)
        rec = records["2026-11-16T22:00:00Z"]  # hour 1 local = 22:00Z previous day (EET)
        self.assertEqual(rec["load"]["actualMW"], 4196.0)
        self.assertEqual(records["2026-11-16T23:00:00Z"]["load"]["actualMW"], 3887.0)
        self.assertIn("ADMIE", rec["sources"])

    def test_admie_wide_imports_exports(self):
        rows = [
            [None, "ALBANIA REALTIME NET (MWh)"] + [None] * 24,
            ["Date"] + list(range(1, 26)),
            ["17-11-2026", -180] + [None] * 24,
            [None, "FYROM REALTIME NET (MWh)"] + [None] * 24,
            ["Date"] + list(range(1, 26)),
            ["17-11-2026", -519] + [None] * 24,
            [None, "BULGARIA REALTIME NET (MWh)"] + [None] * 24,
            ["Date"] + list(range(1, 26)),
            ["17-11-2026", 456] + [None] * 24,
        ]
        records = {}
        n = ingest_admie_table(rows, "RealTimeSCADAImportsExports", "https://www.admie.gr/g.xls", records)
        self.assertEqual(n, 3)
        rec = records["2026-11-16T22:00:00Z"]
        self.assertEqual(rec["crossBorderFlowsMW"]["AL_GR"], -180.0)
        self.assertEqual(rec["crossBorderFlowsMW"]["MK_GR"], -519.0)  # FYROM -> MK_GR
        self.assertEqual(rec["crossBorderFlowsMW"]["BG_GR"], 456.0)

    def test_admie_mtu_layout(self):
        # ISP forecast .xlsx: MTU header row (1..4 here), data row with date in col 3
        rows = [
            [None, None, None, None, 1, 2, 3, 4],
            ["RES forecast", "RES forecast", None, "2026-11-17", 100, 200, 300, 400],
        ]
        records = {}
        n = ingest_admie_table(rows, "ISP1DayAheadRESForecast", "https://www.admie.gr/h.xlsx", records)
        self.assertEqual(n, 4)
        self.assertEqual(records["2026-11-16T22:00:00Z"]["renewables"]["resTotalForecastMW"], 100.0)
        self.assertEqual(records["2026-11-16T22:45:00Z"]["renewables"]["resTotalForecastMW"], 400.0)
        self.assertEqual(records["2026-11-16T22:00:00Z"]["resolution"], "PT15M")

    def test_mtu_records_downsampled_to_hourly_on_merge(self):
        rows = [
            [None, None, None, None, 1, 2, 3, 4],
            ["RES forecast", "RES forecast", None, "2026-11-17", 100, 200, 300, 400],
        ]
        records = {}
        ingest_admie_table(rows, "ISP1DayAheadRESForecast", "u", records)
        merged = merge_hourly_records(list(records.values()))
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["resolution"], "1H")
        self.assertAlmostEqual(merged[0]["renewables"]["resTotalForecastMW"], 250.0)

    def test_solar_wind_labels(self):
        rows = [
            [None, "SOLAR PV PRODUCTION (MW)"] + [None] * 24,
            ["Date"] + list(range(1, 26)),
            ["17-11-2026", 500] + [None] * 24,
            [None, "WIND PRODUCTION (MW)"] + [None] * 24,
            ["Date"] + list(range(1, 26)),
            ["17-11-2026", 300] + [None] * 24,
        ]
        records = {}
        ingest_admie_table(rows, "SystemRealizationSCADA", "u", records)
        rec = records["2026-11-16T22:00:00Z"]
        self.assertEqual(rec["renewables"]["solarActualMW"], 500.0)
        self.assertEqual(rec["renewables"]["windActualMW"], 300.0)

    def test_local_day_hours_and_padding_column(self):
        from src.normalize import local_day_hours
        self.assertEqual(local_day_hours("2026-11-17"), 24)
        self.assertEqual(local_day_hours("2026-03-29"), 23)
        self.assertEqual(local_day_hours("2026-10-25"), 25)
        # real ADMIE files have a 25th column = 0 on normal days: must be skipped
        rows = [
            [None, "REAL TIME RES (MWh)"] + [None] * 24,
            ["Date"] + list(range(1, 26)),
            ["17-11-2026", 2617] + [None] * 23 + [0.0],
        ]
        records = {}
        n = ingest_admie_wide(rows, "RealTimeSCADARES", "u", records)
        self.assertEqual(n, 1)
        self.assertNotIn("2026-11-17T22:00:00Z", records)  # phantom hour 25 = next day 22:00Z
        # but on the 25-hour autumn DST day the 25th column is real data
        rows[2][0] = "25-10-2026"
        records = {}
        n = ingest_admie_wide(rows, "RealTimeSCADARES", "u", records)
        self.assertEqual(n, 2)
        self.assertIn("2026-10-25T21:00:00Z", records)  # hour 25 local = 21:00Z

    def test_entsoe_flow(self):
        rec = new_record("2026-11-17T10:00:00Z")
        ingest_entsoe_flow(rec, "BG_GR", 300.0)
        self.assertEqual(rec["crossBorderFlowsMW"]["BG_GR"], 300.0)
        self.assertIn("ENTSO-E", rec["sources"])

    def test_merge_same_hour(self):
        a = new_record("2026-11-17T10:00:00Z")
        a["load"]["actualMW"] = 6000.0
        a["sources"].append("ADMIE")
        b = new_record("2026-11-17T10:00:00Z")
        b["pricing"]["henexMCP_EUR_MWh"] = 30.0
        b["sources"].append("HEnEx")
        merged = merge_hourly_records([a, b])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["load"]["actualMW"], 6000.0)
        self.assertEqual(merged[0]["pricing"]["henexMCP_EUR_MWh"], 30.0)
        self.assertEqual(sorted(merged[0]["sources"]), ["ADMIE", "HEnEx"])

    def test_curtailment_proxy(self):
        rec = new_record("2026-11-17T10:00:00Z")
        rec["renewables"]["resTotalForecastMW"] = 4600.0
        rec["renewables"]["resTotalActualMW"] = 3840.0
        compute_curtailment_proxy(rec)
        self.assertEqual(rec["renewables"]["estimatedCurtailmentMW"], 760.0)
        self.assertEqual(rec["renewables"]["resForecastShortfallMW"], 760.0)
        self.assertEqual(rec["renewables"]["resForecastErrorMW"], -760.0)
        self.assertIn("proxy", rec["renewables"]["curtailmentBasis"])

    def test_curtailment_proxy_negative_gap_is_zero(self):
        rec = new_record("2026-11-17T10:00:00Z")
        rec["renewables"]["resTotalForecastMW"] = 3000.0
        rec["renewables"]["resTotalActualMW"] = 3500.0  # actual above forecast -> forecast error, not curtailment
        compute_curtailment_proxy(rec)
        self.assertEqual(rec["renewables"]["estimatedCurtailmentMW"], 0.0)
        self.assertEqual(rec["renewables"]["resForecastShortfallMW"], -500.0)

    def test_grid_stress(self):
        rec = new_record("2026-11-17T10:00:00Z")
        self.assertEqual(compute_grid_stress(rec), "LOW")
        rec["renewables"]["estimatedCurtailmentMW"] = 500.0
        self.assertEqual(compute_grid_stress(rec), "HIGH")
        rec["renewables"]["estimatedCurtailmentMW"] = 100.0
        self.assertEqual(compute_grid_stress(rec), "MODERATE")
        rec["renewables"]["estimatedCurtailmentMW"] = None
        rec["pricing"]["henexMCP_EUR_MWh"] = -5.0
        self.assertEqual(compute_grid_stress(rec), "HIGH")
        # sub-hourly negative quarter alone is enough for HIGH
        rec["pricing"]["henexMCP_EUR_MWh"] = 3.75
        rec["pricing"]["henexMinMCP_EUR_MWh"] = -10.0
        self.assertEqual(compute_grid_stress(rec), "HIGH")

    def test_finalize_sorts_and_sets_indicator(self):
        recs = [new_record("2026-11-17T12:00:00Z"), new_record("2026-11-17T01:00:00Z")]
        out = finalize(recs)
        self.assertEqual([r["timestamp"] for r in out], ["2026-11-17T01:00:00Z", "2026-11-17T12:00:00Z"])
        self.assertTrue(all(r["gridStressIndicator"] in ("LOW", "MODERATE", "HIGH") for r in out))

    def test_alerts(self):
        rec = new_record("2026-11-17T10:00:00Z")
        rec["pricing"]["henexMCP_EUR_MWh"] = -1.0
        alerts = evaluate_record(rec, {"maxCurtailmentMW": 300.0, "minMCPPrice": 0.0})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "CRITICAL")

    def test_alerts_zero_price_with_negative_quarter(self):
        rec = new_record("2026-11-17T10:00:00Z")
        rec["pricing"]["henexMCP_EUR_MWh"] = 0.0
        rec["pricing"]["henexMinMCP_EUR_MWh"] = -12.0
        rec["pricing"]["henexNegativeMTUCount"] = 2
        alerts = evaluate_record(rec, {"maxCurtailmentMW": 300.0, "minMCPPrice": 0.0})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "CRITICAL")
        self.assertIn("negative-price quarter", alerts[0]["message"])

    def test_resolve_date(self):
        today = date.today()
        self.assertEqual(resolve_date("today", today), today)
        self.assertEqual(resolve_date("yesterday", today), today - timedelta(days=1))
        self.assertEqual(resolve_date("2026-11-17", today), date(2026, 11, 17))
        self.assertEqual(resolve_date(None, today), today)
        self.assertEqual(resolve_date("bogus", date(2026, 1, 1)), date(2026, 1, 1))


if __name__ == "__main__":
    unittest.main()
