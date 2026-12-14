"""Where the sun is: enough to say whether it is up at a house."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from uk_energy_feeds import sun_position

LONDON = (51.5, -0.1)


def test_midday_in_november_is_about_twenty_degrees_up_in_london() -> None:
    # 12 Nov at solar noon: 90 - 51.5 - 17.7 (declination) = about 20.8
    noon = datetime(2026, 11, 12, 11, 45, tzinfo=UTC)
    assert sun_position.elevation_deg(*LONDON, noon) == pytest.approx(20.8, abs=0.5)


def test_midsummer_noon_is_about_sixty_two_degrees_up_in_london() -> None:
    noon = datetime(2026, 6, 21, 12, 0, tzinfo=UTC)
    assert sun_position.elevation_deg(*LONDON, noon) == pytest.approx(62.0, abs=0.5)


@pytest.mark.parametrize(
    ("hour", "minute", "up"),
    [
        (2, 30, False),  # the overnight charge
        (6, 45, False),  # before sunrise (about 07:15 GMT on 12 Nov)
        (8, 0, True),
        (14, 2, True),  # when LIVE SIG's panels were turned off
        (16, 30, False),  # after sunset (about 16:15 GMT)
    ],
)
def test_up_or_down_through_a_november_day(hour: int, minute: int, up: bool) -> None:
    assert sun_position.is_up(*LONDON, datetime(2026, 11, 12, hour, minute, tzinfo=UTC)) is up


def test_a_moment_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError):
        sun_position.elevation_deg(*LONDON, datetime(2026, 11, 12, 12, 0))
