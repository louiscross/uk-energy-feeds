"""Postcode → location and Octopus region, against the two sources' real shapes."""

from __future__ import annotations

import httpx
import pytest

from solarclub.ingest.geo import PostcodeError, lookup_postcode, normalise


def _client(routes: dict[str, httpx.Response]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        for prefix, resp in routes.items():
            if str(request.url).startswith(prefix):
                return resp
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# Shapes captured from the live APIs, 10 Sep 2026.
PC = httpx.Response(
    200,
    json={
        "status": 200,
        "result": {
            "postcode": "SW1A 1AA",
            "latitude": 51.50101,
            "longitude": -0.141563,
            "admin_district": "Westminster",
        },
    },
)
GSP = httpx.Response(200, json={"count": 1, "results": [{"group_id": "_C"}]})


async def test_a_postcode_gives_the_location_and_the_octopus_region() -> None:
    client = _client(
        {
            "https://api.postcodes.io/postcodes/SW1A1AA": PC,
            "https://api.oegb-kraken.energy/v1/industry/grid-supply-points/": GSP,
        }
    )
    loc = await lookup_postcode("sw1a1aa", client=client)
    assert (loc.postcode, loc.latitude, loc.longitude) == ("SW1A 1AA", 51.50101, -0.141563)
    assert loc.octopus_region == "C" and loc.octopus_region_name == "London"
    assert loc.district == "Westminster"


async def test_an_unknown_postcode_is_an_error_never_a_default_location() -> None:
    client = _client({"https://api.postcodes.io/": httpx.Response(404, json={"status": 404})})
    with pytest.raises(PostcodeError, match="postcode wasn't found"):
        await lookup_postcode("ZZ1 1ZZ", client=client)


async def test_junk_is_refused_before_any_request() -> None:
    client = _client({})
    with pytest.raises(PostcodeError, match="UK postcode"):
        await lookup_postcode("hello world", client=client)


async def test_an_ambiguous_region_is_left_unset_rather_than_guessed() -> None:
    """Octopus can return more than one supply point near a boundary. Then the
    owner picks; we do not choose one of two regions for them."""
    two = httpx.Response(
        200, json={"count": 2, "results": [{"group_id": "_A"}, {"group_id": "_B"}]}
    )
    client = _client(
        {
            "https://api.postcodes.io/postcodes/": PC,
            "https://api.oegb-kraken.energy/v1/industry/grid-supply-points/": two,
        }
    )
    loc = await lookup_postcode("SW1A 1AA", client=client)
    assert loc.octopus_region is None


def test_postcodes_are_normalised() -> None:
    assert normalise("  sw1a   1aa ") == "SW1A 1AA"
