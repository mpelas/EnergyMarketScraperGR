"""HTTP clients for the three data pillars:

1. ADMIE (IPTO) Operation & Market Files API
   https://www.admie.gr/getOperationMarketFilewRange?dateStart=..&dateEnd=..&FileCategory=..
   Returns JSON metadata with `file_path`; files are .xls/.xlsx/.csv/.zip.
2. HEnEx day-ahead market results (xlsx via Liferay document library links)
   https://www.enexgroup.gr/markets-publications-el-day-ahead-market
3. ENTSO-E Transparency Platform REST API (optional, needs a security token)
   https://web-api.tp.entsoe.eu/api  (production endpoint per TP docs;
   physical flows A11 use in_Domain/out_Domain, NOT *BiddingZone_Domain)

Everything is defensive: any failure is recorded in `self.errors` and the
method returns an empty list, so one broken portal never kills the whole run.

Verified against the live endpoints on 2026-11-23:
- FileCategory values that return files include RealTimeSCADA*, ISP1/2/3
  forecasts, SystemRealizationSCADA, RESMV, IMBABE, DailyEnergyBalanceAnalysis.
  Legacy names (DayAheadLoadForecast, DayAheadRESForecast,
  ExPostImbalancePricingResults) return NOTHING on the current portal.
- ENTSO-E bidding-zone EIC codes (16 chars, from ENTSO-E's official Y-code
  list) are in GR_BORDERS below; wrong codes return empty XML silently.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from bs4 import BeautifulSoup

ADMIE_BASE = "https://www.admie.gr"
ADMIE_FILE_RANGE = f"{ADMIE_BASE}/getOperationMarketFilewRange"
HENEX_BASE = "https://www.enexgroup.gr"
HENEX_DAM_PAGE = f"{HENEX_BASE}/markets-publications-el-day-ahead-market"
ENTSOE_API = "https://web-api.tp.entsoe.eu/api"

# Bidding-zone EIC codes (16 chars) for Greece's borders, from ENTSO-E's
# official EIC code list (eepublicdownloads.entsoe.eu/eic-codes-csv/Y_eiccodes.csv).
GR_ZONE = "10YGR-HTSO-----Y"
GR_BORDERS = {
    "IT_GR": ("10Y1001A1001A66F", GR_ZONE),  # IT-GR bidding zone (Greece-Italy HVDC)
    "BG_GR": ("10YCA-BULGARIA-R", GR_ZONE),
    "MK_GR": ("10YMK-MEPSO----8", GR_ZONE),
    "AL_GR": ("10YAL-KESH-----5", GR_ZONE),
    "TR_GR": ("10YTR-TEIAS----W", GR_ZONE),
}

USER_AGENT = "Mozilla/5.0 (compatible; EnergyMarketScraperGR/1.2; +https://apify.com)"

# FileCategory values that actually return files on the current ADMIE portal
# (probed live on 2026-11-17/23). Load/RES actuals + forecasts + flows + system
# realization. Kept small on purpose: each category is one API call + download.
DEFAULT_ADMIE_CATEGORIES = [
    "RealTimeSCADASystemLoad",
    "RealTimeSCADARES",
    "RealTimeSCADAImportsExports",
    "SystemRealizationSCADA",
    "ISP1DayAheadLoadForecast",
    "ISP1DayAheadRESForecast",
    "ISP2DayAheadLoadForecast",
    "ISP2DayAheadRESForecast",
    "ISP3IntraDayLoadForecast",
    "ISP3IntraDayRESForecast",
    "RESMV",
    "IMBABE",
]


def validate_eic(code: str) -> bool:
    """ENTSO-E EIC area codes are exactly 16 characters."""
    return isinstance(code, str) and len(code) == 16


def _version_of(name: str) -> int:
    m = re.search(r"_(\d+)\.(?:xls|xlsx|csv|zip)$", name.lower())
    return int(m.group(1)) if m else 0


def _keep_latest_versions(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """ADMIE publishes several versions of the same file (_01, _02, ...).
    Keep only the highest version per coverage date."""
    best: Dict[str, Dict[str, Any]] = {}
    for e in entries:
        if not isinstance(e, dict):
            continue
        path = e.get("file_path") or e.get("url") or e.get("path") or e.get("fileUrl") or ""
        name = path.rsplit("/", 1)[-1]
        day_key = str(e.get("file_fromdate") or e.get("file_todate") or name[:8])
        key = day_key
        if key not in best or _version_of(name) > _version_of(
            (best[key].get("file_path") or best[key].get("url") or "").rsplit("/", 1)[-1]
        ):
            best[key] = e
    return list(best.values())


async def _get(
    client: httpx.AsyncClient,
    url: str,
    params: Optional[dict] = None,
    retries: int = 3,
    errors: Optional[List[str]] = None,
    label: str = "",
) -> Optional[httpx.Response]:
    """GET with simple exponential backoff. Returns None on final failure.

    When `errors` is given, a detailed message (HTTP status + first 200 chars
    of the body, or the exception text) is appended there, so callers don't
    have to guess why a request failed. 4xx responses are not retried.
    """
    import asyncio

    delay = 2.0
    last_err = ""
    for attempt in range(1, retries + 1):
        try:
            resp = await client.get(url, params=params, timeout=45.0)
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                raise httpx.HTTPStatusError(last_err, request=resp.request, response=resp)
            if resp.status_code >= 400:
                if errors is not None:
                    errors.append(f"{label or url}: HTTP {resp.status_code}: {resp.text[:200]}")
                return None
            return resp
        except Exception as e:
            last_err = str(e) or repr(e)
            if attempt == retries:
                if errors is not None:
                    errors.append(f"{label or url}: request failed after {retries} attempts: {last_err}")
                return None
            await asyncio.sleep(delay)
            delay *= 2
    return None


def _new_client(headers: Dict[str, str], proxy_url: Optional[str]) -> httpx.AsyncClient:
    """Build an AsyncClient; `proxy` kwarg (httpx>=0.26) vs `proxies` (<0.26)."""
    kwargs: Dict[str, Any] = {"headers": headers, "follow_redirects": True}
    if proxy_url:
        try:
            return httpx.AsyncClient(proxy=proxy_url, **kwargs)
        except TypeError:
            return httpx.AsyncClient(proxies=proxy_url, **kwargs)
    return httpx.AsyncClient(**kwargs)


class EnergySources:
    def __init__(self, proxy_url: Optional[str] = None):
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/html, text/csv, application/vnd.ms-excel, application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, application/zip, */*",
        }
        self.client = _new_client(headers, proxy_url)
        # ENTSO-E is a public token-authenticated API; routing it through the
        # (paid, residential) proxy wastes money and adds a failure point.
        self.direct_client = _new_client(headers, None)
        # surfaced to run_summary.errors by the caller
        self.errors: List[str] = []
        for border, (out_zone, in_zone) in GR_BORDERS.items():
            for code in (out_zone, in_zone):
                if not validate_eic(code):
                    self.errors.append(f"ENTSO-E: invalid EIC code {code!r} for border {border} (must be 16 chars)")

    async def close(self) -> None:
        await self.client.aclose()
        await self.direct_client.aclose()

    # ------------------------------------------------------------------ ADMIE
    async def fetch_admie_files(self, date_from: date, date_to: date, categories: List[str]) -> List[Dict[str, Any]]:
        """Return [{'category', 'sourceUrl', 'rows'}] where rows is a raw table (list of lists)."""
        out: List[Dict[str, Any]] = []
        params_base = {"dateStart": date_from.isoformat(), "dateEnd": date_to.isoformat()}
        for category in categories:
            resp = await _get(self.client, ADMIE_FILE_RANGE, params={**params_base, "FileCategory": category})
            if resp is None:
                self.errors.append(f"ADMIE {category}: metadata request failed (range {date_from}..{date_to})")
                continue
            try:
                meta = resp.json()
            except ValueError:
                self.errors.append(f"ADMIE {category}: response was not JSON")
                continue
            entries = meta if isinstance(meta, list) else meta.get("files") or meta.get("data") or [meta]
            if not entries or (isinstance(entries, list) and entries == [{}]):
                self.errors.append(f"ADMIE {category}: no files for range {date_from}..{date_to}")
                continue
            # keep only the latest _NN version per (category, coverage date)
            entries = _keep_latest_versions(entries)
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                path = entry.get("file_path") or entry.get("url") or entry.get("path") or entry.get("fileUrl")
                if not path:
                    continue
                url = path if path.startswith("http") else f"{ADMIE_BASE}{path}"
                file_resp = await _get(self.client, url)
                if file_resp is None:
                    self.errors.append(f"ADMIE {category}: download failed for {url}")
                    continue
                rows = _read_table(file_resp.content, url)
                if rows:
                    out.append({"category": category, "sourceUrl": url, "rows": rows})
                else:
                    self.errors.append(f"ADMIE {category}: could not parse table from {url}")
        return out

    # ------------------------------------------------------------------ HEnEx
    async def fetch_henex_dam(self, day: date) -> List[Dict[str, Any]]:
        """Find the YYYYMMDD_EL-DAM_Results_EN file on the HEnEx DAM page and parse it.

        Links are Liferay document-library URLs whose anchor text is the file
        name, e.g. 20261117_EL-DAM_Results_EN_v02. When several versions
        (v01, v02, ...) exist, only the LATEST is used.
        Returns [{'category', 'sourceUrl', 'rows', 'day'}] with header-based rows.
        """
        page = await _get(self.client, HENEX_DAM_PAGE)
        if page is None:
            self.errors.append(f"HEnEx: DAM page request failed for {day}")
            return []
        soup = BeautifulSoup(page.text, "lxml")
        compact = day.strftime("%Y%m%d")
        needle = f"{compact}_EL-DAM_Results_EN"

        candidates: List[str] = []
        for a in soup.find_all("a", href=True):
            text = a.get_text(strip=True)
            href = a["href"]
            if needle in text and "ResultsSummary" not in text and "PrelimResults" not in text:
                candidates.append(href if href.startswith("http") else f"{HENEX_BASE}{href}")
        if not candidates:  # fallback: href itself carries the file name
            for a in soup.find_all("a", href=True):
                href = a["href"]
                name = href.rsplit("/", 1)[-1]
                if needle in name and "ResultsSummary" not in name:
                    candidates.append(href if href.startswith("http") else f"{HENEX_BASE}{href}")
        if not candidates:
            self.errors.append(f"HEnEx: no EL-DAM_Results_EN file found for {day}")
            return []
        url = pick_latest_version(candidates)
        resp = await _get(self.client, url)
        if resp is None:
            self.errors.append(f"HEnEx {day}: download failed for {url}")
            return []
        rows = _read_table(resp.content, url, header=True)
        if not rows:
            self.errors.append(f"HEnEx {day}: could not parse table from {url}")
            return []
        return [{"category": "HEnEx_DAM_Results", "sourceUrl": url, "rows": rows, "day": day.isoformat()}]

    # ------------------------------------------------------------------ ENTSO-E
    async def fetch_entsoe_flows(self, day: date, api_key: str) -> List[Dict[str, Any]]:
        """Physical cross-border flows per GR border, signed net (positive =
        into Greece), as [{'border', 'timestamp', 'mw'}] with UTC timestamps.

        Queries documentType A11 (physical flows, TR 12.1.G) in BOTH
        directions per border and nets them, because A11 returns
        non-negative quantities per direction.

        Per the ENTSO-E RESTful API docs, border/flow documents (A11, A25,
        A26, A44, ...) take `in_Domain` / `out_Domain` EIC codes — the
        `*BiddingZone_Domain` parameters belong to bidding-zone documents
        (A65 load, A75 generation) and make A11 requests fail. processType
        is not sent for A11 (reference clients such as entsoe-py omit it).

        Uses the direct (non-proxy) HTTP client. On the first failed request
        for the day the loop stops: retrying all 10 requests of a day with a
        bad parameter/token just burns time (the failure is systematic).
        """
        out: List[Dict[str, Any]] = []
        start = f"{day.strftime('%Y%m%d')}0000"
        end = f"{(day + timedelta(days=1)).strftime('%Y%m%d')}0000"
        for border, (neighbour, gr) in GR_BORDERS.items():
            for out_zone, in_zone, sign in ((neighbour, gr, 1.0), (gr, neighbour, -1.0)):
                params = {
                    "securityToken": api_key,
                    "documentType": "A11",
                    "out_Domain": out_zone,
                    "in_Domain": in_zone,
                    "periodStart": start,
                    "periodEnd": end,
                }
                label = f"ENTSO-E {border} ({out_zone}->{in_zone}) for {day}"
                resp = await _get(self.direct_client, ENTSOE_API, params=params, errors=self.errors, label=label)
                if resp is None:
                    # first failure of the day is enough to know the config is
                    # wrong (bad token, bad params, rate limit) - stop here
                    return []
                out.extend(parse_entsoe_flows(resp.content, border, sign))
        # net both directions per (border, timestamp)
        net: Dict[tuple, float] = {}
        for f in out:
            key = (f["border"], f["timestamp"])
            net[key] = net.get(key, 0.0) + f["mw"]
        return [{"border": b, "timestamp": ts, "mw": mw} for (b, ts), mw in sorted(net.items())]


def pick_latest_version(urls: List[str]) -> str:
    """Pick the URL with the highest _vNN version suffix (default v0)."""

    def ver(u: str) -> int:
        m = re.search(r"_v(\d+)", u)
        return int(m.group(1)) if m else 0

    return sorted(urls, key=ver, reverse=True)[0]


_RESOLUTION_MINUTES = {"PT15M": 15, "PT30M": 30, "PT60M": 60, "PT1H": 60, "P1D": 1440}


def _parse_entsoe_dt(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_entsoe_flows(xml_content: bytes, border: str, sign: float = 1.0) -> List[Dict[str, Any]]:
    """Parse one ENTSO-E A11 XML response into signed flow points.

    Resolution-aware: each Period carries a `resolution` (PT15M/PT30M/PT60M);
    point N is at periodStart + (N-1)*resolution, which handles 15-minute
    data and midnight rollover correctly.

    CurveType A03 (variable-sized blocks, the default on the new Transparency
    Platform): a Point at position P with quantity Q means the value Q holds
    from position P until the NEXT point's position - 1 (the last point runs
    to the period end). Omitted positions repeat the previous value, so they
    are expanded here instead of being dropped.
    """
    import xml.etree.ElementTree as ET

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower()

    out: List[Dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        return out
    for ts in root.iter():
        if local(ts.tag) != "timeseries":
            continue
        for period in ts:
            if local(period.tag) != "period":
                continue
            pstart = pend = None
            resolution = "PT60M"
            curve_type = "A03"  # TP returns A03 for (almost) all data items
            for child in period:
                lt = local(child.tag)
                if lt == "resolution":
                    resolution = (child.text or "PT60M").strip().upper()
                elif lt == "curvetype":
                    curve_type = (child.text or "A03").strip().upper()
                elif lt == "timeinterval":
                    for ti in child:
                        lti = local(ti.tag)
                        if lti == "start":
                            pstart = ti.text
                        elif lti == "end":
                            pend = ti.text
                elif lt == "start":  # legacy flat layout
                    pstart = child.text
            if not pstart:
                continue
            step = timedelta(minutes=_RESOLUTION_MINUTES.get(resolution, 60))
            try:
                start_dt = _parse_entsoe_dt(pstart)
            except ValueError:
                continue
            end_pos: Optional[int] = None
            if pend:
                try:
                    end_pos = int((_parse_entsoe_dt(pend) - start_dt) / step) + 1
                except (ValueError, ZeroDivisionError):
                    end_pos = None
            points: List[tuple] = []
            for point in period:
                if local(point.tag) != "point":
                    continue
                pos = val = None
                for child in point:
                    lt = local(child.tag)
                    if lt == "position":
                        pos = child.text
                    elif lt == "quantity":
                        val = child.text
                if pos is None or val is None:
                    continue
                try:
                    points.append((int(pos), float(val)))
                except (TypeError, ValueError):
                    continue
            points.sort(key=lambda p: p[0])
            for i, (pos, val) in enumerate(points):
                if curve_type == "A03":
                    # variable block: value holds until the next point's
                    # position - 1 (last point: until the period end)
                    next_pos = points[i + 1][0] if i + 1 < len(points) else (end_pos or pos + 1)
                else:
                    next_pos = pos + 1
                mw = val * sign
                for p in range(pos, max(next_pos, pos + 1)):
                    when = start_dt + (p - 1) * step
                    out.append(
                        {
                            "border": border,
                            "timestamp": f"{when.date().isoformat()}T{when.hour:02d}:{when.minute:02d}:00Z",
                            "mw": mw,
                        }
                    )
    return out


def _hour_from_entsoe(start_iso: str, position: int, resolution: str = "PT60M") -> str:
    """Legacy helper kept for compatibility: hour-start UTC from a period start."""
    step = timedelta(minutes=_RESOLUTION_MINUTES.get(resolution.upper(), 60))
    when = _parse_entsoe_dt(start_iso) + (position - 1) * step
    return f"{when.date().isoformat()}T{when.hour:02d}:00:00Z"


def _read_table(content: bytes, url: str, header: bool = False) -> List[Any]:
    """Read xls/xlsx/csv/zip into rows.

    header=False -> raw matrix (list of lists), used for ADMIE files.
    header=True  -> list of row dicts keyed by the first row, used for HEnEx.
    """
    import pandas as pd

    try:
        if url.lower().endswith(".zip") or content[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                for name in z.namelist():
                    if name.lower().endswith((".xlsx", ".xls")):
                        content = z.read(name)
                        url = name
                        break
                    if name.lower().endswith(".csv"):
                        return _csv_rows(z.read(name).decode("utf-8", errors="replace"), header)
        if url.lower().endswith(".csv"):
            return _csv_rows(content.decode("utf-8", errors="replace"), header)
        if url.lower().endswith((".xls", ".xlsx")) or content[:2] in (b"\xd0\xcf", b"PK"):
            df = pd.read_excel(io.BytesIO(content), header=0 if header else None)
            if header:
                df = df.dropna(how="all")
                return [{str(c): (None if pd.isna(v) else v) for c, v in row.items()} for _, row in df.iterrows()]
            return [[None if pd.isna(v) else v for v in row] for row in df.values.tolist()]
    except Exception:
        return []
    return []


def _csv_rows(text: str, header: bool) -> List[Any]:
    import csv

    rows = list(csv.reader(text.splitlines()))
    if not rows:
        return []
    if header:
        h = [str(x).strip() for x in rows[0]]
        return [dict(zip(h, r)) for r in rows[1:] if r]
    return rows
