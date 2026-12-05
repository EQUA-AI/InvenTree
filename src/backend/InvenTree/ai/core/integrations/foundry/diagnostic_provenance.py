"""Historical package provenance is not authorization. Nothing here reads a package."""

import asyncio
import json
import time
from dataclasses import asdict
from importlib import import_module
from types import SimpleNamespace

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.sessions.backends.base import SessionBase
from django.contrib.sessions.backends.signed_cookies import SessionStore as CookieStore
from django.core import signing
from django.utils.crypto import salted_hmac
from rest_framework.authentication import SessionAuthentication

from . import evidence_client as client
from . import evidence_scope as scope
from . import evidence_transport as transport
from .evidence_wire import digest, require

LINK_SALT = "diagnostic.human-closeout.package-proof.v1"


def _stable(x):
    if isinstance(x, dict):
        return {k: _stable(v) for k, v in x.items()}
    if isinstance(x, (tuple, list)):
        return [_stable(v) for v in x]
    if isinstance(x, (set, frozenset)):
        return sorted((_stable(v) for v in x), key=lambda v: json.dumps(v, sort_keys=True))
    return x


def fingerprint(kind, value):
    wire = json.dumps(_stable(value), sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return salted_hmac("diagnostic.provenance.v1." + kind, wire, algorithm="sha256").hexdigest()


def root_stamp(root):
    return fingerprint("root", asdict(root))


def issue_link(actor, root, turn, ref, remote):
    from tasks.diagnostic_policy import findings_enabled

    if (
        not findings_enabled()
        or not root.link_verified
        or not root.linked_order
        or "work_orders" not in root.sections()
    ):
        return None
    if (
        actor.authentication_method != "django_session"
        or not remote.projection
        or remote.root != root
        or time.time() >= remote.grant_expires
        or time.time_ns() >= remote.projection.expires_ns
    ):
        return None
    from repair.services import diagnostic_rehydrate_actor
    from tasks.services.verified_findings import can_verify, work_for
    from django.http import Http404

    human = diagnostic_rehydrate_actor(actor.user_pk)
    if human is None:
        return None
    try:
        work = work_for(human, root.linked_order)
    except Http404:
        return None
    closeout = getattr(work, "structured_closeout", None)
    if (
        closeout is None
        or work.machine_id != root.selection.machine_id
        or not can_verify(human, work, closeout)
    ):
        return None
    # Bind the reviewed closure, version and customer independently of the anomaly FK.
    expires = min(
        ref["expires"], remote.grant_expires, remote.projection.expires_ns // 1_000_000_000
    )
    if time.time() >= expires:
        return None
    # Only provenance and locators; never the bearer, broker path, query or returned claims.
    token = signing.dumps(
        {
            "v": 1,
            "subject": root.subject,
            "selection": asdict(root.selection),
            "turn": turn,
            "ref": ref["ref"],
            "work": root.linked_order,
            "anomaly": root.anomaly_id,
            "package": digest(remote.projection.package),
            "root": root_stamp(root),
            "grant": fingerprint("grant", remote.authority),
            "expires": expires,
            "closeout": closeout.pk,
            "version": work.lifecycle_version,
            "work_scope": fingerprint("work-scope", [work.pk, work.customer_id, work.machine_id]),
        },
        salt=LINK_SALT,
    )
    return {
        "reference": token,
        "work_id": root.linked_order,
        "anomaly_id": root.anomaly_id,
        "package_id": remote.projection.package,
        "expires_at_ms": expires * 1000,
    }


def open_link(text):
    require(type(text) is str and 0 < len(text) <= 4096)
    proof = signing.loads(text, salt=LINK_SALT, max_age=300)
    require(type(proof) is dict and proof["v"] == 1 and time.time() < proof["expires"])
    for key in ("package", "grant", "ref", "root"):
        digest(proof[key])
    return proof


def session_actor(request):
    """Reread the authenticated key with the configured store, never a fallback."""
    require(type(request.successful_authenticator) is SessionAuthentication)
    session = request._request.session
    user = request.user
    require(
        user.is_authenticated
        and user.is_active
        and isinstance(session, SessionBase)
        and not isinstance(session, CookieStore)
        and settings.SESSION_ENGINE != "django.contrib.sessions.backends.signed_cookies"
    )
    key = session.session_key
    require(bool(key))
    backend = import_module(settings.SESSION_ENGINE).SessionStore
    require(type(session) is backend)
    store = backend(session_key=key)
    actor = get_user(SimpleNamespace(session=store))
    require(
        store.session_key == key
        and actor.is_authenticated
        and actor.is_active
        and actor.pk == user.pk
    )
    return actor


def native_root(request, selection, turn_id):
    from ai.core.auth import principal_for_user
    from aichat.models import ChatTurn, TurnState
    from aichat.services.threads import ThreadRepository
    from .evidence_view import RAIL

    actor = session_actor(request)
    p = principal_for_user(actor, method="django_session")
    require(client.permitted())
    root = scope._domain_root(p, scope.Selection(**selection))
    thread = ThreadRepository(actor, p.scope).get(root.selection.thread_id)
    turn = ChatTurn.objects.get(thread=thread, pk=turn_id, state=TurnState.COMPLETE)
    result = turn.canonical_result
    require(result.get("workflow_used") == RAIL)
    return actor, p, root, result["_diagnostic_read_ref"]


def renew_grant(p, root, expected):
    """Require today's broker scope, cut, credential epoch and native history. No data fetch."""
    from assets.health_models import MachineAnomaly
    from repair.services import diagnostic_rehydrate_actor
    from tasks.scope import scoped_work_orders

    async def get():
        until = asyncio.get_running_loop().time() + 2
        async with asyncio.timeout_at(until):
            return await transport.delegation(p, root, until)

    grant = async_to_sync(get)()
    require(fingerprint("grant", client._key(grant)) == expected)
    actor = diagnostic_rehydrate_actor(p.user_pk)
    require(actor is not None and (not grant.orders or "work_orders" in root.sections()))
    require(
        set(
            scoped_work_orders(actor)
            .filter(pk__in=grant.orders, machine_id=root.selection.machine_id)
            .values_list("pk", flat=True)
        )
        == grant.orders
    )
    require(
        set(
            MachineAnomaly.objects.filter(
                pk__in=grant.priors, machine_id=root.selection.machine_id
            ).values_list("pk", flat=True)
        )
        == grant.priors
    )
    require(time.time() < grant.expires)
    return grant.expires


def finalize_provenance(principal, root, turn, ref, remote, view, elapsed_ms, deadline):
    from ai.core.auth import current_ai_read_active
    from tasks.diagnostic_policy import audit_policy, findings_enabled
    from repair.services import diagnostic_rehydrate_actor
    from tasks.services.diagnostic_audit import seal

    require(current_ai_read_active(principal) and scope._read(principal, root.selection) == root)
    link = feedback = None
    if (
        remote is not None
        and findings_enabled()
        and root.linked_order
        and "work_orders" in root.sections()
    ):
        link = issue_link(principal, root, turn, ref, remote)
    if audit_policy(root.client_id):
        try:
            response_id = seal(
                principal,
                root,
                turn,
                view,
                remote.authority if remote else (),
                elapsed_ms,
                deadline,
            )
            actor = diagnostic_rehydrate_actor(principal.user_pk)
            if response_id and actor and principal.authentication_method == "django_session":
                feedback = response_id
        except Exception:
            import logging

            logging.getLogger(__name__).warning("Diagnostic audit receipt unavailable")
    return link, feedback
