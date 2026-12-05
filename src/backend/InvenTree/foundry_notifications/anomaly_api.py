"""Producer-only POST for authoritative anomaly transitions. Never mounted on replay."""

from django.urls import path

from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from foundry_notifications import anomaly_contract as wire
from foundry_notifications import anomaly_services as services
from foundry_notifications.anomaly_auth import (
    AnomalyAuthentication,
    AnomalyProducerPrincipal,
    bounded_anomaly_body,
)
from foundry_notifications.anomaly_route import FLAG, SUFFIX
from foundry_notifications.api import (
    CORRELATION_HEADER,
    FoundryNotificationReceiver,
    IsFoundryProducer,
    ProducerRateThrottle,
    ReceiverError,
)
from foundry_notifications.contract import ContractError, MalformedBodyError


class IsAnomalyProducer(IsFoundryProducer):
    """A notification-only producer, user, or service token is not an anomaly signer."""

    def has_permission(self, request, view):
        """Require the endpoint's own authenticated principal."""
        return isinstance(request.user, AnomalyProducerPrincipal)


class AnomalyThrottle(ProducerRateThrottle):
    """Independent per-enrollment budget; not the SHADOW receiver's bucket."""

    scope = 'foundry_anomaly_upsert'


class AnomalyUpsert(FoundryNotificationReceiver):
    """Read a bounded signed body once, then operate only on its current authorized subject."""

    enabled_setting = FLAG
    read_body = staticmethod(bounded_anomaly_body)
    http_method_names = ['post']
    authentication_classes = [AnomalyAuthentication]
    permission_classes = [IsAnomalyProducer]
    throttle_classes = [AnomalyThrottle]
    renderer_classes = [JSONRenderer]

    def post(self, request):
        """Return an immutable receipt and native anomaly ID, not a work authorization."""
        if (
            request.content_type.split(';')[0].strip().lower() != 'application/json'
            or request.headers.get('Content-Encoding', 'identity').lower() != 'identity'
        ):
            raise ReceiverError(
                415,
                'UNSUPPORTED_MEDIA_TYPE',
                'Uncompressed application/json is required.',
            )
        key = request.headers.get('Idempotency-Key', '')
        trace = request.headers.get(CORRELATION_HEADER, '')
        if not wire.HEX.fullmatch(key) or not wire.TRACE.fullmatch(trace):
            raise ReceiverError(
                400,
                'INVALID_HEADERS',
                'Valid idempotency and correlation headers are required.',
            )
        try:
            event = wire.decode(self.read_body(request))
        except MalformedBodyError:
            # Even an unknown duplicate key name is untrusted input; never reflect it.
            raise ReceiverError(
                400, 'MALFORMED_BODY', 'Expected one unambiguous UTF-8 JSON object.'
            ) from None
        except ContractError as exc:
            raise ReceiverError(422, exc.code, exc.message, exc.field) from None
        if trace != event.payload['correlation_id']:
            raise ReceiverError(
                400,
                'CORRELATION_MISMATCH',
                'Correlation header must match the signed event.',
            )
        self.correlation_id = trace
        try:
            receipt, created = services.accept(
                request.user,
                event,
                key=key,
                reverify=lambda row: request.successful_authenticator.reverify(
                    request, row
                ),
            )
        except services.ScopeDeniedError:
            raise ReceiverError(
                403,
                'SCOPE_DENIED',
                'The event is outside current anomaly-upsert authority.',
            ) from None
        except services.KeyMismatchError:
            raise ReceiverError(
                400,
                'IDEMPOTENCY_KEY_MISMATCH',
                'Idempotency key does not match the signed intent.',
            ) from None
        except services.TransitionConflictError:
            raise ReceiverError(
                409,
                'EVENT_CONFLICT',
                'The intent conflicts with a receipt, rule or occurrence.',
            ) from None
        return Response(
            {
                'status': 'accepted' if created else 'replayed',
                'effect': receipt.effect,
                'receipt_id': str(receipt.public_id),
                'idempotency_key': receipt.idempotency_key,
                'episode_id': receipt.episode_id,
                'anomaly_id': receipt.anomaly_id,
                'detection_event_id': receipt.detection_event_id,
                'correlation_id': receipt.correlation_id,
            },
            status=201 if created else 200,
        )


urlpatterns = [path(SUFFIX, AnomalyUpsert.as_view(), name='api-foundry-anomaly-upsert')]
