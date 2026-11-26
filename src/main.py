"""Hellenic & Balkan Energy Market Tracker - Imbalance & RES Curtailment.

Unifies ADMIE (IPTO), HEnEx and (optionally) ENTSO-E data into one hourly
JSON dataset per run. Pay-per-event monetization: one-time `run_started`
charge plus `energy_record_pushed` per dataset record.

All timestamps are normalized to UTC: ADMIE and HEnEx publish local Athens
time (Europe/Athens) and are converted with zoneinfo (DST 23/25-hour days
handled); ENTSO-E is already UTC.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

from apify import Actor

from .alerts import evaluate_record, send_webhook_digest
from .normalize import (
    compute_grid_stress,
    finalize,
    ingest_admie_table,
    ingest_entsoe_flow,
    henex_hourly_aggregate,
    new_record,
    resolve_date,
)
from .sources import DEFAULT_ADMIE_CATEGORIES, EnergySources

PRIMARY_EVENT = "energy_record_pushed"
MAX_DAYS = 31


async def main() -> None:
    async with Actor:
        # One-time per-run charge (pay-per-event monetization; no-op locally)
        await Actor.charge("run_started")

        actor_input: Dict[str, Any] = await Actor.get_input() or {}
        yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)

        date_from = resolve_date(actor_input.get("dateFrom"), yesterday)
        date_to = resolve_date(actor_input.get("dateTo"), date_from)
        if date_to < date_from:
            date_from, date_to = date_to, date_from
        if (date_to - date_from).days + 1 > MAX_DAYS:
            date_to = date_from + timedelta(days=MAX_DAYS - 1)

        include_admie = bool(actor_input.get("includeAdmieData", True))
        include_henex = bool(actor_input.get("includeHEnExPrices", True))
        include_entsoe = bool(actor_input.get("includeEntsoeFlows", False))
        entsoe_key = actor_input.get("entsoeApiKey") or None
        categories = actor_input.get("admieCategories") or DEFAULT_ADMIE_CATEGORIES
        webhook_url = actor_input.get("alertWebhookUrl") or None
        thresholds = actor_input.get("alertThresholds") or {"maxCurtailmentMW": 300.0, "minMCPPrice": 0.0}

        proxy_url = None
        proxy_input = actor_input.get("proxyConfiguration")
        if proxy_input:
            try:
                proxy_cfg = await Actor.create_proxy_configuration(actor_proxy_input=proxy_input)
                if proxy_cfg:
                    proxy_url = await proxy_cfg.new_url()
                    Actor.log.info("Proxy configuration created from input.")
            except Exception as e:
                Actor.log.warning(f"Proxy configuration failed, continuing without proxy: {e}")

        Actor.log.info(
            f"Energy Market Tracker run: {date_from} .. {date_to} | "
            f"admie={include_admie} henex={include_henex} entsoe={include_entsoe}"
        )

        sources = EnergySources(proxy_url=proxy_url)
        raw_records: List[Dict[str, Any]] = []
        errors: List[str] = list(sources.errors)
        # per-source outcome for run_summary: ok / partial / failed
        source_status: Dict[str, str] = {}

        try:
            # ---- ADMIE (range query covers all days at once) ----
            if include_admie:
                try:
                    files = await sources.fetch_admie_files(date_from, date_to, categories)
                    Actor.log.info(f"ADMIE: downloaded {len(files)} file(s)")
                    admie_records: Dict[str, Dict[str, Any]] = {}
                    for f in files:
                        n = ingest_admie_table(f["rows"], f["category"], f["sourceUrl"], admie_records)
                        Actor.log.info(f"ADMIE {f['category']}: {n} point-cells from {f['sourceUrl'].rsplit('/', 1)[-1]}")
                        if n == 0:
                            errors.append(f"ADMIE {f['category']}: file downloaded but 0 cells parsed ({f['sourceUrl'].rsplit('/', 1)[-1]})")
                    raw_records.extend(admie_records.values())
                    n_err = sum(1 for e in sources.errors if e.startswith("ADMIE"))
                    if not files:
                        source_status["ADMIE"] = "failed"
                    elif n_err:
                        source_status["ADMIE"] = "partial"
                    else:
                        source_status["ADMIE"] = "ok"
                except Exception as e:
                    errors.append(f"ADMIE: {e}")
                    Actor.log.warning(f"ADMIE fetch failed: {e}")
                    source_status["ADMIE"] = "failed"

            # ---- HEnEx (per day) ----
            if include_henex:
                day = date_from
                henex_days_ok = 0
                henex_days_total = 0
                while day <= date_to:
                    henex_days_total += 1
                    try:
                        packages = await sources.fetch_henex_dam(day)
                        if not packages:
                            errors.append(f"HEnEx: no results package found for {day}")
                        else:
                            henex_days_ok += 1
                        for pkg in packages:
                            raw_records.extend(henex_hourly_aggregate(pkg["rows"], pkg["day"], pkg["sourceUrl"]))
                    except Exception as e:
                        errors.append(f"HEnEx {day}: {e}")
                        Actor.log.warning(f"HEnEx fetch failed for {day}: {e}")
                    day += timedelta(days=1)
                if henex_days_ok == 0:
                    source_status["HEnEx"] = "failed"
                elif henex_days_ok < henex_days_total:
                    source_status["HEnEx"] = "partial"
                else:
                    source_status["HEnEx"] = "ok"

            # ---- ENTSO-E cross-border flows (optional) ----
            if include_entsoe:
                if not entsoe_key:
                    Actor.log.warning("includeEntsoeFlows=true but no entsoeApiKey given; skipping ENTSO-E.")
                    errors.append("ENTSO-E: includeEntsoeFlows=true but entsoeApiKey missing")
                    source_status["ENTSO-E"] = "failed"
                else:
                    try:
                        entsoe_points = 0
                        entsoe_days_ok = 0
                        entsoe_days_total = 0
                        day = date_from
                        while day <= date_to:
                            entsoe_days_total += 1
                            flows = await sources.fetch_entsoe_flows(day, entsoe_key)
                            if flows:
                                entsoe_days_ok += 1
                            entsoe_points += len(flows)
                            for f in flows:
                                rec = new_record(f["timestamp"])
                                ingest_entsoe_flow(rec, f["border"], f["mw"])
                                raw_records.append(rec)
                            day += timedelta(days=1)
                        if entsoe_points:
                            Actor.log.info(f"ENTSO-E flows fetched: {entsoe_points} point(s) over {entsoe_days_ok}/{entsoe_days_total} day(s).")
                            source_status["ENTSO-E"] = "ok" if entsoe_days_ok == entsoe_days_total else "partial"
                        else:
                            Actor.log.warning("ENTSO-E: all flow requests returned no data; see run_summary.errors for HTTP details.")
                            source_status["ENTSO-E"] = "failed"
                    except Exception as e:
                        errors.append(f"ENTSO-E: {e}")
                        Actor.log.warning(f"ENTSO-E fetch failed: {e}")
                        source_status["ENTSO-E"] = "failed"
        finally:
            await sources.close()

        errors.extend(sources.errors)

        records = finalize(raw_records)
        Actor.log.info(f"Normalized into {len(records)} hourly record(s)")

        # Store-test safety: never exit with an empty dataset. The fallback
        # record is pushed WITHOUT a charged event - users are not charged
        # for a run that produced no data.
        pushed = 0
        if not records:
            fallback = new_record(f"{date_from.isoformat()}T00:00:00Z")
            fallback["gridStressIndicator"] = compute_grid_stress(fallback)
            fallback["note"] = "No source data available for the requested range; sources: " + "; ".join(errors or ["none returned data"])
            await Actor.push_data(fallback)
            pushed = 1
            records = [fallback]
        else:
            for rec in records:
                await Actor.push_data(rec, charged_event_name=PRIMARY_EVENT)
                pushed += 1

        alerts: List[Dict[str, Any]] = []
        for rec in records:
            alerts.extend(evaluate_record(rec, thresholds))

        for alert in alerts:
            Actor.log.warning(f"ALERT {alert['type']}: {alert['message']}")

        webhook_ok = None
        if webhook_url and alerts:
            # one digest POST for the whole run, grouped by day (no per-alert storm)
            webhook_ok = await send_webhook_digest(webhook_url, alerts)
            if not webhook_ok:
                Actor.log.warning("Webhook digest dispatch failed")

        for src, status in source_status.items():
            if status == "failed":
                Actor.log.warning(f"Source {src} returned NO data for the requested range (requested but failed).")

        summary = {
            "dateFrom": date_from.isoformat(),
            "dateTo": date_to.isoformat(),
            "recordsPushed": pushed,
            "alertsTriggered": len(alerts),
            "sourcesUsed": sorted({s for r in records for s in r.get("sources", [])}),
            "sourceStatus": source_status,
            "errors": errors,
            "finishedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        await Actor.set_value("run_summary", summary)

        if alerts:
            await Actor.set_value("alerts", alerts)

        Actor.log.info(f"Done. {pushed} records pushed, {len(alerts)} alert(s), summary saved to key-value store.")


if __name__ == "__main__":
    asyncio.run(main())
