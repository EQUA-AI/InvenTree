"""Minimized first-result receipts, separate from chat, retained only by explicit agreement."""

import re
import time
import uuid
from dataclasses import asdict
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404

from tasks.diagnostic_clock import orm_datetime, orm_instant, purge_cutoff, utc_now
from tasks.diagnostic_models import DiagnosticTurnAudit
from tasks.diagnostic_policy import agreement_snapshot, audit_policy, effective_deadline

PENDING = 'not_rendered'
FEEDBACK = ('helpful', 'not_helpful', 'needs_review')


def begin(principal, root, turn_id):
    from ai.core.auth import current_ai_read_active
    from ai.core.integrations.foundry.diagnostic_provenance import (
        fingerprint,
        root_stamp,
    )
    from ai.core.integrations.foundry.evidence_client import permitted
    from ai.core.integrations.foundry.evidence_scope import _read
    from ai.core.integrations.foundry.evidence_view import RAIL, reference
    from aichat.models import ChatTurn, TurnState
    from aichat.services.threads import ThreadRepository

    policy = audit_policy(root.client_id)
    if (
        policy is None
        or not permitted()
        or not current_ai_read_active(principal)
        or _read(principal, root.selection) != root
    ):
        return
    thread = ThreadRepository(principal.user_pk, principal.scope).get(
        root.selection.thread_id
    )
    turn = ChatTurn.objects.filter(
        thread=thread, pk=turn_id, state=TurnState.COMPLETE
    ).first()
    if turn is None or turn.canonical_result.get('workflow_used') != RAIL:
        return
    ref = turn.canonical_result.get('_diagnostic_read_ref', {})
    if (
        ref.get('ref') != reference(root, thread.pk, turn.pk, ref['expires'])
        or time.time() >= ref['expires']
    ):
        return
    try:
        start = orm_instant(turn.created_at)
        elapsed = orm_instant(turn.completed_at) - start
        deadline = policy.deadline(start)
        created = orm_datetime(start)
        expires = orm_datetime(deadline)
    except (ValueError, OverflowError):
        return  # Do not admit a receipt with an unknown clock or lossy expiry.
    if utc_now() >= deadline:
        return
    # Preserve a canonical UUID correlation. Unrestricted caller strings are never copied.
    corr = (
        turn.correlation_id or turn.pk
    )  # The occurrence correlation can be shared by multiple turns.
    try:
        sanitized = str(uuid.UUID(corr))
        if corr != sanitized:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        sanitized = fingerprint('correlation', [root.client_id, corr])
    if audit_policy(root.client_id) != policy or not current_ai_read_active(principal):
        return
    selection = asdict(root.selection)
    selection.pop(
        'thread_id'
    )  # Authoritative FK already resolves this. Never recopy client text.
    if utc_now() >= deadline or time.time() >= ref['expires']:
        return
    defaults = {
        'anomaly_id': root.anomaly_id,
        'client_pk': root.client_id,
        'machine_pk': root.selection.machine_id,
        'selection': selection,
        'scope_stamp': root_stamp(root),
        'correlation_id': sanitized,
        'policy_version': policy.version,
        'model_version': 'none:deterministic-v1',
        'prompt_version': 'none:template-v1',
        'tool_versions': {
            'renderer': 'scoped-report-v2',
            'evidence': 'aimms-diagnostic-evidence-v1',
            'manuals': 'wf9-page-v1',
        },
        'citation_validation_result': PENDING,
        'latency_ms': min(2**31 - 1, max(0, int(elapsed.total_seconds() * 1000))),
        'created_at': created,
        'expires_at': expires,
    }
    with transaction.atomic():
        _, inserted = DiagnosticTurnAudit.objects.get_or_create(turn=turn, defaults=defaults)
        if inserted and (
            audit_policy(root.client_id) != policy
            or utc_now() >= deadline
            or time.time() >= ref['expires']
        ):
            transaction.set_rollback(True)  # The insert may have waited past admission.


_LOCATOR = re.compile(
    r'/(?:evidence_status|trigger_measurements/[0-9]{1,2}/(?:value|threshold_snapshot(?:/(?:normal|warn|critical)_(?:min|max))?)|trend_windows/[0-9]{1,2}/stats(?:/(?:minimum|maximum|mean))?|history_excerpts/work_orders/[0-9]{1,2}/(?:reference|lifecycle_status|source)|availability/(?:trigger_measurements|trend_windows|prior_anomalies|work_orders)/status|data_quality_flags/(?:(?:stale_bindings|missing_bindings|unavailable_fields)/[0-9]{1,3}|provisional_limits_flag|recorded_replay_flag|display_shifted_flag))\Z',
    re.ASCII,
)


def locators(package, citation):
    if not package or not citation.startswith(package + '#'):
        return []
    paths = []
    for piece in re.split(r'; | and ', citation):
        if not piece.startswith(package + '#'):
            break  # A native reference is not a package field.
        path = piece[len(package) + 1 :]
        if not _LOCATOR.fullmatch(path):
            return []
        paths.append(path)
    return paths[:8]


def receipt(boundary, message, claims, package):
    """Versioned redacted rendition of exactly the displayed claims, excluding variable prose.

    A statement or source may contain identifiers, tool output, user notes or quotes.
    Never copy it into the ledger. Keep its meaning class, allowed schema locators
    and keyed exact-text commitment, not a merely truncated or regex-scrubbed report.
    """
    from ai.core.integrations.foundry.diagnostic_provenance import fingerprint
    from ai.core.integrations.foundry.evidence_claims import (
        CHECK,
        GAP,
        HYP,
        OBS,
        SUP,
        VERIFIED,
    )

    kinds = {
        OBS: 'observed',
        HYP: 'hypothesis',
        SUP: 'support_or_counterevidence',
        GAP: 'limitation',
        CHECK: 'manual_check',
        VERIFIED: 'human_attestation',
    }
    rows = []
    for c in claims:
        kind = kinds[c.section]
        # Schema vocabulary only, never strings/keys from an untrusted manual or finding.
        paths = locators(package, c.citation)
        rows.append(
            {
                'kind': kind,
                'sources': paths[:8],
                'statement_ref': fingerprint('statement', [boundary, c.text]),
                'citation_ref': fingerprint('citation', [boundary, c.citation])
                if c.citation
                else None,
            }
        )
    return {
        'format': 'redacted-cited-response-v1',
        'response_id': fingerprint('response', [boundary, message]),
        'claims': rows,
    }


def _source_checks(principal, root, checks):
    """Positive intersection for every retained native source, including degraded views."""
    from ai.core.integrations.foundry.diagnostic_provenance import fingerprint
    from ai.core.integrations.foundry.evidence_local import (
        authorized_documents,
        document_stamp,
    )
    from repair.services import diagnostic_rehydrate_actor
    from tasks.diagnostic_policy import findings_enabled
    from tasks.scope import scoped_work_orders
    from tasks.services.verified_findings import _eligible

    if not checks:
        return True
    actor = diagnostic_rehydrate_actor(principal.user_pk)
    if actor is None:
        return False
    groups = {k: set() for k in ('document', 'work', 'finding')}
    for k, pk, stamp in checks:
        groups[k].add((pk, stamp))

    def bound(k, pk, value):
        return pk, fingerprint('native-source', [root.client_id, k, pk, value])

    def keys(k):
        return [pk for pk, _ in groups[k]]

    if groups['document']:
        docs = (
            authorized_documents(principal, root)
            .filter(pk__in=keys('document'))
            .values_list('pk', 'document_id', 'revision', 'source_sha256')
        )
        if {
            bound('document', pk, document_stamp(doc, rev, sha))
            for pk, doc, rev, sha in docs
        } != groups['document']:
            return False
    if groups['work'] or groups['finding']:
        if 'work_orders' not in root.sections():
            return False
        rows = (
            scoped_work_orders(actor)
            .filter(pk__in=keys('work'), machine_id=root.selection.machine_id)
            .values_list('pk', 'customer_id')
        )
        if {bound('work', pk, str(customer)) for pk, customer in rows} != groups[
            'work'
        ]:
            return False
        if groups['finding']:
            if not findings_enabled():
                return False
            findings = (
                _eligible(actor, root.selection.machine_id)
                .filter(pk__in=keys('finding'), client_pk=root.client_id)
                .values_list('pk', 'verified_at')
            )
            current = set()
            for pk, verified_at in findings:
                orm_instant(verified_at)  # An ambiguous legacy attestation is not evidence.
                current.add(bound('finding', pk, ''))
            if current != groups['finding']:
                return False
    return True


def _live(row):
    policy = audit_policy(row.client_pk)
    if policy is None or policy.version != row.policy_version:
        raise Http404
    try:
        limit = effective_deadline(row.created_at, row.expires_at, policy)
    except (ValueError, OverflowError):
        raise Http404 from None
    if utc_now() >= limit:
        raise Http404
    return limit


@transaction.atomic
def seal(principal, root, turn_id, view, authority, elapsed_ms, deadline):
    """Write once. A later GET must not replace the first result or extend its expiry."""
    from ai.core.auth import current_ai_read_active
    from ai.core.integrations.foundry.diagnostic_provenance import (
        fingerprint,
        root_stamp,
    )
    from ai.core.integrations.foundry.evidence_scope import _read

    if not audit_policy(root.client_id) or not current_ai_read_active(principal):
        return None
    row = (
        DiagnosticTurnAudit.objects.select_for_update()
        .filter(
            turn_id=turn_id,
            client_pk=root.client_id,
            anomaly_id=root.anomaly_id,
            scope_stamp=root_stamp(root),
        )
        .first()
    )
    if row is None:
        # A browser can open immediately after terminal persistence, before its audit hook.
        begin(principal, root, turn_id)
        row = (
            DiagnosticTurnAudit.objects.select_for_update()
            .filter(
                turn_id=turn_id,
                client_pk=root.client_id,
                anomaly_id=root.anomaly_id,
                scope_stamp=root_stamp(root),
            )
            .first()
        )
        if row is None:
            return None
    _live(row)

    def view_live():
        return (
            time.monotonic() < deadline
            and time.time_ns() < view.expires_at_ms * 1_000_000
        )

    if _read(principal, root.selection) != root or not view_live():
        return None
    checks = sorted(
        {
            (k, pk, fingerprint('native-source', [root.client_id, k, pk, value]))
            for c in view.claims
            if c.native_source
            for k, pk, value in (c.native_source,)
        }
    )
    rendered = receipt(
        (root.client_id, turn_id), view.message, view.claims, view.package
    )
    if (
        not _source_checks(principal, root, checks)
        or not current_ai_read_active(principal)
        or not view_live()
    ):
        return None
    _live(row)
    if row.citation_validation_result == PENDING:
        row.native_sources = checks
        row.cited_response = rendered
        row.evidence_package_id = view.package
        row.grant_stamp = fingerprint('grant', authority) if view.package else ''
        row.citation_validation_result = {
            'AVAILABLE': 'validated',
            'PARTIAL': 'validated_partial',
            'UNAVAILABLE': 'remote_unavailable',
        }[view.evidence_status]
        row.retrieval_degraded = view.evidence_status != 'AVAILABLE'
        row.latency_ms = min(2**31 - 1, row.latency_ms + max(0, elapsed_ms))
        row.save(
            update_fields=[
                'native_sources',
                'cited_response',
                'evidence_package_id',
                'grant_stamp',
                'citation_validation_result',
                'retrieval_degraded',
                'latency_ms',
            ]
        )
    _live(row)
    if not view_live():
        transaction.set_rollback(True)
        return None
    if row.cited_response.get('response_id') == rendered['response_id']:
        return rendered['response_id']
    return None


def _candidate(request, turn_id, *, feedback_only):
    from ai.core.auth import principal_for_user
    from ai.core.integrations.foundry.diagnostic_provenance import session_actor
    from aichat.services.threads import ThreadRepository
    from tasks.scope import scoped_machines

    actor = session_actor(request)
    # Historical receipts are owner-only, never shared by thread or global audit role alone.
    if not feedback_only and not actor.has_perm('tasks.view_closeout_audit'):
        raise Http404
    p = principal_for_user(actor, method='django_session')
    row = (
        DiagnosticTurnAudit.objects.filter(
            turn_id=turn_id,
            turn__thread__owner_id=actor.pk,
            client_pk=F('anomaly__machine__client_id'),
            machine_pk=F('anomaly__machine_id'),
            anomaly__machine_id__in=scoped_machines(actor)
            .filter(active=True, client__active=True)
            .values('pk'),
        )
        .select_related('turn')
        .first()
    )
    if row is None:
        raise Http404
    ThreadRepository(actor, p.scope).get(row.turn.thread_id)
    _live(row)
    return row


def access(request, turn_id, *, feedback=None, response_id=None):
    from ai.core.integrations.foundry.diagnostic_provenance import (
        native_root,
        renew_grant,
        root_stamp,
    )

    row = _candidate(request, turn_id, feedback_only=feedback is not None)
    _, p, root, _ = native_root(
        request, {**row.selection, 'thread_id': row.turn.thread_id}, turn_id
    )
    if root_stamp(root) != row.scope_stamp:
        raise Http404
    original_grant = row.grant_stamp
    deadline = renew_grant(p, root, original_grant) if original_grant else None
    with transaction.atomic():
        # Rebind both authorization and record after the asynchronous broker check.
        live = DiagnosticTurnAudit.objects.select_for_update().get(pk=row.pk)
        row = _candidate(request, turn_id, feedback_only=feedback is not None)
        _, _, root, _ = native_root(
            request, {**row.selection, 'thread_id': row.turn.thread_id}, turn_id
        )
        if (
            live.scope_stamp != root_stamp(root)
            or live.grant_stamp != original_grant
            or live.grant_stamp
            and (deadline is None or time.time() >= deadline)
        ):
            raise Http404
        if not _source_checks(p, root, live.native_sources):
            raise Http404

        def release_deadline():
            limit = _live(live)
            if deadline is not None and time.time() >= deadline:
                raise Http404
            return limit

        if feedback is not None:
            if (
                feedback not in FEEDBACK
                or not response_id
                or live.cited_response.get('response_id') != response_id
            ):
                raise Http404
            if live.technician_feedback and live.technician_feedback != feedback:
                raise Http404
            if not live.technician_feedback:
                release_deadline()
                live.technician_feedback = feedback
                live.technician_feedback_at = orm_datetime(utc_now())
                live.save(
                    update_fields=['technician_feedback', 'technician_feedback_at']
                )
            release_deadline()  # A late write rolls back inside this transaction.
            return None  # Feedback permission is not permission to read the ledger.
        result = {
            k: getattr(live, k)
            for k in (
                'schema_version',
                'policy_version',
                'correlation_id',
                'anomaly_id',
                'evidence_package_id',
                'prompt_version',
                'model_version',
                'tool_versions',
                'cited_response',
                'citation_validation_result',
                'technician_feedback',
                'technician_feedback_at',
                'latency_ms',
                'retrieval_degraded',
            )
        }
        feedback_at = result['technician_feedback_at']
        if feedback_at is not None:
            result['technician_feedback_at'] = orm_instant(feedback_at).isoformat()
        return {**result, 'expires_at': release_deadline().isoformat()}


def purge(batch=500):
    """Delete only this ledger; expiry and withdrawals work with new writes disabled."""
    if getattr(settings, 'AIMMS_DIAGNOSTIC_AUDIT_PURGE_ENABLED', False) is not True:
        return 0
    policies, complete = agreement_snapshot()
    now = utc_now()
    # Hard deadlines stand even if a worker has lost or malformed configuration.
    # Only a validated policy can shorten another deadline or withdraw an agreement.
    due = Q(expires_at__lte=purge_cutoff(now))
    for pk, p in policies.items():
        due |= Q(client_pk=pk) & (
            ~Q(policy_version=p.version)
            | Q(created_at__lte=purge_cutoff(now - timedelta(seconds=p.seconds)))
        )
    if complete:
        due |= ~Q(client_pk__in=tuple(policies))
    expired = DiagnosticTurnAudit.objects.filter(due)
    ids = list(
        expired.order_by('expires_at', 'pk').values_list('pk', flat=True)[:batch]
    )
    return expired.filter(pk__in=ids).delete()[0] if ids else 0
