"""Read pumphouse telemetry from Palantir Foundry Ontology & Time Series v2.

This adapter reads and nothing else. Read-only is enforced at two boundaries:
this module exposes no write or Action call, and the OAuth client-credentials
grant requests only ``api:ontologies-read api:use-ontologies-read`` against the
read-only ``aimmsMachine`` -> ``AimmsMachineSensor`` Ontology graph and its
linked Time Series Syncs.

Every external signal key resolves through the station's ``aimmsMachine``
objects in the Foundry Ontology to its ``AimmsMachineSensor`` object
(``bindingKey``) and its mixed numeric/categorical Time Series Property
(``timeSeriesId``). Failures are collapsed into :data:`ERROR_CODES` so tokens,
hostnames and provider details never leak into logs or database rows.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from django.db import transaction

from assets.health_models import SignalQuality
from machine_health.connectors.base import (
    HealthConnector,
    Reading,
    SampledWindow,
    bounded_window,
    register,
    slot_edges,
)
from machine_health.connectors.cosmos_pumphouse import (
    DEFAULT_REQUEST_SECONDS,
    ERROR_CODES,
    CosmosConfigError,
    PollBudgetError,
    _classify,
    bucket_of,
    to_epoch_ms,
)
from machine_health.connectors.pumphouse_payload import in_batches

logger = logging.getLogger('inventree')

#: Default Foundry ontology API name and machine key prefix for Cedar Creek dev.
DEFAULT_FOUNDRY_HOST = 'https://equaai.palantirfoundry.com'
DEFAULT_ONTOLOGY_API_NAME = 'ontology-6789446c-df42-4425-9c4f-cd31b4f84c54'
DEFAULT_MACHINE_KEY_PREFIX = 'aimms:epconchat-dev:machine:'
DEFAULT_SENSOR_LINK_API_NAME = 'aimmsMachineSensors'
DEFAULT_SENSOR_OBJECT_TYPE = 'AimmsMachineSensor'
DEFAULT_TSP_API_NAME = 'timeSeriesId'
DEFAULT_OAUTH_SCOPES = 'api:ontologies-read api:use-ontologies-read'

#: Foundry categorical status values mapped back to AIMMS canonical plant codes
#: so mimic status colors and trend plottable values match Cosmos verbatim.
_FOUNDRY_STATUS_TO_CODE = {'Idle': 'I', 'Running': 'R'}

#: Maximum chunk length for a single ``streamPoints`` call (6 hours = ~4,320 pts).
MAX_STREAM_CHUNK_SECONDS = 6 * 3600

#: Windows up to 24 hours are fetched in <= 4 six-hour ``streamPoints`` chunks
#: and slotted in memory (exact first-in-slot, zero missed short gaps).
CHUNKED_SAMPLE_MAX_SECONDS = 24 * 3600

#: Probe width per slot for multi-day windows (> 24 hours) where PH_3 writes
#: every 5 seconds. Sixty seconds returns up to 12 points (< 1 KB) per probe.
SLOT_PROBE_SECONDS = 60

#: Bounded concurrency for Foundry Time Series v2 reads.
STREAM_WORKERS = 12
SLOT_WORKERS = 16

#: Refresh the cached OAuth token this many seconds before expiry.
TOKEN_REFRESH_MARGIN_SECONDS = 60

#: Cache sensor discovery metadata briefly per station to avoid re-listing
#: Ontology links on every chart pan/zoom.
SENSOR_CATALOG_TTL_SECONDS = 300

#: Read-only OAuth2 client-credentials cache (process-wide, never persisted).
_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}

#: Per-station sensor catalog cache keyed by (host, ontology, station_uuid).
_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE: dict[tuple[str, str, str], tuple[dict[str, dict], float]] = {}


class FoundryConfigError(CosmosConfigError):
    """Source or environment configuration is invalid for Foundry reads."""


class FoundryHTTPError(Exception):
    """Sanitized wrapper carrying only an HTTP status code for classification."""

    def __init__(self, status_code: int):
        """Carry only the HTTP status code, never response text or URLs."""
        super().__init__(f'Foundry HTTP {status_code}')
        self.status_code = int(status_code)


def _clear_caches() -> None:
    """Clear in-process token and sensor caches (used by tests)."""
    with _TOKEN_LOCK:
        _TOKEN_CACHE.clear()
    with _CATALOG_LOCK:
        _CATALOG_CACHE.clear()


def _parse_iso_utc(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp string into an aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_z(moment: datetime) -> str:
    """Format an aware datetime as RFC3339 UTC with trailing ``Z``."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _normalize_quality(raw_quality) -> str:
    """Map Foundry sensor quality strings to AIMMS ``SignalQuality`` values."""
    text = str(raw_quality or '').strip().lower()
    if text == 'good':
        return SignalQuality.GOOD
    if text == 'uncertain':
        return SignalQuality.UNCERTAIN
    if text == 'bad':
        return SignalQuality.BAD
    return SignalQuality.GOOD


def _normalize_value(value, *, is_categorical: bool):
    """Normalize one Foundry numeric or categorical value for AIMMS consumers."""
    if value is None:
        return None
    if is_categorical:
        text = str(value).strip()
        if not text:
            return None
        return _FOUNDRY_STATUS_TO_CODE.get(text, text)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _http_json(
    url: str,
    *,
    method: str = 'GET',
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_REQUEST_SECONDS,
) -> dict:
    """Issue one HTTPS request and parse its JSON response body."""
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise FoundryHTTPError(exc.code) from None
    except TimeoutError:
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError('Foundry request timed out') from None
        raise OSError('Foundry transport error') from None
    return json.loads(raw.decode('utf-8')) if raw else {}


@register
class FoundryPumphouseConnector(HealthConnector):
    """Read-only adapter over Foundry ``aimmsMachine`` -> ``AimmsMachineSensor``."""

    key = 'foundry_pumphouse'

    def __init__(self, source, *, station_uuid=None, deadline=None):
        """Bind to a configured HealthSource; no network call until read."""
        super().__init__(source)
        self._station_uuid = station_uuid
        self.deadline = deadline
        self.last_error_code = ''
        self.applied_machine_ids: set[int] = set()

    # ------------------------------------------------------------------
    # Configuration (non-secret from HealthSource.config, creds from env)
    # ------------------------------------------------------------------

    @property
    def config(self) -> dict:
        """Non-secret connector settings from the source."""
        return self.source.config or {}

    @property
    def host(self) -> str:
        """Validated HTTPS Foundry origin URL."""
        raw = str(
            self.config.get('foundry_host')
            or os.environ.get('AIMMS_PALANTIR_HOSTNAME')
            or DEFAULT_FOUNDRY_HOST
        ).strip()
        if not raw:
            raise FoundryConfigError('Foundry host is not configured.')
        if not raw.startswith('https://'):
            if '://' in raw:
                raise FoundryConfigError('Foundry host must use https://.')
            raw = f'https://{raw}'
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme != 'https' or not parsed.netloc:
            raise FoundryConfigError('Foundry host is not a valid HTTPS URL.')
        return f'https://{parsed.netloc}'

    @property
    def ontology(self) -> str:
        """Foundry Ontology API name."""
        value = str(
            self.config.get('foundry_ontology') or DEFAULT_ONTOLOGY_API_NAME
        ).strip()
        if not value:
            raise FoundryConfigError('Foundry ontology API name is missing.')
        return value

    @property
    def machine_key_prefix(self) -> str:
        """Prefix turning an AIMMS machine PK into a Foundry ``machineKey``."""
        return str(
            self.config.get('machine_key_prefix') or DEFAULT_MACHINE_KEY_PREFIX
        ).strip()

    @property
    def stations(self) -> list[str]:
        """Station UUIDs this source covers."""
        configured = self.config.get('stations') or []
        if isinstance(configured, str):
            configured = [configured]
        return [str(s).strip() for s in configured if str(s).strip()]

    @property
    def station(self) -> str:
        """Single station UUID this connector instance reads."""
        stations = self.stations
        if self._station_uuid is not None:
            if self._station_uuid not in stations:
                raise FoundryConfigError('Station is not configured for this source.')
            return self._station_uuid
        if len(stations) == 1:
            return stations[0]
        if not stations:
            raise FoundryConfigError('No station is configured for this source.')
        raise FoundryConfigError(
            'Multiple stations configured on source without explicit station_uuid.'
        )

    def request_timeout(self) -> float:
        """Per-request timeout bounded by ``self.deadline`` when set."""
        configured = self.config.get('request_timeout_seconds')
        try:
            base = float(configured) if configured is not None else 15.0
        except (TypeError, ValueError):
            base = 15.0
        base = max(1.0, min(base, 60.0))
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise PollBudgetError('Foundry read budget exhausted.')
            return max(0.5, min(base, remaining))
        return base

    def _check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise PollBudgetError('Foundry read budget exhausted.')

    # ------------------------------------------------------------------
    # OAuth2 client-credentials (read-only scopes only)
    # ------------------------------------------------------------------

    def _access_token(self) -> str:
        """Mint or reuse a cached read-only Foundry bearer token."""
        client_id = (os.environ.get('AIMMS_PALANTIR_CLIENT_ID') or '').strip()
        client_secret = (os.environ.get('AIMMS_PALANTIR_CLIENT_SECRET') or '').strip()
        if not client_id or not client_secret:
            raise FoundryConfigError(
                'AIMMS_PALANTIR_CLIENT_ID / AIMMS_PALANTIR_CLIENT_SECRET not set.'
            )

        host = self.host
        cache_key = (host, client_id)
        now = time.monotonic()
        with _TOKEN_LOCK:
            cached = _TOKEN_CACHE.get(cache_key)
            if cached and cached[1] > now + TOKEN_REFRESH_MARGIN_SECONDS:
                return cached[0]

        body = urllib.parse.urlencode({
            'grant_type': 'client_credentials',
            'client_id': client_id,
            'client_secret': client_secret,
            'scope': DEFAULT_OAUTH_SCOPES,
        }).encode('utf-8')
        data = _http_json(
            f'{host}/multipass/api/oauth2/token',
            method='POST',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            body=body,
            timeout=self.request_timeout(),
        )
        token = data.get('access_token')
        if not token or not isinstance(token, str):
            raise FoundryHTTPError(401)
        expires_in = float(data.get('expires_in') or 300)
        with _TOKEN_LOCK:
            _TOKEN_CACHE[cache_key] = (token, time.monotonic() + expires_in)
        return token

    def _headers(self) -> dict[str, str]:
        return {
            'Authorization': f'Bearer {self._access_token()}',
            'Content-Type': 'application/json',
        }

    # ------------------------------------------------------------------
    # Ontology discovery: aimmsMachine -> aimmsMachineSensors
    # ------------------------------------------------------------------

    def _station_machine_keys(self) -> list[str]:
        """Resolve Foundry ``machineKey`` values for the station and its bays."""
        from assets.models import AssetMachine

        station_uuid = self.station
        station_qs = AssetMachine.objects.filter(
            source_entity_uuid=station_uuid, asset_type='pumphouse', active=True
        )
        if self.source.client_id is not None:
            station_qs = station_qs.filter(client_id=self.source.client_id)
        station = station_qs.first()
        if station is None:
            raise FoundryConfigError('Registered pumphouse station not found.')

        pks = [station.pk]
        pks.extend(
            AssetMachine.objects
            .filter(parent=station, client_id=station.client_id, active=True)
            .order_by('pk')
            .values_list('pk', flat=True)
        )
        prefix = self.machine_key_prefix
        return [f'{prefix}{pk}' for pk in pks]

    def _fetch_machine_sensors(self, machine_key: str) -> list[dict]:
        """Page all linked ``AimmsMachineSensor`` objects for one ``aimmsMachine``."""
        host = self.host
        ontology = urllib.parse.quote(self.ontology, safe='')
        q_mkey = urllib.parse.quote(machine_key, safe='')
        link = urllib.parse.quote(DEFAULT_SENSOR_LINK_API_NAME, safe='')
        headers = self._headers()

        sensors: list[dict] = []
        page_token: str | None = None
        while True:
            self._check_deadline()
            qs = '?pageSize=200'
            if page_token:
                qs += f'&pageToken={urllib.parse.quote(page_token, safe="")}'
            url = (
                f'{host}/api/v2/ontologies/{ontology}/objects/aimmsMachine/'
                f'{q_mkey}/links/{link}{qs}'
            )
            payload = _http_json(url, headers=headers, timeout=self.request_timeout())
            sensors.extend(payload.get('data') or [])
            page_token = payload.get('nextPageToken')
            if not page_token:
                break
        return sensors

    def _sensor_catalog(self, *, refresh: bool = False) -> dict[str, dict]:
        """Return ``{external_key: sensor_obj}`` for the station's machines."""
        host = self.host
        ontology = self.ontology
        station_uuid = self.station
        cache_key = (host, ontology, station_uuid)
        now = time.monotonic()

        if not refresh:
            with _CATALOG_LOCK:
                entry = _CATALOG_CACHE.get(cache_key)
                if entry and entry[1] > now:
                    return entry[0]

        machine_keys = self._station_machine_keys()
        catalog: dict[str, dict] = {}
        with ThreadPoolExecutor(
            max_workers=min(STREAM_WORKERS, max(1, len(machine_keys)))
        ) as pool:
            for machine_sensors in pool.map(self._fetch_machine_sensors, machine_keys):
                for sensor in machine_sensors:
                    ext_key = sensor.get('externalKey')
                    bkey = sensor.get('bindingKey')
                    if ext_key and bkey:
                        catalog[str(ext_key)] = sensor

        with _CATALOG_LOCK:
            _CATALOG_CACHE[cache_key] = (
                catalog,
                time.monotonic() + SENSOR_CATALOG_TTL_SECONDS,
            )
        return catalog

    # ------------------------------------------------------------------
    # Time Series v2 point reads
    # ------------------------------------------------------------------

    def _stream_points(
        self, sensor: dict, start: datetime, end: datetime
    ) -> list[Reading]:
        """Read Time Series v2 ``streamPoints`` for one sensor over ``[start, end)``."""
        self._check_deadline()
        host = self.host
        ontology = urllib.parse.quote(self.ontology, safe='')
        q_pk = urllib.parse.quote(str(sensor['bindingKey']), safe='')
        obj_type = urllib.parse.quote(DEFAULT_SENSOR_OBJECT_TYPE, safe='')
        tsp = urllib.parse.quote(DEFAULT_TSP_API_NAME, safe='')
        ext_key = str(sensor['externalKey'])
        is_cat = bool(sensor.get('isCategorical'))

        url = (
            f'{host}/api/v2/ontologies/{ontology}/objects/{obj_type}/'
            f'{q_pk}/timeseries/{tsp}/streamPoints'
        )
        body = json.dumps({
            'range': {
                'type': 'absolute',
                'startTime': _format_iso_z(start),
                'endTime': _format_iso_z(end),
            }
        }).encode('utf-8')
        payload = _http_json(
            url,
            method='POST',
            headers=self._headers(),
            body=body,
            timeout=self.request_timeout(),
        )
        readings: list[Reading] = []
        for point in payload.get('data') or []:
            ts = _parse_iso_utc(point.get('time'))
            val = _normalize_value(point.get('value'), is_categorical=is_cat)
            if ts is None or val is None:
                continue
            readings.append(
                Reading(
                    external_key=ext_key,
                    value=val,
                    observed_at=ts,
                    quality=SignalQuality.GOOD,
                    sequence=to_epoch_ms(ts),
                )
            )
        readings.sort(key=lambda r: r.observed_at)
        return readings

    def _read_sensor_chunked(
        self, sensor: dict, start: datetime, end: datetime, *, max_samples: int | None
    ) -> list[Reading]:
        """Read ``[start, end)`` in <= 6-hour ``streamPoints`` chunks."""
        chunks: list[tuple[datetime, datetime]] = []
        cursor = start
        step = timedelta(seconds=MAX_STREAM_CHUNK_SECONDS)
        while cursor < end:
            nxt = min(cursor + step, end)
            chunks.append((cursor, nxt))
            cursor = nxt

        if len(chunks) == 1:
            pts = self._stream_points(sensor, chunks[0][0], chunks[0][1])
        else:
            pts = []
            with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
                for chunk_pts in pool.map(
                    lambda c: self._stream_points(sensor, c[0], c[1]), chunks
                ):
                    pts.extend(chunk_pts)
            pts.sort(key=lambda r: r.observed_at)

        if max_samples is not None and len(pts) > max_samples:
            pts = pts[:max_samples]
        return pts

    # ------------------------------------------------------------------
    # HealthConnector interface
    # ------------------------------------------------------------------

    def check(self) -> tuple[bool, str]:
        """Verify OAuth authentication and Ontology sensor reachability."""
        try:
            catalog = self._sensor_catalog(refresh=True)
            if not catalog:
                return False, 'NOT_FOUND'
            return True, 'OK'
        except Exception as exc:
            code = _classify(exc)
            return False, code if code in ERROR_CODES else 'NETWORK'

    def _sensor_to_latest_reading(self, sensor: dict) -> Reading | None:
        """Convert one ``AimmsMachineSensor`` Ontology object to its latest Reading."""
        ext_key = sensor.get('externalKey')
        obs_ms = sensor.get('latestObservedMs')
        if not ext_key or obs_ms is None:
            return None
        try:
            obs_int = int(obs_ms)
        except (TypeError, ValueError):
            return None
        is_cat = bool(sensor.get('isCategorical'))
        raw_val = (
            sensor.get('latestTextValue')
            if is_cat
            else sensor.get('latestNumericValue')
        )
        value = _normalize_value(raw_val, is_categorical=is_cat)
        if value is None:
            return None
        observed_at = datetime.fromtimestamp(obs_int / 1000.0, tz=timezone.utc)
        quality = _normalize_quality(sensor.get('latestQuality'))
        return Reading(
            external_key=str(ext_key),
            value=value,
            observed_at=observed_at,
            quality=quality,
            sequence=obs_int,
        )

    def read_latest(self, external_keys) -> list[Reading]:
        """Return latest Foundry sensor observations for the requested keys."""
        wanted = {str(k) for k in external_keys}
        if not wanted:
            return []
        catalog = self._sensor_catalog(refresh=True)
        readings: list[Reading] = []
        for key in sorted(wanted):
            sensor = catalog.get(key)
            if sensor is None:
                continue
            reading = self._sensor_to_latest_reading(sensor)
            if reading is not None:
                readings.append(reading)
        return readings

    def read_window(self, external_key: str, start, end, *, max_samples=None):
        """Return bounded historical readings for one signal."""
        return self.read_windows([external_key], start, end, max_samples=max_samples)[
            str(external_key)
        ]

    def read_windows(self, external_keys, start, end, *, max_samples=None):
        """Return bounded historical readings for several signals concurrently."""
        keys = [str(k) for k in external_keys]
        if not keys:
            return {}
        start, end, samples = bounded_window(start, end, max_samples=max_samples)
        catalog = self._sensor_catalog(refresh=False)
        results: dict[str, list[Reading]] = {key: [] for key in keys}

        matched = [(key, catalog[key]) for key in keys if key in catalog]
        if not matched:
            return results

        with ThreadPoolExecutor(max_workers=min(STREAM_WORKERS, len(matched))) as pool:
            futures = {
                pool.submit(
                    self._read_sensor_chunked, sensor, start, end, max_samples=samples
                ): key
                for key, sensor in matched
            }
            for fut, key in futures.items():
                results[key] = fut.result()
        return results

    def sample_windows(self, external_keys, start, end, *, slots: int) -> SampledWindow:
        """Return at most one real observation per slot across ``[start, end)``.

        * Windows ``<= 24h``: fetch ``<= 4`` six-hour ``streamPoints`` chunks
          per sensor concurrently and select the first real reading in each slot.
        * Windows ``> 24h`` (e.g. 7d / 30d): probe bounded 60-second slices at
          each slot start concurrently so multi-week charts stay fast and small.
        """
        keys = [str(k) for k in external_keys]
        if not keys or slots < 1:
            return SampledWindow({key: [] for key in keys}, documents_read=0, slots=0)

        edges = slot_edges(start, end, slots)
        catalog = self._sensor_catalog(refresh=False)
        matched = [(key, catalog[key]) for key in keys if key in catalog]
        sampled: dict[str, list[Reading]] = {key: [] for key in keys}
        if not matched:
            return SampledWindow(sampled, documents_read=0, slots=len(edges))

        span = (end - start).total_seconds()
        stamps: set[datetime] = set()

        if span <= CHUNKED_SAMPLE_MAX_SECONDS:
            with ThreadPoolExecutor(
                max_workers=min(STREAM_WORKERS, len(matched))
            ) as pool:
                futures = {
                    pool.submit(
                        self._read_sensor_chunked, sensor, start, end, max_samples=None
                    ): key
                    for key, sensor in matched
                }
                for fut, key in futures.items():
                    ordered = fut.result()
                    chosen: list[Reading] = []
                    idx = 0
                    for slot_start, slot_end in edges:
                        while (
                            idx < len(ordered) and ordered[idx].observed_at < slot_start
                        ):
                            idx += 1
                        if idx < len(ordered) and ordered[idx].observed_at < slot_end:
                            chosen.append(ordered[idx])
                            stamps.add(ordered[idx].observed_at)
                    sampled[key] = chosen
            return SampledWindow(sampled, documents_read=len(stamps), slots=len(edges))

        # Multi-day window (> 24h): probe a bounded slice at each slot start.
        # Bound total probes per request so wide multi-signal calls stay inside
        # the browser/API deadline without tripping Foundry rate limits.
        max_total_probes = 480
        effective_slots = max(1, min(len(edges), max_total_probes // len(matched)))
        probe_edges = (
            edges
            if effective_slots == len(edges)
            else slot_edges(start, end, effective_slots)
        )
        probe_width = timedelta(seconds=SLOT_PROBE_SECONDS)

        def _probe_one(task):
            key, sensor, slot_start, slot_end = task
            probe_end = min(slot_end, slot_start + probe_width)
            pts = self._stream_points(sensor, slot_start, probe_end)
            return key, (pts[0] if pts else None)

        tasks = [
            (key, sensor, slot_start, slot_end)
            for key, sensor in matched
            for slot_start, slot_end in probe_edges
        ]
        by_key: dict[str, list[Reading]] = {key: [] for key in keys}
        with ThreadPoolExecutor(max_workers=min(SLOT_WORKERS, len(tasks))) as pool:
            for key, reading in pool.map(_probe_one, tasks):
                if reading is not None:
                    by_key[key].append(reading)
                    stamps.add(reading.observed_at)

        for key in keys:
            by_key[key].sort(key=lambda r: r.observed_at)
        return SampledWindow(by_key, documents_read=len(stamps), slots=len(probe_edges))

    # ------------------------------------------------------------------
    # Scheduled polling / state refresh (assets.tasks)
    # ------------------------------------------------------------------

    def ingest(self, checkpoint, *, now=None, max_documents=None):
        """Ingest the latest Foundry sensor snapshot for this station atomically."""
        from machine_health.services.ingestion import ingest_readings

        self.last_error_code = ''
        self.applied_machine_ids = set()
        if (
            checkpoint.source_id != self.source.pk
            or not checkpoint.active
            or checkpoint.station_uuid not in self.stations
            or not checkpoint.station_id
            or checkpoint.station.asset_type != 'pumphouse'
            or not checkpoint.station.active
            or self.source.client_id is None
            or self.source.client_id != checkpoint.station.client_id
            or str(checkpoint.station.source_entity_uuid) != checkpoint.station_uuid
        ):
            raise FoundryConfigError(
                'Checkpoint requires matching registered station ownership.'
            )

        catalog = self._sensor_catalog(refresh=True)
        readings: list[Reading] = []
        max_obs_ms = 0
        for sensor in catalog.values():
            reading = self._sensor_to_latest_reading(sensor)
            if reading is not None:
                readings.append(reading)
                if reading.sequence and reading.sequence > max_obs_ms:
                    max_obs_ms = reading.sequence

        if not readings:
            return 0, 0

        applied = 0
        touched: set[int] = set()
        with transaction.atomic():
            for batch in in_batches(readings):
                res = ingest_readings(
                    self.source,
                    [r.as_dict() for r in batch],
                    now=now,
                    station=checkpoint.station,
                )
                applied += res.accepted
                touched |= res.machine_ids
            if max_obs_ms > (checkpoint.sub_time_period or 0):
                checkpoint.sub_time_period = max_obs_ms
                checkpoint.hour_bucket = str(bucket_of(max_obs_ms))
                checkpoint.scan_until = max(checkpoint.scan_until or 0, max_obs_ms)
                checkpoint.save(
                    update_fields=[
                        'sub_time_period',
                        'hour_bucket',
                        'scan_until',
                        'updated_at',
                    ]
                )

        self.applied_machine_ids = touched
        return 1, applied
