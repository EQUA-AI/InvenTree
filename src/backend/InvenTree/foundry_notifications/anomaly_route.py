"""Default-off anomaly route. This guard needs neither a model nor a request body."""

from django.conf import settings
from django.http import JsonResponse

FLAG = 'AIMMS_FOUNDRY_ANOMALY_UPSERT_ENABLED'
SUFFIX = 'anomalies/upsert/'
PATH = f'/api/integrations/foundry/{SUFFIX}'


class DisabledAnomalyUpsertMiddleware:
    """Keep this exact dark URL out of stateful middleware on the default stack."""

    def __init__(self, get_response):
        """Retain the normal stack for enabled and unrelated routes."""
        self.get_response = get_response

    def __call__(self, request):
        """Do not read even the authentication headers of a disabled request."""
        if request.path_info == PATH and getattr(settings, FLAG, False) is not True:
            return JsonResponse(
                {'detail': 'Not found.'},
                status=404,
                headers={'Cache-Control': 'no-store'},
            )
        return self.get_response(request)
