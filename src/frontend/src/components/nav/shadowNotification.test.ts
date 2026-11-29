import { describe, expect, it } from 'vitest';
import {
  SHADOW_CANDIDATE_CATEGORY,
  isShadowCandidate
} from './shadowNotification';

describe('isShadowCandidate', () => {
  it('labels only the Foundry shadow-candidate category', () => {
    expect(isShadowCandidate({ category: SHADOW_CANDIDATE_CATEGORY })).toBe(
      true
    );
    // Operational alarms keep their own presentation.
    expect(
      isShadowCandidate({ category: 'machine_health.critical_alarm' })
    ).toBe(false);
    expect(isShadowCandidate({})).toBe(false);
    expect(isShadowCandidate(undefined as any)).toBe(false);
  });
});
