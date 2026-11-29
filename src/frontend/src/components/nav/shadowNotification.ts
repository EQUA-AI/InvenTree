/** Feed category of Foundry recorded-data SHADOW threshold candidates. */
export const SHADOW_CANDIDATE_CATEGORY = 'foundry.shadow_threshold_candidate';

/**
 * A shadow candidate is a recorded-data observation, not a confirmed fault or
 * live alarm, and is labelled as such wherever the feed is shown.
 */
export function isShadowCandidate(notification: {
  category?: unknown;
}): boolean {
  return notification?.category === SHADOW_CANDIDATE_CATEGORY;
}
