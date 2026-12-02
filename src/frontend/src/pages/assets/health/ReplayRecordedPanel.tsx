import { plural, t } from '@lingui/core/macro';
import { Box, Group, Paper, Stack, Table, Text, Title } from '@mantine/core';
import {
  IconAlertTriangle,
  IconClockOff,
  IconHistory
} from '@tabler/icons-react';
import monitoring from '../monitoring.module.css';
import classes from './ReplayRecordedPanel.module.css';
import { StatusBadge } from './StatusBadge';
import { MetaText } from './common';
import {
  type ReplayNoSnapshotPayload,
  type ReplayNoSnapshotSensor,
  type ReplayRecordedPayload,
  type ReplayRecordedSensor,
  type ReplayRecordingMetadata,
  type ReplaySnapshotPayload,
  type ReplaySnapshotSensor,
  type ValidatedReplay,
  isPlainRecord,
  parseRecordedReplayPayload
} from './recordedReplayPayload';
import type { ReplayReadingResult } from './replayReadingPresentation';

export type {
  ReplayNoSnapshotPayload,
  ReplayNoSnapshotSensor,
  ReplayRecordedPayload,
  ReplayRecordedSensor,
  ReplayRecordingMetadata,
  ReplaySnapshotPayload,
  ReplaySnapshotSensor
};

export type ReplayRecordedPanelProps =
  | Readonly<{
      status: 'unavailable';
      detail?: string | null;
    }>
  | Readonly<{
      status: 'ready';
      payload: unknown;
    }>;

function readingStatusLabel(
  sensorState: 'RECORDED' | 'NO_DATA',
  kind: ReplayReadingResult['kind']
): string {
  if (sensorState === 'NO_DATA') {
    return t`No data`;
  }
  switch (kind) {
    case 'number':
      return t`Number`;
    case 'boolean':
      return t`Boolean`;
    case 'text':
      return t`Text`;
    case 'missing':
      return t`No value`;
    default:
      return t`Invalid value`;
  }
}

function RecordingProvenance({
  recording
}: Readonly<{ recording: ReplayRecordingMetadata }>) {
  const fields: {
    label: string;
    value: string;
    timestamp?: boolean;
    prose?: boolean;
  }[] = [
    {
      label: t`Replay window (as of, UTC)`,
      value: recording.replay_as_of,
      timestamp: true
    },
    { label: t`Run ID`, value: recording.run_id }
  ];
  if (recording.origin === 'FOUNDRY_DIRECT_V1') {
    fields.push({
      label: t`Recording source`,
      value: 'Foundry',
      prose: true
    });
  } else {
    fields.push(
      { label: t`Source (local ref)`, value: recording.source_ref },
      { label: t`Producer (local ref)`, value: recording.producer_ref },
      {
        label: t`Mapping observed (UTC)`,
        value: recording.mapping_observed_at,
        timestamp: true
      },
      {
        label: t`Mapping basis`,
        value: t`Local at admission · Historical mapping not verified`,
        prose: true
      }
    );
    if (recording.origin === 'OSDK_PULL_V1') {
      fields.push({
        label: t`Recording source`,
        value: t`Recorded import (OSDK)`,
        prose: true
      });
    }
  }
  return (
    <dl className={classes.provenance}>
      {fields.map(({ label, value, timestamp, prose }) => (
        <div key={label}>
          <Text component='dt' size='xs' className={monitoring.meta}>
            {label}
          </Text>
          <Text
            component='dd'
            size='sm'
            className={prose ? undefined : classes.exact}
          >
            {timestamp ? <time dateTime={value}>{value}</time> : value}
          </Text>
        </div>
      ))}
    </dl>
  );
}

function ProvenanceHeader({
  validated
}: Readonly<{ validated: ValidatedReplay | null }>) {
  return (
    <Stack gap='xs' className={monitoring.band}>
      <Group justify='space-between' align='center' gap='xs' wrap='wrap'>
        <Group gap='xs' align='center' wrap='wrap'>
          <StatusBadge
            tone='neutral'
            variant='filled'
            color='gray'
            leftSection={<IconHistory size={14} aria-hidden />}
          >
            {t`Recorded replay`}
          </StatusBadge>
          <StatusBadge tone='neutral' variant='outline' color='gray'>
            {t`Not live`}
          </StatusBadge>
          <Title order={4} size='h5' fw={600}>
            {t`Recorded replay readings`}
          </Title>
        </Group>
        {validated && (
          <Group gap='xs' align='center' wrap='wrap'>
            {validated.state === 'NO_SNAPSHOT' && (
              <StatusBadge tone='neutral' variant='outline' color='gray'>
                {t`No recorded snapshot`}
              </StatusBadge>
            )}
            {validated.rows.length > 0 && (
              <Text
                size='xs'
                className={monitoring.meta}
                style={{ fontVariantNumeric: 'tabular-nums' }}
              >
                {plural(validated.rows.length, {
                  one: '# sensor',
                  other: '# sensors'
                })}
                {validated.inactiveCount > 0
                  ? ` · ${t`${validated.inactiveCount} inactive`}`
                  : ''}
              </Text>
            )}
          </Group>
        )}
      </Group>

      {validated?.state === 'SNAPSHOT' && (
        <RecordingProvenance recording={validated.recording} />
      )}

      <Text size='xs' className={monitoring.meta}>
        {validated?.state === 'SNAPSHOT'
          ? t`Read-only recorded values. Replay window is producer-declared, not a sensor timestamp or equipment status.`
          : t`Read-only recorded values. Does not represent equipment status.`}
      </Text>
    </Stack>
  );
}

function UnavailableState() {
  return (
    <Paper withBorder p='sm' radius='default'>
      <Group gap='xs' align='flex-start' wrap='nowrap'>
        <Box pt={2} style={{ flexShrink: 0 }} aria-hidden>
          <IconClockOff size={16} />
        </Box>
        <Stack gap={4} miw={0}>
          <Text size='sm' fw={600}>
            {t`Replay data unavailable.`}
          </Text>
          <MetaText size='sm'>
            {t`Recorded replay readings cannot be shown. Absence of recorded values is not established.`}
          </MetaText>
        </Stack>
      </Group>
    </Paper>
  );
}

/**
 * Standalone, static read-only inspection panel for recorded replay readings.
 *
 * Treats all incoming payload data as untrusted and fails closed to an explicit
 * unavailable state whenever mode, live flags, recording metadata, or envelope
 * structure are contradictory or malformed. Never reflects untrusted error
 * strings, never fabricates observation timestamps, and never invokes network
 * or action APIs.
 */
export function ReplayRecordedPanel(props: ReplayRecordedPanelProps) {
  const rawProps: unknown = props;
  const validated =
    isPlainRecord(rawProps) && rawProps.status === 'ready'
      ? parseRecordedReplayPayload(rawProps.payload)
      : null;

  const isSnapshot = validated?.state === 'SNAPSHOT';

  return (
    <Paper
      component='section'
      withBorder
      p={{ base: 'xs', sm: 'md' }}
      className={classes.panel}
      radius='default'
      aria-label={t`Recorded replay telemetry`}
      data-testid='replay-recorded-panel'
    >
      <Stack gap='sm'>
        <ProvenanceHeader validated={validated} />

        {!validated ? (
          <UnavailableState />
        ) : validated.rows.length === 0 ? (
          <Paper withBorder p='sm' radius='default'>
            <Stack gap={4}>
              <Text size='sm' fw={600}>
                {validated.state === 'NO_SNAPSHOT'
                  ? t`No recorded snapshot`
                  : t`No sensors in recorded replay`}
              </Text>
              <MetaText size='sm'>
                {validated.state === 'NO_SNAPSHOT'
                  ? t`No recorded replay snapshot or configured sensors are present for this scope.`
                  : t`This admitted recorded replay snapshot contains 0 configured sensors for the winning source inventory.`}
              </MetaText>
            </Stack>
          </Paper>
        ) : (
          <Stack gap='xs'>
            {validated.state === 'NO_SNAPSHOT' && (
              <MetaText size='xs'>
                {t`No recorded snapshot. Configured sensor bindings are listed below with no recorded values.`}
              </MetaText>
            )}

            <Paper
              withBorder
              p={0}
              radius='default'
              className={classes.readings}
            >
              <Table
                stickyHeader
                striped
                highlightOnHover
                verticalSpacing='xs'
                horizontalSpacing='sm'
                className={classes.table}
                aria-label={t`Recorded replay sensor readings`}
              >
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th scope='col'>{t`Signal`}</Table.Th>
                    <Table.Th scope='col' style={{ textAlign: 'right' }}>
                      {t`Recorded value`}
                    </Table.Th>
                    <Table.Th scope='col'>{t`Unit`}</Table.Th>
                    {isSnapshot && (
                      <Table.Th scope='col'>{t`Reported time`}</Table.Th>
                    )}
                    <Table.Th scope='col'>{t`Reading`}</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {validated.rows.map(({ sensor, reading }) => {
                    const isInactive = !sensor.binding_active;
                    const unitText = sensor.unit.trim() ? sensor.unit : '—';
                    const isValuePresent =
                      reading.kind === 'number' ||
                      reading.kind === 'boolean' ||
                      reading.kind === 'text';
                    const reportedTime =
                      'event_time_candidate' in sensor
                        ? sensor.event_time_candidate
                        : null;

                    return (
                      <Table.Tr
                        key={sensor.binding_id}
                        data-binding-active={sensor.binding_active}
                        data-reading-kind={reading.kind}
                      >
                        <Table.Td
                          style={{
                            verticalAlign: 'middle',
                            overflowWrap: 'anywhere'
                          }}
                        >
                          <Group gap='xs' align='center' wrap='wrap'>
                            <Text
                              size='sm'
                              fw={isInactive ? 400 : 500}
                              className={
                                isInactive ? monitoring.meta : undefined
                              }
                            >
                              {sensor.display_name}
                            </Text>
                            {isInactive && (
                              <StatusBadge
                                tone='neutral'
                                variant='outline'
                                color='gray'
                                size='xs'
                              >
                                {t`Inactive`}
                              </StatusBadge>
                            )}
                          </Group>
                        </Table.Td>
                        <Table.Td
                          data-label={t`Recorded value`}
                          style={{
                            verticalAlign: 'middle',
                            textAlign: 'right',
                            fontFamily: 'var(--mantine-font-family-monospace)',
                            fontVariantNumeric: 'tabular-nums',
                            overflowWrap: 'anywhere'
                          }}
                        >
                          <Text
                            component='span'
                            size='sm'
                            fw={isValuePresent ? 500 : 400}
                            className={
                              isValuePresent ? undefined : monitoring.meta
                            }
                            style={{
                              fontFamily: 'inherit',
                              whiteSpace:
                                reading.kind === 'text' ? 'pre-wrap' : 'normal',
                              overflowWrap: 'anywhere'
                            }}
                          >
                            {reading.text}
                          </Text>
                        </Table.Td>
                        <Table.Td data-label={t`Unit`}>
                          <Text
                            component='span'
                            size='sm'
                            className={
                              unitText === '—' ? monitoring.meta : undefined
                            }
                          >
                            {unitText}
                          </Text>
                        </Table.Td>
                        {isSnapshot && (
                          <Table.Td data-label={t`Reported time`}>
                            {reportedTime !== null ? (
                              <Text
                                component='span'
                                size='xs'
                                style={{
                                  fontFamily:
                                    'var(--mantine-font-family-monospace)',
                                  fontVariantNumeric: 'tabular-nums'
                                }}
                              >
                                <bdi>{reportedTime}</bdi>
                              </Text>
                            ) : (
                              <Text
                                component='span'
                                size='xs'
                                className={monitoring.meta}
                              >
                                {t`Not supplied`}
                              </Text>
                            )}
                          </Table.Td>
                        )}
                        <Table.Td data-label={t`Reading`}>
                          <StatusBadge
                            tone='neutral'
                            variant='outline'
                            color='gray'
                            size='xs'
                            leftSection={
                              reading.kind === 'invalid' ? (
                                <IconAlertTriangle size={12} aria-hidden />
                              ) : undefined
                            }
                          >
                            {readingStatusLabel(sensor.state, reading.kind)}
                          </StatusBadge>
                        </Table.Td>
                      </Table.Tr>
                    );
                  })}
                </Table.Tbody>
              </Table>
            </Paper>
          </Stack>
        )}
      </Stack>
    </Paper>
  );
}

export default ReplayRecordedPanel;
