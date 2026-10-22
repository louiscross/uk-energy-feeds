"""An Octopus account, read with the owner's API key.

Settings used to ask owners for their region, tariff, rates, standing charge, MPAN
and meter serial — all things their Octopus account already knows. One API key
now answers every one of them:

* the Kraken GraphQL API turns the key into the account number
  (``octopus_events.fetch_account_number``), so the owner needn't find it;
* ``GET /v1/accounts/{number}/`` (HTTP Basic, the key as the username) gives the
  supply address, each electricity meter point's MPAN and meter serials, and the
  tariff agreements on it — import and export separately;
* the tariff code names the product, the region letter and whether it is a
  one-rate or day/night tariff; the public product endpoints give the product's
  display name, its standing charge and, for day/night, the two rates.

Endpoints and field names checked against Octopus's published docs
(docs.octopus.energy/rest/guides/endpoints), 11 Sep 2026. A value the account
does not carry stays ``None``; nothing here fills a gap with a default.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from dateutil import parser as dtparser

from solarclub.ingest.octopus import API_ROOT, parse_unit_rates, rates_covering
from solarclub.ingest.octopus_events import (
    OctopusEventsError,
    fetch_account_number,
    obtain_token,
)

_TIMEOUT_S = 20.0

# E-1R-AGILE-24-10-01-C → registers 1, product AGILE-24-10-01, region C.
_TARIFF_CODE = re.compile(r"^E-(\d)R-(.+)-([A-P])$")


class OctopusAccountError(RuntimeError):
    """The account could not be read — a transient or unexpected failure."""


class OctopusAuthError(OctopusAccountError):
    """Octopus rejected the key (or the account number). Retrying won't help."""


@dataclass(frozen=True, slots=True)
class TariffCode:
    code: str
    registers: int  # 1 = one rate (flat, Agile, Go…); 2 = day/night (Economy 7)
    product: str
    region: str


def parse_tariff_code(code: str | None) -> TariffCode | None:
    """A tariff code split into its parts, or ``None`` if it isn't one we read."""
    m = _TARIFF_CODE.match((code or "").strip().upper())
    if not m:
        return None
    return TariffCode(
        code=m.group(0), registers=int(m.group(1)), product=m.group(2), region=m.group(3)
    )


@dataclass(frozen=True, slots=True)
class Agreement:
    """One tariff agreement on a meter point, from the day it began to the day
    it ended (``None``: open-ended, the one in force)."""

    tariff: TariffCode
    valid_from: datetime
    valid_to: datetime | None


@dataclass(frozen=True, slots=True)
class MeterPoint:
    mpan: str
    serials: tuple[str, ...]
    tariff: TariffCode | None
    #: Every agreement the account lists, oldest first (#352 item 10).
    agreements: tuple[Agreement, ...] = ()

    @property
    def serial(self) -> str | None:
        # An account can list a replaced meter beside the current one, with no
        # dates on either; the last listed is the newest in every account seen.
        return self.serials[-1] if self.serials else None


@dataclass(frozen=True, slots=True)
class Supply:
    address_lines: tuple[str, ...]
    town: str | None
    postcode: str | None
    import_point: MeterPoint | None
    export_point: MeterPoint | None


@dataclass(frozen=True, slots=True)
class Account:
    number: str
    supply: Supply


def _dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        return dtparser.isoparse(str(raw))
    except (ValueError, OverflowError):
        return None


def _current_tariff(agreements: list[dict[str, Any]], now: datetime) -> TariffCode | None:
    """The agreement in force now; failing that the latest one that started."""
    live: list[tuple[datetime, str]] = []
    started: list[tuple[datetime, str]] = []
    for a in agreements:
        start = _dt(a.get("valid_from"))
        end = _dt(a.get("valid_to"))
        code = a.get("tariff_code")
        if not code or start is None or start > now:
            continue
        started.append((start, code))
        if end is None or end > now:
            live.append((start, code))
    pick = max(live or started, default=None)
    return parse_tariff_code(pick[1]) if pick else None


def _agreements(raw: list[dict[str, Any]]) -> tuple[Agreement, ...]:
    """Every agreement with a tariff we read and a start, oldest first. One the
    account lists twice (the same start) is kept once."""
    out: dict[datetime, Agreement] = {}
    for a in raw:
        if not isinstance(a, dict):
            continue
        code = parse_tariff_code(a.get("tariff_code"))
        start = _dt(a.get("valid_from"))
        if code is None or start is None:
            continue
        end = _dt(a.get("valid_to"))
        if end is not None and end <= start:
            continue
        out[start] = Agreement(tariff=code, valid_from=start, valid_to=end)
    return tuple(out[k] for k in sorted(out))


def _meter_point(raw: dict[str, Any], now: datetime) -> MeterPoint | None:
    mpan = str(raw.get("mpan") or "").strip()
    if not mpan:
        return None
    serials = tuple(
        str(m["serial_number"]).strip()
        for m in raw.get("meters") or []
        if isinstance(m, dict) and str(m.get("serial_number") or "").strip()
    )
    agreements = raw.get("agreements") or []
    return MeterPoint(
        mpan=mpan,
        serials=serials,
        tariff=_current_tariff(agreements, now),
        agreements=_agreements(agreements),
    )


def parse_account(payload: dict[str, Any], *, now: datetime | None = None) -> Account:
    """Pick the property the owner lives in now and read its electricity supply."""
    now = now or datetime.now(tz=UTC)
    props = [p for p in payload.get("properties") or [] if isinstance(p, dict)]
    current = [
        p for p in props if (_dt(p.get("moved_out_at")) or datetime.max.replace(tzinfo=UTC)) > now
    ]
    pool = current or props
    if not pool:
        raise OctopusAccountError("Octopus lists no home on this account")
    prop = max(pool, key=lambda p: _dt(p.get("moved_in_at")) or datetime.min.replace(tzinfo=UTC))

    import_point = export_point = None
    for raw in prop.get("electricity_meter_points") or []:
        point = _meter_point(raw, now) if isinstance(raw, dict) else None
        if point is None:
            continue
        if raw.get("is_export"):
            export_point = export_point or point
        else:
            import_point = import_point or point

    lines = tuple(
        str(prop[k]).strip()
        for k in ("address_line_1", "address_line_2", "address_line_3")
        if str(prop.get(k) or "").strip()
    )
    return Account(
        number=str(payload.get("number") or ""),
        supply=Supply(
            address_lines=lines,
            town=(str(prop.get("town")).strip() or None) if prop.get("town") else None,
            postcode=(str(prop.get("postcode")).strip().upper() or None)
            if prop.get("postcode")
            else None,
            import_point=import_point,
            export_point=export_point,
        ),
    )


async def fetch_account(
    api_key: str,
    account_number: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> Account:
    """Read the account the key belongs to. Raises :class:`OctopusAuthError` if
    Octopus rejects the key, :class:`OctopusAccountError` for anything else."""
    api_key = api_key.strip()
    if not api_key:
        raise OctopusAuthError("an API key is needed")
    owns = client is None
    client = client or httpx.AsyncClient(timeout=_TIMEOUT_S)
    try:
        number = (account_number or "").strip().upper()
        if not number:
            try:
                token = await obtain_token(api_key, client=client)
                number = await fetch_account_number(token, client=client)
            except OctopusEventsError as exc:
                raise OctopusAuthError(f"Octopus didn't accept that API key ({exc})") from exc
            except httpx.HTTPStatusError as exc:
                if 400 <= exc.response.status_code < 500:
                    raise OctopusAuthError("Octopus didn't accept that API key") from exc
                raise
        resp = await client.get(f"{API_ROOT}/accounts/{number}/", auth=(api_key, ""))
        if resp.status_code in (401, 403):
            raise OctopusAuthError("Octopus didn't accept that API key for this account")
        if resp.status_code == 404:
            raise OctopusAuthError(f"Octopus has no account {number}")
        if resp.status_code >= 400:
            raise OctopusAccountError(
                f"Octopus couldn't be read just now (HTTP {resp.status_code}): try again in a "
                "few minutes"
            )
        return parse_account(resp.json())
    except httpx.HTTPError as exc:
        raise OctopusAccountError(
            f"couldn't reach Octopus ({type(exc).__name__}): try again in a few minutes"
        ) from exc
    finally:
        if owns:
            await client.aclose()


@dataclass(frozen=True, slots=True)
class TariffDetails:
    name: str | None
    standing_charge_p: float | None
    #: Day / night prices for a two-rate tariff; ``None`` for one-rate tariffs,
    #: whose prices are fetched slot by slot by the tariff refresh instead.
    day_rate_p: float | None
    night_rate_p: float | None
    #: A flat one-rate price where the product has exactly one (fixed export).
    unit_rate_p: float | None


async def _get_json(
    client: httpx.AsyncClient, url: str, params: dict[str, str] | None = None
) -> Any:
    try:
        resp = await client.get(url, params=params)
    except httpx.HTTPError:
        return None
    if resp.status_code >= 400:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


async def _current_rate(client: httpx.AsyncClient, url: str, now: datetime) -> float | None:
    payload = await _get_json(client, url, {"period_from": now.isoformat(), "page_size": "50"})
    if not isinstance(payload, dict):
        return None
    rates = parse_unit_rates(payload)
    hit = rates_covering(rates, now)
    return hit.price_p if hit else None


async def fetch_tariff_details(
    tariff: TariffCode,
    *,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> TariffDetails:
    """Name, standing charge and (where the tariff has fixed ones) its prices.

    Public endpoints, no key. Each piece is best-effort and independent: a name
    that fails to load leaves the name blank, never a guessed price.
    """
    now = now or datetime.now(tz=UTC)
    owns = client is None
    client = client or httpx.AsyncClient(timeout=_TIMEOUT_S)
    base = f"{API_ROOT}/products/{tariff.product}/electricity-tariffs/{tariff.code}"
    try:
        product = await _get_json(client, f"{API_ROOT}/products/{tariff.product}/")
        name = None
        if isinstance(product, dict):
            name = (
                str(product.get("display_name") or product.get("full_name") or "").strip() or None
            )

        standing = await _get_json(client, f"{base}/standing-charges/", {"page_size": "5"})
        standing_p = None
        if isinstance(standing, dict):
            rates = parse_unit_rates(standing)
            hit = rates_covering(rates, now) or (rates[-1] if rates else None)
            standing_p = hit.price_p if hit else None

        day = night = unit = None
        if tariff.registers == 2:
            day = await _current_rate(client, f"{base}/day-unit-rates/", now)
            night = await _current_rate(client, f"{base}/night-unit-rates/", now)
        else:
            # Only a single open-ended rate is a "unit rate"; Agile's half-hourly
            # prices are fetched slot by slot by the tariff refresh instead.
            payload = await _get_json(client, f"{base}/standard-unit-rates/", {"page_size": "3"})
            if isinstance(payload, dict):
                rates = parse_unit_rates(payload)
                if len(rates) == 1:
                    unit = rates[0].price_p
        return TariffDetails(
            name=name,
            standing_charge_p=standing_p,
            day_rate_p=day,
            night_rate_p=night,
            unit_rate_p=unit,
        )
    finally:
        if owns:
            await client.aclose()
