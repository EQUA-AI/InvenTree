import { describe, expect, it, vi } from 'vitest';
import {
  applyFrame,
  displayed,
  followLatest,
  type Image,
  type Display
} from './liveTelemetry';

const target = { client: '2', machine: '3' };
const id = 'a'.repeat(64);
const nextId = 'b'.repeat(64);
const row = {
  binding: '4',
  label: 'Level',
  unit: 'm',
  freshness: 'FRESH',
  quality: 'GOOD',
  value: 0,
  observed_at: '2030-01-01T00:00:00.000001Z',
  expires_ms: 1893456005000,
  seq: '9223372036854775807'
};
const body = {
  ...target,
  v: 1,
  cursor: id,
  previous: null,
  rows: [row],
  removed: [],
  server_ms: 1893456001000
};
function snap(): Image {
  return applyFrame(null, 'snapshot', id, body, target);
}

describe('live display protocol', () => {
  it('clears the visible image on revocation and never starts another read', async () => {
    const calls: Display[] = [];
    const first = `id: ${id}\nevent: snapshot\ndata: ${JSON.stringify(body)}\n\n`;
    const peer = vi.fn(
      async () =>
        new Response(first + 'event: revoked\ndata: {}\n\n', {
          headers: { 'Content-Type': 'text/event-stream' }
        })
    );
    let done!: () => void;
    const denied = new Promise<void>((resolve) => {
      done = resolve;
    });
    const stop = followLatest(
      '/example',
      target,
      (d) => {
        calls.push(d);
        if (d.status === 'denied') done();
      },
      peer
    );
    try {
      await denied;
      expect(calls.map((d) => d.status)).toEqual([
        'connecting',
        'live',
        'denied'
      ]);
      expect(calls.at(-1)?.image).toBeNull();
      expect(peer).toHaveBeenCalledTimes(1);
    } finally {
      stop();
    }
  });
  it('does not publish a late response after the machine reader was closed', async () => {
    let accept!: (r: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      accept = resolve;
    });
    const seen: Display[] = [];
    const stop = followLatest(
      '/example',
      target,
      (d) => seen.push(d),
      () => pending
    );
    stop();
    accept(new Response(null, { status: 404 }));
    await pending;
    await Promise.resolve();
    expect(seen).toEqual([{ status: 'connecting', image: null }]);
  });
  it('caps transient retries and selects polling with no live values', async () => {
    vi.useFakeTimers();
    const seen: Display[] = [];
    const peer = vi.fn(async () => new Response(null, { status: 503 }));
    const stop = followLatest('/example', target, (d) => seen.push(d), peer);
    try {
      await vi.advanceTimersByTimeAsync(120000);
      expect(peer).toHaveBeenCalledTimes(6);
      expect(seen).toContainEqual({ status: 'reconnecting', image: null });
      expect(seen.at(-1)).toEqual({ status: 'unavailable', image: null });
    } finally {
      stop();
      vi.useRealTimers();
    }
  });
  it('keeps a genuine zero and full sequence but expires it even without a delta', () => {
    const live = snap().rows.get('4')!;
    expect(live.seq).toBe('9223372036854775807');
    expect(displayed(live, body.server_ms)).toEqual({
      state: 'FRESH',
      value: 0
    });
    expect(displayed(live, row.expires_ms)).toEqual({
      state: 'STALE',
      value: null
    });
    expect(displayed({ ...live, quality: 'BAD' }, body.server_ms)).toEqual({
      state: 'FRESH',
      value: null
    });
  });
  it('rejects a foreign machine, tenant and wrong previous cursor', () => {
    for (const bad of [{ machine: '9' }, { client: '9' }])
      expect(() =>
        applyFrame(null, 'snapshot', id, { ...body, ...bad }, target)
      ).toThrow();
    expect(() =>
      applyFrame(
        snap(),
        'delta',
        nextId,
        { ...body, cursor: nextId, previous: nextId },
        target
      )
    ).toThrow();
  });
  it('replaces the entire image on a gap and never resumes without the matching baseline', () => {
    const empty = applyFrame(
      snap(),
      'resync',
      nextId,
      { ...body, cursor: nextId, rows: [] },
      target
    );
    expect(empty.rows.size).toBe(0);
    const resume = { ...body, rows: [], previous: id };
    expect(
      applyFrame(snap(), 'resume', id, resume, target).rows.get('4')?.value
    ).toBe(0);
    expect(() => applyFrame(empty, 'resume', id, resume, target)).toThrow();
    expect(() => applyFrame(null, 'resume', id, resume, target)).toThrow();
  });
  it('rejects a regressing large sequence at the same observed microsecond', () => {
    expect(() =>
      applyFrame(
        snap(),
        'delta',
        nextId,
        {
          ...body,
          cursor: nextId,
          previous: id,
          rows: [{ ...row, seq: '9223372036854775806' }]
        },
        target
      )
    ).toThrow();
  });
});
