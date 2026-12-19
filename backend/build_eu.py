#!/usr/bin/env python3
"""Builds one fuel catalog per country (site/eu/<cc>.json) in the same format as site/fuel.json.

Sources are the official open-data feeds of each country. A country that fails keeps its previously published file,
so one broken feed never empties the app. Prices are integer thousandths of a euro (1459 = 1.459 EUR/L).
"""
import csv
import io
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

UA = "Mozilla/5.0 (compatible; fuelapp-data/1.0; +https://github.com/nexus06/fuelapp-data)"
PUBLISHED_BASE = os.environ.get("PUBLISHED_BASE", "https://nexus06.github.io/fuelapp-data/eu/")
OUT_DIR = os.path.join("site", "eu")
MIN_STATIONS = {"fr": 5000, "it": 10000, "pt": 1000, "at": 300}
PRICE_RANGE = (600, 3500)


def fetch(url, attempts=3, timeout=90):
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"fetch {url} failed ({e}), attempt {i + 1}", file=sys.stderr)
            time.sleep(4 * (i + 1))
    raise last


def num(raw):
    try:
        return float(str(raw).strip().replace(",", ".").replace("€", ""))
    except ValueError:
        return None


def milli(raw):
    value = num(raw)
    if value is None or value <= 0:
        return None
    price = round(value * 1000)
    return price if PRICE_RANGE[0] <= price <= PRICE_RANGE[1] else None


def clean(text):
    return " ".join((text or "").split()).strip()


def title(text):
    text = clean(text)
    return text.title() if text.isupper() else text


def make(sid, brand, address, lat, lng, h24, prices):
    if not prices or lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return {"id": sid, "brand": brand, "address": address, "lat": lat, "lng": lng, "h24": h24, "prices": prices}


# France: prix-carburants.gouv.fr instant feed (zip with one XML). Coordinates are degrees * 100000.
def from_france():
    raw = fetch("https://donnees.roulez-eco.fr/opendata/instantane", timeout=180)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        xml = z.read(z.namelist()[0])
    names = {"Gazole": "GASOLEO_A", "SP95": "GASOLINA_95", "E10": "GASOLINA_95", "SP98": "GASOLINA_98", "GPLc": "GLP"}
    stations = []
    for pdv in ET.fromstring(xml).iter("pdv"):
        prices = {}
        for p in pdv.findall("prix"):
            fuel = names.get(p.get("nom"))
            price = milli(p.get("valeur"))
            if fuel and price and (fuel not in prices or price < prices[fuel]):
                prices[fuel] = price
        lat, lng = num(pdv.get("latitude")), num(pdv.get("longitude"))
        if lat is None or lng is None:
            continue
        horaires = pdv.find("horaires")
        h24 = horaires is not None and horaires.get("automate-24-24") == "1"
        city = title(pdv.findtext("ville"))
        address = ", ".join(x for x in (title(pdv.findtext("adresse")), city) if x)
        s = make(f"fr-{pdv.get('id')}", city or "Station", address, lat / 100000, lng / 100000, h24, prices)
        if s:
            stations.append(s)
    return stations


# Italy: MIMIT open data. Two ';' CSVs, each starting with an extraction-date line before the header.
def italy_rows(url):
    text = fetch(url, timeout=180).decode("utf-8", errors="replace")
    lines = text.splitlines()
    if lines and "idImpianto" not in lines[0]:
        lines = lines[1:]
    # The ministry switched from ';' to '|' in February 2026; detect it from the header.
    delimiter = "|" if lines and "|" in lines[0] else ";"
    return csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter)


def italy_fuel(desc):
    d = desc.lower()
    if d in ("benzina", "benzina self"):
        return "GASOLINA_95"
    if d in ("gasolio", "gasolio self"):
        return "GASOLEO_A"
    if d == "gpl":
        return "GLP"
    if d == "metano":
        return "GNC"
    if "blue diesel" in d or "premium diesel" in d or "diesel+" in d or "gasolio premium" in d or "gasolio speciale" in d:
        return "GASOLEO_PREMIUM"
    if "blue super" in d or "benzina speciale" in d or "benzina plus" in d or d in ("super", "supreme"):
        return "GASOLINA_98"
    return None


def from_italy():
    prices_by_id = {}
    for row in italy_rows("https://www.mimit.gov.it/images/exportCSV/prezzo_alle_8.csv"):
        fuel = italy_fuel(clean(row.get("descCarburante")))
        price = milli(row.get("prezzo"))
        if not fuel or not price:
            continue
        slot = prices_by_id.setdefault(row.get("idImpianto"), {})
        # Self-service is the headline price in Italy; keep the cheapest offer per fuel.
        if fuel not in slot or price < slot[fuel]:
            slot[fuel] = price
    stations = []
    for row in italy_rows("https://www.mimit.gov.it/images/exportCSV/anagrafica_impianti_attivi.csv"):
        sid = row.get("idImpianto")
        prices = prices_by_id.get(sid)
        lat, lng = num(row.get("Latitudine")), num(row.get("Longitudine"))
        if not prices or lat is None or lng is None:
            continue
        address = ", ".join(x for x in (title(row.get("Indirizzo")), title(row.get("Comune"))) if x)
        brand = title(row.get("Bandiera")) or title(row.get("Gestore")) or "Distributore"
        s = make(f"it-{sid}", brand, address, lat, lng, False, prices)
        if s:
            stations.append(s)
    return stations


# Portugal: DGEG. One query per fuel returns every station with that fuel's price.
PT_FUELS = {
    "GASOLEO_A": "2101",
    "GASOLINA_95": "3201",
    "GASOLINA_98": "3400",
    "GASOLEO_PREMIUM": "2105",
    "GLP": "1120",
}


def from_portugal():
    stations = {}
    for fuel, code in PT_FUELS.items():
        url = (
            "https://precoscombustiveis.dgeg.gov.pt/api/PrecoComb/PesquisarPostos"
            f"?idsTiposComb={code}&idMarca=&idTipoPosto=&idDistrito=&idsMunicipios=&qtdPorPagina=10000&pagina=1"
        )
        rows = json.loads(fetch(url, timeout=120)).get("resultado") or []
        print(f"pt {fuel}: {len(rows)} rows; sample keys: {sorted(rows[0].keys()) if rows else '-'}", file=sys.stderr)
        for r in rows:
            price = milli(r.get("Preco"))
            lat, lng = num(r.get("Latitude")), num(r.get("Longitude"))
            if not price or lat is None or lng is None:
                continue
            address = ", ".join(x for x in (title(r.get("Morada")), title(r.get("Localidade") or r.get("Municipio"))) if x)
            s = stations.setdefault(
                f"pt-{r.get('Id')}",
                make(f"pt-{r.get('Id')}", title(r.get("Marca")) or title(r.get("Nome")) or "Posto", address, lat, lng, False, {fuel: price}),
            )
            if s:
                s["prices"][fuel] = price
    return [s for s in stations.values() if s]


# Austria: E-Control only offers nearest-station search, so sweep a grid and merge the results.
AT_FUELS = {"DIE": "GASOLEO_A", "SUP": "GASOLINA_95"}


def from_austria():
    stations = {}
    failures = 0
    lat = 46.4
    while lat <= 49.1:
        lng = 9.5
        while lng <= 17.2:
            for code, fuel in AT_FUELS.items():
                url = (
                    "https://api.e-control.at/sprit/1.0/search/gas-stations/by-address"
                    f"?latitude={lat:.3f}&longitude={lng:.3f}&fuelType={code}&includeClosed=false"
                )
                try:
                    rows = json.loads(fetch(url, attempts=1, timeout=10))
                    failures = 0
                except Exception:  # noqa: BLE001
                    failures += 1
                    if failures >= 4 and not stations:
                        raise RuntimeError("E-Control API unreachable")
                    continue
                for r in rows:
                    loc = r.get("location") or {}
                    price = next((milli(p.get("amount")) for p in r.get("prices", []) if p.get("fuelType") == code), None)
                    if not price or loc.get("latitude") is None:
                        continue
                    sid = f"at-{r.get('id')}"
                    address = ", ".join(x for x in (clean(loc.get("address")), clean(loc.get("city"))) if x)
                    s = stations.setdefault(sid, make(sid, title(r.get("name")) or "Tankstelle", address, loc["latitude"], loc["longitude"], False, {fuel: price}))
                    if s:
                        s["prices"][fuel] = price
                time.sleep(0.1)
            lng += 0.2
        lat += 0.15
    return list(stations.values())


COUNTRIES = {
    "fr": (from_france, "Prix des carburants en France (data.gouv.fr, Licence Ouverte)"),
    "it": (from_italy, "Osservatorio prezzi carburanti, MIMIT (IODL 2.0)"),
    "pt": (from_portugal, "DGEG - Direção-Geral de Energia e Geologia"),
    # Austria is disabled: the E-Control API is unreliable from CI runners and the sweep is too slow.
}


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    only = set(sys.argv[1:])
    for cc, (source, attribution) in COUNTRIES.items():
        if only and cc not in only:
            continue
        path = os.path.join(OUT_DIR, f"{cc}.json")
        try:
            stations = source()
            if len(stations) < MIN_STATIONS[cc]:
                raise RuntimeError(f"only {len(stations)} stations")
            now = int(time.time() * 1000)
            body = {"source": cc, "updatedAt": now, "generatedAt": now, "attribution": attribution, "stations": stations}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(body, f, ensure_ascii=False, separators=(",", ":"))
            print(f"{cc}: wrote {len(stations)} stations")
        except Exception as e:  # noqa: BLE001
            print(f"{cc}: FAILED ({e}); keeping previously published file", file=sys.stderr)
            try:
                with open(path, "wb") as f:
                    f.write(fetch(PUBLISHED_BASE + f"{cc}.json", attempts=1))
            except Exception as e2:  # noqa: BLE001
                print(f"{cc}: no previous file either ({e2})", file=sys.stderr)


if __name__ == "__main__":
    main()
