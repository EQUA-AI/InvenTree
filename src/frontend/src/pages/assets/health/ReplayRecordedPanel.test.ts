import { MantineProvider } from '@mantine/core';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

vi.mock('@lingui/core/macro', () => ({
  t: (parts: TemplateStringsArray, ...args: unknown[]) =>
    parts.reduce((acc, part, i) => acc + part + (args[i] ?? ''), ''),
  plural: (n: number, forms: { one: string; other: string }) =>
    (n === 1 ? forms.one : forms.other).replace('#', String(n))
}));

import {
  ReplayRecordedPanel,
  type ReplayRecordedPanelProps
} from './ReplayRecordedPanel';
import { parseRecordedReplayPayload } from './recordedReplayPayload';

/**
 * Contract tests for ReplayRecordedPanel aligned with READ_API.md.
 *
 * Covers:
 * - HTTP 200 `NO_SNAPSHOT` (exact 4-key envelope, exact 8-key `NO_DATA` sensors)
 * - HTTP 200 `SNAPSHOT` (exact 5-key envelope with `recording`, exact 9-key
 *   `RECORDED` / `NO_DATA` sensors with `event_time_candidate`, including
 *   zero-row snapshots and active `RECORDED` rows with all value slots null)
 * - HTTP 503 / fail-closed `unavailable` (no leaked evidence, no `SYNTHETIC_*`
 *   states, whole-response rejection for malformed envelopes/recording/states/
 *   keys or contradictory `NO_DATA`/inactive rows)
 * - Per-row `Invalid value` without displaying bad raw values for invalid
 *   numeric or multi-slot active `RECORDED` rows
 */

type ReplayRecordingContract = Readonly<{
  replay_as_of: string;
  run_id: string;
  source_ref: string;
  producer_ref: string;
  mapping_basis: 'LOCAL_AT_ADMISSION';
  historical_mapping_verified: false;
  mapping_observed_at: string;
}>;

type ReplayNoSnapshotSensorContract = Readonly<{
  binding_id: number;
  display_name: string;
  unit: string;
  binding_active: boolean;
  state: 'NO_DATA';
  numberText: null;
  booleanValue: null;
  textValue: null;
}>;

type ReplaySnapshotSensorContract = Readonly<{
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

type ReplayNoSnapshotPayloadContract = Readonly<{
  mode: 'RECORDED_REPLAY';
  is_live: false;
  state: 'NO_SNAPSHOT';
  sensors: readonly ReplayNoSnapshotSensorContract[];
}>;

type ReplaySnapshotPayloadContract = Readonly<{
  mode: 'RECORDED_REPLAY';
  is_live: false;
  state: 'SNAPSHOT';
  recording: ReplayRecordingContract;
  sensors: readonly ReplaySnapshotSensorContract[];
}>;

type ReadyPayloadProp = Extract<
  ReplayRecordedPanelProps,
  { status: 'ready' }
>['payload'];

function readyProps(payload: unknown): ReplayRecordedPanelProps {
  return {
    status: 'ready',
    payload: payload as ReadyPayloadProp
  };
}

function renderPanel(props: ReplayRecordedPanelProps): string {
  return renderToStaticMarkup(
    createElement(
      MantineProvider,
      {},
      createElement(ReplayRecordedPanel, props)
    )
  );
}

function decodeHtml(value: string): string {
  return value
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#x27;|&#39;/g, "'")
    .replace(/&mdash;/g, '—');
}

function visibleText(html: string): string {
  return decodeHtml(
    html.replace(/<style[^>]*>[\s\S]*?<\/style>/g, ' ').replace(/<[^>]*>/g, ' ')
  )
    .replace(/\s+/g, ' ')
    .trim();
}

function nonTableText(html: string): string {
  return visibleText(html.replace(/<table\b[\s\S]*?<\/table>/gi, ' '));
}

function tableBodyRows(html: string): string[][] {
  const tbodyMatch = /<tbody\b[^>]*>([\s\S]*?)<\/tbody>/i.exec(html);
  const scope = tbodyMatch ? tbodyMatch[1] : html;
  const rows: string[][] = [];
  for (const rowMatch of scope.matchAll(/<tr\b[^>]*>([\s\S]*?)<\/tr>/gi)) {
    if (!/<td\b/i.test(rowMatch[1])) continue;
    const cells = Array.from(
      rowMatch[1].matchAll(/<t[dh]\b[^>]*>([\s\S]*?)<\/t[dh]>/gi),
      (cellMatch) => visibleText(cellMatch[1])
    );
    if (cells.length > 0) rows.push(cells);
  }
  return rows;
}

function findSensorRow(html: string, displayName: string): string[] {
  const row = tableBodyRows(html).find((cells) =>
    cells.some((cell) => cell.includes(displayName))
  );
  expect(row, `expected table row for sensor "${displayName}"`).toBeDefined();
  return row!;
}

function assertNoLiveOrHealthVerdictLabels(html: string): void {
  const text = visibleText(html);
  expect(text).toMatch(/recorded replay/i);
  expect(text).toMatch(/\bnot live\b/i);
  expect(html).not.toContain('data-tone="live"');
  expect(html).not.toContain('data-tone="normal"');
  expect(html).not.toContain('data-tone="warning"');
  expect(html).not.toContain('data-tone="critical"');
  expect(html).not.toContain('tabler-icon-broadcast');
  // Reject positive live labels while permitting truthful negations ("not live", "non-live").
  expect(text).not.toMatch(/(?<!\bnot\s)(?<!\bnon-)\blive\b/i);
  expect(text).not.toMatch(/\breal[-\s]?time\b/i);
  expect(text).not.toMatch(/\bjust now\b/i);
  expect(text).not.toMatch(/\bcurrent condition\b/i);
  for (const row of tableBodyRows(html)) {
    for (const cell of row) {
      expect(cell).not.toMatch(/^(?:live|normal|healthy|warning|critical)$/i);
    }
  }
}

function assertNoOperationalActionsOrRouteLinks(html: string): void {
  const text = visibleText(html);
  expect(html).not.toMatch(/<button\b/i);
  expect(html).not.toMatch(/<a\b/i);
  expect(html).not.toMatch(/<form\b/i);
  expect(html).not.toMatch(/<input\b/i);
  expect(html).not.toMatch(/<select\b/i);
  expect(html).not.toMatch(/<textarea\b/i);
  expect(html).not.toMatch(/role="(?:button|link)"/i);
  expect(text).not.toMatch(
    /\b(acknowledge|dismiss|analy[sz]e|preliminary results?|ask ai|ai assistant|create repair|work order|active anomal(?:y|ies)|past alarms?)\b/i
  );
}

function assertRecordingProvenanceShown(
  html: string,
  recording: ReplayRecordingContract
): void {
  const header = nonTableText(html);
  expect(header).toContain(recording.replay_as_of);
  expect(header).toContain(recording.run_id);
  expect(header).toContain(recording.source_ref);
  expect(header).toContain(recording.producer_ref);
  expect(header).toContain(recording.mapping_observed_at);
  expect(header).toMatch(
    /historical mapping[^.\n]*\b(?:unverified|not verified)\b|\b(?:unverified|not verified)\b[^.\n]*historical mapping/i
  );
  expect(header).not.toMatch(
    /historical mapping[^.\n]*(?<!\bnot\s)(?<!\bun)verified\b/i
  );
  expect(header).not.toMatch(/replay window:\s*not supplied/i);
}

const VALID_RECORDING: ReplayRecordingContract = Object.freeze({
  replay_as_of: '2026-04-12T18:30:45.123456Z',
  run_id: '018f6b2a-7c4d-7e89-9a0b-1c2d3e4f5a6b',
  source_ref: '9007199254740993123456789012345',
  producer_ref: '1844674407370955161798765432109',
  mapping_basis: 'LOCAL_AT_ADMISSION',
  historical_mapping_verified: false,
  mapping_observed_at: '2026-04-13T09:15:22.654321Z'
});

it('renders Foundry provenance and exact recorded values in the existing panel', () => {
  const recording = {
    origin: 'FOUNDRY_DIRECT_V1',
    replay_as_of: '2031-02-03T04:05:06.123Z',
    run_id: VALID_RECORDING.run_id
  };
  const observed = '2031-02-03T05:05:06.122999999+01:00';
  const payload = {
    mode: 'RECORDED_REPLAY',
    is_live: false,
    state: 'SNAPSHOT',
    recording,
    sensors: [
      makeSnapshotSensor({
        binding_id: 11,
        display_name: 'Historical pressure',
        numberText: '-0.0012300e-04',
        event_time_candidate: observed
      }),
      makeSnapshotSensor({
        binding_id: 12,
        display_name: 'No sample',
        state: 'NO_DATA'
      })
    ]
  };
  expect(parseRecordedReplayPayload(payload)?.state).toBe('SNAPSHOT');
  const html = renderPanel(readyProps(payload));
  expect(nonTableText(html)).toContain('Recording source Foundry');
  expect(nonTableText(html)).not.toContain('Producer (local ref)');
  expect(findSensorRow(html, 'Historical pressure')).toContain(
    '-0.0012300e-04'
  );
  expect(html).toContain(observed);
  expect(findSensorRow(html, 'No sample')).toContain('No data');
  expect(
    parseRecordedReplayPayload({
      ...payload,
      recording: { ...recording, source_ref: '123' }
    })
  ).toBeNull();
});

function makeSnapshotSensor(
  overrides: Partial<ReplaySnapshotSensorContract> & {
    binding_id: number;
    display_name: string;
  }
): ReplaySnapshotSensorContract {
  return Object.freeze({
    unit: '',
    binding_active: true,
    state: 'RECORDED',
    numberText: null,
    booleanValue: null,
    textValue: null,
    event_time_candidate: null,
    ...overrides
  });
}

function makeSnapshotPayload(
  sensors: readonly ReplaySnapshotSensorContract[],
  recording: ReplayRecordingContract = VALID_RECORDING
): ReplaySnapshotPayloadContract {
  return Object.freeze({
    mode: 'RECORDED_REPLAY',
    is_live: false,
    state: 'SNAPSHOT',
    recording,
    sensors: Object.freeze(sensors)
  });
}

const EMPTY_NO_SNAPSHOT_PAYLOAD: ReplayNoSnapshotPayloadContract =
  Object.freeze({
    mode: 'RECORDED_REPLAY',
    is_live: false,
    state: 'NO_SNAPSHOT',
    sensors: Object.freeze([])
  });

const BINDINGS_NO_SNAPSHOT_PAYLOAD: ReplayNoSnapshotPayloadContract =
  Object.freeze({
    mode: 'RECORDED_REPLAY',
    is_live: false,
    state: 'NO_SNAPSHOT',
    sensors: Object.freeze([
      Object.freeze<ReplayNoSnapshotSensorContract>({
        binding_id: 101,
        display_name: 'Discharge pressure',
        unit: 'kPa',
        binding_active: true,
        state: 'NO_DATA',
        numberText: null,
        booleanValue: null,
        textValue: null
      }),
      Object.freeze<ReplayNoSnapshotSensorContract>({
        binding_id: 102,
        display_name: 'Retired channel',
        unit: '',
        binding_active: false,
        state: 'NO_DATA',
        numberText: null,
        booleanValue: null,
        textValue: null
      })
    ])
  });

const ZERO_ROW_SNAPSHOT_PAYLOAD: ReplaySnapshotPayloadContract =
  makeSnapshotPayload([]);

const RECORDED_EVENT_TIME_OFFSET_MICROS = '2026-04-12T13:30:44.123456-05:00';
const RECORDED_EVENT_TIME_OFFSET_NANOS = '2026-04-12T20:30:44.987654321+05:30';
const RECORDED_EVENT_TIME_BASIC_OFFSET = '2026-04-12T18:30:44.123456+0530';
const RECORDED_EVENT_TIME_NEG_ZERO_OFFSET = '2026-04-12T18:30:44.000000-00:00';

const POPULATED_SNAPSHOT_PAYLOAD: ReplaySnapshotPayloadContract =
  makeSnapshotPayload([
    makeSnapshotSensor({
      binding_id: 201,
      display_name: 'Recorded discharge pressure',
      unit: 'kPa',
      state: 'RECORDED',
      numberText: '9007199254740993.012300',
      event_time_candidate: RECORDED_EVENT_TIME_OFFSET_MICROS
    }),
    makeSnapshotSensor({
      binding_id: 202,
      display_name: 'Counter reset',
      unit: 'cycles',
      state: 'RECORDED',
      numberText: '0',
      event_time_candidate: RECORDED_EVENT_TIME_OFFSET_NANOS
    }),
    makeSnapshotSensor({
      binding_id: 203,
      display_name: 'Pulse count',
      unit: 'cycles',
      state: 'RECORDED',
      numberText: '1',
      event_time_candidate: RECORDED_EVENT_TIME_BASIC_OFFSET
    }),
    makeSnapshotSensor({
      binding_id: 204,
      display_name: 'Contact switch',
      state: 'RECORDED',
      booleanValue: false,
      event_time_candidate: RECORDED_EVENT_TIME_NEG_ZERO_OFFSET
    }),
    makeSnapshotSensor({
      binding_id: 205,
      display_name: 'Relay contact',
      state: 'RECORDED',
      booleanValue: true,
      event_time_candidate: null
    }),
    makeSnapshotSensor({
      binding_id: 206,
      display_name: 'Recorded status code',
      state: 'RECORDED',
      textValue: 'I',
      event_time_candidate: null
    }),
    makeSnapshotSensor({
      binding_id: 207,
      display_name: 'Null-valued reading with event time',
      unit: 'kPa',
      state: 'RECORDED',
      numberText: null,
      booleanValue: null,
      textValue: null,
      event_time_candidate: RECORDED_EVENT_TIME_OFFSET_MICROS
    }),
    makeSnapshotSensor({
      binding_id: 208,
      display_name: 'Unobserved active point',
      unit: '°C',
      binding_active: true,
      state: 'NO_DATA',
      event_time_candidate: null
    }),
    makeSnapshotSensor({
      binding_id: 209,
      display_name: 'Inactive inventory point',
      unit: 'bar',
      binding_active: false,
      state: 'NO_DATA',
      event_time_candidate: null
    })
  ]);

const SOLE_ALL_NULL_RECORDED_SNAPSHOT: ReplaySnapshotPayloadContract =
  makeSnapshotPayload([
    makeSnapshotSensor({
      binding_id: 250,
      display_name: 'Reading ID without typed slot',
      unit: 'kPa',
      binding_active: true,
      state: 'RECORDED',
      numberText: null,
      booleanValue: null,
      textValue: null,
      event_time_candidate: RECORDED_EVENT_TIME_OFFSET_MICROS
    })
  ]);

const SINGLE_VALID_SNAPSHOT: ReplaySnapshotPayloadContract =
  makeSnapshotPayload([
    makeSnapshotSensor({
      binding_id: 501,
      display_name: 'Discharge pressure',
      unit: 'kPa',
      binding_active: true,
      state: 'RECORDED',
      numberText: '9007199254740993.012300',
      event_time_candidate: RECORDED_EVENT_TIME_OFFSET_MICROS
    })
  ]);

const PULL_RECORDING = { ...VALID_RECORDING, origin: 'OSDK_PULL_V1' } as const;

describe('recording source variants', () => {
  it('preserves the exact seven-field signed recording without an import label', () => {
    const signed = parseRecordedReplayPayload(SINGLE_VALID_SNAPSHOT);
    expect(signed?.state === 'SNAPSHOT' && signed.recording).toStrictEqual(
      VALID_RECORDING
    );
    const text = visibleText(renderPanel(readyProps(SINGLE_VALID_SNAPSHOT)));
    expect(text).not.toMatch(/Recording source|Recorded import \(OSDK\)/);
  });

  it('accepts the exact pull recording without changing the snapshot rows', () => {
    const signed = parseRecordedReplayPayload(POPULATED_SNAPSHOT_PAYLOAD);
    expect(signed?.state).toBe('SNAPSHOT');
    const pull = parseRecordedReplayPayload({
      ...POPULATED_SNAPSHOT_PAYLOAD,
      recording: PULL_RECORDING
    });
    expect(pull).toStrictEqual({ ...signed, recording: PULL_RECORDING });
  });

  it('names the recorded import in the existing provenance list only', () => {
    const html = renderPanel(
      readyProps({ ...SINGLE_VALID_SNAPSHOT, recording: PULL_RECORDING })
    );
    const lists = html.match(/<dl\b[^>]*>[\s\S]*?<\/dl>/gi) ?? [];
    expect(lists).toHaveLength(1);
    const [provenance = ''] = lists;
    expect(provenance).toMatch(
      /<dt\b[^>]*>Recording source<\/dt>\s*<dd\b[^>]*>Recorded import \(OSDK\)<\/dd>/
    );
    assertRecordingProvenanceShown(provenance, VALID_RECORDING);
    assertNoLiveOrHealthVerdictLabels(html);
    assertNoOperationalActionsOrRouteLinks(html);
    expect(visibleText(html)).not.toMatch(
      /\bsigned\b|fetched now|verified history/i
    );
    expect(findSensorRow(html, 'Discharge pressure')).toContain(
      RECORDED_EVENT_TIME_OFFSET_MICROS
    );
  });
});

describe('ReplayRecordedPanel truthful RECORDED REPLAY / Not live provenance and fail-closed contract', () => {
  it.each<[string, ReplayRecordedPanelProps]>([
    [
      'unavailable state with detail',
      { status: 'unavailable', detail: 'Replay data unavailable.' }
    ],
    ['unavailable state without detail', { status: 'unavailable' }],
    ['empty NO_SNAPSHOT payload', readyProps(EMPTY_NO_SNAPSHOT_PAYLOAD)],
    [
      'NO_SNAPSHOT payload with configured bindings',
      readyProps(BINDINGS_NO_SNAPSHOT_PAYLOAD)
    ],
    ['zero-row SNAPSHOT payload', readyProps(ZERO_ROW_SNAPSHOT_PAYLOAD)],
    ['populated SNAPSHOT payload', readyProps(POPULATED_SNAPSHOT_PAYLOAD)],
    [
      'all-null RECORDED SNAPSHOT payload',
      readyProps(SOLE_ALL_NULL_RECORDED_SNAPSHOT)
    ]
  ])(
    'displays explicit Recorded replay and Not live provenance with no live or health-verdict labels (%s)',
    (_label, props) => {
      const html = renderPanel(props);
      assertNoLiveOrHealthVerdictLabels(html);
    }
  );

  const failClosedCases: readonly [string, unknown][] = [
    ...[
      null,
      undefined,
      '',
      'SIGNED_PUSH',
      'osdk_pull_v1',
      'OSDK_PULL_V1 '
    ].map((origin): [string, unknown] => [
      `invalid recording origin: ${String(origin)}`,
      { ...SINGLE_VALID_SNAPSHOT, recording: { ...VALID_RECORDING, origin } }
    ]),
    [
      'pull recording with extra metadata',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...PULL_RECORDING, extra: 'unexpected' }
      }
    ],
    [
      'pull recording falsely claiming verified historical mapping',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...PULL_RECORDING, historical_mapping_verified: true }
      }
    ],
    [
      'pull origin on the envelope instead of the recording',
      { ...SINGLE_VALID_SNAPSHOT, origin: PULL_RECORDING.origin }
    ],
    ['is_live=true', { ...SINGLE_VALID_SNAPSHOT, is_live: true }],
    ['mode !== RECORDED_REPLAY', { ...SINGLE_VALID_SNAPSHOT, mode: 'LIVE' }],
    [
      'legacy SYNTHETIC_SNAPSHOT and SYNTHETIC_VALUE state',
      {
        mode: 'RECORDED_REPLAY',
        is_live: false,
        state: 'SYNTHETIC_SNAPSHOT',
        sensors: [
          {
            binding_id: 501,
            display_name: 'Discharge pressure',
            unit: 'kPa',
            binding_active: true,
            state: 'SYNTHETIC_VALUE',
            numberText: '9007199254740993.012300',
            booleanValue: null,
            textValue: null
          }
        ]
      }
    ],
    [
      'SYNTHETIC_VALUE sensor inside SNAPSHOT',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          { ...SINGLE_VALID_SNAPSHOT.sensors[0], state: 'SYNTHETIC_VALUE' }
        ]
      }
    ],
    [
      'unknown envelope state',
      {
        mode: 'RECORDED_REPLAY',
        is_live: false,
        state: 'PARTIAL_SNAPSHOT',
        sensors: BINDINGS_NO_SNAPSHOT_PAYLOAD.sensors
      }
    ],
    [
      'unknown sensor state',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [{ ...SINGLE_VALID_SNAPSHOT.sensors[0], state: 'STALE' }]
      }
    ],
    [
      'SNAPSHOT missing recording',
      {
        mode: 'RECORDED_REPLAY',
        is_live: false,
        state: 'SNAPSHOT',
        sensors: SINGLE_VALID_SNAPSHOT.sensors
      }
    ],
    [
      'NO_SNAPSHOT carrying recording',
      {
        ...BINDINGS_NO_SNAPSHOT_PAYLOAD,
        recording: VALID_RECORDING
      }
    ],
    [
      'extra top-level key on SNAPSHOT',
      { ...SINGLE_VALID_SNAPSHOT, extra: true }
    ],
    [
      'extra top-level key on NO_SNAPSHOT',
      { ...BINDINGS_NO_SNAPSHOT_PAYLOAD, extra: true }
    ],
    [
      'NO_SNAPSHOT sensor with event_time_candidate key',
      {
        ...BINDINGS_NO_SNAPSHOT_PAYLOAD,
        sensors: [
          {
            ...BINDINGS_NO_SNAPSHOT_PAYLOAD.sensors[0],
            event_time_candidate: null
          }
        ]
      }
    ],
    [
      'SNAPSHOT sensor missing event_time_candidate key',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          {
            binding_id: 501,
            display_name: 'Discharge pressure',
            unit: 'kPa',
            binding_active: true,
            state: 'RECORDED',
            numberText: '9007199254740993.012300',
            booleanValue: null,
            textValue: null
          }
        ]
      }
    ],
    [
      'SNAPSHOT sensor with extra unknown key',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [{ ...SINGLE_VALID_SNAPSHOT.sensors[0], extra_field: 'x' }]
      }
    ],
    [
      'duplicate binding_id',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          SINGLE_VALID_SNAPSHOT.sensors[0],
          SINGLE_VALID_SNAPSHOT.sensors[0]
        ]
      }
    ],
    [
      'recording with extra key',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, extra: '1' }
      }
    ],
    [
      'recording missing mapping_observed_at',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: {
          replay_as_of: VALID_RECORDING.replay_as_of,
          run_id: VALID_RECORDING.run_id,
          source_ref: VALID_RECORDING.source_ref,
          producer_ref: VALID_RECORDING.producer_ref,
          mapping_basis: VALID_RECORDING.mapping_basis,
          historical_mapping_verified:
            VALID_RECORDING.historical_mapping_verified
        }
      }
    ],
    [
      'recording with wrong mapping_basis',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, mapping_basis: 'HISTORICAL_VERIFIED' }
      }
    ],
    [
      'recording with historical_mapping_verified=true',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, historical_mapping_verified: true }
      }
    ],
    [
      'recording with malformed run_id UUID',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, run_id: 'not-a-uuid' }
      }
    ],
    [
      'recording with numeric source_ref instead of decimal string',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, source_ref: 42 }
      }
    ],
    [
      'recording with non-positive source_ref "0"',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, source_ref: '0' }
      }
    ],
    [
      'recording with leading-zero producer_ref',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, producer_ref: '0123' }
      }
    ],
    [
      'recording with negative producer_ref',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: { ...VALID_RECORDING, producer_ref: '-5' }
      }
    ],
    [
      'recording with non-UTC replay_as_of',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: {
          ...VALID_RECORDING,
          replay_as_of: '2026-04-12T18:30:45.123456+02:00'
        }
      }
    ],
    [
      'recording with non-UTC mapping_observed_at',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: {
          ...VALID_RECORDING,
          mapping_observed_at: '2026-04-13T09:15:22.654321+02:00'
        }
      }
    ],
    [
      'recording with non-timestamp mapping_observed_at',
      {
        ...SINGLE_VALID_SNAPSHOT,
        recording: {
          ...VALID_RECORDING,
          mapping_observed_at: 'not-a-timestamp'
        }
      }
    ],
    [
      'NO_SNAPSHOT containing RECORDED sensor',
      {
        ...BINDINGS_NO_SNAPSHOT_PAYLOAD,
        sensors: [
          { ...BINDINGS_NO_SNAPSHOT_PAYLOAD.sensors[0], state: 'RECORDED' }
        ]
      }
    ],
    [
      'NO_SNAPSHOT sensor with non-null numberText',
      {
        ...BINDINGS_NO_SNAPSHOT_PAYLOAD,
        sensors: [
          {
            ...BINDINGS_NO_SNAPSHOT_PAYLOAD.sensors[0],
            numberText: '9007199254740993.012300'
          }
        ]
      }
    ],
    [
      'contradictory NO_DATA with non-null numberText',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          makeSnapshotSensor({
            binding_id: 501,
            display_name: 'Discharge pressure',
            unit: 'kPa',
            binding_active: true,
            state: 'NO_DATA',
            numberText: '9007199254740993.012300',
            event_time_candidate: null
          })
        ]
      }
    ],
    [
      'contradictory NO_DATA with non-null booleanValue',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          makeSnapshotSensor({
            binding_id: 501,
            display_name: 'Discharge pressure',
            binding_active: true,
            state: 'NO_DATA',
            booleanValue: false,
            event_time_candidate: null
          })
        ]
      }
    ],
    [
      'contradictory NO_DATA with non-null textValue',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          makeSnapshotSensor({
            binding_id: 501,
            display_name: 'Discharge pressure',
            binding_active: true,
            state: 'NO_DATA',
            textValue: 'I',
            event_time_candidate: null
          })
        ]
      }
    ],
    [
      'contradictory NO_DATA with non-null event_time_candidate',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          makeSnapshotSensor({
            binding_id: 501,
            display_name: 'Discharge pressure',
            binding_active: true,
            state: 'NO_DATA',
            event_time_candidate: RECORDED_EVENT_TIME_OFFSET_MICROS
          })
        ]
      }
    ],
    [
      'contradictory inactive binding with state RECORDED (even with null slots)',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          makeSnapshotSensor({
            binding_id: 501,
            display_name: 'Discharge pressure',
            binding_active: false,
            state: 'RECORDED',
            event_time_candidate: null
          })
        ]
      }
    ],
    [
      'contradictory inactive binding with NO_DATA and non-null value',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          makeSnapshotSensor({
            binding_id: 501,
            display_name: 'Discharge pressure',
            binding_active: false,
            state: 'NO_DATA',
            numberText: '9007199254740993.012300',
            event_time_candidate: null
          })
        ]
      }
    ],
    [
      'contradictory inactive binding with NO_DATA and non-null event_time_candidate',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          makeSnapshotSensor({
            binding_id: 501,
            display_name: 'Discharge pressure',
            binding_active: false,
            state: 'NO_DATA',
            event_time_candidate: RECORDED_EVENT_TIME_OFFSET_MICROS
          })
        ]
      }
    ],
    [
      'malformed event_time_candidate type (number)',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          {
            ...SINGLE_VALID_SNAPSHOT.sensors[0],
            event_time_candidate: 1712946644
          }
        ]
      }
    ],
    [
      'malformed empty event_time_candidate string',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          {
            ...SINGLE_VALID_SNAPSHOT.sensors[0],
            event_time_candidate: '   '
          }
        ]
      }
    ],
    [
      'malformed event_time_candidate with control characters',
      {
        ...SINGLE_VALID_SNAPSHOT,
        sensors: [
          {
            ...SINGLE_VALID_SNAPSHOT.sensors[0],
            event_time_candidate: '2026-04-12T18:30:44Z\n'
          }
        ]
      }
    ]
  ];

  it.each(failClosedCases)(
    'fails closed for whole response with zero evidence exposed (%s)',
    (_label, malformed) => {
      const html = renderPanel(readyProps(malformed));
      const text = visibleText(html);

      assertNoLiveOrHealthVerdictLabels(html);
      expect(text).toMatch(/replay data unavailable/i);
      expect(tableBodyRows(html)).toHaveLength(0);
      expect(text).not.toContain('Discharge pressure');
      expect(text).not.toContain('Retired channel');
      expect(text).not.toContain('9007199254740993.012300');
      expect(text).not.toContain(VALID_RECORDING.run_id);
      expect(text).not.toContain(VALID_RECORDING.source_ref);
      expect(text).not.toContain(VALID_RECORDING.producer_ref);
      expect(text).not.toContain(VALID_RECORDING.replay_as_of);
      expect(text).not.toContain(VALID_RECORDING.mapping_observed_at);
      expect(text).not.toContain(RECORDED_EVENT_TIME_OFFSET_MICROS);
    }
  );
});

describe('ReplayRecordedPanel independent unavailable, NO_SNAPSHOT, and zero-row SNAPSHOT states', () => {
  it('renders an explicit unavailable state distinct from empty/NO_SNAPSHOT and never reflects arbitrary details or fabricates zeros', () => {
    const html = renderPanel({
      status: 'unavailable',
      detail: 'Producer tie on source 9007199254740993'
    });
    const text = visibleText(html);

    assertNoLiveOrHealthVerdictLabels(html);
    expect(text).toMatch(/replay data unavailable/i);
    expect(text).not.toContain('Producer tie');
    expect(text).not.toContain('9007199254740993');
    expect(tableBodyRows(html)).toHaveLength(0);
    expect(text).not.toMatch(/\bno (?:recorded )?snapshot\b/i);
    expect(text).not.toMatch(/\b0\b/);
  });

  it('renders safe default unavailable copy when detail is omitted', () => {
    const html = renderPanel({ status: 'unavailable' });
    const text = visibleText(html);

    assertNoLiveOrHealthVerdictLabels(html);
    expect(text).toMatch(/replay data unavailable/i);
    expect(tableBodyRows(html)).toHaveLength(0);
    expect(text).not.toMatch(/\bno (?:recorded )?snapshot\b/i);
  });

  it('renders an explicit empty NO_SNAPSHOT state when no bindings exist, distinct from unavailable', () => {
    const html = renderPanel(readyProps(EMPTY_NO_SNAPSHOT_PAYLOAD));
    const text = visibleText(html);

    assertNoLiveOrHealthVerdictLabels(html);
    expect(text).toMatch(/no (?:recorded )?snapshot/i);
    expect(tableBodyRows(html)).toHaveLength(0);
    expect(text).not.toMatch(/unavailable|read failed/i);
  });

  it('lists all configured active and inactive bindings under NO_SNAPSHOT with NO_DATA instead of zeros', () => {
    const html = renderPanel(readyProps(BINDINGS_NO_SNAPSHOT_PAYLOAD));
    const text = visibleText(html);
    const rows = tableBodyRows(html);

    assertNoLiveOrHealthVerdictLabels(html);
    expect(text).toMatch(/no (?:recorded )?snapshot/i);
    expect(text).not.toMatch(/unavailable|read failed/i);
    expect(rows).toHaveLength(2);

    const activeRow = findSensorRow(html, 'Discharge pressure');
    expect(activeRow.join(' ')).toContain('kPa');
    expect(activeRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(activeRow.join(' ')).toMatch(/no data/i);
    expect(activeRow.some((cell) => /^(?:0|false)$/.test(cell))).toBe(false);

    const inactiveRow = findSensorRow(html, 'Retired channel');
    expect(inactiveRow.join(' ')).toMatch(/inactive/i);
    expect(inactiveRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(inactiveRow.join(' ')).toMatch(/no data/i);
    expect(inactiveRow.some((cell) => /^(?:0|false)$/.test(cell))).toBe(false);
  });

  it('renders a valid zero-row SNAPSHOT with full recording provenance and without collapsing to NO_SNAPSHOT or unavailable', () => {
    const html = renderPanel(readyProps(ZERO_ROW_SNAPSHOT_PAYLOAD));
    const text = visibleText(html);

    assertNoLiveOrHealthVerdictLabels(html);
    assertRecordingProvenanceShown(html, VALID_RECORDING);
    expect(tableBodyRows(html)).toHaveLength(0);
    expect(text).not.toMatch(/no (?:recorded )?snapshot/i);
    expect(text).not.toMatch(/unavailable|read failed/i);
    expect(text).toMatch(/\b(?:no|0|zero)\s+(?:configured\s+)?sensors?\b/i);
  });
});

describe('ReplayRecordedPanel SNAPSHOT recording provenance, observation time, and reading fidelity', () => {
  it('shows exact recording references, UTC replay window with micros, separate mapping-observed UTC, unverified historical mapping, and verbatim per-row timestamps vs Not supplied with no fallbacks', () => {
    const html = renderPanel(readyProps(POPULATED_SNAPSHOT_PAYLOAD));
    const header = nonTableText(html);
    const text = visibleText(html);

    assertNoLiveOrHealthVerdictLabels(html);
    assertRecordingProvenanceShown(html, VALID_RECORDING);
    expect(text).not.toMatch(/no (?:recorded )?snapshot|unavailable/i);

    // Arbitrary-size refs must never lose precision to IEEE-754 numbers.
    expect(text).not.toContain('9007199254740992');
    expect(text).not.toContain('9.007199');
    expect(text).not.toContain('1.844674');

    // Recording header stays separate from per-row reported event_time_candidate values.
    expect(header).not.toContain(RECORDED_EVENT_TIME_OFFSET_MICROS);
    expect(header).not.toContain(RECORDED_EVENT_TIME_OFFSET_NANOS);
    expect(header).not.toContain(RECORDED_EVENT_TIME_BASIC_OFFSET);
    expect(header).not.toContain(RECORDED_EVENT_TIME_NEG_ZERO_OFFSET);

    // Original offsets and sub-millisecond precision survive verbatim (never normalized by JS Date).
    const pressureRow = findSensorRow(html, 'Recorded discharge pressure');
    expect(
      pressureRow.some((c) => c.includes(RECORDED_EVENT_TIME_OFFSET_MICROS))
    ).toBe(true);
    expect(pressureRow.join(' ')).not.toContain('2026-04-12T18:30:44.123Z');
    expect(pressureRow.join(' ')).not.toContain(VALID_RECORDING.replay_as_of);
    expect(pressureRow.join(' ')).not.toContain(
      VALID_RECORDING.mapping_observed_at
    );

    const counterRow = findSensorRow(html, 'Counter reset');
    expect(
      counterRow.some((c) => c.includes(RECORDED_EVENT_TIME_OFFSET_NANOS))
    ).toBe(true);
    expect(counterRow.join(' ')).not.toContain('2026-04-12T15:00:44.987Z');

    // Basic ISO-8601 offset (+0530) rejected by JS Date.parse must survive verbatim.
    const pulseRow = findSensorRow(html, 'Pulse count');
    expect(
      pulseRow.some((c) => c.includes(RECORDED_EVENT_TIME_BASIC_OFFSET))
    ).toBe(true);

    // RFC 3339 -00:00 with trailing fractional zeros must survive verbatim.
    const contactRow = findSensorRow(html, 'Contact switch');
    expect(
      contactRow.some((c) => c.includes(RECORDED_EVENT_TIME_NEG_ZERO_OFFSET))
    ).toBe(true);

    // Rows without event_time_candidate show "Not supplied" and never fall back to replay_as_of or mapping_observed_at.
    for (const name of [
      'Relay contact',
      'Recorded status code',
      'Unobserved active point',
      'Inactive inventory point'
    ]) {
      const row = findSensorRow(html, name);
      expect(row.some((c) => /not supplied/i.test(c))).toBe(true);
      expect(row.join(' ')).not.toContain(VALID_RECORDING.replay_as_of);
      expect(row.join(' ')).not.toContain(VALID_RECORDING.mapping_observed_at);
      expect(row.join(' ')).not.toContain(RECORDED_EVENT_TIME_OFFSET_MICROS);
    }
  });

  it('distinguishes numeric zero, numeric one, boolean false, boolean true, verbatim text, active all-null RECORDED, active NO_DATA, and inactive NO_DATA bindings', () => {
    const html = renderPanel(readyProps(POPULATED_SNAPSHOT_PAYLOAD));
    const rows = tableBodyRows(html);

    expect(rows).toHaveLength(POPULATED_SNAPSHOT_PAYLOAD.sensors.length);

    // Numeric zero must stay "0" and never collapse into missing/no-data/false.
    const zeroRow = findSensorRow(html, 'Counter reset');
    expect(zeroRow.some((cell) => cell === '0' || cell === '0 cycles')).toBe(
      true
    );
    expect(zeroRow.join(' ')).toContain('cycles');
    expect(zeroRow.join(' ')).not.toMatch(/no data|missing|unavailable|false/i);

    // Numeric one must stay "1" and never coerce to boolean true or motor "On".
    const oneRow = findSensorRow(html, 'Pulse count');
    expect(oneRow.some((cell) => cell === '1' || cell === '1 cycles')).toBe(
      true
    );
    expect(oneRow.join(' ')).not.toMatch(/\btrue\b|\bon\b/i);

    // Boolean false must stay "false" and never collapse into missing/no-data/0.
    const falseRow = findSensorRow(html, 'Contact switch');
    expect(falseRow.some((cell) => cell === 'false')).toBe(true);
    expect(falseRow.join(' ')).not.toMatch(/no data|missing|unavailable/i);
    expect(falseRow.some((cell) => cell === '0')).toBe(false);

    // Boolean true must stay "true" and never coerce to "1".
    const trueRow = findSensorRow(html, 'Relay contact');
    expect(trueRow.some((cell) => cell === 'true')).toBe(true);
    expect(trueRow.some((cell) => cell === '1')).toBe(false);

    // Text code "I" must remain verbatim without interpreting plant status codes.
    const textRow = findSensorRow(html, 'Recorded status code');
    expect(textRow.some((cell) => cell === 'I')).toBe(true);
    expect(textRow.join(' ')).not.toMatch(/\bidle\b|\brunning\b/i);

    // Active RECORDED row with all three value slots null and an event time is valid (not Invalid value).
    const nullRecordedRow = findSensorRow(
      html,
      'Null-valued reading with event time'
    );
    expect(nullRecordedRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(nullRecordedRow.join(' ')).not.toMatch(/invalid value/i);
    expect(
      nullRecordedRow.some((cell) =>
        cell.includes(RECORDED_EVENT_TIME_OFFSET_MICROS)
      )
    ).toBe(true);
    expect(
      nullRecordedRow.some((cell) => /^(?:0|false|true)$/.test(cell))
    ).toBe(false);

    // Unobserved active NO_DATA row stays missing beside populated RECORDED rows.
    const absentRow = findSensorRow(html, 'Unobserved active point');
    expect(absentRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(absentRow.join(' ')).toMatch(/no data/i);
    expect(absentRow.some((cell) => /^(?:0|false|true)$/.test(cell))).toBe(
      false
    );

    // Inactive inventory binding remains visible, labeled inactive, and NO_DATA.
    const inactiveRow = findSensorRow(html, 'Inactive inventory point');
    expect(inactiveRow.join(' ')).toMatch(/inactive/i);
    expect(inactiveRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(inactiveRow.join(' ')).toMatch(/no data/i);
    expect(inactiveRow.some((cell) => /^(?:0|false)$/.test(cell))).toBe(false);
  });

  it.each([
    '2021-W53-1T00:00Z',
    '9999-W52-6T00:00Z',
    '2024-01-02T03:04:05+01:00:00.000000'
  ])(
    'withholds a reported time refused by native admission: %s',
    (original) => {
      const html = renderPanel(
        readyProps({
          ...SINGLE_VALID_SNAPSHOT,
          sensors: [
            {
              ...SINGLE_VALID_SNAPSHOT.sensors[0],
              event_time_candidate: original
            }
          ]
        })
      );
      expect(visibleText(html)).toContain('Replay data unavailable.');
      expect(html).not.toContain(VALID_RECORDING.run_id);
    }
  );

  it.each([
    '2026-W12-3T09:45Z',
    '2026-03-18T09+00:00',
    '2020-W53-7T00:00Z',
    '2024-W01-12:34:56Z',
    '2024-W01-123456Z',
    '2024W01212:34Z',
    '2024W011012Z',
    '9999-W52-5T00:00Z',
    '2024-01-02T03:04:05+01:00:00'
  ])(
    'preserves the server-validated original reported time %s without browser date parsing',
    (original) => {
      const payload = {
        ...POPULATED_SNAPSHOT_PAYLOAD,
        sensors: [
          {
            ...POPULATED_SNAPSHOT_PAYLOAD.sensors[0],
            event_time_candidate: original
          }
        ]
      };
      const html = renderPanel(readyProps(payload));
      const row = findSensorRow(html, payload.sensors[0].display_name);
      expect(row).toContain(original);
    }
  );

  it.each(['\u2028', '\u2029'])(
    'keeps the original Unicode date separator in the reported time',
    (separator) => {
      const original = `2026-03-18${separator}09:00:10Z`;
      const html = renderPanel(
        readyProps({
          ...SINGLE_VALID_SNAPSHOT,
          sensors: [
            {
              ...SINGLE_VALID_SNAPSHOT.sensors[0],
              event_time_candidate: original
            }
          ]
        })
      );
      expect(html).toContain(original);
      expect(tableBodyRows(html)).toHaveLength(1);
    }
  );

  it('admits a SNAPSHOT whose active RECORDED row has all three slots null and an original event time without misclassifying as NO_SNAPSHOT', () => {
    const html = renderPanel(readyProps(SOLE_ALL_NULL_RECORDED_SNAPSHOT));
    const text = visibleText(html);

    assertNoLiveOrHealthVerdictLabels(html);
    assertRecordingProvenanceShown(html, VALID_RECORDING);
    expect(text).not.toMatch(/no (?:recorded )?snapshot|unavailable/i);
    expect(tableBodyRows(html)).toHaveLength(1);

    const row = findSensorRow(html, 'Reading ID without typed slot');
    expect(row.some((cell) => cell.includes('—'))).toBe(true);
    expect(row.join(' ')).not.toMatch(/invalid value/i);
    expect(
      row.some((cell) => cell.includes(RECORDED_EVENT_TIME_OFFSET_MICROS))
    ).toBe(true);
    expect(row.some((cell) => /^(?:0|false|true)$/.test(cell))).toBe(false);
  });

  it('preserves long high-precision numeric strings byte-for-byte without IEEE-754 rounding or clipping', () => {
    const preciseSamples: readonly [string, string, string][] = [
      ['Beyond safe int', '9007199254740993', 'counts'],
      ['Trailing decimals', '9007199254740993.012300', 'kPa'],
      ['Tiny decimal', '0.00000000000000000001', 'bar'],
      ['Signed zero', '-0.00', 'm'],
      ['Exponential value', '1.234567890123456789e-12', 'A']
    ];

    const payload = makeSnapshotPayload(
      preciseSamples.map(([displayName, numberText, unit], idx) =>
        makeSnapshotSensor({
          binding_id: 300 + idx,
          display_name: displayName,
          unit,
          binding_active: true,
          state: 'RECORDED',
          numberText,
          event_time_candidate: null
        })
      )
    );

    const html = renderPanel(readyProps(payload));
    const text = visibleText(html);

    expect(text).not.toContain('9007199254740992');
    for (const [displayName, exactText, unit] of preciseSamples) {
      const row = findSensorRow(html, displayName);
      expect(
        row.some(
          (cell) => cell === exactText || cell === `${exactText} ${unit}`
        ),
        `expected exact numeric text "${exactText}" in row for ${displayName}`
      ).toBe(true);
    }
  });

  it('retains per-row Invalid value without displaying raw values for invalid numeric or multi-slot active RECORDED rows', () => {
    const payload = makeSnapshotPayload([
      makeSnapshotSensor({
        binding_id: 400,
        display_name: 'Valid sibling reading',
        unit: 'bar',
        binding_active: true,
        state: 'RECORDED',
        numberText: '42.5',
        event_time_candidate: RECORDED_EVENT_TIME_OFFSET_MICROS
      }),
      makeSnapshotSensor({
        binding_id: 401,
        display_name: 'Conflicting slots',
        unit: 'kPa',
        binding_active: true,
        state: 'RECORDED',
        numberText: '0',
        booleanValue: false,
        textValue: null,
        event_time_candidate: null
      }),
      makeSnapshotSensor({
        binding_id: 402,
        display_name: 'Malformed NaN slot',
        unit: 'kPa',
        binding_active: true,
        state: 'RECORDED',
        numberText: 'NaN',
        event_time_candidate: null
      }),
      makeSnapshotSensor({
        binding_id: 403,
        display_name: 'Malformed Infinity slot',
        unit: 'kPa',
        binding_active: true,
        state: 'RECORDED',
        numberText: 'Infinity',
        event_time_candidate: null
      })
    ]);

    const html = renderPanel(readyProps(payload));
    assertNoLiveOrHealthVerdictLabels(html);
    assertRecordingProvenanceShown(html, VALID_RECORDING);

    const validRow = findSensorRow(html, 'Valid sibling reading');
    expect(
      validRow.some((cell) => cell === '42.5' || cell === '42.5 bar')
    ).toBe(true);

    const conflictRow = findSensorRow(html, 'Conflicting slots');
    const conflictOtherCells = conflictRow.filter(
      (cell) => !cell.includes('Conflicting slots')
    );
    expect(conflictRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(conflictOtherCells.join(' ')).toMatch(/invalid value/i);
    expect(
      conflictOtherCells.some((cell) => /^(?:0(?:\s+kPa)?|false)$/.test(cell))
    ).toBe(false);

    const nanRow = findSensorRow(html, 'Malformed NaN slot');
    const nanOtherCells = nanRow.filter(
      (cell) => !cell.includes('Malformed NaN slot')
    );
    expect(nanRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(nanOtherCells.join(' ')).toMatch(/invalid value/i);
    expect(nanOtherCells.join(' ')).not.toMatch(/\bNaN\b/);

    const infRow = findSensorRow(html, 'Malformed Infinity slot');
    const infOtherCells = infRow.filter(
      (cell) => !cell.includes('Malformed Infinity slot')
    );
    expect(infRow.some((cell) => cell.includes('—'))).toBe(true);
    expect(infOtherCells.join(' ')).toMatch(/invalid value/i);
    expect(infOtherCells.join(' ')).not.toMatch(/\bInfinity\b/);
  });
});

describe('ReplayRecordedPanel complete list rendering without silent truncation', () => {
  it('renders all 120 SNAPSHOT sensors with active RECORDED values and inactive NO_DATA rows (including the 120th inactive member)', () => {
    const count = 120;
    const sensors: readonly ReplaySnapshotSensorContract[] = Object.freeze(
      Array.from({ length: count }, (_, idx) => {
        const ordinal = String(idx + 1).padStart(3, '0');
        const active = idx % 10 !== 9;
        return makeSnapshotSensor({
          binding_id: 1000 + idx,
          display_name: `Recorded channel ${ordinal}`,
          unit: 'kPa',
          binding_active: active,
          state: active ? 'RECORDED' : 'NO_DATA',
          numberText: active ? `1000.${ordinal}` : null,
          booleanValue: null,
          textValue: null,
          event_time_candidate:
            active && idx % 2 === 0
              ? `2026-04-12T18:30:00.${ordinal}000Z`
              : null
        });
      })
    );
    const payload = makeSnapshotPayload(sensors);

    const html = renderPanel(readyProps(payload));
    const text = visibleText(html);
    const rows = tableBodyRows(html);

    assertNoLiveOrHealthVerdictLabels(html);
    assertRecordingProvenanceShown(html, VALID_RECORDING);
    expect(rows).toHaveLength(count);
    expect(text).not.toMatch(
      /showing\s+(?:the\s+)?first\b|truncated|more\s+sensors?\s+hidden/i
    );

    for (let idx = 0; idx < count; idx += 1) {
      const ordinal = String(idx + 1).padStart(3, '0');
      const active = idx % 10 !== 9;
      const row = rows[idx];
      const joined = row.join(' ');

      expect(joined).toContain(`Recorded channel ${ordinal}`);
      if (active) {
        expect(
          row.some(
            (cell) =>
              cell === `1000.${ordinal}` || cell === `1000.${ordinal} kPa`
          ),
          `expected active value 1000.${ordinal} on row ${ordinal}`
        ).toBe(true);
      } else {
        expect(joined).toMatch(/inactive/i);
        expect(row.some((cell) => cell.includes('—'))).toBe(true);
        expect(joined).toMatch(/no data/i);
        expect(row.some((cell) => /not supplied/i.test(cell))).toBe(true);
        expect(joined).not.toContain(`1000.${ordinal}`);
      }
    }
  });
});

describe('ReplayRecordedPanel read-only isolation (no operational actions, route calls, or network writes)', () => {
  it.each<[string, ReplayRecordedPanelProps]>([
    [
      'unavailable state',
      { status: 'unavailable', detail: 'Replay data unavailable.' }
    ],
    ['empty NO_SNAPSHOT payload', readyProps(EMPTY_NO_SNAPSHOT_PAYLOAD)],
    [
      'NO_SNAPSHOT payload with configured bindings',
      readyProps(BINDINGS_NO_SNAPSHOT_PAYLOAD)
    ],
    ['zero-row SNAPSHOT payload', readyProps(ZERO_ROW_SNAPSHOT_PAYLOAD)],
    ['populated SNAPSHOT payload', readyProps(POPULATED_SNAPSHOT_PAYLOAD)]
  ])(
    'renders without AI, anomaly, or work-order actions, route links, or network calls (%s)',
    (_label, props) => {
      const fetchSpy =
        typeof globalThis.fetch === 'function'
          ? vi.spyOn(globalThis, 'fetch').mockImplementation(() => {
              throw new Error('ReplayRecordedPanel must not invoke fetch');
            })
          : null;
      try {
        const html = renderPanel(props);
        assertNoOperationalActionsOrRouteLinks(html);
        if (fetchSpy) expect(fetchSpy).not.toHaveBeenCalled();
      } finally {
        fetchSpy?.mockRestore();
      }
    }
  );
});
