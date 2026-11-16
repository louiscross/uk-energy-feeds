"""A flat Octopus rate is stored in half hours (16 Nov 2026).

a user's Outgoing Octopus (``OUTGOING-VAR-24-10-26``) is one open-ended rate,
12p since 1 Mar 2026. Stored whole, it was never read: rates are looked up by
when they begin, and one begun months before the window never is, so every
kWh he sold was priced at 0p. Its answer below is the shape Octopus gave."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

from solarclub.ingest.octopus import TariffRate, fetch_agile_rates, in_half_hours

FOREVER = datetime(9999, 12, 31, tzinfo=UTC)
NOW = datetime(2026, 11, 16, 18, 47, tzinfo=UTC)


async def test_outgoing_octopus_comes_back_in_the_windows_half_hours() -> None:
    def octopus(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "count": 2,
                "next": None,
                "results": [
                    {
                        "value_exc_vat": 12.0,
                        "value_inc_vat": 12.0,
                        "valid_from": "2026-03-01T00:00:00Z",
                        "valid_to": None,
                        "payment_method": None,
                    },
                    {
                        "value_exc_vat": 15.0,
                        "value_inc_vat": 15.0,
                        "valid_from": "2024-10-25T23:00:00Z",
                        "valid_to": "2026-03-01T00:00:00Z",
                        "payment_method": None,
                    },
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(octopus)) as client:
        rates = await fetch_agile_rates(
            "H", NOW, NOW + timedelta(hours=2), product="OUTGOING-VAR-24-10-26", client=client
        )

    assert [r.valid_from.strftime("%H:%M") for r in rates] == [
        "18:30",
        "19:00",
        "19:30",
        "20:00",
        "20:30",
    ]
    assert all(r.price_p == 12.0 for r in rates)
    assert all(r.valid_to - r.valid_from == timedelta(minutes=30) for r in rates)


def test_a_price_change_inside_the_window_is_kept() -> None:
    change = datetime(2026, 3, 1, tzinfo=UTC)
    rates = [
        TariffRate(datetime(2024, 10, 25, 23, tzinfo=UTC), change, 15.0),
        TariffRate(change, FOREVER, 12.0),
    ]
    out = in_half_hours(rates, change - timedelta(hours=1), change + timedelta(hours=1))

    assert [(r.valid_from.strftime("%H:%M"), r.price_p) for r in out] == [
        ("23:00", 15.0),
        ("23:30", 15.0),
        ("00:00", 12.0),
        ("00:30", 12.0),
    ]


def test_agile_and_go_bands_are_kept_as_they_are() -> None:
    day = datetime(2026, 11, 16, tzinfo=UTC)
    agile = TariffRate(day, day + timedelta(minutes=30), 21.3)
    go_peak = TariffRate(
        day + timedelta(hours=5, minutes=30), day + timedelta(days=1, minutes=30), 31.16
    )

    assert in_half_hours([agile, go_peak], day, day + timedelta(hours=2)) == [agile, go_peak]
