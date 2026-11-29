import { t } from '@lingui/core/macro';
import { Box, Button, Stack, Text, VisuallyHidden } from '@mantine/core';
import { useQuery } from '@tanstack/react-query';
import { memo, useId, useRef, useState } from 'react';

import { useApi } from '../../../contexts/ApiContext';
import { useLocalState } from '../../../states/LocalState';
import { useUserState } from '../../../states/UserState';
import { ReplayRecordedPanel } from './ReplayRecordedPanel';
import {
  recordedReplayQuery,
  recordedReplayScopeKey,
  recordedReplayView
} from './recordedReplayQuery';

type MachineScope = { machineId: number; clientId: number };
type ReaderProps = { machineId: number; host: string };

export const MachineRecordedReplay = memo(function MachineRecordedReplay({
  machineId,
  clientId
}: MachineScope) {
  const host = useLocalState((state) => state.getHost());
  const scope = useUserState((state) =>
    recordedReplayScopeKey({ machineId, clientId, host }, state)
  );
  return scope === null ? null : (
    <ReplayDisclosure key={scope} host={host} machineId={machineId} />
  );
});

function ReplayDisclosure({ host, machineId }: ReaderProps) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const toggleRef = useRef<HTMLButtonElement>(null);
  return (
    <Box>
      <Button
        ref={toggleRef}
        type='button'
        variant='light'
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((previous) => !previous)}
      >
        {open ? t`Close recorded replay` : t`Inspect recorded replay`}
      </Button>
      <Box id={panelId} hidden={!open} mt='xs'>
        {open && (
          <OpenReplayReader
            host={host}
            machineId={machineId}
            focusClose={() => toggleRef.current?.focus()}
          />
        )}
      </Box>
    </Box>
  );
}

function OpenReplayReader({
  host,
  machineId,
  focusClose
}: ReaderProps & { focusClose: () => void }) {
  const api = useApi();
  const [options] = useState(() => recordedReplayQuery(api, host, machineId));
  const query = useQuery(options);
  const view = recordedReplayView(query);
  const noSnapshot =
    view.status === 'ready' &&
    typeof view.payload === 'object' &&
    view.payload !== null &&
    'state' in view.payload &&
    view.payload.state === 'NO_SNAPSHOT';

  return (
    <>
      <Text component='output' size='sm' aria-live='polite'>
        {view.status === 'loading' ? (
          t`Loading recorded replay…`
        ) : (
          <VisuallyHidden>
            {view.status === 'unavailable'
              ? t`Replay data unavailable.`
              : noSnapshot
                ? t`No recorded snapshot`
                : t`Stored replay snapshot`}
          </VisuallyHidden>
        )}
      </Text>
      {view.status === 'ready' && (
        <ReplayRecordedPanel status='ready' payload={view.payload} />
      )}
      {view.status === 'unavailable' && (
        <Stack gap='xs'>
          <ReplayRecordedPanel status='unavailable' />
          <Button
            type='button'
            variant='subtle'
            w='fit-content'
            onClick={(event) => {
              const retry = event.currentTarget;
              if (retry.ownerDocument.activeElement === retry) focusClose();
              void query.refetch();
            }}
          >
            {t`Retry recorded replay`}
          </Button>
        </Stack>
      )}
    </>
  );
}
