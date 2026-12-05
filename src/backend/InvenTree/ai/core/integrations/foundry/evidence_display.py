"""One-way projection at the last HTTP/stream boundary, never the transcript emitter."""

import asyncio
from dataclasses import replace

from .evidence_view import MARKER, RAIL, WITHHELD, render


async def fresh_message(actor, result):
    if result.replayed or result.workflow_used != RAIL or not result.message.startswith(MARKER):
        return result.message
    view = await render(actor, result.thread_id, result.turn_id)
    return view.message if view is not None else WITHHELD


# Wire-only signal from a completed fresh turn. Not a cache key or an authority.
# The browser fetches its component-local report via the independently secured GET;
# the stream, its consumers, chat runtime, history, feedback and export see no body.
FRESH_SUFFIX = "\n\nA fresh, access-checked diagnostic view was requested for this turn."


def stream_projection(actor, completed):
    from ai.core.streaming import EventType

    async def project(event):
        if (
            event.event_type != EventType.TEXT_MESSAGE_CONTENT
            or not (event.run_id or "").startswith("diag-read:")
            or not str(event.data.get("delta", "")).startswith(MARKER)
        ):
            return event
        # The queue contains only a harmless reference. The terminal transaction
        # must have succeeded; a retry returns its stored reference without pull.
        result = await asyncio.shield(completed)
        if (
            result is None
            or event.thread_id != result.thread_id
            or event.run_id != "diag-read:" + str(result.turn_id)
            or result.workflow_used != RAIL
            or event.data.get("delta") != result.message
        ):
            return replace(event, data={**event.data, "delta": WITHHELD})
        if result.replayed:
            return event
        return replace(event, data={**event.data, "delta": result.message + FRESH_SUFFIX})

    return project
