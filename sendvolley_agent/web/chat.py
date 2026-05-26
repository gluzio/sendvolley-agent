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
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates

from sendvolley_agent import agent, db
from sendvolley_agent.config import settings
from sendvolley_agent.web import streams

logger = logging.getLogger(__name__)

router = APIRouter()

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

# Trim defensively at the HTTP boundary. Claude can handle long inputs but a
# 2MB form post is almost certainly abuse, and the conversation row + LLM
# context get fed to Anthropic on every turn so unchecked growth is expensive.
_MAX_MESSAGE_LEN = 16_000


@router.get("/chat", include_in_schema=False)
async def chat_get(request: Request) -> Response:
    user = request.state.user
    messages = db.load_conversation_history(settings.CLIENT_ID)
    return templates.TemplateResponse(
        request,
        "chat.html",
        {
            "user": user,
            "client_name": settings.CLIENT_NAME,
            "messages": messages,
        },
    )


@router.post("/chat/message", include_in_schema=False)
async def chat_message_post(
    request: Request,
    message: str = Form(...),
) -> Response:
    user = request.state.user
    body = message.strip()
    if not body:
        # Empty submissions: render nothing — HTMX's hx-swap will leave the
        # history untouched and the client-side reset clears the textarea.
        return HTMLResponse(content="", status_code=204)
    if len(body) > _MAX_MESSAGE_LEN:
        body = body[:_MAX_MESSAGE_LEN]

    turn_id = uuid.uuid4().hex
    client_id = settings.CLIENT_ID
    ip = getattr(request.client, "host", None) if request.client else None

    logger.info(
        "chat_message_received",
        extra={"client_id": client_id, "turn_id": turn_id, "ip": ip},
    )

    db.persist_user_message(client_id, turn_id, body)

    # Inline await — Phase B' commit 4 checkpoint. The page hangs for ~10-15s
    # during the agent turn. Commit 7 swaps this for an asyncio.create_task
    # + SSE handshake.
    await agent.run_agent_turn(client_id, body, turn_id)

    # Return only the two rows added by THIS turn so HTMX can append.
    rendered: list[str] = []
    new_messages = [
        m for m in db.load_conversation_history(client_id) if m.turn_id == turn_id
    ]
    for m in new_messages:
        rendered.append(
            templates.get_template("_message.html").render(message=m)
        )
    return HTMLResponse(content="\n".join(rendered))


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
    survives proxy buffering during long agent turns."""
    events_emitted = 0
    t0 = time.monotonic()
    try:
        while True:
            try:
                event = await asyncio.wait_for(
                    queue.get(), timeout=_HEARTBEAT_INTERVAL_S,
                )
            except asyncio.TimeoutError:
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
