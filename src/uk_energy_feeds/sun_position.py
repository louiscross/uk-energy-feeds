"""Where the sun is in the sky at a place and moment.

NOAA's general solar position formulas (the fractional-year series for the
equation of time and declination), good to a fraction of a degree, which is all
"is the sun up" needs. Pure: no clock, no network.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime


def elevation_deg(latitude: float, longitude: float, at: datetime) -> float:
    """The sun's height above the horizon in degrees (negative below it) at
    ``latitude``/``longitude`` (degrees, east positive) at ``at``, which must
    carry its zone."""
    if at.tzinfo is None:
        raise ValueError("the moment must carry its zone")
    t = at.astimezone(UTC)
    days = 366 if t.year % 4 == 0 and (t.year % 100 != 0 or t.year % 400 == 0) else 365
    hour = t.hour + t.minute / 60.0 + t.second / 3600.0
    g = 2.0 * math.pi / days * (t.timetuple().tm_yday - 1 + (hour - 12.0) / 24.0)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(g)
        - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g)
        - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.00148 * math.sin(3 * g)
    )
    true_solar_min = hour * 60.0 + eqtime + 4.0 * longitude
    hour_angle = math.radians(true_solar_min / 4.0 - 180.0)
    lat = math.radians(latitude)
    cos_zenith = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(
        hour_angle
    )
    return 90.0 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))


def is_up(latitude: float, longitude: float, at: datetime) -> bool:
    """Whether the sun is above the horizon there and then."""
    return elevation_deg(latitude, longitude, at) > 0.0
