"""REST API for machine health.

Read endpoints are nested under a machine so scope is applied before lookup: the
machine is resolved and authorized first, and every signal, anomaly and snapshot
is filtered by that machine. Source, tag and snapshot lookups remain nested under
the authorized machine; guessing an identifier cannot reach another machine's
telemetry.

Ingestion is separate and authenticated by signature, not by session.
"""

from __future__ import annotations

import json
from uuid import UUID

from django.conf import settings
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import include, path
from django.utils import timezone

from rest_framework.authentication import SessionAuthentication
from rest_framework.response import Response
from rest_framework.views import APIView
from tasks.scope import ScopeError, enforce_machine_scope

import InvenTree.permissions
from assets.activation import live_status
from assets.health_models import (
    ACTIVE_ANOMALY_STATUSES,
    AnomalyStatus,
    HealthSource,
    MachineAnomaly,
    MachineSignalBinding,
    SnapshotReason,
)
from assets.models import AssetMachine
from InvenTree.mixins import ListAPI

from .connectors.webhook import WebhookAuthError, verify_delivery
from .live_display_api import LiveDisplayRead
from .live_display_push import live_display_push
from .mimic_api import StationMimic
from .replay_read_api import ReplayReadView
from .serializers import (
    HealthEvidenceSnapshotSerializer,
    MachineAnomalySerializer,
    MachineHealthSummarySerializer,
    MachineSignalBindingSerializer,
    MachineSignalSerializer,
)
from .services import anomalies as anomaly_services
from .services import snapshots as snapshot_services
from .services.display_time import (
    LIVE_WINDOW_SECONDS,
    display_shift,
    presentation_metadata,
    recorded_telemetry_as_live,
    to_display,
)
from .services.historical import (
    historical_metadata,
    historical_range,
    historical_signal_rows,
    resolve_historical_source,
)
from .services.ingestion import IngestionError, coerce_datetime, ingest_readings
from .services.preliminary import analyze_anomaly
from .services.series import MAX_SERIES_TARGETS, SeriesError, read_series
from .services.summary import health_summary, signal_rows
from .services.trends import TrendError, read_trend, read_trends
from .test_alarm_api import MachineTestAlarm

#: Anomaly lists are bounded; the blade shows the active set, not a history dump.
MAX_ANOMALY_PAGE = 200


def _machine(request, pk):
    """Resolve the machine before anything else is read.

    The parent lookup is explicitly client-scoped (``tasks.scope.
    enforce_machine_scope``) and fails closed: a machine without a client, an
    actor whose scope cannot be resolved, or a scope that does not cover the
    machine all get a 404, so an arbitrary id is never authority and role
    grants alone never substitute for client scope. Denial is a 404 (not 403)
    so the response never discloses whether the machine exists.
    """
    machine = get_object_or_404(AssetMachine, pk=pk)
    try:
        enforce_machine_scope(request.user, machine)
    except ScopeError:
        raise Http404
    return machine


class _MachineHealthView(APIView):
    """Shared permission wiring for machine-scoped health reads."""

    permission_classes = [
        InvenTree.permissions.IsAuthenticatedOrReadScope,
        InvenTree.permissions.RolePermission,
    ]
    role_required = 'work_order'


class MachineHealthSummary(_MachineHealthView):
    """Current condition, freshness, anomaly counts and source status."""

    def get(self, request, pk):
        """Return the machine's health summary."""
        machine = _machine(request, pk)
        data = health_summary(machine)
        result = MachineHealthSummarySerializer(data).data

        if (getattr(settings, 'AIMMS_LIVE_TELEMETRY_SSE_ENABLED', False) is True
                and isinstance(request.successful_authenticator, SessionAuthentication)):
            result['live_display'] = {'client': str(machine.client_id), 'machine': str(machine.pk)}
        return Response(result)


class MachineHealthSignals(_MachineHealthView):
    """Mapped signals with their current values and freshness."""

    def get(self, request, pk):
        """Return every active binding for the machine."""
        machine = _machine(request, pk)
        start = end = None
        historical_source = resolve_historical_source(
            machine, request.query_params.get('history_source')
        )
        if request.query_params.get('from') or request.query_params.get('to'):
            try:
                start = coerce_datetime(request.query_params.get('from'))
                end = coerce_datetime(request.query_params.get('to'))
            except IngestionError as exc:
                return Response(
                    {'code': 'INVALID_WINDOW', 'detail': str(exc)}, status=400
                )
            if end <= start or (end - start).total_seconds() > LIVE_WINDOW_SECONDS:
                return Response(
                    {
                        'code': 'INVALID_WINDOW',
                        'detail': 'The history window must be positive and at most 30 days.',
                    },
                    status=400,
                )
        if historical_source is not None:
            rows, metadata = historical_signal_rows(machine, historical_source)
            return Response({
                **metadata,
                'count': len(rows),
                'results': MachineSignalSerializer(rows, many=True).data,
            })
        rows = signal_rows(machine)
        from machine_health.services.test_alarms import signal_test_alarms

        tests = signal_test_alarms(machine, start=start, end=end)
        for row in rows:
            row['test_alarms'] = tests.get(row['binding_id'], [])
        return Response({
            'recorded_telemetry_as_live': recorded_telemetry_as_live(),
            'count': len(rows),
            'results': MachineSignalSerializer(rows, many=True).data,
        })


class MachineHealthAnomalies(_MachineHealthView):
    """Anomalies for one machine, active by default."""

    def get(self, request, pk):
        """Return the machine's anomalies, filtered by status and severity."""
        machine = _machine(request, pk)

        queryset = (
            MachineAnomaly.objects
            .filter(machine=machine)
            .select_related('source')
            .prefetch_related('bindings')
        )

        status_filter = request.query_params.get('status')
        if status_filter == 'all':
            pass
        elif status_filter:
            if status_filter not in AnomalyStatus.values:
                return Response(
                    {'code': 'INVALID_STATUS', 'detail': 'Unknown anomaly status.'},
                    status=400,
                )
            queryset = queryset.filter(status=status_filter)
        else:
            queryset = queryset.filter(
                status__in=[value.value for value in ACTIVE_ANOMALY_STATUSES]
            )

        severity = request.query_params.get('severity')
        if severity:
            queryset = queryset.filter(severity=severity)

        queryset = queryset[:MAX_ANOMALY_PAGE]
        return Response({
            'recorded_telemetry_as_live': recorded_telemetry_as_live(),
            'count': len(queryset),
            'results': MachineAnomalySerializer(queryset, many=True).data,
        })


class MachineHealthTrend(_MachineHealthView):
    """A bounded historical window for one mapped signal.

    The caller names a *binding*, never an external tag: the tag comes from the
    mapping row, so a client cannot reach an arbitrary point in the source system
    by supplying its name.
    """

    def get(self, request, pk):
        """Read a bounded trend, or say plainly why one is unavailable."""
        machine = _machine(request, pk)

        binding_id = request.query_params.get('binding')
        if not binding_id or not str(binding_id).isdigit():
            return Response(
                {
                    'code': 'BINDING_REQUIRED',
                    'detail': 'A numeric binding id is required.',
                },
                status=400,
            )

        try:
            start = (
                coerce_datetime(request.query_params['from'])
                if request.query_params.get('from')
                else None
            )
            end = (
                coerce_datetime(request.query_params['to'])
                if request.query_params.get('to')
                else None
            )
        except IngestionError as exc:
            return Response({'code': 'INVALID_WINDOW', 'detail': str(exc)}, status=400)

        max_samples = request.query_params.get('max_samples')
        try:
            result = read_trend(
                machine,
                binding_id=int(binding_id),
                start=start,
                end=end,
                max_samples=int(max_samples) if max_samples else None,
            )
        except (TrendError, ValueError) as exc:
            return Response(
                {'code': getattr(exc, 'code', 'TREND_INVALID'), 'detail': str(exc)},
                status=400,
            )

        return Response(result)


class MachineHealthTrends(_MachineHealthView):
    """Bounded historical windows for several of a machine's signals at once.

    The signal table draws a sparkline per bound parameter, which on a pump is
    thirty to seventy of them. Asking per binding made that many federated reads
    of the same window; this asks once. Bindings are still resolved against the
    machine, so an id belonging to another asset is simply absent from the reply.
    """

    #: A page of sparklines, not an export route.
    MAX_BINDINGS = 200

    def get(self, request, pk):
        """Read trends for the named bindings, or say why each is unavailable."""
        machine = _machine(request, pk)

        raw = request.query_params.get('bindings', '')
        parts = [part for part in raw.replace(' ', '').split(',') if part]
        if not parts or not all(part.isdigit() for part in parts):
            return Response(
                {
                    'code': 'BINDINGS_REQUIRED',
                    'detail': 'A comma-separated list of numeric binding ids is required.',
                },
                status=400,
            )
        if len(parts) > self.MAX_BINDINGS:
            return Response(
                {
                    'code': 'TOO_MANY_BINDINGS',
                    'detail': f'At most {self.MAX_BINDINGS} bindings per request.',
                },
                status=400,
            )

        try:
            start = (
                coerce_datetime(request.query_params['from'])
                if request.query_params.get('from')
                else None
            )
            end = (
                coerce_datetime(request.query_params['to'])
                if request.query_params.get('to')
                else None
            )
        except IngestionError as exc:
            return Response({'code': 'INVALID_WINDOW', 'detail': str(exc)}, status=400)

        max_samples = request.query_params.get('max_samples')
        try:
            results = read_trends(
                machine,
                binding_ids=[int(part) for part in parts],
                start=start,
                end=end,
                max_samples=int(max_samples) if max_samples else None,
            )
        except (TrendError, ValueError) as exc:
            return Response(
                {'code': getattr(exc, 'code', 'TREND_INVALID'), 'detail': str(exc)},
                status=400,
            )

        return Response({'results': results})


class MachineHealthSeries(_MachineHealthView):
    """Sampled or complete history for several signals, sized for a chart.

    The Performance blade's read. Where ``trends/`` returns every snapshot in a
    window and so stops at six hours, this returns a fixed number of points
    across a window of up to a day, each one a real snapshot. Targets are named
    as binding ids or as mapped keys; both are resolved within the machine's
    station before any source is asked, so a client cannot read another
    station's telemetry by naming its tag.
    """

    def get(self, request, pk):
        """Read the requested series, or say why the request is invalid."""
        machine = _machine(request, pk)
        historical_source = resolve_historical_source(
            machine, request.query_params.get('history_source')
        )

        raw_ids = request.query_params.get('bindings', '')
        raw_keys = request.query_params.get('keys', '')
        ids = [part for part in raw_ids.replace(' ', '').split(',') if part]
        keys = [part.strip() for part in raw_keys.split(',') if part.strip()]
        if not ids and not keys:
            return Response(
                {
                    'code': 'TARGETS_REQUIRED',
                    'detail': 'Name at least one binding id or mapped key.',
                },
                status=400,
            )
        if not all(part.isdigit() for part in ids):
            return Response(
                {'code': 'BINDINGS_INVALID', 'detail': 'Binding ids must be numeric.'},
                status=400,
            )
        if len(ids) + len(keys) > MAX_SERIES_TARGETS:
            return Response(
                {
                    'code': 'TOO_MANY_TARGETS',
                    'detail': f'At most {MAX_SERIES_TARGETS} signals per request.',
                },
                status=400,
            )

        try:
            start = (
                coerce_datetime(request.query_params['from'])
                if request.query_params.get('from')
                else None
            )
            end = (
                coerce_datetime(request.query_params['to'])
                if request.query_params.get('to')
                else None
            )
        except IngestionError as exc:
            return Response({'code': 'INVALID_WINDOW', 'detail': str(exc)}, status=400)

        try:
            result = read_series(
                machine,
                binding_ids=[int(part) for part in ids],
                keys=keys,
                start=start,
                end=end,
                points=request.query_params.get('points'),
                **(
                    {'historical_source': historical_source}
                    if historical_source is not None
                    else {}
                ),
            )
        except SeriesError as exc:
            return Response({'code': exc.code, 'detail': str(exc)}, status=400)

        return Response(result)


class MachineHealthDataRange(_MachineHealthView):
    """The span of history the machine's source actually holds.

    A range picker offering dates nobody recorded produces an empty chart and no
    explanation for it. This is what bounds the picker, and what the chart
    anchors its default window to - the source stores history at its own
    observation times, which are not "now" and need not be near it.

    Recorded ahead of time by ``discover_data_range``: the container is
    partitioned per station-hour with cross-partition queries disabled, so the
    edges can only be found by probing buckets, which is far too slow to do on a
    page load.
    """

    def get(self, request, pk):
        """Return the station's recorded data range, or say there is none."""
        machine = _machine(request, pk)
        historical_source = resolve_historical_source(
            machine, request.query_params.get('history_source')
        )
        if historical_source is not None:
            span = historical_range(machine, historical_source)
            return Response({
                **historical_metadata(machine, historical_source),
                'available': span is not None,
                **(
                    {'from': span[0].isoformat(), 'to': span[1].isoformat()}
                    if span
                    else {'reason': 'NOT_DISCOVERED'}
                ),
            })
        station = machine if machine.asset_type == 'pumphouse' else machine.parent
        status = live_status(station) if station is not None else None
        source_id = (status or {}).get('source', {}) or {}

        if station is None or not source_id.get('pk'):
            return Response({
                **presentation_metadata(timezone.timedelta(0)),
                'available': False,
                'reason': 'NO_SOURCE',
            })

        source = HealthSource.objects.filter(pk=source_id['pk']).first()
        recorded = ((source.config or {}).get('data_ranges') or {}).get(
            str(station.source_entity_uuid)
        )
        if not recorded:
            return Response({
                **presentation_metadata(timezone.timedelta(0)),
                'available': False,
                'reason': 'NOT_DISCOVERED',
                'detail': 'The span of history for this station has not been recorded yet.',
            })

        # Offered in the clock the dashboard shows, so the picker spans the last
        # ten days rather than a fortnight in 2025 that a user has no reason to
        # guess at. The plant's own edges are returned alongside, because an
        # engineer matching a trace to a logbook needs the real ones.
        shift = display_shift(station, source)
        start = timezone.datetime.fromisoformat(recorded['from'])
        end = timezone.datetime.fromisoformat(recorded['to'])
        if recorded_telemetry_as_live():
            start = max(start, end - timezone.timedelta(seconds=LIVE_WINDOW_SECONDS))

        return Response({
            'available': True,
            'from': to_display(start, shift).isoformat(),
            'to': to_display(end, shift).isoformat(),
            'source_from': recorded['from'],
            'source_to': recorded['to'],
            **presentation_metadata(shift),
            'hours_with_data': recorded.get('hours_with_data'),
            'hours_probed': recorded.get('hours_probed'),
            'discovered_at': recorded.get('discovered_at'),
            'source_id': source.pk,
            'source_name': source.name,
        })


class MachineHealthSnapshots(_MachineHealthView):
    """Evidence snapshots captured for one machine."""

    def get(self, request, pk):
        """Return recent snapshots, or an exact ``snapshot`` UUID citation."""
        machine = _machine(request, pk)
        snapshot_id = request.query_params.get('snapshot')
        if snapshot_id is not None:
            try:
                snapshot_id = UUID(snapshot_id)
            except (ValueError, AttributeError):
                raise Http404 from None
        snapshots = snapshot_services.snapshots_for_machine(
            machine, snapshot_id=snapshot_id
        )
        if snapshot_id is not None and not snapshots:
            raise Http404
        return Response({
            'count': len(snapshots),
            'results': HealthEvidenceSnapshotSerializer(snapshots, many=True).data,
        })


class MachineAnomalyAcknowledge(APIView):
    """Record that a human has seen an anomaly.

    Acknowledging is not resolving, and it satisfies no safety gate: it changes
    the anomaly's status and nothing else about the machine or its repairs.
    """

    permission_classes = [
        InvenTree.permissions.IsAuthenticatedOrReadScope,
        InvenTree.permissions.RolePermission,
    ]
    role_required = 'work_order.change'

    def post(self, request, pk, anomaly_pk):
        """Acknowledge one anomaly belonging to this machine."""
        machine = _machine(request, pk)
        anomaly = get_object_or_404(MachineAnomaly, pk=anomaly_pk, machine=machine)

        try:
            anomaly = anomaly_services.acknowledge_anomaly(
                anomaly.pk, actor=request.user, note=request.data.get('note', '')
            )
        except anomaly_services.AnomalyError as exc:
            return Response({'code': exc.code, 'detail': str(exc)}, status=400)

        return Response(MachineAnomalySerializer(anomaly).data)


class MachineAnomalyDismiss(APIView):
    """Dismiss an anomaly as not worth acting on, with a reason.

    For the alarm that is wrong rather than the machine. It leaves the active
    list and closes by itself when the reading recovers; it is not a permanent
    silence, and it satisfies no safety gate.
    """

    permission_classes = [
        InvenTree.permissions.IsAuthenticatedOrReadScope,
        InvenTree.permissions.RolePermission,
    ]
    role_required = 'work_order.change'

    def post(self, request, pk, anomaly_pk):
        """Dismiss one anomaly belonging to this machine."""
        machine = _machine(request, pk)
        anomaly = get_object_or_404(MachineAnomaly, pk=anomaly_pk, machine=machine)

        try:
            anomaly = anomaly_services.dismiss_anomaly(
                anomaly.pk, actor=request.user, note=request.data.get('note', '')
            )
        except anomaly_services.AnomalyError as exc:
            return Response({'code': exc.code, 'detail': str(exc)}, status=400)

        return Response(MachineAnomalySerializer(anomaly).data)


class MachineAnomalyEvidence(APIView):
    """Capture immutable evidence for the signals behind an anomaly."""

    permission_classes = [
        InvenTree.permissions.IsAuthenticatedOrReadScope,
        InvenTree.permissions.RolePermission,
    ]
    role_required = 'work_order.change'

    def post(self, request, pk, anomaly_pk):
        """Snapshot each implicated signal and return the citations."""
        machine = _machine(request, pk)
        anomaly = get_object_or_404(MachineAnomaly, pk=anomaly_pk, machine=machine)

        reason = request.data.get('reason') or SnapshotReason.ANOMALY_REPAIR
        try:
            snapshots = snapshot_services.capture_anomaly_evidence(
                anomaly, reason=reason, actor=request.user
            )
        except snapshot_services.SnapshotError as exc:
            return Response({'code': exc.code, 'detail': str(exc)}, status=400)

        return Response(
            {
                'count': len(snapshots),
                'results': HealthEvidenceSnapshotSerializer(snapshots, many=True).data,
            },
            status=201,
        )


class MachineAnomalyPreliminaryAnalysis(APIView):
    """Produce an evidence-cited preliminary result for one anomaly.

    Preliminary, always: the response restates measurements with their citations
    and is never a verified diagnosis. It is generated on request rather than
    automatically, so an operator chooses when to spend the analysis and knows
    exactly which instant it describes.
    """

    permission_classes = [
        InvenTree.permissions.IsAuthenticatedOrReadScope,
        InvenTree.permissions.RolePermission,
    ]
    role_required = 'work_order.change'

    def post(self, request, pk, anomaly_pk):
        """Analyze the anomaly's current evidence and return the result."""
        machine = _machine(request, pk)
        anomaly = get_object_or_404(MachineAnomaly, pk=anomaly_pk, machine=machine)

        result = analyze_anomaly(anomaly, actor=request.user)
        return Response({'anomaly': anomaly.pk, 'preliminary_results': result})


class MachineSignalBindingList(ListAPI):
    """Administrative view of tag mappings.

    Separated from the operator surfaces above: reading a machine's condition and
    configuring where that condition comes from are different authorities.
    """

    serializer_class = MachineSignalBindingSerializer
    permission_classes = [
        InvenTree.permissions.IsAuthenticatedOrReadScope,
        InvenTree.permissions.RolePermission,
    ]
    role_required = 'admin'

    def get_queryset(self):
        """Return bindings, optionally filtered to one machine or source."""
        queryset = MachineSignalBinding.objects.select_related('source', 'machine')
        machine = self.request.query_params.get('machine')
        source = self.request.query_params.get('source')
        if machine:
            queryset = queryset.filter(machine_id=machine)
        if source:
            queryset = queryset.filter(source_id=source)
        return queryset.order_by('machine__name', 'display_name')


class HealthWebhookIngest(APIView):
    """Accept a signed batch of readings or alarms from an external gateway.

    Authenticated by HMAC signature over the raw body, not by session: the caller
    is a machine, not a user. Permission classes are intentionally empty because
    :func:`verify_delivery` is the authentication boundary, and it fails closed on
    a missing secret, a bad signature, a stale timestamp or a repeated delivery.
    """

    permission_classes = []
    authentication_classes = []

    def post(self, request, source_id):
        """Verify the delivery, then ingest its readings and alarms."""
        source = get_object_or_404(HealthSource, pk=source_id, active=True)

        try:
            verify_delivery(source, request.META, request.body)
        except WebhookAuthError as exc:
            # Deliberately terse: a probing caller learns only that it failed.
            return Response({'code': exc.code, 'detail': str(exc)}, status=401)

        try:
            payload = json.loads(request.body or b'{}')
        except json.JSONDecodeError:
            return Response(
                {'code': 'MALFORMED_BODY', 'detail': 'Body is not valid JSON.'},
                status=400,
            )

        try:
            result = ingest_readings(source, payload.get('readings') or [])
        except IngestionError as exc:
            return Response({'code': exc.code, 'detail': str(exc)}, status=400)

        alarms_recorded = self._ingest_alarms(source, payload.get('alarms') or [])

        # Threshold rules run after the batch lands so one evaluation sees the
        # whole update rather than firing per reading.
        for machine_id in result.machine_ids:
            machine = AssetMachine.objects.filter(pk=machine_id).first()
            if machine is not None:
                anomaly_services.evaluate_thresholds(machine)

        response = result.as_dict()
        response['alarms_recorded'] = alarms_recorded
        return Response(response, status=202)

    @staticmethod
    def _ingest_alarms(source, alarms) -> int:
        """Record source-declared alarms against their mapped machines."""
        if not isinstance(alarms, list):
            raise IngestionError('alarms must be a list.')

        recorded = 0
        for entry in alarms[:100]:
            if not isinstance(entry, dict):
                continue

            binding = (
                MachineSignalBinding.objects
                .select_related('machine')
                .filter(source=source, external_key=entry.get('external_key') or '')
                .first()
            )
            machine = binding.machine if binding else None
            if machine is None:
                # An alarm about a tag this deployment has not mapped is dropped:
                # the source may not invent machines.
                continue

            observed_at = entry.get('observed_at')
            if observed_at:
                observed_at = coerce_datetime(observed_at)

            try:
                anomaly_services.ingest_source_alarm(
                    machine=machine,
                    source=source,
                    alarm_code=str(entry.get('alarm_code') or '')[:64],
                    title=str(entry.get('title') or 'Source alarm')[:255],
                    severity=entry.get('severity') or 'warning',
                    observed_at=observed_at,
                    external_id=str(entry.get('external_id') or '')[:128],
                    external_key=str(entry.get('external_key') or '')[:255],
                    evidence_summary=str(entry.get('message') or '')[:2000],
                    metrics=entry.get('metrics')
                    if isinstance(entry.get('metrics'), dict)
                    else {},
                )
            except anomaly_services.AnomalyError:
                continue
            recorded += 1

        return recorded


machine_health_api_urls = [
    path('live/latest/', live_display_push, name='machine-health-live-push'),
    path('station/<int:pk>/mimic/', StationMimic.as_view(), name='station-mimic'),
    path(
        'machines/<int:pk>/health/',
        include([
            path('', MachineHealthSummary.as_view(), name='machine-health-summary'),
            path('snapshot/', LiveDisplayRead.as_view(), name='machine-health-live-snapshot'),
            path('stream/', LiveDisplayRead.as_view(stream=True), name='machine-health-live-stream'),
            path(
                'recorded-replay/',
                ReplayReadView.as_view(),
                name='machine-health-recorded-replay',
            ),
            path('test-alarm/', MachineTestAlarm.as_view(), name='machine-test-alarm'),
            path(
                'signals/',
                MachineHealthSignals.as_view(),
                name='machine-health-signals',
            ),
            path(
                'anomalies/',
                MachineHealthAnomalies.as_view(),
                name='machine-health-anomalies',
            ),
            path(
                'anomalies/<int:anomaly_pk>/acknowledge/',
                MachineAnomalyAcknowledge.as_view(),
                name='machine-health-anomaly-acknowledge',
            ),
            path(
                'anomalies/<int:anomaly_pk>/dismiss/',
                MachineAnomalyDismiss.as_view(),
                name='machine-health-anomaly-dismiss',
            ),
            path(
                'anomalies/<int:anomaly_pk>/evidence/',
                MachineAnomalyEvidence.as_view(),
                name='machine-health-anomaly-evidence',
            ),
            path(
                'anomalies/<int:anomaly_pk>/preliminary-analysis/',
                MachineAnomalyPreliminaryAnalysis.as_view(),
                name='machine-health-anomaly-preliminary-analysis',
            ),
            path(
                'data-range/',
                MachineHealthDataRange.as_view(),
                name='machine-health-data-range',
            ),
            path('trend/', MachineHealthTrend.as_view(), name='machine-health-trend'),
            path(
                'trends/', MachineHealthTrends.as_view(), name='machine-health-trends'
            ),
            path(
                'series/', MachineHealthSeries.as_view(), name='machine-health-series'
            ),
            path(
                'snapshots/',
                MachineHealthSnapshots.as_view(),
                name='machine-health-snapshots',
            ),
        ]),
    ),
    path(
        'bindings/',
        MachineSignalBindingList.as_view(),
        name='machine-health-binding-list',
    ),
    path(
        'ingest/<int:source_id>/',
        HealthWebhookIngest.as_view(),
        name='machine-health-ingest',
    ),
]
