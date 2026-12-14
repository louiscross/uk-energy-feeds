from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from uk_energy_feeds import outages

NOW = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)


def test_parse_dno_feeds_and_point_matching() -> None:
    nged_csv = (
        "\ufefffault_id,planned,planned_outage_start_date,planned_outage_end_date,postcode,planned_outage_reason\n"
        "NGED-1,true,2026-11-24T12:00:00,2026-11-24T15:00:00,\"EX8 4PX,EX8 4PY\",Pole change\n"
        "NGED-OLD,true,2026-11-23T08:00:00,2026-11-23T12:00:00,EX8 4PX,Past work\n"
        "NGED-FAULT,false,2026-11-24T12:00:00,2026-11-24T15:00:00,EX8 4PX,Fault\n"
    )
    nged = outages.parse_nged(nged_csv, NOW)
    assert len(nged) == 1
    assert nged[0].ref == "NGED-1"
    assert outages.cuts_for("ex8 4px", nged) == [nged[0]]

    ukpn = outages.parse_ukpn(
        [
            {
                "powercuttype": "Planned",
                "restoreddatetime": None,
                "planneddate": "2026-11-24T11:00:00",
                "estimatedrestorationdate": "2026-11-24T16:00:00",
                "postcodesaffected": "WD4 8;WD4 9",
                "incidentreference": "UKPN-1",
                "plannedincidentreason": "Maintenance",
            }
        ],
        NOW,
    )
    assert outages.cuts_for("WD4 8AB", ukpn) == [ukpn[0]]

    ssen = outages.parse_ssen(
        [
            {
                "type": "PSI",
                "reference": "SSEN-1",
                "loggedAtUtc": "2026-11-24T10:30:00Z",
                "estimatedRestorationTimeUtc": "2026-11-24T14:00:00Z",
                "affectedAreas": ["SO21 1AA"],
            },
            {
                "type": "HV",
                "reference": "SSEN-FAULT",
                "loggedAtUtc": "2026-11-24T10:30:00Z",
                "estimatedRestorationTimeUtc": "2026-11-24T14:00:00Z",
                "affectedAreas": ["SO21 1AA"],
            },
        ],
        NOW,
    )
    assert [c.ref for c in ssen] == ["SSEN-1"]

    npg = outages.parse_npg(
        [
            {
                "reference": "NPG-1",
                "natureofoutage": outages.NPG_PLANNED,
                "loggedtime": "2026-11-24T11:00:00+00:00",
                "estimatedtimetillresolution": "2026-11-24T15:00:00+00:00",
                "postcode": ["YO1 1AA"],
                "customerstagesequencemessage": "Planned",
            },
            {
                "reference": "NPG-1",
                "natureofoutage": outages.NPG_PLANNED,
                "loggedtime": "2026-11-24T11:30:00+00:00",
                "estimatedtimetillresolution": "2026-11-24T16:00:00+00:00",
                "postcode": ["YO1 1AB"],
                "customerstagesequencemessage": "Planned",
            },
        ],
        NOW,
    )
    assert len(npg) == 1
    assert npg[0].postcodes == frozenset({"YO11AA", "YO11AB"})

    enwl = outages.parse_enwl(
        [
            {
                "cifms_no": "ENWL-1",
                "outage_date": "2026-11-25",
                "outage_end_date": "2026-11-25",
                "geo_shape": {
                    "type": "Polygon",
                    "coordinates": [
                        [[-3.2, 54.1], [-3.0, 54.1], [-3.0, 54.3], [-3.2, 54.3], [-3.2, 54.1]]
                    ],
                },
            }
        ],
        NOW,
    )
    assert len(enwl) == 1 and enwl[0].day_only is True
    assert outages.cuts_for("LA12 7AA", enwl, at=(54.2, -3.1)) == [enwl[0]]
    assert outages.cuts_for("LA12 7AA", enwl, at=(54.5, -3.1)) == []


def test_keyed_and_due_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENWL_API_KEY", raising=False)
    assert outages.keyed("nged") is True
    assert outages.keyed("enwl") is False
    assert outages.keyed("enwl", enwl_api_key="secret-key") is True

    monkeypatch.setenv("ENWL_API_KEY", "env-key")
    assert outages.keyed("enwl") is True

    assert outages.due("nged", None, NOW) is True
    assert outages.due("nged", NOW - timedelta(minutes=30), NOW) is False
    assert outages.due("nged", NOW - timedelta(minutes=50), NOW) is True

    # ENWL refreshes once per day after 04:00 UK local time.
    assert outages.due("enwl", datetime(2026, 11, 24, 3, 55, tzinfo=UTC), NOW) is True
    assert outages.due("enwl", datetime(2026, 11, 24, 4, 5, tzinfo=UTC), NOW) is False


class _MemoryStore:
    def __init__(self, houses: list[outages.House]) -> None:
        self.houses = houses
        self.notices: dict[uuid.UUID, list[outages.PlannedCut]] = {}
        self.read_at: dict[str, datetime] = {}

    async def systems_for_outages(self) -> list[outages.House]:
        return self.houses

    async def replace_notices(
        self,
        source: str,
        by_system: dict[uuid.UUID, list[outages.PlannedCut]],
        fetched_at: datetime,
    ) -> int:
        self.notices.update(by_system)
        return len(by_system)

    async def outage_sources_read(self) -> dict[str, datetime]:
        return dict(self.read_at)

    async def mark_outage_source_read(self, source: str, at: datetime) -> None:
        self.read_at[source] = at


async def test_refresh_and_missing_enwl_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENWL_API_KEY", raising=False)
    house_id = uuid.uuid4()
    store = _MemoryStore([outages.House(house_id, "EX8 4PX", "K")])

    csv_body = (
        "fault_id,planned,planned_outage_start_date,planned_outage_end_date,postcode,planned_outage_reason\n"
        "NGED-9,true,2026-11-24T12:00:00,2026-11-24T14:00:00,EX8 4PX,Substation work\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "nationalgrid" in str(request.url):
            return httpx.Response(200, text=csv_body)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        kept = await outages.refresh(store, client, NOW)
        assert kept == 1
        assert [c.ref for c in store.notices[house_id]] == ["NGED-9"]
        assert "nged" in store.read_at

        with pytest.raises(ValueError, match="ENWL API key"):
            await outages.fetch(client, "enwl", NOW)
