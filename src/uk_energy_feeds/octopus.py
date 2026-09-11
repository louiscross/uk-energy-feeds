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
from datetime import UTC, datetime
from typing import Any

import httpx
from dateutil import parser as dtparser

API_ROOT = "https://api.octopus.energy/v1"
# The Agile version open to new customers. 24-04-03 closed on 01 Oct 2024;
# it still serves rates, identical to this one for now (checked 12 Sep 2026,
# region G), but a house that never connects Octopus should be priced on the
# one it could actually be on. A system with its own product code stored
# (every Octopus connection writes one) never reads this.
DEFAULT_AGILE_PRODUCT = "AGILE-24-10-01"
DEFAULT_OUTGOING_PRODUCT = "AGILE-OUTGOING-19-05-13"


@dataclass(frozen=True, slots=True)
class TariffRate:
    valid_from: datetime
    valid_to: datetime
    price_p: float  # pence per kWh, incl. VAT


def _tariff_code(product: str, region: str) -> str:
    return f"E-1R-{product}-{region.upper()}"


#: An open-ended rate (``valid_to: null``) still has to compare as a window.
_FOREVER = datetime(9999, 12, 31, tzinfo=UTC)
_ALWAYS = datetime(1970, 1, 1, tzinfo=UTC)


def parse_unit_rates(payload: dict[str, Any]) -> list[TariffRate]:
    """Turn a ``standard-unit-rates`` response into sorted :class:`TariffRate`s.

    Two shapes in the wild beyond Agile's tidy half-hours, both of which used to
    break this:

    * A variable tariff publishes one open-ended rate with ``valid_to: null``,
      meaning "until further notice".
    * Products quote separate prices per ``payment_method``. Where both appear,
      direct debit is the basis every comparison is quoted on, and picking
      whichever happened to be first would silently misprice the tariff.
    """
    rows = list(payload.get("results", []))
    if any(r.get("payment_method") == "DIRECT_DEBIT" for r in rows):
        rows = [r for r in rows if r.get("payment_method") in (None, "DIRECT_DEBIT")]

    rates = [
        TariffRate(
            valid_from=dtparser.isoparse(r["valid_from"]) if r.get("valid_from") else _ALWAYS,
            valid_to=dtparser.isoparse(r["valid_to"]) if r.get("valid_to") else _FOREVER,
            price_p=float(r["value_inc_vat"]),
        )
        for r in rows
        if r.get("value_inc_vat") is not None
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


@dataclass(frozen=True, slots=True)
class Product:
    code: str
    display_name: str
    is_variable: bool
    is_tracker: bool


def parse_products(payload: dict[str, Any]) -> list[Product]:
    """Import tariffs a domestic customer could actually switch to.

    Business and prepayment products are filtered out rather than shown and
    explained: a comparison offering a tariff the reader cannot buy is worse than
    a shorter list.
    """
    out: list[Product] = []
    for r in payload.get("results", []):
        if r.get("direction") != "IMPORT" or r.get("is_business") or r.get("is_prepay"):
            continue
        code = r.get("code")
        if not code:
            continue
        out.append(
            Product(
                code=str(code),
                display_name=str(r.get("display_name") or r.get("full_name") or code),
                is_variable=bool(r.get("is_variable")),
                is_tracker=bool(r.get("is_tracker")),
            )
        )
    return out


async def fetch_products(
    *, client: httpx.AsyncClient | None = None, max_pages: int = 5
) -> list[Product]:
    """The public product catalogue. No key, no account."""
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    try:
        collected: list[Product] = []
        next_url: str | None = f"{API_ROOT}/products/"
        pages = 0
        while next_url and pages < max_pages:
            resp = await client.get(next_url)
            resp.raise_for_status()
            payload = resp.json()
            collected.extend(parse_products(payload))
            next_url = payload.get("next")
            pages += 1
        return collected
    finally:
        if owns_client:
            await client.aclose()


async def fetch_standing_charge(
    region: str,
    *,
    product: str,
    client: httpx.AsyncClient | None = None,
) -> float | None:
    """Current daily standing charge in pence, incl. VAT.

    Comparing unit rates alone is how you talk someone onto a cheaper-looking
    tariff that costs them more: standing charges differ by tens of pence a day
    between products, which is pounds a month before a single kWh moves.
    """
    code = _tariff_code(product, region)
    url = f"{API_ROOT}/products/{product}/electricity-tariffs/{code}/standing-charges/"
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    try:
        resp = await client.get(url, params={"page_size": "1"})
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if not results:
            return None
        return float(results[0]["value_inc_vat"])
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        return None
    finally:
        if owns_client:
            await client.aclose()


def rates_covering(rates: Sequence[TariffRate], start: datetime) -> TariffRate | None:
    """The rate whose window contains ``start``, if any."""
    for r in rates:
        if r.valid_from <= start < r.valid_to:
            return r
    return None


# --- consumption ----------------------------------------------------------
#
# Unlike rates, consumption is account data: HTTP Basic with the API key as the
# username and an empty password. It is reported per half hour in kWh and lags
# real time by roughly a day, so there is no point polling it often.


@dataclass(frozen=True, slots=True)
class ConsumptionInterval:
    start: datetime
    end: datetime
    kwh: float

    @property
    def mean_w(self) -> float:
        """Mean power over the interval. The load model wants watts, not kWh."""
        hours = (self.end - self.start).total_seconds() / 3600.0
        return 0.0 if hours <= 0 else (self.kwh * 1000.0) / hours


def parse_consumption(payload: dict[str, Any]) -> list[ConsumptionInterval]:
    out = [
        ConsumptionInterval(
            start=dtparser.isoparse(r["interval_start"]),
            end=dtparser.isoparse(r["interval_end"]),
            kwh=float(r["consumption"]),
        )
        for r in payload.get("results", [])
        if r.get("consumption") is not None
    ]
    out.sort(key=lambda c: c.start)
    return out


async def fetch_consumption(
    api_key: str,
    mpan: str,
    serial: str,
    period_from: datetime,
    period_to: datetime,
    *,
    client: httpx.AsyncClient | None = None,
    max_pages: int = 40,
) -> list[ConsumptionInterval]:
    """Half-hourly import consumption for one electricity meter.

    ``mpan`` is the meter-point number and ``serial`` the meter's serial, both
    from the account's ``/v1/accounts/{number}/`` response or the Octopus
    dashboard. Paginates forward, bounded so a wide window can't spin forever.
    """
    url = f"{API_ROOT}/electricity-meter-points/{mpan}/meters/{serial}/consumption/"
    params: dict[str, str] = {
        "period_from": period_from.isoformat(),
        "period_to": period_to.isoformat(),
        "page_size": "25000",
        "order_by": "period",
    }
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=60.0)
    try:
        collected: list[ConsumptionInterval] = []
        next_url: str | None = url
        next_params: dict[str, str] | None = params
        for _ in range(max_pages):
            if not next_url:
                break
            resp = await client.get(next_url, params=next_params, auth=(api_key, ""))
            resp.raise_for_status()
            payload = resp.json()
            collected.extend(parse_consumption(payload))
            next_url = payload.get("next")
            next_params = None
        collected.sort(key=lambda c: c.start)
        return collected
    finally:
        if owns_client:
            await client.aclose()
