import type {
  ComponentFocusReference,
  EvidenceFocusReference
} from '@lib/types/AimmsWire.generated';
import type { AssistantPresentationV1 } from '@lib/types/AimmsWire.generated';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { PresentationDataset } from '../components/aichat/genui/datasets';
import { normalizePresentationData } from '../components/aichat/genui/datasets';
import { normalizePresentation } from '../components/aichat/genui/presentation';

import { api, queryClient } from '../App';
import { createFocusRefreshGate } from '../components/aichat/conversationFocus';
import {
  diagnosticBoundaryEvent,
  freshDiagnosticDelta,
  type Opening
} from '../components/aichat/diagnosticRef';
import {
  parseScopeAcknowledgement,
  parseThreadScopePayload
} from '../components/aichat/scopeAcknowledgement';
import type { ThreadDeleteResult } from '../components/aichat/threadDeletion';
import {
  type ChatWorkFocus,
  parseWorkFocusAcknowledgement,
  reloadedWorkFocus
} from '../components/aichat/workFocus';
import { getCsrfCookie } from '../functions/auth';
import {
  chatIndexKey,
  publishChatInvalidation,
  readChatIndex,
  writeChatIndex
} from '../functions/chatThreadCache';
import {
  type OwnedDeletionPage,
  type OwnedDeletionPlan,
  deleteOwnedPage,
  prepareOwnedDeletion
} from '../functions/ownedThreadDeletion';
import {
  type TranscriptExportCounts,
  fetchTranscriptExport,
  saveTranscriptDownload
} from '../functions/transcriptExport';
import { useAIChatState } from '../states/AIChatState';
import { retireChatDrafts } from '../states/ChatDraftState';
import { useLocalState } from '../states/LocalState';
import { useThreadFocusState } from '../states/ThreadFocusState';
import { useUserState } from '../states/UserState';
import { useVoiceSessionState } from '../states/VoiceSessionState';
import {
  AguiRunError,
  AguiUnavailableError,
  runAguiTurn
} from './AguiTransport';

// VOICE-H06: summary-derived scope hydration through the full authorized
// scope endpoint (canonical machine ids, never label-derived authority).
import {
  createScopeHydrationTracker,
  summaryDerivedScope
} from './threadScopeHydration';
import {
  emptyChatThreadRuntime,
  useChatThreadRuntime
} from './useChatThreadRuntime';

// ===== Retry Configuration =====

/**
 * Configuration for retry logic
 */
interface RetryConfig {
  maxAttempts: number;
  baseDelayMs: number;
  maxDelayMs: number;
  jitter: boolean;
}

const DEFAULT_RETRY_CONFIG: RetryConfig = {
  maxAttempts: 3,
  baseDelayMs: 1000,
  maxDelayMs: 10000,
  jitter: true
};

/**
 * Calculate delay with exponential backoff and optional jitter
 */
function calculateRetryDelay(
  attempt: number,
  config: RetryConfig,
  retryAfter?: number
): number {
  if (retryAfter) {
    return Math.min(retryAfter * 1000, config.maxDelayMs);
  }

  let delay = config.baseDelayMs * 2 ** attempt;
  delay = Math.min(delay, config.maxDelayMs);

  if (config.jitter) {
    const jitterRange = delay * 0.1;
    delay += (Math.random() * 2 - 1) * jitterRange;
  }

  return Math.max(100, delay);
}

/**
 * Check if an error is retryable
 */
function isRetryableError(error: unknown): boolean {
  if (error instanceof Response) {
    // Retry on 429 (rate limit), 500, 502, 503, 504
    return [429, 500, 502, 503, 504].includes(error.status);
  }

  if (error instanceof Error) {
    const message = error.message.toLowerCase();
    return (
      message.includes('network') ||
      message.includes('failed to fetch') ||
      message.includes('load failed') ||
      message.includes('timeout') ||
      message.includes('connection') ||
      message.includes('rate limit') ||
      message.includes('429') ||
      message.includes('503')
    );
  }

  return false;
}

/**
 * Extract Retry-After header value in seconds
 */
function extractRetryAfter(response: Response): number | undefined {
  const retryAfter = response.headers.get('Retry-After');
  if (retryAfter) {
    const seconds = Number.parseInt(retryAfter, 10);
    return Number.isNaN(seconds) ? undefined : seconds;
  }
  return undefined;
}

/**
 * S12: read the typed limiter body off a 429/503 without consuming it twice.
 * Every limiter response carries a machine-readable `code` (QuotaErrorCode);
 * the body's retry_after wins over the header because CORS can hide headers
 * on some deployments.
 */
async function parseLimiterBody(
  response: Response
): Promise<{ code?: string; retryAfter?: number }> {
  try {
    const body = await response.clone().json();
    const retryAfter =
      typeof body?.retry_after === 'number'
        ? body.retry_after
        : extractRetryAfter(response);
    return { code: body?.code, retryAfter };
  } catch {
    return { retryAfter: extractRetryAfter(response) };
  }
}

/**
 * Sleep for a specified number of milliseconds
 */
function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('Request cancelled', 'AbortError'));
      return;
    }

    const onAbort = () => {
      clearTimeout(timeout);
      reject(new DOMException('Request cancelled', 'AbortError'));
    };
    const timeout = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

/**
 * Resolve an AI endpoint against the configured InvenTree backend. In local
 * development the frontend and Django run on different ports, so relative
 * fetches would otherwise be sent to Vite instead of the authenticated API.
 */
function resolveBackendUrl(path: string, backendHost: string): string {
  return new URL(path, `${backendHost.replace(/\/$/, '')}/`).toString();
}

/**
 * Django requires the CSRF cookie value on every unsafe session-authenticated
 * fetch. Axios supplies this automatically, but the streaming and upload
 * transports use fetch directly.
 */
export function csrfHeaders(): Record<string, string> {
  const token = getCsrfCookie();
  return token ? { 'X-CSRFToken': token } : {};
}

/** Generate one opaque turn key which is reused for every transport retry. */
function generateIdempotencyKey(): string {
  if (
    typeof crypto !== 'undefined' &&
    typeof crypto.randomUUID === 'function'
  ) {
    return `typed:${crypto.randomUUID()}`;
  }

  return `typed:${Date.now()}:${Math.random().toString(36).substring(2)}`;
}

/**
 * AG-UI Protocol Event Types — GENERATED from the backend EventType enum
 * (S43). The hand-written copy drifted (25 members vs the backend's 36,
 * plus one phantom TOOL_CALL_CHUNK the backend never defined); the
 * generated enum is the wire truth and CI's drift check keeps it so.
 * @see https://docs.ag-ui.com/concepts/events
 */
export { AGUIEventType } from '@lib/types/AimmsWire.generated';
import { AGUIEventType } from '@lib/types/AimmsWire.generated';
import type {
  ActiveScopeSummary,
  AnalysisProgressStage,
  AnalysisScopeMode,
  AnalysisScopeUpdate,
  ThreadInfo,
  ThreadScopePayload,
  WorkFocusAcknowledgement
} from '@lib/types/AimmsWire.generated';
import {
  type ContextUsedRecord,
  normalizeContextUsed
} from '../components/aichat/contextUsed';
import {
  type EvidenceAnalysisAttachment,
  normalizeEvidenceAnalysis,
  normalizeProgressStage
} from '../components/aichat/evidenceAnalysis';
import {
  type SourceObservation,
  normalizeSourceObservation
} from '../components/aichat/sourceObservation';

/**
 * AG-UI Protocol Event interfaces
 */
export interface AGUIBaseEvent {
  type: AGUIEventType;
  timestamp?: string;
  rawEvent?: unknown;
}

export interface AGUIRunStartedEvent extends AGUIBaseEvent {
  type: AGUIEventType.RUN_STARTED;
  threadId: string;
  runId: string;
  parentRunId?: string;
  input?: unknown;
}

export interface AGUIRunFinishedEvent extends AGUIBaseEvent {
  type: AGUIEventType.RUN_FINISHED;
  threadId: string;
  runId: string;
  result?: unknown;
}

export interface AGUIRunErrorEvent extends AGUIBaseEvent {
  type: AGUIEventType.RUN_ERROR;
  message: string;
  code?: string;
  // S38: typed failure class (provider_outage | rate_limited | config_gate
  // | internal), present only when the backend flag is on.
  failure_class?: string;
  // Server-rendered copy in the user's chat language (template-derived,
  // matches the persisted failed-turn message). Preferred over the local
  // English strings when present.
  localized_message?: string;
}

/**
 * S38 / M2 PR 5: the server now projects `ThreadInfo.summary` as the
 * <=60-char label only (may be ''). The first-line cut stays as belt and
 * braces against an older backend that still ships `label\nJSON-body`; the
 * body is structured data that must never render as a thread title.
 */
export function threadSummaryLabel(summary?: string | null): string {
  return (summary || '').split('\n')[0].trim();
}

/** S38: carries the backend failure class through the throw/catch plumbing. */
export class AIRunError extends Error {
  failureClass?: string;
  localizedMessage?: string;
  /** S12: typed limiter Retry-After (seconds), for reset-time copy. */
  retryAfter?: number;

  constructor(
    message: string,
    failureClass?: string,
    localizedMessage?: string,
    retryAfter?: number
  ) {
    super(message);
    this.name = 'AIRunError';
    this.failureClass = failureClass;
    this.localizedMessage = localizedMessage;
    this.retryAfter = retryAfter;
  }
}

export interface AGUITextMessageStartEvent extends AGUIBaseEvent {
  type: AGUIEventType.TEXT_MESSAGE_START;
  messageId: string;
  role: 'developer' | 'system' | 'assistant' | 'user' | 'tool';
}

export interface AGUITextMessageContentEvent extends AGUIBaseEvent {
  type: AGUIEventType.TEXT_MESSAGE_CONTENT;
  messageId: string;
  delta: string;
}

export interface AGUITextMessageEndEvent extends AGUIBaseEvent {
  type: AGUIEventType.TEXT_MESSAGE_END;
  messageId: string;
}

export interface AGUIToolCallStartEvent extends AGUIBaseEvent {
  type: AGUIEventType.TOOL_CALL_START;
  toolCallId: string;
  toolCallName: string;
  parentMessageId?: string;
}

export interface AGUIToolCallArgsEvent extends AGUIBaseEvent {
  type: AGUIEventType.TOOL_CALL_ARGS;
  toolCallId: string;
  delta: string;
}

export interface AGUIToolCallEndEvent extends AGUIBaseEvent {
  type: AGUIEventType.TOOL_CALL_END;
  toolCallId: string;
}

export interface AGUIToolCallResultEvent extends AGUIBaseEvent {
  type: AGUIEventType.TOOL_CALL_RESULT;
  messageId: string;
  toolCallId: string;
  content: string;
  role?: string;
}

export type AGUIEvent =
  | AGUIRunStartedEvent
  | AGUIRunFinishedEvent
  | AGUIRunErrorEvent
  | AGUITextMessageStartEvent
  | AGUITextMessageContentEvent
  | AGUITextMessageEndEvent
  | AGUIToolCallStartEvent
  | AGUIToolCallArgsEvent
  | AGUIToolCallEndEvent
  | AGUIToolCallResultEvent
  | AGUIBaseEvent;

/**
 * Uploaded file info returned from the server
 */
export interface UploadedFile {
  file_id: string;
  filename: string;
  size: number;
  content_type: string;
  thread_id: string;
}

/**
 * One revision-bound citation from the diagnosis rail's canonical response.
 * Server-authorized reads only; the shape mirrors ai.core EvidenceEntry.
 */
export interface DiagnosisEvidence {
  source_type: string;
  source_id: string;
  source_revision: string;
  as_of: string;
  authorization_class: string;
  claim: string;
  locator?: {
    field?: string | null;
    page?: number | null;
    chunk?: string | null;
  };
}

/**
 * Chat message structure
 */
export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant' | 'system' | 'tool';
  content: string;
  timestamp: Date;
  isStreaming?: boolean;
  toolCallId?: string;
  toolCallName?: string;
  /** Present only for diagnosis-rail answers: [] means visibly uncited. */
  evidence?: DiagnosisEvidence[];
  /** Model-declared confidence level accompanying `evidence`. */
  confidence?: string;
  /** S22: the structured question this turn ended by asking. */
  question?: QuestionPayload;
  /** S22: how a previously asked question was resolved by this turn. */
  questionResolution?: QuestionResolution;
  /** S28: server-observed entity chips (records this turn was about). */
  entities?: EntityChip[];
  /** R4: server-verified media evidence (photos/video segments retrieved). */
  mediaEvidence?: MediaEvidenceItem[];
  /** S46: live tool activity for this turn (never persisted; content-free). */
  toolActivity?: ToolActivityEntry[];
  /** One-shot permission to open the current view; never a report or persisted. */
  diagnosticOpening?: Opening;
  /**
   * S11: the consolidated v2 evidence attachment (claims, ordinal citation
   * manifest, coverage, turn-time scope stamp). Per-message immutable facts
   * about a COMPLETED turn — persisted like `entities`, and the server
   * projection overwrites the local copy on every sync.
   */
  evidenceAnalysis?: EvidenceAnalysisAttachment;
  sourceObservation?: SourceObservation;
  /** S11: live buffered-execution stage (closed enum; never persisted). */
  progressStage?: AnalysisProgressStage;
  /**
   * M2 PR 9 (GR-16): the content-free Context used record for this turn —
   * ids and counts only, allow-listed by `normalizeContextUsed` on every
   * envelope (legacy STATE_DELTA, AG-UI CUSTOM, reload projection).
   */
  contextUsed?: ContextUsedRecord;
  /**
   * P02/P33: the Work order this question or answer was about. The server
   * acknowledged it before the send, and the answer reloads with the same
   * ids. Display and navigation only; the Work page checks access again.
   */
  workFocus?: ChatWorkFocus;
  presentation?: AssistantPresentationV1;
  presentationData?: PresentationDataset[];
}

/** S46: one tool call's lifecycle as shown in the activity strip. */
export interface ToolActivityEntry {
  id: string;
  name: string;
  status: 'running' | 'ok' | 'denied' | 'error';
  durationMs?: number;
}

/** S28 entity chip: server-mapped model + pk, never model-invented. */
export interface EntityChip {
  model: string;
  pk: number;
  label: string;
  source?: string;
}

/** R4 media-evidence chip: server-verified retrieval hit, never model text. */
export interface MediaEvidenceItem {
  source_revision?: string | null;
  page_index?: number | null;
  attachment_id: number;
  model_type: string;
  model_id?: number | null;
  work_order_id?: number | null;
  media_type: string;
  timecode_start_s?: number | null;
  timecode_end_s?: number | null;
  segment_index: number;
  label: string;
}

/** S22 question card payload (server-derived; refs never reach the client). */
export interface QuestionOption {
  id: string;
  label: string;
  kind?: string;
  description?: string;
  recommended?: boolean;
}

export interface QuestionPayload {
  kind: 'clarification_question';
  interrupt_id: string;
  question_text: string;
  options: QuestionOption[];
  expires_at?: string;
  source?: string;
}

export interface QuestionResolution {
  interrupt_id: string;
  outcome: 'selected' | 'declined' | 'unmatched';
  selected_option_id?: string;
  matched_by?: string;
}

/**
 * Chat conversation/thread structure
 */
export interface ChatThread {
  /** The server has removed content but external cleanup needs a retry. */
  deletionPending?: boolean;
  id: string;
  title: string;
  messages: ChatMessage[];
  createdAt: Date;
  updatedAt: Date;
  /** S32b: true for read-only threads granted by another user. */
  shared?: boolean;
  /** True once the thread has a durable server row (owner-only actions). */
  isPersisted?: boolean;
}

/**
 * In-memory thread state; browser persistence projects metadata only.
 */
interface StoredThread {
  cachedAt?: number;
  id: string;
  title: string;
  messages: ChatMessage[];
  createdAt: string;
  updatedAt: string;
  isPersisted?: boolean;
  deletionPending?: boolean;
}

/**
 * S1: the active analysis scope of the current thread, as the UI consumes
 * it. Server-only state — never written to localStorage (the sharedThreads
 * precedent), so a scope change made elsewhere is authoritative on the
 * next fetch and nothing stale survives a reload.
 */
export interface ActiveThreadScope {
  mode: AnalysisScopeMode;
  version: number;
  displayLabel: string;
  editable: boolean;
  machineCount?: number;
  /**
   * Canonical machine ids when the full scope payload was observed (the
   * shared context preflight reuses a matching scope without a redundant
   * PUT); absent on summary-derived scopes, which fall back to the
   * single-machine display-label match.
   */
  machineIds?: number[];
}

/**
 * Server thread sync response
 */
interface ThreadSyncResponse {
  /** M2 PR 9: the generated wire row (label-only `summary`, may be ''). */
  threads: ThreadInfo[];
  sync_token: string | null;
  has_more: boolean;
  next_cursor?: string | null;
  cache_context?: string | null;
  /** S32b: read-only threads granted to the caller ([] when dark). */
  shared_threads?: ThreadInfo[];
  /** S49: server capability advertisement (absent on older backends). */
  capabilities?: Record<string, boolean>;
}

/**
 * Server message format
 */
interface ServerMessage {
  id: string;
  role: string;
  content: string;
  timestamp: string;
  tool_name?: string;
  workflow_id?: string;
  question?: QuestionPayload;
  question_resolution?: QuestionResolution;
  provenance?: { confidence?: string; evidence?: DiagnosisEvidence[] } | null;
  entities?: EntityChip[] | null;
  media_evidence?: MediaEvidenceItem[] | null;
  /** S11: the SAME object shape the live wires delivered (no re-nesting). */
  evidence_analysis?: unknown;
  source_observation?: unknown;
  /** M2 PR 9: the persisted Context used record (owner-only keys stripped). */
  context_used?: unknown;
  /** P02/P33: the verified Work ids an answer was about (owner-only). */
  work_focus?: unknown;
  /** P02/P33: how that Work stands now for the owner (re-checked on read). */
  work_focus_state?: unknown;
  work_focus_reference_states?: unknown;
  presentation?: unknown;
  presentation_data?: unknown;
  response_state?: string;
}

/**
 * AI Chat API configuration
 */
export interface AIChatConfig {
  /** API endpoint for chat completions */
  endpoint?: string;
  /** Enable streaming responses */
  streaming?: boolean;
  /** System prompt to set AI behavior */
  systemPrompt?: string;
  /** Maximum tokens in response */
  maxTokens?: number;
}

const DEFAULT_CONFIG: AIChatConfig = {
  endpoint: '/api/ai/chat/',
  streaming: true,
  systemPrompt: `You are a helpful AI assistant for AIMMS, an inventory management system.
You can help users with:
- Searching for parts, stock items, and orders
- Creating new parts, stock locations, and suppliers
- Understanding inventory workflows and best practices
- Automating repetitive tasks

Be concise, helpful, and proactive in suggesting actions.`,
  maxTokens: 2048
};

/**
 * Fetch threads from server
 */
async function fetchServerThreads(
  host: string,
  query?: string,
  cursor?: string | null
): Promise<ThreadSyncResponse | null> {
  try {
    const search = query?.trim()
      ? `&q=${encodeURIComponent(query.trim().slice(0, 200))}`
      : '';
    const response = await fetch(
      `${host}/threads?include_persisted=true&limit=50${search}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`,
      {
        method: 'GET',
        headers: {
          'Content-Type': 'application/json'
        },
        credentials: 'include'
      }
    );

    if (!response.ok) {
      console.error('Failed to fetch server threads:', response.status);
      return null;
    }

    const data = (await response.json()) as ThreadSyncResponse;
    return data;
  } catch (error) {
    console.error('Error fetching server threads:', error);
    return null;
  }
}

/**
 * S50 wire selection: 'legacy' | 'agui' via the localStorage escape hatch
 * (`aimms.wire`), else auto — agui iff the server advertised it on the last
 * /threads sync. `sessionDisabled` is the mid-session 404/405 fallback latch.
 */
function wirePreference(
  sessionDisabled: boolean,
  capabilities: Record<string, boolean>
): 'agui' | 'legacy' {
  // The 404/405 latch wins even over a forced 'agui' — otherwise a forced
  // preference against a flag-off server probes /agui once per send.
  if (sessionDisabled) return 'legacy';
  try {
    const stored = localStorage.getItem('aimms.wire');
    if (stored === 'legacy' || stored === 'agui') return stored;
  } catch {
    // Storage unavailable (private mode) — fall through to auto.
  }
  return capabilities.agui === true ? 'agui' : 'legacy';
}

/**
 * Fetch a specific thread with messages from server
 */
async function fetchServerThread(
  threadId: string,
  host: string,
  beforeSequence?: number
): Promise<{
  messages: ChatMessage[];
  title: string;
  created_at: string;
  updated_at: string;
  active_scope: ActiveScopeSummary | null;
  shared: boolean;
  nextBeforeSequence: number | null;
} | null> {
  try {
    const response = await fetch(
      `${host}/threads/${encodeURIComponent(threadId)}?include_messages=true&message_limit=50${beforeSequence ? `&before_sequence=${beforeSequence}` : ''}`,
      {
        method: 'GET',
        headers: {
          'Content-Type': 'application/json'
        },
        credentials: 'include'
      }
    );

    if (!response.ok) {
      console.error('Failed to fetch server thread:', response.status);
      return null;
    }

    const data = await response.json();

    // Convert server messages to ChatMessage format
    const messages: ChatMessage[] = (data.messages || []).map(
      (m: ServerMessage) => ({
        id: m.id,
        role: m.role as ChatMessage['role'],
        content: m.content,
        timestamp: new Date(m.timestamp),
        toolCallName: m.tool_name,
        // S22 reload fidelity: cards, resolutions and provenance survive.
        question: m.question ?? undefined,
        questionResolution: m.question_resolution ?? undefined,
        evidence: Array.isArray(m.provenance?.evidence)
          ? m.provenance.evidence
          : undefined,
        confidence: m.provenance?.confidence ?? undefined,
        // S28: chips reload from persisted metadata.
        entities: Array.isArray(m.entities) ? m.entities : undefined,
        // R4: media-evidence chips reload the same way.
        mediaEvidence: Array.isArray(m.media_evidence)
          ? m.media_evidence
          : undefined,
        // S11: the consolidated evidence attachment reloads byte-faithfully
        // through the SAME normalizer every live wire uses (Q83).
        evidenceAnalysis:
          normalizeEvidenceAnalysis(m.evidence_analysis) ?? undefined,
        sourceObservation:
          normalizeSourceObservation(m.source_observation) ?? undefined,
        // M2 PR 9: the Context used record reloads through the same
        // allow-list normalizer every live wire uses.
        contextUsed: normalizeContextUsed(m.context_used) ?? undefined,
        // P02/P33: the answer's Work focus reloads as ids only; a malformed
        // value is dropped rather than shown as a link.
        workFocus:
          reloadedWorkFocus(
            m.work_focus,
            m.work_focus_state,
            m.work_focus_reference_states
          ) ?? undefined,
        presentation: normalizePresentation(m.presentation) ?? undefined,
        presentationData: normalizePresentationData(m.presentation_data)
      })
    );

    return {
      messages,
      title:
        data.title ||
        threadSummaryLabel(data.summary).substring(0, 50) ||
        'Chat',
      created_at: data.created_at,
      updated_at: data.updated_at,
      // S1: compact scope summary (absent on older backends).
      active_scope: data.active_scope ?? null,
      shared: Boolean(data.shared),
      nextBeforeSequence:
        data.has_earlier && Number.isSafeInteger(data.next_before_sequence)
          ? data.next_before_sequence
          : null
    };
  } catch (error) {
    console.error('Error fetching server thread:', error);
    return null;
  }
}

/**
 * Plan C: the canonical ActiveThreadScope projection of a full scope
 * payload (ids included) — shared by state application and the preflight's
 * "fetch the full scope" decision input.
 */
export function activeScopeFromPayload(
  payload: ThreadScopePayload
): ActiveThreadScope {
  return {
    mode: payload.scope.mode,
    version: payload.version,
    displayLabel: payload.display_label,
    editable: payload.editable,
    machineCount: payload.scope.machine_ids.length,
    machineIds: payload.scope.machine_ids
  };
}

/**
 * S1: fetch the full analysis-scope payload for one thread. A 404 means
 * the thread has no server row yet (or no scope) — rendered "unconfirmed".
 */
async function fetchThreadScope(
  threadId: string,
  host: string
): Promise<ThreadScopePayload | null> {
  try {
    const response = await fetch(
      `${host}/threads/${encodeURIComponent(threadId)}/scope`,
      {
        method: 'GET',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include'
      }
    );
    if (!response.ok) {
      return null;
    }
    return parseThreadScopePayload(await response.json(), threadId);
  } catch (error) {
    console.error('Error fetching thread scope:', error);
    return null;
  }
}

/** S1: machine-readable outcomes of a scope update. */
type ScopeUpdateResult =
  | { ok: true; payload: ThreadScopePayload }
  | {
      ok: false;
      code:
        | 'scope_version_conflict'
        | 'scope_update_rejected'
        | 'invalid_scope_acknowledgement'
        | 'not_found'
        | 'error';
    };

/**
 * S1: replace a thread's analysis scope under optimistic concurrency. The
 * server re-authorizes every referenced asset; a rejection is generic by
 * design and must be surfaced without inventing detail.
 */
async function updateThreadScope(
  threadId: string,
  host: string,
  expectedVersion: number,
  scope: AnalysisScopeUpdate
): Promise<ScopeUpdateResult> {
  try {
    const response = await fetch(
      `${host}/threads/${encodeURIComponent(threadId)}/scope`,
      {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json',
          ...csrfHeaders()
        },
        credentials: 'include',
        body: JSON.stringify({ expected_version: expectedVersion, scope })
      }
    );
    if (response.ok) {
      const payload = parseScopeAcknowledgement(
        await response.json(),
        threadId,
        expectedVersion,
        scope
      );
      return payload
        ? { ok: true, payload }
        : { ok: false, code: 'invalid_scope_acknowledgement' };
    }
    const body = await response.json().catch(() => ({}));
    const detail = typeof body?.detail === 'string' ? body.detail : '';
    if (response.status === 409 && detail === 'scope_version_conflict') {
      return { ok: false, code: 'scope_version_conflict' };
    }
    if (detail === 'scope_update_rejected') {
      return { ok: false, code: 'scope_update_rejected' };
    }
    if (response.status === 404) {
      return { ok: false, code: 'not_found' };
    }
    return { ok: false, code: 'error' };
  } catch (error) {
    console.error('Error updating thread scope:', error);
    return { ok: false, code: 'error' };
  }
}

/** P02/P33: machine-readable outcomes of a Work-focus acknowledgement. */
export type WorkFocusResult =
  | { ok: true; acknowledgement: WorkFocusAcknowledgement }
  | {
      ok: false;
      code:
        | 'work_focus_rejected'
        | 'invalid_work_focus_acknowledgement'
        | 'not_found'
        | 'error';
    };

/**
 * P02/P33: ask the server to acknowledge one exact Work at one exact
 * lifecycle version for this thread. Refusals are generic by design; a 200
 * that names another thread, Work or version is not an acknowledgement.
 */
async function requestWorkFocus(
  threadId: string,
  host: string,
  workOrderId: number | null,
  expectedVersion: number | null,
  requestId?: number,
  requestVersion?: number,
  component?: ComponentFocusReference,
  evidence?: EvidenceFocusReference
): Promise<WorkFocusResult> {
  if ((requestId === undefined) !== (requestVersion === undefined))
    return { ok: false, code: 'invalid_work_focus_acknowledgement' };
  try {
    const response = await fetch(
      `${host}/threads/${encodeURIComponent(threadId)}/work-focus`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...csrfHeaders()
        },
        credentials: 'include',
        body: JSON.stringify({
          work_order_id: workOrderId,
          expected_version: expectedVersion,
          ...(component ? { component } : {}),
          ...(evidence ? { evidence } : {}),
          ...(requestId !== undefined
            ? { request_id: requestId, request_version: requestVersion }
            : {})
        })
      }
    );
    if (response.ok) {
      const acknowledgement = parseWorkFocusAcknowledgement(
        await response.json().catch(() => null),
        threadId,
        workOrderId,
        expectedVersion,
        requestId,
        requestVersion,
        component,
        evidence
      );
      return acknowledgement
        ? { ok: true, acknowledgement }
        : { ok: false, code: 'invalid_work_focus_acknowledgement' };
    }
    const body = await response.json().catch(() => ({}));
    if (body?.detail === 'work_focus_rejected') {
      return { ok: false, code: 'work_focus_rejected' };
    }
    if (response.status === 404) return { ok: false, code: 'not_found' };
    return { ok: false, code: 'error' };
  } catch (error) {
    console.error('Error acknowledging work focus:', error);
    return { ok: false, code: 'error' };
  }
}

/**
 * Delete a thread on the server
 */
async function deleteServerThread(
  threadId: string,
  host: string,
  forgetConfirmed = false
): Promise<ThreadDeleteResult> {
  try {
    const response = await fetch(
      `${host}/threads/${encodeURIComponent(threadId)}${forgetConfirmed ? '?forget_confirmed=true' : ''}`,
      {
        method: 'DELETE',
        headers: {
          'Content-Type': 'application/json',
          ...csrfHeaders()
        },
        credentials: 'include'
      }
    );
    if (response.status === 404) return 'deleted';
    if (!response.ok) return 'error';
    const result = await response.json();
    return result.status === 'purge_incomplete'
      ? 'purge_incomplete'
      : result.status === 'deleted'
        ? 'deleted'
        : 'error';
  } catch (error) {
    console.error('Error deleting server thread:', error);
    return 'error';
  }
}

/**
 * Update thread title on server
 */
async function updateServerThreadTitle(
  threadId: string,
  title: string,
  host: string
): Promise<boolean> {
  try {
    const response = await fetch(
      `${host}/threads/${encodeURIComponent(threadId)}?title=${encodeURIComponent(title)}`,
      {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json',
          ...csrfHeaders()
        },
        credentials: 'include'
      }
    );
    return response.ok;
  } catch (error) {
    console.error('Error updating server thread title:', error);
    return false;
  }
}

/**
 * S32b: grant or revoke read access on an owned thread. Returns the server
 * error detail on failure so the UI can report "unknown user" vs "disabled".
 */
async function postThreadShare(
  threadId: string,
  username: string,
  host: string,
  action: 'share' | 'revoke-share'
): Promise<{ ok: boolean; detail?: string }> {
  try {
    const response = await fetch(
      `${host}/threads/${encodeURIComponent(threadId)}/${action}`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...csrfHeaders()
        },
        credentials: 'include',
        body: JSON.stringify({ username })
      }
    );
    if (response.ok) {
      return { ok: true };
    }
    const body = await response.json().catch(() => ({}));
    return { ok: false, detail: body?.detail ?? `HTTP ${response.status}` };
  } catch (error) {
    console.error('Error updating thread share:', error);
    return { ok: false, detail: 'network error' };
  }
}

/**
 * Generate a unique message ID
 */
function generateMessageId(): string {
  return `msg_${Date.now()}_${Math.random().toString(36).substring(2, 9)}`;
}

/**
 * Generate a unique thread ID
 */
function generateThreadId(): string {
  return `thread_${Date.now()}_${Math.random().toString(36).substring(2, 9)}`;
}

/**
 * Generate a title from the first message
 */
function generateThreadTitle(message: string): string {
  const maxLength = 30;
  const trimmed = message.trim().replace(/\n/g, ' ');
  return trimmed.length > maxLength
    ? `${trimmed.substring(0, maxLength)}...`
    : trimmed;
}

/**
 * Custom hook for AI Chat functionality
 * Designed to integrate with Azure AI Foundry backend
 * Supports multiple conversation threads
 */
export function useAIChat(config: AIChatConfig = {}) {
  const mergedConfig = { ...DEFAULT_CONFIG, ...config };

  // Get current user from InvenTree auth state
  const user = useUserState();
  const isLoggedIn = user.isLoggedIn();
  const backendHost = useLocalState((state) => state.getHost());

  const generation = useAIChatState((state) => state.sessionGeneration);
  const cacheKey = chatIndexKey(backendHost, user.userId());
  const sessionAliveRef = useRef(true);
  const [initialIndex] = useState(() => readChatIndex(cacheKey));
  const cacheContextRef = useRef(initialIndex.context);
  const capabilitiesRef = useRef<Record<string, boolean>>({});
  const sessionIsCurrent = useCallback(() => {
    const currentUser = useUserState.getState();
    return (
      sessionAliveRef.current &&
      currentUser.isLoggedIn() &&
      generation === useAIChatState.getState().sessionGeneration &&
      cacheKey ===
        chatIndexKey(useLocalState.getState().getHost(), currentUser.userId())
    );
  }, [cacheKey, generation]);
  // Every list/search/page response can reveal a changed client boundary.
  const acceptThreadContext = useCallback(
    (response: ThreadSyncResponse) => {
      if (!sessionIsCurrent()) return false;
      const context = response.cache_context ?? null;
      if (
        cacheContextRef.current &&
        context &&
        cacheContextRef.current !== context
      ) {
        useAIChatState.getState().resetSession();
        return false;
      }
      cacheContextRef.current = context;
      return true;
    },
    [sessionIsCurrent]
  );
  const saveStoredThreads = useCallback(
    (rows: StoredThread[]) => {
      if (sessionIsCurrent())
        writeChatIndex(cacheKey, rows, cacheContextRef.current);
    },
    [cacheKey, sessionIsCurrent]
  );

  // Cached ids can seed a resume request, but cached titles/messages never
  // render before a current server read. Unsaved conversations live in RAM.
  const [storedThreads, setStoredThreads] = useState<StoredThread[]>(() =>
    initialIndex.threads.map((row) => ({
      ...row,
      title: '',
      messages: [],
      isPersisted: true
    }))
  );

  // S32b: read-only threads granted by other users. Server-only state —
  // never written to localStorage, so a revocation takes effect on the
  // next sync with nothing stale left behind.
  const [sharedThreads, setSharedThreads] = useState<ChatThread[]>([]);
  const [activeThreadShared, setActiveThreadShared] = useState(false);

  // S1: the active thread's analysis scope. Server-only state (the
  // sharedThreads precedent) — never localStorage. The version ref is what
  // sends attach as `expected_scope_version`; null = never observed, and
  // an unobserved version is OMITTED so brand-new client-minted threads
  // don't 404 in the server's staleness check before their first turn.
  const [activeScope, setActiveScope] = useState<ActiveThreadScope | null>(
    null
  );
  const activeScopeVersionRef = useRef<number | null>(null);
  const [scopeCapable, setScopeCapable] = useState(false);
  // Plan C: the thread-focus endpoints are advertised alongside the scope
  // endpoints. An explicit selection is BLOCKED (never display-only) when
  // the backend cannot confirm it.
  const [focusCapable, setFocusCapable] = useState(false);
  // P02/P33: the server advertises the Work-focus contract; without it a
  // Work launch sends nothing rather than a question without its Work.
  const [workFocusCapable, setWorkFocusCapable] = useState(false);
  const [referenceFocusCapable, setReferenceFocusCapable] = useState(false);
  const [requestFocusCapable, setRequestFocusCapable] = useState(false);
  // S1: a send bounced on scope_version_conflict; the bounced turn is kept
  // for one-click resend once the refreshed scope has been reviewed.
  const [scopeConflict, setScopeConflict] = useState(false);
  const lastTurnRef = useRef<{
    content: string;
    fileIds?: string[];
    // P02/P33: a focused turn resends only with a fresh acknowledgement.
    workFocus?: ChatWorkFocus;
  } | null>(null);

  // VOICE-H06: the hydration tracker fences awaited summary-scope reads
  // against newer scope observations (PUT acks, newer summaries, denials);
  // `cacheKeyRef` lets a hydration read verify the account is unchanged.
  const scopeHydrationRef = useRef(createScopeHydrationTracker());
  const cacheKeyRef = useRef(cacheKey);
  cacheKeyRef.current = cacheKey;

  const applyScopeState = useCallback((scope: ActiveThreadScope | null) => {
    if (activeScopeVersionRef.current !== (scope?.version ?? null)) {
      window.dispatchEvent(new Event(diagnosticBoundaryEvent));
    }
    activeScopeVersionRef.current = scope ? scope.version : null;
    scopeHydrationRef.current.fence();
    setActiveScope(scope);
  }, []);

  const applyScopeSummary = useCallback(
    (summary: ActiveScopeSummary | null | undefined, shared: boolean): void => {
      if (!summary) {
        applyScopeState(null);
        return;
      }
      applyScopeState(summaryDerivedScope(summary, shared));
    },
    [applyScopeState]
  );

  const applyScopePayload = useCallback(
    (payload: ThreadScopePayload | null): void => {
      if (!payload) {
        applyScopeState(null);
        return;
      }
      applyScopeState(activeScopeFromPayload(payload));
    },
    [applyScopeState]
  );

  const [activeThreadId, setActiveThreadId] = useState<string>(
    () => initialIndex.threads[0]?.id ?? generateThreadId()
  );
  const {
    messages,
    setMessages,
    isLoading,
    setIsLoading,
    error,
    setError,
    beforeSequence,
    loadingEarlier,
    setLoadingEarlier,
    setBeforeSequence,
    patch: patchThreadRuntime,
    retire: retireThreadRuntime
  } = useChatThreadRuntime(activeThreadId, sessionIsCurrent);
  const [isSyncing, setIsSyncing] = useState(isLoggedIn);
  const [lastSyncTime, setLastSyncTime] = useState<Date | null>(null);

  // S22/S23: at most one armed question per thread (server single-slot).
  const [pendingQuestion, setPendingQuestion] =
    useState<QuestionPayload | null>(null);
  // Interrupt ids answered from THIS client (click or typed) so their frozen
  // cards read "Answered in chat" instead of "No longer active" before the
  // server resolution converges.
  const [answeredQuestionIds, setAnsweredQuestionIds] = useState<Set<string>>(
    () => new Set()
  );

  const abortControllerRef = useRef<AbortController | null>(null);
  const bulkDeletionControllerRef = useRef<AbortController | null>(null);
  const exportInProgressRef = useRef(false);
  const syncInProgressRef = useRef(false);
  const syncRunRef = useRef(0);
  // S50: latched when /agui answers 404/405 mid-session — the rest of the
  // session stays on the legacy wire without further probing.
  const aguiDisabledRef = useRef(false);
  const storedThreadsRef = useRef(storedThreads);
  const activeThreadIdRef = useRef(activeThreadId);
  const selectionVersionRef = useRef(0);
  const earlierRequestRef = useRef(0);
  const [threadCursor, setThreadCursor] = useState<string | null>(null);
  const [loadingMoreThreads, setLoadingMoreThreads] = useState(false);
  const moreThreadsRequestRef = useRef(false);
  const threadListVersionRef = useRef(0);
  storedThreadsRef.current = storedThreads;
  activeThreadIdRef.current = activeThreadId;

  useEffect(() => {
    sessionAliveRef.current = true;
    return () => {
      sessionAliveRef.current = false;
      selectionVersionRef.current += 1;
      threadListVersionRef.current += 1;
      earlierRequestRef.current += 1;
      syncRunRef.current += 1;
      syncInProgressRef.current = false;
      abortControllerRef.current?.abort();
      bulkDeletionControllerRef.current?.abort();
      storedThreadsRef.current = [];
    };
  }, []);

  const clearThreadContent = useCallback(
    (threadId: string) => {
      patchThreadRuntime(threadId, emptyChatThreadRuntime());
      queryClient.removeQueries({ queryKey: ['ai-evidence-set', threadId] });
      setStoredThreads((previous) => {
        const next = previous.map((thread) =>
          thread.id === threadId ? { ...thread, messages: [] } : thread
        );
        storedThreadsRef.current = next;
        return next;
      });
    },
    [patchThreadRuntime]
  );

  // Get absolute chat and API URLs from the configured Django backend.
  const chatEndpoint = resolveBackendUrl(
    mergedConfig.endpoint || DEFAULT_CONFIG.endpoint!,
    backendHost
  ).replace(/\/$/, '');
  const aiHost = chatEndpoint.replace(/\/chat\/?$/, '');

  /**
   * VOICE-H06: hydrate a summary-derived scope through the FULL authorized
   * scope endpoint so the active scope carries canonical machine ids (the
   * preflight's reuse decision input) instead of falling back to a display
   * label. The awaited read is fenced by thread, selection version, session,
   * account key AND scope request ordering — it can never overwrite a newer
   * scope ack or another thread. A failed/revoked/null response keeps the
   * summary display without ids (unconfirmed, never label-authorized).
   */
  const hydrateActiveScopeSummary = useCallback(
    async (
      threadId: string,
      summary: ActiveScopeSummary | null | undefined,
      shared: boolean
    ): Promise<void> => {
      if (!summary) return;
      const selectionVersion = selectionVersionRef.current;
      const accountKey = cacheKey;
      const isCurrent = () =>
        sessionIsCurrent() &&
        activeThreadIdRef.current === threadId &&
        selectionVersionRef.current === selectionVersion &&
        cacheKeyRef.current === accountKey;
      const result = await scopeHydrationRef.current.hydrate({
        threadId,
        shared,
        summary,
        isCurrent,
        fetchScope: () => fetchThreadScope(threadId, aiHost),
        project: activeScopeFromPayload
      });
      if (result.status !== 'applied' || !isCurrent()) return;
      // A strictly older scope version is provably stale; equal versions
      // apply so the canonical ids arrive for the displayed summary.
      const observed = activeScopeVersionRef.current;
      if (observed !== null && result.scope.version < observed) return;
      applyScopeState(result.scope);
    },
    [aiHost, applyScopeState, sessionIsCurrent]
  );

  // Plan C: the conversation-focus state follows the visible thread. It is
  // server-derived only (GET/PUT acks); an untouched client-minted thread
  // has no row (404 = no focus, no observed version — the owner focus PUT
  // materializes it on first commit).
  useEffect(() => {
    const focus = useThreadFocusState.getState();
    focus.bind({
      threadId: activeThreadId,
      shared: activeThreadShared,
      host: aiHost
    });
    void focus.refresh();
  }, [activeThreadId, activeThreadShared, aiHost]);

  /**
   * Sync threads with the server
   * Merges server threads with local threads, server wins on conflicts
   */
  const syncThreads = useCallback(async () => {
    if (
      syncInProgressRef.current ||
      !sessionIsCurrent() ||
      !isLoggedIn ||
      bulkDeletionControllerRef.current ||
      abortControllerRef.current
    ) {
      return;
    }

    syncInProgressRef.current = true;
    const syncRun = ++syncRunRef.current;
    setIsSyncing(true);
    const selectionVersion = selectionVersionRef.current;
    const listVersion = ++threadListVersionRef.current;

    try {
      const serverData = await fetchServerThreads(aiHost);

      if (
        !serverData ||
        !sessionIsCurrent() ||
        selectionVersion !== selectionVersionRef.current ||
        listVersion !== threadListVersionRef.current
      ) {
        return;
      }

      if (!acceptThreadContext(serverData)) return;
      capabilitiesRef.current = serverData.capabilities ?? {};
      // S1: the capability advertisement gates the whole scope feature.
      setScopeCapable(Boolean(serverData.capabilities?.thread_scope));
      // Plan C: focus support rides the same advertisement (an explicit
      // `thread_focus` key when present, else the thread-rail family).
      setFocusCapable(
        Boolean(
          serverData.capabilities?.thread_focus ??
            serverData.capabilities?.thread_scope
        )
      );
      setWorkFocusCapable(Boolean(serverData.capabilities?.work_focus));
      setReferenceFocusCapable(
        Boolean(serverData.capabilities?.component_evidence_focus)
      );
      setRequestFocusCapable(
        Boolean(serverData.capabilities?.investigation_request_focus)
      );
      setThreadCursor(serverData.next_cursor ?? null);

      const localThreads = storedThreadsRef.current;
      setSharedThreads(
        (serverData.shared_threads ?? []).map((thread) => ({
          id: thread.thread_id,
          title:
            thread.title || threadSummaryLabel(thread.summary) || 'Shared chat',
          messages: [],
          createdAt: new Date(thread.created_at ?? Date.now()),
          updatedAt: new Date(thread.last_activity ?? Date.now()),
          shared: true
        }))
      );
      const serverIds = new Set(
        serverData.threads.map((thread) => thread.thread_id)
      );
      const mergedThreads: StoredThread[] = serverData.threads.map(
        (serverThread) => ({
          id: serverThread.thread_id,
          title:
            serverThread.title ||
            threadSummaryLabel(serverThread.summary) ||
            'Chat',
          // A successful server sync makes durable history authoritative. The
          // detail endpoint supplies messages when this thread becomes active.
          messages: [],
          createdAt: serverThread.created_at || new Date().toISOString(),
          updatedAt: serverThread.last_activity || new Date().toISOString(),
          isPersisted: true,
          cachedAt: Date.now()
        })
      );

      // Preserve only current-session unsaved conversations. Threads which
      // were previously known to be durable but disappeared from the server
      // are removed rather than resurrected from stale localStorage.
      for (const localThread of localThreads) {
        if (
          !serverIds.has(localThread.id) &&
          (!localThread.isPersisted || localThread.deletionPending)
        ) {
          mergedThreads.push(localThread);
        }
      }

      // Absence from page one is not deletion. Keep a selected older row only
      // long enough to reauthorize it through the detail endpoint below.
      const olderActive = localThreads.find(
        (thread) =>
          thread.id === activeThreadIdRef.current &&
          thread.isPersisted &&
          !thread.deletionPending
      );
      if (olderActive && !serverIds.has(olderActive.id)) {
        mergedThreads.push({ ...olderActive, messages: [] });
        serverIds.add(olderActive.id);
      }

      mergedThreads.sort(
        (a, b) =>
          new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime()
      );

      let nextActiveThreadId = activeThreadIdRef.current;
      if (!mergedThreads.some((thread) => thread.id === nextActiveThreadId)) {
        nextActiveThreadId = mergedThreads[0]?.id || generateThreadId();
        activeThreadIdRef.current = nextActiveThreadId;
        setActiveThreadId(nextActiveThreadId);
        useAIChatState.getState().clearHint();
        patchThreadRuntime(nextActiveThreadId, emptyChatThreadRuntime());
        setPendingQuestion(null);
        applyScopeState(null);
      }

      storedThreadsRef.current = mergedThreads;
      saveStoredThreads(mergedThreads);
      setStoredThreads(mergedThreads);

      if (serverIds.has(nextActiveThreadId)) {
        const serverThread = await fetchServerThread(
          nextActiveThreadId,
          aiHost
        );
        if (
          !sessionIsCurrent() ||
          selectionVersion !== selectionVersionRef.current ||
          listVersion !== threadListVersionRef.current
        )
          return;
        if (serverThread) {
          patchThreadRuntime(nextActiveThreadId, {
            beforeSequence: serverThread.nextBeforeSequence,
            error: null
          });
          const withAuthoritativeMessages = mergedThreads.map((thread) =>
            thread.id === nextActiveThreadId
              ? {
                  ...thread,
                  title: serverThread.title || thread.title,
                  messages: serverThread.messages,
                  createdAt: serverThread.created_at || thread.createdAt,
                  updatedAt: serverThread.updated_at || thread.updatedAt,
                  cachedAt: Date.now()
                }
              : thread
          );
          storedThreadsRef.current = withAuthoritativeMessages;
          saveStoredThreads(withAuthoritativeMessages);
          setStoredThreads(withAuthoritativeMessages);
          if (activeThreadIdRef.current === nextActiveThreadId) {
            patchThreadRuntime(nextActiveThreadId, {
              messages: serverThread.messages,
              isLoading: false
            });
            // S1: the detail's scope summary is authoritative for the UI.
            applyScopeSummary(serverThread.active_scope, serverThread.shared);
            // VOICE-H06: hydrate canonical machine ids via the full scope.
            void hydrateActiveScopeSummary(
              nextActiveThreadId,
              serverThread.active_scope,
              serverThread.shared
            );
            setActiveThreadShared(serverThread.shared);
            const last = serverThread.messages.at(-1);
            const unexpired =
              !last?.question?.expires_at ||
              new Date(last.question.expires_at) > new Date();
            setPendingQuestion(
              !serverThread.shared && last?.question && unexpired
                ? last.question
                : null
            );
          }
        } else if (activeThreadIdRef.current === nextActiveThreadId) {
          clearThreadContent(nextActiveThreadId);
          setPendingQuestion(null);
          applyScopeState(null);
          patchThreadRuntime(nextActiveThreadId, {
            error: 'Conversation is unavailable. Refresh and try again.'
          });
        }
      } else {
        const localActive = mergedThreads.find(
          (thread) => thread.id === nextActiveThreadId
        );
        if (activeThreadIdRef.current === nextActiveThreadId) {
          patchThreadRuntime(nextActiveThreadId, {
            messages: localActive?.messages || [],
            isLoading: false
          });
          if (localActive?.deletionPending) {
            patchThreadRuntime(nextActiveThreadId, {
              error:
                'Conversation deletion is awaiting cleanup. Retry deletion to finish.'
            });
          }
        }
      }

      setLastSyncTime(new Date());
    } catch (error) {
      console.error('Error syncing threads:', error);
    } finally {
      if (syncRun === syncRunRef.current) {
        setIsSyncing(false);
        syncInProgressRef.current = false;
      }
    }
  }, [
    isLoggedIn,
    aiHost,
    applyScopeSummary,
    applyScopeState,
    hydrateActiveScopeSummary,
    sessionIsCurrent,
    saveStoredThreads,
    patchThreadRuntime,
    clearThreadContent,
    acceptThreadContext
  ]);

  /**
   * Load thread messages from server if not available locally
   */
  const loadThreadFromServer = useCallback(
    async (threadId: string): Promise<ChatMessage[] | null> => {
      const selectionVersion = selectionVersionRef.current;
      const serverData = await fetchServerThread(threadId, aiHost);
      if (
        !sessionIsCurrent() ||
        selectionVersion !== selectionVersionRef.current ||
        activeThreadIdRef.current !== threadId
      )
        return null;
      if (serverData) {
        patchThreadRuntime(threadId, {
          beforeSequence: serverData.nextBeforeSequence
        });
        // S22 reload fidelity: re-arm iff the question is on the LAST message
        // and unexpired — matching the server's answer-window semantics
        // (only the immediately-following turn can answer).
        const last = serverData.messages[serverData.messages.length - 1];
        const expiresAt = last?.question?.expires_at;
        const unexpired = !expiresAt || new Date(expiresAt) > new Date();
        setPendingQuestion(
          !serverData.shared && last?.question && unexpired
            ? last.question
            : null
        );
        // S1: scope rides the detail projection; only the active thread's
        // scope may occupy the banner state.
        if (activeThreadIdRef.current === threadId) {
          applyScopeSummary(serverData.active_scope, serverData.shared);
          // VOICE-H06: hydrate canonical machine ids via the full scope.
          void hydrateActiveScopeSummary(
            threadId,
            serverData.active_scope,
            serverData.shared
          );
          setActiveThreadShared(serverData.shared);
        }
        // Update stored thread with messages
        setStoredThreads((prev) => {
          const idx = prev.findIndex((t) => t.id === threadId);
          if (idx >= 0) {
            const updated = [...prev];
            updated[idx] = {
              ...updated[idx],
              messages: serverData.messages,
              title: serverData.title || updated[idx].title,
              createdAt: serverData.created_at || updated[idx].createdAt,
              updatedAt: serverData.updated_at || updated[idx].updatedAt,
              cachedAt: Date.now()
            };
            saveStoredThreads(updated);
            storedThreadsRef.current = updated;
            return updated;
          }
          if (!serverData.shared) {
            const updated = [
              ...prev,
              {
                id: threadId,
                title: serverData.title,
                messages: serverData.messages,
                createdAt: serverData.created_at,
                updatedAt: serverData.updated_at,
                isPersisted: true,
                cachedAt: Date.now()
              }
            ];
            storedThreadsRef.current = updated;
            saveStoredThreads(updated);
            return updated;
          }
          return prev;
        });
        return serverData.messages;
      }
      clearThreadContent(threadId);
      return null;
    },
    [
      aiHost,
      applyScopeSummary,
      hydrateActiveScopeSummary,
      sessionIsCurrent,
      saveStoredThreads,
      patchThreadRuntime,
      clearThreadContent
    ]
  );

  // Revalidate on entry and when returning to the tab, including grant changes
  // made elsewhere. Long-running turns keep ownership until they settle.
  useEffect(() => {
    void syncThreads();
    const refresh = () => {
      if (document.visibilityState === 'visible') void syncThreads();
    };
    window.addEventListener('focus', refresh);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      window.removeEventListener('focus', refresh);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [syncThreads]);

  const threads: ChatThread[] = storedThreads
    .filter((thread) => thread.title || thread.deletionPending)
    .map((t: StoredThread) => ({
      ...t,
      createdAt: new Date(t.createdAt),
      updatedAt: new Date(t.updatedAt)
    }));

  /**
   * Search durable threads by title or message content (S20 A8).
   *
   * Server-side and boundary-scoped: the ledger query runs inside the
   * caller's own owner/scope boundary, so it can only match their threads.
   * Returns lightweight rows without touching local thread state.
   */
  const searchThreads = useCallback(
    async (
      query: string,
      cursor?: string | null
    ): Promise<{ threads: ChatThread[]; nextCursor: string | null }> => {
      const serverData = await fetchServerThreads(aiHost, query, cursor);
      if (!serverData || !acceptThreadContext(serverData))
        throw new Error('Conversation search unavailable');
      return {
        threads: serverData.threads.map((thread) => ({
          id: thread.thread_id,
          title: thread.title || threadSummaryLabel(thread.summary) || 'Chat',
          messages: [],
          createdAt: new Date(thread.created_at ?? Date.now()),
          updatedAt: new Date(thread.last_activity ?? Date.now()),
          isPersisted: true
        })),
        nextCursor: serverData.next_cursor ?? null
      };
    },
    [aiHost, acceptThreadContext]
  );

  /** S32b: grant read access on one owned thread to a username. */
  const shareThread = useCallback(
    (threadId: string, username: string) =>
      postThreadShare(threadId, username, aiHost, 'share'),
    [aiHost]
  );

  /** S32b: revoke a previously granted read access. */
  const revokeThreadShare = useCallback(
    (threadId: string, username: string) =>
      postThreadShare(threadId, username, aiHost, 'revoke-share'),
    [aiHost]
  );

  /**
   * Save current messages to the active thread
   */
  const saveCurrentThread = useCallback(
    (currentMessages: ChatMessage[], title?: string, markPersisted = false) => {
      if (!sessionIsCurrent() || activeThreadIdRef.current !== activeThreadId)
        return;
      setStoredThreads((prev: StoredThread[]) => {
        const existingIndex = prev.findIndex(
          (t: StoredThread) => t.id === activeThreadId
        );
        const now = new Date().toISOString();

        // S46: toolActivity is a live-turn affordance — never persisted
        // (no schema-version burden, no stale spinners on reload).
        // S11: progressStage likewise (a transient buffered-execution label).
        const persistable = currentMessages.map(
          ({
            toolActivity: _toolActivity,
            diagnosticOpening: _diagnosticOpening,
            progressStage: _progressStage,
            ...rest
          }) => rest
        );
        const updatedThread: StoredThread = {
          id: activeThreadId,
          title:
            title ||
            prev[existingIndex]?.title ||
            (currentMessages[0]
              ? generateThreadTitle(currentMessages[0].content)
              : 'New Chat'),
          messages: persistable,
          createdAt: prev[existingIndex]?.createdAt || now,
          updatedAt: now,
          cachedAt: markPersisted ? Date.now() : prev[existingIndex]?.cachedAt,
          isPersisted:
            markPersisted || prev[existingIndex]?.isPersisted || false
        };

        let newThreads: StoredThread[];
        if (existingIndex >= 0) {
          // Update existing thread and move to top
          newThreads = [...prev];
          newThreads.splice(existingIndex, 1);
          newThreads = [updatedThread, ...newThreads];
        } else {
          // Add new thread at the top
          newThreads = [updatedThread, ...prev];
        }

        // Persist to localStorage
        saveStoredThreads(newThreads);
        storedThreadsRef.current = newThreads;
        return newThreads;
      });
    },
    [activeThreadId, saveStoredThreads, sessionIsCurrent]
  );

  /**
   * Switch to a different thread
   * Loads messages from server if not available locally
   */
  const switchThread = useCallback(
    async (threadId: string) => {
      // A running turn owns its stream callbacks until it settles. Detail
      // fetches may be superseded freely; their version guards discard replies.
      if (
        !sessionIsCurrent() ||
        abortControllerRef.current ||
        bulkDeletionControllerRef.current
      )
        return;
      if (messages.length > 0 && !activeThreadShared)
        saveCurrentThread(messages);
      const version = ++selectionVersionRef.current;
      earlierRequestRef.current += 1;
      patchThreadRuntime(activeThreadIdRef.current, {
        isLoading: false,
        loadingEarlier: false
      });
      useAIChatState.getState().clearHint();
      activeThreadIdRef.current = threadId;
      setActiveThreadId(threadId);
      setActiveThreadShared(
        Boolean(sharedThreads.find((thread) => thread.id === threadId))
      );
      applyScopeState(null);
      setPendingQuestion(null);
      setAnsweredQuestionIds(new Set());
      setScopeConflict(false);
      patchThreadRuntime(threadId, emptyChatThreadRuntime());
      lastTurnRef.current = null;
      const local = storedThreadsRef.current.find(
        (thread) => thread.id === threadId
      );
      if (local?.deletionPending) {
        patchThreadRuntime(threadId, {
          error:
            'Conversation deletion is awaiting cleanup. Retry deletion to finish.'
        });
        return;
      }
      if (local && !local.isPersisted) {
        patchThreadRuntime(threadId, { messages: local.messages });
        return;
      }
      // Every persisted selection is reauthorized, even when a previous visit
      // left messages in this tab's memory. Search results may be outside page 1.
      patchThreadRuntime(threadId, { isLoading: true });
      try {
        const serverMessages = await loadThreadFromServer(threadId);
        if (!sessionIsCurrent() || version !== selectionVersionRef.current)
          return;
        patchThreadRuntime(threadId, {
          messages: serverMessages ?? [],
          error: serverMessages
            ? null
            : 'Conversation is unavailable. Refresh and try again.'
        });
      } finally {
        if (version === selectionVersionRef.current)
          patchThreadRuntime(threadId, { isLoading: false });
      }
    },
    [
      messages,
      activeThreadShared,
      saveCurrentThread,
      sharedThreads,
      applyScopeState,
      loadThreadFromServer,
      patchThreadRuntime,
      sessionIsCurrent
    ]
  );

  /**
   * Create a new thread and switch to it
   */
  const createNewThread = useCallback(() => {
    if (abortControllerRef.current || bulkDeletionControllerRef.current)
      return activeThreadIdRef.current;
    // Save current thread before creating new one (never a shared view).
    if (messages.length > 0 && !activeThreadShared) {
      saveCurrentThread(messages);
    }

    const newId = generateThreadId();
    selectionVersionRef.current += 1;
    earlierRequestRef.current += 1;
    useAIChatState.getState().clearHint();
    patchThreadRuntime(activeThreadIdRef.current, {
      isLoading: false,
      loadingEarlier: false
    });
    setPendingQuestion(null);
    setAnsweredQuestionIds(new Set());
    setScopeConflict(false);
    activeThreadIdRef.current = newId;
    setActiveThreadId(newId);
    setActiveThreadShared(false);
    // S1: a new thread starts unconfirmed — no scope carries over.
    applyScopeState(null);
    patchThreadRuntime(newId, emptyChatThreadRuntime());
    lastTurnRef.current = null;
    return newId;
  }, [
    messages,
    activeThreadShared,
    saveCurrentThread,
    applyScopeState,
    patchThreadRuntime
  ]);

  const loadEarlierMessages = useCallback(async () => {
    const threadId = activeThreadId;
    const before = beforeSequence;
    if (
      !sessionIsCurrent() ||
      activeThreadIdRef.current !== threadId ||
      !before ||
      loadingEarlier ||
      bulkDeletionControllerRef.current ||
      abortControllerRef.current
    )
      return;
    const version = selectionVersionRef.current;
    const request = ++earlierRequestRef.current;
    setLoadingEarlier(true);
    try {
      const page = await fetchServerThread(threadId, aiHost, before);
      if (
        !sessionIsCurrent() ||
        version !== selectionVersionRef.current ||
        request !== earlierRequestRef.current
      )
        return;
      if (!page) {
        // Access may have been revoked since the preceding page. Do not keep
        // showing a cached transcript after the authorized read fails.
        clearThreadContent(threadId);
        setPendingQuestion(null);
        applyScopeState(null);
        setBeforeSequence(null);
        setError('Conversation could not be loaded. Refresh and try again.');
        return;
      }
      setMessages((prev) => {
        const ids = new Set(prev.map((message) => message.id));
        return [
          ...page.messages.filter((message) => !ids.has(message.id)),
          ...prev
        ];
      });
      setBeforeSequence(page.nextBeforeSequence);
    } finally {
      if (request === earlierRequestRef.current) setLoadingEarlier(false);
    }
  }, [
    beforeSequence,
    loadingEarlier,
    aiHost,
    applyScopeState,
    setMessages,
    setError,
    setBeforeSequence,
    setLoadingEarlier,
    activeThreadId,
    sessionIsCurrent,
    clearThreadContent
  ]);

  const loadMoreThreads = useCallback(async () => {
    if (
      !threadCursor ||
      bulkDeletionControllerRef.current ||
      moreThreadsRequestRef.current ||
      syncInProgressRef.current
    )
      return;
    moreThreadsRequestRef.current = true;
    setLoadingMoreThreads(true);
    const version = selectionVersionRef.current;
    const listVersion = threadListVersionRef.current;
    try {
      const page = await fetchServerThreads(aiHost, undefined, threadCursor);
      if (
        version !== selectionVersionRef.current ||
        listVersion !== threadListVersionRef.current
      )
        return;
      if (!page) {
        setError('More conversations could not be loaded. Please try again.');
        return;
      }
      if (!acceptThreadContext(page)) return;
      setStoredThreads((prev) => {
        const ids = new Set(prev.map((thread) => thread.id));
        const next = [
          ...prev,
          ...page.threads
            .filter((thread) => !ids.has(thread.thread_id))
            .map((thread) => ({
              id: thread.thread_id,
              title:
                thread.title || threadSummaryLabel(thread.summary) || 'Chat',
              messages: [],
              createdAt: thread.created_at || new Date().toISOString(),
              updatedAt: thread.last_activity || new Date().toISOString(),
              isPersisted: true,
              cachedAt: Date.now()
            }))
        ];
        storedThreadsRef.current = next;
        saveStoredThreads(next);
        return next;
      });
      setThreadCursor(page.next_cursor ?? null);
    } finally {
      moreThreadsRequestRef.current = false;
      setLoadingMoreThreads(false);
    }
  }, [aiHost, threadCursor, saveStoredThreads, setError, acceptThreadContext]);

  /** Retire content only while this identity/session still owns the response. */
  const applyThreadDeletion = useCallback(
    (
      threadId: string,
      result: 'deleted' | 'purge_incomplete',
      publish = true
    ) => {
      if (!sessionIsCurrent()) return;
      // C06: the deleted thread's private drafts and ready references die
      // with it (single, purge-incomplete and bulk uncertain receipts alike)
      // after the current-session guard — sibling drafts stay untouched.
      const draftUser = useUserState.getState();
      retireChatDrafts(
        {
          host: useLocalState.getState().getHost(),
          userId: draftUser.isLoggedIn() ? draftUser.userId() : undefined,
          sessionGeneration: useAIChatState.getState().sessionGeneration
        },
        threadId
      );
      // Publish after the metadata update so another tab reopens against the
      // deletion receipt, including the row needed for an incomplete-purge retry.
      const next =
        result === 'deleted'
          ? storedThreadsRef.current.filter((thread) => thread.id !== threadId)
          : storedThreadsRef.current.map((thread) =>
              thread.id === threadId
                ? {
                    ...thread,
                    messages: [],
                    deletionPending: true,
                    cachedAt: Date.now()
                  }
                : thread
            );
      storedThreadsRef.current = next;
      saveStoredThreads(next);
      setStoredThreads(next);
      retireThreadRuntime(threadId);
      queryClient.removeQueries({ queryKey: ['ai-evidence-set', threadId] });
      if (publish) publishChatInvalidation(cacheKey);
      if (threadId === activeThreadIdRef.current) {
        useAIChatState.getState().clearHint();
        selectionVersionRef.current += 1;
        earlierRequestRef.current += 1;
        const newId = generateThreadId();
        activeThreadIdRef.current = newId;
        setActiveThreadId(newId);
        setActiveThreadShared(false);
        applyScopeState(null);
        setPendingQuestion(null);
        setAnsweredQuestionIds(new Set());
        setScopeConflict(false);
        patchThreadRuntime(newId, emptyChatThreadRuntime());
        lastTurnRef.current = null;
      }
    },
    [
      applyScopeState,
      sessionIsCurrent,
      saveStoredThreads,
      retireThreadRuntime,
      patchThreadRuntime,
      cacheKey
    ]
  );

  const deleteThread = useCallback(
    async (
      threadId: string,
      forgetConfirmed = false
    ): Promise<ThreadDeleteResult> => {
      if (
        !sessionIsCurrent() ||
        abortControllerRef.current ||
        bulkDeletionControllerRef.current
      )
        return 'error';
      threadListVersionRef.current += 1;
      selectionVersionRef.current += 1;
      earlierRequestRef.current += 1;
      patchThreadRuntime(activeThreadIdRef.current, {
        isLoading: false,
        loadingEarlier: false
      });
      const durable = storedThreadsRef.current.find(
        (thread) => thread.id === threadId
      )?.isPersisted;
      const result = durable
        ? await deleteServerThread(threadId, aiHost, forgetConfirmed)
        : 'deleted';
      if (!sessionIsCurrent()) return 'error';
      if (result !== 'error') applyThreadDeletion(threadId, result);
      return result;
    },
    [sessionIsCurrent, aiHost, applyThreadDeletion, patchThreadRuntime]
  );

  const exportTranscripts = useCallback(
    async (signal: AbortSignal): Promise<TranscriptExportCounts> => {
      if (
        !sessionIsCurrent() ||
        exportInProgressRef.current ||
        bulkDeletionControllerRef.current
      )
        throw new Error('Transcript export unavailable');
      exportInProgressRef.current = true;
      const context = cacheContextRef.current;
      const listVersion = threadListVersionRef.current;
      try {
        const artifact = await fetchTranscriptExport(
          aiHost,
          String(useUserState.getState().userId()),
          csrfHeaders(),
          signal
        );
        signal.throwIfAborted();
        if (
          !sessionIsCurrent() ||
          context !== cacheContextRef.current ||
          listVersion !== threadListVersionRef.current
        )
          throw new Error('Chat context changed during export');
        // No async gap between the final identity/cancel check and file handoff.
        saveTranscriptDownload(artifact.blob);
        return { threads: artifact.threads, messages: artifact.messages };
      } finally {
        exportInProgressRef.current = false;
      }
    },
    [sessionIsCurrent, aiHost]
  );

  const prepareThreadDeletion =
    useCallback(async (): Promise<OwnedDeletionPlan> => {
      if (
        !sessionIsCurrent() ||
        abortControllerRef.current ||
        bulkDeletionControllerRef.current ||
        useVoiceSessionState.getState().session !== null ||
        useVoiceSessionState.getState().transport !== 'off'
      )
        throw new Error('Conversation deletion unavailable');
      const controller = new AbortController();
      bulkDeletionControllerRef.current = controller;
      const timeout = window.setTimeout(() => controller.abort(), 30_000);
      try {
        const plan = await prepareOwnedDeletion(
          aiHost,
          csrfHeaders(),
          controller.signal
        );
        if (!sessionIsCurrent()) throw new Error('Chat session changed');
        return plan;
      } finally {
        window.clearTimeout(timeout);
        bulkDeletionControllerRef.current = null;
      }
    }, [sessionIsCurrent, aiHost]);

  const deleteThreadPage = useCallback(
    async (
      plan: OwnedDeletionPlan,
      cursor: string | null
    ): Promise<OwnedDeletionPage> => {
      if (
        !sessionIsCurrent() ||
        abortControllerRef.current ||
        bulkDeletionControllerRef.current ||
        useVoiceSessionState.getState().session !== null ||
        useVoiceSessionState.getState().transport !== 'off'
      )
        throw new Error('Conversation deletion unavailable');
      const controller = new AbortController();
      bulkDeletionControllerRef.current = controller;
      const timeout = window.setTimeout(() => controller.abort(), 30_000);
      threadListVersionRef.current += 1;
      selectionVersionRef.current += 1;
      earlierRequestRef.current += 1;
      patchThreadRuntime(activeThreadIdRef.current, {
        isLoading: false,
        loadingEarlier: false
      });
      try {
        const page = await deleteOwnedPage(
          aiHost,
          plan,
          cursor,
          csrfHeaders(),
          controller.signal
        );
        if (!sessionIsCurrent()) throw new Error('Chat session changed');
        for (const result of page.results)
          applyThreadDeletion(result.thread_id, result.status, false);
        publishChatInvalidation(cacheKey);
        return page;
      } catch (error) {
        // A lost receipt may follow committed deletion. Hide affected cached
        // content and preserve retry rows; never infer completion from HTTP alone.
        if (sessionIsCurrent()) {
          const affected = storedThreadsRef.current.filter(
            (thread) =>
              thread.isPersisted &&
              Date.parse(thread.createdAt) <= Date.parse(plan.cutoff)
          );
          for (const thread of affected)
            applyThreadDeletion(thread.id, 'purge_incomplete', false);
          publishChatInvalidation(cacheKey);
        }
        throw error;
      } finally {
        window.clearTimeout(timeout);
        bulkDeletionControllerRef.current = null;
      }
    },
    [
      sessionIsCurrent,
      aiHost,
      applyThreadDeletion,
      cacheKey,
      patchThreadRuntime
    ]
  );

  /**
   * Rename a thread (both locally and on server)
   */
  const renameThread = useCallback(
    async (threadId: string, newTitle: string): Promise<boolean> => {
      if (!sessionIsCurrent() || !newTitle.trim() || newTitle.length > 255)
        return false;
      const durable = storedThreadsRef.current.find(
        (thread) => thread.id === threadId
      )?.isPersisted;
      if (
        durable &&
        !(await updateServerThreadTitle(threadId, newTitle, aiHost))
      ) {
        return false;
      }

      if (!sessionIsCurrent()) return false;
      setStoredThreads((prev: StoredThread[]) => {
        const newThreads = prev.map((t: StoredThread) =>
          t.id === threadId
            ? {
                ...t,
                title: newTitle,
                updatedAt: new Date().toISOString(),
                cachedAt: Date.now()
              }
            : t
        );
        saveStoredThreads(newThreads);
        storedThreadsRef.current = newThreads;
        return newThreads;
      });
      return true;
    },
    [aiHost, sessionIsCurrent, saveStoredThreads]
  );

  /**
   * Add a message to the chat
   */
  const addMessage = useCallback(
    (
      role: ChatMessage['role'],
      content: string,
      extra?: Pick<ChatMessage, 'workFocus'>
    ): ChatMessage => {
      const message: ChatMessage = {
        id: generateMessageId(),
        role,
        content,
        timestamp: new Date(),
        ...extra
      };
      setMessages((prev) => [...prev, message]);
      return message;
    },
    [setMessages]
  );

  /**
   * Update a message's content (used for streaming)
   */
  const updateMessage = useCallback(
    (messageId: string, content: string) => {
      setMessages((prev) => {
        const updated = prev.map((msg) =>
          msg.id === messageId ? { ...msg, content, isStreaming: false } : msg
        );
        // Cancellation and terminal errors are part of the visible history and
        // remain visible in this session without writing bodies to browser storage.
        saveCurrentThread(updated);
        return updated;
      });
    },
    [saveCurrentThread, setMessages]
  );

  /** Drop partial output before replaying the same turn after a failure. */
  const resetStreamingMessage = useCallback(
    (messageId: string) => {
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId
            ? {
                ...msg,
                content: '',
                isStreaming: true,
                diagnosticOpening: undefined,
                presentation: undefined,
                presentationData: undefined
              }
            : msg
        )
      );
    },
    [setMessages]
  );

  /**
   * Append content to a streaming message
   */
  const appendToMessage = useCallback(
    (messageId: string, chunk: string, wireId?: string) => {
      const thread = activeThreadIdRef.current;
      const reference = freshDiagnosticDelta(chunk, wireId, thread);
      const version = selectionVersionRef.current;
      const scopeVersion = activeScopeVersionRef.current;
      const focusVersion = useThreadFocusState.getState().version;
      let available = true;
      const opening = reference
        ? {
            take: () => {
              if (!available) return false;
              available = false;
              return (
                sessionIsCurrent() &&
                activeThreadIdRef.current === thread &&
                selectionVersionRef.current === version &&
                activeScopeVersionRef.current === scopeVersion &&
                useThreadFocusState.getState().version === focusVersion
              );
            }
          }
        : undefined;
      setMessages((prev) =>
        prev.map((msg: ChatMessage) =>
          msg.id !== messageId
            ? msg
            : reference && !msg.content
              ? { ...msg, content: reference, diagnosticOpening: opening }
              : { ...msg, content: msg.content + chunk }
        )
      );
    },
    [sessionIsCurrent, setMessages]
  );

  /** Attach diagnosis-rail provenance (citations + declared confidence). */
  const attachProvenance = useCallback(
    (messageId: string, evidence: DiagnosisEvidence[], confidence: string) => {
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId ? { ...msg, evidence, confidence } : msg
        )
      );
    },
    [setMessages]
  );

  /** S28: attach server-observed entity chips to their message. */
  const attachEntities = useCallback(
    (messageId: string, entities: EntityChip[]) => {
      setMessages((prev) =>
        prev.map((msg) => (msg.id === messageId ? { ...msg, entities } : msg))
      );
    },
    [setMessages]
  );

  /** R4: attach server-verified media evidence to its message. */
  const attachMediaEvidence = useCallback(
    (messageId: string, mediaEvidence: MediaEvidenceItem[]) => {
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId ? { ...msg, mediaEvidence } : msg
        )
      );
    },
    [setMessages]
  );

  /** S11: attach the consolidated v2 evidence attachment; clears progress. */
  const attachEvidenceAnalysis = useCallback(
    (messageId: string, attachment: EvidenceAnalysisAttachment) => {
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId
            ? { ...msg, evidenceAnalysis: attachment, progressStage: undefined }
            : msg
        )
      );
    },
    [setMessages]
  );

  /** S11: show one content-free buffered-execution stage (closed enum). */
  const attachSourceObservation = useCallback(
    (messageId: string, value: unknown) => {
      const observation = normalizeSourceObservation(value);
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId
            ? {
                ...msg,
                sourceObservation: observation ?? undefined,
                evidenceAnalysis: undefined,
                progressStage: undefined
              }
            : msg
        )
      );
    },
    [setMessages]
  );

  const attachProgressStage = useCallback(
    (messageId: string, stage: AnalysisProgressStage) => {
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId ? { ...msg, progressStage: stage } : msg
        )
      );
    },
    [setMessages]
  );

  /** M2 PR 9: attach the normalized Context used record to its message. */
  const attachContextUsed = useCallback(
    (messageId: string, record: ContextUsedRecord) => {
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId ? { ...msg, contextUsed: record } : msg
        )
      );
    },
    [setMessages]
  );

  /** S46: upsert one tool call's lifecycle entry, keyed by toolCallId. */
  const upsertToolActivity = useCallback(
    (messageId: string, entry: ToolActivityEntry) => {
      setMessages((prev) =>
        prev.map((msg) => {
          if (msg.id !== messageId) return msg;
          const activity = [...(msg.toolActivity ?? [])];
          const index = activity.findIndex((item) => item.id === entry.id);
          if (index >= 0) {
            activity[index] = { ...activity[index], ...entry };
          } else {
            activity.push(entry);
          }
          return { ...msg, toolActivity: activity };
        })
      );
    },
    [setMessages]
  );

  /** S22: attach the question payload to its message and arm the singleton. */
  const attachQuestion = useCallback(
    (messageId: string, payload: QuestionPayload) => {
      setMessages((prev) =>
        prev.map((msg) =>
          msg.id === messageId ? { ...msg, question: payload } : msg
        )
      );
      setPendingQuestion(payload);
    },
    [setMessages]
  );

  /** S22: freeze the armed question (answered, superseded, or expired). */
  const clearPendingQuestion = useCallback(() => {
    setPendingQuestion(null);
  }, []);

  /** S23: arm (or disarm) the question singleton from a non-SSE surface.
   * Voice turns return `pending_question` on the REST response instead of a
   * QUESTION stream event; without this the drawer rendered voice cards
   * permanently frozen ("No longer active") the moment they appeared. */
  const armQuestion = useCallback((payload: QuestionPayload | null) => {
    if (
      payload &&
      payload.kind === 'clarification_question' &&
      payload.interrupt_id &&
      Array.isArray(payload.options)
    ) {
      setPendingQuestion(payload);
    } else {
      setPendingQuestion(null);
    }
  }, []);

  /** S1: re-fetch the active thread's full scope (null → unconfirmed). */
  const refreshThreadScope =
    useCallback(async (): Promise<ActiveThreadScope | null> => {
      const threadId = activeThreadIdRef.current;
      const version = selectionVersionRef.current;
      const scopeVersion = activeScopeVersionRef.current;
      if (!threadId || !sessionIsCurrent()) return null;
      const payload = await fetchThreadScope(threadId, aiHost);
      const current =
        sessionIsCurrent() &&
        version === selectionVersionRef.current &&
        scopeVersion === activeScopeVersionRef.current &&
        activeThreadIdRef.current === threadId;
      if (!current) return null;
      applyScopePayload(payload);
      // Plan C: the fetched payload (canonical machine ids included) is also
      // the shared preflight's "fetch the full scope" decision input.
      return payload ? activeScopeFromPayload(payload) : null;
    }, [aiHost, applyScopePayload, sessionIsCurrent]);

  /**
   * S1: replace the active thread's analysis scope. On a version conflict
   * the update refreshes once and retries once; the caller sees only the
   * final outcome. Success applies the canonical server payload, so the
   * very next send carries the fresh `expected_scope_version`.
   */
  const setThreadScope = useCallback(
    async (
      scope: AnalysisScopeUpdate
    ): Promise<{ ok: boolean; code?: string }> => {
      const threadId = activeThreadIdRef.current;
      const version = selectionVersionRef.current;
      const currentSelection = () =>
        sessionIsCurrent() &&
        version === selectionVersionRef.current &&
        activeThreadIdRef.current === threadId;
      if (!threadId || !currentSelection()) return { ok: false, code: 'error' };
      // A newer scope write is a newer request: it fences any summary-scope
      // hydration read issued before it (R05 ordering, scope side).
      scopeHydrationRef.current.fence();
      let result = await updateThreadScope(
        threadId,
        aiHost,
        activeScopeVersionRef.current ?? 0,
        scope
      );
      if (!currentSelection()) return { ok: false, code: 'error' };
      if (!result.ok && result.code === 'scope_version_conflict') {
        const current = await fetchThreadScope(threadId, aiHost);
        if (!currentSelection()) {
          return { ok: false, code: 'error' };
        }
        if (!current) return { ok: false, code: 'error' };
        applyScopePayload(current);
        result = await updateThreadScope(
          threadId,
          aiHost,
          current.version,
          scope
        );
      }
      if (!currentSelection()) return { ok: false, code: 'error' };
      if (result.ok) {
        applyScopePayload(result.payload);
        return { ok: true };
      }
      return { ok: false, code: result.code };
    },
    [aiHost, applyScopePayload, sessionIsCurrent]
  );

  /**
   * P02/P33: acknowledge one Work for the active thread before a focused
   * send. A thread or session switch while the request is in flight voids
   * the result, so a receipt can never be spent on a different selection.
   */
  const acknowledgeWorkFocus = useCallback(
    async (
      workOrderId: number | null,
      expectedVersion: number | null,
      requestId?: number,
      requestVersion?: number,
      component?: ComponentFocusReference,
      evidence?: EvidenceFocusReference
    ): Promise<WorkFocusResult> => {
      const threadId = activeThreadIdRef.current;
      const version = selectionVersionRef.current;
      const currentSelection = () =>
        sessionIsCurrent() &&
        version === selectionVersionRef.current &&
        activeThreadIdRef.current === threadId;
      if (!threadId || !currentSelection()) return { ok: false, code: 'error' };
      const result = await requestWorkFocus(
        threadId,
        aiHost,
        workOrderId,
        expectedVersion,
        requestId,
        requestVersion,
        component,
        evidence
      );
      if (!currentSelection()) return { ok: false, code: 'error' };
      return result;
    },
    [aiHost, sessionIsCurrent]
  );

  /**
   * Send a message and get AI response
   * Handles AG-UI protocol events from Microsoft Agent Framework
   */
  const sendMessage = useCallback(
    async (
      userContent: string,
      fileIds?: string[],
      // Both focus contracts travel on the same logical turn. Numeric
      // callers retain the conversation focus capture-time stamp.
      focusVersionOrWork?:
        | number
        | null
        | {
            receipt: string;
            workFocus: ChatWorkFocus;
            focusVersion?: number | null;
          },
      onAdmitted?: () => void
    ) => {
      if (
        !sessionIsCurrent() ||
        !userContent.trim() ||
        isLoading ||
        bulkDeletionControllerRef.current ||
        abortControllerRef.current ||
        activeThreadIdRef.current !== activeThreadId ||
        activeThreadShared ||
        storedThreadsRef.current.find((thread) => thread.id === activeThreadId)
          ?.deletionPending
      )
        return;

      setError(null);
      // Plan C: the focus stamp is captured HERE with the utterance (before
      // any await) and kept for every transport retry of this logical turn —
      // never re-read at submission time.
      const focus =
        typeof focusVersionOrWork === 'object' && focusVersionOrWork !== null
          ? focusVersionOrWork
          : undefined;
      const focusVersion =
        typeof focusVersionOrWork === 'number'
          ? focusVersionOrWork
          : focus?.focusVersion;
      const expectedFocusVersion =
        focusVersion ?? useThreadFocusState.getState().version ?? undefined;
      // Client integration: a turn's focus echo is the ONLY thing allowed to
      // request a chip refresh. Capture the turn's thread + selection
      // generation up front so late, aborted and cross-thread events are
      // ignored; at most ONE authoritative `GET /threads/{id}/focus` refresh
      // runs per turn and only for a normalized valid
      // `focus_refresh_required === true` signal. The echo's recorded
      // snapshot is never applied to the server-confirmed chip.
      const turnThreadId = activeThreadId;
      const turnSelectionVersion = selectionVersionRef.current;
      let turnAborted = false;
      let turnDone = false;
      const attachTurnPresentation = (raw: unknown) => {
        if (
          turnDone ||
          turnAborted ||
          !sessionIsCurrent() ||
          turnSelectionVersion !== selectionVersionRef.current ||
          activeThreadIdRef.current !== turnThreadId
        )
          return;
        if (!raw || typeof raw !== 'object') return;
        const attachment = raw as {
          presentation?: unknown;
          presentation_data?: unknown;
        };
        const presentation = normalizePresentation(attachment.presentation);
        const presentationData = normalizePresentationData(
          attachment.presentation_data
        );
        if (presentation)
          setMessages((previous) =>
            previous.map((message) =>
              message.id === assistantMessage.id
                ? { ...message, presentation, presentationData }
                : message
            )
          );
      };
      const focusRefresh = createFocusRefreshGate(
        () =>
          !turnDone &&
          !turnAborted &&
          sessionIsCurrent() &&
          turnSelectionVersion === selectionVersionRef.current &&
          activeThreadIdRef.current === turnThreadId
      );
      // S1: every send clears a standing conflict and becomes the turn a
      // later conflict would offer to resend.
      setScopeConflict(false);
      lastTurnRef.current = {
        content: userContent,
        fileIds,
        workFocus: focus?.workFocus
      };
      // S22: any send disarms the card — the server slot is consume-on-read,
      // so whatever this message is, the question cannot be answered later.
      // Remember which card this send answered so its frozen state reads
      // "Answered in chat" (typed answers previously fell back to the stale
      // "No longer active" hint — battery finding 2026-08-10).
      setPendingQuestion((current) => {
        if (current) {
          setAnsweredQuestionIds((prev) =>
            new Set(prev).add(current.interrupt_id)
          );
        }
        return null;
      });

      // Add user message
      addMessage(
        'user',
        userContent.trim(),
        focus ? { workFocus: focus.workFocus } : undefined
      );

      // Create placeholder for assistant response
      const assistantMessage: ChatMessage = {
        id: generateMessageId(),
        role: 'assistant',
        content: '',
        timestamp: new Date(),
        isStreaming: true,
        ...(focus ? { workFocus: focus.workFocus } : {})
      };
      setMessages((prev) => {
        const updated = [...prev, assistantMessage];
        // Save thread with new messages (auto-generates title from first message)
        saveCurrentThread(
          updated,
          messages.length === 0 ? generateThreadTitle(userContent) : undefined
        );
        return updated;
      });

      setIsLoading(true);
      abortControllerRef.current = new AbortController();

      // Track message IDs from AG-UI events
      const messageIdMap = new Map<string, string>();
      // This key identifies the logical turn, not an individual fetch. It is
      // deliberately created outside the retry loop.
      const idempotencyKey = generateIdempotencyKey();

      try {
        // Browser-supplied identity, authentication state, prompt policy, and
        // workflow hints are not authority. The mounted Django boundary
        // derives all trusted turn context from the authenticated session.
        const payload = {
          message: userContent,
          thread_id: activeThreadId,
          file_ids: fileIds && fileIds.length > 0 ? fileIds : undefined,
          idempotency_key: idempotencyKey,
          // S1: staleness detector — attached only once a server version has
          // been observed, so brand-new client-minted threads send nothing.
          expected_scope_version: activeScopeVersionRef.current ?? undefined,
          // Plan C: the capture-time focus stamp (omitted when never
          // observed; the backend mirrors it into the turn's recorded
          // binding and refuses stale stamps).
          expected_focus_version: expectedFocusVersion,
          // P02/P33: the signed acknowledgement, verified again server-side.
          work_focus_receipt: focus?.receipt
        };

        // Use streaming endpoint for real-time AG-UI events
        const streamingEndpoint = mergedConfig.streaming
          ? `${chatEndpoint.replace(/\/$/, '')}/stream`
          : chatEndpoint;

        onAdmitted?.();

        if (mergedConfig.streaming) {
          // Streaming response handling with AG-UI protocol
          // Includes retry logic for transient failures
          let retryAttempt = 0;
          const retryConfig = DEFAULT_RETRY_CONFIG;
          // S50: wire selection — official client against /agui, or the
          // legacy hand-rolled SSE path (kept byte-for-byte as the escape
          // hatch and for servers that have not enabled the adapter).
          let wire = wirePreference(
            aguiDisabledRef.current,
            capabilitiesRef.current
          );

          while (retryAttempt < retryConfig.maxAttempts) {
            try {
              if (retryAttempt > 0) {
                // A replay can return the complete durable result. Remove any
                // partial output from the failed connection before replaying
                // so content is never duplicated.
                resetStreamingMessage(assistantMessage.id);
              }
              messageIdMap.clear();

              if (wire === 'agui') {
                try {
                  await runAguiTurn({
                    url: `${aiHost}/agui`,
                    threadId: activeThreadId ?? undefined,
                    message: userContent,
                    fileIds:
                      fileIds && fileIds.length > 0 ? fileIds : undefined,
                    idempotencyKey,
                    expectedScopeVersion: payload.expected_scope_version,
                    expectedFocusVersion,
                    workFocusReceipt: payload.work_focus_receipt,
                    signal: abortControllerRef.current!.signal,
                    csrfToken: getCsrfCookie() || undefined,
                    callbacks: {
                      onTextStart: (messageId) => {
                        messageIdMap.set(messageId, assistantMessage.id);
                      },
                      onTextDelta: (wireId: string, delta: string) => {
                        appendToMessage(assistantMessage.id, delta, wireId);
                      },
                      onMessagesSnapshot: (content) => {
                        updateMessage(assistantMessage.id, content);
                      },
                      onToolStart: (entry) => {
                        upsertToolActivity(assistantMessage.id, {
                          id: entry.id,
                          name: entry.name,
                          status: 'running'
                        });
                      },
                      onToolEnd: () => {
                        // Provisional no-op: the real status/duration ride
                        // the aimms.toolStatus CUSTOM that follows.
                      },
                      onToolStatus: (value) => {
                        if (value.toolCallId) {
                          upsertToolActivity(assistantMessage.id, {
                            id: value.toolCallId,
                            name: value.toolCallName ?? '',
                            status:
                              value.status === 'denied' ||
                              value.status === 'error'
                                ? value.status
                                : 'ok',
                            durationMs: value.durationMs
                          });
                        }
                      },
                      onQuestion: (value) => {
                        const questionEvent = value as {
                          kind?: string;
                          interrupt_id?: string;
                          question_text?: string;
                          options?: QuestionOption[];
                          expires_at?: string;
                          source?: string;
                        };
                        if (
                          questionEvent.kind === 'clarification_question' &&
                          questionEvent.interrupt_id &&
                          Array.isArray(questionEvent.options)
                        ) {
                          attachQuestion(assistantMessage.id, {
                            kind: 'clarification_question',
                            interrupt_id: questionEvent.interrupt_id,
                            question_text: String(
                              questionEvent.question_text ?? ''
                            ),
                            options: questionEvent.options,
                            expires_at: questionEvent.expires_at,
                            source: questionEvent.source
                          });
                        }
                      },
                      onEntities: (entities) => {
                        attachEntities(
                          assistantMessage.id,
                          (entities as EntityChip[]).filter(
                            (e) =>
                              e &&
                              typeof e.model === 'string' &&
                              Number.isInteger(e.pk)
                          )
                        );
                      },
                      onMediaEvidence: (entries) => {
                        attachMediaEvidence(
                          assistantMessage.id,
                          (entries as MediaEvidenceItem[]).filter(
                            (e) =>
                              e &&
                              Number.isInteger(e.attachment_id) &&
                              e.attachment_id > 0
                          )
                        );
                      },
                      onProvenance: (evidence, confidence) => {
                        attachProvenance(
                          assistantMessage.id,
                          evidence as DiagnosisEvidence[],
                          confidence
                        );
                      },
                      // S11: the same normalizer as the legacy wire and the
                      // reload projection — one payload, three envelopes.
                      onEvidenceAnalysis: (value) => {
                        const attachment = normalizeEvidenceAnalysis(value);
                        if (attachment) {
                          attachEvidenceAnalysis(
                            assistantMessage.id,
                            attachment
                          );
                        }
                      },
                      onSourceObservation: (value) => {
                        attachSourceObservation(assistantMessage.id, value);
                      },
                      onAnalysisProgress: (stage) => {
                        const normalized = normalizeProgressStage(stage);
                        if (normalized) {
                          attachProgressStage(assistantMessage.id, normalized);
                        }
                      },
                      // M2 PR 9: the content-free Context used record.
                      onContextUsed: (value) => {
                        const record = normalizeContextUsed(value);
                        if (record) {
                          attachContextUsed(assistantMessage.id, record);
                        }
                      },
                      onPresentation: attachTurnPresentation,
                      onThreadFocus: (value) => {
                        // aimms.threadFocus: consume only the refresh
                        // signal; the recorded snapshot never rebinds.
                        focusRefresh.consume(value);
                      },
                      onProposalsRefresh: () => {
                        window.dispatchEvent(
                          new CustomEvent('aimms:proposals-refresh')
                        );
                      }
                    }
                  });

                  // Mark streaming as complete and save (same finalize as
                  // the legacy success tail).
                  setMessages((prev) => {
                    const updated = prev.map((msg) =>
                      msg.id === assistantMessage.id
                        ? { ...msg, isStreaming: false }
                        : msg
                    );
                    saveCurrentThread(updated, undefined, true);
                    return updated;
                  });
                  break;
                } catch (aguiError: unknown) {
                  if (aguiError instanceof AguiUnavailableError) {
                    // Flag off / older backend: latch this session onto the
                    // legacy wire and resend the SAME logical turn (the
                    // idempotency key is unchanged).
                    aguiDisabledRef.current = true;
                    wire = 'legacy';
                    continue;
                  }
                  if (aguiError instanceof AguiRunError) {
                    throw new AIRunError(
                      aguiError.message,
                      aguiError.failureClass,
                      aguiError.localizedMessage,
                      aguiError.retryAfter
                    );
                  }
                  throw aguiError;
                }
              }

              const response = await fetch(streamingEndpoint!, {
                method: 'POST',
                headers: {
                  'Content-Type': 'application/json',
                  Accept: 'text/event-stream',
                  'Idempotency-Key': idempotencyKey,
                  ...csrfHeaders()
                },
                body: JSON.stringify(payload),
                signal: abortControllerRef.current.signal,
                credentials: 'include'
              });

              // Check for rate limiting. S12: parse the typed body FIRST —
              // a spent daily budget (`token_budget_exhausted`) resets at
              // UTC midnight and must never be auto-retried, while a
              // rate-window 429 (`rate_limited`) retries bounded.
              if (response.status === 429) {
                const limiter = await parseLimiterBody(response);
                if (limiter.code === 'token_budget_exhausted') {
                  throw new AIRunError(
                    'Daily AI usage limit reached.',
                    'token_budget_exhausted',
                    undefined,
                    limiter.retryAfter
                  );
                }
                if (
                  retryAttempt >= retryConfig.maxAttempts - 1 ||
                  (limiter.retryAfter ?? 0) > 60
                ) {
                  throw new AIRunError(
                    'HTTP error! status: 429',
                    'rate_limited',
                    undefined,
                    limiter.retryAfter
                  );
                }
                const delay = calculateRetryDelay(
                  retryAttempt,
                  retryConfig,
                  limiter.retryAfter
                );
                console.warn(
                  `[AI Chat] Rate limited. Retrying in ${delay}ms (attempt ${retryAttempt + 1}/${retryConfig.maxAttempts})`
                );
                await sleep(delay, abortControllerRef.current.signal);
                retryAttempt++;
                continue;
              }

              // S13: typed 503s. Capacity saturation retries after the
              // server's short jittered Retry-After; an enforce-mode quota
              // store outage is terminal (never auto-retried).
              if (response.status === 503) {
                const limiter = await parseLimiterBody(response);
                if (limiter.code === 'quota_store_unavailable') {
                  throw new AIRunError(
                    'AI usage controls are unavailable.',
                    'quota_store_unavailable',
                    undefined,
                    limiter.retryAfter
                  );
                }
                if (
                  limiter.code === 'ai_capacity_busy' &&
                  retryAttempt < retryConfig.maxAttempts - 1
                ) {
                  const delay = calculateRetryDelay(
                    retryAttempt,
                    retryConfig,
                    limiter.retryAfter
                  );
                  console.warn(
                    `[AI Chat] Capacity busy. Retrying in ${delay}ms (attempt ${retryAttempt + 1}/${retryConfig.maxAttempts})`
                  );
                  await sleep(delay, abortControllerRef.current.signal);
                  retryAttempt++;
                  continue;
                }
                if (limiter.code === 'ai_capacity_busy') {
                  throw new AIRunError(
                    'The AI service is at capacity.',
                    'ai_capacity_busy',
                    undefined,
                    limiter.retryAfter
                  );
                }
                // Untyped 503: the generic retry path below handles it.
              }

              // S1: a scope-version conflict is terminal for this attempt
              // and must surface distinctly — the generic throw below
              // discards the body, which carries exactly the code we need.
              // Any other 409 (idempotency conflict) keeps the old path.
              // P02/P33: a refused Work-focus receipt is typed and final;
              // the generic path below would discard the code.
              if (response.status === 400) {
                const body = await response.json().catch(() => ({}));
                if (body?.detail === 'work_focus_rejected') {
                  throw new AIRunError(
                    'The work order could not be confirmed.',
                    'work_focus_rejected'
                  );
                }
                throw new Error('HTTP error! status: 400');
              }

              if (response.status === 409) {
                const body = await response.json().catch(() => ({}));
                if (body?.detail === 'scope_version_conflict') {
                  throw new AIRunError(
                    'The conversation scope changed.',
                    'scope_version_conflict'
                  );
                }
                if (body?.detail === 'focus_version_conflict') {
                  // Typed focus-stamp conflict: terminal for this attempt —
                  // surfaced as its own class, never auto-retried and never
                  // replayed under the same key with a new stamp.
                  throw new AIRunError(
                    'The conversation focus changed before your message was processed.',
                    'focus_version_conflict'
                  );
                }
                throw new Error('HTTP error! status: 409');
              }

              if (!response.ok) {
                const error = new Error(
                  `HTTP error! status: ${response.status}`
                );
                if (
                  isRetryableError(response) &&
                  retryAttempt < retryConfig.maxAttempts - 1
                ) {
                  const delay = calculateRetryDelay(retryAttempt, retryConfig);
                  console.warn(
                    `[AI Chat] Retryable error ${response.status}. Retrying in ${delay}ms (attempt ${retryAttempt + 1}/${retryConfig.maxAttempts})`
                  );
                  await sleep(delay, abortControllerRef.current.signal);
                  retryAttempt++;
                  continue;
                }
                throw error;
              }

              // Success - process the stream
              const reader = response.body?.getReader();
              const decoder = new TextDecoder();

              if (reader) {
                let buffer = '';
                // S46: only a run that actually carried tool/step events
                // may nudge the proposals panel — with FEATURE_TOOL_EVENTS
                // off none arrive, so the pre-slice 30s poll cadence is
                // preserved exactly (ships-dark).
                let sawToolEvents = false;

                while (true) {
                  const { done, value } = await reader.read();
                  if (done) break;

                  const chunk = decoder.decode(value, { stream: true });
                  buffer += chunk;

                  // Parse SSE events (AG-UI uses Server-Sent Events)
                  const lines = buffer.split('\n');
                  buffer = lines.pop() || '';

                  for (const line of lines) {
                    if (!line.trim() || line.startsWith(':')) continue;

                    if (line.startsWith('data: ')) {
                      const data = line.slice(6).trim();
                      if (data === '[DONE]') continue;

                      try {
                        const event = JSON.parse(data) as AGUIEvent;

                        // Handle AG-UI protocol events
                        switch (event.type) {
                          case AGUIEventType.RUN_STARTED: {
                            const runEvent = event as AGUIRunStartedEvent;
                            console.debug(
                              '[AG-UI] Run started:',
                              runEvent.runId,
                              'Thread:',
                              runEvent.threadId
                            );
                            break;
                          }

                          case AGUIEventType.TEXT_MESSAGE_START: {
                            const msgStartEvent =
                              event as AGUITextMessageStartEvent;
                            if (msgStartEvent.role === 'assistant') {
                              messageIdMap.set(
                                msgStartEvent.messageId,
                                assistantMessage.id
                              );
                            }
                            break;
                          }

                          case AGUIEventType.TEXT_MESSAGE_CONTENT: {
                            const contentEvent =
                              event as AGUITextMessageContentEvent;
                            const localMsgId =
                              messageIdMap.get(contentEvent.messageId) ||
                              assistantMessage.id;
                            if (contentEvent.delta) {
                              appendToMessage(
                                localMsgId,
                                contentEvent.delta,
                                contentEvent.messageId
                              );
                            }
                            break;
                          }

                          case AGUIEventType.TEXT_MESSAGE_END: {
                            // Message complete, will be finalized on RUN_FINISHED
                            break;
                          }

                          case AGUIEventType.TEXT_MESSAGE_CHUNK: {
                            // Convenience event - auto-expands to Start → Content → End
                            const chunkEvent = event as unknown as {
                              messageId?: string;
                              role?: string;
                              delta?: string;
                            };
                            if (
                              chunkEvent.messageId &&
                              !messageIdMap.has(chunkEvent.messageId)
                            ) {
                              messageIdMap.set(
                                chunkEvent.messageId,
                                assistantMessage.id
                              );
                            }
                            if (chunkEvent.delta) {
                              appendToMessage(
                                assistantMessage.id,
                                chunkEvent.delta
                              );
                            }
                            break;
                          }

                          case AGUIEventType.TOOL_CALL_START: {
                            // S46: structured side-channel, never message
                            // content — the old 🔧 string injection baked
                            // tool noise into persisted threads and the
                            // copy payload.
                            sawToolEvents = true;
                            const toolEvent = event as AGUIToolCallStartEvent;
                            upsertToolActivity(assistantMessage.id, {
                              id: toolEvent.toolCallId,
                              name: toolEvent.toolCallName,
                              status: 'running'
                            });
                            break;
                          }

                          case AGUIEventType.TOOL_CALL_END: {
                            sawToolEvents = true;
                            const endEvent = event as unknown as {
                              toolCallId?: string;
                              toolCallName?: string;
                              status?: string;
                              durationMs?: number;
                            };
                            if (endEvent.toolCallId) {
                              upsertToolActivity(assistantMessage.id, {
                                id: endEvent.toolCallId,
                                name: endEvent.toolCallName ?? '',
                                status:
                                  endEvent.status === 'denied' ||
                                  endEvent.status === 'error'
                                    ? endEvent.status
                                    : 'ok',
                                durationMs: endEvent.durationMs
                              });
                            }
                            break;
                          }

                          case AGUIEventType.TOOL_CALL_RESULT: {
                            const resultEvent =
                              event as AGUIToolCallResultEvent;
                            console.debug(
                              '[AG-UI] Tool call result:',
                              resultEvent.toolCallId
                            );
                            break;
                          }

                          case AGUIEventType.RUN_FINISHED: {
                            const finishEvent = event as AGUIRunFinishedEvent;
                            console.debug(
                              '[AG-UI] Run finished:',
                              finishEvent.runId
                            );
                            // S46: nudge the proposals panel — a proposal
                            // minted by THIS turn should appear now, not on
                            // the next 30s poll tick. Gated on tool/step
                            // events so the flag-off wire stays inert.
                            if (sawToolEvents) {
                              window.dispatchEvent(
                                new CustomEvent('aimms:proposals-refresh')
                              );
                            }
                            break;
                          }

                          case AGUIEventType.QUESTION: {
                            // S22: the turn completed by asking. The payload
                            // deliberately carries no content/delta keys, so
                            // stale clients ignore it; here it becomes the
                            // message-anchored card + the armed singleton.
                            const questionEvent = event as unknown as {
                              kind?: string;
                              interrupt_id?: string;
                              question_text?: string;
                              options?: QuestionOption[];
                              expires_at?: string;
                              source?: string;
                            };
                            if (
                              questionEvent.kind === 'clarification_question' &&
                              questionEvent.interrupt_id &&
                              Array.isArray(questionEvent.options)
                            ) {
                              attachQuestion(assistantMessage.id, {
                                kind: 'clarification_question',
                                interrupt_id: questionEvent.interrupt_id,
                                question_text: String(
                                  questionEvent.question_text ?? ''
                                ),
                                options: questionEvent.options,
                                expires_at: questionEvent.expires_at,
                                source: questionEvent.source
                              });
                            }
                            break;
                          }

                          case AGUIEventType.STATE_DELTA: {
                            const sourceEvent = event as unknown as {
                              kind?: string;
                              source_observation?: unknown;
                            };
                            if (
                              sourceEvent.kind === 'source_record_analysis' ||
                              sourceEvent.kind ===
                                'recorded_history_analysis' ||
                              sourceEvent.kind === 'source_observation'
                            ) {
                              attachSourceObservation(
                                assistantMessage.id,
                                sourceEvent.source_observation
                              );
                            }
                            // Belt and braces: a legacy delta may carry the
                            // strict refresh flag; only `=== true` counts and
                            // nothing else in the delta can move the chip.
                            focusRefresh.consume(event);
                            // Diagnosis-rail provenance: citations + declared
                            // confidence attach to the answer so an uncited
                            // diagnosis is visibly different from a cited one.
                            const deltaEvent = event as unknown as {
                              kind?: string;
                              confidence?: string;
                              evidence?: DiagnosisEvidence[];
                            };
                            if (deltaEvent.kind === 'diagnosis_provenance') {
                              attachProvenance(
                                assistantMessage.id,
                                Array.isArray(deltaEvent.evidence)
                                  ? deltaEvent.evidence
                                  : [],
                                String(deltaEvent.confidence ?? '')
                              );
                            }
                            // S28: server-observed entity chips for this turn.
                            const entityEvent = event as unknown as {
                              kind?: string;
                              entities?: EntityChip[];
                            };
                            if (
                              entityEvent.kind === 'entity_manifest' &&
                              Array.isArray(entityEvent.entities)
                            ) {
                              attachEntities(
                                assistantMessage.id,
                                entityEvent.entities.filter(
                                  (e) =>
                                    e &&
                                    typeof e.model === 'string' &&
                                    Number.isInteger(e.pk)
                                )
                              );
                            }
                            // R4: server-verified media evidence for this turn.
                            const mediaEvent = event as unknown as {
                              kind?: string;
                              media_evidence?: MediaEvidenceItem[];
                            };
                            if (
                              mediaEvent.kind === 'media_evidence' &&
                              Array.isArray(mediaEvent.media_evidence)
                            ) {
                              attachMediaEvidence(
                                assistantMessage.id,
                                mediaEvent.media_evidence.filter(
                                  (e) =>
                                    e &&
                                    Number.isInteger(e.attachment_id) &&
                                    e.attachment_id > 0
                                )
                              );
                            }
                            // S11: the consolidated v2 evidence attachment.
                            const gateEvent = event as unknown as {
                              kind?: string;
                              stage?: unknown;
                            };
                            if (gateEvent.kind === 'evidence_analysis') {
                              const attachment =
                                normalizeEvidenceAnalysis(event);
                              if (attachment) {
                                attachEvidenceAnalysis(
                                  assistantMessage.id,
                                  attachment
                                );
                              }
                            }
                            // S11: content-free buffered-execution stages —
                            // the client maps the CLOSED enum to localized
                            // strings; server free text never paints.
                            if (gateEvent.kind === 'analysis_progress') {
                              const stage = normalizeProgressStage(
                                gateEvent.stage
                              );
                              if (stage) {
                                attachProgressStage(assistantMessage.id, stage);
                              }
                            }
                            // M2 PR 9: the Context used record on the legacy
                            // wire — the same allow-list as the AG-UI channel.
                            if (gateEvent.kind === 'context_used') {
                              const record = normalizeContextUsed(event);
                              if (record) {
                                attachContextUsed(assistantMessage.id, record);
                              }
                            }
                            if (gateEvent.kind === 'presentation') {
                              const attachment = event as unknown as {
                                presentation?: unknown;
                                threadId?: string;
                              };
                              if (
                                !attachment.threadId ||
                                attachment.threadId === turnThreadId
                              )
                                attachTurnPresentation(event);
                            }
                            break;
                          }

                          case AGUIEventType.CUSTOM: {
                            // Legacy-wire focus echo channel. The ONLY
                            // effect is the single refresh signal; the
                            // recorded snapshot is never applied.
                            const customEvent = event as unknown as {
                              name?: string;
                              value?: unknown;
                            };
                            if (customEvent.name === 'aimms.threadFocus') {
                              focusRefresh.consume(customEvent.value);
                            }
                            break;
                          }

                          case AGUIEventType.MESSAGES_SNAPSHOT: {
                            // S45 reconciliation: the server's FINAL text
                            // supersedes whatever streamed (question
                            // replacement, grounding downgrade). Replace the
                            // bubble wholesale — idempotent, and the exact
                            // semantics the AG-UI client adoption (S49/S50)
                            // expects later.
                            const snapshotEvent = event as unknown as {
                              messages?: Array<{
                                role?: string;
                                content?: string;
                              }>;
                            };
                            const assistantEntry = (
                              snapshotEvent.messages ?? []
                            ).find((entry) => entry?.role === 'assistant');
                            if (
                              assistantEntry &&
                              typeof assistantEntry.content === 'string'
                            ) {
                              updateMessage(
                                assistantMessage.id,
                                assistantEntry.content
                              );
                            }
                            break;
                          }

                          case AGUIEventType.RUN_ERROR: {
                            const errorEvent = event as AGUIRunErrorEvent;
                            throw new AIRunError(
                              errorEvent.message || 'Agent run failed',
                              // Exact typed RUN_ERROR code classes are
                              // preserved verbatim (focus stamp conflict).
                              errorEvent.failure_class ??
                                (errorEvent.code === 'focus_version_conflict'
                                  ? 'focus_version_conflict'
                                  : undefined),
                              errorEvent.localized_message
                            );
                          }

                          case AGUIEventType.RUN_CANCELLED:
                            throw new DOMException(
                              'Message cancelled',
                              'AbortError'
                            );

                          case AGUIEventType.STEP_STARTED:
                          case AGUIEventType.STEP_FINISHED:
                            // Progress events - could be used for UI feedback
                            sawToolEvents = true;
                            break;

                          case AGUIEventType.ERROR: {
                            // Backend-only ERROR maps to the same typed path
                            // as RUN_ERROR (S43).
                            const errEvent =
                              event as unknown as AGUIRunErrorEvent;
                            throw new AIRunError(
                              errEvent.message || 'Agent error',
                              errEvent.failure_class,
                              errEvent.localized_message
                            );
                          }

                          // Backend-only informational events: typed no-ops.
                          // They must never render — the old default arm
                          // sniffed `.content` off unknown events and pasted
                          // it into the assistant message (S43 leak vector).
                          case AGUIEventType.AGENT_THINKING:
                          case AGUIEventType.AGENT_EXECUTING:
                          case AGUIEventType.AGENT_WAITING:
                          case AGUIEventType.AGENT_HANDOFF:
                          case AGUIEventType.PROGRESS_UPDATE:
                          case AGUIEventType.WORKFLOW_STARTED:
                          case AGUIEventType.WORKFLOW_COMPLETED:
                          case AGUIEventType.WORKFLOW_STEP:
                          case AGUIEventType.CACHE_HIT:
                          case AGUIEventType.CACHE_MISS:
                          case AGUIEventType.WARNING:
                            break;

                          default:
                            // Unknown typed event: log and DROP. Rendering
                            // heuristics for typed events are gone; the
                            // non-JSON plain-text fallback below still
                            // guards transport garbage.
                            console.debug(
                              '[AG-UI] unhandled event type',
                              (event as any).type
                            );
                            break;
                        }
                      } catch (eventError) {
                        if (data.startsWith('{')) {
                          throw eventError;
                        }
                        // Non-JSON data line, might be plain text content
                        if (data) {
                          appendToMessage(assistantMessage.id, data);
                        }
                      }
                    } else if (line.startsWith('event: ')) {
                    }
                  }
                }

                // Process any remaining buffer content
                if (buffer.trim() && buffer.startsWith('data: ')) {
                  const data = buffer.slice(6).trim();
                  if (data && data !== '[DONE]') {
                    try {
                      const event = JSON.parse(data);
                      if (
                        event.type === AGUIEventType.TEXT_MESSAGE_CONTENT &&
                        event.delta
                      ) {
                        appendToMessage(assistantMessage.id, event.delta);
                      } else if (event.type === AGUIEventType.RUN_ERROR) {
                        throw new Error(event.message || 'Agent run failed');
                      } else if (event.type === AGUIEventType.RUN_CANCELLED) {
                        throw new DOMException(
                          'Message cancelled',
                          'AbortError'
                        );
                      }
                    } catch (eventError) {
                      if (data.startsWith('{')) {
                        throw eventError;
                      }
                      // Plain text fallback
                      appendToMessage(assistantMessage.id, data);
                    }
                  }
                }
              }

              // Mark streaming as complete and save
              setMessages((prev) => {
                const updated = prev.map((msg) =>
                  msg.id === assistantMessage.id
                    ? { ...msg, isStreaming: false }
                    : msg
                );
                saveCurrentThread(updated, undefined, true);
                return updated;
              });

              // Success - break out of retry loop
              break;
            } catch (streamError: unknown) {
              // Handle stream errors with retry
              const error =
                streamError instanceof Error
                  ? streamError
                  : new Error(String(streamError));

              if (error.name === 'AbortError') {
                // User cancelled - don't retry
                throw error;
              }

              if (
                isRetryableError(error) &&
                retryAttempt < retryConfig.maxAttempts - 1
              ) {
                const delay = calculateRetryDelay(retryAttempt, retryConfig);
                console.warn(
                  `[AI Chat] Stream error: ${error.message}. Retrying in ${delay}ms (attempt ${retryAttempt + 1}/${retryConfig.maxAttempts})`
                );
                resetStreamingMessage(assistantMessage.id);
                await sleep(delay, abortControllerRef.current.signal);
                retryAttempt++;
                continue;
              }

              // Non-retryable or max retries exceeded
              throw error;
            }
          } // end retry while loop
        } else {
          // Non-streaming response - use regular /chat endpoint
          const response = await api.post(chatEndpoint, payload, {
            signal: abortControllerRef.current.signal,
            withCredentials: true,
            headers: {
              'Idempotency-Key': idempotencyKey,
              ...csrfHeaders()
            }
          });

          const data = response.data;
          // Typed JSON response: same echo discipline as both streams.
          focusRefresh.consume(data);
          // Handle OrchestratorAgent response format
          const content =
            data.message ||
            data.content ||
            data.result?.content ||
            data.choices?.[0]?.message?.content ||
            'No response received.';
          setMessages((prev) => {
            const updated = prev.map((msg) =>
              msg.id === assistantMessage.id
                ? {
                    ...msg,
                    content,
                    isStreaming: false,
                    sourceObservation:
                      normalizeSourceObservation(data.source_observation) ??
                      undefined
                  }
                : msg
            );
            saveCurrentThread(updated, undefined, true);
            return updated;
          });
        }
      } catch (err: any) {
        if (err.name === 'AbortError') {
          turnAborted = true;
          // Request was cancelled
          updateMessage(assistantMessage.id, '(Message cancelled)');
        } else {
          // S38: prefer the server's copy in the user's chat language (it
          // matches the persisted failed-turn message); fall back to local
          // English strings for typed classes from older backends.
          // S1: a scope-version conflict from any wire (legacy stream,
          // axios detail, AG-UI failureClass) converges here.
          const scopeConflictHit =
            err.failureClass === 'scope_version_conflict' ||
            (err.response?.status === 409 &&
              err.response?.data?.detail === 'scope_version_conflict');
          const focusConflictHit =
            err.failureClass === 'focus_version_conflict' ||
            (err.response?.status === 409 &&
              err.response?.data?.detail === 'focus_version_conflict');
          // P02/P33: a receipt refused at send time (revoked or changed in
          // the moment since it was acknowledged) produced no turn.
          const workFocusRefused =
            err.failureClass === 'work_focus_rejected' ||
            (err.response?.status === 400 &&
              err.response?.data?.detail === 'work_focus_rejected');
          let errorMsg = err.message || 'Failed to get AI response';
          if (workFocusRefused) {
            errorMsg =
              'The work order could not be confirmed, so this question was not answered. Open the work order and ask again.';
          } else if (scopeConflictHit) {
            errorMsg =
              'The conversation scope changed. Review the scope and send again.';
            setScopeConflict(true);
            void refreshThreadScope();
          } else if (focusConflictHit) {
            // Typed focus-stamp conflict (legacy 409, SSE RUN_ERROR code,
            // AG-UI failureClass): surfaced separately like the voice
            // VOICE_FOCUS_CHANGED conflict. The refused text stays preserved
            // for review (visible user bubble + `lastTurnRef` for an explicit
            // resend) — never auto-retried, never idempotency-replayed under
            // a new stamp. The authoritative focus converges via one GET.
            errorMsg =
              'The conversation focus changed before your message was processed. Review your message and send again.';
            void useThreadFocusState.getState().refresh();
          } else if (err.localizedMessage) {
            errorMsg = err.localizedMessage;
          } else if (err.failureClass === 'provider_outage') {
            errorMsg =
              'The AI service could not be reached. Your data is unchanged — please try again shortly.';
          } else if (err.failureClass === 'rate_limited') {
            errorMsg =
              'The AI service is handling too many requests right now. Wait a moment and try again.';
          } else if (err.failureClass === 'token_budget_exhausted') {
            const resetAt = err.retryAfter
              ? new Date(Date.now() + err.retryAfter * 1000).toLocaleTimeString(
                  [],
                  { hour: '2-digit', minute: '2-digit' }
                )
              : undefined;
            errorMsg = resetAt
              ? `The daily AI usage limit is reached. It resets at ${resetAt}.`
              : 'The daily AI usage limit is reached. It resets at midnight UTC.';
          } else if (err.failureClass === 'ai_capacity_busy') {
            errorMsg =
              'The AI service is at capacity right now. Please try again in a moment.';
          } else if (err.failureClass === 'quota_store_unavailable') {
            errorMsg =
              'AI usage controls are temporarily unavailable, so requests are paused. Please try again later.';
          }
          setError(errorMsg);
          // Server-localized copy is complete on its own — prefixing it with
          // English would mix languages for non-English users (P8-W0e).
          updateMessage(
            assistantMessage.id,
            err.localizedMessage ||
              scopeConflictHit ||
              focusConflictHit ||
              workFocusRefused
              ? errorMsg
              : `Sorry, I encountered an error: ${errorMsg}`
          );
        }
      } finally {
        // At most ONE authoritative focus refresh per turn, only for a
        // normalized valid `focus_refresh_required === true` signal from the
        // still-live turn. A false echo, a replayed stale version and any
        // late/aborted/cross-thread event cannot move the chip; a failed GET
        // fails closed in the store (never fabricating a confirmed target)
        // and never touches the typed turn result text.
        const refreshFocusNow = focusRefresh.shouldRefresh();
        turnDone = true;
        setIsLoading(false);
        abortControllerRef.current = null;
        if (refreshFocusNow) {
          void useThreadFocusState.getState().refresh();
        }
      }
    },
    [
      isLoading,
      activeThreadId,
      activeThreadShared,
      mergedConfig,
      messages,
      refreshThreadScope,
      addMessage,
      updateMessage,
      appendToMessage,
      attachProvenance,
      attachEntities,
      saveCurrentThread,
      resetStreamingMessage,
      sessionIsCurrent,
      setMessages,
      setError,
      setIsLoading,
      chatEndpoint
    ]
  );

  /**
   * Upload a file and return its metadata
   */
  const uploadFile = useCallback(
    async (
      file: File,
      isDraftUploadCurrent?: () => boolean
    ): Promise<UploadedFile | null> => {
      const version = selectionVersionRef.current;
      const currentSelection = () =>
        sessionIsCurrent() &&
        version === selectionVersionRef.current &&
        activeThreadIdRef.current === activeThreadId;
      // The optional draft token lets an upload finish for its originating
      // draft while another thread is viewed. Session retirement still wins.
      const currentUpload = () =>
        sessionIsCurrent() &&
        (isDraftUploadCurrent ? isDraftUploadCurrent() : currentSelection());
      if (!currentUpload()) return null;
      try {
        const formData = new FormData();
        formData.append('file', file);
        formData.append('thread_id', activeThreadId);

        const response = await fetch(`${aiHost}/upload`, {
          method: 'POST',
          body: formData,
          credentials: 'include',
          headers: csrfHeaders()
        });

        if (!response.ok) {
          const errBody = await response.json().catch(() => ({}));
          throw new Error(
            errBody.detail || `Upload failed: ${response.status}`
          );
        }

        const uploaded = (await response.json()) as UploadedFile;
        return currentUpload() ? uploaded : null;
      } catch (err) {
        // Draft-owned uploads expose per-file Retry/Remove locally. Do not
        // leak an old draft's error into the currently selected conversation.
        if (!isDraftUploadCurrent && currentSelection())
          setError(err instanceof Error ? err.message : 'File upload failed');
        return null;
      }
    },
    [activeThreadId, aiHost, setError, sessionIsCurrent]
  );

  /**
   * Cancel ongoing request
   */
  const cancelRequest = useCallback(() => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
    }
  }, []);

  /**
   * Clear current chat and start a new conversation
   */
  const clearChat = useCallback(() => {
    cancelRequest();
    createNewThread();
  }, [cancelRequest, createNewThread]);

  /**
   * Remove a specific message
   */
  const removeMessage = useCallback(
    (messageId: string) => {
      setMessages((prev) => prev.filter((msg) => msg.id !== messageId));
    },
    [setMessages]
  );

  /**
   * S1: replay the turn that bounced on a scope conflict. The replay is an
   * ordinary send (new idempotency key, fresh observed version); the
   * duplicate user bubble is an accepted v1 tradeoff.
   */
  const resendLastTurn = useCallback(() => {
    const last = lastTurnRef.current;
    if (!last) return;
    const workFocus = last.workFocus;
    if (!workFocus) {
      void sendMessage(last.content, last.fileIds);
      return;
    }
    // P02/P33: the earlier receipt is spent or expired. Acknowledge the same
    // Work at the same version again; if that is refused, nothing is sent —
    // a focused question never silently resends without its Work.
    void (async () => {
      const result = await acknowledgeWorkFocus(
        workFocus.identity.work_order_id,
        workFocus.identity.lifecycle_version,
        workFocus.identity.request_id ?? undefined,
        workFocus.identity.request_version ?? undefined,
        workFocus.identity.component ?? undefined,
        workFocus.identity.evidence ?? undefined
      );
      if (!result.ok) {
        setError(
          'The work order could not be confirmed, so the question was not sent again. Open the work order and ask again.'
        );
        return;
      }
      void sendMessage(last.content, last.fileIds, {
        receipt: result.acknowledgement.receipt,
        workFocus
      });
    })();
  }, [acknowledgeWorkFocus, sendMessage, setError]);

  return {
    // Current thread state
    messages,
    isLoading,
    error,
    activeThreadId,
    activeThreadDeletionPending: Boolean(
      storedThreads.find((thread) => thread.id === activeThreadId)
        ?.deletionPending
    ),

    // Message actions
    sendMessage,
    cancelRequest,
    addMessage,
    removeMessage,
    uploadFile,

    // Thread management
    threads,
    switchThread,
    createNewThread,
    deleteThread,
    prepareThreadDeletion,
    exportTranscripts,
    deleteThreadPage,
    renameThread,
    clearChat,
    hasEarlierMessages: Boolean(beforeSequence),
    loadingEarlier,
    loadEarlierMessages,
    hasMoreThreads: Boolean(threadCursor),
    loadingMoreThreads,
    loadMoreThreads,

    // S32b: read-only sharing
    sharedThreads,
    activeThreadShared,
    shareThread,
    revokeThreadShare,

    // S1: active analysis scope
    activeScope,
    scopeCapable,
    // Plan C: the thread-focus endpoints are confirmed available
    focusCapable,
    // P02/P33: Work-focus acknowledgement for the active thread.
    workFocusCapable,
    referenceFocusCapable,
    requestFocusCapable,
    acknowledgeWorkFocus,
    scopeConflict,
    refreshThreadScope,
    setThreadScope,
    resendLastTurn,

    // S11: the AI service host (evidence-set expansion fetches).
    aiHost,

    // Sync functionality
    isSyncing,
    lastSyncTime,
    syncThreads,
    searchThreads,

    // Structured questions (S22/S23)
    pendingQuestion,
    clearPendingQuestion,
    armQuestion,
    answeredQuestionIds
  };
}
