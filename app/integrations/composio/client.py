"""The Composio SDK client, and how its calls are made.

The SDK is synchronous, so every call runs in a worker thread rather than on
the event loop (:func:`call_composio`).
"""

import asyncio
from collections.abc import Callable, Mapping
from typing import TypeVar

import composio_client
from composio import Composio
from composio.exceptions import ComposioError

_T = TypeVar("_T")

# Composio's refusals to run a tool on a connected account that no longer
# serves the user: gone (revoked, deleted), not theirs, or lapsed. Only
# connecting again mends any of them. Keep in step with the worker's
# ``agent_worker/infra/composio.py``, which runs tools on the same accounts.
LOST_CONNECTION_SLUGS = frozenset(
    {
        "ActionExecute_ConnectedAccountNotFound",
        "ActionExecute_ConnectedAccountEntityIdMismatch",
        "ActionExecute_ConnectedAccountInactive",
        "ActionExecute_ConnectedAccountExpired",
    }
)


class ComposioUnavailableError(Exception):
    """Composio could not be reached, or refused the request. Not the user's
    doing."""


def pinned_composio(api_key: str, toolkit_versions: Mapping[str, str]) -> Composio:
    """A client that runs each toolkit named in ``toolkit_versions`` at that
    version, so an upstream change to a tool's arguments cannot reach a
    running deployment unannounced. A tool's slug belongs to its version, so
    whoever runs tools writes its slugs against these."""
    return Composio(api_key=api_key, toolkit_versions=dict(toolkit_versions))


async def call_composio(call: Callable[[], _T], failure: Callable[[Exception], Exception]) -> _T:
    """Run a synchronous SDK ``call`` off the event loop. Its errors — the
    SDK's own and those of the HTTP client it wraps — become ``failure``'s,
    which is how each caller speaks of them: the authorizer and the outbox
    fail in different terms."""
    try:
        return await asyncio.to_thread(call)
    except (ComposioError, composio_client.ComposioError) as error:
        raise failure(error) from error


def unavailable(error: Exception) -> ComposioUnavailableError:
    """``failure`` for a caller with no terms of its own."""
    return ComposioUnavailableError(f"{type(error).__name__}: {error}")


def refusal_slug(error: Exception) -> str | None:
    """Composio's slug for why it would not run a tool, from the error body
    the HTTP client kept; None for an error without one."""
    body = getattr(error, "body", None)
    detail = body.get("error") if isinstance(body, dict) else None
    slug = detail.get("slug") if isinstance(detail, dict) else None
    return slug if isinstance(slug, str) else None
