from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from uk_energy_feeds import bright


async def test_sign_in_returns_token_and_raises_on_refusal() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        payload = json.loads(request.content.decode())
        if payload["password"] == "wrong":
            return httpx.Response(401, json={"error": "invalid credentials"})
        if payload["password"] == "invalid-flag":
            return httpx.Response(200, json={"valid": False, "token": "ignored"})
        return httpx.Response(200, json={"valid": True, "token": "jwt-token-123"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        token = await bright.sign_in(client, "user@example.com", "good-pass")
        assert token == "jwt-token-123"
        assert seen_headers["applicationid"] == bright.APPLICATION_ID

        with pytest.raises(bright.BrightAuthError):
            await bright.sign_in(client, "user@example.com", "wrong")

        with pytest.raises(bright.BrightAuthError):
            await bright.sign_in(client, "user@example.com", "invalid-flag")


async def test_electricity_meter_prefers_active_and_falls_back_to_lapsed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/virtualentity"):
            return httpx.Response(200, json=[{"veId": "ve-1", "name": "Home"}])
        return httpx.Response(
            200,
            json={
                "resources": [
                    {
                        "resourceId": "r-lapsed",
                        "classifier": "electricity.consumption",
                        "active": False,
                    },
                    {
                        "resourceId": "r-live",
                        "classifier": "electricity.consumption",
                        "active": True,
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        meter = await bright.electricity_meter(client, "tok")
    assert meter == bright.BrightMeter(resource_id="r-live", home="Home")


async def test_electricity_meter_errors_report_account_summary() -> None:
    mode = "empty"

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "empty":
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/virtualentity"):
            return httpx.Response(200, json=[{"veId": "ve-gas", "name": "Flat"}])
        return httpx.Response(
            200,
            json={
                "resources": [
                    {"resourceId": "r-g", "classifier": "gas.consumption", "active": True}
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(bright.BrightNoHome) as no_home:
            await bright.electricity_meter(client, "tok")
        assert "0 home(s)" in no_home.value.found

        mode = "gas_only"
        with pytest.raises(bright.BrightNoMeter) as no_meter:
            await bright.electricity_meter(client, "tok")
        assert "1 home(s)" in no_meter.value.found
        assert "gas.consumption" in no_meter.value.found
        assert "r-g" not in no_meter.value.found


async def test_fetch_readings_passes_nulls_1_and_skips_null_or_negative() -> None:
    t0 = int(datetime(2026, 10, 1, 0, 0, tzinfo=UTC).timestamp())
    t1 = t0 + 1800
    t2 = t0 + 3600
    t3 = t0 + 5400
    seen_params: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "status": "OK",
                "data": [
                    [t1, None],
                    [t2, -0.4],
                    [t0, 0.25],
                    [t3, 0.0],
                ],
            },
        )

    start = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    end = datetime(2026, 10, 1, 2, 0, tzinfo=UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await bright.fetch_readings(client, "tok", "res-1", start, end)

    assert seen_params["nulls"] == "1"
    assert seen_params["period"] == "PT30M"
    assert [(r.start, r.kwh, r.mean_w) for r in rows] == [
        (datetime(2026, 10, 1, 0, 0, tzinfo=UTC), 0.25, 500.0),
        (datetime(2026, 10, 1, 1, 30, tzinfo=UTC), 0.0, 0.0),
    ]
