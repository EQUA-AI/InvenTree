import { ApiEndpoints } from '@lib/enums/ApiEndpoints';
import { apiUrl } from '@lib/functions/Api';
import { t } from '@lingui/core/macro';
import {
  Alert,
  Button,
  Checkbox,
  Group,
  Paper,
  Stack,
  Text,
  TextInput,
  Title
} from '@mantine/core';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  clearFindingHandoff,
  currentFindingReference
} from '../../../components/aichat/findingHandoff';
import { useApi } from '../../../contexts/ApiContext';
import { useAIChatState } from '../../../states/AIChatState';
import { useLocalState } from '../../../states/LocalState';
import { useUserState } from '../../../states/UserState';

type Finding = {
  id: number;
  anomaly_id: number;
  verified_by: number;
  verified_at: string;
  evidence_package_id: string;
  confirmed_cause: string;
  corrective_action: string;
  outcome: string;
};
type Readout = {
  work_order_id: number;
  closeout_id: number | null;
  expected_version: number;
  may_verify: boolean;
  findings: Finding[];
};
const blank = { confirmed_cause: '', corrective_action: '', outcome: '' };

export function VerifiedFindingPanel({ workId }: { workId: number }) {
  const actor = useUserState((s) => s.userId());
  const authed = useUserState((s) => s.isLoggedIn());
  const authGeneration = useUserState((s) => s.authGeneration);
  const host = useLocalState((s) => s.getHost());
  const generation = useAIChatState((s) => s.sessionGeneration);
  return authed ? (
    <ScopedFindingPanel
      key={JSON.stringify([workId, host, actor, generation, authGeneration])}
      workId={workId}
    />
  ) : null;
}

function ScopedFindingPanel({ workId }: { workId: number }) {
  const api = useApi();
  const url = apiUrl(ApiEndpoints.work_order_verified_findings, workId);
  const [data, setData] = useState<Readout>();
  const [draft, setDraft] = useState(blank);
  const [attested, setAttested] = useState('');
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState('');
  const current = useRef<AbortController | null>(null);
  const stop = useCallback(() => {
    current.current?.abort();
    current.current = null;
  }, []);
  const close = useCallback(() => {
    stop();
    setData(undefined);
    setBusy(false);
    setStatus('');
    setDraft(blank);
    setAttested('');
  }, [stop]);
  const reference = currentFindingReference(workId);
  const [, refreshExpiry] = useState(0);
  useEffect(() => {
    if (!reference) return;
    const id = window.setTimeout(
      () => refreshExpiry((n) => n + 1),
      Math.max(0, reference.expires_at_ms - Date.now())
    );
    return () => window.clearTimeout(id);
  }, [reference]);
  useEffect(() => {
    const hidden = () => {
      if (document.hidden) close();
    };
    document.addEventListener('visibilitychange', hidden);
    window.addEventListener('pagehide', close);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', hidden);
      window.removeEventListener('pagehide', close);
    };
  }, [close, stop]);
  useEffect(() => {
    if (!data) return;
    const id = window.setTimeout(() => {
      stop();
      setData(undefined);
      setBusy(false);
      setAttested('');
      setStatus(
        t`Read current findings again before saving. Your entries have been kept.`
      );
    }, 120000);
    return () => window.clearTimeout(id);
  }, [data, stop]);
  const read = async (saved = false) => {
    stop();
    const ac = new AbortController();
    current.current = ac;
    setBusy(true);
    setData(undefined);
    setAttested('');
    try {
      const r = await api.get<Readout>(url, {
        signal: ac.signal,
        withCredentials: true,
        headers: { 'Cache-Control': 'no-store' }
      });
      if (current.current !== ac) return;
      if (r.data.work_order_id !== workId || !Array.isArray(r.data.findings))
        throw new Error();
      setData(r.data);
      setStatus(saved ? t`Finding recorded.` : '');
    } catch {
      if (current.current === ac)
        setStatus(
          saved
            ? t`Finding recorded. Current access could not be checked again.`
            : t`Findings could not be read under current access.`
        );
    } finally {
      if (current.current === ac) setBusy(false);
    }
  };
  const save = async () => {
    const proof = currentFindingReference(workId);
    if (
      !proof ||
      proof.reference !== reference?.reference ||
      attested !== proof.reference ||
      !data?.may_verify ||
      !data.closeout_id ||
      busy
    )
      return;
    stop();
    const ac = new AbortController();
    current.current = ac;
    setBusy(true);
    setStatus('');
    try {
      await api.post(
        url,
        {
          ...draft,
          closeout_id: data.closeout_id,
          expected_version: data.expected_version,
          evidence_reference: proof.reference
        },
        { signal: ac.signal, withCredentials: true }
      );
      if (current.current !== ac) return;
      clearFindingHandoff();
      setDraft(blank);
      await read(true);
    } catch {
      if (current.current === ac) {
        setAttested('');
        setData(undefined);
        setBusy(false);
        setStatus(
          t`Save not confirmed. Read the current findings before retrying. Your entries have been kept.`
        );
      }
    }
  };
  return (
    <Paper
      withBorder
      p='md'
      component='section'
      aria-label={t`Verified Technician Findings`}
    >
      <Stack gap='xs'>
        <Title order={4}>{t`Verified Technician Findings`}</Title>
        <Text size='sm'>{t`These are signed-off human observations, not AI hypotheses. Recording a finding does not change Work status, operating limits or procedures.`}</Text>
        <Group>
          <Button
            size='xs'
            variant='light'
            disabled={busy}
            onClick={() => void read()}
          >
            {busy ? t`Checking…` : t`Read current findings`}
          </Button>
          {data && (
            <Button
              size='xs'
              variant='subtle'
              onClick={close}
            >{t`Hide findings`}</Button>
          )}
        </Group>
        <Text size='sm' role='status'>
          {status}
        </Text>
        {data && !data.findings.length && (
          <Text size='sm'>{t`No verified finding is available for this Work.`}</Text>
        )}
        {data?.findings.map((f) => (
          <Stack gap={2} key={f.id} style={{ overflowWrap: 'anywhere' }}>
            <Text
              fw={600}
            >{t`Anomaly ${f.anomaly_id} · verified by user ${f.verified_by}`}</Text>
            <Text size='sm'>{t`Verified at: ${f.verified_at}`}</Text>
            <Text size='xs'>{t`Historical evidence package: ${f.evidence_package_id}`}</Text>
            <Text>{t`Confirmed cause: ${f.confirmed_cause}`}</Text>
            <Text>{t`Corrective action: ${f.corrective_action}`}</Text>
            <Text>{t`Outcome: ${f.outcome}`}</Text>
          </Stack>
        ))}
        {data?.may_verify && !reference && (
          <Alert>{t`To attest a finding, open current diagnostic evidence for this Work and choose “Review this evidence in Work Closeout”.`}</Alert>
        )}
        {data?.may_verify && reference && (
          <Stack gap='xs'>
            <Text
              fw={600}
            >{t`Attest a finding for anomaly ${reference.anomaly_id}`}</Text>
            <Text
              size='xs'
              style={{ overflowWrap: 'anywhere' }}
            >{t`Evidence package: ${reference.package_id}`}</Text>
            {(['confirmed_cause', 'corrective_action', 'outcome'] as const).map(
              (key, i) => (
                <TextInput
                  key={key}
                  required
                  maxLength={240}
                  disabled={busy}
                  label={
                    [
                      t`Confirmed cause`,
                      t`Corrective action taken`,
                      t`Observed outcome`
                    ][i]
                  }
                  value={draft[key]}
                  onChange={(e) => {
                    const v = e.currentTarget.value;
                    setDraft((d) => ({ ...d, [key]: v }));
                    setAttested('');
                  }}
                />
              )
            )}
            <Checkbox
              checked={attested === reference.reference}
              disabled={busy}
              onChange={(e) =>
                setAttested(e.currentTarget.checked ? reference.reference : '')
              }
              label={t`I have verified these three facts for this anomaly and evidence package.`}
            />
            <Group>
              <Button
                size='sm'
                onClick={() => void save()}
                disabled={
                  busy ||
                  attested !== reference.reference ||
                  Object.values(draft).some((v) => !v.trim())
                }
              >{t`Record verified finding`}</Button>
            </Group>
          </Stack>
        )}
      </Stack>
    </Paper>
  );
}
