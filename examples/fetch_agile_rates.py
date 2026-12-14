"""Fetch public Octopus Agile half-hourly rates without an API key."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

from uk_energy_feeds.octopus import DEFAULT_AGILE_PRODUCT, fetch_agile_rates

VALID_REGIONS = frozenset("ABCDEFGHJKLMNP")


async def _run(region: str, hours: int) -> int:
    start = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=hours)
    rates = await fetch_agile_rates(region, start, end, product=DEFAULT_AGILE_PRODUCT)
    if not rates:
        print(f"No published rates for region {region} between {start:%H:%M} and {end:%H:%M} UTC.")
        return 0
    for slot in rates:
        print(
            f"{slot.valid_from:%Y-%m-%d %H:%M} to {slot.valid_to:%H:%M} UTC  "
            f"{slot.price_p:6.2f} p/kWh"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--region",
        default="G",
        help="UK GSP region letter (A to P, excluding I and O). Default: G (North West).",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=24,
        help="How many hours ahead to request from the current hour. Default: 24.",
    )
    args = parser.parse_args()
    region = str(args.region).strip().upper()
    if region not in VALID_REGIONS:
        allowed = ", ".join(sorted(VALID_REGIONS))
        parser.error(f"invalid region {region!r}; expected one of {allowed}")
    if args.hours <= 0 or args.hours > 168:
        parser.error("--hours must be between 1 and 168")
    return asyncio.run(_run(region, args.hours))


if __name__ == "__main__":
    raise SystemExit(main())
