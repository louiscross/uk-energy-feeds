# uk-energy-feeds

Async Python clients and pure parsers for UK electricity tariffs, smart-meter usage, weather and solar irradiance forecasts, planned power cuts, and Met Office severe weather warnings.

These modules were extracted from a private UK smart-energy backend to serve as a standalone ingestion library. Every parser accepts raw API responses as plain dicts, CSV text, or XML strings and returns typed dataclasses, with `httpx.AsyncClient` isolated at the network edge.

## What is included

| Module | What it reads | Notes |
|---|---|---|
| `octopus` | Agile, Go, Cosy, Flux, Outgoing, and variable tariffs | Uses `api.oegb-kraken.energy`; prefers direct-debit rows and handles open-ended rates |
| `octopus_account` | Account supply details, MPANs, meter serials, agreements, and consumption | REST account lookup paired with Kraken GraphQL |
| `octopus_events` | Free Electricity (`power_up`), Saving Sessions / Power Ups, Weekend Happy Hours | Includes opt-in mutation and fallback to the account's own import MPAN |
| `octopus_dispatches` | Intelligent Octopus Go car charging slots (`flexPlannedDispatches`) | Handles per-device `KT-CT-4340` refusals without dropping other vehicles |
| `bright` | Half-hourly smart-meter consumption via Hildebrand Bright (Glowmarkt) | Passes `nulls=1` so missing readings are omitted rather than recorded as zero |
| `open_meteo` | Hourly UK weather forecasts in UTC | Temperature, wind, cloud cover, weather codes, and daily sunrise/sunset |
| `open_meteo_solar` | 51-member ECMWF IFS 0.25 ensemble global tilted irradiance | Outputs P10, P50, and P90 bands across roof arrays per member |
| `outages` | Planned power cuts from UK DNO open feeds | Covers NGED, UKPN, SSEN, Northern Powergrid, and SP Electricity North West |
| `storms` | Met Office UK severe weather warnings RSS | Maps postcodes to Met Office regions via postcodes.io |
| `geo` | UK postcode validation and Grid Supply Point region lookup | Coarse 0.1 degree coordinate rounding for forecast requests |
| `geocode` | OpenStreetMap Nominatim house lookup | House-level vs street-level match check |
| `sun_position` | Solar elevation in degrees from UTC time, latitude, and longitude | Pure maths, no external dependencies |

Coverage notes: SP Electricity North West's planned interruption feed requires an API key passed to `outages.refresh(..., enwl_api_key=...)` or set in `ENWL_API_KEY`. SP Energy Networks (regions D and N) is not read because its outage feed requires registration not yet configured here.

## Install

Requires Python 3.12 or newer.

```bash
pip install -e .
```

For tests, linting, and type checks:

```bash
pip install -e ".[dev]"
```

## Quick example

Read public Agile import rates for region `G` (North West) with no API key:

```python
import asyncio
from datetime import UTC, datetime, timedelta

from uk_energy_feeds.octopus import fetch_agile_rates


async def main() -> None:
    start = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    rates = await fetch_agile_rates("G", start, start + timedelta(hours=24))
    for slot in rates:
        print(f"{slot.valid_from:%H:%M} to {slot.valid_to:%H:%M} UTC: {slot.price_p:.2f} p/kWh")


asyncio.run(main())
```

There is also a small CLI script in `examples/fetch_agile_rates.py`:

```bash
python examples/fetch_agile_rates.py --region G --hours 24
```

## Development

```bash
ruff check src tests examples
mypy src
pytest -q
```

Licensed under the MIT License (see [LICENSE](LICENSE)).
