"""Strict scalar/wire boundary for the v1 producer's bounded Python JSON profile."""

import hashlib
import hmac
import json
import math
import re
import unicodedata
from datetime import date
from typing import NoReturn

MAX_BYTES = 2_000_000
DAY = 86_400_000_000_000
VERSION = "aimms-diagnostic-evidence-v1"
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:~%+\-]{0,191}\Z", re.ASCII)
_CLOCK = re.compile(
    r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?(?:Z|\+00:00)\Z", re.ASCII
)


def _invalid() -> NoReturn:
    raise ValueError("Diagnostic evidence unavailable")


def require(ok):
    if not ok:
        raise ValueError("Diagnostic evidence unavailable")


def integer(n, low=0, high=2**63 - 1):
    require(type(n) is int and low <= n <= high)
    return n


def number(n):
    if type(n) is int:
        return integer(n, -(2**63))
    require(type(n) is float and math.isfinite(n))
    return n


def token(s):
    require(type(s) is str and _TOKEN.fullmatch(s) and "://" not in s)
    return s


def identifier(x):
    return integer(x, 1) if type(x) is int else token(x)


def digest(s):
    require(type(s) is str and re.fullmatch(r"[0-9a-f]{64}", s))
    return s


def unit(s):
    require(type(s) is str and 1 <= len(s) <= 32 and s == s.strip() and s.isprintable())
    require(all(unicodedata.category(c)[0] in "LNS" or c in " %./*()^-_·′″" for c in s))
    return s


def instant(s):
    match = _CLOCK.fullmatch(s) if type(s) is str and len(s) <= 35 else None
    if match is None:
        _invalid()
    y, m, d, h, minute, sec = map(int, match.groups()[:6])
    require(h < 24 and minute < 60 and sec < 60)
    return (
        (date(y, m, d).toordinal() - date(1970, 1, 1).toordinal()) * DAY
        + (3600 * h + 60 * minute + sec) * 10**9
        + int((match[7] or "").ljust(9, "0"))
    )


def interval(value, maximum):
    if value is None:
        return None
    require(type(value) is dict and value.keys() == {"start_utc", "end_utc"})
    start, end = instant(value["start_utc"]), instant(value["end_utc"])
    require(0 < end - start <= maximum)
    return (start, end)


def _object(pairs):
    require(len(pairs) <= 512)
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def bounded_json(body, maximum):
    require(type(body) is bytes and 0 < len(body) <= maximum)
    try:
        obj = json.loads(
            body.decode("utf-8"), object_pairs_hook=_object, parse_constant=lambda _: _invalid()
        )
    except (UnicodeError, RecursionError, OverflowError, ValueError):
        raise ValueError("Diagnostic evidence unavailable") from None
    stack = [(obj, 0)]
    count = 0
    while stack:
        val, depth = stack.pop()
        count += 1
        require(count <= 65536 and depth <= 24)
        if type(val) in (list, dict):
            require(len(val) <= 512)
            if type(val) is dict:
                stack.extend((k, depth + 1) for k in val)
                val = val.values()
            stack.extend((v, depth + 1) for v in val)
        elif type(val) is str:
            require(len(val) <= 8192 and not any(0xD800 <= ord(c) <= 0xDFFF for c in val))
        elif val is not None and type(val) is not bool:
            number(val)
    require(type(obj) is dict)
    return obj


def decode(body):
    obj = bounded_json(body, MAX_BYTES)
    require(obj.get("version") == VERSION)
    expected = digest(obj.pop("evidence_package_id", None))
    canon = json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    require(
        len(canon) <= MAX_BYTES and hmac.compare_digest(hashlib.sha256(canon).hexdigest(), expected)
    )
    obj["evidence_package_id"] = expected
    return obj
