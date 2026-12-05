"""Two read-side boundaries: a site-owned local delegation broker and a fixed HTTPS read.

No browser cookie, inbound Authorization, producer credential or application-wide
Foundry token is forwarded. The local broker MUST resolve fresh subject/group and
cut authority independently of the evidence response. No adapter means no read.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from .evidence_wire import (
    DAY,
    MAX_BYTES,
    bounded_json,
    identifier,
    instant,
    integer,
    interval,
    require,
    token,
)


@dataclass(frozen=True, slots=True, repr=False)
class Grant:
    subject: str
    endpoint: str
    revision: str
    cut: str
    credential_epoch: str
    history: tuple[int, int] | None
    pre_breach: tuple[int, int] | None
    bindings: frozenset
    signals: frozenset
    series: frozenset
    orders: frozenset
    priors: frozenset
    expires: int = field(compare=False)
    bearer: str = field(compare=False, repr=False)


async def _body(response, cap):
    require(
        response.status_code == 200
        and response.headers.get("content-type", "").partition(";")[0].strip().lower()
        == "application/json"
    )
    require(response.headers.get("content-encoding", "identity").lower() == "identity")
    length = response.headers.get("content-length")
    require(length is None or (length.isascii() and length.isdigit() and 0 < int(length) <= cap))
    data = bytearray()
    async for part in response.aiter_raw(chunk_size=16384):
        require(len(part) <= cap - len(data))
        data.extend(part)
    require(data and (length is None or len(data) == int(length)))
    return bytes(data)


def endpoint(settings):
    text = settings.foundry_diagnostic_evidence_url
    parsed = urlsplit(text)
    require(
        type(text) is str
        and len(text) <= 1024
        and text.isascii()
        and not any(c.isspace() or ord(c) < 33 or c == "\\" for c in text)
    )
    require(
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.username is None
        and parsed.password is None
        and parsed.port in (None, 443)
    )
    require(
        not parsed.query
        and not parsed.fragment
        and parsed.path.startswith("/")
        and parsed.path != "/"
    )
    return text


def _grant(doc, principal, root, url):
    require(
        doc["scope"] == "diagnostic_evidence.read"
        and doc["subject"] == principal.subject == root.subject
        and doc["policy_version"] == principal.policy_version == root.policy_version
        and doc["audience"] == url
    )
    expected = root.coordinates()
    selection = doc["selection"]
    require(type(selection) is dict and selection.keys() == expected.keys())
    require(
        all(
            type(selection[k]) is type(v)
            and (
                instant(selection[k]) == instant(v) if k == "event_time_utc" else selection[k] == v
            )
            for k, v in expected.items()
        )
    )
    expires = integer(doc["expires_at"])
    require(time.time() < expires and expires <= time.time() + 300)
    bearer = doc["access_token"]
    require(
        type(bearer) is str
        and len(bearer) <= 8192
        and re.fullmatch(r"[A-Za-z0-9._~+/=\-]+", bearer)
    )
    native = {b.pk: b for b in root.bindings}
    items = doc["bindings"]
    if (
        not isinstance(items, list)
        or len(items) > 256
        or any(not isinstance(i, dict) for i in items)
    ):
        raise ValueError("Diagnostic evidence unavailable")
    active = frozenset((integer(i["binding_pk"], 1), token(i["binding_key"])) for i in items)
    require(
        len(active) == len(items)
        and all(pk in native and native[pk].key == key for pk, key in active)
    )

    def signal(row):
        pk = integer(row["binding_pk"], 1)
        b = native.get(pk)
        if b is None:
            raise ValueError("Diagnostic evidence unavailable")
        require(
            (pk, b.key) in active
            and b.key == token(row["binding_key"])
            and b.source_id == integer(row["source_id"], 1)
        )
        return pk, b.key, identifier(row["signal_id"]), b.source_id

    signals = doc["signals"]
    series = doc["series"]
    require(
        type(signals) is list
        and len(signals) <= 256
        and type(series) is list
        and len(series) <= 256
    )
    sig = frozenset(signal(r) for r in signals)
    require(len(sig) == len(signals))
    ser = frozenset((*signal(r), token(r["series_id"]), token(r["sync_rid"])) for r in series)
    require(len(ser) == len(series) and all(row[:4] in sig for row in ser))

    def allowed_ids(name):
        values = doc[name]
        require(type(values) is list and len(values) <= 16)
        ids = frozenset(integer(v, 1) for v in values)
        require(len(ids) == len(values))
        return ids

    orders = allowed_ids("work_order_ids")
    priors = allowed_ids("prior_anomaly_ids")
    require(doc["sections"] == root.sections() and ("work_orders" in root.sections() or not orders))
    hist = interval(doc["history_window"], 90 * DAY)
    pre = interval(doc["pre_breach"], DAY)
    require(hist is not None or not (orders or priors))
    require(
        root.anomaly_id not in priors
        and (pre is None or instant(root.event) - DAY <= pre[0] < pre[1] <= instant(root.event))
    )
    return Grant(
        principal.subject,
        url,
        token(doc["authority_revision"]),
        token(doc["source_cut"]),
        token(doc["credential_epoch"]),
        hist,
        pre,
        active,
        sig,
        ser,
        orders,
        priors,
        expires,
        bearer,
    )


async def delegation(principal, root, until):
    from ai.core.config import get_settings
    from .evidence_scope import enabled

    settings = get_settings()
    url = endpoint(settings)
    path = settings.foundry_diagnostic_broker_socket
    require(
        enabled()
        and root.event is not None
        and root.machine_key
        and os.path.isabs(path)
        and ".." not in path.split("/")
        and len(path) <= 107
    )
    # A deployment-owned Unix socket (filesystem/peer ACL); no user-controlled
    # host, DNS fallback, ambient proxy/netrc, redirects or shared token cache.
    async with asyncio.timeout_at(until):
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=path, retries=0),
            trust_env=False,
            follow_redirects=False,
            timeout=None,
        ) as http:
            async with http.stream(
                "POST",
                "http://localhost/v1/diagnostic-delegations",
                headers={"Accept-Encoding": "identity"},
                json={
                    "subject": principal.subject,
                    "policy_version": principal.policy_version,
                    "audience": url,
                    "scope": "diagnostic_evidence.read",
                    "selection": root.coordinates(),
                    "sections": root.sections(),
                },
            ) as response:
                body = await _body(response, 131072)
        grant = _grant(bounded_json(body, 131072), principal, root, url)
        require(asyncio.get_running_loop().time() < until and enabled())
        return grant


async def fetch(root, grant, until):
    from .evidence_scope import enabled

    async with asyncio.timeout_at(until):
        require(enabled() and time.time() < grant.expires and grant.subject == root.subject)
        # Fixed function-query gateway, not an Action or mutation endpoint. The
        # gateway derives current subject/RLS from the delegation, never the JSON.
        async with httpx.AsyncClient(
            trust_env=False, verify=True, follow_redirects=False, timeout=None
        ) as http:
            async with http.stream(
                "POST",
                grant.endpoint,
                headers={
                    "Authorization": "Bearer " + grant.bearer,
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    "Cache-Control": "no-store",
                },
                json={
                    "version": "aimms-diagnostic-evidence-v1",
                    "expected": root.coordinates(),
                    "source_cut": grant.cut,
                    "authority_revision": grant.revision,
                    "credential_epoch": grant.credential_epoch,
                    "sections": root.sections(),
                    "include_related_equipment": False,
                    "include_location": False,
                },
            ) as response:
                require(
                    response.headers.get("X-Diagnostic-Authority-Revision") == grant.revision
                    and response.headers.get("X-Diagnostic-Context-Revision") == grant.cut
                    and response.headers.get("X-Diagnostic-Credential-Epoch")
                    == grant.credential_epoch
                )
                data = await _body(response, MAX_BYTES)
        require(asyncio.get_running_loop().time() < until and time.time() < grant.expires)
        return data
