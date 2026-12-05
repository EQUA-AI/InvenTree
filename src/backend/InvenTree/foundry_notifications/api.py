"""POST /api/integrations/foundry/notifications/ - the producer receiver.

Order of checks: feature flag (404) -> body size (413) -> producer signature
(401) -> producer principal (403) -> per-producer rate limit (429) ->
content type (415) -> JSON object (400) -> contract (422) -> Idempotency-Key
(400) -> producer binding (403) -> server-side scope (403) -> idempotent
persistence (201 / 200 / 409).

No session or token authentication is accepted here, so a browser cookie or a
user API token cannot reach it, and no other endpoint accepts a producer.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from datetime import timezone as dt_timezone

from django.conf import settings
from django.urls import path

import structlog
from rest_framework import exceptions, permissions, throttling
from rest_framework.response import Response
from rest_framework.views import APIView

from foundry_notifications import contract, services
from foundry_notifications.authentication import (
    FoundryProducerAuthentication,
    FoundryProducerPrincipal,
    read_bounded_body,
)

logger = structlog.get_logger('inventree')

CORRELATION_HEADER = 'X-Correlation-ID'
FEED_RETRY_AFTER_SECONDS = 30


class IsFoundryProducer(permissions.BasePermission):
    """Only an authenticated producer principal; never a user."""

    def has_permission(self, request, view):
        """Require the principal produced by producer authentication."""
        return isinstance(request.user, FoundryProducerPrincipal)


class ProducerRateThrottle(throttling.SimpleRateThrottle):
    """Fixed per-producer budget, configured on the producer row."""

    scope = 'foundry_notification_producer'
    rate = '60/min'

    def get_rate(self):
        """Default budget; replaced per producer in ``allow_request``."""
        return self.rate

    def allow_request(self, request, view):
        """Apply the producer's own requests-per-minute limit."""
        principal = request.user
        if isinstance(principal, FoundryProducerPrincipal):
            limit = max(1, int(principal.producer.rate_limit_per_minute))
            self.num_requests, self.duration = limit, 60
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        """Key by authenticated producer, not by network address."""
        principal = request.user
        if not isinstance(principal, FoundryProducerPrincipal):
            return None
        return self.cache_format % {
            'scope': self.scope,
            'ident': principal.producer.key,
        }


class ReceiverError(exceptions.APIException):
    """A handled rejection with a stable code and, optionally, a field path."""

    def __init__(self, status, code, detail, field=''):
        """Set status, code and the offending field (never its value)."""
        super().__init__(detail=detail, code=code)
        self.status_code = status
        self.field = field


class FoundryNotificationReceiver(APIView):
    """Receive one Foundry SHADOW threshold-candidate summary."""

    enabled_setting = 'AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED'
    read_body = staticmethod(read_bounded_body)
    authentication_classes = [FoundryProducerAuthentication]
    permission_classes = [IsFoundryProducer]
    throttle_classes = [ProducerRateThrottle]
    parser_classes = []

    def initial(self, request, *args, **kwargs):
        """Do no work at all unless the development flag is on."""
        self.correlation_id = uuid.uuid4().hex
        if getattr(settings, self.enabled_setting, False) is not True:
            raise exceptions.NotFound()
        # Bound the body before authentication reads it for the signature.
        self.read_body(request)
        return super().initial(request, *args, **kwargs)

    def post(self, request):
        """Validate, authorize and persist, then acknowledge."""
        principal = request.user
        producer = principal.producer

        if request.content_type.split(';')[0].strip().lower() != 'application/json':
            raise ReceiverError(
                415, 'UNSUPPORTED_MEDIA_TYPE', 'Content-Type must be application/json.'
            )

        try:
            payload = contract.parse_body(read_bounded_body(request))
            fields = contract.validate(payload, now=datetime.now(dt_timezone.utc))
        except contract.MalformedBodyError as exc:
            raise ReceiverError(400, exc.code, exc.message) from None
        except contract.ContractError as exc:
            raise ReceiverError(422, exc.code, exc.message, exc.field) from None

        key = request.headers.get('Idempotency-Key', '')
        if not key:
            raise ReceiverError(
                400, 'IDEMPOTENCY_KEY_REQUIRED', 'Idempotency-Key header is required.'
            )
        if key != fields['event_id']:
            raise ReceiverError(
                400,
                'IDEMPOTENCY_KEY_MISMATCH',
                'Idempotency-Key must equal the body event_id.',
            )
        if fields['producer'] != producer.key:
            raise ReceiverError(
                403,
                'PRODUCER_MISMATCH',
                'The body producer does not match the authenticated producer.',
                'producer',
            )

        try:
            outcome = services.accept(
                producer,
                payload,
                fields,
                delivery_id=principal.delivery_id,
                correlation_id=self.correlation_id,
            )
        except services.ScopeDeniedError as exc:
            logger.warning(
                'Foundry notification outside producer scope',
                producer=producer.key,
                event_id=fields['event_id'],
                reason=exc.reason,
                delivery_id=principal.delivery_id,
                correlation_id=self.correlation_id,
            )
            raise ReceiverError(
                403, 'SCOPE_DENIED', "The event is outside this producer's scope."
            ) from None
        except services.EventConflictError:
            raise ReceiverError(
                409,
                'EVENT_ID_CONFLICT',
                'This event_id was already accepted with a different payload.',
            ) from None
        except services.FeedUnavailableError:
            error = ReceiverError(
                503, 'FEED_UNAVAILABLE', 'Not accepted; retry the same payload later.'
            )
            error.retry_after = FEED_RETRY_AFTER_SECONDS
            raise error from None

        return Response(
            {
                'event_id': fields['event_id'],
                'notification_id': str(outcome.receipt.public_id),
                'status': 'accepted' if outcome.created else 'duplicate',
            },
            status=201 if outcome.created else 200,
        )

    def handle_exception(self, exc):
        """One error shape: code, detail, optional field, correlation id."""
        if isinstance(exc, exceptions.NotFound):
            return super().handle_exception(exc)
        response = super().handle_exception(exc)
        code = getattr(exc, 'reason', None) or (
            exc.get_codes() if isinstance(exc, exceptions.APIException) else 'ERROR'
        )
        if isinstance(exc, exceptions.Throttled):
            code = 'RATE_LIMITED'
        elif isinstance(exc, exceptions.PermissionDenied) and not isinstance(
            exc, ReceiverError
        ):
            code = 'FORBIDDEN'
        if not isinstance(code, str):
            code = 'ERROR'
        body = {
            'code': code,
            'detail': str(getattr(exc, 'detail', 'Request failed.')),
            'correlation_id': getattr(self, 'correlation_id', ''),
        }
        if getattr(exc, 'field', ''):
            body['field'] = exc.field
        response.data = body
        retry_after = getattr(exc, 'retry_after', None)
        if retry_after and not isinstance(exc, exceptions.Throttled):
            response['Retry-After'] = str(int(retry_after))
        return response

    def finalize_response(self, request, response, *args, **kwargs):
        """Every answer carries the correlation id the server logged."""
        response = super().finalize_response(request, response, *args, **kwargs)
        correlation_id = getattr(self, 'correlation_id', '')
        if correlation_id:
            response[CORRELATION_HEADER] = correlation_id
        response['Cache-Control'] = 'no-store'
        return response


foundry_notification_urls = [
    path(
        'notifications/',
        FoundryNotificationReceiver.as_view(),
        name='api-foundry-notification-receiver',
    )
]
