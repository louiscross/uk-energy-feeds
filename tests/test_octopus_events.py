from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from uk_energy_feeds import octopus_events


async def test_obtain_token_and_graphql_error_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        api_key = body["variables"].get("apiKey")
        if api_key == "bad":
            return httpx.Response(
                200,
                json={
                    "errors": [
                        {
                            "message": "Invalid credentials.",
                            "extensions": {"errorCode": "KT-CT-1138"},
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-ok"}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await octopus_events.obtain_token("good", client=client) == "jwt-ok"
        with pytest.raises(octopus_events.OctopusEventsError) as exc_info:
            await octopus_events.obtain_token("bad", client=client)
    assert exc_info.value.code == "KT-CT-1138"


def test_parse_saving_sessions_filters_region_and_computes_rate() -> None:
    payload = {
        "savingSessions": {
            "events": [
                {
                    "id": 10,
                    "code": "OCTO-LOCAL",
                    "startAt": "2026-11-20T17:00:00Z",
                    "endAt": "2026-11-20T18:00:00Z",
                    "eventType": "TURN_DOWN",
                    "rewardPerKwhInOctoPoints": 160,
                    "targetRegion": [{"regionId": 12}],
                },
                {
                    "id": 11,
                    "code": "OCTO-OTHER-REGION",
                    "startAt": "2026-11-20T18:00:00Z",
                    "endAt": "2026-11-20T19:00:00Z",
                    "eventType": "TURN_DOWN",
                    "rewardPerKwhInOctoPoints": 160,
                    "targetRegion": [{"regionId": 14}],
                },
                {
                    "id": 12,
                    "code": "POWER-UP-PTS",
                    "startAt": "2026-11-21T12:00:00Z",
                    "endAt": "2026-11-21T13:00:00Z",
                    "eventType": "TURN_UP",
                    "rewardPerKwhInOctoPoints": 0,
                    "targetRegion": [],
                },
            ],
            "account": {
                "hasJoinedCampaign": True,
                "signedUpMeterPoint": {"regionId": 12},
                "joinedEvents": [
                    {
                        "eventId": 10,
                        "eventType": "TURN_DOWN",
                        "rewardGivenInOctoPoints": 200,
                        "rewardGivenInPence": 25,
                        "energyDeltaKwh": 1.25,
                    },
                    {
                        "eventId": 99,
                        "eventType": "WEEKEND_HAPPY_HOUR",
                        "eventStatus": "UPCOMING",
                        "startAt": "2026-11-22T14:00:00Z",
                        "endAt": "2026-11-22T15:00:00Z",
                    },
                ],
            },
        }
    }

    parsed = octopus_events.parse_saving_sessions(payload)
    assert parsed.signed_up is True
    assert [s.code for s in parsed.sessions] == ["OCTO-LOCAL", "POWER-UP-PTS"]
    assert parsed.sessions[0].joined is True
    assert parsed.sessions[0].p_per_kwh == pytest.approx(20.0)
    assert parsed.sessions[1].p_per_kwh is None
    assert len(parsed.happy_hours) == 1
    assert parsed.happy_hours[0].code == "happy-hour-99"
    assert len(parsed.results) == 1
    assert parsed.results[0].pence == 25


async def test_fetch_events_falls_back_to_account_import_meter() -> None:
    campaign_spids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/accounts/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "number": "A-12345678",
                    "properties": [
                        {
                            "address_line_1": "1 Test Road",
                            "postcode": "SW1A 1AA",
                            "electricity_meter_points": [
                                {
                                    "mpan": "2222222222222",
                                    "is_export": False,
                                    "meters": [{"serial_number": "S1"}],
                                    "agreements": [],
                                }
                            ],
                        }
                    ],
                },
            )
        if request.url.path.endswith("/v1/graphql/") and "backend.octopus" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "savingSessions": {
                            "events": [],
                            "account": {
                                "hasJoinedCampaign": False,
                                "signedUpMeterPoint": None,
                                "joinedEvents": [],
                            },
                        }
                    }
                },
            )
        body = json.loads(request.content.decode())
        query = body["query"]
        variables = body["variables"]
        if "obtainKrakenToken" in query:
            return httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "tok"}}})
        if "CampaignEvents" in query:
            spid = variables["spid"]
            campaign_spids.append(spid)
            if spid == "1111111111111":
                return httpx.Response(
                    200,
                    json={
                        "errors": [
                            {"message": "Market supply point is not associated with the account"}
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "customerFlexibilityCampaignEvents": {
                            "edges": [
                                {
                                    "node": {
                                        "code": "FE-1",
                                        "name": "Free Electricity",
                                        "startAt": "2026-12-15T13:00:00Z",
                                        "endAt": "2026-12-15T14:00:00Z",
                                    }
                                }
                            ]
                        }
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await octopus_events.fetch_events(
            "sk-test",
            "1111111111111",
            account_number="A-12345678",
            now=now,
            client=client,
        )

    assert campaign_spids == ["1111111111111", "2222222222222"]
    assert res.sessions_read is True
    assert [e.code for e in res.events] == ["FE-1"]
