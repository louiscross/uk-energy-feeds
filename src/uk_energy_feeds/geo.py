"""A UK postcode to what the product needs from it: where the house is, and which
Octopus region its prices come from.

Owners know their postcode; nobody knows their latitude. Two free, keyless,
public sources, both documented and both checked 10 Sep 2026:

* postcodes.io — the ONS postcode directory: centroid latitude/longitude and the
  local authority, for the solar forecast and weather. A postcode centroid is
  within a few hundred metres of any house in it, which is far finer than a
  weather model's grid.
* Octopus's grid-supply-point lookup — the region letter (``_C`` → ``C``) that
  selects the Agile prices for that address. Guessing it wrong prices every half
  hour against the wrong region; it was a placeholder ``A`` on every system
  until this existed.

A postcode neither source recognises is an error, never a default location.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

POSTCODES_API = "https://api.postcodes.io/postcodes"
OCTOPUS_GSP_API = "https://api.oegb-kraken.energy/v1/industry/grid-supply-points/"

#: Decimal places of a coordinate sent to a forecast service: about a kilometre.
#: A weather model's grid is several, so the forecast is the same (measured
#: 4 Oct 2026 at three points: forecast.solar within 0.07%, Open-Meteo's
#: irradiance within 0.03%), and the service never learns which house it is.
#: The Privacy notice promises this.
FORECAST_PLACES = 2


def coarse(lat: float, lon: float) -> tuple[float, float]:
    """A house's coordinates as a forecast service is given them."""
    return round(float(lat), FORECAST_PLACES), round(float(lon), FORECAST_PLACES)


#: Octopus / DNO region letters and the names owners recognise.
REGION_NAMES: dict[str, str] = {
    "A": "Eastern England",
    "B": "East Midlands",
    "C": "London",
    "D": "Merseyside and North Wales",
    "E": "West Midlands",
    "F": "North East England",
    "G": "North West England",
    "H": "Southern England",
    "J": "South East England",
    "K": "South Wales",
    "L": "South West England",
    "M": "Yorkshire",
    "N": "South Scotland",
    "P": "North Scotland",
}

# Loose UK shape check before spending two requests: outward code, space
# optional, inward code. The sources are the authority; this only stops junk.
_SHAPE = re.compile(r"^[A-Z]{1,2}[0-9][A-Z0-9]? ?[0-9][A-Z]{2}$")


class PostcodeError(ValueError):
    """The postcode is malformed, unknown, or a source could not be reached."""


@dataclass(frozen=True, slots=True)
class PostcodeLocation:
    postcode: str  # as the ONS formats it, e.g. "SW1A 1AA"
    latitude: float
    longitude: float
    district: str | None
    octopus_region: str | None  # "A".."P", None if Octopus had no answer
    octopus_region_name: str | None


def normalise(raw: str) -> str:
    return re.sub(r"\s+", " ", raw.strip().upper())


async def lookup_postcode(raw: str, *, client: httpx.AsyncClient | None = None) -> PostcodeLocation:
    postcode = normalise(raw)
    if not _SHAPE.match(postcode):
        raise PostcodeError("that doesn't look like a UK postcode")
    owns = client is None
    client = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await client.get(f"{POSTCODES_API}/{postcode.replace(' ', '')}")
        if resp.status_code == 404:
            raise PostcodeError("that postcode wasn't found: check it and try again")
        if resp.status_code >= 400:
            raise PostcodeError(
                f"the postcode lookup failed (HTTP {resp.status_code}): try again in a moment"
            )
        result = (resp.json() or {}).get("result") or {}
        lat, lon = result.get("latitude"), result.get("longitude")
        if lat is None or lon is None:
            # Some valid postcodes (PO boxes, new builds) have no centroid yet.
            raise PostcodeError("that postcode has no location on record yet")

        region: str | None = None
        gsp = await client.get(OCTOPUS_GSP_API, params={"postcode": postcode.replace(" ", "")})
        if gsp.status_code < 400:
            results = (gsp.json() or {}).get("results") or []
            if len(results) == 1:
                letter = str(results[0].get("group_id") or "").lstrip("_").upper()
                region = letter if letter in REGION_NAMES else None
        return PostcodeLocation(
            postcode=str(result.get("postcode") or postcode),
            latitude=float(lat),
            longitude=float(lon),
            district=result.get("admin_district"),
            octopus_region=region,
            octopus_region_name=REGION_NAMES.get(region) if region else None,
        )
    except httpx.HTTPError as exc:
        raise PostcodeError("couldn't reach the postcode lookup: try again in a moment") from exc
    finally:
        if owns:
            await client.aclose()
