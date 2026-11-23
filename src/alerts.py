"""Threshold evaluation and webhook alert dispatch."""

from __future__ import annotations

from typing import Any, Dict, List

ACTOR_SLUG = "mpelas/gr-see-energy-grid-tracker"


def evaluate_record(record: Dict[str, Any], thresholds: Dict[str, float]) -> List[Dict[str, Any]]:
    """Return a list of alert dicts for one hourly record (possibly empty)."""
    alerts: List[Dict[str, Any]] = []
    max_curt = float(thresholds.get("maxCurtailmentMW", 300.0))
    min_mcp = float(thresholds.get("minMCPPrice", 0.0))

    curt = record.get("renewables", {}).get("estimatedCurtailmentMW")
    if curt is not None and float(curt) >= max_curt:
        alerts.append(
            {
                "type": "HIGH_CURTAILMENT",
                "severity": "WARNING",
                "timestamp": record.get("timestamp"),
                "message": f"RES curtailment proxy of {curt} MW at {record.get('timestamp')} (threshold {max_curt} MW).",
                "value": curt,
            }
        )
    pricing = record.get("pricing", {})
    mcp = pricing.get("henexMCP_EUR_MWh")
    min_mcp_quarter = pricing.get("henexMinMCP_EUR_MWh")
    neg = pricing.get("henexNegativeMTUCount")
    if mcp is not None and float(mcp) <= min_mcp:
        severity = "CRITICAL" if (min_mcp_quarter is not None and float(min_mcp_quarter) < 0) or float(mcp) < 0 else "WARNING"
        msg = f"HEnEx day-ahead MCP at {mcp} EUR/MWh at {record.get('timestamp')} (threshold {min_mcp})."
        if min_mcp_quarter is not None and float(min_mcp_quarter) < float(mcp):
            msg += f" Lowest 15-min quarter: {min_mcp_quarter} EUR/MWh."
        if neg:
            msg += f" {neg} negative-price quarter(s) in this hour."
        alerts.append(
            {
                "type": "NEGATIVE_OR_ZERO_PRICE",
                "severity": severity,
                "timestamp": record.get("timestamp"),
                "message": msg,
                "value": mcp,
            }
        )
    return alerts


async def send_webhook(webhook_url: str, alert: Dict[str, Any]) -> bool:
    payload = {
        "text": f"Grid alert [{alert['severity']}]: {alert['type']} at {alert.get('timestamp')}",
        "alert": alert,
        "source": ACTOR_SLUG,
    }
    try:
        import httpx

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(webhook_url, json=payload)
            return resp.status_code < 400
    except Exception:
        return False


async def send_webhook_digest(webhook_url: str, alerts: List[Dict[str, Any]]) -> bool:
    """Send all alerts of a run as ONE POST, grouped by day, to avoid
    webhook storms (one POST per alert would hit rate limits on 31-day runs)."""
    if not alerts:
        return True
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for a in alerts:
        day = str(a.get("timestamp", ""))[:10] or "unknown"
        by_day.setdefault(day, []).append(a)
    payload = {
        "text": f"Grid alert digest: {len(alerts)} alert(s) across {len(by_day)} day(s) from {ACTOR_SLUG}",
        "alertCount": len(alerts),
        "days": {day: day_alerts for day, day_alerts in sorted(by_day.items())},
        "source": ACTOR_SLUG,
    }
    try:
        import httpx

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(webhook_url, json=payload)
            return resp.status_code < 400
    except Exception:
        return False
