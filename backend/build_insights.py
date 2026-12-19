#!/usr/bin/env python3
"""Accumulates daily price snapshots and builds site/insights.json.

Run after build_fuel.py. Snapshots (data/snapshots/YYYY-MM-DD.json) are committed by the workflow, so history
survives between runs. A snapshot is {stationId: [price per fuel in FUELS order, 0 = no price]} in
thousandths of a euro.

insights.json, per fuel: cheapest stations now, the biggest price drops over 7 and 30 days (needs history, which
starts accumulating on the first run) and the national daily average (from Gasolina hoy, covers ~90 days).
"""
import json
import os
import time
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

FUELS = ["GASOLINA_95", "GASOLINA_98", "GASOLEO_A", "GASOLEO_PREMIUM", "GLP", "GNC"]
AVERAGES_URL = "https://preciosgasolina.es/datos/medias-diarias.json"
AVERAGE_CODES = {
    "gasolina_95": "GASOLINA_95",
    "gasolina_98": "GASOLINA_98",
    "gasoleo_a": "GASOLEO_A",
    "gasoleo_premium": "GASOLEO_PREMIUM",
    "glp": "GLP",
    "gnc": "GNC",
}
SNAPSHOT_DIR = "data/snapshots"
KEEP_DAYS = 120
TOP = 50
HISTORY_POINTS = 30
PERIODS = (7, 30)
# Reject obvious data-entry errors (e.g. 0.099 EUR/L) so they never top the rankings.
PRICE_RANGE = (600, 3500)


def load_snapshots():
    snaps = {}
    if os.path.isdir(SNAPSHOT_DIR):
        for name in sorted(os.listdir(SNAPSHOT_DIR)):
            if name.endswith(".json"):
                with open(os.path.join(SNAPSHOT_DIR, name), encoding="utf-8") as f:
                    snaps[date.fromisoformat(name[:-5])] = json.load(f)
    return snaps


def prune(snaps, today):
    cutoff = today - timedelta(days=KEEP_DAYS)
    for d in [d for d in snaps if d < cutoff]:
        os.remove(os.path.join(SNAPSHOT_DIR, f"{d.isoformat()}.json"))
        del snaps[d]


def valid(price):
    return price is not None and PRICE_RANGE[0] <= price <= PRICE_RANGE[1]


def entry(station, price, snaps, today, current_by_id, fuel_index):
    series = []
    for d in sorted(snaps)[-HISTORY_POINTS:]:
        row = snaps[d].get(station["id"])
        if row and valid(row[fuel_index]) and d != today:
            series.append([d.isoformat(), row[fuel_index]])
    series.append([today.isoformat(), price])
    return {
        "id": station["id"],
        "brand": station["brand"],
        "address": station["address"],
        "lat": station["lat"],
        "lng": station["lng"],
        "price": price,
        "history": series,
    }


def national_averages():
    try:
        req = urllib.request.Request(AVERAGES_URL, headers={"User-Agent": "Mozilla/5.0 (compatible; fuelapp-data/1.0)"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.load(resp)
    except Exception as e:  # noqa: BLE001
        print(f"averages unavailable: {e}")
        return {}
    out = {}
    for s in data.get("series", []):
        fuel = AVERAGE_CODES.get(s.get("combustible"))
        if fuel and s.get("slug") == "espana":
            out[fuel] = [[p[0], round(p[1] * 1000)] for p in s["puntos"]]
    return out


def main():
    with open("site/fuel.json", encoding="utf-8") as f:
        fuel = json.load(f)
    stations = fuel["stations"]
    today = datetime.fromtimestamp(fuel["updatedAt"] / 1000, ZoneInfo("Europe/Madrid")).date()

    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    snaps = load_snapshots()
    snapshot = {
        s["id"]: [s["prices"].get(f, 0) for f in FUELS]
        for s in stations
    }
    with open(os.path.join(SNAPSHOT_DIR, f"{today.isoformat()}.json"), "w", encoding="utf-8") as f:
        json.dump(snapshot, f, separators=(",", ":"))
    snaps[today] = snapshot
    prune(snaps, today)

    by_id = {s["id"]: s for s in stations}
    averages = national_averages()
    result = {
        "generatedAt": int(time.time() * 1000),
        "updatedAt": fuel["updatedAt"],
        "historyDays": len(snaps),
        "fuels": {},
    }
    for i, name in enumerate(FUELS):
        current = [(s, s["prices"].get(name)) for s in stations]
        current = [(s, p) for s, p in current if valid(p)]
        current.sort(key=lambda sp: (sp[1], sp[0]["id"]))
        block = {
            "cheapest": [entry(s, p, snaps, today, by_id, i) for s, p in current[:TOP]],
            "average": averages.get(name, []),
        }
        for days in PERIODS:
            # Compare against the oldest snapshot inside the window (needs at least one day of history).
            ref_dates = [d for d in snaps if today - timedelta(days=days) <= d < today]
            drops = []
            used = 0
            if ref_dates:
                ref_day = min(ref_dates)
                used = (today - ref_day).days
                ref = snaps[ref_day]
                for s, p in current:
                    row = ref.get(s["id"])
                    prev = row[i] if row else 0
                    if valid(prev) and p < prev:
                        drops.append((p - prev, s, p, prev))
                drops.sort(key=lambda t: (t[0], t[1]["id"]))
            items = []
            for delta, s, p, prev in drops[:TOP]:
                e = entry(s, p, snaps, today, by_id, i)
                e["prev"] = prev
                items.append(e)
            block[f"drops{days}"] = items
            block[f"drops{days}Days"] = used
        result["fuels"][name] = block

    with open("site/insights.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    size = os.path.getsize("site/insights.json")
    print(f"insights.json: {size} bytes, history days: {len(snaps)}")
    write_local(stations, snaps, today)


def write_local(stations, snaps, today):
    """Compact per-station reference prices so the app can rank any area locally.

    Only stations whose price changed since the reference day are listed; others have no delta.
    """
    refs = {}
    for days in PERIODS:
        ref_dates = [d for d in snaps if today - timedelta(days=days) <= d < today]
        refs[days] = (min(ref_dates), (today - min(ref_dates)).days) if ref_dates else (None, 0)
    fuels = {}
    for i, name in enumerate(FUELS):
        changed = {}
        for s in stations:
            p = s["prices"].get(name)
            if not valid(p):
                continue
            prev = []
            for days in PERIODS:
                ref_day = refs[days][0]
                row = snaps[ref_day].get(s["id"]) if ref_day else None
                v = row[i] if row else 0
                prev.append(v if valid(v) and v != p else 0)
            if any(prev):
                changed[s["id"]] = prev
        fuels[name] = changed
    out = {"days7": refs[7][1], "days30": refs[30][1], "fuels": fuels}
    with open("site/insights-local.json", "w", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"insights-local.json: {os.path.getsize('site/insights-local.json')} bytes")


if __name__ == "__main__":
    main()
