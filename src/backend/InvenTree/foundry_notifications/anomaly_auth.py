"""Purpose-bound producer authentication. No SHADOW, work-order, or user key fallback."""

import re

from django.conf import settings
from django.utils.module_loading import import_string

from foundry_notifications.authentication import (
    MAX_SECRET_REFS,
    MIN_SECRET_LENGTH,
    FoundryProducerAuthentication,
    FoundryProducerPrincipal,
    ProducerAuthFailed,
    read_bounded_body,
)
from foundry_notifications.models import FoundryAnomalyProducer

PURPOSE = 'anomaly_upsert'
REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', re.ASCII)
PRODUCER = re.compile(r'[a-z0-9][a-z0-9-]{0,63}', re.ASCII)


def valid_refs(refs):
    """Reject a malformed or ambiguous enrollment, rather than truncating it."""
    return (
        type(refs) is list
        and 1 <= len(refs) <= MAX_SECRET_REFS
        and all(type(ref) is str and REF.fullmatch(ref) for ref in refs)
        and len(set(refs)) == len(refs)
    )


def anomaly_keys(producer):
    """Resolve only enrolled references under the exact producer and capability.

    A platform may implement this callable with a separate store or explicit
    per-purpose entries. None means not enrolled for this triple. The receiver
    never searches another namespace or accepts key material from the request.
    """
    if producer.allow_anomaly_upsert is not True or not valid_refs(producer.key_refs):
        return []
    resolver = getattr(settings, 'AIMMS_FOUNDRY_ANOMALY_KEY_RESOLVER', None)
    try:
        if isinstance(resolver, str) and resolver:
            resolver = import_string(resolver)
        if not callable(resolver):
            return []
        keys = []
        for ref in producer.key_refs:
            value = resolver(purpose=PURPOSE, producer_key=producer.key, key_ref=ref)
            if (
                isinstance(value, str)
                and MIN_SECRET_LENGTH <= len(value.encode('utf-8')) <= 1024
            ):
                keys.append(value)
        return keys
    except Exception:
        # A registry failure (including during rotation) cannot grant access.
        # Its exception or local values may contain credentials: never log them.
        return []


def bounded_anomaly_body(request):
    """Cap the actual stream read as well as Content-Length; reuse exactly those bytes."""
    return read_bounded_body(request, bounded_stream=True)


class AnomalyProducerPrincipal(FoundryProducerPrincipal):
    """Proof for this endpoint; an ordinary notification principal is not one."""


class AnomalyAuthentication(FoundryProducerAuthentication):
    """Use the reviewed timestamp + dot + raw-body MAC, with independent enrollment."""

    principal_class = AnomalyProducerPrincipal
    read_body = staticmethod(bounded_anomaly_body)
    secrets_for = staticmethod(anomaly_keys)
    fixed_rotation_work = True

    def authenticate(self, request):
        """Reject mixed browser/user authority as well as cookie/bearer alone."""
        if request.headers.get('Cookie') or request.headers.get('Authorization'):
            raise ProducerAuthFailed('USER_CREDENTIALS_DENIED')
        return super().authenticate(request)

    @staticmethod
    def lookup_producer(key):
        """Never resolve an issuer from a SHADOW or command grant."""
        return FoundryAnomalyProducer.objects.filter(
            key=key, allow_anomaly_upsert=True
        ).first()

    def reverify(self, request, locked):
        """Check freshness and current keys again, after waiting for scope locks."""
        self.check_signature(
            request,
            lambda key: (
                locked if locked.key == key and locked.allow_anomaly_upsert else None
            ),
        )

    def authenticate_header(self, request):
        """Challenge with this purpose's realm."""
        return 'AIMMS-HMAC-SHA256 realm="aimms-anomaly-upsert"'
