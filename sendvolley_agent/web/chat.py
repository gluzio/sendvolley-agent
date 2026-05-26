from __future__ import annotations

# Chat routes (§11.1). Surface in Phase B' commit 4/10:
#   GET  /chat            → server-rendered page with history (moved from auth.py)
#   POST /chat/message    → persist + run agent inline, return rendered messages
#
# This commit deliberately does NOT stream. The handler awaits the agent loop
# in-band and returns the rendered HTML so HTMX can swap the message list.
# Commit 5–7 introduce the per-turn queue and the SSE endpoint, after which
# this handler switches to schedule-and-return-turn_id.

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import AsyncIterator

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates

from sendvolley_agent import agent, db
from sendvolley_agent.config import settings
from sendvolley_agent.web import streams
from sendvolley_agent.web.variant_parser import parse_variants

logger = logging.getLogger(__name__)

router = APIRouter()

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

# Trim defensively at the HTTP boundary. Claude can handle long inputs but a
# 2MB form post is almost certainly abuse, and the conversation row + LLM
# context get fed to Anthropic on every turn so unchecked growth is expensive.
_MAX_MESSAGE_LEN = 16_000

# Module-level pending-task set. Mirrors webhook.py's pattern. Without this,
# tasks scheduled via create_task are at risk of GC before completion.
_pending_tasks: set[asyncio.Task] = set()


def _parse_for_template(content: str) -> dict:
    """Adapt ParsedMessage to a plain dict the Jinja template can iterate.
    Returning a dataclass directly works in Jinja but mixing the shape with
    JSON-serialisable payloads downstream is cheaper this way."""
    parsed = parse_variants(content)
    return {
        "has_variants": parsed.has_variants,
        "preamble": parsed.preamble,
        "trailer": parsed.trailer,
        "variants": [
            {
                "index": v.index, "angle": v.angle,
                "subject": v.subject, "body": v.body,
            }
            for v in parsed.variants
        ],
    }


@router.get("/chat", include_in_schema=False)
async def chat_get(request: Request) -> Response:
    user = request.state.user
    raw = db.load_conversation_history(settings.CLIENT_ID)
    # Augment each message with a parsed structure so the template can render
    # variant cards. User messages skip the parse — they never contain the
    # separator format and even if they did we wouldn't want to interpret it.
    messages = []
    for m in raw:
        parsed = _parse_for_template(m.content) if m.role == "assistant" else None
        messages.append({
            "id": m.id, "role": m.role, "content": m.content,
            "turn_id": m.turn_id, "created_at": m.created_at,
            "parsed": parsed,
        })
    return templates.TemplateResponse(
        request,
        "chat.html",
        {
            "user": user,
            "client_name": settings.CLIENT_NAME,
            "messages": messages,
        },
    )


async def _run_turn_with_streaming(
    client_id: str, body: str, turn_id: str,
) -> None:
    """Drive run_agent_turn with an SSE-routing emit, then close the stream
    and schedule queue cleanup. Never raises — the agent loop already
    catches its own exceptions, and the close/cleanup steps are best-effort.

    On assistant_message events, augment the payload with the parsed
    variants so the client renders them as cards without a second
    round-trip. A failure in the parser must not lose the message; we
    fall back to .content-only and log the parser exception."""
    async def emit(event_type: str, data: dict) -> None:
        if event_type == "assistant_message":
            try:
                data = {
                    **data,
                    "parsed": _parse_for_template(data.get("content", "")),
                }
            except Exception:
                logger.exception(
                    "variant_parse_failed",
                    extra={"turn_id": turn_id},
                )
        await streams.emit_to(turn_id, event_type, data)
    try:
        await agent.run_agent_turn(client_id, body, turn_id, emit)
    except Exception as e:
        # The agent loop itself catches and emits. If we get here it's a bug
        # in this wrapper or in the parser path above. Surface an error event
        # so the UI doesn't hang waiting for assistant_message; the user
        # row is already persisted but no assistant row was — the chat will
        # look one-sided until they refresh.
        logger.exception(
            "chat_stream_wrapper_failed",
            extra={"client_id": client_id, "turn_id": turn_id},
        )
        try:
            await streams.emit_to(turn_id, "error", {
                "message": "Something went wrong on my end. Try again?",
                "code": f"wrapper_failed:{type(e).__name__}",
            })
        except Exception:
            logger.exception(
                "chat_stream_error_emit_failed",
                extra={"turn_id": turn_id},
            )
    finally:
        await streams.close_stream(turn_id)
        streams.schedule_queue_cleanup(turn_id)


@router.post("/chat/message", include_in_schema=False)
async def chat_message_post(
    request: Request,
    message: str = Form(...),
) -> Response:
    body = message.strip()
    if not body:
        return JSONResponse({"error": "empty_message"}, status_code=400)
    if len(body) > _MAX_MESSAGE_LEN:
        body = body[:_MAX_MESSAGE_LEN]

    turn_id = uuid.uuid4().hex
    client_id = settings.CLIENT_ID
    ip = getattr(request.client, "host", None) if request.client else None

    logger.info(
        "chat_message_received",
        extra={"client_id": client_id, "turn_id": turn_id, "ip": ip},
    )

    # §11.1 step 2: persist before scheduling. A history reload while the
    # turn is in flight surfaces the user row even if the SSE handshake
    # hasn't happened yet.
    db.persist_user_message(client_id, turn_id, body)

    # §11.1 steps 3-4: register the queue first, THEN schedule the task.
    # The order matters — the agent loop calls emit() almost immediately
    # (first tool_started fires within ~1s of the API call), and we need
    # the queue to exist by the time it does. Conversely, the browser
    # opens the EventSource only after receiving this response, so the
    # SSE handler never needs to race against queue creation.
    streams.create_queue(turn_id)

    task = asyncio.create_task(
        _run_turn_with_streaming(client_id, body, turn_id)
    )
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)

    return JSONResponse({"turn_id": turn_id})


# ---------------------------------------------------------------------------
# GET /chat/stream — SSE endpoint (§11.11). Commit 6 wires the endpoint;
# commit 7 wires the producer side (background task + emit callback).
# ---------------------------------------------------------------------------

# SSE comment-line heartbeat. Useful for two reasons:
#   1. Some intermediaries (Caddy with default buffering) hold streams that
#      don't flush periodically. A `:keepalive` line forces a flush.
#   2. The browser's EventSource will silently drop a connection with no
#      bytes for ~3 minutes; this keeps it alive while the agent is busy.
_HEARTBEAT_INTERVAL_S = 15.0


def _format_sse(event_type: str, data: dict) -> str:
    """Standard SSE wire format: `event: <type>\\ndata: <json>\\n\\n`."""
    payload = json.dumps(data, default=str)
    return f"event: {event_type}\ndata: {payload}\n\n"


async def _sse_event_source(
    queue: asyncio.Queue, turn_id: str,
) -> AsyncIterator[str]:
    """Drain `queue` until END_OF_STREAM, yielding SSE-formatted strings.
    Periodic `:keepalive` comments are interleaved so the connection
    survives proxy buffering during long agent turns.

    Reconnect handling: if the turn is already marked complete and the
    queue is empty, exit immediately — the original SSE consumer drained
    the sentinel before disconnecting, and this is a late reconnect
    inside the 60s cleanup window."""
    events_emitted = 0
    t0 = time.monotonic()
    try:
        while True:
            # Fast path for reconnect-after-completion: don't wait on a
            # queue that has nothing left to deliver.
            if streams.is_complete(turn_id) and queue.empty():
                break
            try:
                event = await asyncio.wait_for(
                    queue.get(), timeout=_HEARTBEAT_INTERVAL_S,
                )
            except asyncio.TimeoutError:
                # Heartbeat tick. If the producer finished while we waited
                # and emptied the queue, exit cleanly.
                if streams.is_complete(turn_id) and queue.empty():
                    break
                yield ": keepalive\n\n"
                continue
            if event is streams.END_OF_STREAM:
                break
            yield _format_sse(event["type"], event["data"])
            events_emitted += 1
    finally:
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "chat_stream_closed",
            extra={
                "turn_id": turn_id,
                "duration_ms": duration_ms,
                "events_emitted": events_emitted,
            },
        )


@router.get("/chat/stream", include_in_schema=False)
async def chat_stream(request: Request, turn_id: str) -> Response:
    queue = streams.get_queue(turn_id)
    if queue is None:
        # No queue means: turn never existed, or the cleanup timer already
        # fired. Either way the right response is 404 — the browser knows
        # not to retry. (A turn that already completed: history reload
        # surfaces the message; no stream needed.)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    ip = getattr(request.client, "host", None) if request.client else None
    logger.info(
        "chat_stream_opened",
        extra={"turn_id": turn_id, "ip": ip},
    )

    return StreamingResponse(
        _sse_event_source(queue, turn_id),
        media_type="text/event-stream",
        headers={
            # Belt-and-braces against intermediaries that buffer streams.
            # Caddy is generally well-behaved but Cloudflare/other CDNs
            # are not, and these headers are the documented opt-out.
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
