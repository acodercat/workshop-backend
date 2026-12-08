"""The conversation a meeting's Q&A tab continues."""

import uuid

from sqlalchemy.dialects import postgresql

from app.models.message import MessageRole
from app.services.meeting import conversation

SESSION_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class _Db:
    def __init__(self, answer: uuid.UUID | None) -> None:
        self.answer = answer
        self.statements: list[str] = []

    async def scalar(self, statement):
        # The JSONB reference cannot be inlined; it is checked as a parameter.
        compiled = statement.compile(dialect=postgresql.dialect())
        self.statements.append(str(compiled))
        self.params = compiled.params
        return self.answer


async def test_the_users_newest_live_conversation_about_the_meeting() -> None:
    db = _Db(SESSION_ID)
    assert await conversation.latest(db, 7, "meeting-42") == SESSION_ID
    (sql,) = db.statements
    assert "session.user_id = %(user_id_1)s" in sql
    assert "session.deleted_at IS NULL" in sql
    assert "ORDER BY message.created_at DESC" in sql
    # The meeting is matched on the message's own reference to it.
    assert "message.blocks @> %(blocks_1)s" in sql
    assert db.params["blocks_1"] == [{"meetings": [{"id": "meeting-42"}]}]
    assert (db.params["user_id_1"], db.params["role_1"]) == (7, MessageRole.USER)


async def test_none_before_the_first_question() -> None:
    assert await conversation.latest(_Db(None), 7, "meeting-42") is None
