import {
  QueryClient,
  QueryObserver,
  onlineManager
} from '@tanstack/react-query';
import axios, { type InternalAxiosRequestConfig } from 'axios';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  recordedReplayQuery,
  recordedReplayScopeKey,
  recordedReplayView
} from './recordedReplayQuery';

const target = { host: 'https://site-a.invalid', clientId: 4, machineId: 17 };
const actor = {
  pk: 8,
  groups: [],
  roles: { work_order: ['view'] },
  permissions: {},
  is_staff: false,
  is_superuser: false
};
const session = {
  authStatus: 'authenticated' as const,
  is_authed: true,
  authGeneration: 2,
  user: actor,
  hasViewRole: (role: string) => role === 'work_order'
};

describe('recorded replay disclosure scope', () => {
  it('admits native Work view only with a settled authenticated actor', () => {
    expect(recordedReplayScopeKey(target, session)).toEqual(expect.any(String));
    for (const authStatus of [
      'unknown',
      'checking',
      'unavailable',
      'unauthenticated'
    ] as const) {
      expect(
        recordedReplayScopeKey(target, { ...session, authStatus })
      ).toBeNull();
    }
    for (const change of [
      { is_authed: false },
      { user: undefined },
      { user: { ...actor, pk: 0 } },
      { hasViewRole: () => false }
    ]) {
      expect(
        recordedReplayScopeKey(target, { ...session, ...change })
      ).toBeNull();
    }
  });

  it('changes disclosure identity when any one native scope coordinate changes', () => {
    const original = recordedReplayScopeKey(target, session);
    expect(
      recordedReplayScopeKey({ ...target }, { ...session, user: { ...actor } })
    ).toBe(original);
    const changed = [
      ...[
        { host: 'https://site-b.invalid' },
        { clientId: 5 },
        { machineId: 18 }
      ].map((change) =>
        recordedReplayScopeKey({ ...target, ...change }, session)
      ),
      recordedReplayScopeKey(target, { ...session, authGeneration: 3 }),
      ...[
        { pk: 9 },
        { groups: [1] },
        { permissions: { part: ['view'] } },
        { roles: { ...actor.roles, part: ['view'] } }
      ].map((change) =>
        recordedReplayScopeKey(target, {
          ...session,
          user: { ...actor, ...change }
        })
      )
    ];
    for (const key of changed) {
      expect(key).toEqual(expect.any(String));
      expect(key).not.toBe(original);
    }
  });
});

const empty = {
  mode: 'RECORDED_REPLAY',
  is_live: false,
  state: 'NO_SNAPSHOT',
  sensors: []
};
const success = { status: 200, data: empty };
type Reply = { status: number; data: unknown };

function heldReply() {
  let resolve!: (reply: Reply) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<Reply>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

// Only the wire is scripted. Axios builds the request; the installed QueryObserver
// owns fetching, stale data, cancellation and cache collection as in the open reader.
function transport(...replies: (Reply | Promise<Reply>)[]) {
  const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => {
    const next = replies.shift();
    if (!next) throw new Error('Unexpected replay request');
    return { ...(await next), config, statusText: '', headers: {} };
  });
  return { api: axios.create({ adapter }), adapter };
}

const client = new QueryClient({
  defaultOptions: { queries: { retry: 2, retryDelay: 0 } }
});
const closers: (() => void)[] = [];
afterEach(() => {
  for (const close of closers.splice(0)) close();
  client.clear();
});

function open(api: ReturnType<typeof axios.create>) {
  const options = recordedReplayQuery(api, target.host, target.machineId);
  const observer = new QueryObserver(client, options);
  const close = observer.subscribe(() => {});
  closers.push(close);
  return {
    observer,
    close,
    view: () => recordedReplayView(observer.getCurrentResult())
  };
}

describe('open recorded replay reader', () => {
  it('withholds a previous 200 during refetch, after a 503 and throughout manual retry', async () => {
    const failed = heldReply();
    const retry = heldReply();
    const { api, adapter } = transport(success, failed.promise, retry.promise);
    const { observer, view } = open(api);
    expect(view()).toEqual({ status: 'loading' });
    await vi.waitFor(() =>
      expect(view()).toEqual({ status: 'ready', payload: empty })
    );
    const request = adapter.mock.calls[0]?.[0];
    expect(request).toMatchObject({
      method: 'get',
      baseURL: target.host,
      url: '/api/machine-health/machines/17/health/recorded-replay/'
    });
    expect(request?.params).toBeUndefined();

    const refetch = observer.refetch();
    expect(view()).toEqual({ status: 'loading' });
    failed.reject(
      Object.assign(new Error('private transport diagnostic'), {
        response: { status: 503 }
      })
    );
    await refetch;
    expect(view()).toEqual({ status: 'unavailable' });
    expect(adapter).toHaveBeenCalledTimes(2);

    const retried = observer.refetch();
    expect(view()).toEqual({ status: 'loading' });
    const fresh = {
      ...empty,
      sensors: [
        {
          binding_id: 2,
          display_name: 'New binding',
          unit: 'V',
          binding_active: true,
          state: 'NO_DATA',
          numberText: null,
          booleanValue: null,
          textValue: null
        }
      ]
    };
    retry.resolve({ status: 200, data: fresh });
    await retried;
    expect(view()).toEqual({ status: 'ready', payload: fresh });
    expect(adapter).toHaveBeenCalledTimes(3);
  });

  it.each([201, 204, 206, 401, 403, 404, 503])(
    'never admits a fulfilled %i, even with a success-shaped body',
    async (status) => {
      const { api, adapter } = transport({ status, data: empty });
      const reader = open(api);
      await vi.waitFor(() =>
        expect(reader.view()).toEqual({ status: 'unavailable' })
      );
      expect(adapter).toHaveBeenCalledTimes(1);
    }
  );

  it('does not restore a superseded success if an in-flight recheck is cancelled while still observed', async () => {
    const held = heldReply();
    const { api } = transport(success, held.promise, success);
    const { observer, view } = open(api);
    await vi.waitFor(() =>
      expect(view()).toEqual({ status: 'ready', payload: empty })
    );
    const inflight = observer.refetch();
    expect(view()).toEqual({ status: 'loading' });
    await client.cancelQueries();
    held.resolve(success);
    await inflight;
    expect(view()).toEqual({ status: 'unavailable' });
    await observer.refetch();
    expect(view()).toEqual({ status: 'ready', payload: empty });
  });

  it('refuses malformed HTTP 200 at the read boundary and permits a fresh retry', async () => {
    const { api } = transport(
      { status: 200, data: { ...empty, internal_detail: 'not public' } },
      success
    );
    const { observer, view } = open(api);
    await vi.waitFor(() => expect(view()).toEqual({ status: 'unavailable' }));
    expect(observer.getCurrentResult().data).toBeUndefined();
    await observer.refetch();
    expect(view()).toEqual({ status: 'ready', payload: empty });
  });

  it('cannot restore old evidence after cancelling a recheck before transport starts', async () => {
    const previous = onlineManager.isOnline();
    const { api, adapter } = transport(success, success);
    const { observer, view } = open(api);
    try {
      await vi.waitFor(() =>
        expect(view()).toEqual({ status: 'ready', payload: empty })
      );
      onlineManager.setOnline(false);
      const recheck = observer.refetch();
      expect(observer.getCurrentResult().fetchStatus).toBe('paused');
      expect(adapter).toHaveBeenCalledTimes(1);
      await client.cancelQueries();
      await recheck;
      expect(view()).toEqual({ status: 'unavailable' });
      onlineManager.setOnline(true);
      await observer.refetch();
      expect(view()).toEqual({ status: 'ready', payload: empty });
      expect(adapter).toHaveBeenCalledTimes(2);
    } finally {
      onlineManager.setOnline(previous);
    }
  });

  it('does not disclose a prior success while its refetch is paused', async () => {
    const wasOnline = onlineManager.isOnline();
    const { api } = transport(success);
    const { observer, view } = open(api);
    try {
      await vi.waitFor(() =>
        expect(view()).toEqual({ status: 'ready', payload: empty })
      );
      onlineManager.setOnline(false);
      const paused = observer.refetch();
      expect(observer.getCurrentResult().fetchStatus).toBe('paused');
      expect([{ status: 'unavailable' }, { status: 'loading' }]).toContainEqual(
        view()
      );
      await client.cancelQueries();
      await paused;
    } finally {
      onlineManager.setOnline(wasOnline);
    }
  });

  it('reopens without showing the prior read, aborts on close and collects the result', async () => {
    const late = heldReply();
    const { api, adapter } = transport(success, late.promise);
    const first = open(api);
    await vi.waitFor(() =>
      expect(first.view()).toEqual({ status: 'ready', payload: empty })
    );
    first.close();
    const second = open(api); // same scope, before the zero-delay GC timer can fire
    expect(second.view()).toEqual({ status: 'loading' });
    await vi.waitFor(() => expect(adapter).toHaveBeenCalledTimes(2));
    const signal = adapter.mock.calls[1]?.[0].signal;
    expect(signal?.aborted).toBe(false);
    second.close();
    expect(signal?.aborted).toBe(true);
    late.resolve(success);
    await vi.waitFor(() =>
      expect(client.getQueryCache().getAll()).toHaveLength(0)
    );
  });
});
