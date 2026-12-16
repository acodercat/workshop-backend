"""Non-trivial session logic, split by concern.

Public API is re-exported here so callers can write
``from app.services.session import queue_user_message, stream_events,
generate_title`` without knowing which submodule the function lives in.

Submodule responsibilities:

- :mod:`~app.services.session.creation` — building a session row (shared
  by the create endpoint and the scheduled-task dispatcher).
- :mod:`~app.services.session.agent_type` — the one-way LITE → FULL rule.
- :mod:`~app.services.session.enqueue` — user-message persist + enqueue.
- :mod:`~app.services.session.streaming` — SSE replay-then-follow generator.
- :mod:`~app.services.session.title` — LLM-backed title generation.
- :mod:`~app.services.session.recovery` — backend-side terminal writes
  (abandoned-session sweep + user-cancel of an unclaimed turn).
- :mod:`~app.services.session.stats` — aggregates for the console: turns
  and tokens over ``session_turn``, and conversations opened over
  ``session``.

Shared DB-query helpers for endpoint handlers live alongside the
endpoint file itself — they build HTTP concerns (``HTTPException``,
Pydantic response models) and have no callers outside the endpoint layer.
"""

from app.services.session.agent_type import upgrade_agent_type
from app.services.session.creation import build_session
from app.services.session.enqueue import queue_user_message
from app.services.session.recovery import cancel_unclaimed_turn, record_cancel_request
from app.services.session.stats import (
    NO_TURN_USAGE,
    ConversationCounts,
    TokenRankOrder,
    TurnUsage,
    conversation_counts,
    count_active_since,
    count_opened_since,
    count_tokens_since,
    daily_active_users,
    daily_tokens,
    daily_turn_outcomes,
    last_termination_reason,
    new_user_retention,
    per_session_usage,
    tokens_by_model,
    total_tokens_by_user,
    turn_latency,
    turn_latency_by_model,
    turn_stop_reasons,
    user_token_usage,
)
from app.services.session.streaming import stream_events
from app.services.session.title import generate_title

__all__ = [
    "NO_TURN_USAGE",
    "ConversationCounts",
    "TokenRankOrder",
    "TurnUsage",
    "build_session",
    "cancel_unclaimed_turn",
    "record_cancel_request",
    "count_active_since",
    "count_opened_since",
    "count_tokens_since",
    "daily_active_users",
    "daily_tokens",
    "daily_turn_outcomes",
    "generate_title",
    "last_termination_reason",
    "new_user_retention",
    "per_session_usage",
    "tokens_by_model",
    "conversation_counts",
    "total_tokens_by_user",
    "turn_latency",
    "turn_latency_by_model",
    "turn_stop_reasons",
    "user_token_usage",
    "queue_user_message",
    "stream_events",
    "upgrade_agent_type",
]
