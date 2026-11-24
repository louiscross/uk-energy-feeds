"""Met Office storm warnings (#775, 0130, ingest.storms): read once for the
UK every three hours, matched to each house's warning region, and filled for
by the plan as a planned cut is."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from solarclub.ingest import outages, storms

NOW = datetime(2026, 11, 24, 16, 30, tzinfo=UTC)


def _item(title: str, valid: str, wid: str, region: str) -> str:
    link = (
        "https://www.metoffice.gov.uk/weather/warnings-and-advice/uk-warnings"
        f"#?date=2026-11-24&amp;id={wid}&amp;referrer=rss"
    )
    return f"""
        <item>
            <title>{title}</title>
            <link>{link}</link>
            <description>{title}: somewhere valid from {valid}</description>
            <guid isPermaLink="false">{link}&amp;region={region}</guid>
        </item>"""


#: The feed as the Met Office wrote it on 24 Nov 2026 (its one warning, yellow
#: rain in Cornwall), with three more: amber wind in the North West on
#: Wednesday, yellow fog there, and red rain in Scotland over New Year.
FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0">
    <channel>
        <title>Met Office warnings for UK</title>
        <copyright>(c) Crown copyright</copyright>
        {
    _item(
        "Yellow warning of rain affecting South West England",
        "0801 Tue 24 Nov to 2359 Tue 24 Nov",
        "21bee47b-ec7d-4891-8d13-44c3b634a490",
        "South West England",
    )
}
        {
    _item(
        "Amber warning of wind affecting North West England",
        "0600 Wed 25 Nov to 2100 Wed 25 Nov",
        "aaaa-1",
        "North West England",
    )
}
        {
    _item(
        "Yellow warning of fog affecting North West England",
        "0000 Wed 25 Nov to 1000 Wed 25 Nov",
        "aaaa-2",
        "North West England",
    )
}
        {
    _item(
        "Red warning of rain affecting Central, Tayside &amp; Fife",
        "1800 Thu 31 Dec to 0900 Fri 01 Jan",
        "aaaa-3",
        "Central, Tayside &amp; Fife",
    )
}
    </channel>
</rss>"""


def test_each_warning_is_read_with_its_region_and_uk_times() -> None:
    by_id = {w.notice.ref: w for w in storms.parse(FEED, NOW)}
    assert set(by_id) == {"21bee47b-ec7d-4891-8d13-44c3b634a490", "aaaa-1", "aaaa-2", "aaaa-3"}
    wind = by_id["aaaa-1"]
    assert (wind.region, wind.colour, wind.weather) == ("nw", "Amber", "wind")
    # Its title word for word, and its own link (the Met Office's terms).
    assert wind.notice.reason == "Amber warning of wind affecting North West England"
    assert wind.notice.link and "id=aaaa-1" in wind.notice.link
    assert wind.notice.kind == "storm_warning" and wind.notice.source == "metoffice"
    # 06:00 UK time in November is 06:00 UTC.
    assert wind.notice.starts_at == datetime(2026, 11, 25, 6, 0, tzinfo=UTC)
    # Over New Year: the end falls in the next year.
    scot = by_id["aaaa-3"]
    assert scot.region == "ta"
    assert scot.notice.starts_at.year == 2026 and scot.notice.ends_at.year == 2027


def test_a_warning_already_over_is_left_out() -> None:
    later = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)
    assert "21bee47b-ec7d-4891-8d13-44c3b634a490" not in {
        w.notice.ref for w in storms.parse(FEED, later)
    }


@pytest.mark.parametrize(
    "colour, weather, fill",
    [
        ("Yellow", "wind", True),
        ("Yellow", "snow, ice", True),
        ("Yellow", "thunderstorm", True),
        ("Yellow", "rain", False),
        ("Amber", "rain", True),
        ("Red", "rain", True),
        ("Yellow", "fog", False),
        ("Amber", "extreme heat", False),
    ],
)
def test_which_warnings_fill_the_battery(colour: str, weather: str, fill: bool) -> None:
    assert storms.fills(colour, weather) is fill


@pytest.mark.parametrize(
    "result, region",
    [
        (
            {
                "country": "England",
                "region": "North West",
                "admin_district": "Westmorland and Furness",
            },
            "nw",
        ),
        ({"country": "England", "region": "London"}, "se"),
        ({"country": "Wales", "region": None}, "wl"),
        ({"country": "Northern Ireland"}, "ni"),
        ({"country": "Scotland", "admin_district": "Perth and Kinross"}, "ta"),
        ({"country": "Scotland", "admin_district": "Highland"}, "he"),
        # A council not in the table: no region, never a guess.
        ({"country": "Scotland", "admin_district": "Somewhere New"}, None),
        (None, None),
    ],
)
def test_a_postcode_has_its_warning_region(
    result: dict[str, Any] | None, region: str | None
) -> None:
    assert storms.region_of(result) == region


class _Repo:
    def __init__(
        self, systems: list[tuple[Any, ...]], read: dict[str, datetime] | None = None
    ) -> None:
        self.systems = [outages.House(*s) for s in systems]
        self.kept: dict[Any, list[str]] = {}
        self.read: dict[str, datetime] = dict(read or {})

    async def systems_for_outages(self) -> list[outages.House]:
        return self.systems

    async def replace_notices(
        self, source: str, by_system: dict[Any, list[Any]], fetched_at: datetime
    ) -> int:
        assert source == "metoffice"
        for system_id, cuts in by_system.items():
            self.kept[system_id] = [c.ref for c in cuts]
        return len(by_system)

    async def outage_sources_read(self) -> dict[str, datetime]:
        return dict(self.read)

    async def mark_outage_source_read(self, source: str, at: datetime) -> None:
        self.read[source] = at


POSTCODES = {
    "LA127AA": {"country": "England", "region": "North West"},
    "TR11AA": {"country": "England", "region": "South West"},
}


def _answer(asked: list[str], feed: str = FEED) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if "postcodes.io" in str(request.url):
            sent = json.loads(request.content)["postcodes"]
            return httpx.Response(
                200, json={"result": [{"query": p, "result": POSTCODES.get(p)} for p in sent]}
            )
        return httpx.Response(200, text=feed)

    return answer


@pytest.fixture(autouse=True)
def _fresh_regions() -> None:
    storms._regions.clear()


async def test_a_house_keeps_the_warnings_for_its_region_that_fill() -> None:
    asked: list[str] = []
    ulverston, truro = uuid.uuid4(), uuid.uuid4()
    repo = _Repo([(ulverston, "LA12 7AA", "G"), (truro, "TR1 1AA", "L")])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_answer(asked))) as client:
        kept = await storms.refresh(repo, client, NOW)  # type: ignore[arg-type]
    # The North West's amber wind, not its fog; Cornwall's yellow rain fills nothing.
    assert repo.kept == {ulverston: ["aaaa-1"], truro: []}
    assert kept == 1 and "metoffice" in repo.read
    # One request for the whole UK, one for both postcodes.
    assert sum("metoffice" in a for a in asked) == 1
    assert sum("postcodes.io" in a for a in asked) == 1

    # Three hours on: the postcodes are remembered, not asked again.
    asked.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_answer(asked))) as client:
        await storms.refresh(repo, client, NOW + timedelta(hours=3))  # type: ignore[arg-type]
    assert sum("postcodes.io" in a for a in asked) == 0


async def test_read_every_three_hours_not_every_hour() -> None:
    asked: list[str] = []
    repo = _Repo([(uuid.uuid4(), "LA12 7AA", "G")], read={"metoffice": NOW - timedelta(hours=1)})
    async with httpx.AsyncClient(transport=httpx.MockTransport(_answer(asked))) as client:
        assert await storms.refresh(repo, client, NOW) == 0  # type: ignore[arg-type]
    assert asked == []


async def test_with_no_warning_that_fills_no_postcode_is_asked_and_old_ones_clear() -> None:
    asked: list[str] = []
    quiet = FEED.split("<item>")[0] + "</channel></rss>"
    house = uuid.uuid4()
    repo = _Repo([(house, "LA12 7AA", "G")])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_answer(asked, quiet))) as client:
        assert await storms.refresh(repo, client, NOW) == 0  # type: ignore[arg-type]
    assert repo.kept == {house: []}
    assert not any("postcodes.io" in a for a in asked)


async def test_a_feed_that_cannot_be_read_leaves_the_warnings_as_they_were() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    repo = _Repo([(uuid.uuid4(), "LA12 7AA", "G")])
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        assert await storms.refresh(repo, client, NOW) == 0  # type: ignore[arg-type]
    assert repo.kept == {} and repo.read == {}
