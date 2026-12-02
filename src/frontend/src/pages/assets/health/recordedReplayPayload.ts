import {
  type ReplayReadingResult,
  replayReading
} from './replayReadingPresentation';

type ReplayLegacyRecordingMetadata = Readonly<{
  replay_as_of: string;
  run_id: string;
  source_ref: string;
  producer_ref: string;
  mapping_basis: 'LOCAL_AT_ADMISSION';
  historical_mapping_verified: false;
  mapping_observed_at: string;
  origin?: 'OSDK_PULL_V1';
}>;

type ReplayFoundryRecordingMetadata = Readonly<{
  origin: 'FOUNDRY_DIRECT_V1';
  replay_as_of: string;
  run_id: string;
}>;

export type ReplayRecordingMetadata =
  | ReplayLegacyRecordingMetadata
  | ReplayFoundryRecordingMetadata;

export type ReplayNoSnapshotSensor = Readonly<{
  binding_id: number;
  display_name: string;
  unit: string;
  binding_active: boolean;
  state: 'NO_DATA';
  numberText: null;
  booleanValue: null;
  textValue: null;
}>;

export type ReplaySnapshotSensor = Readonly<{
  binding_id: number;
  display_name: string;
  unit: string;
  binding_active: boolean;
  state: 'RECORDED' | 'NO_DATA';
  numberText: string | null;
  booleanValue: boolean | null;
  textValue: string | null;
  event_time_candidate: string | null;
}>;

export type ReplayRecordedSensor =
  | ReplayNoSnapshotSensor
  | ReplaySnapshotSensor;

export type ReplayNoSnapshotPayload = Readonly<{
  mode: 'RECORDED_REPLAY';
  is_live: false;
  state: 'NO_SNAPSHOT';
  sensors: readonly ReplayNoSnapshotSensor[];
}>;

export type ReplaySnapshotPayload = Readonly<{
  mode: 'RECORDED_REPLAY';
  is_live: false;
  state: 'SNAPSHOT';
  recording: ReplayRecordingMetadata;
  sensors: readonly ReplaySnapshotSensor[];
}>;

export type ReplayRecordedPayload =
  | ReplayNoSnapshotPayload
  | ReplaySnapshotPayload;

export type ValidatedNoSnapshotRow = Readonly<{
  sensor: ReplayNoSnapshotSensor;
  reading: ReplayReadingResult;
}>;

export type ValidatedSnapshotRow = Readonly<{
  sensor: ReplaySnapshotSensor;
  reading: ReplayReadingResult;
}>;

export type ValidatedReplayRow = ValidatedNoSnapshotRow | ValidatedSnapshotRow;

export type ValidatedNoSnapshotReplay = Readonly<{
  state: 'NO_SNAPSHOT';
  rows: readonly ValidatedNoSnapshotRow[];
  inactiveCount: number;
}>;

export type ValidatedSnapshotReplay = Readonly<{
  state: 'SNAPSHOT';
  recording: ReplayRecordingMetadata;
  rows: readonly ValidatedSnapshotRow[];
  inactiveCount: number;
}>;

export type ValidatedReplay =
  | ValidatedNoSnapshotReplay
  | ValidatedSnapshotReplay;

const NO_SNAPSHOT_ENVELOPE_KEYS = new Set([
  'mode',
  'is_live',
  'state',
  'sensors'
]);

const SNAPSHOT_ENVELOPE_KEYS = new Set([
  'mode',
  'is_live',
  'state',
  'recording',
  'sensors'
]);

const RECORDING_KEYS = new Set([
  'replay_as_of',
  'run_id',
  'source_ref',
  'producer_ref',
  'mapping_basis',
  'historical_mapping_verified',
  'mapping_observed_at'
]);
const PULL_RECORDING_KEYS = new Set([...RECORDING_KEYS, 'origin']);
const FOUNDRY_RECORDING_KEYS = new Set(['origin', 'replay_as_of', 'run_id']);

const NO_SNAPSHOT_SENSOR_KEYS = new Set([
  'binding_id',
  'display_name',
  'unit',
  'binding_active',
  'state',
  'numberText',
  'booleanValue',
  'textValue'
]);

const SNAPSHOT_SENSOR_KEYS = new Set([
  'binding_id',
  'display_name',
  'unit',
  'binding_active',
  'state',
  'numberText',
  'booleanValue',
  'textValue',
  'event_time_candidate'
]);

// This is UI text, not a place for control or bidirectional-format characters.
const CONTROL_CHARS = /[\p{Cc}\p{Cf}]/u;
const CANONICAL_UUID =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;
const POSITIVE_DECIMAL_REF = /^[1-9][0-9]*$/;
const CANONICAL_UTC_INSTANT =
  /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?Z$/;

// The admitted observation is the producer's *original* spelling, not a
// canonical UTC instant. Keep calendar/ISO-week dates, reduced precision,
// basic/extended notation, fractions and integer offsets; never call Date.parse.
const REPORTED_DATE =
  /^(\d{4})(?:(-?)(\d{2})\2(\d{2})|(-?)W(\d{2})(?:\5([1-7]))?)$/;
const REPORTED_CLOCK =
  /^.(\d{2})(?:(:?)(\d{2})(?:\2(\d{2}))?)?(?:[.,]\d+)?(?:Z|[+-](\d{2})(?:(:?)(\d{2})(?:\6(\d{2}))?)?)$/su;

export function isPlainRecord(
  value: unknown
): value is Record<string, unknown> {
  return (
    typeof value === 'object' &&
    value !== null &&
    !Array.isArray(value) &&
    Object.prototype.toString.call(value) === '[object Object]'
  );
}

function hasExactKeys(
  record: Record<string, unknown>,
  allowed: ReadonlySet<string>
): boolean {
  const keys = Object.keys(record);
  if (keys.length !== allowed.size) return false;
  for (const key of keys) {
    if (!allowed.has(key)) return false;
  }
  return true;
}

function isLeapYear(year: number): boolean {
  return (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0;
}

function daysInMonth(year: number, month: number): number {
  switch (month) {
    case 2:
      return isLeapYear(year) ? 29 : 28;
    case 4:
    case 6:
    case 9:
    case 11:
      return 30;
    default:
      return 31;
  }
}

function isValidCalendarDateTime(
  year: number,
  month: number,
  day: number,
  hour: number,
  minute: number,
  second: number
): boolean {
  if (year < 1 || month < 1 || month > 12) return false;
  if (day < 1 || day > daysInMonth(year, month)) return false;
  if (hour < 0 || hour > 23) return false;
  if (minute < 0 || minute > 59) return false;
  if (second < 0 || second > 59) return false;
  return true;
}

function isCanonicalUtcInstant(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  const match = CANONICAL_UTC_INSTANT.exec(value);
  if (!match) return false;
  return isValidCalendarDateTime(
    Number(match[1]),
    Number(match[2]),
    Number(match[3]),
    Number(match[4]),
    Number(match[5]),
    Number(match[6])
  );
}

// Jan 4 belongs to ISO week 1; a week's Thursday determines its ISO year.
// Use numeric UTC calendar arithmetic only, never parse or rewrite the reading.
function isValidWeekDate(year: number, week: number, weekday: number): boolean {
  if (year < 1 || week < 1 || week > 53) return false;
  const date = new Date(0);
  date.setUTCFullYear(year, 0, 4);
  const jan4Weekday = date.getUTCDay() || 7;
  date.setUTCDate(4 + (4 - jan4Weekday) + (week - 1) * 7);
  if (date.getUTCFullYear() !== year) return false;
  date.setUTCDate(date.getUTCDate() + weekday - 4);
  return date.getUTCFullYear() >= 1 && date.getUTCFullYear() <= 9999;
}

// Admission uses fromisoformat: a week may omit its weekday, and even a
// hyphen or digit can separate date and time. Resolve that boundary before
// validating the two pieces; a greedy date regex can swallow the clock.
function reportedDateEnd(value: string): number {
  if (value[4] === '-') {
    if (value[5] !== 'W') return 10;
    return value[8] === '-' && !/\d/.test(value[10] ?? '') ? 10 : 8;
  }
  if (value[4] !== 'W') return 8;
  let end = 7;
  while (end < value.length && /\d/.test(value[end])) end++;
  if (end < 9) return end;
  return end % 2 === 0 ? 7 : 8;
}

function isValidReportedTimestamp(value: unknown): value is string {
  if (
    typeof value !== 'string' ||
    value.length > 65 ||
    CONTROL_CHARS.test(value)
  )
    return false;
  const split = reportedDateEnd(value);
  const date = REPORTED_DATE.exec(value.slice(0, split));
  if (!date || [...value].length > 64) return false;
  const clock = REPORTED_CLOCK.exec(value.slice(split));
  if (!clock) return false;
  const year = Number(date[1]);
  const month = Number(date[3] ?? 1);
  const day = Number(date[4] ?? 1);
  if (date[6] && !isValidWeekDate(year, Number(date[6]), Number(date[7] ?? 1)))
    return false;
  const offsetSeconds =
    Number(clock[5] ?? 0) * 3600 +
    Number(clock[7] ?? 0) * 60 +
    Number(clock[8] ?? 0);
  return (
    offsetSeconds < 86400 &&
    isValidCalendarDateTime(
      year,
      month,
      day,
      Number(clock[1]),
      Number(clock[3] ?? 0),
      Number(clock[4] ?? 0)
    )
  );
}

function validateRecording(raw: unknown): ReplayRecordingMetadata | null {
  if (!isPlainRecord(raw)) return null;
  const { replay_as_of, run_id } = raw;
  if (!isCanonicalUtcInstant(replay_as_of)) return null;
  if (typeof run_id !== 'string' || !CANONICAL_UUID.test(run_id)) return null;
  if (raw.origin === 'FOUNDRY_DIRECT_V1') {
    return hasExactKeys(raw, FOUNDRY_RECORDING_KEYS)
      ? { origin: raw.origin, replay_as_of, run_id }
      : null;
  }
  const hasOrigin = 'origin' in raw;
  if (
    !hasExactKeys(raw, hasOrigin ? PULL_RECORDING_KEYS : RECORDING_KEYS) ||
    (hasOrigin && raw.origin !== 'OSDK_PULL_V1')
  ) {
    return null;
  }

  const {
    source_ref,
    producer_ref,
    mapping_basis,
    historical_mapping_verified,
    mapping_observed_at
  } = raw;

  if (
    typeof source_ref !== 'string' ||
    !POSITIVE_DECIMAL_REF.test(source_ref)
  ) {
    return null;
  }
  if (
    typeof producer_ref !== 'string' ||
    !POSITIVE_DECIMAL_REF.test(producer_ref)
  ) {
    return null;
  }
  if (mapping_basis !== 'LOCAL_AT_ADMISSION') return null;
  if (historical_mapping_verified !== false) return null;
  if (!isCanonicalUtcInstant(mapping_observed_at)) return null;

  return {
    replay_as_of,
    run_id,
    source_ref,
    producer_ref,
    mapping_basis,
    historical_mapping_verified,
    mapping_observed_at,
    ...(hasOrigin ? { origin: 'OSDK_PULL_V1' as const } : {})
  };
}

function validateCommonSensorFields(raw: Record<string, unknown>): Readonly<{
  binding_id: number;
  display_name: string;
  unit: string;
  binding_active: boolean;
}> | null {
  const { binding_id, display_name, unit, binding_active } = raw;

  if (
    typeof binding_id !== 'number' ||
    !Number.isSafeInteger(binding_id) ||
    binding_id <= 0
  ) {
    return null;
  }
  if (
    typeof display_name !== 'string' ||
    display_name.trim().length === 0 ||
    CONTROL_CHARS.test(display_name)
  ) {
    return null;
  }
  if (typeof unit !== 'string' || CONTROL_CHARS.test(unit)) {
    return null;
  }
  if (typeof binding_active !== 'boolean') {
    return null;
  }

  return { binding_id, display_name, unit, binding_active };
}

function validateNoSnapshotRow(raw: unknown): ValidatedNoSnapshotRow | null {
  if (!isPlainRecord(raw) || !hasExactKeys(raw, NO_SNAPSHOT_SENSOR_KEYS)) {
    return null;
  }
  const common = validateCommonSensorFields(raw);
  if (!common) return null;

  const { state, numberText, booleanValue, textValue } = raw;
  if (
    state !== 'NO_DATA' ||
    numberText !== null ||
    booleanValue !== null ||
    textValue !== null
  ) {
    return null;
  }

  const sensor: ReplayNoSnapshotSensor = {
    ...common,
    state,
    numberText,
    booleanValue,
    textValue
  };

  return {
    sensor,
    reading: { kind: 'missing', text: '—' }
  };
}

function validateSnapshotRow(raw: unknown): ValidatedSnapshotRow | null {
  if (!isPlainRecord(raw) || !hasExactKeys(raw, SNAPSHOT_SENSOR_KEYS)) {
    return null;
  }
  const common = validateCommonSensorFields(raw);
  if (!common) return null;

  const { state, numberText, booleanValue, textValue, event_time_candidate } =
    raw;

  if (state !== 'RECORDED' && state !== 'NO_DATA') {
    return null;
  }

  if (
    (numberText !== null && typeof numberText !== 'string') ||
    (booleanValue !== null && typeof booleanValue !== 'boolean') ||
    (textValue !== null && typeof textValue !== 'string')
  ) {
    return null;
  }

  if (
    event_time_candidate !== null &&
    !isValidReportedTimestamp(event_time_candidate)
  ) {
    return null;
  }

  if (!common.binding_active && state !== 'NO_DATA') {
    return null;
  }

  if (state === 'NO_DATA') {
    if (
      numberText !== null ||
      booleanValue !== null ||
      textValue !== null ||
      event_time_candidate !== null
    ) {
      return null;
    }
    const sensor: ReplaySnapshotSensor = {
      ...common,
      state,
      numberText: null,
      booleanValue: null,
      textValue: null,
      event_time_candidate: null
    };
    return {
      sensor,
      reading: { kind: 'missing', text: '—' }
    };
  }

  const sensor: ReplaySnapshotSensor = {
    ...common,
    state,
    numberText,
    booleanValue,
    textValue,
    event_time_candidate
  };

  const reading = replayReading({
    numberText: sensor.numberText,
    booleanValue: sensor.booleanValue,
    textValue: sensor.textValue
  });

  return { sensor, reading };
}

/**
 * Strictly validate an untrusted public recorded-replay response payload
 * against the READ_API.md contract.
 *
 * Returns `null` (fail-closed) on any schema mismatch, extra/missing key,
 * unknown state, invalid UTC/reported timestamp, invalid reference/UUID,
 * duplicate binding ID, or contradictory NO_DATA / inactive row.
 * Active `RECORDED` rows with invalid numeric text or conflicting value slots
 * remain per-row `{ kind: 'invalid', text: '—' }` via `replayReading`.
 */
export function parseRecordedReplayPayload(
  raw: unknown
): ValidatedReplay | null {
  if (!isPlainRecord(raw)) return null;
  if (raw.mode !== 'RECORDED_REPLAY' || raw.is_live !== false) return null;
  if (!Array.isArray(raw.sensors)) return null;

  if (raw.state === 'NO_SNAPSHOT') {
    if (!hasExactKeys(raw, NO_SNAPSHOT_ENVELOPE_KEYS)) return null;

    const seenBindingIds = new Set<number>();
    const rows: ValidatedNoSnapshotRow[] = [];
    let inactiveCount = 0;

    for (let i = 0; i < raw.sensors.length; i += 1) {
      if (!(i in raw.sensors)) return null;
      const row = validateNoSnapshotRow(raw.sensors[i]);
      if (!row || seenBindingIds.has(row.sensor.binding_id)) return null;
      seenBindingIds.add(row.sensor.binding_id);
      if (!row.sensor.binding_active) inactiveCount += 1;
      rows.push(row);
    }

    return {
      state: 'NO_SNAPSHOT',
      rows,
      inactiveCount
    };
  }

  if (raw.state === 'SNAPSHOT') {
    if (!hasExactKeys(raw, SNAPSHOT_ENVELOPE_KEYS)) return null;

    const recording = validateRecording(raw.recording);
    if (!recording) return null;

    const seenBindingIds = new Set<number>();
    const rows: ValidatedSnapshotRow[] = [];
    let inactiveCount = 0;

    for (let i = 0; i < raw.sensors.length; i += 1) {
      if (!(i in raw.sensors)) return null;
      const row = validateSnapshotRow(raw.sensors[i]);
      if (!row || seenBindingIds.has(row.sensor.binding_id)) return null;
      seenBindingIds.add(row.sensor.binding_id);
      if (!row.sensor.binding_active) inactiveCount += 1;
      rows.push(row);
    }

    return {
      state: 'SNAPSHOT',
      recording,
      rows,
      inactiveCount
    };
  }

  return null;
}
