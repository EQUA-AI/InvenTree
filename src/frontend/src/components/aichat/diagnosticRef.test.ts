import { describe, expect, it } from 'vitest';
import { diagnosticTurn, freshDiagnosticDelta } from './diagnosticRef';

const tid = 'thread_synthetic';
const turn = `turn_${'a'.repeat(32)}`;
const ref = `A diagnostic view is available only under current access. The conversation retains a reference, not the report. [Open a freshly authorized diagnostic view](/api/ai/threads/${tid}/turns/${turn}/diagnostic-evidence).`;
const fresh = `${ref}\n\nA fresh, access-checked diagnostic view was requested for this turn.`;
const id = `diag-read:${turn}:response`;

describe('diagnostic display admission', () => {
  it('recognizes an owned reference without granting an automatic read on replay', () => {
    expect(diagnosticTurn(ref, tid)).toBe(turn);
    expect(freshDiagnosticDelta(ref, id, tid)).toBeNull();
    expect(freshDiagnosticDelta(fresh, id, tid)).toBe(ref);
  });
  it('rejects a different thread, assistant message, query, suffix or external link', () => {
    expect(freshDiagnosticDelta(fresh, id, 'thread_other')).toBeNull();
    expect(freshDiagnosticDelta(fresh, 'ordinary-message', tid)).toBeNull();
    for (const corrupted of [
      ref + '\n',
      ref + '?a=1',
      ref.replace('(/api/ai/', '(https://example.invalid/')
    ]) {
      expect(diagnosticTurn(corrupted, tid)).toBeNull();
    }
  });
});
