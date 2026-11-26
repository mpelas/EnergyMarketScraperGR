import asyncio
import os
import sys
import unittest
from datetime import date
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.sources import (  # noqa: E402
    GR_BORDERS,
    GR_ZONE,
    _csv_rows,
    _hour_from_entsoe,
    parse_entsoe_flows,
    pick_latest_version,
    validate_eic,
)


ENTSOE_XML_PT15M = """<?xml version="1.0" encoding="UTF-8"?>
<GL_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-6:generationloaddocument:3:0">
  <TimeSeries>
    <Period>
      <resolution>PT15M</resolution>
      <start>2026-11-17T23:00Z</start>
      <Point><position>1</position><quantity>100.0</quantity></Point>
      <Point><position>2</position><quantity>110.0</quantity></Point>
      <Point><position>3</position><quantity>120.0</quantity></Point>
      <Point><position>4</position><quantity>130.0</quantity></Point>
      <Point><position>5</position><quantity>140.0</quantity></Point>
    </Period>
  </TimeSeries>
</GL_MarketDocument>
"""

ENTSOE_XML_PT60M = """<?xml version="1.0" encoding="UTF-8"?>
<GL_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-6:generationloaddocument:3:0">
  <TimeSeries>
    <Period>
      <resolution>PT60M</resolution>
      <start>2026-11-17T22:00Z</start>
      <Point><position>1</position><quantity>50.0</quantity></Point>
      <Point><position>2</position><quantity>60.0</quantity></Point>
      <Point><position>3</position><quantity>70.0</quantity></Point>
    </Period>
  </TimeSeries>
</GL_MarketDocument>
"""

# CurveType A03 variable-sized block: point 1 holds positions 1-4,
# point 5 holds positions 5-24 (period end 2026-11-18T22:00Z).
ENTSOE_XML_A03 = """<?xml version="1.0" encoding="UTF-8"?>
<Publication_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:0">
  <TimeSeries>
    <Period>
      <curveType>A03</curveType>
      <resolution>PT60M</resolution>
      <timeInterval>
        <start>2026-11-17T22:00Z</start>
        <end>2026-11-18T22:00Z</end>
      </timeInterval>
      <Point><position>1</position><quantity>100.0</quantity></Point>
      <Point><position>5</position><quantity>200.0</quantity></Point>
    </Period>
  </TimeSeries>
</Publication_MarketDocument>
"""


class TestSources(unittest.TestCase):
    def test_eic_codes_are_16_chars(self):
        self.assertTrue(validate_eic(GR_ZONE))
        self.assertEqual(len(GR_ZONE), 16)
        for border, (out_zone, in_zone) in GR_BORDERS.items():
            self.assertTrue(validate_eic(out_zone), f"{border} out_zone {out_zone}")
            self.assertTrue(validate_eic(in_zone), f"{border} in_zone {in_zone}")
        # the old 17-char Greek code must be rejected
        self.assertFalse(validate_eic("10YGR-HTSO------Y"))

    def test_pick_latest_version(self):
        urls = [
            "https://www.enexgroup.gr/x/20261117_EL-DAM_Results_EN_v01.xlsx",
            "https://www.enexgroup.gr/x/20261117_EL-DAM_Results_EN_v10.xlsx",
            "https://www.enexgroup.gr/x/20261117_EL-DAM_Results_EN_v02.xlsx",
        ]
        self.assertTrue(pick_latest_version(urls).endswith("_v10.xlsx"))
        self.assertTrue(pick_latest_version(["https://x/no-version"]).endswith("no-version"))

    def test_parse_entsoe_pt15m_crossing_midnight(self):
        flows = parse_entsoe_flows(ENTSOE_XML_PT15M.encode(), "BG_GR", sign=1.0)
        self.assertEqual(len(flows), 5)
        self.assertEqual(flows[0]["timestamp"], "2026-11-17T23:00:00Z")
        self.assertEqual(flows[0]["mw"], 100.0)
        # position 5 = 23:00 + 4*15min = 00:00 next day (midnight rollover)
        self.assertEqual(flows[4]["timestamp"], "2026-11-18T00:00:00Z")
        self.assertEqual(flows[4]["mw"], 140.0)
        self.assertTrue(all(f["border"] == "BG_GR" for f in flows))

    def test_parse_entsoe_sign_for_export_direction(self):
        flows = parse_entsoe_flows(ENTSOE_XML_PT60M.encode(), "AL_GR", sign=-1.0)
        self.assertEqual(flows[0]["timestamp"], "2026-11-17T22:00:00Z")
        self.assertEqual(flows[2]["timestamp"], "2026-11-18T00:00:00Z")
        self.assertEqual(flows[0]["mw"], -50.0)

    def test_parse_entsoe_invalid_xml(self):
        self.assertEqual(parse_entsoe_flows(b"not xml", "BG_GR"), [])

    def test_parse_entsoe_a03_variable_block(self):
        flows = parse_entsoe_flows(ENTSOE_XML_A03.encode(), "BG_GR", sign=1.0)
        # 24 hourly positions in the period
        self.assertEqual(len(flows), 24)
        # positions 1-4 repeat the first value (A03: omitted = previous)
        self.assertEqual(flows[0]["timestamp"], "2026-11-17T22:00:00Z")
        self.assertEqual(flows[0]["mw"], 100.0)
        self.assertEqual(flows[3]["timestamp"], "2026-11-18T01:00:00Z")
        self.assertEqual(flows[3]["mw"], 100.0)
        # position 5 onward takes the second value, incl. midnight rollover
        self.assertEqual(flows[4]["timestamp"], "2026-11-18T02:00:00Z")
        self.assertEqual(flows[4]["mw"], 200.0)
        self.assertEqual(flows[23]["timestamp"], "2026-11-18T21:00:00Z")
        self.assertEqual(flows[23]["mw"], 200.0)

    def test_entsoe_api_host_is_production_endpoint(self):
        from src.sources import ENTSOE_API

        self.assertEqual(ENTSOE_API, "https://web-api.tp.entsoe.eu/api")

    def test_fetch_entsoe_uses_domain_params_and_direct_client(self):
        import src.sources as sources_mod

        captured = []

        class FakeResp:
            content = ENTSOE_XML_PT60M.encode()

        async def fake_get(client, url, params=None, retries=3, errors=None, label=""):
            captured.append({"client": client, "url": url, "params": params, "label": label})
            return FakeResp()

        src = sources_mod.EnergySources(proxy_url="http://127.0.0.1:1")
        try:
            with patch.object(sources_mod, "_get", fake_get):
                flows = asyncio.run(src.fetch_entsoe_flows(date(2026, 11, 17), "KEY"))
        finally:
            asyncio.run(src.close())
        # 5 borders x 2 directions
        self.assertEqual(len(captured), 10)
        p = captured[0]["params"]
        self.assertEqual(p["documentType"], "A11")
        self.assertIn("out_Domain", p)
        self.assertIn("in_Domain", p)
        self.assertNotIn("outBiddingZone_Domain", p)
        self.assertNotIn("inBiddingZone_Domain", p)
        self.assertNotIn("processType", p)
        self.assertEqual(captured[0]["url"], "https://web-api.tp.entsoe.eu/api")
        # ENTSO-E must bypass the proxy
        self.assertIs(captured[0]["client"], src.direct_client)
        self.assertIsNot(captured[0]["client"], src.client)
        self.assertTrue(flows)

    def test_fetch_entsoe_stops_after_first_failure_per_day(self):
        import src.sources as sources_mod

        captured = []

        async def fake_get(client, url, params=None, retries=3, errors=None, label=""):
            captured.append(label)
            if errors is not None:
                errors.append(f"{label}: HTTP 400: bad parameter")
            return None

        src = sources_mod.EnergySources()
        try:
            with patch.object(sources_mod, "_get", fake_get):
                flows = asyncio.run(src.fetch_entsoe_flows(date(2026, 11, 17), "BADKEY"))
        finally:
            asyncio.run(src.close())
        self.assertEqual(flows, [])
        # only ONE request for the whole day, not 10
        self.assertEqual(len(captured), 1)
        self.assertTrue(any("HTTP 400" in e for e in src.errors))

    def test_hour_from_entsoe_legacy(self):
        self.assertEqual(_hour_from_entsoe("2026-11-17T23:00Z", 2, "PT60M"), "2026-11-18T00:00:00Z")
        self.assertEqual(_hour_from_entsoe("2026-11-17T23:45Z", 2, "PT15M"), "2026-11-18T00:00:00Z")

    def test_csv_rows(self):
        rows = _csv_rows("a,b\n1,2\n3,4\n", header=True)
        self.assertEqual(rows, [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}])
        raw = _csv_rows("1,2\n3,4\n", header=False)
        self.assertEqual(raw, [["1", "2"], ["3", "4"]])


if __name__ == "__main__":
    unittest.main()
