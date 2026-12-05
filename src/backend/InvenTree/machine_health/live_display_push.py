"""Signed, display-only admission. Completely separate from the operational health webhook."""

import base64
import binascii
import hashlib
import hmac
import os
import re
import time

from django.conf import settings
from django.db import DatabaseError
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt

from .services.live_display_contract import (
    HEX,
    KID,
    MAX_BODY,
    MAX_TARGETS,
    PATH,
    Conflict,
    Denied,
    Invalid,
    Unavailable,
    changes,
    document,
    matches,
    pk,
)
from .services.live_display_scope import enrollment, native_targets
from .services.live_display_store import configured_store


def _receive(request):
    if getattr(settings, 'AIMMS_LIVE_TELEMETRY_SSE_ENABLED', False) is not True:
        return 404
    if (
        request.method != 'POST'
        or request.path_info != PATH
        or request.META.get('QUERY_STRING')
    ):
        return 405
    if (
        not request.is_secure()
        or request.headers.get('Authorization') is not None
        or request.COOKIES
        or request.content_type != 'application/json'
        or request.headers.get('Content-Encoding')
    ):
        return 403
    kid, stamp, signature = (
        request.headers.get('X-Display-' + k) for k in ('Key', 'Time', 'Signature')
    )
    if (
        not matches(KID, kid)
        or not matches(HEX, signature)
        or not stamp
        or not re.fullmatch(r'[0-9]{1,12}', stamp)
        or abs(int(time.time()) - int(stamp)) > 30
    ):
        return 403
    grants = tuple(g for g in enrollment() if g.kid == kid)
    if not grants:
        return 403
    n = request.META.get('CONTENT_LENGTH', '')
    if not re.fullmatch(r'[1-9][0-9]{0,5}', n or '') or int(n) > MAX_BODY:
        return 413
    body = request.read(int(n) + 1)
    if len(body) != int(n):
        return 400
    try:
        secret = base64.b64decode(
            os.environ.get('AIMMS_LIVE_DISPLAY_HMAC_' + kid, ''), validate=True
        )
    except (ValueError, binascii.Error):
        return 403
    if not 32 <= len(secret) <= 128:
        return 403
    prefix = f'display-latest/v1\nPOST\n{PATH}\n{kid}\n{stamp}\n'.encode('ascii')
    if not hmac.compare_digest(
        hmac.new(secret, prefix + body, hashlib.sha256).hexdigest(), signature
    ):
        return 403
    obj = document(body)
    rows = obj.get('targets') if type(obj) is dict else None
    if (
        type(rows) is not list
        or not 1 <= len(rows) <= MAX_TARGETS
        or any(type(r) is not dict or not pk(r.get('binding')) for r in rows)
    ):
        return 400
    wanted = {r['binding'] for r in rows}
    selected = tuple(g for g in grants if g.binding in wanted)
    if len(selected) != len(wanted):
        return 403
    targets = native_targets(selected)
    accepted = changes(obj, kid=kid, targets=targets)
    # Late config replacement or mapping removal cannot grant an unreviewed destination.
    if (
        tuple(g for g in enrollment() if g.kid == kid and g.binding in wanted)
        != selected
        or native_targets(selected) != targets
    ):
        return 403
    configured_store('WRITER').write(accepted)
    return 204


@csrf_exempt
def live_display_push(request):
    """Producer credentials are purpose-separated. Never acknowledge effects outside latest-state cache."""
    try:
        status = _receive(request)
    except Invalid:
        status = 400
    except Denied:
        status = 403
    except Conflict:
        status = 409
    except (DatabaseError, Unavailable, OSError):
        status = 503
    return HttpResponse(status=status, headers={'Cache-Control': 'private, no-store'})
