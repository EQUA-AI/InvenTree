"""Producer authentication: the AIMMS signed-webhook scheme, bound to a producer.

This reuses the HMAC scheme of ``machine_health.connectors.webhook`` - the
app's established machine-to-machine ingress - so a producer signs exactly as a
health gateway does::

    X-AIMMS-Producer:  <producer key>
    X-AIMMS-Timestamp: <unix seconds of this attempt>
    X-AIMMS-Delivery:  <unique id of this attempt>
    X-AIMMS-Signature: hex(HMAC-SHA256(secret, timestamp + "." + raw body))

The secret is resolved from deployment configuration
(``AIMMS_FOUNDRY_NOTIFICATION_SECRETS``, a mapping of ``secret_ref`` to secret)
through the producer's ``secret_refs``; it is never stored in the database and
never returned. Up to two refs may be valid at once, for rotation.

What the signature authenticates is the producer, not the sender's claims: the
body's ``producer`` field is required to equal the authenticated key, and the
machine, client and binding it names are only accepted when the producer is
allowed them. The timestamp is the attempt's send time - never the observed
window - so a captured request cannot be replayed after five minutes, while a
retry of the same frozen body with a fresh timestamp and signature is accepted
and answered idempotently.
"""

from __future__ import annotations

import hmac
import re
import time

from django.conf import settings
from django.utils.translation import gettext_lazy as _

from rest_framework import authentication, exceptions

from foundry_notifications.contract import MAX_BODY_BYTES
from machine_health.connectors.webhook import (
    DELIVERY_HEADER,
    REPLAY_WINDOW_SECONDS,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    expected_signature,
)

PRODUCER_HEADER = 'HTTP_X_AIMMS_PRODUCER'
SCHEME = 'AIMMS-HMAC-SHA256'
#: A secret shorter than this is treated as unconfigured (fail closed).
MIN_SECRET_LENGTH = 32
MAX_SECRET_REFS = 2

_KEY_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}\Z')
_DELIVERY_RE = re.compile(r'^[A-Za-z0-9._:-]{8,128}\Z')
_SIGNATURE_RE = re.compile(r'^[0-9a-f]{64}\Z')
_TIMESTAMP_RE = re.compile(r'^\d{9,11}(\.\d{1,6})?\Z')


class ProducerAuthFailed(exceptions.AuthenticationFailed):
    """A terse 401 with a stable code; never says which secret or check failed."""

    def __init__(self, code):
        """Keep the reason code for logs and the caller; no detail beyond it."""
        super().__init__(_('Producer authentication failed.'), code=code)
        self.reason = code


class BodyTooLarge(exceptions.APIException):
    """Refuse to read or verify an oversized body."""

    status_code = 413
    default_detail = _('Payload exceeds the size limit.')
    default_code = 'BODY_TOO_LARGE'


class FoundryProducerPrincipal:
    """``request.user`` for an authenticated producer: not a user account.

    It has no roles, permissions or client grants, so no other endpoint can be
    reached with it, and it never appears as a notification recipient.
    """

    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = False
    is_superuser = False
    pk = None
    id = None

    def __init__(self, producer, delivery_id):
        """Bind the verified producer row and this attempt's delivery id."""
        self.producer = producer
        self.delivery_id = delivery_id
        self.username = f'foundry-producer:{producer.key}'

    def __str__(self):
        """Producer identity label."""
        return self.username


def configured_secrets() -> dict:
    """The deployment's secret mapping, or empty (fail closed)."""
    value = getattr(settings, 'AIMMS_FOUNDRY_NOTIFICATION_SECRETS', None)
    return value if isinstance(value, dict) else {}


def _secrets_for(producer) -> list[str]:
    refs = producer.secret_refs if isinstance(producer.secret_refs, list) else []
    mapping = configured_secrets()
    secrets = []
    for ref in refs[:MAX_SECRET_REFS]:
        secret = mapping.get(ref) if isinstance(ref, str) else None
        if isinstance(secret, str) and len(secret) >= MIN_SECRET_LENGTH:
            secrets.append(secret)
    return secrets


def read_bounded_body(request, *, bounded_stream=False) -> bytes:
    """Read the exact signed bytes. New ingress also caps the physical stream read."""
    django_request = request._request
    if bounded_stream:
        if hasattr(django_request, '_foundry_bounded_body'):
            return django_request._foundry_bounded_body
        length = django_request.META.get('CONTENT_LENGTH')
        if length not in (None, '') and (
            not re.fullmatch(r'[0-9]{1,12}', str(length))
            or int(length) > MAX_BODY_BYTES
        ):
            raise BodyTooLarge()
        body = (
            django_request._body
            if hasattr(django_request, '_body')
            else django_request.read(MAX_BODY_BYTES + 1)
        )
        if len(body) > MAX_BODY_BYTES:
            raise BodyTooLarge()
        django_request._foundry_bounded_body = body
        return body
    try:
        declared = int(django_request.META.get('CONTENT_LENGTH') or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BODY_BYTES:
        raise BodyTooLarge()
    body = django_request.body
    if len(body) > MAX_BODY_BYTES:
        raise BodyTooLarge()
    return body


class FoundryProducerAuthentication(authentication.BaseAuthentication):
    """Authenticate a producer from its signature over the exact raw body."""

    principal_class = FoundryProducerPrincipal
    read_body = staticmethod(read_bounded_body)
    secrets_for = staticmethod(_secrets_for)
    fixed_rotation_work = False

    @staticmethod
    def lookup_producer(key):
        """Select only the SHADOW registry here; other purposes must supply their own."""
        from foundry_notifications.models import FoundryNotificationProducer

        return FoundryNotificationProducer.objects.filter(key=key, active=True).first()

    def authenticate(self, request):
        """Return ``(principal, None)`` or raise; never falls through to anonymous."""
        return self.check_signature(request, self.lookup_producer), None

    def check_signature(self, request, lookup):
        """Verify the exact request against the producer selected by this endpoint."""
        meta = request._request.META
        key = meta.get(PRODUCER_HEADER, '')
        signature = meta.get(SIGNATURE_HEADER, '')
        timestamp = meta.get(TIMESTAMP_HEADER, '')
        delivery_id = meta.get(DELIVERY_HEADER, '')

        if not (key and signature and timestamp and delivery_id):
            raise ProducerAuthFailed('SIGNATURE_MISSING')
        if (
            not _KEY_RE.match(key)
            or not _SIGNATURE_RE.match(signature)
            or not _DELIVERY_RE.match(delivery_id)
            or not _TIMESTAMP_RE.match(timestamp)
        ):
            raise ProducerAuthFailed('SIGNATURE_MALFORMED')

        if abs(time.time() - float(timestamp)) > REPLAY_WINDOW_SECONDS:
            raise ProducerAuthFailed('TIMESTAMP_OUT_OF_WINDOW')

        body = self.read_body(request)
        producer = lookup(key)
        # An unknown producer and a bad signature are indistinguishable.
        secrets = self.secrets_for(producer) if producer is not None else []
        matched = False
        slots = MAX_SECRET_REFS if self.fixed_rotation_work else max(1, len(secrets))
        for index in range(slots):
            enrolled = index < len(secrets)
            secret = secrets[index] if enrolled else '\0' * MIN_SECRET_LENGTH
            candidate = expected_signature(secret, timestamp, body)
            matched = (
                hmac.compare_digest(candidate, signature) and enrolled
            ) or matched
        if producer is None or not secrets or not matched:
            raise ProducerAuthFailed('SIGNATURE_INVALID')

        return self.principal_class(producer, delivery_id)

    def authenticate_header(self, request):
        """Make DRF answer 401, not 403, when authentication fails."""
        return f'{SCHEME} realm="aimms-foundry-notifications"'
