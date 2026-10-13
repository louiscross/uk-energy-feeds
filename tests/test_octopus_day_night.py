"""An Octopus product with no half-hourly rates is priced from its day and night
rates (#373, Track A). Since 1 Oct 2026 Intelligent Octopus Go
(``IOG-SMB-FIX-12M-26-10-01``) publishes only those two, with its cheap hours
in its description; an owner on it connected, the backend found no prices, and no plan
was ever made. The answers below are the shapes Octopus gave on 13 Oct 2026."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

from solarclub.ingest.octopus import (
    TariffRate,
    day_night_slots,
    fetch_agile_rates,
    off_peak_window,
)

IOG = "IOG-SMB-FIX-12M-26-10-01"
CODE = f"E-1R-{IOG}-C"
DESCRIPTION = (
    "With Intelligent Octopus Go EV tariff, you have access to a super low electricity rate "
    "between 23:30 - 05:30 every night, plus it smart-charges your car at the cheapest and "
    "greenest times.  This tariff has a £50 exit fee"
)
FOREVER = datetime(9999, 12, 31, tzinfo=UTC)
SINCE = datetime(2026, 9, 30, 23, tzinfo=UTC)


def _rate(p: float) -> dict[str, object]:
    return {
        "value_exc_vat": p,
        "value_inc_vat": p,
        "valid_from": "2026-09-30T23:00:00Z",
        "valid_to": None,
        "payment_method": None,
    }


def test_the_window_is_read_from_the_description() -> None:
    assert off_peak_window(DESCRIPTION) == (23 * 60 + 30, 5 * 60 + 30)
    assert off_peak_window("Cheap from 00:30 to 04:30.") == (30, 270)
    assert off_peak_window("Prices change every half hour.") is None


def test_the_night_rate_runs_past_midnight_in_uk_time() -> None:
    day, night = [TariffRate(SINCE, FOREVER, 35.881)], [TariffRate(SINCE, FOREVER, 7.6)]
    # 13 Oct is British Summer Time: 23:30 UK is 22:30 UTC, 05:30 UK is 04:30 UTC.
    start = datetime(2026, 10, 13, 20, tzinfo=UTC)
    slots = day_night_slots(start, start + timedelta(hours=12), (1410, 330), day, night)
    assert len(slots) == 24
    cheap = [s.valid_from for s in slots if s.price_p == 7.6]
    assert cheap[0] == datetime(2026, 10, 13, 22, 30, tzinfo=UTC)
    assert cheap[-1] == datetime(2026, 10, 14, 4, 0, tzinfo=UTC)
    assert len(cheap) == 12


def test_the_window_follows_the_clocks_going_back() -> None:
    day, night = [TariffRate(SINCE, FOREVER, 30.0)], [TariffRate(SINCE, FOREVER, 7.0)]
    # 25 Oct 2026 the clocks go back: from then 23:30 UK is 23:30 UTC.
    start = datetime(2026, 10, 26, 20, tzinfo=UTC)
    slots = day_night_slots(start, start + timedelta(hours=12), (1410, 330), day, night)
    cheap = [s.valid_from for s in slots if s.price_p == 7.0]
    assert cheap[0] == datetime(2026, 10, 26, 23, 30, tzinfo=UTC)
    assert cheap[-1] == datetime(2026, 10, 27, 5, 0, tzinfo=UTC)


def test_a_half_hour_neither_rate_covers_is_left_out() -> None:
    later = datetime(2026, 10, 14, 0, tzinfo=UTC)
    day, night = [TariffRate(later, FOREVER, 30.0)], [TariffRate(later, FOREVER, 7.0)]
    start = datetime(2026, 10, 13, 22, tzinfo=UTC)
    slots = day_night_slots(start, start + timedelta(hours=4), (1410, 330), day, night)
    assert slots[0].valid_from == later


async def test_intelligent_octopus_go_is_priced_from_its_day_and_night_rates() -> None:
    def octopus(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/standard-unit-rates/"):
            return httpx.Response(200, json={"count": 0, "next": None, "results": []})
        if path.endswith("/day-unit-rates/"):
            return httpx.Response(200, json={"count": 1, "next": None, "results": [_rate(35.881)]})
        if path.endswith("/night-unit-rates/"):
            return httpx.Response(200, json={"count": 1, "next": None, "results": [_rate(7.6)]})
        if path == f"/v1/products/{IOG}/":
            return httpx.Response(200, json={"code": IOG, "description": DESCRIPTION})
        return httpx.Response(404)

    start = datetime(2026, 10, 13, 20, tzinfo=UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(octopus)) as client:
        rates = await fetch_agile_rates(
            "C", start, start + timedelta(hours=36), product=IOG, client=client
        )
    assert len(rates) == 72
    assert {r.price_p for r in rates} == {35.881, 7.6}


async def test_a_product_with_neither_is_still_left_unpriced() -> None:
    """No half-hourly rates and no day and night rates (a 404): nothing is
    made up, as before."""

    def octopus(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/standard-unit-rates/"):
            return httpx.Response(200, json={"count": 0, "next": None, "results": []})
        if request.url.path.endswith("/products/AGILE-24-10-01/"):
            return httpx.Response(200, json={"description": "Peak 16:00 - 19:00."})
        return httpx.Response(404)

    start = datetime(2026, 10, 13, 20, tzinfo=UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(octopus)) as client:
        assert await fetch_agile_rates("C", start, start + timedelta(hours=4), client=client) == []
