#!/usr/bin/env python3
"""Builds site/fuel.json, the fuel catalog served to the app through GitHub Pages.

Source order: MITECO official REST service, then the Gasolina hoy mirror. If both fail, the last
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

MITECO_URL = (
    "https://sedeaplicaciones.minetur.gob.es/ServiciosRESTCarburantes/"
    "PreciosCarburantes/EstacionesTerrestres/"
)
MIRROR_URL = "https://preciosgasolina.es/datos/gasolineras-hoy.csv"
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
    body, _ = fetch(MITECO_URL)
    data = json.loads(body.decode("utf-8-sig"))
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
    for source in (from_miteco, from_mirror):
        try:
            name, updated_ms, stations = source()
            if len(stations) > 1000:
                result = {
                    "source": name,
                    "updatedAt": updated_ms,
                    "generatedAt": int(time.time() * 1000),
                    "attribution": (
                        "Ministerio para la Transición Ecológica y el Reto Demográfico "
                        "(Geoportal de Gasolineras); mirror: Gasolina hoy (preciosgasolina.es, CC BY 4.0)"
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
