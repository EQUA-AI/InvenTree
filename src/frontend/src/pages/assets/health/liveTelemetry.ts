export type LiveTarget = { client: string; machine: string };
export type Reading = {
  binding: string;
  label: string;
  unit: string;
  freshness: 'FRESH' | 'STALE' | 'MISSING';
  quality: 'GOOD' | 'BAD' | 'UNCERTAIN' | 'UNKNOWN' | null;
  value: number | string | null;
  observed_at: string | null;
  seq: string | null;
  expires_ms: number | null;
};
export type Image = {
  cursor: string;
  rows: ReadonlyMap<string, Reading>;
  serverMs: number;
  receivedAt: number;
};
export type LiveStatus =
  | 'off'
  | 'connecting'
  | 'live'
  | 'reconnecting'
  | 'unavailable'
  | 'denied';
export type Display = { status: LiveStatus; image: Image | null };
const hex = /^[0-9a-f]{64}$/;
const pk = /^[1-9]\d{0,18}$/;
const sequence = /^(0|[1-9]\d{0,18})$/;
const instant = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$/;
const MAX_ROWS = 256;
function obj(x: unknown): x is Record<string, unknown> {
  return typeof x === 'object' && x !== null && !Array.isArray(x);
}
function check(ok: unknown): asserts ok {
  if (!ok) throw new Error('Invalid live telemetry');
}
function reading(x: unknown): Reading {
  check(
    obj(x) &&
      typeof x.binding === 'string' &&
      pk.test(x.binding) &&
      typeof x.label === 'string' &&
      x.label.length <= 1020 &&
      typeof x.unit === 'string' &&
      x.unit.length <= 128
  );
  if (x.freshness === 'FRESH') {
    check(
      typeof x.seq === 'string' &&
        sequence.test(x.seq) &&
        x.seq.padStart(19, '0') <= '9223372036854775807' &&
        typeof x.observed_at === 'string' &&
        instant.test(x.observed_at) &&
        Number.isFinite(Date.parse(x.observed_at)) &&
        Number.isSafeInteger(x.expires_ms) &&
        ['GOOD', 'BAD', 'UNKNOWN', 'UNCERTAIN'].includes(String(x.quality)) &&
        (Number.isFinite(x.value) ||
          (typeof x.value === 'string' && x.value.length <= 1024) ||
          (x.value === null && x.quality !== 'GOOD'))
    );
  } else {
    check(
      (x.freshness === 'MISSING' || x.freshness === 'STALE') &&
        [x.seq, x.observed_at, x.quality, x.expires_ms, x.value].every(
          (v) => v === null
        )
    );
  }
  return {
    binding: x.binding,
    label: x.label,
    unit: x.unit,
    freshness: x.freshness,
    quality: x.quality,
    value: x.value,
    observed_at: x.observed_at,
    seq: x.seq,
    expires_ms: x.expires_ms
  } as Reading;
}

export function displayed(row: Reading, now: number) {
  const state =
    row.freshness === 'FRESH' &&
    (row.expires_ms === null || now >= row.expires_ms)
      ? 'STALE'
      : row.freshness;
  return {
    state,
    value: state === 'FRESH' && row.quality === 'GOOD' ? row.value : null
  };
}

export function applyFrame(
  prior: Image | null,
  kind: string,
  id: string,
  msg: unknown,
  target: LiveTarget
): Image {
  check(
    obj(msg) &&
      msg.v === 1 &&
      msg.client === target.client &&
      msg.machine === target.machine &&
      hex.test(id) &&
      msg.cursor === id &&
      Array.isArray(msg.rows) &&
      msg.rows.length <= MAX_ROWS &&
      Array.isArray(msg.removed) &&
      msg.removed.length <= MAX_ROWS &&
      typeof msg.server_ms === 'number' &&
      Number.isSafeInteger(msg.server_ms)
  );
  if (kind === 'resume' || kind === 'heartbeat') {
    check(
      prior &&
        prior.cursor === id &&
        msg.previous === id &&
        !msg.rows.length &&
        !msg.removed.length
    );
    return { ...prior, serverMs: msg.server_ms, receivedAt: performance.now() };
  }
  const replace = kind === 'snapshot' || kind === 'resync';
  check(
    replace
      ? msg.previous === null && !msg.removed.length
      : kind === 'delta' &&
          prior &&
          msg.previous === prior.cursor &&
          id !== prior.cursor
  );
  const rows = new Map<string, Reading>(replace ? [] : prior?.rows);
  const seen = new Set<string>();
  for (const key of msg.removed) {
    check(typeof key === 'string' && pk.test(key) && rows.delete(key));
    seen.add(key);
  }
  for (const cell of msg.rows) {
    const r = reading(cell);
    check(!seen.has(r.binding));
    seen.add(r.binding);
    const old = rows.get(r.binding);
    if (old?.observed_at && old.seq && r.observed_at && r.seq) {
      check(
        r.observed_at > old.observed_at ||
          (r.observed_at === old.observed_at &&
            r.seq.padStart(19, '0') > old.seq.padStart(19, '0'))
      );
    }
    rows.set(r.binding, r);
  }
  check(rows.size <= MAX_ROWS);
  return {
    cursor: id,
    rows,
    serverMs: msg.server_ms,
    receivedAt: performance.now()
  };
}

// Closed, bounded subset of SSE used by this server: one JSON data line per event.
async function consume(
  response: Response,
  handle: (event: string, id: string, data: unknown) => void
) {
  check(
    response.headers.get('Content-Type')?.split(';')[0] ===
      'text/event-stream' && response.body
  );
  const reader = response.body.getReader();
  const utf8 = new TextDecoder('utf-8', { fatal: true });
  let buffer = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      buffer += utf8.decode(value, { stream: true });
      // The server emits LF. Normalize after joining so CRLF split across chunks also works.
      buffer = buffer.replace(/\r\n/g, '\n');
      let end = buffer.indexOf('\n\n');
      while (end !== -1) {
        check(end <= 2_097_152);
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const data = /^data: (.+)$/m.exec(block);
        if (data)
          handle(
            /^event: (\w+)$/m.exec(block)?.[1] ?? '',
            /^id: ([a-f0-9]{64})$/m.exec(block)?.[1] ?? '',
            JSON.parse(data[1])
          );
        end = buffer.indexOf('\n\n');
      }
      check(buffer.length <= 2_097_152);
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function followLatest(
  url: string,
  target: LiveTarget,
  publish: (next: Display) => void,
  transport: typeof fetch = fetch
) {
  let stopped = false,
    timer: ReturnType<typeof setTimeout> | undefined,
    watchdog: ReturnType<typeof setTimeout> | undefined;
  let active: AbortController | null = null,
    baseline: Image | null = null,
    failures = 0;
  const hide = (status: LiveStatus) => publish({ status, image: null });
  async function open() {
    if (stopped) return;
    const controller = new AbortController();
    active = controller;
    const started = performance.now();
    let admitted = false,
      retryAfter = 0;
    const alive = () =>
      !stopped && active === controller && !controller.signal.aborted;
    const arm = () => {
      clearTimeout(watchdog);
      watchdog = setTimeout(() => {
        if (alive()) {
          hide('reconnecting');
          controller.abort();
        }
      }, 15_000);
    };
    arm();
    try {
      const response = await transport(url, {
        signal: controller.signal,
        credentials: 'same-origin',
        mode: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: {
          Accept: 'text/event-stream',
          ...(baseline ? { 'Last-Event-ID': baseline.cursor } : {})
        }
      });
      if (!alive()) return;
      if ([401, 403, 404].includes(response.status)) {
        stopped = true;
        baseline = null;
        hide('denied');
        return;
      }
      const retry = response.headers.get('Retry-After');
      if (retry && /^\d{1,3}$/.test(retry))
        retryAfter = Math.min(60, Number(retry)) * 1000;
      check(response.status === 200);
      await consume(response, (kind, id, data) => {
        if (!alive()) return;
        if (kind === 'revoked') {
          stopped = true;
          baseline = null;
          hide('denied');
          controller.abort();
          return;
        }
        if (kind === 'rescope') {
          baseline = null;
          throw new Error('New scope required');
        }
        if (kind === 'unavailable' || kind === 'rotate')
          throw new Error('Reconnect');
        try {
          check(
            admitted
              ? ['delta', 'heartbeat'].includes(kind)
              : ['snapshot', 'resync', 'resume'].includes(kind)
          );
          baseline = applyFrame(baseline, kind, id, data, target);
        } catch {
          baseline = null;
          throw new Error('Fresh snapshot required');
        }
        // A flapping peer that immediately ends each snapshot must not reset the retry budget.
        if (admitted && performance.now() - started >= 6000) failures = 0;
        admitted = true;
        arm();
        publish({ status: 'live', image: baseline });
      });
    } catch {
      /* No response text, readings, URL parameters or credential diagnostics are logged. */
    } finally {
      clearTimeout(watchdog);
      controller.abort();
      if (!stopped && active === controller) {
        active = null;
        failures++;
        if (failures >= 6) {
          baseline = null;
          hide('unavailable');
        } else {
          hide('reconnecting');
          timer = setTimeout(
            open,
            Math.max(
              retryAfter,
              Math.min(30_000, 1000 * 2 ** (failures - 1)) *
                (0.5 + Math.random() * 0.5)
            )
          );
        }
      }
    }
  }
  hide('connecting');
  void open();
  return () => {
    stopped = true;
    active?.abort();
    active = null;
    baseline = null;
    clearTimeout(timer);
    clearTimeout(watchdog);
  };
}
