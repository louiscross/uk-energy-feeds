"""An exact address to the house's own coordinates, through OpenStreetMap.

Used once, when a connection reports the address (Octopus's supply address, or
an address in Sigenergy's system entry). The house location is for the product —
the drawing, a map, the sun over the actual roof — not the forecast, which the
postcode already places well inside the weather model's grid.

Nominatim's public API, under its usage policy (operations.osmfoundation.org/
policies/nominatim, read 11 Sep 2026): one user-triggered request per connect,
identified as this application (never a person), cached in ``systems.detected``,
no autocomplete, no bulk work, and "© OpenStreetMap contributors" shown wherever
a location from it is. Checked 11 Sep 2026: "10 Downing Street, SW1A 2AA"
resolved to the building itself.

OpenStreetMap does not have every UK house number. A result only counts as the
house when OSM matched the building; a street or area match is ``None``, and
the caller falls back to the postcode centroid and says so.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
#: The policy requires identifying the application. The app's public address,
#: not anyone's email.
USER_AGENT = "uk-energy-feeds/0.1 (+https://github.com/louiscross/uk-energy-feeds)"
_TIMEOUT_S = 15.0

#: OSM result types that are a single building or address point, not a street,
#: a postcode area or a town.
#: ("residential" is deliberately absent: in OSM it is also a whole housing area.)
_HOUSE_TYPES = {"building", "house", "detached", "semidetached_house", "terrace", "apartments"}


@dataclass(frozen=True, slots=True)
class HouseLocation:
    latitude: float
    longitude: float
    display_name: str


def _outward(postcode: str | None) -> str:
    return (postcode or "").strip().upper().split(" ")[0]


def is_house_match(result: dict[str, Any], postcode: str | None) -> bool:
    """A building-level match, in the right postcode district when we know it."""
    address = result.get("address") or {}
    kind = str(result.get("addresstype") or result.get("type") or "")
    house = bool(address.get("house_number")) or kind in _HOUSE_TYPES
    if not house:
        return False
    theirs = _outward(address.get("postcode"))
    ours = _outward(postcode)
    # Where both are known they must agree; a same-named street in another town
    # is exactly the wrong answer that looks right.
    return not (theirs and ours and theirs != ours)


async def locate_house(
    *,
    street: str | None = None,
    town: str | None = None,
    postcode: str | None = None,
    free_text: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> HouseLocation | None:
    """The house's coordinates, or ``None`` if OSM can't place the building.
    Never raises: a failed lookup falls back, it doesn't block a connection."""
    if free_text:
        params = {"q": free_text}
    elif street:
        params = {
            "street": street,
            "city": town or "",
            "postalcode": postcode or "",
            "countrycodes": "gb",
        }
    else:
        return None
    params.update({"format": "jsonv2", "addressdetails": "1", "limit": "1"})

    owns = client is None
    client = client or httpx.AsyncClient(timeout=_TIMEOUT_S)
    try:
        resp = await client.get(NOMINATIM_URL, params=params, headers={"User-Agent": USER_AGENT})
        if resp.status_code >= 400:
            log.warning("nominatim answered HTTP %s", resp.status_code)
            return None
        results = resp.json()
        if not isinstance(results, list) or not results:
            return None
        top = results[0]
        if not isinstance(top, dict) or not is_house_match(top, postcode):
            return None
        return HouseLocation(
            latitude=float(top["lat"]),
            longitude=float(top["lon"]),
            display_name=str(top.get("display_name") or ""),
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        log.warning("nominatim lookup failed", exc_info=True)
        return None
    finally:
        if owns:
            await client.aclose()
