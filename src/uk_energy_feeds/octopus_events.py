"""Octopus's sessions, via the Kraken GraphQL API: Power Downs and Power Ups,
the owner's booked Weekend Happy Hours, and the old Free Electricity windows.

**Power Down and Power Up** (#772) are Octopus's Saving Sessions, read from its
backend API (``BACKEND_GRAPHQL_URL``) as ``savingSessions.events``: each has a
code, a window, a direction (``TURN_DOWN`` is Power Down, ``TURN_UP`` is Power
Up) and ``rewardPerKwhInOctoPoints``, the rate. A Power Down pays Octopoints for
each kWh imported under what Octopus expected the house to use; a Power Up pays
them for each kWh used above it. Neither makes import free. An owner has to opt
in to each one (Octopus's Saving Sessions page, read 18 Nov 2026: "Remember to
opt in to each session otherwise you won't receive Octopoints"), and
``joinSavingSessionsEvent`` does that with the same Kraken token. 800 Octopoints
are £1 (octopus.energy/octoplus, read 18 Nov 2026), so a point is 1/8p.

``savingSessions.account.joinedEvents`` says which the account has joined and,
once Octopus has worked a session out, what it paid. Every field here was
checked against the live schema by introspection on 18 Nov 2026. Until then
Power Downs were read from ``customerFlexibilityCampaignEvents`` under guessed
campaign slugs, and no Power Down or Power Up was ever stored for any home on
live (checked 18 Nov 2026).

**Free Electricity** (``free_electricity``, kind ``power_up``) is the older
scheme, in which import really was 0p. Octopus says Power Ups replace it; its
windows are still read, as the campaign's slug still answers.

**Weekend Happy Hours** (#792) are a third kind: an hour, usually on a Sunday
between 11:00 and 15:00, that the owner books on Octopus's dashboard, in which
all their import is free up to 16 kWh, battery charging included (Octopus's
page, read 16 Nov 2026; the scheme runs to 14 Feb 2027). They come back in the
same ``joinedEvents``, with ``eventType`` ``WEEKEND_HAPPY_HOUR``. Only booked
hours come back: an hour the owner has not booked is not free, so it is never
planned as if it were.

The REST tariff endpoints are public and unauthenticated; these are not. They
need the account's own API key, exchanged for a Kraken token. A system without
an Octopus credential simply has no events: a no-op, not an error.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import httpx
from dateutil import parser as dtparser

log = logging.getLogger(__name__)

GRAPHQL_URL = "https://api.oegb-kraken.energy/v1/graphql/"
#: Where the owner's booked Happy Hours are (#792); the same Kraken token works.
BACKEND_GRAPHQL_URL = "https://api.backend.octopus.energy/v1/graphql/"

#: ``SavingSessionsFlowDirection``: TURN_DOWN, TURN_UP, WEEKEND_HAPPY_HOUR.
HAPPY_HOUR_TYPE = "WEEKEND_HAPPY_HOUR"
#: A booking still to come or under way; a cancelled one is neither.
_HAPPY_HOUR_LIVE = frozenset({"UPCOMING", "ONGOING"})

#: The old Free Electricity campaign (kind ``power_up``), confirmed against the
#: live API.
POWER_UP_SLUG = "free_electricity"

#: Octopus's direction for a session, and the backend's kind for it (#772).
SESSION_KINDS = {"TURN_DOWN": "power_down", "TURN_UP": "power_up_points"}
#: 800 Octopoints are £1 (octopus.energy/octoplus, read 18 Nov 2026).
POINTS_PER_PENNY = 8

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


#: Every session Octopus has announced, and this account's part in them: which
#: it has joined, and what each paid. The booked Happy Hours are among the
#: joined events.
_SAVING_SESSIONS_QUERY = """
query SavingSessions($account: String!) {
  savingSessions {
    events {
      id code startAt endAt eventType rewardPerKwhInOctoPoints
      targetRegion { regionId }
    }
    account(accountNumber: $account) {
      hasJoinedCampaign
      signedUpMeterPoint { regionId }
      joinedEvents {
        eventId startAt endAt eventType eventStatus
        rewardGivenInOctoPoints rewardGivenInPence energyDeltaKwh
      }
    }
  }
}
"""

_JOIN_MUTATION = """
mutation Join($account: String!, $code: String!) {
  joinSavingSessionsEvent(input: {accountNumber: $account, eventCode: $code}) {
    joinedEventCodes
  }
}
"""


class OctopusEventsError(RuntimeError):
    """The API refused us. Never fatal — the caller degrades to no events.

    ``code`` is Octopus's own error code where it gave one
    (``extensions.errorCode``, e.g. ``KT-CT-4340``), so a caller can tell a
    refusal it expects from a fault."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CampaignEvent:
    code: str
    name: str
    start: datetime
    end: datetime
    kind: str  # "power_up" | "power_down" | "happy_hour"


@dataclass(frozen=True, slots=True)
class Session:
    """A Power Down or Power Up Octopus has announced for this house's region."""

    event_id: int
    code: str
    kind: str  # "power_down" | "power_up_points"
    start: datetime
    end: datetime
    #: Octopoints a kWh; ``None`` when Octopus gave none (or 0).
    points_per_kwh: int | None
    joined: bool

    @property
    def p_per_kwh(self) -> float | None:
        """The rate in pence, at 800 Octopoints to £1."""
        return None if self.points_per_kwh is None else self.points_per_kwh / POINTS_PER_PENNY


@dataclass(frozen=True, slots=True)
class SessionResult:
    """What a joined session paid, once Octopus has worked it out."""

    event_id: int
    points: int | None
    pence: int | None
    kwh: float | None


@dataclass(frozen=True, slots=True)
class SavingSessionsRead:
    """One read of ``savingSessions`` for an account."""

    sessions: list[Session]
    happy_hours: list[CampaignEvent]
    results: list[SessionResult]
    #: The account has signed up to Octopus's sessions: an event can only be
    #: joined once it has.
    signed_up: bool


@dataclass(frozen=True, slots=True)
class EventsResult:
    events: list[CampaignEvent]
    #: Whether ``savingSessions`` was read. ``False`` is "not known", never
    #: "none": the caller keeps what it last saw, booked Happy Hours included.
    sessions_read: bool = False
    sessions: list[Session] = field(default_factory=list)
    results: list[SessionResult] = field(default_factory=list)
    signed_up: bool = False
    #: The codes the backend joined for the owner in this fetch.
    joined_now: list[str] = field(default_factory=list)

    @property
    def happy_hours_read(self) -> bool:
        return self.sessions_read


async def _post(
    client: httpx.AsyncClient,
    query: str,
    variables: dict[str, Any],
    token: str | None = None,
    *,
    url: str = GRAPHQL_URL,
) -> dict[str, Any]:
    headers = {"Authorization": token} if token else {}
    resp = await client.post(url, json={"query": query, "variables": variables}, headers=headers)
    resp.raise_for_status()
    payload = resp.json()
    # GraphQL reports failures in a 200 body, so status alone proves nothing.
    if payload.get("errors"):
        first = payload["errors"][0]
        extensions = first.get("extensions") if isinstance(first, dict) else None
        code = extensions.get("errorCode") if isinstance(extensions, dict) else None
        raise OctopusEventsError(
            str(first.get("message", "unknown error")),
            code=str(code) if code else None,
        )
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


def parse_happy_hours(payload: dict[str, Any]) -> list[CampaignEvent]:
    """The owner's booked Weekend Happy Hours from a ``savingSessions`` answer,
    earliest first. A booking has no code of its own, so it is
    ``happy-hour-{eventId}``; one with a missing field is skipped."""
    account = ((payload.get("savingSessions") or {}).get("account")) or {}
    out: list[CampaignEvent] = []
    for node in account.get("joinedEvents") or []:
        if not isinstance(node, dict):
            continue
        if node.get("eventType") != HAPPY_HOUR_TYPE:
            continue
        if node.get("eventStatus") not in _HAPPY_HOUR_LIVE:
            continue
        event_id, start, end = node.get("eventId"), node.get("startAt"), node.get("endAt")
        if event_id is None or not start or not end:
            continue
        out.append(
            CampaignEvent(
                code=f"happy-hour-{event_id}",
                name="Weekend Happy Hour",
                start=dtparser.isoparse(str(start)),
                end=dtparser.isoparse(str(end)),
                kind="happy_hour",
            )
        )
    out.sort(key=lambda e: e.start)
    return out


def _int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def parse_saving_sessions(payload: dict[str, Any]) -> SavingSessionsRead:
    """The Power Downs and Power Ups for this house, what the joined ones paid,
    and the booked Happy Hours, from a ``savingSessions`` answer.

    A session aimed at regions (``targetRegion``) is kept only when the account's
    signed-up meter is in one of them; when Octopus doesn't say which region the
    meter is in, such a session is left out, since it can't be told to be this
    house's. One with a missing field is skipped. A rate of 0 or none is
    ``None``: not known, never "pays nothing"."""
    root = payload.get("savingSessions") or {}
    account = root.get("account") or {}
    meter = account.get("signedUpMeterPoint") or {}
    region = _int(meter.get("regionId"))
    joined_nodes = [n for n in account.get("joinedEvents") or [] if isinstance(n, dict)]
    joined_ids = {_int(n.get("eventId")) for n in joined_nodes} - {None}

    sessions: list[Session] = []
    for node in root.get("events") or []:
        if not isinstance(node, dict):
            continue
        kind = SESSION_KINDS.get(str(node.get("eventType")))
        event_id, code = _int(node.get("id")), node.get("code")
        start, end = node.get("startAt"), node.get("endAt")
        if kind is None or event_id is None or not code or not start or not end:
            continue
        targets = {
            _int(t.get("regionId")) for t in node.get("targetRegion") or [] if isinstance(t, dict)
        } - {None}
        if targets and region not in targets:
            continue
        points = _int(node.get("rewardPerKwhInOctoPoints"))
        sessions.append(
            Session(
                event_id=event_id,
                code=str(code),
                kind=kind,
                start=dtparser.isoparse(str(start)),
                end=dtparser.isoparse(str(end)),
                points_per_kwh=points if points else None,
                joined=event_id in joined_ids,
            )
        )
    sessions.sort(key=lambda e: e.start)

    results: list[SessionResult] = []
    for node in joined_nodes:
        if node.get("eventType") not in SESSION_KINDS:
            continue
        event_id = _int(node.get("eventId"))
        points, pence = (
            _int(node.get("rewardGivenInOctoPoints")),
            _int(node.get("rewardGivenInPence")),
        )
        kwh = node.get("energyDeltaKwh")
        if event_id is None or (points is None and pence is None):
            continue
        results.append(
            SessionResult(
                event_id=event_id,
                points=points,
                pence=pence,
                kwh=float(kwh) if isinstance(kwh, (int, float)) else None,
            )
        )

    return SavingSessionsRead(
        sessions=sessions,
        happy_hours=parse_happy_hours(payload),
        results=results,
        signed_up=bool(account.get("hasJoinedCampaign")),
    )


async def fetch_saving_sessions(
    token: str, account: str, *, client: httpx.AsyncClient
) -> SavingSessionsRead:
    """Octopus's sessions and this account's part in them, from its backend API."""
    data = await _post(
        client, _SAVING_SESSIONS_QUERY, {"account": account}, token=token, url=BACKEND_GRAPHQL_URL
    )
    return parse_saving_sessions(data)


async def join_session(token: str, account: str, code: str, *, client: httpx.AsyncClient) -> bool:
    """Opt the account in to one session. True when Octopus lists it as joined."""
    data = await _post(
        client,
        _JOIN_MUTATION,
        {"account": account, "code": code},
        token=token,
        url=BACKEND_GRAPHQL_URL,
    )
    codes = (data.get("joinSavingSessionsEvent") or {}).get("joinedEventCodes") or []
    return code in {str(c) for c in codes}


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


#: Octopus's answer when the supply point asked about is not on the account.
_NOT_ON_ACCOUNT = "not associated with the account"


async def _free_electricity(
    api_key: str, token: str, account: str, mpan: str, *, client: httpx.AsyncClient
) -> list[CampaignEvent]:
    """Free Electricity for this account, from the meter the backend holds, or from
    the account's own import meter where Octopus says the one held isn't on
    the account. Never raises: Free Electricity rows are never dropped as
    withdrawn, so none read leaves the ones stored as they were, and it must
    not cost the sessions and Happy Hours read after it.

    example-account, from at least 7 Dec 2026: every half hour's read failed with
    "Market supply point is not associated with the account", while the same
    key read the account's tariff each day. Its last event stored started on
    1 Dec, and because the failure ended the whole fetch, its Power Downs and
    booked Happy Hours went unread too."""
    try:
        return await _events_for_slug(
            token, account, mpan, POWER_UP_SLUG, "power_up", client=client
        )
    except Exception as exc:
        if _NOT_ON_ACCOUNT not in str(exc):
            log.warning("octopus free electricity fetch failed", exc_info=True)
            return []
    # Imported here: octopus_account reads its account number through this module.
    from solarclub.ingest.octopus_account import fetch_account

    try:
        point = (await fetch_account(api_key, account, client=client)).supply.import_point
        own = point.mpan if point is not None else None
        if own is None or own == mpan:
            log.warning(
                "octopus free electricity: the meter ending %s is not on account %s, and the "
                "account has no other import meter",
                mpan[-4:],
                account,
            )
            return []
        log.warning(
            "octopus free electricity: the meter ending %s is not on account %s; read with "
            "the account's import meter, ending %s",
            mpan[-4:],
            account,
            own[-4:],
        )
        return await _events_for_slug(token, account, own, POWER_UP_SLUG, "power_up", client=client)
    except Exception:
        log.warning("octopus free electricity fetch failed on the account's meter", exc_info=True)
        return []


async def fetch_events(
    api_key: str,
    mpan: str,
    *,
    account_number: str | None = None,
    join: bool = False,
    now: datetime | None = None,
    client: httpx.AsyncClient | None = None,
) -> EventsResult:
    """Every upcoming Free Electricity window for this account, Octopus's Power
    Downs and Power Ups, and the Weekend Happy Hours the owner has booked.

    With ``join``, each Power Down and Power Up still to start that the account
    hasn't joined is joined, where the account has signed up to Octopus's
    sessions. Joining costs the owner nothing: a session that goes badly pays
    nothing and charges nothing. One that Octopus refuses stays unjoined and is
    tried again on the next fetch.

    ``mpan`` doubles as the supply-point identifier the API wants. The account
    number is looked up from the key when not supplied.
    """
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0)
    now = now or datetime.now(tz=UTC)
    try:
        token = await obtain_token(api_key, client=client)
        account = account_number or await fetch_account_number(token, client=client)

        events = await _free_electricity(api_key, token, account, mpan, client=client)

        # A sessions outage must not cost the Free Electricity above, and must
        # not read as "none" (``sessions_read``).
        try:
            read = await fetch_saving_sessions(token, account, client=client)
        except Exception:
            log.warning("octopus saving sessions fetch failed", exc_info=True)
            return EventsResult(events=events)

        events.extend(read.happy_hours)
        sessions = read.sessions
        joined_now: list[str] = []
        if join and read.signed_up:
            for s in sessions:
                if s.joined or s.start <= now:
                    continue
                try:
                    took = await join_session(token, account, s.code, client=client)
                except (OctopusEventsError, httpx.HTTPError):
                    log.warning("octopus refused to join session %s", s.code, exc_info=True)
                    continue
                if took:
                    joined_now.append(s.code)
            if joined_now:
                done = set(joined_now)
                sessions = [replace(s, joined=True) if s.code in done else s for s in sessions]

        return EventsResult(
            events=events,
            sessions_read=True,
            sessions=sessions,
            results=read.results,
            signed_up=read.signed_up,
            joined_now=joined_now,
        )
    finally:
        if owns_client:
            await client.aclose()
