"""Bridge trusted Django model times and absolute diagnostic deadlines, not wire input."""

from datetime import datetime, timezone

from django.conf import settings
from django.utils.timezone import get_default_timezone


def utc_now():
    return datetime.now(timezone.utc)


def _absolute(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('Expected an absolute diagnostic time')
    instant = value.astimezone(timezone.utc)
    if instant.astimezone(value.tzinfo).replace(tzinfo=None) != value.replace(tzinfo=None):
        raise ValueError('Nonexistent diagnostic time')
    return instant


def orm_instant(value):
    """Naive model columns in USE_TZ=False hold default-zone walls, not UTC."""
    if not isinstance(value, datetime):
        raise ValueError('Missing diagnostic time')
    if value.tzinfo is None:
        if settings.USE_TZ:
            raise ValueError('Expected an absolute model time')
        zone = get_default_timezone()  # Never the active user's display zone.
        value = value.replace(tzinfo=zone, fold=0)
        if value.utcoffset() != value.replace(fold=1).utcoffset():
            # A DateTimeField without a zone stores neither a fold nor a gap policy.
            raise ValueError('Non-unique or nonexistent diagnostic time')
    return _absolute(value)


def orm_datetime(instant):
    """Encode an absolute instant only if the configured ORM clock can recover it."""
    instant = _absolute(instant)
    if settings.USE_TZ:
        return instant
    wall = instant.astimezone(get_default_timezone()).replace(tzinfo=None, fold=0)
    if orm_instant(wall) != instant:
        raise ValueError('Unrepresentable diagnostic deadline')
    return wall


def purge_cutoff(instant):
    """Inclusive ORM bound for an absolute cutoff; never delete a later fold early."""
    instant = _absolute(instant)
    if settings.USE_TZ:
        return instant
    zone = get_default_timezone()
    local = instant.astimezone(zone)
    wall = local.replace(tzinfo=None, fold=0)
    overlap = local.utcoffset() - local.replace(fold=1).utcoffset()
    if local.fold or not overlap:
        return wall
    # First pass through a rollback. All walls in the repeated interval could
    # be from the second pass. Earlier, unique walls are already due. Find the
    # last such wall without assuming an hour-long or hour-aligned transition.
    before, repeated = wall - overlap, wall
    while repeated - before > datetime.resolution:
        mid = before + (repeated - before) // 2
        probe = mid.replace(tzinfo=zone)
        if probe.utcoffset() == probe.replace(fold=1).utcoffset():
            before = mid
        else:
            repeated = mid
    return before
