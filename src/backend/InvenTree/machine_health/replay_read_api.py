"""Default-off, machine-scoped GET for recorded data, never live telemetry."""

import os
from collections import deque
from threading import BoundedSemaphore, Lock
from time import monotonic

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.backends.db import SessionStore
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import DatabaseError
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.utils.crypto import constant_time_compare

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from oauth2_provider.contrib.rest_framework.permissions import (
    TokenMatchesOASRequirements,
)
from oauth2_provider.models import get_access_token_model
from rest_framework.authentication import (
    SessionAuthentication,
    get_authorization_header,
)
from rest_framework.exceptions import (
    AuthenticationFailed,
    NotAuthenticated,
    NotFound,
    PermissionDenied,
)
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler
from tasks.scope import scoped_machines

from assets.health_models import MachineSignalBinding
from assets.integration_authority import integration_actor_from_request
from InvenTree.permissions import InvenTreeTokenMatchesOASRequirements, map_scope
from machine_health import foundry_recorded
from machine_health import recorded_snapshot as recorded
from users.authentication import ExtendedOAuth2Authentication


class _ReadScopes(InvenTreeTokenMatchesOASRequirements, TokenMatchesOASRequirements):
    """Keep the native non-OAuth policy and a denying OAuth scope fallback."""


class _ReplayNegotiation(DefaultContentNegotiation):
    def filter_renderers(self, renderers, format):
        # No URL-selected formats. Check the query after establishing authority.
        return renderers


def _authorized_machine(request, pk):
    """Apply the native machine-health scope to a current Work viewer."""
    actor = integration_actor_from_request(request, required_role='work_order')
    if actor is None:
        raise NotFound
    if isinstance(request.successful_authenticator, SessionAuthentication):
        # Cached request.user alone survives logout. Read the authoritative
        # database session without rotating, writing or flushing it.
        key = getattr(getattr(request, 'session', None), 'session_key', None)
        if not key or settings.SESSION_ENGINE not in (
            'django.contrib.sessions.backends.db',
            'django.contrib.sessions.backends.cached_db',
        ):
            raise NotFound
        login = SessionStore(session_key=key).load()
        if (
            login.get(SESSION_KEY) != str(actor.pk)
            or login.get(BACKEND_SESSION_KEY) not in settings.AUTHENTICATION_BACKENDS
            or not constant_time_compare(
                login.get(HASH_SESSION_KEY, ''), actor.get_session_auth_hash()
            )
        ):
            raise NotFound
    elif isinstance(request.successful_authenticator, ExtendedOAuth2Authentication):
        # Native authority rechecks token scope and expiry. Bind the row to the
        # presented credential too: its PK can survive reissuance. Never put
        # the bearer value in SQL filters or diagnostics.
        parts = get_authorization_header(request).split()
        current = (
            get_access_token_model()
            .objects.filter(pk=request.auth.pk, user_id=actor.pk)
            .values_list('token', flat=True)
            .first()
        )
        if (
            not current
            or len(parts) != 2
            or parts[0].lower() != b'bearer'
            or not constant_time_compare(current, parts[1])
        ):
            raise NotFound
    return scoped_machines(actor).filter(pk=pk, active=True, client__active=True)


def _not_found():
    """Use identical JSON for the disabled view, authentication and object denials."""
    return JsonResponse({'detail': 'Not found.'}, status=404)


def _unavailable():
    return Response({'detail': 'Replay data unavailable.'}, status=503)


def _limited():
    return Response({'detail': 'Replay read limit reached.'}, status=429)


class _ReadBudget:
    """One process-wide budget. No identities, payloads, waits or key growth."""

    def __init__(self):
        self.slots = BoundedSemaphore(2)
        self.lock = Lock()
        self.starts = deque(maxlen=60)

    def allow_read(self):
        with self.lock:
            now = monotonic()
            while self.starts and self.starts[0] <= now - 60:
                self.starts.popleft()
            if len(self.starts) == self.starts.maxlen:
                return False
            self.starts.append(now)
            return True


_budget = _ReadBudget()


def _scope(request, pk):
    scope = _authorized_machine(request, pk).values_list('client_id', 'pk').first()
    if scope is None:
        raise NotFound
    return scope


def _require_current(request, scope):
    if _scope(request, scope[1]) != scope:
        raise NotFound


def _snapshot_response(request, scope, source, cursor):
    # Treat source exceptions as opaque, even when a source uses an exception
    # type with a special meaning to DRF. Keep native fences outside these blocks.
    try:
        descriptor = recorded.select_frame(
            source.catalog(scope, recorded.MAX_BYTES), scope, cursor
        )
    except Exception:
        return _unavailable()
    if not _budget.allow_read():
        return _limited()
    _require_current(request, scope)
    try:
        raw = recorded.checked_frame(
            source.frame(scope, descriptor['frame_id'], recorded.MAX_BYTES), descriptor
        )
        return HttpResponse(raw, content_type='application/json')
    except Exception:
        return _unavailable()


def _binding_inventory(scope, config):
    """Only current, scoped binding metadata; never select signal values."""
    client_id, machine_id = scope
    rows = list(
        MachineSignalBinding.objects
        .filter(
            Q(source__client_id=client_id) | Q(source__client_id__isnull=True),
            machine_id=machine_id,
            machine__client_id=client_id,
            machine__uuid=config['machineIncarnation'],
            machine__active=True,
            source_id=config['nativeSourceId'],
            source__active=True,
        )
        .order_by('pk')
        .values_list('pk', 'source_id', 'external_key', 'active')[
            : recorded.MAX_BINDINGS + 1
        ]
    )
    if len(rows) != config['sensorCount']:
        return None
    return {bid: (sid, key, active) for bid, sid, key, active in rows}


def _foundry_snapshot_response(request, scope, raw_selector, cursor):
    """One pinned capture; an unknown or ACL-masked result is not empty."""
    try:
        config = foundry_recorded.selector(raw_selector)
    except (ValueError, TypeError, OverflowError):
        return _unavailable()
    if (config['clientId'], config['machineId']) != tuple(map(str, scope)) or (
        cursor is not None and cursor[:16] != config['replayAsOf'][:16]
    ):
        return _unavailable()
    bindings = _binding_inventory(scope, config)
    if bindings is None:
        return _unavailable()
    # The first budget entry covers the token request; this covers the GET.
    if not _budget.allow_read():
        return _limited()
    # Native authority must still hold after configuration and binding reads.
    _require_current(request, scope)
    try:
        foundry = foundry_recorded.fetch(config['snapshotKey'])
        raw = foundry_recorded.project(config, foundry, bindings)
    except Exception:
        # Provider/runtime errors never disclose values, metadata or credentials.
        return _unavailable()
    _require_current(request, scope)
    if _binding_inventory(scope, config) != bindings:
        return _unavailable()
    return HttpResponse(raw, content_type='application/json')


class ReplayReadView(APIView):
    """Read with the deployment's native session or explicit OAuth bearer."""

    http_method_names = ['get']
    source = None
    renderer_classes = [JSONRenderer]
    content_negotiation_class = _ReplayNegotiation
    permission_classes = [IsAuthenticated, _ReadScopes]
    required_alternate_scopes = map_scope(roles=['work_order'])

    def initialize_request(self, request, *args, **kwargs):
        """Choose one configured transport. Never authenticate a header as a cookie."""
        header = request.headers.get('Authorization')
        if header is None:
            chosen = SessionAuthentication
        elif header.partition(' ')[0].lower() == 'bearer':
            chosen = ExtendedOAuth2Authentication
        else:
            chosen = None
        # Other credential paths can write (e.g. API token last_seen). Do not
        # install any authenticator that the deployment disabled.
        self.authentication_classes = tuple(
            cls for cls in self.authentication_classes if cls is chosen
        )
        return super().initialize_request(request, *args, **kwargs)

    def get_exception_handler(self):
        """Use DRF's handler, not the project's reporting/DB-writing error hook."""
        return exception_handler

    def dispatch(self, request, *args, **kwargs):
        """When disabled, do not construct authenticators or inspect the session."""
        if getattr(settings, 'AIMMS_REPLAY_TELEMETRY_READ_ENABLED', False) is True:
            response = super().dispatch(request, *args, **kwargs)
        else:
            response = _not_found()
            response['Allow'] = 'GET'
        response['Cache-Control'] = 'private, no-store'
        return response

    def handle_exception(self, exc):
        """Do not disclose which authority check failed, or database diagnostics."""
        if isinstance(
            exc,
            (
                AuthenticationFailed,
                NotAuthenticated,
                PermissionDenied,
                DjangoPermissionDenied,
                Http404,
                NotFound,
            ),
        ):
            return _not_found()
        if isinstance(exc, DatabaseError):
            return _unavailable()
        return super().handle_exception(exc)

    @extend_schema(
        responses={
            200: OpenApiTypes.OBJECT,
            400: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
            429: OpenApiTypes.OBJECT,
            503: OpenApiTypes.OBJECT,
        }
    )
    def get(self, request, pk):
        """A withheld recording must never be presented as an empty machine."""
        if type(pk) is not int or not 0 < pk < 2**63:
            raise NotFound
        if not _authorized_machine(request, pk).exists():
            raise NotFound
        source = getattr(self, 'source', None)
        selector = (
            os.environ.get(foundry_recorded.SELECTOR_ENV) if source is None else None
        )
        if source is None and not selector:
            return _unavailable()
        params = request.query_params
        cursor = params.get('cursor')
        if params and (
            set(params) != {'cursor'}
            or len(params.getlist('cursor')) != 1
            or not recorded.valid_cursor(cursor)
        ):
            return Response({'detail': 'Invalid replay query.'}, status=400)
        if not _budget.slots.acquire(blocking=False):
            return _limited()
        try:
            admitted = _budget.allow_read()
            scope = _scope(request, pk)
            if not admitted:
                return _limited()
            if source is None:
                response = _foundry_snapshot_response(request, scope, selector, cursor)
            else:
                response = _snapshot_response(request, scope, source, cursor)
            _require_current(request, scope)
            return response
        finally:
            _budget.slots.release()
