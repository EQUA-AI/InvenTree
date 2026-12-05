import { ApiEndpoints } from '@lib/enums/ApiEndpoints';
import { apiUrl } from '@lib/functions/Api';
import { t } from '@lingui/core/macro';
import { Button, Group, Paper, Stack, Table, Text, Title } from '@mantine/core';
import { useEffect, useId, useMemo, useState } from 'react';
import { useLocalState } from '../../../states/LocalState';
import { useUserState } from '../../../states/UserState';
import { StatusBadge } from './StatusBadge';
import { Timestamp } from './Timestamp';
import { type Display, displayed, followLatest } from './liveTelemetry';
import { recordedReplayScopeKey } from './recordedReplayQuery';

const OFF: Display = { status: 'off', image: null };

export function useMachineLiveTelemetry(
  machineId: number,
  clientId: number | null,
  enabled: boolean
) {
  const host = useLocalState((s) => s.getHost());
  // This is only the settled host/actor/permission identity. Never open a replay reader.
  const scope = useUserState((s) =>
    enabled && clientId !== null
      ? recordedReplayScopeKey({ machineId, clientId, host }, s)
      : null
  );
  const [attempt, setAttempt] = useState(0);
  const generation = useMemo(() => ({ scope, attempt }), [scope, attempt]);
  const [view, setView] = useState<{
    generation: typeof generation;
    data: Display;
  } | null>(null);
  useEffect(() => {
    if (!generation.scope || clientId === null) {
      setView(null);
      return;
    }
    // A new generation already renders Connecting. Don't schedule a second
    // Health render before its first snapshot; null also drops any old image.
    const update = (data: Display) =>
      setView(data.status === 'connecting' ? null : { generation, data });
    try {
      const url = new URL(
        apiUrl(ApiEndpoints.machine_health_stream, machineId),
        host || window.location.origin
      );
      // Never forward a session/authorization header to a configured remote host. Native REST remains available.
      if (
        url.origin !== window.location.origin ||
        typeof ReadableStream === 'undefined'
      )
        throw new Error();
      return followLatest(
        url.href,
        { machine: String(machineId), client: String(clientId) },
        update
      );
    } catch {
      update({ status: 'unavailable', image: null });
    }
  }, [generation, clientId, host, machineId]);
  // Don't display the previous render's data while the new effect has yet to clean up.
  const data: Display = !scope
    ? OFF
    : view?.generation === generation
      ? view.data
      : { status: 'connecting', image: null };
  return { data, scope, retry: () => setAttempt((n) => n + 1) };
}

export function MachineLiveReadings({
  data,
  retry
}: { data: Display; retry: () => void }) {
  const id = useId();
  // The parent renders from its one-second page clock; the freshness deadline belongs to the server.
  const image = data.image;
  const estimatedNow = image
    ? image.serverMs + Math.max(0, performance.now() - image.receivedAt)
    : 0;
  if (data.status === 'off') return null;
  const live = data.status === 'live' && image !== null;
  const status = live
    ? t`Connected`
    : data.status === 'denied'
      ? t`Access changed`
      : data.status === 'connecting'
        ? t`Connecting`
        : data.status === 'unavailable'
          ? t`Unavailable`
          : t`Reconnecting`;
  return (
    <Paper component='section' aria-labelledby={id} withBorder p='sm'>
      <Stack gap='xs'>
        <Group justify='space-between'>
          <Title id={id} order={4}>{t`Live sensor readings`}</Title>
          <Text component='span' role='status'>
            <StatusBadge
              tone={live ? 'live' : 'neutral'}
              color={live ? 'blue' : 'gray'}
            >
              {status}
            </StatusBadge>
          </Text>
        </Group>
        {!live ? (
          <Text size='sm'>
            {data.status === 'denied'
              ? t`Live readings are hidden. Check your machine access before reopening this view.`
              : t`Live readings are hidden until the feed reconnects. The trend chart uses the existing REST history.`}
          </Text>
        ) : !image?.rows.size ? (
          <Text size='sm'>{t`No live signals are available in this view.`}</Text>
        ) : (
          <Table.ScrollContainer minWidth={470}>
            <Table aria-label={t`Latest sensor observations`}>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t`Signal`}</Table.Th>
                  <Table.Th>{t`Reading`}</Table.Th>
                  <Table.Th>{t`Quality`}</Table.Th>
                  <Table.Th>{t`Observed`}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {Array.from(image.rows.values(), (r) => {
                  const { state, value } = displayed(r, estimatedNow);
                  const fresh = state === 'FRESH';
                  return (
                    <Table.Tr key={r.binding}>
                      <Table.Th
                        scope='row'
                        style={{ overflowWrap: 'anywhere' }}
                      >
                        {r.label || t`Unnamed signal`}
                      </Table.Th>
                      <Table.Td
                        style={{
                          overflowWrap: 'anywhere',
                          fontVariantNumeric: 'tabular-nums'
                        }}
                      >
                        {value === null
                          ? t`Not available`
                          : `${value}${r.unit ? ` ${r.unit}` : ''}`}
                      </Table.Td>
                      <Table.Td>
                        <StatusBadge tone={fresh ? 'neutral' : 'stale'}>
                          {fresh
                            ? r.quality
                            : state === 'STALE'
                              ? t`STALE`
                              : t`No sample`}
                        </StatusBadge>
                      </Table.Td>
                      <Table.Td>
                        {r.observed_at ? (
                          <Timestamp
                            value={r.observed_at}
                            stale={!fresh}
                            compactOnPhone
                          />
                        ) : (
                          t`Not available`
                        )}
                        {fresh && <Text size='xs' c='dimmed'>{t`Fresh`}</Text>}
                      </Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
        {data.status === 'unavailable' && (
          <Button
            type='button'
            w='fit-content'
            variant='subtle'
            onClick={retry}
          >{t`Retry live readings`}</Button>
        )}
      </Stack>
    </Paper>
  );
}
