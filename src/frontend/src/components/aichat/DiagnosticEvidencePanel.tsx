import { t } from '@lingui/core/macro';
import { Button, Group, Stack, Text } from '@mantine/core';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useAIChatState } from '../../states/AIChatState';
import { useLocalState } from '../../states/LocalState';
import { useThreadFocusState } from '../../states/ThreadFocusState';
import { useUserState } from '../../states/UserState';
import { MarkdownMessage } from './MarkdownMessage';
import { useNavigate } from 'react-router-dom';
import { ApiEndpoints } from '@lib/enums/ApiEndpoints';
import { apiUrl } from '@lib/functions/Api';
import { useApi } from '../../contexts/ApiContext';
import {
  stageFindingReference,
  validReference,
  type FindingReference
} from './findingHandoff';
import { diagnosticBoundaryEvent, type Opening } from './diagnosticRef';

/** A report exists only in this mounted display. No query cache, transcript,
 * export, localStorage, auto-retry or refresh on history navigation. Optional
 * feedback submits only an enum and a turn-bound opaque response commitment. */
export function DiagnosticEvidencePanel({
  aiHost,
  threadId,
  turnId,
  opening
}: Readonly<{
  aiHost: string;
  threadId: string;
  turnId: string;
  opening?: Opening;
}>) {
  const api = useApi();
  const navigate = useNavigate();
  const [reference, setReference] = useState<FindingReference>();
  const [feedback, setFeedback] = useState('');
  const [feedbackStatus, setFeedbackStatus] = useState('');
  const [text, setText] = useState('');
  const [state, setState] = useState<
    'closed' | 'reading' | 'unavailable' | 'open'
  >('closed');
  const controller = useRef<AbortController | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const clear = useCallback(() => {
    controller.current?.abort();
    controller.current = null;
    window.clearTimeout(timer.current);
    setText('');
    setReference(undefined);
    setFeedback('');
    setFeedbackStatus('');
    setState('closed');
  }, []);
  const read = useCallback(async () => {
    clear();
    const currentUser = useUserState.getState();
    if (document.hidden || !currentUser.isLoggedIn()) return;
    const user = currentUser.userId();
    const host = useLocalState.getState().getHost();
    const generation = useAIChatState.getState().sessionGeneration;
    const focus = useThreadFocusState.getState();
    const ac = new AbortController();
    controller.current = ac;
    const live = () =>
      controller.current === ac &&
      !ac.signal.aborted &&
      !document.hidden &&
      useUserState.getState().isLoggedIn() &&
      useUserState.getState().userId() === user &&
      useUserState.getState().authGeneration === currentUser.authGeneration &&
      useLocalState.getState().getHost() === host &&
      useAIChatState.getState().sessionGeneration === generation &&
      useThreadFocusState.getState().version === focus.version &&
      useThreadFocusState.getState().binding?.threadId ===
        focus.binding?.threadId;
    setState('reading');
    timer.current = window.setTimeout(() => {
      if (live()) {
        clear();
        setState('unavailable');
      }
    }, 8000);
    try {
      // Use the configured AI backend and fixed path, NEVER a URL supplied in text.
      const response = await fetch(
        `${aiHost}/threads/${encodeURIComponent(threadId)}/turns/${encodeURIComponent(turnId)}/diagnostic-evidence`,
        {
          method: 'GET',
          credentials: 'include',
          cache: 'no-store',
          redirect: 'error',
          referrerPolicy: 'no-referrer',
          headers: { Accept: 'application/json' },
          signal: ac.signal
        }
      );
      if (!live()) return;
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (!live()) return;
      if (
        !['AVAILABLE', 'PARTIAL', 'UNAVAILABLE'].includes(
          data?.evidence_status
        ) ||
        typeof data.message !== 'string' ||
        data.message.length > 250000 ||
        !Number.isSafeInteger(data.expires_at_ms)
      )
        throw new Error();
      const ms = Math.min(15000, data.expires_at_ms - Date.now());
      if (ms <= 0) throw new Error();
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(clear, ms);
      setReference(
        validReference(data.finding_reference)
          ? data.finding_reference
          : undefined
      );
      setFeedback(
        typeof data.feedback_ref === 'string' &&
          /^[a-f0-9]{64}$/.test(data.feedback_ref)
          ? data.feedback_ref
          : ''
      );
      setText(data.message);
      setState('open');
    } catch {
      if (live()) {
        clear();
        setState('unavailable');
      }
    }
  }, [aiHost, threadId, turnId, clear]);

  useEffect(() => {
    let mounted = true;
    const hidden = () => {
      if (document.hidden) clear();
    };
    const focusOff = useThreadFocusState.subscribe((n, p) => {
      if (
        n.version !== p.version ||
        n.binding?.threadId !== p.binding?.threadId ||
        n.status !== p.status ||
        n.focus?.id !== p.focus?.id ||
        n.focus?.kind !== p.focus?.kind
      )
        clear();
    });
    const sessionOff = useAIChatState.subscribe((n, p) => {
      if (n.sessionGeneration !== p.sessionGeneration) clear();
    });
    const userOff = useUserState.subscribe((n, p) => {
      if (
        !n.isLoggedIn() ||
        n.userId() !== p.userId() ||
        n.authGeneration !== p.authGeneration
      )
        clear();
    });
    const hostOff = useLocalState.subscribe((n, p) => {
      if (n.getHost() !== p.getHost()) clear();
    });
    window.addEventListener('blur', clear);
    window.addEventListener('pagehide', clear);
    window.addEventListener(diagnosticBoundaryEvent, clear);
    document.addEventListener('visibilitychange', hidden);
    // StrictMode's first cleanup runs before the microtask. A remount cannot
    // reuse a consumed opening, and a canonical replay never carries one.
    queueMicrotask(() => {
      if (mounted && opening?.take() && !document.hidden) void read();
    });
    return () => {
      mounted = false;
      window.removeEventListener('blur', clear);
      window.removeEventListener('pagehide', clear);
      window.removeEventListener(diagnosticBoundaryEvent, clear);
      document.removeEventListener('visibilitychange', hidden);
      focusOff();
      sessionOff();
      userOff();
      hostOff();
      clear();
    };
  }, [clear, opening, read]);
  return (
    <Stack gap='xs' aria-live='polite'>
      <Group>
        <Button
          size='xs'
          onClick={() => void read()}
          disabled={state === 'reading'}
        >
          {state === 'reading'
            ? t`Checking current access…`
            : t`Read current diagnostic evidence`}
        </Button>
        {state === 'open' && (
          <Button
            size='xs'
            variant='subtle'
            onClick={clear}
          >{t`Hide report`}</Button>
        )}
      </Group>
      {state === 'unavailable' && (
        <Text size='sm'>{t`Telemetry evidence is unavailable. No current measurements or references could be confirmed.`}</Text>
      )}
      {state === 'open' && (
        <MarkdownMessage content={text} allowImages={false} />
      )}
      {state === 'open' && reference && (
        <Button
          size='xs'
          variant='light'
          onClick={() => {
            if (stageFindingReference(reference))
              navigate(
                `/maintenance/work-orders/${reference.work_id}?work_panel=closeout`
              );
          }}
        >{t`Review this evidence in Work Closeout`}</Button>
      )}
      {state === 'open' && feedback && (
        <Group gap='xs'>
          <Text size='sm'>{t`Was this evidence useful?`}</Text>
          {(['helpful', 'needs_review'] as const).map((choice) => (
            <Button
              size='xs'
              variant='subtle'
              key={choice}
              disabled={!!feedbackStatus}
              onClick={async () => {
                const ac = controller.current;
                if (!ac || ac.signal.aborted) return;
                setFeedbackStatus(t`Saving feedback…`);
                try {
                  await api.post(
                    apiUrl(
                      ApiEndpoints.diagnostic_turn_audit,
                      encodeURIComponent(turnId)
                    ),
                    { response_id: feedback, feedback: choice },
                    { signal: ac.signal, withCredentials: true }
                  );
                  if (controller.current === ac)
                    setFeedbackStatus(t`Feedback recorded.`);
                } catch {
                  if (controller.current === ac)
                    setFeedbackStatus(t`Feedback was not confirmed.`);
                }
              }}
            >
              {choice === 'helpful' ? t`Helpful` : t`Needs review`}
            </Button>
          ))}
          {feedbackStatus && (
            <Text size='sm' role='status'>
              {feedbackStatus}
            </Text>
          )}
        </Group>
      )}
      {state === 'closed' && (
        <Text size='sm'>{t`Only a reference is retained in this conversation. Opening it checks your access again.`}</Text>
      )}
    </Stack>
  );
}
