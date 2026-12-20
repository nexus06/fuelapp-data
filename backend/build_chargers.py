#!/usr/bin/env python3
"""Builds site/chargers.json: EV charging points in Spain merged from Open Charge Map and OpenStreetMap.

Open Charge Map needs a key (env OCM_API_KEY); without it only OpenStreetMap is used. OSM points that lie within
DEDUP_M metres of an OCM point are dropped. If every source fails, the previously published file is kept.
Neither source carries verified tariffs, so no prices are published.
"""
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; fuelapp-data/1.0; +https://github.com/nexus06/fuelapp-data)"
PUBLISHED = os.environ.get("PUBLISHED_URL", "https://nexus06.github.io/fuelapp-data/chargers.json")
OUT = os.path.join("site", "chargers.json")
MIN_POINTS = 2000
DEDUP_M = 60
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
OCM_TYPES = {25: "TYPE_2", 1036: "TYPE_2", 33: "CCS2", 2: "CHADEMO"}
OSM_SOCKETS = [("socket:type2", "TYPE_2"), ("socket:type2_combo", "CCS2"), ("socket:chademo", "CHADEMO")]


def http(url, data=None, timeout=240, attempts=3, ua=UA):
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": ua, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"fetch {url} failed ({e}), attempt {i + 1}", file=sys.stderr)
            time.sleep(5 * (i + 1))
    raise last


def clean(text):
    return " ".join((text or "").split()).strip()


def from_ocm(key):
    query = urllib.parse.urlencode({
        "key": key, "countrycode": "ES", "maxresults": 50000, "compact": "true", "verbose": "false",
    })
    pois = json.loads(http("https://api.openchargemap.io/v3/poi/?" + query))
    out = []
    for p in pois:
        addr = p.get("AddressInfo") or {}
        lat, lng = addr.get("Latitude"), addr.get("Longitude")
        if lat is None or lng is None:
            continue
        conns = {}
        for c in p.get("Connections") or []:
            t = OCM_TYPES.get(c.get("ConnectionTypeID"))
            if t:
                conns[t] = max(conns.get(t, 0), float(c.get("PowerKW") or 0))
        if not conns:
            continue
        op = clean((p.get("OperatorInfo") or {}).get("Title"))
        out.append({
            "id": f"ocm-{p['ID']}",
            "name": clean(addr.get("Title")) or op or "Punto de recarga",
            "op": op,
            "addr": ", ".join(x for x in (clean(addr.get("AddressLine1")), clean(addr.get("Town"))) if x),
            "lat": round(lat, 6), "lng": round(lng, 6),
            "h24": False,
            "c": [[t, kw] for t, kw in conns.items()],
            "note": clean(p.get("UsageCost")),
        })
    return out


def power_kw(raw):
    best = None
    for part in (raw or "").split(";"):
        text = part.strip().lower()
        digits = "".join(ch for ch in text if ch.isdigit() or ch in ".,").replace(",", ".")
        try:
            value = float(digits)
        except ValueError:
            continue
        if "mw" in text:
            value *= 1000
        elif "kw" not in text and (text.endswith("w") or value >= 1000):
            value /= 1000
        best = value if best is None else max(best, value)
    return best


def from_osm():
    selectors = "".join(f'nwr["amenity"="charging_station"]["{k}"](area.es);' for k, _ in OSM_SOCKETS)
    query = f'[out:json][timeout:240];area["ISO3166-1"="ES"][admin_level=2]->.es;({selectors});out center tags;'
    body = urllib.parse.urlencode({"data": query}).encode()
    last = None
    for url in OVERPASS:
        try:
            elements = json.loads(http(url, data=body, attempts=2, ua="fuelapp-data/1.0 (github.com/nexus06/fuelapp-data)"))["elements"]
            break
        except Exception as e:  # noqa: BLE001
            last = e
    else:
        raise last
    out = []
    for el in elements:
        tags = el.get("tags") or {}
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lng = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None or lng is None:
            continue
        fallback = power_kw(tags.get("charging_station:output"))
        conns = []
        for key, t in OSM_SOCKETS:
            if tags.get(key) in (None, "", "no"):
                continue
            conns.append([t, power_kw(tags.get(key + ":output")) or fallback or 0])
        if not conns:
            continue
        op = clean(tags.get("operator") or tags.get("network") or tags.get("brand"))
        street = " ".join(x for x in (tags.get("addr:street"), tags.get("addr:housenumber")) if x)
        fee = {"no": "OpenStreetMap indica que no tiene coste de uso.", "yes": "OpenStreetMap indica que es de pago."}
        out.append({
            "id": f"osm-{el['type'][0]}{el['id']}",
            "name": clean(tags.get("name")) or op or "Punto de recarga",
            "op": op,
            "addr": ", ".join(x for x in (street, clean(tags.get("addr:city"))) if x),
            "lat": round(lat, 6), "lng": round(lng, 6),
            "h24": clean(tags.get("opening_hours")) == "24/7",
            "c": conns,
            "note": fee.get(tags.get("fee"), ""),
        })
    return out


def merge(primary, secondary):
    cell = DEDUP_M / 111_000
    grid = {}
    for p in primary:
        grid.setdefault((int(p["lat"] / cell), int(p["lng"] / cell)), []).append(p)

    def near(p):
        cx, cy = int(p["lat"] / cell), int(p["lng"] / cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for q in grid.get((cx + dx, cy + dy), ()):
                    dlat = (p["lat"] - q["lat"]) * 111_000
                    dlng = (p["lng"] - q["lng"]) * 111_000 * math.cos(math.radians(p["lat"]))
                    if dlat * dlat + dlng * dlng < DEDUP_M * DEDUP_M:
                        return True
        return False

    return primary + [p for p in secondary if not near(p)]


def main():
    sources = {}
    key = os.environ.get("OCM_API_KEY", "").strip()
    if key:
        try:
            sources["Open Charge Map"] = from_ocm(key)
        except Exception as e:  # noqa: BLE001
            print(f"from_ocm failed: {e}", file=sys.stderr)
    else:
        print("OCM_API_KEY not set, using OpenStreetMap only")
    try:
        sources["OpenStreetMap"] = from_osm()
    except Exception as e:  # noqa: BLE001
        print(f"from_osm failed: {e}", file=sys.stderr)

    points = merge(sources.get("Open Charge Map", []), sources.get("OpenStreetMap", []))
    print({name: len(items) for name, items in sources.items()}, "merged", len(points))
    os.makedirs("site", exist_ok=True)
    if len(points) < MIN_POINTS:
        print("Too few chargers, keeping the previously published file", file=sys.stderr)
        try:
            previous = http(PUBLISHED, attempts=2)
            with open(OUT, "wb") as f:
                f.write(previous)
        except Exception as e:  # noqa: BLE001
            print(f"No previous chargers.json available: {e}", file=sys.stderr)
        return
    payload = {
        "source": " + ".join(sources),
        "generatedAt": int(time.time() * 1000),
        "chargers": points,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    main()
