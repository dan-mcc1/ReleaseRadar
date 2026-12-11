"""
When an episode airs, as a UTC instant. Episodes store TVmaze's exact
instant (episode.air_at) when it has one; otherwise shows store the network's
local clock time ("21:00") and its IANA zone, both from TVmaze. Every place
that turns those into an instant (iCal, episode alerts, the digest, the
calendar) goes through here so they agree.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# TVmaze leaves the zone blank for some web channels; most of what we track is
# US, so assume Eastern rather than UTC (which would put a 9 PM show at 5 PM).
DEFAULT_AIR_TIMEZONE = "America/New_York"


def parse_air_time(value: str | None) -> time | None:
    """ "HH:MM" or "HH:MM:SS" as a time; None when blank or malformed."""
    if not value:
        return None
    parts = value.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        return time(hour=hour, minute=minute)
    except (ValueError, IndexError):
        return None


def air_zone(air_timezone: str | None) -> ZoneInfo:
    """The show's zone, or DEFAULT_AIR_TIMEZONE when it's blank or unknown."""
    try:
        return ZoneInfo(air_timezone or DEFAULT_AIR_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_AIR_TIMEZONE)


def air_datetime_utc(
    air_time: str | None, air_timezone: str | None, air_date: date
) -> datetime | None:
    """The UTC instant an episode on air_date airs, or None with no air time."""
    t = parse_air_time(air_time)
    if t is None:
        return None
    local = datetime.combine(air_date, t, tzinfo=air_zone(air_timezone))
    return local.astimezone(timezone.utc)


# How far an exact air time may sit from the episode's TMDb air date and
# still be believed. A local date and a UTC instant can be a day apart; more
# means TMDb has moved the episode since TVmaze was read, or the two number
# it differently.
MAX_AIR_AT_DRIFT = timedelta(days=1)


def exact_air_at(air_at: datetime | None, air_date: date | None) -> datetime | None:
    """The episode's exact UTC instant, or None when it has none or it no
    longer fits its air date."""
    if air_at is None or air_date is None:
        return None
    if air_at.tzinfo is None:
        air_at = air_at.replace(tzinfo=timezone.utc)
    if abs(air_at.date() - air_date) > MAX_AIR_AT_DRIFT:
        return None
    return air_at.astimezone(timezone.utc)


def exact_air_at_iso(air_at: datetime | None, air_date: date | None) -> str | None:
    """exact_air_at for an API response: "2026-12-11T02:00:00Z", or None."""
    exact = exact_air_at(air_at, air_date)
    return exact.isoformat().replace("+00:00", "Z") if exact else None


def episode_air_utc(
    air_at: datetime | None, air_time: str | None, air_timezone: str | None,
    air_date: date | None,
) -> datetime | None:
    """When an episode airs: its exact instant, else its date at the show's
    air time, else None."""
    exact = exact_air_at(air_at, air_date)
    if exact is not None:
        return exact
    return air_datetime_utc(air_time, air_timezone, air_date) if air_date else None


def episode_local_time(
    air_at: datetime | None, air_time: str | None, air_timezone: str | None,
    air_date: date | None,
) -> tuple[str | None, str | None]:
    """("HH:MM", zone) on the show's clock, for text like "9 PM ET": from the
    exact instant when there is one, else the show's air time."""
    exact = exact_air_at(air_at, air_date)
    if exact is None:
        return air_time, air_timezone
    zone = air_zone(air_timezone)
    return exact.astimezone(zone).strftime("%H:%M"), zone.key
