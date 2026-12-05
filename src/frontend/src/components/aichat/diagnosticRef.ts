/** Opaque references only. Never take a URL, actor, machine or grant from chat text. */
export const diagnosticBoundaryEvent = 'aimms:diagnostic-view-invalidated';
const marker =
  'A diagnostic view is available only under current access. The conversation retains a reference, not the report.';
const freshSuffix =
  '\n\nA fresh, access-checked diagnostic view was requested for this turn.';

export function diagnosticTurn(content: string, threadId: string | null) {
  if (!threadId || !/^[a-zA-Z0-9_-]{1,80}$/.test(threadId)) return null;
  const prefix = `${marker} [Open a freshly authorized diagnostic view](/api/ai/threads/${threadId}/turns/`;
  if (!content.startsWith(prefix)) return null;
  const match = /^(turn_[a-f0-9]{32})\/diagnostic-evidence\)\.$/.exec(
    content.slice(prefix.length)
  );
  return match && match[0] === content.slice(prefix.length) ? match[1] : null;
}

/** Only an identified, fresh server turn grants one automatic opening. A
 * reloaded/replayed reference can only be opened by a new explicit click. */
export function freshDiagnosticDelta(
  chunk: string,
  wireId: string | undefined,
  threadId: string
) {
  if (!chunk.endsWith(freshSuffix)) return null;
  const reference = chunk.slice(0, -freshSuffix.length);
  const turn = diagnosticTurn(reference, threadId);
  return turn && wireId === `diag-read:${turn}:response` ? reference : null;
}

export interface Opening {
  take: () => boolean;
}
