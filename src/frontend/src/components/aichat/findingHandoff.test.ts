import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import {
  clearFindingHandoff,
  currentFindingReference,
  stageFindingReference,
  validReference
} from './findingHandoff';

const ctx = vi.hoisted(() => ({
  owner: 1,
  active: true,
  host: 'synthetic-site',
  auth: 0,
  generation: 0
}));
vi.mock('../../states/UserState', () => ({
  useUserState: {
    getState: () => ({
      userId: () => ctx.owner,
      isLoggedIn: () => ctx.active,
      authGeneration: ctx.auth
    })
  }
}));
vi.mock('../../states/LocalState', () => ({
  useLocalState: { getState: () => ({ getHost: () => ctx.host }) }
}));
vi.mock('../../states/AIChatState', () => ({
  useAIChatState: { getState: () => ({ sessionGeneration: ctx.generation }) }
}));
const link = () => ({
  reference: 'synthetic-opaque-reference',
  work_id: 7,
  anomaly_id: 4,
  package_id: 'a'.repeat(64),
  expires_at_ms: Date.now() + 5000
});
beforeEach(() => {
  vi.useFakeTimers();
  Object.assign(ctx, {
    owner: 1,
    active: true,
    host: 'synthetic-site',
    auth: 0,
    generation: 0
  });
});
afterEach(() => {
  clearFindingHandoff();
  vi.useRealTimers();
});

it('carries only an unexpired reference for the selected Work', () => {
  const ref = link();
  expect(stageFindingReference(ref)).toBe(true);
  expect(currentFindingReference(9)).toBeUndefined();
  expect(currentFindingReference(7)).toEqual(ref);
  ref.reference = 'changed-after-transfer';
  expect(currentFindingReference(7)?.reference).not.toBe(ref.reference);
  vi.advanceTimersByTime(5000);
  expect(currentFindingReference(7)).toBeUndefined();
});
it.each(['owner', 'active', 'host', 'generation', 'auth'])(
  'discards a reference across the %s boundary',
  (key) => {
    expect(stageFindingReference(link())).toBe(true);
    Object.assign(ctx, {
      [key]: {
        owner: 2,
        active: false,
        host: 'other-site',
        generation: 1,
        auth: 1
      }[key as keyof typeof ctx]
    });
    expect(currentFindingReference(7)).toBeUndefined();
  }
);
it('withholds extra response fields, bad digests and out-of-contract lifetimes', () => {
  const ref = link();
  expect(validReference({ ...ref, raw_message: 'not a handoff field' })).toBe(
    false
  );
  expect(validReference({ ...ref, package_id: 'X'.repeat(64) })).toBe(false);
  expect(validReference({ ...ref, expires_at_ms: Date.now() + 300001 })).toBe(
    false
  );
});
