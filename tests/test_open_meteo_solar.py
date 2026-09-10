"""The Open-Meteo ensemble solar forecast: conventions and arithmetic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from solarclub.ingest.open_meteo_solar import (
    PERFORMANCE_RATIO,
    OpenMeteoSolarError,
    SolarArray,
    array_half_hours,
    combine,
    fetch_ensemble,
    member_series,
)

T12 = datetime(2026, 9, 11, 12, 0, tzinfo=UTC)
ARRAY = SolarArray(lat=51.5, lon=-0.1, tilt_deg=35, azimuth_deg=0, kwp=4.0)


def _payload(members: list[list[float | None]], start: datetime = T12) -> dict[str, object]:
    hours = len(members[0])
    hourly: dict[str, object] = {
        "time": [int((start + timedelta(hours=i)).timestamp()) for i in range(hours)]
    }
    for i, series in enumerate(members):
        key = "global_tilted_irradiance" if i == 0 else f"global_tilted_irradiance_member{i:02d}"
        hourly[key] = series
    return {"hourly": hourly}


def test_each_value_is_the_hour_before_its_timestamp() -> None:
    """Open-Meteo radiation is the "average of the preceding hour". A value
    stamped 12:00 is 11:00-12:00 — read as 12:00-13:00 it would put the sun an
    hour late, the Forecast.Solar bug over again."""
    ends, members = member_series(_payload([[500.0]]))
    slots = array_half_hours(ends, members, ARRAY)[0]
    assert set(slots) == {T12 - timedelta(hours=1), T12 - timedelta(minutes=30)}
    # 500 W/m2 on 4 kWp at the performance ratio, for half an hour each.
    expected = 500.0 * 4.0 * PERFORMANCE_RATIO * 0.5
    assert slots[T12 - timedelta(hours=1)] == pytest.approx(expected)


def test_percentiles_come_from_the_spread_of_members() -> None:
    # 11 members at 0, 100, ..., 1000 W/m2 for one hour.
    members = [[float(v)] for v in range(0, 1001, 100)]
    ends, series = member_series(_payload(members))
    slot = combine([array_half_hours(ends, series, ARRAY)])[0]
    unit = 4.0 * PERFORMANCE_RATIO * 0.5
    assert slot.p50_wh == pytest.approx(500.0 * unit)
    assert slot.p10_wh == pytest.approx(100.0 * unit)
    assert slot.p90_wh == pytest.approx(900.0 * unit)
    assert slot.p10_wh < slot.p50_wh < slot.p90_wh


def test_arrays_are_summed_per_member_before_the_percentiles() -> None:
    """Two roof faces share one sky. The P10 of the sum is not the sum of P10s."""
    east = [[0.0], [1000.0], [500.0]]
    west = [[1000.0], [0.0], [500.0]]
    e_ends, e = member_series(_payload(east))
    w_ends, w = member_series(_payload(west))
    slot = combine([array_half_hours(e_ends, e, ARRAY), array_half_hours(w_ends, w, ARRAY)])[0]
    # Every member totals 1000 W/m2 across the two faces: no spread at all.
    assert slot.p10_wh == pytest.approx(slot.p90_wh)


def test_a_missing_member_value_is_left_out_not_read_as_dark() -> None:
    members = [[None], [800.0], [800.0], [800.0]]
    ends, series = member_series(_payload(members))
    slot = combine([array_half_hours(ends, series, ARRAY)])[0]
    assert slot.p10_wh == pytest.approx(800.0 * 4.0 * PERFORMANCE_RATIO * 0.5)


def test_a_time_axis_that_is_not_unix_seconds_is_refused() -> None:
    with pytest.raises(OpenMeteoSolarError, match="unixtime"):
        member_series({"hourly": {"time": ["2026-09-11T12:00"], "global_tilted_irradiance": [1]}})


async def test_the_request_asks_for_the_arrays_plane_the_ensemble_and_unix_time() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_payload([[100.0], [200.0], [300.0]]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        slots = await fetch_ensemble([ARRAY], client=client)
    params = seen[0].url.params
    assert params["tilt"] == "35" and params["azimuth"] == "0"
    assert params["models"] == "ecmwf_ifs025"
    assert params["timeformat"] == "unixtime"
    assert len(slots) == 2
