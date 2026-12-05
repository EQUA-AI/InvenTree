"""Session-only machine display: replaceable latest-state images, not a lossless sample log."""

import asyncio
import secrets
import time

from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.db import DatabaseError, close_old_connections
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils.crypto import salted_hmac

from asgiref.sync import sync_to_async
from drf_spectacular.utils import extend_schema
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import APIException, NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from .services.live_display_contract import HEX, Denied, Unavailable, matches, pack
from .services.live_display_scope import current_scope
from .services.live_display_store import configured_store

POLL_SECONDS = 2
HEARTBEAT_SECONDS = 6
LIFETIME_SECONDS = 120


def _enabled():
    return getattr(settings, 'AIMMS_LIVE_TELEMETRY_SSE_ENABLED', False) is True


def _now_ms():
    return time.time_ns() // 1_000_000


def image(scope, cache, session_key):
    """Read only enrolled, currently permitted cells at one Redis script boundary."""
    cells = cache.read([t.grant.key for t in scope.targets])
    rows = {}
    for target, (state, stamp, sample) in zip(scope.targets, cells, strict=True):
        if stamp != target.grant.stamp:
            state, sample = 'MISSING', None
        row = dict(
            binding=str(target.grant.binding),
            label=target.label,
            unit=target.unit,
            freshness=state,
            observed_at=None,
            seq=None,
            quality=None,
            value=None,
            expires_ms=None,
        )
        if state == 'FRESH':
            if not isinstance(sample, dict):
                raise Unavailable('invalid live sample')
            for name in ('observed_at', 'seq', 'quality', 'value', 'expires_ms'):
                row[name] = sample[name]
        rows[row['binding']] = row
    identity = [
        scope.actor,
        session_key,
        scope.client,
        scope.machine,
        [t.grant.stamp for t in scope.targets],
        rows,
    ]
    cursor = salted_hmac(
        'machine-health.live-display.v1', pack(identity), algorithm='sha256'
    ).hexdigest()
    return cursor, rows


def frame(scope, cursor, *, previous=None, rows=(), removed=()):
    return dict(
        v=1,
        client=str(scope.client),
        machine=str(scope.machine),
        cursor=cursor,
        previous=previous,
        rows=list(rows),
        removed=list(removed),
        server_ms=_now_ms(),
    )


def event(kind, obj, cursor=None):
    # Only server-generated cursor and constant event types enter the SSE framing, JSON is one ASCII line.
    header = f'id: {cursor}\n' if cursor else ''
    return (header + f'event: {kind}\ndata: ' + pack(obj) + '\n\n').encode('ascii')


class ScopeChanged(Exception):
    """A new binding cut requires a fresh image, never a delta over the old audience."""


class Subscription:
    def __init__(self, request, scope, cache, resume):
        self.request, self.scope, self.cache = request, scope, cache
        self.cursor, self.rows, self.resume = None, {}, resume
        self.token = secrets.token_hex(16)
        self.started = self.last_send = time.monotonic()
        self.stopped = False

    def check(self):
        if not _enabled():
            raise Denied
        latest = current_scope(self.request, self.scope.machine)
        if (latest.actor, latest.client, latest.machine) != (
            self.scope.actor,
            self.scope.client,
            self.scope.machine,
        ):
            raise Denied
        if latest != self.scope:
            raise ScopeChanged

    def step(self):
        try:
            self.check()
            if not self.cache.lease(self.scope.actor, self.token, 'renew'):
                raise Unavailable
            cursor, rows = image(
                self.scope, self.cache, self.request.session.session_key
            )
            if self.cursor is None:
                if self.resume == cursor:
                    kind, obj = 'resume', frame(self.scope, cursor, previous=cursor)
                else:
                    kind = 'resync' if self.resume else 'snapshot'
                    obj = frame(self.scope, cursor, rows=rows.values())
            elif self.cursor != cursor:
                kind, obj = (
                    'delta',
                    frame(
                        self.scope,
                        cursor,
                        previous=self.cursor,
                        rows=(r for k, r in rows.items() if self.rows.get(k) != r),
                        removed=sorted(self.rows.keys() - rows.keys()),
                    ),
                )
            elif time.monotonic() - self.started >= LIFETIME_SECONDS:
                self.stopped = True
                return event('rotate', {})
            elif time.monotonic() - self.last_send >= HEARTBEAT_SECONDS:
                kind, obj = 'heartbeat', frame(self.scope, cursor, previous=cursor)
            else:
                return None
            out = event(kind, obj, cursor)
            self.check()  # Session, native role/client, active bindings and current audience after Redis/encoding.
            self.cursor, self.rows, self.last_send = cursor, rows, time.monotonic()
            if self.last_send - self.started >= LIFETIME_SECONDS:
                self.stopped = True  # A constantly changing stream must retire too.
            return out
        except ScopeChanged:
            self.stopped = True
            return event('rescope', {})
        except (Denied, NotFound):
            self.stopped = True
            return event('revoked', {})
        except Exception:
            self.stopped = True
            return event('unavailable', {})

    def sync_frames(self):
        while not self.stopped:
            chunk = self.step()
            if chunk is not None:
                yield chunk
            if not self.stopped:
                time.sleep(POLL_SECONDS)

    def _thread_step(self):
        close_old_connections()
        try:
            return self.step()
        finally:
            close_old_connections()

    async def async_frames(self):
        while not self.stopped:
            chunk = await sync_to_async(self._thread_step, thread_sensitive=False)()
            if chunk is not None:
                yield chunk
            if not self.stopped:
                await asyncio.sleep(POLL_SECONDS)

    def release(self):
        self.stopped = True
        try:
            self.cache.lease(self.scope.actor, self.token, 'release')
        except Unavailable:
            pass  # Ownership expires in Redis even after worker death/uncertain release.


class _StreamResponse(StreamingHttpResponse):
    def __init__(self, subscription, *, asynchronous):
        self.subscription = subscription
        content = (
            subscription.async_frames() if asynchronous else subscription.sync_frames()
        )
        super().__init__(
            content,
            content_type='text/event-stream',
            headers={'X-Accel-Buffering': 'no', 'Content-Encoding': 'identity'},
        )

    def close(self):
        # An unopened generator never enters its finally block. Release at the response owner, too.
        try:
            self.subscription.release()
        finally:
            super().close()


class _SseNegotiation(JSONRenderer):
    media_type = 'text/event-stream'
    format = 'event-stream'


class LiveDisplayRead(APIView):
    """No query-selected machine, target, user or channel; native database-backed sessions only."""

    stream = False
    http_method_names = ['get']
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer, _SseNegotiation]

    def dispatch(self, request, *args, **kwargs):
        if (
            not _enabled()
            or request.headers.get('Authorization') is not None
            or request.headers.get('Sec-Fetch-Site') == 'cross-site'
        ):
            response = HttpResponse(status=404)
        else:
            self.authentication_classes = tuple(
                c for c in self.authentication_classes if c is SessionAuthentication
            )
            response = super().dispatch(request, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store, no-transform'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    def handle_exception(self, exc):
        if isinstance(exc, (APIException, Denied)):
            return HttpResponse(status=404)
        if isinstance(exc, (Unavailable, DatabaseError)):
            return HttpResponse(status=503)
        return super().handle_exception(exc)

    @extend_schema(exclude=True)
    def get(self, request, pk: int):
        if not 0 < pk < 2**63 or request.query_params:
            raise Denied
        scope = current_scope(request, pk)
        cache = configured_store('READER')
        if not self.stream:
            cursor, rows = image(scope, cache, request.session.session_key)
            response = JsonResponse(frame(scope, cursor, rows=rows.values()))
            if not _enabled() or current_scope(request, pk) != scope:
                raise Denied
            return response
        raw = request.headers.get('Last-Event-ID', '')
        # An invalid/foreign/expired cursor never chooses data. Rebuild the current scoped image.
        resume = raw if matches(HEX, raw) else ('invalid' if raw else None)
        sub = Subscription(request, scope, cache, resume)
        if not cache.lease(scope.actor, sub.token, 'acquire'):
            return HttpResponse(status=429, headers={'Retry-After': '15'})
        try:
            return _StreamResponse(
                sub, asynchronous=isinstance(request._request, ASGIRequest)
            )
        except BaseException:
            sub.release()
            raise
