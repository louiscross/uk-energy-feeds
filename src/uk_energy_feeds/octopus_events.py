"""Octopus Power Up and Power Down windows, via the Kraken GraphQL API.

Octopus renamed these in 2025: Free Electricity became **Power Up**, Saving
Sessions became **Power Down**, and the old integration entities disappear in
January 2027. The new names are used throughout, because building against the
deprecated vocabulary would be shipping something already on a timer.

The REST tariff endpoints are public and unauthenticated; these are not. They
need the account's own API key, exchanged for a Kraken token. A system without an
Octopus credential simply has no events — that is a no-op, not an error.

**What we can and cannot get.** ``customerFlexibilityCampaignEvents`` returns a
window (name, code, start, end) and nothing else. There is no rebate rate in the
response. That is fine for Power Up, where the rate is definitionally zero, and
it is why the Power Down rate has to be declared by the owner rather than
fetched — see ``project data-provenance rules`` on not inventing numbers.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from dateutil import parser as dtparser

log = logging.getLogger(__name__)

GRAPHQL_URL = "https://api.octopus.energy/v1/graphql/"

#: Confirmed against the live API.
POWER_UP_SLUG = "free_electricity"

#: The Power Down slug is *not* confirmed. Octopus renamed the campaign and did
#: not publish the replacement, so these are tried in order and the first that
#: answers wins. An unknown slug returns an error we swallow, so a wrong guess
#: costs a log line rather than a broken plan. Update once one is verified.
POWER_DOWN_SLUGS = ("octoplus-power-down", "octoplus-saving-sessions")

_TOKEN_MUTATION = """
mutation ObtainToken($apiKey: String!) {
  obtainKrakenToken(input: {APIKey: $apiKey}) { token }
}
"""

_ACCOUNT_QUERY = """
query Viewer { viewer { accounts { number } } }
"""

_EVENTS_QUERY = """
query CampaignEvents($account: String!, $slug: String!, $spid: String!) {
  customerFlexibilityCampaignEvents(
    accountNumber: $account
    campaignSlug: $slug
    supplyPointIdentifier: $spid
    first: 25
  ) {
    edges { node { name code startAt endAt } }
  }
}
"""


class OctopusEventsError(RuntimeError):
    """The API refused us. Never fatal — the caller degrades to no events."""


@dataclass(frozen=True, slots=True)
class CampaignEvent:
    code: str
    name: str
    start: datetime
    end: datetime
    kind: str  # "power_up" | "power_down"


@dataclass(frozen=True, slots=True)
class EventsResult:
    events: list[CampaignEvent]
    #: Which POWER_DOWN_SLUGS candidate answered without error — the API confirms
    #: a slug is right (or wrong) regardless of whether any session happens to be
    #: scheduled right now. ``None`` means every candidate was rejected: the caller
    #: should surface that rather than let the feature stay silently inert.
    power_down_slug: str | None


async def _post(
    client: httpx.AsyncClient,
    query: str,
    variables: dict[str, Any],
    token: str | None = None,
) -> dict[str, Any]:
    headers = {"Authorization": token} if token else {}
    resp = await client.post(
        GRAPHQL_URL, json={"query": query, "variables": variables}, headers=headers
    )
    resp.raise_for_status()
    payload = resp.json()
    # GraphQL reports failures in a 200 body, so status alone proves nothing.
    if payload.get("errors"):
        raise OctopusEventsError(str(payload["errors"][0].get("message", "unknown error")))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise OctopusEventsError("response had no data")
    return data


async def obtain_token(api_key: str, *, client: httpx.AsyncClient) -> str:
    data = await _post(client, _TOKEN_MUTATION, {"apiKey": api_key})
    token = (data.get("obtainKrakenToken") or {}).get("token")
    if not token:
        raise OctopusEventsError("no token returned")
    return str(token)


async def fetch_account_number(token: str, *, client: httpx.AsyncClient) -> str:
    """The account the key belongs to, so the owner needn't type it in."""
    data = await _post(client, _ACCOUNT_QUERY, {}, token=token)
    accounts = ((data.get("viewer") or {}).get("accounts")) or []
    if not accounts:
        raise OctopusEventsError("the API key has no accounts")
    return str(accounts[0]["number"])


def parse_events(payload: dict[str, Any], kind: str) -> list[CampaignEvent]:
    edges = ((payload.get("customerFlexibilityCampaignEvents") or {}).get("edges")) or []
    out: list[CampaignEvent] = []
    for edge in edges:
        node = edge.get("node") or {}
        code, start, end = node.get("code"), node.get("startAt"), node.get("endAt")
        if not code or not start or not end:
            continue
        out.append(
            CampaignEvent(
                code=str(code),
                name=str(node.get("name") or ""),
                start=dtparser.isoparse(str(start)),
                end=dtparser.isoparse(str(end)),
                kind=kind,
            )
        )
    out.sort(key=lambda e: e.start)
    return out


async def _events_for_slug(
    token: str, account: str, mpan: str, slug: str, kind: str, *, client: httpx.AsyncClient
) -> list[CampaignEvent]:
    data = await _post(
        client,
        _EVENTS_QUERY,
        {"account": account, "slug": slug, "spid": mpan},
        token=token,
    )
    return parse_events(data, kind)


async def fetch_events(
    api_key: str,
    mpan: str,
    *,
    account_number: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> EventsResult:
    """Every upcoming Power Up and Power Down window for this account.

    ``mpan`` doubles as the supply-point identifier the API wants. The account
    number is looked up from the key when not supplied.
    """
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    try:
        token = await obtain_token(api_key, client=client)
        account = account_number or await fetch_account_number(token, client=client)

        events = await _events_for_slug(
            token, account, mpan, POWER_UP_SLUG, "power_up", client=client
        )

        # Only one Power Down slug can be right; stop at the first that answers
        # *without an error* — an empty-but-successful response still confirms the
        # slug, since a session simply may not be scheduled right now.
        power_down_slug: str | None = None
        for slug in POWER_DOWN_SLUGS:
            try:
                found = await _events_for_slug(
                    token, account, mpan, slug, "power_down", client=client
                )
            except (OctopusEventsError, httpx.HTTPError):
                continue
            power_down_slug = slug
            log.info("octopus power-down campaign slug %r confirmed (%d events)", slug, len(found))
            events.extend(found)
            break

        return EventsResult(events=events, power_down_slug=power_down_slug)
    finally:
        if owns_client:
            await client.aclose()
