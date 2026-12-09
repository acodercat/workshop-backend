"""The cross-session file listing says which files the caller has saved to
their library.

The join is the rule — whose library, which rows count — so the listing's
query is compiled and read, as ``test_library_files.py`` reads its own.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from app.api.public import session as endpoint
from app.models.session_files import SessionFileOrigin
from tests.compiled_sql import compiled_sql


class _Db:
    """Answers the count, then the page; keeps the statements."""

    def __init__(self, *rows) -> None:
        self._rows = list(rows)
        self.statements: list = []

    async def execute(self, statement):
        self.statements.append(statement)
        if len(self.statements) == 1:
            return SimpleNamespace(scalar=lambda: len(self._rows))
        return SimpleNamespace(all=lambda: self._rows)


def _row(file_key: str, library_file_id: int | None) -> SimpleNamespace:
    return SimpleNamespace(
        file_key=file_key,
        filename="报告.pdf",
        mime_type="application/pdf",
        size_bytes=10,
        kind="document",
        session_id=uuid.uuid4(),
        title="周报",
        created_at=datetime(2026, 12, 4, tzinfo=UTC),
        origin=SessionFileOrigin.DELIVERABLE,
        library_file_id=library_file_id,
    )


async def _list(db: _Db, file_key: str | None = None):
    return await endpoint.list_files(
        page=1,
        page_size=20,
        origin="all",
        kind="all",
        search=None,
        file_key=file_key,
        db=db,
        current_user=SimpleNamespace(id=7),
    )


async def test_each_file_says_whether_it_is_in_the_callers_library() -> None:
    page = await _list(_Db(_row("u/7/a.pdf", 31), _row("u/7/b.pdf", None)))

    assert [item.library_file_id for item in page.items] == [31, None]


async def test_only_the_callers_live_library_rows_count() -> None:
    # Someone else's library, or a file the caller removed from theirs, must
    # not show the file as saved: the toggle would then remove a row that is
    # not theirs to remove, or is already gone.
    db = _Db()

    await _list(db)

    listing = compiled_sql(db.statements[1])
    assert "library_file.user_id = 7" in listing
    assert "library_file.file_key = anon_1.file_key" in listing
    assert "library_file.deleted_at IS NULL" in listing


async def test_a_key_reads_that_one_file_of_the_callers() -> None:
    db = _Db()

    await _list(db, file_key="u/7/a.pdf")

    for statement in db.statements:
        sql = compiled_sql(statement)
        assert "session_files.file_key = 'u/7/a.pdf'" in sql
        assert "session.user_id = 7" in sql
