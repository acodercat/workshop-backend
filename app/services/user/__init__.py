"""Non-trivial user-scoped service logic, split by concern.

Public API is re-exported here so callers can write
``from app.services.user import stream_user_events`` without knowing
which submodule the function lives in.

Submodule responsibilities:

- :mod:`~app.services.user.hub` — :class:`UserEventHub`, the process-wide
  in-process fan-out for the per-user notification channel.
- :mod:`~app.services.user.events` — the backend's publisher for the
  per-user notification channel, and the SSE generator that tails one
  user's notifications off the hub.
- :mod:`~app.services.user.stats` — aggregate counts over the account
  table, for the console dashboard.
- :mod:`~app.services.user.identity` — the username / display-name pair
  the console renders for a row's owner.
"""

from app.services.user.events import (
    publish_session_status,
    publish_session_update,
    stream_user_events,
)
from app.services.user.hub import UserEventHub
from app.services.user.identity import owner_identity
from app.services.user.stats import (
    count_all,
    count_registered_between,
    count_registered_since,
    daily_registered,
    registered_by_invite_code,
)

__all__ = [
    "UserEventHub",
    "count_all",
    "count_registered_between",
    "count_registered_since",
    "daily_registered",
    "owner_identity",
    "publish_session_status",
    "publish_session_update",
    "registered_by_invite_code",
    "stream_user_events",
]
