"""Private live-display wire and enrollment. This module has no IO or anomaly semantics."""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

PATH = '/api/machine-health/live/latest/'
SCHEMA = 'display-latest/v1'
MAX_BODY = 262144
MAX_TARGETS = 256
MAX_AGE_MS = 86_400_000
HEX = re.compile('[a-f0-9]{64}')
KID = re.compile('[A-Z][A-Z0-9_]{0,31}')
GROUP = re.compile('[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
SEQ = re.compile('0|[1-9][0-9]{0,18}')
ISO = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z')


class Invalid(ValueError):
    """Invalid data, without echoing it."""


class Denied(Exception):
    """Missing native authority or enrollment."""


class Conflict(Exception):
    """One ordering tuple was submitted with contradictory content."""


class Unavailable(Exception):
    """Unverified target, policy or store; not an empty result."""


def require(ok):
    if not ok:
        raise Invalid('invalid display document')


def pairs(items):
    result = dict(items)
    require(len(result) == len(items))
    return result


def document(raw: str | bytes) -> Any:
    try:
        return json.loads(
            raw, object_pairs_hook=pairs, parse_constant=lambda _: require(False)
        )
    except (ValueError, RecursionError, UnicodeError):
        raise Invalid('invalid display document') from None


def pack(obj):
    return json.dumps(
        obj, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(',', ':')
    )


def digest(obj):
    return hashlib.sha256(pack(obj).encode('ascii')).hexdigest()


def matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def pk(value):
    return type(value) is int and 0 < value < 2**63


def fields(obj, names):
    require(type(obj) is dict and obj.keys() == set(names.split()))


def milliseconds(value):
    require(matches(ISO, value))
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        raise Invalid('invalid plant instant') from None
    return (date - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1)


@dataclass(frozen=True)
class Grant:
    kid: str
    client: int
    source: int
    machine: int
    binding: int
    cut: str
    native: str
    starts_ms: int
    ends_ms: int
    groups: tuple  # Explicit canonical audience ID -> existing native group PK bridge.
    categorical: bool

    @property
    def key(self):
        return f'{self.client}:{self.machine}:{self.binding}'

    @property
    def stamp(self):
        return digest(
            [
                self.key,
                self.source,
                self.kid,
                self.cut,
                self.native,
                self.groups,
                self.categorical,
                self.starts_ms,
                self.ends_ms,
            ]
        )


def parse_policy(raw):
    """Server-supplied non-secret enrollment, never derived from an HTTP request."""
    if not raw:
        return ()
    try:
        require(type(raw) is str and len(raw) <= 1048576)
        items = document(raw)
        if not isinstance(items, list) or len(items) > 1024:
            raise Invalid
        result = []
        used = set()
        for row in items:
            if not isinstance(row, dict):
                raise Invalid
            fields(
                row,
                'kid client source machine binding cut native groups categorical starts_ms ends_ms',
            )
            start, end = row['starts_ms'], row['ends_ms']
            require(pk(start) and pk(end) and 0 < end - start <= MAX_AGE_MS)
            require(
                matches(KID, row['kid'])
                and all(pk(row[k]) for k in ('client', 'source', 'machine', 'binding'))
            )
            require(
                matches(HEX, row['cut'])
                and matches(HEX, row['native'])
                and type(row['categorical']) is bool
            )
            groups = row['groups']
            require(
                type(groups) is dict
                and 1 <= len(groups) <= 64
                and all(matches(GROUP, k) and pk(v) for k, v in groups.items())
            )
            require(row['binding'] not in used)
            used.add(row['binding'])
            result.append(Grant(**{**row, 'groups': tuple(sorted(groups.items()))}))
        return tuple(result)
    except Invalid:
        raise Unavailable('invalid display enrollment') from None


@dataclass(frozen=True)
class Target:
    grant: Grant
    label: str
    unit: str
    freshness_ms: int


@dataclass(frozen=True, repr=False)
class Change:
    key: str
    stamp: str
    order: str
    observed_ms: int
    expires_ms: int
    sample: dict


def changes(body, *, kid, targets):
    fields(body, 'v reading client source observed ingested seq quality targets')
    require(
        body['v'] == SCHEMA
        and matches(HEX, body['reading'])
        and pk(body['client'])
        and pk(body['source'])
    )
    observed, ingested = milliseconds(body['observed']), milliseconds(body['ingested'])
    require(0 <= observed <= ingested and body['observed'] <= body['ingested'])
    seq, quality = body['seq'], body['quality']
    require(
        matches(SEQ, seq)
        and int(seq) < 2**63
        and quality in ('GOOD', 'BAD', 'UNKNOWN', 'UNCERTAIN')
    )
    rows = body['targets']
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TARGETS:
        raise Invalid
    updates = []
    for row in rows:
        if not isinstance(row, dict):
            raise Invalid
        fields(row, 'machine binding cut groups value')
        require(pk(row['binding']) and pk(row['machine']) and matches(HEX, row['cut']))
        target = targets.get(row['binding'])
        if not target:
            raise Denied
        grant = target.grant
        if (kid, body['client'], body['source'], row['machine'], row['cut']) != (
            grant.kid,
            grant.client,
            grant.source,
            grant.machine,
            grant.cut,
        ):
            raise Denied
        if not grant.starts_ms <= observed <= ingested < grant.ends_ms:
            raise Denied
        groups = row['groups']
        require(
            type(groups) is list
            and 1 <= len(groups) <= 64
            and all(matches(GROUP, g) for g in groups)
            and len(set(groups)) == len(groups)
        )
        if not all(g in groups for g, _ in grant.groups):
            raise Denied
        value = row['value']
        require(
            (value is None and quality != 'GOOD')
            or (
                grant.categorical
                and type(value) is str
                and 0 < len(value) <= 256
                and value.isprintable()
            )
            or (
                not grant.categorical
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and abs(value) <= 1.7976931348623157e308
                and math.isfinite(value)
            )
        )
        expires = min(observed + min(target.freshness_ms, MAX_AGE_MS), grant.ends_ms)
        updates.append(
            Change(
                grant.key,
                grant.stamp,
                body['observed'] + seq.zfill(19),
                observed,
                expires,
                dict(
                    observed_at=body['observed'],
                    seq=seq,
                    quality=quality,
                    value=value,
                    expires_ms=expires,
                    reading=body['reading'],
                ),
            )
        )
    require(len({u.key for u in updates}) == len(updates))
    return updates
