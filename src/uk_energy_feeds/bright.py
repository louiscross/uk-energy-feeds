"""Half-hourly smart-meter readings from Bright, for any supplier.

Bright is Hildebrand's free app. Hildebrand is an approved "DCC Other User", so
it reads a home's smart meter over the national network whoever the supplier
is, and its Glowmarkt API hands the owner their own half-hourly readings. That
makes it the one route to past usage for the suppliers with nothing to connect
to (``web/src/lib/suppliers.ts``): until 2 Oct 2026 the owner downloaded a CSV
from glowmarkt.com and uploaded it.

Built from Hildebrand's own document, "Glowmarkt API documentation: Using the
Bright Application as an Individual User", v1.7 (15 Oct 2021, read 2 Oct 2026),
which gives the address, the application ID every Bright user signs in with,
and the four calls used here. One thing it leaves out, ``nulls=1``, is taken
from an open-source client that uses it in production
(github.com/cybermaggedon/pyglowmarkt, Apache-2.0, checked 2 Oct 2026): with it
a half hour Bright has no reading for comes back as null, where the default is
0. A battery home really does import nothing for hours at a time, so a missing
half hour must never be stored as a zero.

**Not yet run against a real Bright account.** The first owner to connect one
is the test.

The owner's Bright email and password are used for one sign-in and are never
stored, logged or sealed: the token lasts seven days and is thrown away when the
import ends. Importing again means signing in again.

* ``POST /auth`` with the owner's ``username`` and ``password`` returns a
  ``token`` (a JWT).
* ``GET /virtualentity`` lists the homes on the account, each with its
  resources; ``GET /virtualentity/{veId}/resources`` gives each resource's
  ``classifier``. Electricity is ``electricity.consumption``, in kWh.
* ``GET /resource/{resourceId}/readings`` with ``from``, ``to`` (UTC,
  ``YYYY-MM-DDTHH:MM:SS``), ``period=PT30M``, ``offset=0``, ``function=sum``:
  ``data`` is ``[[unix seconds, kWh], ...]``, each the half hour starting then.
  At most 10 days a request at this period.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

API_ROOT = "https://api.glowmarkt.com/api/v0-1"
#: Bright's own application ID, published in Hildebrand's document for every
#: individual user. Not a secret, and not ours.
APPLICATION_ID = "b0f1b774-a586-4f72-9edd-27ead8aa7a8d"
ELECTRICITY = "electricity.consumption"
#: The most a half-hourly request may span, from the document's table.
WINDOW = timedelta(days=10)
_SLOT = timedelta(minutes=30)


class BrightError(RuntimeError):
    """Bright answered, but not with what its document describes."""


class BrightAuthError(BrightError):
    """Bright refused the email and password."""


class BrightNoMeter(BrightError):
    """The account has no electricity readings to give (yet)."""


@dataclass(frozen=True, slots=True)
class BrightMeter:
    """An electricity meter on the account, and the home Bright files it under."""

    resource_id: str
    home: str


@dataclass(frozen=True, slots=True)
class BrightReading:
    start: datetime
    kwh: float

    @property
    def mean_w(self) -> float:
        """The half hour's mean power, as ``load_history`` stores it."""
        return self.kwh * 2000.0


def _headers(token: str | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "applicationId": APPLICATION_ID}
    if token:
        headers["token"] = token
    return headers


def _json(resp: httpx.Response, what: str) -> Any:
    if resp.status_code != 200:
        raise BrightError(f"{what}: Bright answered {resp.status_code}")
    try:
        return resp.json()
    except ValueError as exc:
        raise BrightError(f"{what}: not JSON") from exc


async def sign_in(client: httpx.AsyncClient, username: str, password: str) -> str:
    """A token for this owner. Raises ``BrightAuthError`` if Bright refuses."""
    resp = await client.post(
        f"{API_ROOT}/auth",
        headers=_headers(),
        json={"username": username, "password": password},
    )
    if resp.status_code in (400, 401, 403):
        raise BrightAuthError("Bright didn't accept that email and password")
    body = _json(resp, "sign-in")
    token = body.get("token") if isinstance(body, dict) else None
    if not token or body.get("valid") is False:
        raise BrightAuthError("Bright didn't accept that email and password")
    return str(token)


async def electricity_meter(client: httpx.AsyncClient, token: str) -> BrightMeter:
    """The account's electricity readings: the first home that has an active
    ``electricity.consumption`` resource."""
    homes = _json(await client.get(f"{API_ROOT}/virtualentity", headers=_headers(token)), "homes")
    if not isinstance(homes, list):
        raise BrightError("homes: not a list")
    for home in homes:
        ve_id = home.get("veId") if isinstance(home, dict) else None
        if not ve_id:
            continue
        detail = _json(
            await client.get(
                f"{API_ROOT}/virtualentity/{ve_id}/resources", headers=_headers(token)
            ),
            "meters",
        )
        resources = detail.get("resources") if isinstance(detail, dict) else None
        for r in resources or []:
            if (
                isinstance(r, dict)
                and r.get("classifier") == ELECTRICITY
                and r.get("active", True)
                and r.get("resourceId")
            ):
                return BrightMeter(str(r["resourceId"]), str(home.get("name") or ""))
    raise BrightNoMeter("Bright has no electricity readings on this account yet")


def parse_readings(payload: Any) -> list[BrightReading]:
    """``data`` as readings. A null (no reading) and a negative are left out:
    neither is a half hour's use."""
    if not isinstance(payload, dict) or payload.get("status") != "OK":
        raise BrightError("readings: Bright did not answer OK")
    out: list[BrightReading] = []
    for item in payload.get("data") or []:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        ts, value = item[0], item[1]
        if value is None or isinstance(value, bool) or not isinstance(ts, (int, float)):
            continue
        try:
            kwh = float(value)
        except (TypeError, ValueError):
            continue
        if kwh < 0:
            continue
        out.append(BrightReading(datetime.fromtimestamp(int(ts), tz=UTC), kwh))
    return out


async def fetch_readings(
    client: httpx.AsyncClient,
    token: str,
    resource_id: str,
    start: datetime,
    end: datetime,
) -> list[BrightReading]:
    """Every half hour Bright holds between ``start`` and ``end``, oldest first,
    asked for ten days at a time."""
    fmt = "%Y-%m-%dT%H:%M:%S"
    by_start: dict[datetime, BrightReading] = {}
    cursor = start.astimezone(UTC).replace(second=0, microsecond=0)
    cursor -= timedelta(minutes=cursor.minute % 30)
    stop = end.astimezone(UTC)
    while cursor < stop:
        upto = min(cursor + WINDOW, stop)
        resp = await client.get(
            f"{API_ROOT}/resource/{resource_id}/readings",
            headers=_headers(token),
            params={
                "from": cursor.strftime(fmt),
                "to": (upto - timedelta(seconds=1)).strftime(fmt),
                "period": "PT30M",
                "offset": "0",
                "function": "sum",
                "nulls": "1",
            },
        )
        for reading in parse_readings(_json(resp, "readings")):
            # Whole half hours that have ended: the one in progress is partial.
            if cursor <= reading.start and reading.start + _SLOT <= stop:
                by_start[reading.start] = reading
        cursor = upto
    return [by_start[k] for k in sorted(by_start)]
