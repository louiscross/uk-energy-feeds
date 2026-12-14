"""Met Office severe weather warnings for UK postcode areas.

Reads the UK warnings RSS feed (``WARNINGS``) once every three hours
(``EVERY``) rather than once per house, maps house postcodes to Met Office
warning regions via postcodes.io, and returns power-cut-relevant warnings
(wind, snow, ice, thunderstorms, lightning, and amber or red rain).
"""

from __future__ import annotations

import logging
import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from uk_energy_feeds import outages
from uk_energy_feeds.outages import House, OutageStore, PlannedCut

log = logging.getLogger(__name__)

WARNINGS = "https://www.metoffice.gov.uk/public/data/PWSCache/WarningsRSS/Region/UK"
POSTCODES_BULK = "https://api.postcodes.io/postcodes"

SOURCE = "metoffice"

#: How often the feed is read. A warning is usually out a day or more ahead.
EVERY = timedelta(hours=3)

_UK = ZoneInfo("Europe/London")

#: The Met Office's warning regions, by the name its titles use.
REGIONS: dict[str, str] = {
    "Orkney & Shetland": "os",
    "Highlands & Eilean Siar": "he",
    "Grampian": "gr",
    "Strathclyde": "st",
    "Central, Tayside & Fife": "ta",
    "SW Scotland, Lothian Borders": "dg",
    "Northern Ireland": "ni",
    "Wales": "wl",
    "North West England": "nw",
    "North East England": "ne",
    "Yorkshire & Humber": "yh",
    "West Midlands": "wm",
    "East Midlands": "em",
    "East of England": "ee",
    "South West England": "sw",
    "London & South East England": "se",
}

#: England's ONS regions (postcodes.io ``region``) to the Met Office's.
_ENGLAND: dict[str, str] = {
    "North East": "ne",
    "North West": "nw",
    "Yorkshire and The Humber": "yh",
    "East Midlands": "em",
    "West Midlands": "wm",
    "East of England": "ee",
    "London": "se",
    "South East": "se",
    "South West": "sw",
}

#: Scotland's council areas (postcodes.io ``admin_district``) to the Met
#: Office's six Scottish regions.
_SCOTLAND: dict[str, str] = {
    **dict.fromkeys(["Orkney Islands", "Shetland Islands"], "os"),
    **dict.fromkeys(["Highland", "Na h-Eileanan Siar"], "he"),
    **dict.fromkeys(["Aberdeen City", "Aberdeenshire", "Moray"], "gr"),
    **dict.fromkeys(
        [
            "Angus",
            "Dundee City",
            "Perth and Kinross",
            "Fife",
            "Stirling",
            "Falkirk",
            "Clackmannanshire",
        ],
        "ta",
    ),
    **dict.fromkeys(
        [
            "Argyll and Bute",
            "East Ayrshire",
            "North Ayrshire",
            "South Ayrshire",
            "East Dunbartonshire",
            "West Dunbartonshire",
            "East Renfrewshire",
            "Renfrewshire",
            "Inverclyde",
            "Glasgow City",
            "North Lanarkshire",
            "South Lanarkshire",
        ],
        "st",
    ),
    **dict.fromkeys(
        [
            "Dumfries and Galloway",
            "Scottish Borders",
            "City of Edinburgh",
            "East Lothian",
            "Midlothian",
            "West Lothian",
        ],
        "dg",
    ),
}

#: Weather whose warning fills the battery at any colour, and rain from amber.
_ANY_COLOUR = ("wind", "snow", "ice", "thunderstorm", "lightning")

_MONTHS = {
    m: i
    for i, m in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1
    )
}

_TITLE = re.compile(r"^(Yellow|Amber|Red) warning of (.+?) affecting (.+)$", re.I)
_VALID = re.compile(
    r"valid from (\d{2})(\d{2}) \w+ (\d{1,2}) (\w{3}) to (\d{2})(\d{2}) \w+ (\d{1,2}) (\w{3})", re.I
)
_ID = re.compile(r"[?&#]id=([0-9A-Za-z-]+)")


def _key(name: str) -> str:
    return re.sub(r"[^a-z]+", " ", name.lower().replace("&", " and ")).strip()


_REGION_KEYS = {_key(n): code for n, code in REGIONS.items()}


@dataclass(frozen=True, slots=True)
class Warning:
    region: str
    colour: str
    weather: str
    notice: PlannedCut


def fills(colour: str, weather: str) -> bool:
    """Whether a warning's weather can bring the power down enough for the
    plan to fill the battery before it."""
    w = weather.lower()
    return any(k in w for k in _ANY_COLOUR) or ("rain" in w and colour.lower() != "yellow")


def _when(day: str, month: str, hhmm: tuple[str, str], now: datetime) -> datetime | None:
    """A "0600 Wed 26 Nov" as UK time, in the year that puts it nearest now."""
    m = _MONTHS.get(month.title())
    if m is None:
        return None
    best: datetime | None = None
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            at = datetime(year, m, int(day), int(hhmm[0]), int(hhmm[1]), tzinfo=_UK)
        except ValueError:
            continue
        if best is None or abs(at - now) < abs(best - now):
            best = at
    return best


def parse(xml: str, now: datetime) -> list[Warning]:
    """The warnings in the feed not yet over, each with its region's code."""
    out: list[Warning] = []
    for item in ET.fromstring(xml).iter("item"):
        title = (item.findtext("title") or "").strip()
        about = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip()
        t, v, i = _TITLE.match(title), _VALID.search(about), _ID.search(link)
        if not (t and v and i):
            continue
        region = _REGION_KEYS.get(_key(t.group(3)))
        start = _when(v.group(3), v.group(4), (v.group(1), v.group(2)), now)
        end = _when(v.group(7), v.group(8), (v.group(5), v.group(6)), now)
        if region is None or start is None or end is None or end <= start or end <= now:
            continue
        notice = PlannedCut(
            SOURCE,
            i.group(1),
            start,
            end,
            frozenset(),
            reason=title,
            kind="storm_warning",
            link=link,
        )
        out.append(Warning(region, t.group(1).title(), t.group(2), notice))
    return out


def region_of(result: dict[str, Any] | None) -> str | None:
    """A postcodes.io result's Met Office warning region; None where it can't
    be told (never a guess)."""
    if not result:
        return None
    country = result.get("country")
    if country == "Wales":
        return "wl"
    if country == "Northern Ireland":
        return "ni"
    if country == "Scotland":
        return _SCOTLAND.get(str(result.get("admin_district") or ""))
    return _ENGLAND.get(str(result.get("region") or ""))


#: Each postcode's warning region, asked once for the life of the process.
_regions: dict[str, str | None] = {}


async def regions(client: httpx.AsyncClient, postcodes: Iterable[str]) -> dict[str, str | None]:
    """Each postcode's warning region, from postcodes.io in batches of 100,
    remembered; one it couldn't answer this time is left out."""
    ask = sorted({outages.squash(p) for p in postcodes} - set(_regions))
    for i in range(0, len(ask), 100):
        res = await client.post(POSTCODES_BULK, json={"postcodes": ask[i : i + 100]}, timeout=30.0)
        res.raise_for_status()
        for row in res.json().get("result") or []:
            _regions[outages.squash(str(row.get("query") or ""))] = region_of(row.get("result"))
    return _regions


def warnings_for(region: str | None, warnings: Sequence[Warning]) -> list[PlannedCut]:
    """The warnings that fill the battery for a house in this region."""
    return [w.notice for w in warnings if w.region == region and fills(w.colour, w.weather)]


async def refresh(store: OutageStore, client: httpx.AsyncClient, now: datetime) -> int:
    """Read the UK's warnings once, when due, and keep for every house
    the ones for its region that fill the criteria. A feed that can't be read
    leaves the notices unchanged; a house whose region can't be found keeps
    its existing state. Returns the notices kept."""
    last = (await store.outage_sources_read()).get(SOURCE)
    if last is not None and now - last < EVERY - timedelta(minutes=10):
        return 0
    houses: list[House] = [h for h in await store.systems_for_outages() if h.postcode]
    if not houses:
        return 0
    try:
        res = await client.get(WARNINGS, timeout=30.0)
        res.raise_for_status()
        warnings = parse(res.text, now)
    except (httpx.HTTPError, ET.ParseError, ValueError):
        log.warning("Met Office warnings couldn't be read; kept as they were", exc_info=True)
        return 0
    live = [w for w in warnings if fills(w.colour, w.weather)]
    known: dict[str, str | None] = {}
    if live:
        try:
            known = await regions(client, [h.postcode for h in houses if h.postcode])
        except (httpx.HTTPError, ValueError):
            log.warning("postcode regions couldn't be read; storm notices kept", exc_info=True)
            return 0
    mine: dict[uuid.UUID, list[PlannedCut]] = {}
    for h in houses:
        code = outages.squash(h.postcode or "")
        if live and code not in known:
            continue
        mine[h.id] = warnings_for(known.get(code), live) if live else []
    await store.replace_notices(SOURCE, mine, now)
    await store.mark_outage_source_read(SOURCE, now)
    return sum(len(v) for v in mine.values())
