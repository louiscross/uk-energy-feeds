"""Intelligent Octopus Go's car charging slots, via the Kraken GraphQL API (#773).

On Intelligent Octopus Go, Octopus decides when the car charges, and plans it
ahead: ``flexPlannedDispatches(deviceId)`` returns each planned slot (start,
end, the energy it adds and its type) for one SmartFlex device. The car's
device ID comes from ``devices(accountNumber)``, the devices registered to the
account; a car is ``deviceType: ELECTRIC_VEHICLES``. Both need the account's
own API key, exchanged for a Kraken token as for Power Up
(``ingest.octopus_events``).

From Octopus's own API reference (developer.oegb-kraken.energy, read 16 Nov
2026): ``plannedDispatches(accountNumber)`` is the older query, deprecated on
27 May 2025 for removal on or after 16 Jan 2026, so it is not used.
``flexPlannedDispatches`` is limited to 5 calls a minute per user; one call per
car per plan is well inside that.

The slot types (``SmartFlexChargingType``): ``SMART``, a charge Octopus
planned, which on Intelligent Octopus Go gives the whole home the cheaper rate;
``BOOST``, a charge the owner asked for now, at the day rate; ``TEST``, Octopus
testing the connection. All three are the car drawing power, so all three
hold the battery (``scheduler.car_charging``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from dateutil import parser as dtparser

from solarclub.ingest.octopus_events import _post, fetch_account_number, obtain_token

log = logging.getLogger(__name__)

#: ``KrakenFlexDeviceTypes`` for a car (SmartFlexVehicle and charge points alike).
CAR_DEVICE_TYPE = "ELECTRIC_VEHICLES"
#: The slot types Octopus documents. Anything else is kept, under its own name.
SLOT_TYPES = ("SMART", "BOOST", "TEST")

_DEVICES_QUERY = """
query Devices($account: String!) {
  devices(accountNumber: $account) { id deviceType }
}
"""

_DISPATCHES_QUERY = """
query FlexPlannedDispatches($deviceId: String!) {
  flexPlannedDispatches(deviceId: $deviceId) { start end type energyAddedKwh }
}
"""


def on_intelligent(product: str | None) -> bool:
    """Whether an import product is one of Octopus's Intelligent tariffs, the
    ones that register a car and plan its charging: Intelligent Octopus Go
    (``INTELLI-VAR-…``, and ``IOG-…`` since 1 Oct 2026) and Intelligent
    Octopus Flux (``INTELLI-FLUX-…``)."""
    p = (product or "").upper()
    return "INTELLI" in p or p.startswith("IOG-")


def on_intelligent_go(product: str | None) -> bool:
    """Intelligent Octopus Go only, where a SMART car charge gives the whole
    home the cheaper rate (Octopus's page, 3 Nov 2026). Intelligent Flux has
    prices of its own and is left at them."""
    return on_intelligent(product) and "FLUX" not in (product or "").upper()


@dataclass(frozen=True, slots=True)
class CarSlot:
    """One planned car charge, UTC, ``[start, end)``."""

    device_id: str
    start: datetime
    end: datetime
    #: ``SMART``, ``BOOST`` or ``TEST``
    type: str
    #: what Octopus expects the slot to add to the car, kWh; ``None`` if not given
    energy_kwh: float | None

    @property
    def code(self) -> str:
        """Stable across refetches of the same slot: the row's primary key."""
        return f"car:{self.device_id}:{self.start.isoformat()}"


def car_device_ids(payload: dict[str, Any]) -> list[str]:
    """The IDs of the cars in a ``devices`` response."""
    return [
        str(d["id"])
        for d in payload.get("devices") or []
        if isinstance(d, dict) and d.get("deviceType") == CAR_DEVICE_TYPE and d.get("id")
    ]


def parse_dispatches(payload: dict[str, Any], device_id: str) -> list[CarSlot]:
    """A ``flexPlannedDispatches`` response as slots; a row without both
    times, or that ends before it starts, is left out, never guessed."""
    out: list[CarSlot] = []
    for row in payload.get("flexPlannedDispatches") or []:
        if not isinstance(row, dict) or not row.get("start") or not row.get("end"):
            continue
        start = dtparser.isoparse(str(row["start"]))
        end = dtparser.isoparse(str(row["end"]))
        if end <= start:
            continue
        kwh = row.get("energyAddedKwh")
        try:
            energy = float(kwh) if kwh is not None else None
        except (TypeError, ValueError):
            energy = None
        out.append(
            CarSlot(
                device_id=device_id,
                start=start,
                end=end,
                type=str(row.get("type") or "SMART").upper(),
                energy_kwh=energy,
            )
        )
    out.sort(key=lambda s: s.start)
    return out


async def fetch_car_slots(
    api_key: str,
    *,
    account_number: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[CarSlot]:
    """Every planned car charge on the account, for every car on it. An
    account with no car has none: an empty list, not an error."""
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    try:
        token = await obtain_token(api_key, client=client)
        account = account_number or await fetch_account_number(token, client=client)
        devices = await _post(client, _DEVICES_QUERY, {"account": account}, token=token)
        slots: list[CarSlot] = []
        for device_id in car_device_ids(devices):
            data = await _post(client, _DISPATCHES_QUERY, {"deviceId": device_id}, token=token)
            slots.extend(parse_dispatches(data, device_id))
        slots.sort(key=lambda s: s.start)
        return slots
    finally:
        if owns_client:
            await client.aclose()
