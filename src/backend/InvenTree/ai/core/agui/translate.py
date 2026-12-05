"""Classic-dialect → AG-UI spec event translation (S49).

The translator is TOTAL over ``EventType``: every member has an explicit
disposition (pass, remap, wrap in CUSTOM, or skip) and a parametrized test
enforces totality — adding an enum member without a disposition fails CI.

Spec rules applied here:
- bare ``data: {json}\\n\\n`` SSE framing (no ``event:`` line, no [DONE]);
- ``timestamp`` is int epoch-milliseconds;
- camelCase payloads; the classic ``agentName``/``eventId`` extras and the
  per-event threadId/runId stamps never leave — lifecycle events echo the
  REQUEST ids (stored ids differ on replay, the spec requires the echo);
- non-spec payloads ride ``CUSTOM {name, value}`` on the ``aimms.*``
  channels so the official client's zod parse cannot strip them.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ai.core.streaming import EventType

#: Frozen S43 core vocabulary. Exhaustive consumers use PUBLISHED_CUSTOM_CHANNELS.
#: Extensions must not renumber or extend this legacy sequence.
CUSTOM_CHANNELS = (
    "aimms.error",
    "aimms.toolStatus",
    "aimms.question",
    "aimms.entities",
    "aimms.mediaEvidence",
    "aimms.provenance",
    "aimms.stateDelta",
    "aimms.proposalsRefresh",
    "aimms.custom",
    "aimms.evidenceAnalysis",
    "aimms.analysisProgress",
    # M1 PR G (§9.11 / GR-16): the bounded, content-free Context used record.
    "aimms.contextUsed",
    # Conversation-focus echo: the turn's RECORDED binding + version and the
    # refresh flag (see ``ai.core.turn_service.FOCUS_ECHO_CHANNEL``).
    "aimms.threadFocus",
    "aimms.presentation",
)

# Additive published extensions are also strongly typed on the existing client wire.
SOURCE_OBSERVATION_CHANNEL = "aimms.sourceObservation"
EXTENSION_CHANNELS = (SOURCE_OBSERVATION_CHANNEL,)
PUBLISHED_CUSTOM_CHANNELS = (*CUSTOM_CHANNELS, *EXTENSION_CHANNELS)

#: Classic base-envelope keys that are NOT part of a record's payload.
_BASE_KEYS = {"type", "timestamp", "threadId", "runId", "agentName", "eventId"}

#: Members that never reach the spec wire (internal/informational/dead).
_SKIPPED = frozenset({
    EventType.AGENT_THINKING,
    EventType.AGENT_EXECUTING,
    EventType.AGENT_WAITING,
    EventType.AGENT_HANDOFF,
    EventType.PROGRESS_UPDATE,
    EventType.WORKFLOW_STARTED,
    EventType.WORKFLOW_COMPLETED,
    EventType.WORKFLOW_STEP,
    EventType.STATE_SNAPSHOT,
    EventType.CACHE_HIT,
    EventType.CACHE_MISS,
    EventType.WARNING,
    EventType.RAW,
    EventType.TOOL_CALL_RESULT,
})


def _timestamp_ms(record: dict[str, Any]) -> int | None:
    raw = record.get("timestamp")
    if not raw:
        return None
    try:
        return int(datetime.fromisoformat(str(raw)).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def _payload(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key not in _BASE_KEYS}


class SpecTranslator:
    """Stateful per-stream translator from classic records to spec events.

    State: RUN_STARTED dedupe (the route emits the synthetic spec one),
    and the tool/step observation bit that gates the proposals-refresh
    nudge on RUN_FINISHED (the ``sawToolEvents`` gate moved server-side).
    """

    def __init__(self, *, thread_id: str, run_id: str) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self.saw_tool_events = False
        self.run_started_sent = False
        # The spec RUN_FINISHED is BUFFERED, not forwarded in arrival order:
        # the frozen classic dialect legitimately emits events AFTER its
        # RUN_FINISHED (question arming, entity manifest, provenance, the
        # S45 reconcile snapshot), and @ag-ui/client's verifyEvents rejects
        # any post-finish frame, failing the whole run. The stream owner
        # calls flush_finish() at close so RUN_FINISHED is always last.
        self._pending_finish: list[dict[str, Any]] = []
        self._errored = False

    def _spec(self, event_type: str, record: dict[str, Any], **fields: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"type": event_type}
        timestamp = _timestamp_ms(record)
        if timestamp is not None:
            out["timestamp"] = timestamp
        out.update(fields)
        return out

    def _custom(self, name: str, value: Any, record: dict[str, Any]) -> dict[str, Any]:
        return self._spec("CUSTOM", record, name=name, value=value)

    def run_started_frame(self) -> dict[str, Any]:
        """The synthetic spec RUN_STARTED the route emits as the first frame."""
        self.run_started_sent = True
        return {"type": "RUN_STARTED", "threadId": self.thread_id, "runId": self.run_id}

    def flush_finish(self) -> list[dict[str, Any]]:
        """The buffered terminal frames, emitted once at stream close.

        Empty when the run errored (the client already terminated on
        RUN_ERROR and would reject anything after it).
        """
        if self._errored:
            return []
        pending = self._pending_finish
        self._pending_finish = []
        return pending

    def translate(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        """Translate one classic record into zero or more spec events."""
        try:
            event_type = EventType(str(record.get("type")))
        except ValueError:
            # Forward-compat: an unknown stored type is dropped, never leaked.
            return []
        payload = _payload(record)

        if event_type in _SKIPPED:
            return []

        if event_type == EventType.RUN_STARTED:
            if self.run_started_sent:
                return []
            return [self.run_started_frame()]
        if event_type == EventType.RUN_FINISHED:
            pending = []
            if self.saw_tool_events:
                # S46 nudge: only runs that carried tool/step events may
                # trigger the proposals refetch (poll stays the backstop).
                pending.append(self._custom("aimms.proposalsRefresh", {}, record))
            pending.append(
                self._spec("RUN_FINISHED", record, threadId=self.thread_id, runId=self.run_id)
            )
            self._pending_finish = pending
            return []
        if event_type == EventType.ERROR:
            # ERROR is NON-terminal in the internal dialect (a turn can
            # continue past it, and real failures always emit a typed
            # RUN_ERROR afterwards). Mapping it to spec RUN_ERROR terminated
            # the client run early with the generic copy, eating the
            # localized RUN_ERROR that followed — so it rides the CUSTOM
            # channel only.
            detail = {
                "message": str(payload.get("message") or payload.get("error") or "AI turn failed"),
                "code": str(payload.get("code") or "error"),
                "failureClass": payload.get("failure_class"),
                "localizedMessage": payload.get("localized_message"),
            }
            return [self._custom("aimms.error", detail, record)]
        if event_type == EventType.RUN_ERROR:
            message = str(payload.get("message") or payload.get("error") or "AI turn failed")
            code = str(payload.get("code") or "")
            detail = {
                "message": message,
                "code": code,
                "failureClass": payload.get("failure_class"),
                "localizedMessage": payload.get("localized_message"),
            }
            spec_error = self._spec("RUN_ERROR", record, message=message)
            if code:
                spec_error["code"] = code
            self._errored = True
            self._pending_finish = []
            # CUSTOM first — the client run terminates on RUN_ERROR.
            return [self._custom("aimms.error", detail, record), spec_error]
        if event_type == EventType.RUN_CANCELLED:
            self._errored = True
            self._pending_finish = []
            return [self._spec("RUN_ERROR", record, message="Run cancelled", code="run_cancelled")]

        if event_type == EventType.TEXT_MESSAGE_START:
            return [
                self._spec(
                    "TEXT_MESSAGE_START",
                    record,
                    messageId=str(payload.get("messageId") or ""),
                    role="assistant",
                )
            ]
        if event_type == EventType.TEXT_MESSAGE_CONTENT:
            delta = str(payload.get("delta") or "")
            if not delta:
                return []  # the spec forbids empty deltas
            return [
                self._spec(
                    "TEXT_MESSAGE_CONTENT",
                    record,
                    messageId=str(payload.get("messageId") or ""),
                    delta=delta,
                )
            ]
        if event_type == EventType.TEXT_MESSAGE_END:
            return [
                self._spec(
                    "TEXT_MESSAGE_END",
                    record,
                    messageId=str(payload.get("messageId") or ""),
                )
            ]
        if event_type == EventType.TEXT_MESSAGE_CHUNK:
            # Real AG-UI; no internal producer exists. Defensive passthrough.
            return [self._spec("TEXT_MESSAGE_CHUNK", record, **payload)]

        if event_type == EventType.TOOL_CALL_START:
            self.saw_tool_events = True
            return [
                self._spec(
                    "TOOL_CALL_START",
                    record,
                    toolCallId=str(payload.get("toolCallId") or ""),
                    toolCallName=str(payload.get("toolCallName") or ""),
                )
            ]
        if event_type == EventType.TOOL_CALL_ARGS:
            # Pinned unemitted internally; defensive spec passthrough.
            return [
                self._spec(
                    "TOOL_CALL_ARGS",
                    record,
                    toolCallId=str(payload.get("toolCallId") or ""),
                    delta=str(payload.get("delta") or ""),
                )
            ]
        if event_type == EventType.TOOL_CALL_END:
            self.saw_tool_events = True
            tool_call_id = str(payload.get("toolCallId") or "")
            # The S46 strip extras (name/status/duration) are non-spec on
            # TOOL_CALL_END — the client's schema parse would strip them, so
            # they ride the aimms.toolStatus CUSTOM channel.
            return [
                self._spec("TOOL_CALL_END", record, toolCallId=tool_call_id),
                self._custom(
                    "aimms.toolStatus",
                    {
                        "toolCallId": tool_call_id,
                        "toolCallName": payload.get("toolCallName"),
                        "status": payload.get("status"),
                        "durationMs": payload.get("durationMs"),
                    },
                    record,
                ),
            ]

        if event_type in (EventType.STEP_STARTED, EventType.STEP_FINISHED):
            self.saw_tool_events = True
            return [
                self._spec(event_type.value, record, stepName=str(payload.get("stepName") or ""))
            ]

        if event_type == EventType.QUESTION:
            return [self._custom("aimms.question", payload, record)]

        if event_type == EventType.STATE_DELTA:
            # NEVER spec STATE_DELTA — our payloads are not RFC-6902 patches
            # and the official client would try to json-patch them.
            kind = str(payload.get("kind") or "")
            if kind == "entity_manifest":
                return [
                    self._custom(
                        "aimms.entities", {"entities": payload.get("entities") or []}, record
                    )
                ]
            if kind == "media_evidence":
                return [
                    self._custom(
                        "aimms.mediaEvidence",
                        {"media_evidence": payload.get("media_evidence") or []},
                        record,
                    )
                ]
            if kind == "diagnosis_provenance":
                return [
                    self._custom(
                        "aimms.provenance",
                        {
                            "confidence": payload.get("confidence"),
                            "evidence": payload.get("evidence") or [],
                        },
                        record,
                    )
                ]
            if kind in (
                "source_record_analysis",
                "recorded_history_analysis",
                "source_observation",
            ) and isinstance(payload.get("source_observation"), dict):
                return [
                    self._custom(SOURCE_OBSERVATION_CHANNEL, payload["source_observation"], record)
                ]
            if kind == "evidence_analysis":
                # S10/S11: the consolidated attachment rides ONE object shape
                # on every envelope — forward the payload minus the kind tag.
                forwarded = {key: value for key, value in payload.items() if key != "kind"}
                return [self._custom("aimms.evidenceAnalysis", forwarded, record)]
            if kind == "analysis_progress":
                return [
                    self._custom(
                        "aimms.analysisProgress",
                        {"stage": payload.get("stage")},
                        record,
                    )
                ]
            if kind == "context_used":
                # M1 PR G: ids and counts only, one object shape everywhere.
                forwarded = {key: value for key, value in payload.items() if key != "kind"}
                return [self._custom("aimms.contextUsed", forwarded, record)]
            if kind == "presentation":
                return [
                    self._custom(
                        "aimms.presentation",
                        {
                            "presentation": payload.get("presentation"),
                            "presentation_data": payload.get("presentation_data", []),
                        },
                        record,
                    )
                ]
            return [self._custom("aimms.stateDelta", payload, record)]
        if event_type == EventType.MESSAGES_SNAPSHOT:
            messages = []
            for index, entry in enumerate(payload.get("messages") or []):
                if not isinstance(entry, dict):
                    continue
                message = dict(entry)
                if not message.get("id"):
                    # The spec Message requires an id; synthesize
                    # deterministically so replays are byte-stable.
                    message["id"] = f"msg_{self.run_id}_{index}"
                messages.append(message)
            return [self._spec("MESSAGES_SNAPSHOT", record, messages=messages)]

        if event_type == EventType.CUSTOM:
            # Dead in our dialect; forward a well-formed pair, else wrap.
            if "name" in payload and "value" in payload:
                return [
                    self._spec("CUSTOM", record, name=str(payload["name"]), value=payload["value"])
                ]
            return [self._custom("aimms.custom", payload, record)]

        # Unreachable while the totality test holds; drop, never leak.
        return []  # pragma: no cover


def encode_sse(spec_event: dict[str, Any]) -> str:
    """Bare AG-UI SSE framing: one data: line, no event: line, no [DONE]."""
    return f"data: {json.dumps(spec_event, separators=(',', ':'))}\n\n"


class SpecSSEStream:
    """The SSEEventStream skeleton with translation at the dequeue edge.

    Same queue/keepalive behavior (15s ``: ping`` comments — legal SSE the
    AG-UI parser ignores); each dequeued classic event runs through the
    translator via ``event.to_dict()`` so live and replayed turns share one
    code path with the stored dialect.
    """

    def __init__(self, emitter: Any, *, thread_id: str, translator: SpecTranslator) -> None:
        import asyncio

        from ai.core.streaming import QueueEventHandler

        self.emitter = emitter
        self.thread_id = thread_id
        self.translator = translator
        self._queue: Any = asyncio.Queue()
        self._handler_cls = QueueEventHandler
        self._unsubscribe: Any = None

    async def start(self) -> None:
        if self._unsubscribe is not None:
            return
        handler = self._handler_cls(self._queue, self.thread_id)
        self._unsubscribe = await self.emitter.subscribe(handler)

    async def stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        await self._queue.put(None)

    async def frames(self, *, project=None) -> Any:
        """Yield translated spec SSE frames (async iterator of str).

        The buffered RUN_FINISHED flushes AFTER the queue sentinel: the
        classic dialect's post-finish tail (question, entities, provenance,
        reconcile snapshot) must all be on the wire before the spec finish,
        or @ag-ui/client's verifyEvents fails the whole run.
        """
        import asyncio

        await self.start()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(self._queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                if event is None:
                    break
                if project is not None:
                    event = await project(event)
                for spec_event in self.translator.translate(event.to_dict()):
                    yield encode_sse(spec_event)
            for spec_event in self.translator.flush_finish():
                yield encode_sse(spec_event)
        finally:
            await self.stop()
