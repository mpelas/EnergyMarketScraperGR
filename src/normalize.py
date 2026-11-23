"""Normalization of raw ADMIE / HEnEx / ENTSO-E payloads into the unified
hourly record schema, plus merging and the grid-stress indicator.

Pure functions only (no I/O) so they can be unit-tested directly.

Timezone policy (verified against live ADMIE files on 2026-11-17):
- ADMIE (IPTO) hourly/MTU files use LOCAL Greek time (Europe/Athens).
- HEnEx DAM delivery MTUs use LOCAL Greek time (Europe/Athens).
- ENTSO-E timestamps are already UTC.
Every output timestamp is normalized to UTC (ISO-8601, 'Z' suffix), so all
sources align on one axis. DST days (23/25 local hours) are handled by
converting local midnight to UTC and adding whole hours in UTC.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

GRID_STRESS_HIGH = "HIGH"
GRID_STRESS_MODERATE = "MODERATE"
GRID_STRESS_LOW = "LOW"

# Thresholds used by the default grid-stress indicator
DEFAULT_HIGH_CURTAILMENT_MW = 300.0
DEFAULT_MODERATE_CURTAILMENT_MW = 50.0
DEFAULT_LOW_PRICE_EUR = 20.0

# Source timezones
ADMIE_TZ = "Europe/Athens"
HENEX_TZ = "Europe/Athens"
ENTSOE_TZ = "UTC"

# ADMIE ImportsExports column label -> our border key
BORDER_LABELS = {
    "ALBANIA": "AL_GR",
    "BULGARIA": "BG_GR",
    "ITALY": "IT_GR",
    "MACEDONIA": "MK_GR",
    "FYROM": "MK_GR",
    "TURKEY": "TR_GR",
}

# Label fragments (ADMIE blocks / rows) -> renewable technology
SOLAR_LABELS = ("SOLAR", "PV", "Φ/Β", "ΦΩΤΟΒΟΛΤ")
WIND_LABELS = ("WIND", "ΑΙΟΛ")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def resolve_date(value: Any, fallback: date) -> date:
    """Resolve an input date string: YYYY-MM-DD, 'today', 'yesterday', or fallback."""
    if not value:
        return fallback
    s = str(value).strip().lower()
    today = datetime.now(timezone.utc).date()
    if s in ("today", "current_date"):
        return today
    if s == "yesterday":
        return today - timedelta(days=1)
    try:
        return date.fromisoformat(s)
    except ValueError:
        return fallback


def hour_timestamp(day: str, hour: int, tz_name: str = ADMIE_TZ) -> str:
    """ISO-8601 UTC hour-start timestamp for a LOCAL market hour.

    `hour` is 1..25 in the market convention (hour 1 = 00:00-01:00 local).
    The local midnight of `day` in `tz_name` is converted to UTC and
    (hour-1) whole hours are added in UTC, which handles 23/25-hour DST
    days correctly (verified for 2026-03-29 and 2026-10-25).
    """
    d = date.fromisoformat(day)
    local_midnight = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(tz_name))
    utc_midnight = local_midnight.astimezone(timezone.utc)
    ts = utc_midnight + timedelta(hours=hour - 1)
    return f"{ts.date().isoformat()}T{ts.hour:02d}:00:00Z"


def local_day_hours(day: str, tz_name: str = ADMIE_TZ) -> int:
    """Number of local hours in a day: 23 on spring DST, 25 on autumn DST, else 24."""
    d = date.fromisoformat(day)
    nxt = d + timedelta(days=1)
    a = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)
    b = datetime(nxt.year, nxt.month, nxt.day, tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)
    return int((b - a).total_seconds() // 3600)


def mtu_timestamp(day: str, mtu: int, tz_name: str = ADMIE_TZ) -> str:
    """ISO-8601 UTC timestamp for a 15-minute market time unit (1..96)."""
    d = date.fromisoformat(day)
    local_midnight = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(tz_name))
    utc_midnight = local_midnight.astimezone(timezone.utc)
    ts = utc_midnight + timedelta(minutes=15 * (mtu - 1))
    return f"{ts.date().isoformat()}T{ts.hour:02d}:{ts.minute:02d}:00Z"


def new_record(timestamp: str, market_area: str = "GR", resolution: str = "1H") -> Dict[str, Any]:
    return {
        "timestamp": timestamp,
        "marketArea": market_area,
        "resolution": resolution,
        "load": {"forecastMW": None, "actualMW": None},
        "renewables": {
            "solarForecastMW": None,
            "solarActualMW": None,
            "windForecastMW": None,
            "windActualMW": None,
            "resTotalForecastMW": None,
            "resTotalActualMW": None,
            "estimatedCurtailmentMW": None,
            "resForecastShortfallMW": None,
            "resForecastErrorMW": None,
            "curtailmentBasis": None,
        },
        "pricing": {
            "henexMCP_EUR_MWh": None,
            "henexMinMCP_EUR_MWh": None,
            "henexNegativeMTUCount": None,
            "systemMarginalPrice_EUR_MWh": None,
            "imbalancePrice_EUR_MWh": None,
        },
        "crossBorderFlowsMW": {},
        "gridStressIndicator": GRID_STRESS_LOW,
        "sources": [],
        "ingestedAt": utc_now_iso(),
    }


def _set_once(target: Dict[str, Any], key: str, value: Any) -> None:
    if value is None:
        return
    if target.get(key) is None:
        target[key] = value


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _parse_day(value: Any) -> Optional[str]:
    """Parse '17-11-2026', '2026-11-17' or a datetime into YYYY-MM-DD."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    s = str(value).strip()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def ingest_admie_table(
    rows: List[List[Any]],
    category: str,
    source_url: str,
    records: Dict[str, Dict[str, Any]],
    tz_name: str = ADMIE_TZ,
) -> int:
    """Parse an ADMIE file into unified records. Auto-detects the two layouts:

    1. Wide hourly: a label row, then a 'Date' header row with hour numbers
       1..25 to its right, then one data row per day (SCADA .xls files).
    2. MTU (15-minute): a header row with MTU numbers 1..96, then data rows
       whose date sits in one of the first columns (ISP forecast .xlsx files).

    Returns the number of point-cells ingested.
    """
    if not rows or len(rows) < 2:
        return 0
    has_date_row = any(
        row and str(row[0]).strip().lower() == "date" for row in rows[: len(rows)]
    )
    if has_date_row:
        return _ingest_admie_wide(rows, category, source_url, records, tz_name)
    return _ingest_admie_mtu(rows, category, source_url, records, tz_name)


def _ingest_admie_wide(
    rows: List[List[Any]],
    category: str,
    source_url: str,
    records: Dict[str, Dict[str, Any]],
    tz_name: str = ADMIE_TZ,
) -> int:
    """Wide hourly layout (SCADA .xls): 'Date' row + hour columns 1..25."""
    cat = category.upper()
    count = 0
    i = 0
    while i < len(rows):
        row = rows[i]
        if not row or str(row[0]).strip().lower() != "date":
            i += 1
            continue
        # up to 25 hour columns (ADMIE always has a 25th, 0 on normal days)
        hours = [_as_float(v) for v in row[1:26]]
        label_row = rows[i - 1] if i > 0 else []
        labels = [str(v).upper() if v is not None else "" for v in label_row[1:26]]
        block_label = next((l for l in labels if l), "")
        j = i + 1
        while j < len(rows):
            drow = rows[j]
            if drow and str(drow[0]).strip().lower() == "date":
                break
            day = _parse_day(drow[0]) if drow else None
            if day:
                day_hours = local_day_hours(day, tz_name)
                for idx, h in enumerate(hours):
                    if h is None:
                        continue
                    # ADMIE files always carry a 25th column; on 24h days it is
                    # padding (0) and must not create a phantom hour
                    if int(h) > day_hours:
                        continue
                    col = idx + 1
                    value = _as_float(drow[col]) if col < len(drow) else None
                    if value is None:
                        continue
                    ts = hour_timestamp(day, int(h), tz_name)
                    rec = records.setdefault(ts, new_record(ts))
                    label = labels[idx] if idx < len(labels) and labels[idx] else block_label
                    _apply_admie_value(rec, cat, label, value)
                    if "ADMIE" not in rec["sources"]:
                        rec["sources"].append("ADMIE")
                    rec.setdefault("sourceUrls", {})[category] = source_url
                    count += 1
            j += 1
        i = j
    return count


def _ingest_admie_mtu(
    rows: List[List[Any]],
    category: str,
    source_url: str,
    records: Dict[str, Dict[str, Any]],
    tz_name: str = ADMIE_TZ,
) -> int:
    """MTU layout (ISP forecast .xlsx): header row with MTU numbers 1..96,
    data rows with the delivery date in one of the first columns."""
    cat = category.upper()
    count = 0
    # find the header row: a row with >= 24 sequential-ish numeric cells
    hdr_idx = None
    mtus: List[Optional[float]] = []
    for i, row in enumerate(rows[:10]):
        nums = [_as_float(v) for v in row]
        numeric = [v for v in nums if v is not None]
        # MTU header: several integer cells starting at 1 (1..96 in real files)
        if len(numeric) >= 4 and min(numeric) == 1 and max(numeric) <= 100 and all(float(v).is_integer() for v in numeric):
            hdr_idx = i
            mtus = nums
            break
    if hdr_idx is None:
        return 0
    for drow in rows[hdr_idx + 1 :]:
        if not drow:
            continue
        day = next((_parse_day(v) for v in drow[:6] if _parse_day(v)), None)
        if not day:
            continue
        label = next((str(v).upper() for v in drow[:4] if isinstance(v, str) and v.strip()), "")
        for col, mtu in enumerate(mtus):
            if mtu is None or col >= len(drow):
                continue
            value = _as_float(drow[col])
            if value is None:
                continue
            ts = mtu_timestamp(day, int(mtu), tz_name)
            rec = records.setdefault(ts, new_record(ts, resolution="PT15M"))
            _apply_admie_value(rec, cat, label, value)
            if "ADMIE" not in rec["sources"]:
                rec["sources"].append("ADMIE")
            rec.setdefault("sourceUrls", {})[category] = source_url
            count += 1
    return count


def ingest_admie_wide(
    rows: List[List[Any]],
    category: str,
    source_url: str,
    records: Dict[str, Dict[str, Any]],
    tz_name: str = ADMIE_TZ,
) -> int:
    """Backward-compatible alias for the wide hourly parser."""
    return _ingest_admie_wide(rows, category, source_url, records, tz_name)


def _apply_admie_value(rec: Dict[str, Any], cat: str, label: str, value: float) -> None:
    load, ren, pricing = rec["load"], rec["renewables"], rec["pricing"]
    if "IMPORTSEXPORT" in cat or "INTERCONNECTION" in cat:
        for key, border in BORDER_LABELS.items():
            if key in label:
                rec["crossBorderFlowsMW"].setdefault(border, value)
                return
        return
    # technology split by label (any category)
    if any(s in label for s in SOLAR_LABELS):
        if "FORECAST" in cat:
            _set_once(ren, "solarForecastMW", value)
        else:
            _set_once(ren, "solarActualMW", value)
        return
    if any(s in label for s in WIND_LABELS):
        if "FORECAST" in cat:
            _set_once(ren, "windForecastMW", value)
        else:
            _set_once(ren, "windActualMW", value)
        return
    if "SYSTEMLOAD" in cat and "FORECAST" not in cat:
        _set_once(load, "actualMW", value)
    elif "LOADFORECAST" in cat:
        _set_once(load, "forecastMW", value)
    elif "SCADARES" in cat or ("RES" in cat and "FORECAST" not in cat and "REALTIME" in cat) or "RESMV" in cat:
        _set_once(ren, "resTotalActualMW", value)
    elif "RESFORECAST" in cat or ("RES" in cat and "FORECAST" in cat):
        _set_once(ren, "resTotalForecastMW", value)
    elif "CURTAIL" in cat:
        _set_once(ren, "estimatedCurtailmentMW", value)
        _set_once(ren, "curtailmentBasis", "admie_dispatch_file")
    elif "IMBALANCE" in cat or "IMBABE" in cat or "BALANCING" in cat:
        _set_once(pricing, "imbalancePrice_EUR_MWh", value)
    elif "SMP" in cat or "MARGINAL" in cat:
        _set_once(pricing, "systemMarginalPrice_EUR_MWh", value)


def _parse_any_ts(value: Any, tz_name: str = HENEX_TZ) -> Optional[str]:
    """Parse a datetime-ish value to an hour-start UTC ISO string.

    Naive datetimes are assumed to be in `tz_name` (HEnEx publishes local
    Athens time); aware datetimes are converted to UTC.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip().replace("Z", "+00:00")
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz_name))
    dt = dt.astimezone(timezone.utc)
    return f"{dt.date().isoformat()}T{dt.hour:02d}:00:00Z"


def henex_hourly_aggregate(
    rows: List[Dict[str, Any]], day: str, source_url: str, tz_name: str = HENEX_TZ
) -> List[Dict[str, Any]]:
    """Aggregate HEnEx DAM result rows (15-minute MTUs) into hourly records.

    Sheet columns: DELIVERY_MTU, MCP, TOTAL_TRADES, ... The hourly record
    keeps the average MCP plus the minimum quarter-hour MCP and the number
    of negative-price quarters, so sub-hourly price spikes are not hidden
    by the hourly average.
    """
    buckets: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        lowered = {str(k).strip().lower(): v for k, v in row.items()}

        def find(*names: str) -> Any:
            for n in names:
                if n in lowered:
                    return lowered[n]
            return None

        ts = _parse_any_ts(find("delivery_mtu", "delivery start", "datetime", "timestamp"), tz_name)
        if ts is None:
            hour = _as_float(find("hour", "period", "sort", "block"))
            ts = hour_timestamp(day, int(hour), tz_name) if hour is not None else hour_timestamp(day, 1, tz_name)

        b = buckets.setdefault(ts, {"mcp": [], "volume": [], "load": []})
        mcp = _as_float(find("mcp", "mcp (eur/mwh)", "mcp (€/mwh)", "price (eur/mwh)"))
        if mcp is not None:
            b["mcp"].append(mcp)
        vol = _as_float(find("total_trades", "volume (mwh)", "total volume (mwh)", "volume"))
        if vol is not None:
            b["volume"].append(vol)
        load = _as_float(find("total system load (mw)", "system load (mw)", "load (mw)", "totalload"))
        if load is not None:
            b["load"].append(load)

    out: List[Dict[str, Any]] = []
    for ts in sorted(buckets):
        b = buckets[ts]
        rec = new_record(ts)
        if b["mcp"]:
            rec["pricing"]["henexMCP_EUR_MWh"] = sum(b["mcp"]) / len(b["mcp"])
            rec["pricing"]["henexMinMCP_EUR_MWh"] = min(b["mcp"])
            rec["pricing"]["henexNegativeMTUCount"] = sum(1 for m in b["mcp"] if m < 0)
        if b["volume"]:
            rec["henexVolumeMWh"] = sum(b["volume"])
        if b["load"]:
            rec["load"]["actualMW"] = sum(b["load"]) / len(b["load"])
        rec["sources"].append("HEnEx")
        rec["sourceUrls"] = {"HEnEx_DAM_Results": source_url}
        out.append(rec)
    return out


def ingest_entsoe_flow(record: Dict[str, Any], border: str, mw: float) -> None:
    """Set a signed net flow (positive = into GR) for one border."""
    record["crossBorderFlowsMW"][border] = mw
    if "ENTSO-E" not in record["sources"]:
        record["sources"].append("ENTSO-E")


def merge_hourly_records(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge all records that share the same timestamp into one unified record.

    15-minute ADMIE MTU records are down-sampled to hourly here: numeric
    fields are averaged, counts summed, first non-null wins for the rest.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        key = rec.get("timestamp")
        if not key:
            continue
        hour_key = key[:14] + "00:00Z"  # floor to the hour
        if hour_key not in merged:
            merged[hour_key] = new_record(hour_key, rec.get("marketArea", "GR"), "1H")
        target = merged[hour_key]
        for section in ("load", "renewables", "pricing"):
            for k, v in rec.get(section, {}).items():
                if v is None:
                    continue
                if k == "henexNegativeMTUCount":
                    target[section][k] = (target[section].get(k) or 0) + int(v)
                elif isinstance(v, (int, float)) and isinstance(target[section].get(k), (int, float)) and rec.get("resolution") == "PT15M":
                    # average repeated 15-minute values within the same hour
                    n = target[section].get("_" + k + "_n", 1)
                    prev = target[section][k]
                    target[section][k] = (prev * n + v) / (n + 1)
                    target[section]["_" + k + "_n"] = n + 1
                else:
                    _set_once(target[section], k, v)
        for border, mw in rec.get("crossBorderFlowsMW", {}).items():
            if mw is not None and border not in target["crossBorderFlowsMW"]:
                target["crossBorderFlowsMW"][border] = mw
        for src in rec.get("sources", []):
            if src not in target["sources"]:
                target["sources"].append(src)
        for cat, url in rec.get("sourceUrls", {}).items():
            target.setdefault("sourceUrls", {})[cat] = url
        if rec.get("henexVolumeMWh") is not None:
            target["henexVolumeMWh"] = (target.get("henexVolumeMWh") or 0) + rec["henexVolumeMWh"]
    return [merged[k] for k in sorted(merged)]


def compute_curtailment_proxy(rec: Dict[str, Any]) -> None:
    """Fill the curtailment fields for one merged hourly record.

    estimatedCurtailmentMW is a PROXY: max(0, RES forecast - RES actual).
    The gap mixes real dispatch-down curtailment with weather forecast
    error, so the signed gap is kept separately as resForecastShortfallMW
    and resForecastErrorMW, and curtailmentBasis says what produced it.
    """
    ren = rec.get("renewables", {})
    forecast = _as_float(ren.get("resTotalForecastMW"))
    actual = _as_float(ren.get("resTotalActualMW"))
    if ren.get("curtailmentBasis") == "admie_dispatch_file" and ren.get("estimatedCurtailmentMW") is not None:
        return
    if forecast is None or actual is None:
        return
    shortfall = forecast - actual
    ren["resForecastShortfallMW"] = shortfall
    ren["resForecastErrorMW"] = actual - forecast
    ren["estimatedCurtailmentMW"] = max(0.0, shortfall)
    ren["curtailmentBasis"] = "proxy: resTotalForecastMW - resTotalActualMW (includes forecast error)"


def compute_grid_stress(
    record: Dict[str, Any],
    high_curtailment_mw: float = DEFAULT_HIGH_CURTAILMENT_MW,
    moderate_curtailment_mw: float = DEFAULT_MODERATE_CURTAILMENT_MW,
    low_price_eur: float = DEFAULT_LOW_PRICE_EUR,
) -> str:
    """HIGH on curtailment >= high threshold or any negative price quarter;
    MODERATE on curtailment >= moderate threshold or price below the low
    band; else LOW."""
    ren = record.get("renewables", {})
    pricing = record.get("pricing", {})
    curt = _as_float(ren.get("estimatedCurtailmentMW")) or 0.0
    mcp = _as_float(pricing.get("henexMCP_EUR_MWh"))
    min_mcp = _as_float(pricing.get("henexMinMCP_EUR_MWh"))
    smp = _as_float(pricing.get("systemMarginalPrice_EUR_MWh"))
    imb = _as_float(pricing.get("imbalancePrice_EUR_MWh"))

    if curt >= high_curtailment_mw:
        return GRID_STRESS_HIGH
    if (min_mcp is not None and min_mcp < 0) or (mcp is not None and mcp < 0) or (smp is not None and smp < 0) or (imb is not None and imb < 0):
        return GRID_STRESS_HIGH
    if curt >= moderate_curtailment_mw:
        return GRID_STRESS_MODERATE
    if (mcp is not None and mcp < low_price_eur) or (min_mcp is not None and min_mcp < low_price_eur) or (smp is not None and smp < low_price_eur) or (imb is not None and imb < low_price_eur):
        return GRID_STRESS_MODERATE
    return GRID_STRESS_LOW


def finalize(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge, sort, compute curtailment proxy + stress indicator, drop helpers."""
    out = []
    for rec in merge_hourly_records(records):
        compute_curtailment_proxy(rec)
        rec["gridStressIndicator"] = compute_grid_stress(rec)
        rec["ingestedAt"] = utc_now_iso()
        rec.pop("sourceUrls", None)
        # drop internal averaging helpers
        for section in ("load", "renewables", "pricing"):
            for k in [k for k in list(rec.get(section, {}).keys()) if k.startswith("_")]:
                rec[section].pop(k, None)
        out.append(rec)
    return out
