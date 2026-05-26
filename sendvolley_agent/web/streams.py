from __future__ import annotations

# Per-turn SSE event queues (§11.1, §11.11).
#
# Architecture sketch:
#
#   /chat/message → create_queue(turn_id) → asyncio.create_task(agent_loop)
#                                                      │
#                                                      │ emit(event_type, data)
#                                                      ▼
#                                              _turn_queues[turn_id]
#                                                      │
#                                                      ▼
#   /chat/stream  → get_queue(turn_id) → async for event in queue → SSE
#
# Lifecycle:
#   - The handler creates a queue when scheduling the agent task.
#   - The agent task pushes events via the `emit` callback.
#   - The handler signals end-of-stream by pushing the sentinel `None`.
#   - Cleanup is on a 60-second timer (default), NOT on SSE disconnect — a
#     mid-turn reconnect must still find the queue. This makes the registry
#     keyed by turn_id, never by client_id.
#
# Single-process model (per §3 / main.py: workers=1). If the FastAPI deploy
# ever moves to multi-worker, this module needs a Redis pubsub layer instead
# — flagged here so the change is intentional.

import asyncio
import logging

logger = logging.getLogger(__name__)

# Sentinel pushed by the orchestrator when the agent task completes so the
# SSE generator knows to close the response. A plain `None` is sufficient:
# we never push None as a real event payload (events are always {type, data}).
END_OF_STREAM = None

# Default delay before deleting a completed queue. Long enough to absorb a
# transient browser disconnect + reconnect; short enough that a constant
# stream of turns doesn't bloat the registry.
DEFAULT_CLEANUP_DELAY_SECONDS = 60

_turn_queues: dict[str, asyncio.Queue] = {}
_cleanup_tasks: dict[str, asyncio.Task] = {}
# Sticky 'producer is done' flag, distinct from queue emptiness. A late
# reconnect during the 60s cleanup grace window needs to know the turn is
# already finished — otherwise it'd block forever waiting for a sentinel
# that the original SSE consumer already drained. The SSE handler checks
# this flag at each heartbeat tick.
_completed_turns: set[str] = set()


def create_queue(turn_id: str) -> asyncio.Queue:
    """Register a fresh queue for `turn_id`. Idempotent: returns the existing
    queue if one is already registered (defensive — a duplicate POST should
    not orphan the live queue)."""
    existing = _turn_queues.get(turn_id)
    if existing is not None:
        logger.warning(
            "stream_queue_already_exists",
            extra={"turn_id": turn_id},
        )
        return existing
    queue: asyncio.Queue = asyncio.Queue()
    _turn_queues[turn_id] = queue
    logger.debug("stream_queue_created", extra={"turn_id": turn_id})
    return queue


def get_queue(turn_id: str) -> asyncio.Queue | None:
    """Look up the queue for `turn_id`. Returns None if no queue is
    registered (turn doesn't exist or has been cleaned up). The SSE handler
    treats None as 'nothing to stream — return 404'."""
    return _turn_queues.get(turn_id)


def schedule_queue_cleanup(
    turn_id: str, delay: float = DEFAULT_CLEANUP_DELAY_SECONDS,
) -> None:
    """Schedule deletion of `turn_id`'s queue after `delay` seconds.

    Called by the orchestrator AFTER the END_OF_STREAM sentinel has been
    pushed (so any subscriber still draining the queue can finish). Idempotent:
    a second call replaces the prior cleanup task — useful if an emit fired
    in the cleanup grace window and we want to extend the window.
    """
    prior = _cleanup_tasks.pop(turn_id, None)
    if prior is not None and not prior.done():
        prior.cancel()

    async def _cleanup() -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        # Pop everything: queue, our task entry, completion flag. After this
        # point a reconnect with the same turn_id sees a vanilla 404.
        _turn_queues.pop(turn_id, None)
        _cleanup_tasks.pop(turn_id, None)
        _completed_turns.discard(turn_id)
        logger.debug(
            "stream_queue_cleaned",
            extra={"turn_id": turn_id, "delay_s": delay},
        )

    task = asyncio.create_task(_cleanup())
    _cleanup_tasks[turn_id] = task


async def emit_to(turn_id: str, event_type: str, data: dict) -> None:
    """Push an event to `turn_id`'s queue. No-op if the queue is gone
    (the cleanup ran before the agent could emit a late event, or the
    handler never registered one). Logged at debug level so a stray
    late-emit doesn't pollute the warning stream."""
    queue = _turn_queues.get(turn_id)
    if queue is None:
        logger.debug(
            "stream_emit_no_queue",
            extra={"turn_id": turn_id, "event_type": event_type},
        )
        return
    await queue.put({"type": event_type, "data": data})


async def close_stream(turn_id: str) -> None:
    """Mark the turn complete and push the END_OF_STREAM sentinel. The SSE
    generator unblocks, finishes the HTTP response, and the cleanup timer
    (scheduled separately) will delete the queue.

    The sticky 'complete' flag lets a late reconnect during the 60s cleanup
    window exit immediately instead of blocking on a sentinel that the
    original SSE consumer already drained."""
    _completed_turns.add(turn_id)
    queue = _turn_queues.get(turn_id)
    if queue is None:
        return
    await queue.put(END_OF_STREAM)


def is_complete(turn_id: str) -> bool:
    """True iff close_stream was called for this turn. Used by the SSE
    handler to exit a reconnected stream that has nothing left to deliver."""
    return turn_id in _completed_turns


# ---------------------------------------------------------------------------
# Test helpers — only used in smoke scripts; safe to call in prod (read-only).
# ---------------------------------------------------------------------------

def active_turn_ids() -> list[str]:
    """Snapshot of currently-registered turn_ids. For debug / introspection."""
    return list(_turn_queues.keys())
