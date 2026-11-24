"""Planned power cuts, from each house's network operator (#382, 0092, 0130).

Louis, 12 Oct 2026: "for storms and planned cuts, can you not find this from
your provider like Octopus or ScotEnergy, they send letters". The letter is the
network operator's (the DNO's), not the supplier's: the house's region letter
(``systems.octopus_region``, from its postcode, ``ingest.geo``) names its DNO.

What each publishes (checked 12 Oct 2026, and again 24 Nov 2026 when Louis's
own letter came from SP Electricity North West, which the backend didn't read):

* **National Grid Electricity Distribution** (B, E, K, L): read. Its
  "Live Detailed Power Cuts" CSV on the Connected Data portal is open, needs no
  key, and gives each work a ``planned`` flag, ``planned_outage_start_date`` /
  ``planned_outage_end_date`` (UK local time, no zone written) and the full
  postcodes it affects. Its planned works appear once under way, not ahead.
* **UK Power Networks** (A, C, J): read. Its "Live Faults" dataset is open
  (no key) and lists a planned cut on its day, a few hours ahead (12 Oct
  2026: the 23:30 cut showed at 21:00, though made on 21 Sep), with
  ``planneddate`` and ``estimatedrestorationdate`` in UK local time and the
  postcode *sectors* it affects ("WD4 8;WD4 9"). Its National Energy Outage
  dataset (open since) listed no planned work at all on 24 Nov 2026.
* **SSEN** (H, P): read. Its open PowerTrack feed (``getallfaults``, CC BY 4.0)
  lists planned work as type ``PSI``, with ``loggedAtUtc`` (the start),
  ``estimatedRestorationTimeUtc`` and the full postcodes in ``affectedAreas``.
  On 24 Nov 2026 at 16:16 it held that day's works, under way since 08:30.
* **Northern Powergrid** (F, M): read. Its open "live power cuts" dataset
  (Northern Powergrid Open Data Licence) lists planned work as
  ``natureofoutage`` "Planned Work on System", one row per postcode group,
  with ``loggedtime`` (the start, with its zone) and
  ``estimatedtimetillresolution``.
* **SP Electricity North West** (G): read once ``ENWL_API_KEY`` is set. Its
  "Future Planned Supply Interruptions" (``psi``, CC BY 4.0, updated daily)
  lists every planned cut days ahead, the letter's own notice, but by date
  only and as a map outline of the area, and only to registered users. A cut
  is kept where the house's postcode centre falls inside the outline, and
  runs from the start of its day (``day_only``): the time is on the letter.
* **SP Energy Networks** (D, N): its live outages need registration too. No
  connected house is on its network yet (24 Nov 2026): not read.

So the open feeds show a cut on its day at best, and the plan fills the
battery in the hours it has; SP Electricity North West's shows it days ahead.
The owner's letter gives the time; "Battery full by a time" takes it.

Lightweight (Louis, 24 Nov 2026: "make sure its lightweight and efficient"):
each feed is one request for every house on its network, never one per house;
only a feed with a connected house is read; the on-the-day feeds hourly (a cut
shows hours ahead, so a daily read would miss most), SP Electricity North
West's once a day after its update (``due``); and the database is written only
where a house's cuts changed (``Repo.replace_notices``).

Nothing here is a guess about a house: a notice is kept only where the DNO's
own row names the house's postcode, or its own outline covers it. Pure parsing
apart from ``fetch`` and ``refresh``.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple
from zoneinfo import ZoneInfo

import httpx

from solarclub.config import get_settings

if TYPE_CHECKING:
    from solarclub.db.repo import Repo

log = logging.getLogger(__name__)

#: Each region letter's network operator.
REGION_DNO: dict[str, str] = {
    "A": "ukpn",
    "B": "nged",
    "C": "ukpn",
    "D": "spen",
    "E": "nged",
    "F": "npg",
    "G": "enwl",
    "H": "ssen",
    "J": "ukpn",
    "K": "nged",
    "L": "nged",
    "M": "npg",
    "N": "spen",
    "P": "ssen",
}

#: The operators' names as owners know them (the name on the letter).
DNO_NAME: dict[str, str] = {
    "ukpn": "UK Power Networks",
    "nged": "National Grid",
    "ssen": "SSEN",
    "npg": "Northern Powergrid",
    "enwl": "SP Electricity North West",
    "spen": "SP Energy Networks",
}

#: The operators whose planned cuts the backend reads. SP Electricity North West's
#: only with its key (``keyed``).
READ: frozenset[str] = frozenset({"nged", "ukpn", "ssen", "npg", "enwl"})

NGED_CSV = (
    "https://connecteddata.nationalgrid.co.uk/dataset/d6672e1e-c684-4cea-bb78-c7e5248b62a2/"
    "resource/a1365982-4e05-463c-8304-8323a2ba0ccd/download/live_detailed_power_cuts.csv"
)

UKPN_FAULTS = "https://ukpowernetworks.opendatasoft.com/api/explore/v2.1/catalog/datasets/ukpn-live-faults/records"

SSEN_FAULTS = "https://external.distribution.prd.ssen.co.uk/opendataportal-prd/v4/api/getallfaults"

NPG_CUTS = (
    "https://northernpowergrid.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
    "live-power-cuts-data/exports/json"
)

ENWL_PSI = (
    "https://electricitynorthwest.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
    "psi/exports/json"
)

_UK = ZoneInfo("Europe/London")

#: A map outline: its rings, each a closed run of (longitude, latitude).
Shape = tuple[tuple[tuple[float, float], ...], ...]

#: SP Electricity North West updates its list once a day, by about 03:30 UK
#: time (the dataset's ``modified``, 24 Nov 2026): read once a day after it.
ENWL_UPDATED = time(4, 0)


@dataclass(frozen=True, slots=True)
class PlannedCut:
    """A notice the plan fills the battery before: a planned cut, or (from
    ``ingest.storms``) a Met Office warning, ``kind`` 'storm_warning'."""

    source: str
    ref: str
    starts_at: datetime
    ends_at: datetime
    postcodes: frozenset[str]
    reason: str | None = None
    kind: str = "planned_cut"
    #: Known by its day only: from the start of ``starts_at``'s day.
    day_only: bool = False
    link: str | None = None
    #: Where the operator gives an outline instead of postcodes.
    shape: Shape | None = None


class House(NamedTuple):
    """A real, connected house with a postcode (``Repo.systems_for_outages``)."""

    id: uuid.UUID
    postcode: str | None
    region: str | None
    lat: float | None = None
    lon: float | None = None


def squash(postcode: str) -> str:
    """A postcode for comparing: upper case, no spaces ("ex8 4px" is "EX84PX")."""
    return re.sub(r"\s+", "", postcode).upper()


def _local(value: str) -> datetime | None:
    """NGED's "2026-07-22T12:00:00", read as UK local time; a time with its
    zone ("...Z", "+00:00") as written. None if empty or unreadable."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=_UK)


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=_UK)


def keyed(source: str) -> bool:
    """Whether an operator can be read: SP Electricity North West needs its
    key (``ENWL_API_KEY``); the open feeds always can."""
    return source != "enwl" or bool(get_settings().enwl_api_key)


def due(source: str, last: datetime | None, now: datetime) -> bool:
    """Whether a feed is read this hour. The on-the-day feeds list a cut a few
    hours ahead, so every hour; SP Electricity North West's lists them days
    ahead and changes once a day, so once, after its update."""
    if last is None:
        return True
    if source == "enwl":
        today = now.astimezone(_UK).date()
        updated = datetime.combine(today, ENWL_UPDATED, tzinfo=_UK)
        if now < updated:
            updated -= timedelta(days=1)
        return last < updated
    return now - last >= timedelta(minutes=50)


def parse_nged(text: str, now: datetime) -> list[PlannedCut]:
    """The planned, not yet finished works in NGED's detailed CSV that name at
    least one postcode."""
    out: list[PlannedCut] = []
    for row in csv.DictReader(io.StringIO(text.lstrip("﻿"))):
        if (row.get("planned") or "").strip().lower() != "true":
            continue
        start = _local(row.get("planned_outage_start_date", ""))
        end = _local(row.get("planned_outage_end_date", ""))
        if start is None or end is None or end <= start or end <= now:
            continue
        codes = frozenset(squash(p) for p in (row.get("postcode") or "").split(",") if p.strip())
        if not codes:
            continue
        reason = (row.get("planned_outage_reason") or "").strip() or None
        out.append(
            PlannedCut("nged", (row.get("fault_id") or "").strip(), start, end, codes, reason)
        )
    return [c for c in out if c.ref]


def parse_ukpn(records: list[dict[str, object]], now: datetime) -> list[PlannedCut]:
    """UK Power Networks' planned, not yet restored cuts with postcode sectors."""
    out: list[PlannedCut] = []
    for r in records:
        if str(r.get("powercuttype") or "") != "Planned" or r.get("restoreddatetime"):
            continue
        start = _local(str(r.get("planneddate") or ""))
        end = _local(str(r.get("estimatedrestorationdate") or ""))
        if start is None or end is None or end <= start or end <= now:
            continue
        codes = frozenset(
            squash(p) for p in str(r.get("postcodesaffected") or "").split(";") if p.strip()
        )
        ref = str(r.get("incidentreference") or "").strip()
        if codes and ref:
            reason = str(r.get("plannedincidentreason") or "").strip() or None
            out.append(PlannedCut("ukpn", ref, start, end, codes, reason))
    return out


def parse_ssen(faults: Iterable[Mapping[str, Any]], now: datetime) -> list[PlannedCut]:
    """SSEN's planned supply interruptions (type ``PSI``) not yet over, with
    the full postcodes they affect."""
    out: list[PlannedCut] = []
    for f in faults:
        if str(f.get("type") or "") != "PSI":
            continue
        start = _local(str(f.get("loggedAtUtc") or ""))
        end = _local(str(f.get("estimatedRestorationTimeUtc") or ""))
        if start is None or end is None or end <= start or end <= now:
            continue
        codes = frozenset(squash(str(p)) for p in f.get("affectedAreas") or [] if str(p).strip())
        ref = str(f.get("reference") or "").strip()
        if codes and ref:
            out.append(PlannedCut("ssen", ref, start, end, codes))
    return out


#: Northern Powergrid's word for a planned cut, and the fields read.
NPG_PLANNED = "Planned Work on System"
NPG_FIELDS = (
    "reference, natureofoutage, loggedtime, estimatedtimetillresolution, postcode, "
    "customerstagesequencemessage"
)


def parse_npg(records: Iterable[Mapping[str, Any]], now: datetime) -> list[PlannedCut]:
    """Northern Powergrid's planned work not yet over. One work comes as a
    row per group of postcodes under one ``reference``: joined into one."""
    by_ref: dict[str, PlannedCut] = {}
    for r in records:
        if str(r.get("natureofoutage") or "") != NPG_PLANNED:
            continue
        if "completed" in str(r.get("customerstagesequencemessage") or "").lower():
            continue
        start = _local(str(r.get("loggedtime") or ""))
        end = _local(str(r.get("estimatedtimetillresolution") or ""))
        if start is None or end is None or end <= start or end <= now:
            continue
        raw = r.get("postcode") or []
        codes = frozenset(
            squash(str(p)) for p in (raw if isinstance(raw, list) else [raw]) if str(p).strip()
        )
        ref = str(r.get("reference") or "").strip()
        if not codes or not ref:
            continue
        had = by_ref.get(ref)
        by_ref[ref] = (
            PlannedCut("npg", ref, start, end, codes)
            if had is None
            else PlannedCut(
                "npg",
                ref,
                min(had.starts_at, start),
                max(had.ends_at, end),
                had.postcodes | codes,
            )
        )
    return list(by_ref.values())


def _rings(geometry: Any) -> Shape | None:
    """A GeoJSON Polygon or MultiPolygon's rings (a Feature's geometry too)."""
    if not isinstance(geometry, dict):
        return None
    if geometry.get("type") == "Feature":
        return _rings(geometry.get("geometry"))
    coords = geometry.get("coordinates")
    kind = geometry.get("type")
    polys = [coords] if kind == "Polygon" else coords if kind == "MultiPolygon" else None
    if not isinstance(polys, list):
        return None
    rings: list[tuple[tuple[float, float], ...]] = []
    try:
        for poly in polys:
            for ring in poly:
                pts = tuple((float(p[0]), float(p[1])) for p in ring)
                if len(pts) >= 3:
                    rings.append(pts)
    except (TypeError, ValueError, IndexError):
        return None
    return tuple(rings) or None


def inside(shape: Shape, lon: float, lat: float) -> bool:
    """Whether a point is inside an outline: crossings counted over every ring
    (even-odd), which holds for holes and for several polygons."""
    crossed = False
    for ring in shape:
        n = len(ring)
        for i in range(n):
            (x1, y1), (x2, y2) = ring[i], ring[(i + 1) % n]
            if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
                crossed = not crossed
    return crossed


def parse_enwl(records: Iterable[Mapping[str, Any]], now: datetime) -> list[PlannedCut]:
    """SP Electricity North West's future planned interruptions: each by its
    date (and last date) and outline. Known by date only, a cut runs from the
    start of its day to the end of its last (``day_only``): the time is on the
    owner's letter, never guessed here."""
    out: list[PlannedCut] = []
    for r in records:
        try:
            first = date.fromisoformat(str(r.get("outage_date") or "")[:10])
        except ValueError:
            continue
        try:
            last = date.fromisoformat(str(r.get("outage_end_date") or "")[:10])
        except ValueError:
            last = first
        start, end = _day_start(first), _day_start(max(first, last) + timedelta(days=1))
        shape = _rings(r.get("geo_shape"))
        ref = str(r.get("cifms_no") or "").strip()
        if end <= now or shape is None or not ref:
            continue
        out.append(PlannedCut("enwl", ref, start, end, frozenset(), day_only=True, shape=shape))
    return out


def cuts_for(
    postcode: str | None, cuts: Sequence[PlannedCut], *, at: tuple[float, float] | None = None
) -> list[PlannedCut]:
    """The cuts whose DNO row names this house's postcode, or its sector (UK
    Power Networks names sectors: "WD4 8" for WD4 8AB), or whose outline
    covers its postcode's centre ``at`` (latitude, longitude)."""
    if not postcode:
        return []
    mine = squash(postcode)
    out: list[PlannedCut] = []
    for c in cuts:
        if c.shape is not None:
            if at is not None and inside(c.shape, at[1], at[0]):
                out.append(c)
        elif mine in c.postcodes or mine[:-2] in c.postcodes:
            out.append(c)
    return out


async def fetch(client: httpx.AsyncClient, source: str, now: datetime) -> list[PlannedCut]:
    """Every planned cut one operator publishes now; [] for one not read."""
    if source == "nged":
        res = await client.get(NGED_CSV, timeout=30.0)
        res.raise_for_status()
        return parse_nged(res.text, now)
    if source == "ukpn":
        res = await client.get(
            UKPN_FAULTS,
            params={"where": "powercuttype='Planned' and restoreddatetime is null", "limit": "100"},
            timeout=30.0,
        )
        res.raise_for_status()
        return parse_ukpn(list(res.json().get("results") or []), now)
    if source == "ssen":
        res = await client.get(SSEN_FAULTS, timeout=30.0)
        res.raise_for_status()
        return parse_ssen(list(res.json().get("faults") or []), now)
    if source == "npg":
        # Only the planned rows and the fields read, filtered by Northern
        # Powergrid (24 Nov 2026: 209 rows, 243 KB with every field, 58 KB so).
        res = await client.get(
            NPG_CUTS,
            params={"where": f"natureofoutage='{NPG_PLANNED}'", "select": NPG_FIELDS},
            timeout=60.0,
        )
        res.raise_for_status()
        return parse_npg(list(res.json() or []), now)
    if source == "enwl":
        # The key goes in a header, never the address, so it stays out of logs.
        res = await client.get(
            ENWL_PSI,
            headers={"Authorization": f"Apikey {get_settings().enwl_api_key}"},
            timeout=60.0,
        )
        res.raise_for_status()
        return parse_enwl(list(res.json() or []), now)
    return []


async def refresh(repo: Repo, client: httpx.AsyncClient, now: datetime) -> int:
    """Read each operator that is due (``due``) and has a connected house on
    its network, once, and keep for each of its houses the cuts that touch it.
    An operator that can't be read this time leaves its notices as they were;
    one read in full is marked read (``outage_sources``), which Preferences'
    "Watching" goes by. The database is written only where a house's cuts
    changed (``Repo.replace_notices``). Returns the notices kept."""
    by_dno: dict[str, list[House]] = {}
    for house in await repo.systems_for_outages():
        dno = REGION_DNO.get((house.region or "").upper())
        if dno in READ and keyed(dno):
            by_dno.setdefault(dno, []).append(house)
    if not by_dno:
        return 0
    last = await repo.outage_sources_read()
    kept = 0
    for dno, houses in by_dno.items():
        if not due(dno, last.get(dno), now):
            continue
        try:
            cuts = await fetch(client, dno, now)
        except (httpx.HTTPError, csv.Error, UnicodeDecodeError, ValueError, AttributeError):
            log.warning(
                "planned cuts from %s couldn't be read; kept as they were", dno, exc_info=True
            )
            continue
        mine: dict[uuid.UUID, list[PlannedCut]] = {}
        for h in houses:
            at = (h.lat, h.lon) if h.lat is not None and h.lon is not None else None
            mine[h.id] = cuts_for(h.postcode, cuts, at=at)
            kept += len(mine[h.id])
        await repo.replace_notices(dno, mine, now)
        await repo.mark_outage_source_read(dno, now)
    return kept
