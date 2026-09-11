"""An exact address to the house, or an honest None."""

from __future__ import annotations

import httpx

from solarclub.ingest.geocode import USER_AGENT, is_house_match, locate_house

# Nominatim jsonv2 shape, captured live for a public address, 11 Sep 2026.
DOWNING = {
    "lat": "51.5034878",
    "lon": "-0.1276965",
    "addresstype": "office",
    "display_name": "10 Downing Street, Westminster, London, SW1A 2AA",
    "address": {"house_number": "10", "road": "Downing Street", "postcode": "SW1A 2AA"},
}


def test_a_numbered_building_is_the_house() -> None:
    assert is_house_match(DOWNING, "SW1A 2AA")


def test_a_street_match_is_not_the_house() -> None:
    road = {"addresstype": "road", "address": {"road": "Acacia Avenue", "postcode": "CB2 1TN"}}
    assert not is_house_match(road, "CB2 1TN")


def test_the_right_building_in_the_wrong_district_is_refused() -> None:
    assert not is_house_match(DOWNING, "CB2 1TN")


async def test_the_lookup_identifies_the_app_and_returns_the_building() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ua"] = request.headers["user-agent"]
        seen["street"] = request.url.params["street"]
        return httpx.Response(200, json=[DOWNING])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    house = await locate_house(
        street="10 Downing Street", town="London", postcode="SW1A 2AA", client=client
    )
    assert house is not None and (house.latitude, house.longitude) == (51.5034878, -0.1276965)
    assert seen == {"ua": USER_AGENT, "street": "10 Downing Street"}
    assert "@" not in USER_AGENT  # the app, never a person


async def test_no_match_or_an_outage_is_none_never_an_error() -> None:
    empty = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    assert await locate_house(street="1 Nowhere Lane", postcode="ZZ1 1ZZ", client=empty) is None
    down = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert await locate_house(street="1 Nowhere Lane", postcode="ZZ1 1ZZ", client=down) is None
