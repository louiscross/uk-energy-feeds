"""Weather via Open-Meteo — the conditions behind the generation forecast.

Free, no key, no attribution requirement. This is display and explanation only:
the planner's input stays the watt-hour forecast from forecast.solar, because a
second opinion on the sky would be a second, unvalidated generation model.

Everything is nullable all the way down. A weather outage must degrade the panel
to "not available", never a plan to no plan.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import httpx

from solarclub.ingest.geo import coarse

API_URL = "https://api.open-meteo.com/v1/forecast"

HOURLY_FIELDS = (
    "temperature_2m",
    "cloud_cover",
    "precipitation_probability",
    "wind_speed_10m",
    "weather_code",
)
DAILY_FIELDS = ("weather_code", "temperature_2m_min", "temperature_2m_max", "sunrise", "sunset")


@dataclass(frozen=True, slots=True)
class WeatherPoint:
    """Conditions for the hour starting at ``start`` (UTC)."""

    start: datetime
    temp_c: float | None
    cloud_cover_pct: float | None
    precip_prob_pct: float | None
    wind_speed_ms: float | None
    weather_code: int | None


@dataclass(frozen=True, slots=True)
class WeatherDay:
    day: date
    sunrise: datetime | None
    sunset: datetime | None
    temp_min_c: float | None
    temp_max_c: float | None
    weather_code: int | None


def _as_float(values: list[Any] | None, i: int) -> float | None:
    if not values or i >= len(values) or values[i] is None:
        return None
    return float(values[i])


def _as_int(values: list[Any] | None, i: int) -> int | None:
    value = _as_float(values, i)
    return None if value is None else int(value)


def _as_utc(values: list[Any] | None, i: int) -> datetime | None:
    """Open-Meteo timestamps are naive local time unless timeformat says otherwise.

    We always request ``timezone=UTC``, so a naive string is UTC — stamp it
    rather than letting it default to the server's zone, which is the bug that
    made every date in the web app wrong once already.
    """
    if not values or i >= len(values) or values[i] is None:
        return None
    parsed = datetime.fromisoformat(str(values[i]))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def parse_forecast(payload: dict[str, Any]) -> tuple[list[WeatherPoint], list[WeatherDay]]:
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    points = [
        WeatherPoint(
            start=start,
            temp_c=_as_float(hourly.get("temperature_2m"), i),
            cloud_cover_pct=_as_float(hourly.get("cloud_cover"), i),
            precip_prob_pct=_as_float(hourly.get("precipitation_probability"), i),
            wind_speed_ms=_as_float(hourly.get("wind_speed_10m"), i),
            weather_code=_as_int(hourly.get("weather_code"), i),
        )
        for i in range(len(times))
        if (start := _as_utc(times, i)) is not None
    ]

    daily = payload.get("daily") or {}
    days = daily.get("time") or []
    forecast_days = [
        WeatherDay(
            day=date.fromisoformat(str(days[i])),
            sunrise=_as_utc(daily.get("sunrise"), i),
            sunset=_as_utc(daily.get("sunset"), i),
            temp_min_c=_as_float(daily.get("temperature_2m_min"), i),
            temp_max_c=_as_float(daily.get("temperature_2m_max"), i),
            weather_code=_as_int(daily.get("weather_code"), i),
        )
        for i in range(len(days))
    ]

    points.sort(key=lambda p: p.start)
    forecast_days.sort(key=lambda d: d.day)
    return points, forecast_days


async def fetch_weather(
    lat: float,
    lon: float,
    *,
    forecast_days: int = 3,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[WeatherPoint], list[WeatherDay]]:
    lat, lon = coarse(lat, lon)
    params = {
        "latitude": f"{lat}",
        "longitude": f"{lon}",
        "hourly": ",".join(HOURLY_FIELDS),
        "daily": ",".join(DAILY_FIELDS),
        # Ask for UTC and convert at the edge, so nothing downstream has to guess
        # which zone a bare timestamp is in.
        "timezone": "UTC",
        "wind_speed_unit": "ms",
        "forecast_days": str(forecast_days),
    }
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    try:
        resp = await client.get(API_URL, params=params)
        resp.raise_for_status()
        return parse_forecast(resp.json())
    finally:
        if owns_client:
            await client.aclose()


# WMO weather interpretation codes, as published by Open-Meteo. Grouped rather
# than transcribed one-for-one: "light drizzle" versus "moderate drizzle" is not
# a distinction anyone reads off a dashboard.
_CONDITIONS: list[tuple[range, str]] = [
    (range(0, 1), "Clear"),
    (range(1, 3), "Mostly clear"),
    (range(3, 4), "Overcast"),
    (range(45, 49), "Fog"),
    (range(51, 58), "Drizzle"),
    (range(61, 66), "Rain"),
    (range(66, 68), "Freezing rain"),
    (range(71, 78), "Snow"),
    (range(80, 83), "Showers"),
    (range(85, 87), "Snow showers"),
    (range(95, 100), "Thunderstorm"),
]


def condition_label(code: int | None) -> str | None:
    if code is None:
        return None
    for codes, label in _CONDITIONS:
        if code in codes:
            return label
    return None
