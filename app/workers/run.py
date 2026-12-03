"""Entrypoint for the standalone background process.

Run as:

    uv run python -m app.workers.run

The web server (``app.public_main:app``) no longer starts background settle
work in its lifespan — separation of concerns. Production deploys
both processes side-by-side (see ``scripts/deploy.sh background``);
multi-node deploys run this on every host and rely on Postgres
advisory locks (``app.workers.settle_sweeper._LOCK_KEY``) to ensure
exactly one host actually polls per tick.

This process owns up to **seven** concurrent background tasks. Two are
the push and pull halves of the same settle responsibility; the third
fires scheduled tasks; the fourth sends queued messages on; the fifth
(flag-gated) enforces mid-turn spend; the sixth hands finished meeting
recordings to Meeting; the seventh (flag-gated) connects chat accounts:

- :mod:`app.workers.settle_sweeper` — periodic 60s poll, the
  correctness backstop. Catches missed pub/sub messages, expired
  reservations from dead workers, and reservations whose session was
  deleted.
- :mod:`app.workers.settle_subscriber` — Redis ``settle:notify``
  subscriber, the latency optimization. Worker publishes on terminal
  ``session_turn`` write, subscriber triggers settle within sub-second.
- :mod:`app.workers.schedule_dispatcher` — periodic 30s poll that
  enqueues scheduled tasks whose time has come, through the same
  ``queue_user_message`` the message endpoint uses. Its own advisory lock
  as well.
- :mod:`app.workers.message_queue_dispatcher` — periodic 2s poll that
  sends a session's queued messages on as its turns complete, again
  through ``queue_user_message``; ``settle:notify`` starts a tick early.
  Its own advisory lock as well.
- :mod:`app.workers.budget_enforcer` — only when
  ``budget_enforcer_enabled``: prices each running turn's
  heartbeat-reported interim usage and cancels turns outrunning their
  user's balance. Its own advisory lock as well.
- :mod:`app.workers.meeting_archiver` — uploads closed meeting recordings
  to Meeting and files them as meetings. Rows are claimed with ``SKIP
  LOCKED`` and a lease, so every host can run it.
- :mod:`app.workers.im_gateway` — only when ``im_gateway_enabled``: holds
  each connected chat account's channel open, turns arriving messages into
  turns and sends finished turns back. A Redis lease per account, so every
  host of the one deployment that enables it can run it.

All are wrapped in :class:`asyncio.TaskGroup` so a fatal exception in
either tears the process down (systemd / scripts/deploy.sh restart
picks it up); the sweeper's per-tick try/except and the subscriber's
outer reconnect loop swallow recoverable errors before they reach
the group.

Graceful shutdown: we deliberately don't install signal handlers.
The advisory lock is auto-released when the process's Postgres
connection closes (on SIGTERM, on OOM, on any abrupt exit), so the
next tick's first survivor picks up the lock without manual cleanup.
"""

import asyncio
import logging

import redis.asyncio as aioredis

from app.logging_config import setup_logging
from app.workers import (
    budget_enforcer,
    im_gateway,
    meeting_archiver,
    message_queue_dispatcher,
    schedule_dispatcher,
    settle_subscriber,
    settle_sweeper,
)
from config import settings

logger = logging.getLogger(__name__)


async def _run() -> None:
    # Subscriber connection: a pub/sub ``get_message``/``listen`` is a long
    # blocking read, and ``settle:notify`` is idle most of the time (only
    # published on a terminal turn). A socket read-timeout here would
    # mistake normal idle silence for a failure and churn a
    # reconnect→timeout→reconnect loop, so leave it unset (block forever)
    # and instead rely on a periodic PING (``health_check_interval``) plus
    # TCP keepalive to surface a genuinely dead connection — e.g. one a
    # managed-Redis proxy reaped while idle.
    redis = aioredis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=None,
        socket_keepalive=True,
        health_check_interval=30,
    )
    try:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(settle_sweeper.run_forever(redis))
            tg.create_task(settle_subscriber.run_forever(redis))
            tg.create_task(schedule_dispatcher.run_forever(redis))
            tg.create_task(message_queue_dispatcher.run_forever(redis))
            tg.create_task(meeting_archiver.run_forever())
            # Flag-gated (on by default; set False to fall back to the
            # reserve gate alone). Log the resolved state either way so a
            # restart makes it unambiguous whether enforcement is live — the
            # enforcer is otherwise silent until it actually stops a turn.
            if settings.budget_enforcer_enabled:
                logger.info(
                    "budget enforcer: ENABLED (interval=%ds buffer=%d credits)",
                    settings.budget_enforcer_interval_seconds,
                    settings.budget_enforcer_buffer_credits,
                )
                tg.create_task(budget_enforcer.run_forever(redis))
            else:
                logger.info("budget enforcer: disabled")
            # Off unless this deployment is the one that serves users — see
            # the setting.
            if settings.im_gateway_enabled:
                logger.info("im gateway: ENABLED")
                tg.create_task(im_gateway.run_forever(redis))
            else:
                logger.info("im gateway: disabled")
    finally:
        await redis.aclose()


def main() -> None:
    setup_logging(log_dir="logs", level="INFO")
    logger.info(
        "background process starting (settle sweeper + subscriber"
        " + schedule dispatcher + message queue dispatcher + meeting archiver%s%s)",
        " + budget enforcer" if settings.budget_enforcer_enabled else "",
        " + im gateway" if settings.im_gateway_enabled else "",
    )
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        logger.info("background process exiting (KeyboardInterrupt)")


if __name__ == "__main__":
    main()
