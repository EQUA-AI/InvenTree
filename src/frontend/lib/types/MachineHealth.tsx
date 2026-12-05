/**
 * TypeScript types for the Machine Health feature.
 *
 * Mirrors machine_health/serializers.py. Everything here is read-only: health
 * state is written by connectors and deterministic detectors, never by the UI.
 */

import type { CriticalDesignation } from './RecordedFacts';

export type HealthState =
  | 'unknown'
  | 'normal'
  | 'warning'
  | 'critical'
  | 'offline';

export type SignalQuality = 'good' | 'uncertain' | 'bad' | 'unknown';

export type AnomalySeverity = 'info' | 'warning' | 'critical';

export type AnomalyStatus = 'open' | 'acknowledged' | 'resolved' | 'suppressed';

export type HealthSourceType =
  | 'iot'
  | 'scada'
  | 'plc'
  | 'dcs'
  | 'mes'
  | 'bas_bms'
  | 'ems'
  | 'iiot'
  | 'historian'
  | 'webhook'
  | 'manual';

export interface HealthSourceStatus {
  recorded_telemetry_as_live?: boolean;
  last_observed_at?: string | null;
  reporting?: boolean | null;
  read_failed?: boolean | null;
  source_id: number;
  name: string;
  source_type: HealthSourceType;
  active: boolean;
  healthy: boolean;
  last_success_at: string | null;
  last_error_at: string | null;
  /** Redacted classification only; connector messages never reach the client. */
  last_error_code: string;
  freshness_threshold_seconds: number;
  mapped_tag_count: number;
}

export interface MachineHealthSummary {
  live_display?: { client: string; machine: string };
  recorded_telemetry_as_live?: boolean;
  state: HealthState;
  /** False when no source is mapped: an empty state, not a healthy machine. */
  configured: boolean;
  signal_count: number;
  stale_signal_count: number;
  degraded_data: boolean;
  last_observed_at: string | null;
  anomaly_counts: Record<AnomalySeverity, number>;
  active_anomaly_count: number;
  synthetic_active_count?: number;
  sources: HealthSourceStatus[];
}

export interface MachineSignalLimits {
  normal_min: number | null;
  normal_max: number | null;
  warn_min: number | null;
  warn_max: number | null;
  critical_min: number | null;
  critical_max: number | null;
}

export interface MachineSignal {
  /** Actual source snapshot used by an explicit recorded-history read. */
  snapshot_at?: string;
  test_alarms?: SignalTestAlarm[];
  recorded_telemetry_as_live?: boolean;
  active?: boolean;
  critical_designation?: CriticalDesignation | null;
  binding_id: number;
  source_id: number;
  source_name: string;
  source_type: HealthSourceType;
  /** The mapped pointer, e.g. `/dex/PUMP3_SPEED`; what a page groups by. */
  external_key: string;
  component?: { code: string; name: string; status: string } | null;
  display_name: string;
  signal_kind: string;
  unit: string;
  value: number | string | boolean | null;
  observed_at: string | null;
  received_at: string | null;
  quality: SignalQuality;
  stale: boolean;
  freshness_threshold_seconds: number;
  /** 'unknown' whenever the row is stale: a stale value has no verdict. */
  state: HealthState;
  limits: MachineSignalLimits;
}

export interface SignalTestAlarm {
  anomaly_id: number;
  status: 'open' | 'acknowledged' | 'resolved';
  test_value: number;
  unit: string;
  triggered_at: string;
  resolved_at?: string | null;
}

export interface AnomalySignalRef {
  binding_id: number;
  display_name: string;
  unit: string;
  signal_kind: string;
}

export interface MachineAnomaly {
  recorded_telemetry_as_live?: boolean;
  pk: number;
  machine: number;
  source: number | null;
  source_name: string | null;
  source_type: HealthSourceType | null;
  external_id: string;
  alarm_code: string;
  fingerprint: string;
  severity: AnomalySeverity;
  status: AnomalyStatus;
  title: string;
  evidence_summary: string;
  metrics: Record<string, unknown>;
  detector: string;
  detector_version: string;
  signals: AnomalySignalRef[];
  first_observed_at: string;
  last_observed_at: string;
  acknowledged_at: string | null;
  acknowledged_by_name: string | null;
  acknowledgement_note: string;
  /** Whether the two observation times were moved onto the presented clock. */
  display_shifted?: boolean;
  /** Offset used when serializing the observation times, not the current offset. */
  display_shift_seconds?: number | null;
  resolved_at: string | null;
  resolution_note: string;
  work_order: number | null;
  repair_packet: number | null;
  created_at: string;
  updated_at: string;
}

export interface HealthEvidenceSnapshot {
  id: string;
  machine: number;
  anomaly: number | null;
  source: number | null;
  binding: number | null;
  signal_label: string;
  unit: string;
  window_start: string;
  window_end: string;
  captured_at: string;
  samples: { observed_at: string; value: unknown }[];
  statistics: Record<string, unknown>;
  quality: SignalQuality;
  stale: boolean;
  reason: string;
  source_references: Record<string, unknown>;
  content_hash: string;
  system_actor: string;
  captured_by_name?: string | null;
}

export type AnalysisStatus =
  | 'available'
  | 'unavailable'
  | 'stale'
  | 'insufficient';

export type EvidenceRelation = 'supports' | 'contradicts' | 'unknown';

/**
 * Who decided the machine is outside its limits.
 *
 * `source_declared` means the source system raised the alarm itself, against
 * boundaries configured in that hub - it is authoritative about that, and the
 * UI must not present it as our guess. `derived` means we inferred it from a
 * threshold configured here.
 */
export type AnalysisAuthority = 'source_declared' | 'derived';

export interface PreliminaryEvidence {
  snapshot_id: string | null;
  observation: string;
  relation: EvidenceRelation;
  signal_label?: string;
  unit?: string;
  observed_at?: string | null;
  quality?: SignalQuality;
  stale?: boolean;
}

/**
 * Diagnosis schema v2. Preliminary until `verified_by_user` is true - the UI
 * must label it "Preliminary results" up to that point, never "Diagnosis".
 */
export interface PreliminaryResults {
  status: AnalysisStatus;
  authority: AnalysisAuthority;
  /** Name of the hub whose boundaries were applied; null when derived here. */
  authority_source: string | null;
  likely_cause: string;
  failure_mode: string | null;
  confidence: number;
  confidence_label: string;
  alternatives: string[];
  evidence: PreliminaryEvidence[];
  confirm_tests: string[];
  data_window: {
    start: string | null;
    end: string | null;
    snapshot_count: number;
  };
  freshness: { stale: boolean; stale_signal_count: number };
  quality: { summary: string; bad_signal_count: number };
  provider: string;
  model_or_rule_version: string;
  generated_at: string | null;
  verified_by_user: boolean;
  verified_at: string | null;
  amendments: unknown[];
  schema_version: number;
}

export interface TrendSample {
  observed_at: string;
  value: number | string | boolean | null;
  quality: SignalQuality;
  /**
   * The number to draw, when the raw value is not one but still means something
   * on an axis - a status code, which the server maps from the plant's own
   * status vocabulary. Absent when the sample simply is a number.
   */
  plot_value?: number | null;
}

/**
 * A federated, bounded read from the source historian.
 *
 * `available: false` is a first-class answer: a source that cannot serve history
 * gets no sparkline rather than a line synthesized from its current value.
 */
export interface SignalTrend {
  recorded_telemetry_as_live?: boolean;
  sampled?: boolean;
  resolution_seconds?: number;
  binding_id: number;
  display_name: string;
  unit: string;
  signal_kind: string;
  source_id: number;
  source_name: string;
  source_type: HealthSourceType;
  window_start: string;
  window_end: string;
  max_samples: number;
  limits: {
    max_window_seconds: number;
    max_samples: number;
    /** Server-wide expected interval in seconds; not a source-specific fact. */
    expected_sample_interval_seconds?: number;
  };
  /**
   * Shortest positive observed interval in seconds; null below three readings
   * or with no positive gaps. An estimate from this read, not a configured
   * source rate. Silences cannot stretch their own comparison interval.
   */
  cadence_seconds?: number | null;
  /** Whether the times were moved onto the clock the dashboard shows. */
  display_shifted?: boolean;
  display_shift_seconds?: number;
  available: boolean;
  reason?: string;
  detail?: string;
  truncated?: boolean;
  samples: TrendSample[];
}

/**
 * One point of a series: display-clock epoch milliseconds, the number drawn,
 * and the reading's quality. `raw` is present only when the value is not
 * itself the number drawn - a status code, or something unplottable.
 */
export interface SeriesSample {
  t: number;
  v: number | null;
  q: SignalQuality;
  raw?: unknown;
}

export interface SeriesEntry {
  /** Frontend-derived from this entry's bounded batch, not a historian field. */
  read_resolution_seconds?: number;
  binding_id: number;
  machine_id: number;
  external_key: string;
  display_name: string;
  unit: string;
  signal_kind: string;
  source_id: number;
  source_name: string;
  limits: MachineSignalLimits;
  available: boolean;
  reason?: string;
  detail?: string;
  count: number;
  samples: SeriesSample[];
}

export type SeriesMode = 'complete' | 'sampled';

export interface SeriesLive {
  recorded_telemetry_as_live?: boolean;
  last_observed_at?: string | null;
  reporting?: boolean | null;
  read_failed?: boolean | null;
  enabled: boolean;
  last_poll_at: string | null;
  last_error_code: string;
  poll_interval_seconds: number;
}

/**
 * Several signals over one window, sized for a chart.
 *
 * `mode` says what the points are: `complete` is every reading the source
 * holds for the window; `sampled` is one real reading per slot, `slots` of
 * them across the window. Nothing in either is averaged or interpolated.
 */
export interface SeriesResponse {
  history_source?: number;
  source_id?: number;
  source_name?: string;
  source_from?: string;
  source_to?: string;
  telemetry_presentation?: 'recorded_history';
  recorded_telemetry_as_live?: boolean;
  /** Frontend aggregation metadata; not asserted by the historian API. */
  read_batches?: {
    target_count: number;
    failed: boolean;
    bindings: readonly number[];
    keys: readonly string[];
    resolution_seconds?: number;
    cadence_seconds?: number | null;
    display_shift_seconds?: number;
  }[];
  machine: number;
  station: { pk: number; name: string } | null;
  window_start: string;
  window_end: string;
  window_seconds: number;
  mode: SeriesMode;
  slots: number | null;
  resolution_seconds: number;
  cadence_seconds: number | null;
  expected_documents: number;
  documents_read: number;
  display_shifted: boolean;
  display_shift_seconds: number;
  live: SeriesLive;
  limits: {
    max_window_seconds: number;
    complete_read_max_documents: number;
    min_points: number;
    max_points: number;
    expected_sample_interval_seconds: number;
  };
  series: SeriesEntry[];
}
