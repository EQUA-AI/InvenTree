"""Policy belongs to the deployment. No assumed customer, retention duration or consent."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.http import JsonResponse

from tasks.diagnostic_clock import orm_datetime, orm_instant, utc_now


def findings_enabled():
    return all(
        getattr(settings, name, False) is True
        for name in (
            'AIMMS_WORK_ORDERS_ENABLED',
            'AIMMS_CLOSEOUT_WIZARD_ENABLED',
            'AIMMS_VERIFIED_FINDINGS_ENABLED',
        )
    )


def audit_enabled():
    return all(
        getattr(settings, name, False) is True
        for name in (
            'AIMMS_DIAGNOSTIC_AUDIT_ENABLED',
            'AIMMS_DIAGNOSTIC_AUDIT_PURGE_ENABLED',
        )
    )


@dataclass(frozen=True)
class Agreement:
    version: str
    seconds: int
    valid_until: datetime

    def deadline(self, start):
        return min(self.valid_until, orm_instant(start) + timedelta(seconds=self.seconds))


def _unique(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError('Duplicate policy key')
    return d


def agreement_snapshot():
    """Only an explicitly valid, complete ledger may withdraw unnamed clients early.

    A typo or absent config denies admission for unverified agreements; it is not
    permission to destroy other clients' unexpired data. A literal empty JSON
    object is a deliberate withdrawal of all agreements.
    """
    raw = getattr(settings, 'AIMMS_DIAGNOSTIC_AUDIT_POLICIES', '')
    if not isinstance(raw, str) or len(raw) > 65536:
        return {}, False
    try:
        doc = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(doc, dict) or len(doc) > 256:
            return {}, False
        active = {}
        complete = True
        now = utc_now()
        for k, v in doc.items():
            if (
                not re.fullmatch(r'[1-9][0-9]{0,17}', k)
                or type(v) is not dict
                or set(v) != {'version', 'seconds', 'valid_until'}
                or type(v['version']) is not str
                or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,64}', v['version'])
                or type(v['seconds']) is not int
                or not 1 <= v['seconds'] <= 31536000
                or type(v['valid_until']) is not str
                or not re.fullmatch(
                    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z',
                    v['valid_until'],
                )
            ):
                complete = False
                continue
            try:
                end = datetime.fromisoformat(v['valid_until'].replace('Z', '+00:00'))
            except ValueError:
                complete = False
                continue
            if end > now:
                active[int(k)] = Agreement(v['version'], v['seconds'], end)
        return active, complete
    except (ValueError, RecursionError):
        return {}, False


def audit_policy(client_id):
    return agreement_snapshot()[0].get(client_id) if audit_enabled() else None


def effective_deadline(start, stored_expiry, policy):
    return min(orm_instant(stored_expiry), policy.deadline(start))


def authorized_until(start, stored_expiry, policy):
    """Return the effective deadline in the native ORM representation."""
    return orm_datetime(effective_deadline(start, stored_expiry, policy))


class DisabledDiagnosticRoutesMiddleware:
    """Keep the two disabled native URLs out of stateful request middleware."""

    _findings = re.compile(r'/api/tasks/work-orders/[0-9]+/closeout/verified-findings/')
    _audit = re.compile(r'/api/tasks/diagnostic-audits/[^/]+/')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        if (self._findings.fullmatch(path) and not findings_enabled()) or (
            self._audit.fullmatch(path) and not audit_enabled()
        ):
            return JsonResponse(
                {'detail': 'Not found.'},
                status=404,
                headers={'Cache-Control': 'private, no-store', 'Referrer-Policy': 'no-referrer'},
            )
        return self.get_response(request)
