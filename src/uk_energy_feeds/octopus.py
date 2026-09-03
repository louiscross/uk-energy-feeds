"""Octopus Energy tariff rates.

Agile unit rates are a free, public, unauthenticated REST endpoint. Rates are
half-hourly and inclusive of VAT, in pence per kWh. The next day's rates are
usually published by ~16:00 UK time.

Region letters (``A``-``P``) map to the 14 GB distribution regions; the caller
supplies the right one per install.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from dateutil import parser as dtparser

API_ROOT = "https://api.octopus.energy/v1"
DEFAULT_AGILE_PRODUCT = "AGILE-24-04-03"
DEFAULT_OUTGOING_PRODUCT = "AGILE-OUTGOING-19-05-13"


@dataclass(frozen=True, slots=True)
class TariffRate:
    valid_from: datetime
    valid_to: datetime
    price_p: float  # pence per kWh, incl. VAT


def _tariff_code(product: str, region: str) -> str:
    return f"E-1R-{product}-{region.upper()}"


def parse_unit_rates(payload: dict[str, Any]) -> list[TariffRate]:
    """Turn a ``standard-unit-rates`` response into sorted :class:`TariffRate`s."""
    rates = [
        TariffRate(
            valid_from=dtparser.isoparse(r["valid_from"]),
            valid_to=dtparser.isoparse(r["valid_to"]),
            price_p=float(r["value_inc_vat"]),
        )
        for r in payload.get("results", [])
    ]
    rates.sort(key=lambda r: r.valid_from)
    return rates


async def fetch_agile_rates(
    region: str,
    period_from: datetime,
    period_to: datetime,
    *,
    product: str = DEFAULT_AGILE_PRODUCT,
    client: httpx.AsyncClient | None = None,
) -> list[TariffRate]:
    """Fetch half-hourly Agile import rates for ``region`` over a window.

    Handles the API's forward pagination.
    """
    code = _tariff_code(product, region)
    url = f"{API_ROOT}/products/{product}/electricity-tariffs/{code}/standard-unit-rates/"
    params: dict[str, str] = {
        "period_from": period_from.isoformat(),
        "period_to": period_to.isoformat(),
        "page_size": "1500",
    }
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    try:
        collected: list[TariffRate] = []
        next_url: str | None = url
        next_params: dict[str, str] | None = params
        while next_url:
            resp = await client.get(next_url, params=next_params)
            resp.raise_for_status()
            payload = resp.json()
            collected.extend(parse_unit_rates(payload))
            next_url = payload.get("next")
            next_params = None
        collected.sort(key=lambda r: r.valid_from)
        return collected
    finally:
        if owns_client:
            await client.aclose()


def rates_covering(rates: Sequence[TariffRate], start: datetime) -> TariffRate | None:
    """The rate whose window contains ``start``, if any."""
    for r in rates:
        if r.valid_from <= start < r.valid_to:
            return r
    return None
