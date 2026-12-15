"""Session aggregates — the decisions in the query.

The conversation count makes choices a later "fix" could undo without
noticing: a conversation is a session with at least one turn, a
soft-deleted one still counts, and the window is cut on ``created_at``.
Pinned against the **compiled SQL** rather than the source text — a
docstring that mentions ``updated_at`` must not turn a test red, and a
filter spelled through a helper must not keep it green.

asyncio_mode = "auto" (see pyproject.toml), so no ``@pytest.mark.asyncio``.
"""

from datetime import UTC, datetime

from sqlalchemy.dialects import postgresql

from app.services.session import stats

_SINCE = datetime(2026, 1, 1, tzinfo=UTC)


def _sql() -> str:
    statement = stats.opened_sessions_query(since=_SINCE)
    # Whitespace-normalised: the compiler breaks lines where it likes.
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def test_a_conversation_is_a_session_somebody_spoke_in() -> None:
    # The client creates the row before the first message goes out, so a
    # failed first send leaves a turnless shell. The sibling rankings
    # count things that happened; so does this one.
    assert (
        "EXISTS (SELECT * FROM session_turn WHERE session_turn.session_id = session.id)" in _sql()
    )


def test_soft_deleted_sessions_count() -> None:
    # Deleted is not the same as never happened, and the platform-wide
    # list shows them too; filtering them here would make the two
    # disagree about how much was talked.
    assert "deleted_at" not in _sql()


def test_the_window_is_cut_on_created_at() -> None:
    # "How many conversations were started" — not when they were last
    # touched. ``updated_at`` moves on every turn and would drag old
    # sessions into whichever window last saw them.
    sql = _sql()
    assert "session.created_at >=" in sql
    assert "updated_at" not in sql


def test_the_count_is_platform_wide() -> None:
    # No join onto ``user``: a conversation whose owner was deleted still
    # happened. ``users`` counts distinct owners and skips the NULL.
    sql = _sql()
    assert "JOIN" not in sql
    assert "count(distinct(session.user_id)) AS users" in sql


def _active_sql() -> str:
    statement = stats.active_users_query(since=_SINCE)
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def test_active_means_sent_a_message() -> None:
    # One turn is one message, cut when the user sent it — not when the
    # answer finished, and not on a sign-in, which costs nothing.
    sql = _active_sql()
    assert "FROM session_turn JOIN session ON session.id = session_turn.session_id" in sql
    assert "session_turn.created_at >=" in sql
    assert "terminated_at" not in sql


def test_active_counts_people_not_messages() -> None:
    assert "count(distinct(session.user_id))" in _active_sql()


def _compiled(statement) -> str:
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def test_latency_counts_completed_turns_from_the_moment_they_were_sent() -> None:
    # Queueing is part of the wait the user sat through, so the clock
    # starts at ``created_at``; a timeout or crash is not a speed.
    sql = _compiled(stats.turn_latency_query(since=_SINCE))
    assert "session_turn.terminated_at - session_turn.created_at" in sql
    assert "session_turn.status = %(status_1)s" in sql
    assert "percentile_cont(%(percentile_cont_1)s) WITHIN GROUP" in sql


def test_retention_follows_each_user_from_their_own_sign_up() -> None:
    # Weeks are offsets from ``user.created_at``, and the cohort stops
    # two weeks short of now so nobody is lost before their second week
    # is over.
    sql = _compiled(stats.new_user_retention_query(since=_SINCE))
    assert 'session_turn.created_at >= "user".created_at +' in sql
    assert 'session_turn.created_at < "user".created_at +' in sql
    assert '"user".created_at <= now() -' in sql
