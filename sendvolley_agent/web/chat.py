from __future__ import annotations

# Chat routes (§11.1). Surface in Phase B' commit 4/10:
#   GET  /chat            → server-rendered page with history (moved from auth.py)
#   POST /chat/message    → persist + run agent inline, return rendered messages
#
# This commit deliberately does NOT stream. The handler awaits the agent loop
# in-band and returns the rendered HTML so HTMX can swap the message list.
# Commit 5–7 introduce the per-turn queue and the SSE endpoint, after which
# this handler switches to schedule-and-return-turn_id.

import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from sendvolley_agent import agent, db
from sendvolley_agent.config import settings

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
