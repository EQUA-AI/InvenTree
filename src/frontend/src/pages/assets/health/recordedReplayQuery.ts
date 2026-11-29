import { ApiEndpoints } from '@lib/enums/ApiEndpoints';
import { UserRoles } from '@lib/enums/Roles';
import { apiUrl } from '@lib/functions/Api';
import type { UserProps, UserStateProps } from '@lib/types/User';
import {
  type QueryObserverResult,
  hashKey,
  queryOptions
} from '@tanstack/react-query';
import type { AxiosInstance } from 'axios';
import { parseRecordedReplayPayload } from './recordedReplayPayload';

type ReplayTarget = { host: string; machineId: number; clientId: number };
type ReplaySession = Pick<
  UserStateProps,
  'authStatus' | 'is_authed' | 'authGeneration' | 'hasViewRole'
> & {
  user:
    | Pick<
        UserProps,
        'pk' | 'groups' | 'roles' | 'permissions' | 'is_staff' | 'is_superuser'
      >
    | undefined;
};

function validPk(pk: number) {
  return Number.isSafeInteger(pk) && pk > 0;
}

export function recordedReplayScopeKey(
  target: ReplayTarget,
  session: ReplaySession
) {
  const { user } = session;
  if (
    session.authStatus !== 'authenticated' ||
    !session.is_authed ||
    !user ||
    !validPk(user.pk) ||
    !validPk(target.machineId) ||
    !validPk(target.clientId) ||
    !session.hasViewRole(UserRoles.work_order)
  )
    return null;

  return hashKey([
    target.host,
    target.clientId,
    target.machineId,
    session.authGeneration,
    user.pk,
    user.groups,
    user.roles,
    user.permissions,
    user.is_staff,
    user.is_superuser
  ]);
}

// gcTime: 0 still leaves a tick in which another observer could reuse a key.
let nextReaderId = 0;

// TanStack may revert state to the previous success on cancellation. Keep
// the attempt that produced each response tied to this disclosure instance.
type RecordedRead = { payload: unknown; current: () => boolean };

export function recordedReplayQuery(
  api: AxiosInstance,
  host: string,
  machineId: number
) {
  return queryOptions({
    queryKey: ['machine-health-recorded-replay', machineId, ++nextReaderId],
    queryFn: async ({ signal, client, queryKey }): Promise<RecordedRead> => {
      if (!validPk(machineId)) throw new Error('Invalid machine');
      const response = await api
        .get<unknown>(
          apiUrl(ApiEndpoints.machine_health_recorded_replay, machineId),
          { baseURL: host, signal }
        )
        .catch(() => null);
      if (
        response?.status !== 200 ||
        !parseRecordedReplayPayload(response.data)
      ) {
        throw new Error('Recorded replay unavailable');
      }
      const cache = client.getQueryCache();
      const query = cache.find({ queryKey, exact: true });
      if (!query || signal.aborted)
        throw new Error('Recorded replay unavailable');
      // A refetch can pause *before* queryFn runs. Revoke this result at the
      // cache's fetch event, so a later cancellation cannot restore it. The
      // listener is one-shot, including when a closed reader is collected.
      let current = true;
      const stop = cache.subscribe((event) => {
        if (event.query !== query) return;
        if (
          event.type === 'removed' ||
          (event.type === 'updated' &&
            (event.action.type === 'fetch' ||
              event.action.type === 'invalidate'))
        ) {
          current = false;
          stop();
        }
      });
      return {
        payload: response.data,
        current: () => current && !signal.aborted
      };
    },
    gcTime: 0,
    initialData: undefined,
    placeholderData: undefined,
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: 'always',
    refetchOnReconnect: 'always',
    throwOnError: false
  });
}

type ReplayView =
  | { status: 'loading' }
  | { status: 'unavailable' }
  | { status: 'ready'; payload: unknown };

export function recordedReplayView(
  result: Pick<
    QueryObserverResult<RecordedRead>,
    'fetchStatus' | 'status' | 'isPlaceholderData' | 'data'
  >
): ReplayView {
  if (result.fetchStatus === 'fetching') return { status: 'loading' };
  if (
    result.fetchStatus !== 'idle' ||
    result.status !== 'success' ||
    result.isPlaceholderData ||
    !result.data?.current()
  ) {
    return { status: 'unavailable' };
  }
  return { status: 'ready', payload: result.data.payload };
}
