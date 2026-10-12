"""Planned power cuts, from each house's network operator (#382, 0092).

Louis, 12 Oct 2026: "for storms and planned cuts, can you not find this from
your provider like Octopus or ScotEnergy, they send letters". The letter is the
network operator's (the DNO's), not the supplier's: the house's region letter
(``systems.octopus_region``, from its postcode, ``ingest.geo``) names its DNO.

What each publishes, checked 12 Oct 2026:

* **National Grid Electricity Distribution** (B, E, K, L): read. Its
  "Live Detailed Power Cuts" CSV on the Connected Data portal is open, needs no
  key, and gives each work a ``planned`` flag, ``planned_outage_start_date`` /
  ``planned_outage_end_date`` (UK local time, no zone written) and the full
  postcodes it affects. Checked 12 Oct 2026: its planned works appear once
  under way, not in advance.
* **UK Power Networks** (A, C, J): read. Its "Live Faults" dataset is open
  (no key) and lists a planned cut on its day, a few hours ahead (12 Oct
  2026: the 23:30 cut showed at 21:00, though made on 21 Sep), with
  ``planneddate`` and ``estimatedrestorationdate`` in UK local time and the
  postcode *sectors* it affects ("WD4 8;WD4 9"). Its National Energy Outage
  API, behind a free registration, may give more notice: not read yet.

So a cut is seen on the day at best: the plan fills the battery in the hours
it has. The owner's letter gives more notice; "Battery full by a time" takes
it.
* **SSEN** (H, P): its open PowerTrack feed carries live faults only.
* **Northern Powergrid** (F, M), **Electricity North West** (G), **SP Energy
  Networks** (D, N): no planned-cut feed found.

Nothing here is a guess about a house: a notice is kept only where the DNO's
own row names the house's postcode. Pure parsing apart from ``refresh``.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import httpx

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
    "enwl": "Electricity North West",
    "spen": "SP Energy Networks",
}

#: The operators whose planned cuts the backend reads today.
READ: frozenset[str] = frozenset({"nged", "ukpn"})

NGED_CSV = (
    "https://connecteddata.nationalgrid.co.uk/dataset/d6672e1e-c684-4cea-bb78-c7e5248b62a2/"
    "resource/a1365982-4e05-463c-8304-8323a2ba0ccd/download/live_detailed_power_cuts.csv"
)

UKPN_FAULTS = "https://ukpowernetworks.opendatasoft.com/api/explore/v2.1/catalog/datasets/ukpn-live-faults/records"

_UK = ZoneInfo("Europe/London")


@dataclass(frozen=True, slots=True)
class PlannedCut:
    source: str
    ref: str
    starts_at: datetime
    ends_at: datetime
    postcodes: frozenset[str]
    reason: str | None = None


def squash(postcode: str) -> str:
    """A postcode for comparing: upper case, no spaces ("ex8 4px" is "EX84PX")."""
    return re.sub(r"\s+", "", postcode).upper()


def _local(value: str) -> datetime | None:
    """NGED's "2026-07-22T12:00:00", read as UK local time; None if empty or unreadable."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=_UK)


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


def cuts_for(postcode: str | None, cuts: list[PlannedCut]) -> list[PlannedCut]:
    """The cuts whose DNO row names this house's postcode, or its sector (UK
    Power Networks names sectors: "WD4 8" for WD4 8AB)."""
    if not postcode:
        return []
    mine = squash(postcode)
    return [c for c in cuts if mine in c.postcodes or mine[:-2] in c.postcodes]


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
    return []


async def refresh(repo: Repo, client: httpx.AsyncClient, now: datetime) -> int:
    """Read each operator the backend reads once, and keep for every real system on
    its network the cuts naming its postcode. An operator that can't be read
    this time leaves its notices as they were. Returns the notices kept."""
    systems = await repo.systems_for_outages()
    by_dno: dict[str, list[tuple[uuid.UUID, str | None]]] = {}
    for system_id, postcode, region in systems:
        dno = REGION_DNO.get((region or "").upper())
        if dno in READ:
            by_dno.setdefault(dno, []).append((system_id, postcode))
    kept = 0
    for dno, houses in by_dno.items():
        try:
            cuts = await fetch(client, dno, now)
        except (httpx.HTTPError, csv.Error, UnicodeDecodeError, ValueError):
            log.warning(
                "planned cuts from %s couldn't be read; kept as they were", dno, exc_info=True
            )
            continue
        for system_id, postcode in houses:
            mine = cuts_for(postcode, cuts)
            await repo.replace_outage_notices(system_id, dno, mine, now)
            kept += len(mine)
    return kept
