import { useAIChatState } from '../../states/AIChatState';
import { useLocalState } from '../../states/LocalState';
import { useUserState } from '../../states/UserState';

export type FindingReference = Readonly<{
  reference: string;
  work_id: number;
  anomaly_id: number;
  package_id: string;
  expires_at_ms: number;
}>;
export function validReference(v: unknown): v is FindingReference {
  if (!v || typeof v !== 'object' || Object.keys(v).length !== 5) return false;
  const r = v as FindingReference;
  return (
    typeof r.reference === 'string' &&
    r.reference.length > 0 &&
    r.reference.length <= 4096 &&
    Number.isSafeInteger(r.work_id) &&
    r.work_id > 0 &&
    Number.isSafeInteger(r.anomaly_id) &&
    r.anomaly_id > 0 &&
    typeof r.package_id === 'string' &&
    /^[0-9a-f]{64}$/.test(r.package_id) &&
    Number.isSafeInteger(r.expires_at_ms) &&
    r.expires_at_ms > Date.now() &&
    r.expires_at_ms <= Date.now() + 300000
  );
}
// An explicit hand-off contains no report, numbers from telemetry, notes or grants.
// Never put the signed reference in URL/history/clipboard, a query cache or browser storage.
let staged:
  | {
      ref: FindingReference;
      owner: number;
      host: string;
      generation: number;
      authGeneration: number;
    }
  | undefined;
let deadline: ReturnType<typeof setTimeout> | undefined;
export function clearFindingHandoff() {
  clearTimeout(deadline);
  staged = undefined;
}
export function stageFindingReference(ref: FindingReference) {
  clearFindingHandoff();
  const user = useUserState.getState();
  const owner = user.userId();
  if (
    !validReference(ref) ||
    !user.isLoggedIn() ||
    owner === undefined ||
    !Number.isSafeInteger(owner) ||
    owner <= 0
  )
    return false;
  staged = {
    ref: Object.freeze({
      reference: ref.reference,
      work_id: ref.work_id,
      anomaly_id: ref.anomaly_id,
      package_id: ref.package_id,
      expires_at_ms: ref.expires_at_ms
    }),
    owner,
    authGeneration: user.authGeneration,
    host: useLocalState.getState().getHost(),
    generation: useAIChatState.getState().sessionGeneration
  };
  deadline = setTimeout(clearFindingHandoff, ref.expires_at_ms - Date.now());
  return true;
}
export function currentFindingReference(
  work: number
): FindingReference | undefined {
  if (!staged) return undefined;
  if (
    !validReference(staged.ref) ||
    !useUserState.getState().isLoggedIn() ||
    staged.owner !== useUserState.getState().userId() ||
    staged.authGeneration !== useUserState.getState().authGeneration ||
    staged.host !== useLocalState.getState().getHost() ||
    staged.generation !== useAIChatState.getState().sessionGeneration
  ) {
    clearFindingHandoff();
    return undefined;
  }
  return staged.ref.work_id === work ? staged.ref : undefined;
}
