"""Octopus Energy tariff rates.

Agile unit rates are a free, public, unauthenticated REST endpoint. Rates are
half-hourly and inclusive of VAT, in pence per kWh. The next day's rates are
usually published by ~16:00 UK time.

Region letters (``A``-``P``) map to the 14 GB distribution regions; the caller
supplies the right one per install.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from dateutil import parser as dtparser

# Octopus moved its API here: from 2 Dec 2026 some requests to the old
# api.octopus.energy answered 410 Gone, "DOMAIN_MIGRATED" (#1123).
API_ROOT = "https://api.oegb-kraken.energy/v1"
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
        if not collected:
            collected = await _day_night_rates(client, product, code, period_from, period_to)
        collected.sort(key=lambda r: r.valid_from)
        return in_half_hours(collected, period_from, period_to)
    finally:
        if owns_client:
            await client.aclose()


_UK = ZoneInfo("Europe/London")
_HALF_HOUR = timedelta(minutes=30)
#: The longest band kept as Octopus gives it: a time-of-use day's (Go's 19
#: hours). Anything longer is a flat rate.
LONGEST_BAND = timedelta(days=1)


def in_half_hours(
    rates: Sequence[TariffRate], period_from: datetime, period_to: datetime
) -> list[TariffRate]:
    """The rates, with a flat rate cut into the window's half hours.

    A flat tariff (Outgoing Octopus, a variable import) is one open-ended rate
    from the day its price was set. Kept whole, it was never read again: rates
    are looked up by when they begin, a day either side of the window
    (``Repo.rates_for``), and one begun months before never is. a user's
    Outgoing Octopus, 12p since 1 Mar 2026, was priced at 0p (16 Nov 2026).
    A band of a day or less is kept as it is."""
    out: list[TariffRate] = []
    first = period_from.astimezone(UTC).replace(second=0, microsecond=0)
    first -= timedelta(minutes=first.minute % 30)
    for r in rates:
        if r.valid_to - r.valid_from <= LONGEST_BAND:
            out.append(r)
            continue
        slot = max(first, r.valid_from)
        end = min(r.valid_to, period_to)
        while slot < end:
            out.append(TariffRate(slot, min(slot + _HALF_HOUR, r.valid_to), r.price_p))
            slot += _HALF_HOUR
    out.sort(key=lambda r: r.valid_from)
    return out


#: The cheap hours as a product's own description gives them: "a super low
#: electricity rate between 23:30 - 05:30 every night" (Intelligent Octopus Go).
#: A hyphen, an en dash or an em dash between the two times.
_DASHES = "-" + chr(0x2013) + chr(0x2014)
_WINDOW = re.compile(r"\b(\d{1,2}):(\d{2})\s*(?:[" + _DASHES + r"]|to)\s*(\d{1,2}):(\d{2})\b")


def off_peak_window(description: str) -> tuple[int, int] | None:
    """The off-peak window a product's description states, as minutes after
    midnight UK time (start, end), or None if it states none."""
    found = _WINDOW.search(description or "")
    if found is None:
        return None
    h1, m1, h2, m2 = (int(g) for g in found.groups())
    if not (h1 < 24 and h2 < 24 and m1 < 60 and m2 < 60) or (h1, m1) == (h2, m2):
        return None
    return h1 * 60 + m1, h2 * 60 + m2


def day_night_slots(
    period_from: datetime,
    period_to: datetime,
    window: tuple[int, int],
    day: Sequence[TariffRate],
    night: Sequence[TariffRate],
) -> list[TariffRate]:
    """Half-hourly rates from a day rate and a night rate: the night rate in
    the window (UK time, which may run past midnight), the day rate outside it.
    A half hour neither rate covers is left out, never guessed."""
    start, end = window
    slot = period_from.astimezone(UTC).replace(second=0, microsecond=0)
    slot -= timedelta(minutes=slot.minute % 30)
    out: list[TariffRate] = []
    while slot < period_to:
        local = slot.astimezone(_UK)
        minute = local.hour * 60 + local.minute
        cheap = start <= minute < end if start < end else (minute >= start or minute < end)
        rate = rates_covering(night if cheap else day, slot)
        if rate is not None:
            out.append(TariffRate(slot, slot + _HALF_HOUR, rate.price_p))
        slot += _HALF_HOUR
    return out


async def _day_night_rates(
    client: httpx.AsyncClient,
    product: str,
    code: str,
    period_from: datetime,
    period_to: datetime,
) -> list[TariffRate]:
    """A one-register product that publishes no half-hourly rates: since 1 Oct
    2026, Intelligent Octopus Go (``IOG-SMB-FIX-12M-26-10-01``) has only a day
    rate and a night rate, and its cheap hours only in its description (#373).
    Priced half hour by half hour from those, or not at all."""
    base = f"{API_ROOT}/products/{product}"
    try:
        info = await client.get(f"{base}/")
        info.raise_for_status()
        window = off_peak_window(str(info.json().get("description") or ""))
        if window is None:
            return []
        rates: dict[str, list[TariffRate]] = {}
        for which in ("day", "night"):
            resp = await client.get(
                f"{base}/electricity-tariffs/{code}/{which}-unit-rates/",
                params={"page_size": "100"},
            )
            resp.raise_for_status()
            rates[which] = parse_unit_rates(resp.json())
    except (httpx.HTTPError, ValueError):
        return []
    if not rates["day"] or not rates["night"]:
        return []
    return day_night_slots(period_from, period_to, window, rates["day"], rates["night"])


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
