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

All are wrapped in :class:`asyncio.TaskGroup`, so an exception that
escapes any one of them tears the whole process down — and nothing
restarts it: ``scripts/deploy.sh`` starts it, it does not watch it. Each
task therefore swallows what it can recover from (a database or Redis
blip, a failed tick, a dropped subscription), logs it and goes on; only a
bug should ever reach the group.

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
    # Every command this process sends is a short one: the long reads are
    # pub/sub's, and ``subscribe_forever`` gives each its own 30s timeout,
    # which overrides the socket's. So the socket timeouts can be the
    # short-op pool's: a half-open connection then fails a command in
    # seconds rather than after the kernel's TCP retransmits — minutes,
    # during which the queue dispatcher's stream DELETE would hold its
    # session row and advisory locks. The periodic PING
    # (``health_check_interval``) and TCP keepalive still surface a dead
    # subscription between messages.
    redis = aioredis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=settings.redis_socket_timeout_seconds,
        socket_connect_timeout=settings.redis_socket_timeout_seconds,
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
            # Only while use is limited (``usage_limits_enabled``, off on
            # this deployment). Log the resolved state either way so a restart
            # makes it unambiguous whether enforcement is live — the enforcer
            # is otherwise silent until it actually stops a turn.
            if _budget_enforced():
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


def _budget_enforced() -> bool:
    return settings.usage_limits_enabled and settings.budget_enforcer_enabled


def main() -> None:
    setup_logging(log_dir="logs", level="INFO")
    logger.info(
        "background process starting (settle sweeper + subscriber"
        " + schedule dispatcher + message queue dispatcher + meeting archiver%s%s)",
        " + budget enforcer" if _budget_enforced() else "",
        " + im gateway" if settings.im_gateway_enabled else "",
    )
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        logger.info("background process exiting (KeyboardInterrupt)")


if __name__ == "__main__":
    main()
