"""Solar generation forecast from Open-Meteo's ECMWF ensemble.

The default forecast for every real system without a Solcast key (``BUILD.md``
step 6). Replaces Forecast.Solar, whose free tier stopped short of the 48-hour
plan and whose P10/P90 band was a heuristic.

What it is:

* **Irradiance on the array's own plane** — ``global_tilted_irradiance`` for the
  array's tilt and azimuth (Open-Meteo's convention matches ours: 0 = south,
  -90 = east, 90 = west).
* **51 ensemble members** from ECMWF IFS 0.25° (``ecmwf_ifs025``), hourly. The
  P10/P50/P90 we store are percentiles across the members — real spread, not a
  band drawn around one number.
* **Energy for the hour *ending* at each timestamp.** Open-Meteo documents its
  radiation as "average of the preceding hour". Read as the hour starting there,
  every value would land an hour late — the exact mistake that put
  Forecast.Solar's sun two hours late (``b8a5980``). Timestamps are requested as
  Unix seconds, so no zone is ever inferred.

What is modelled, and labelled so: array output is irradiance times kWp times a
fixed performance ratio times the array's shading factor. The ratio stands in for
temperature, inverter, wiring and soiling losses; the planner's existing bias
correction then calibrates the whole chain against the system's own measured
generation. The forecast's ``source`` says ``open-meteo-ecmwf-ens`` so nothing
downstream can mistake it for a measurement.

Open-Meteo's free API is for non-commercial use; a paid plan is needed before
revenue (``BUILD.md`` step 6).
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from solarclub.ingest.geo import coarse

API = "https://ensemble-api.open-meteo.com/v1/ensemble"
MODEL = "ecmwf_ifs025"
SOURCE = "open-meteo-ecmwf-ens"
VARIABLE = "global_tilted_irradiance"
#: Fixed fraction of nameplate delivered per W/m² of plane-of-array irradiance
#: (1 kWp at 1000 W/m² → 850 W). A labelled modelling constant, calibrated in
#: use by the forecast bias correction, not a measurement.
PERFORMANCE_RATIO = 0.85
#: Days requested. Plans run 48 h and forecasts refresh every ~6 h, so a
#: forecast must reach at least 54 h ahead to cover the end of the last plan
#: made on it.
FORECAST_DAYS = 4

_SLOT = timedelta(minutes=30)
_HOUR = timedelta(hours=1)


class OpenMeteoSolarError(RuntimeError):
    """The ensemble could not be read without guessing."""


@dataclass(frozen=True, slots=True)
class SolarArray:
    lat: float
    lon: float
    tilt_deg: float
    azimuth_deg: float
    kwp: float
    shading_factor: float = 1.0


@dataclass(frozen=True, slots=True)
class EnsembleSlot:
    """Expected generation for the half hour starting at ``start`` (Wh)."""

    start: datetime
    p10_wh: float
    p50_wh: float
    p90_wh: float


def member_series(payload: dict[str, Any]) -> tuple[list[datetime], list[list[float | None]]]:
    """``(hour_ends, members)`` — each member a list aligned with ``hour_ends``.

    ``hour_ends`` are UTC instants marking the *end* of the hour each value
    averages. A member key is the control run (``global_tilted_irradiance``) or
    ``global_tilted_irradiance_memberNN``.
    """
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        reason = payload.get("reason") if isinstance(payload, dict) else None
        raise OpenMeteoSolarError(f"no hourly data ({reason or 'unexpected response'})")
    times = hourly.get("time")
    if not isinstance(times, list) or not times:
        raise OpenMeteoSolarError("no time axis")
    if not all(isinstance(t, int | float) for t in times):
        raise OpenMeteoSolarError("time axis is not Unix seconds; request timeformat=unixtime")
    ends = [datetime.fromtimestamp(int(t), tz=UTC) for t in times]
    members = [
        list(values)
        for key, values in hourly.items()
        if key == VARIABLE or key.startswith(f"{VARIABLE}_member")
        if isinstance(values, list) and len(values) == len(ends)
    ]
    if not members:
        raise OpenMeteoSolarError(f"no {VARIABLE} series in the response")
    return ends, members


def array_half_hours(
    ends: Sequence[datetime], members: Sequence[Sequence[float | None]], array: SolarArray
) -> list[dict[datetime, float]]:
    """Per member: Wh per half-hour slot for one array.

    Each hourly value is the mean irradiance over ``(end - 1h, end]``, so its
    energy is split evenly between the two half hours of that hour. A missing
    value (``null``) leaves that member's two slots out rather than zero — a
    member with a hole must not drag the percentiles towards dark.
    """
    watts_per_wm2 = array.kwp * PERFORMANCE_RATIO * array.shading_factor
    out: list[dict[datetime, float]] = []
    for series in members:
        slots: dict[datetime, float] = {}
        for end, gti in zip(ends, series, strict=True):
            if gti is None:
                continue
            half_wh = max(0.0, float(gti)) * watts_per_wm2 * 0.5  # W over half an hour
            start = end - _HOUR
            slots[start] = half_wh
            slots[start + _SLOT] = half_wh
        out.append(slots)
    return out


def combine(per_array: Sequence[list[dict[datetime, float]]]) -> list[EnsembleSlot]:
    """Sum arrays member by member, then take percentiles across members.

    Percentiles of the sum, not the sum of percentiles: two roof faces are lit
    by the same sky, so adding their P10s would describe a day darker than any
    member forecast.
    """
    if not per_array:
        return []
    n_members = min(len(a) for a in per_array)
    totals: list[dict[datetime, float]] = [defaultdict(float) for _ in range(n_members)]
    keys: set[datetime] = set()
    for arr in per_array:
        for m in range(n_members):
            for start, wh in arr[m].items():
                totals[m][start] += wh
                keys.add(start)
    out: list[EnsembleSlot] = []
    for start in sorted(keys):
        # Only members that cover this slot on every array.
        values = sorted(
            totals[m][start] for m in range(n_members) if all(start in arr[m] for arr in per_array)
        )
        if len(values) < 3:
            continue
        deciles = statistics.quantiles(values, n=10, method="inclusive")
        out.append(
            EnsembleSlot(
                start=start,
                p10_wh=deciles[0],
                p50_wh=statistics.median(values),
                p90_wh=deciles[-1],
            )
        )
    return out


async def fetch_ensemble(
    arrays: Sequence[SolarArray], *, client: httpx.AsyncClient | None = None
) -> list[EnsembleSlot]:
    """One request per array orientation; slots summed across arrays."""
    owns = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    try:
        per_array = []
        for a in arrays:
            lat, lon = coarse(a.lat, a.lon)
            resp = await client.get(
                API,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "hourly": VARIABLE,
                    "tilt": a.tilt_deg,
                    "azimuth": a.azimuth_deg,
                    "models": MODEL,
                    "forecast_days": FORECAST_DAYS,
                    "timeformat": "unixtime",
                },
            )
            if resp.status_code >= 400:
                raise OpenMeteoSolarError(f"HTTP {resp.status_code}: {resp.text[:160]}")
            ends, members = member_series(resp.json())
            per_array.append(array_half_hours(ends, members, a))
        return combine(per_array)
    except httpx.HTTPError as exc:
        raise OpenMeteoSolarError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        if owns:
            await client.aclose()
