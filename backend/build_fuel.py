#!/usr/bin/env python3
"""Builds site/fuel.json, the fuel catalog served to the app through GitHub Pages.

Source order: MITECO official REST service, then davito.es, then the Gasolina hoy mirror. If all fail, the last
published file is kept so the app never loses its data source.

Prices are integers in thousandths of a euro per unit (1459 = 1.459 EUR/L).
"""
import csv
import io
import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

MITECO_URLS = [
    "https://energia.serviciosmin.gob.es/ServiciosRESTCarburantes/PreciosCarburantes/EstacionesTerrestres/",
    "https://sedeaplicaciones.minetur.gob.es/ServiciosRESTCarburantes/PreciosCarburantes/EstacionesTerrestres/",
]
MIRROR_URL = "https://preciosgasolina.es/datos/gasolineras-hoy.csv"
DAVITO_URL = "https://davito.es/api/gasolineras/v1/compacto"
MATCH_DEG = 0.0004
DAVITO_FUELS = {
    "gasolina95": "GASOLINA_95",
    "gasolina98": "GASOLINA_98",
    "diesel": "GASOLEO_A",
    "diesel_premium": "GASOLEO_PREMIUM",
    "glp": "GLP",
}
PUBLISHED_URL = os.environ.get("PUBLISHED_URL", "https://nexus06.github.io/fuelapp-data/fuel.json")
OUT_DIR = "site"
UA = "Mozilla/5.0 (compatible; fuelapp-data/1.0)"
LAT_RANGE = (27.0, 44.5)
LNG_RANGE = (-19.0, 5.5)

MITECO_FUELS = {
    "Precio Gasolina 95 E5": "GASOLINA_95",
    "Precio Gasolina 98 E5": "GASOLINA_98",
    "Precio Gasoleo A": "GASOLEO_A",
    "Precio Gasoleo Premium": "GASOLEO_PREMIUM",
    "Precio Gases licuados del petróleo": "GLP",
    "Precio Gas Natural Comprimido": "GNC",
    "Precio Hidrogeno": "HIDROGENO",
}
MIRROR_FUELS = {
    "gasolina_95_eur_l": "GASOLINA_95",
    "gasolina_98_eur_l": "GASOLINA_98",
    "gasoleo_a_eur_l": "GASOLEO_A",
    "gasoleo_premium_eur_l": "GASOLEO_PREMIUM",
    "glp_eur_l": "GLP",
    "gnc_eur_kg": "GNC",
}


def fetch(url, attempts=3):
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read(), resp.headers
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"fetch {url} failed ({e}), attempt {i + 1}", file=sys.stderr)
            time.sleep(5 * (i + 1))
    raise last


def num(raw):
    if raw is None:
        return None
    raw = str(raw).strip().replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def milli(raw):
    value = num(raw)
    if value is None or value <= 0:
        return None
    return round(value * 1000)


def station(sid, brand, address, city, lat, lng, h24, prices):
    if not sid or lat is None or lng is None or not prices:
        return None
    if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LNG_RANGE[0] <= lng <= LNG_RANGE[1]):
        return None
    return {
        "id": sid,
        "brand": brand,
        "address": ", ".join(p for p in (address, city) if p),
        "lat": lat,
        "lng": lng,
        "h24": h24,
        "prices": prices,
    }


def from_miteco():
    data = None
    for url in MITECO_URLS:
        try:
            body, _ = fetch(url, attempts=2)
            data = json.loads(body.decode("utf-8-sig"))
            if not data.get("ListaEESSPrecio"):
                raise ValueError("empty station list")
            print(f"MITECO answered at {url}")
            break
        except Exception as e:  # noqa: BLE001
            print(f"MITECO {url} unavailable: {e}", file=sys.stderr)
    if data is None:
        raise RuntimeError("MITECO unavailable at every known domain")
    updated = datetime.strptime(data["Fecha"].strip(), "%d/%m/%Y %H:%M:%S")
    updated_ms = int(updated.replace(tzinfo=ZoneInfo("Europe/Madrid")).timestamp() * 1000)
    out = []
    for row in data["ListaEESSPrecio"]:
        prices = {fuel: m for col, fuel in MITECO_FUELS.items() if (m := milli(row.get(col)))}
        s = station(
            (row.get("IDEESS") or "").strip(),
            (row.get("Rótulo") or "").strip(),
            (row.get("Dirección") or "").strip(),
            (row.get("Municipio") or "").strip(),
            num(row.get("Latitud")),
            num(row.get("Longitud (WGS84)")),
            "24H" in (row.get("Horario") or "").upper(),
            prices,
        )
        if s:
            out.append(s)
    return "MITECO", updated_ms, out


def from_davito():
    """davito.es compact feed. Its ids are internal, so stations are matched by position to the ministry ids
    of the last published catalog to keep favorites working; unmatched stations get a `dv-` id."""
    body, _ = fetch(DAVITO_URL)
    data = json.loads(body.decode("utf-8-sig"))
    updated_ms = int(datetime.fromisoformat(data["datos_actualizados"]).timestamp() * 1000)
    cols = {name: i for i, name in enumerate(data["columnas"])}

    ref_body, _ = fetch(PUBLISHED_URL)
    grid = {}
    for ref in json.loads(ref_body)["stations"]:
        grid.setdefault((round(ref["lat"] / 0.0005), round(ref["lng"] / 0.0005)), []).append(ref)
    used = set()

    def match(lat, lng):
        cx, cy = round(lat / 0.0005), round(lng / 0.0005)
        best, best_d = None, MATCH_DEG * MATCH_DEG
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ref in grid.get((cx + dx, cy + dy), ()):
                    d = (ref["lat"] - lat) ** 2 + (ref["lng"] - lng) ** 2
                    if d < best_d and ref["id"] not in used:
                        best, best_d = ref, d
        return best

    out = []
    for row in data["filas"]:
        lat, lng = row[cols["lat"]], row[cols["lon"]]
        prices = {fuel: m for col, fuel in DAVITO_FUELS.items() if (m := milli(row[cols[col]]))}
        if lat is None or lng is None or not prices:
            continue
        ref = match(lat, lng)
        if ref:
            used.add(ref["id"])
        s = station(
            ref["id"] if ref else f"dv-{row[cols['id']]}",
            (row[cols["rotulo"]] or "").strip(),
            (row[cols["direccion"]] or "").strip(),
            (row[cols["localidad"]] or "").strip(),
            lat,
            lng,
            "24H" in (row[cols["horario"]] or "").upper(),
            prices,
        )
        if s:
            out.append(s)
    return "davito.es", updated_ms, out


def from_mirror():
    body, headers = fetch(MIRROR_URL)
    updated_ms = int(time.time() * 1000)
    last_modified = headers.get("Last-Modified")
    if last_modified:
        from email.utils import parsedate_to_datetime

        updated_ms = int(parsedate_to_datetime(last_modified).timestamp() * 1000)
    out = []
    text = "\n".join(l for l in body.decode("utf-8-sig").splitlines() if not l.startswith("#"))
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if isinstance(v, (str, type(None))) and k}
        prices = {fuel: m for col, fuel in MIRROR_FUELS.items() if (m := milli(row.get(col)))}
        s = station(
            row.get("id_ministerio", ""),
            row.get("marca") or row.get("rotulo", ""),
            row.get("direccion", ""),
            row.get("municipio", ""),
            num(row.get("latitud")),
            num(row.get("longitud")),
            row.get("abierta_24h", "").lower() == "si",
            prices,
        )
        if s:
            out.append(s)
    return "Gasolina hoy", updated_ms, out


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    result = None
    for source in (from_miteco, from_davito, from_mirror):
        try:
            name, updated_ms, stations = source()
            if len(stations) > 1000:
                result = {
                    "source": name,
                    "updatedAt": updated_ms,
                    "generatedAt": int(time.time() * 1000),
                    "attribution": (
                        "Ministerio para la Transición Ecológica y el Reto Demográfico "
                        "(Geoportal de Gasolineras); respaldo: davito.es y Gasolina hoy (preciosgasolina.es, CC BY 4.0)"
                    ),
                    "stations": stations,
                }
                break
            print(f"{source.__name__}: only {len(stations)} stations, ignoring", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"{source.__name__} failed: {e}", file=sys.stderr)

    path = os.path.join(OUT_DIR, "fuel.json")
    if result is None:
        print("All sources failed, keeping the previously published file", file=sys.stderr)
        body, _ = fetch(PUBLISHED_URL)
        with open(path, "wb") as f:
            f.write(body)
        return
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Wrote {len(result['stations'])} stations from {result['source']}")


if __name__ == "__main__":
    main()
