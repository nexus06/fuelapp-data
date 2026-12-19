# fuelapp-data

Daily fuel price catalog for Spain, consumed by the FuelApp Android app.

A GitHub Actions workflow (`.github/workflows/fuel-data.yml`) runs once a day, builds `fuel.json` with
`backend/build_fuel.py` and publishes it with GitHub Pages at
`https://nexus06.github.io/fuelapp-data/fuel.json`.

Sources, in order: MITECO official REST service, then the Gasolina hoy mirror. If both fail the last published
file is kept. Prices are integers in thousandths of a euro per unit (1459 = 1.459 EUR/L).

## Attribution

- Ministerio para la Transición Ecológica y el Reto Demográfico (Geoportal de Gasolineras).
- Mirror: Gasolina hoy (preciosgasolina.es), CC BY 4.0.
