import os
import sys
import unittest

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
