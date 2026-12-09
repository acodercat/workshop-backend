"""A user's library files (``app/services/library/files.py``).

No DB: the rules worth pinning are in the statements' predicates and in the
order ``add`` takes its steps, so the queries are compiled and the steps
around them are stubbed.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app.errors import (
    FileRetentionFailedError,
    LibraryFileNameConflictError,
    LibraryFileNotFoundError,
    LibraryFilePublishedError,
)
from app.models.library_file import LibraryFile, LibraryFileOrigin
from app.schemas.library import LibraryFileCreate
from app.services import file_storage
from app.services.library import files as library_files, glossary as glossaries
from app.services.session import files as session_files
from tests.compiled_sql import compiled_sql
from tests.db_fakes import refusal

SESSION_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


class _Db:
    """Answers ``scalar`` from a queue and ``execute`` with ``result``,
    records every statement, and fails the flush with ``refusal`` when one
    is given."""

    def __init__(
        self, *answers, result: object = None, refusal: IntegrityError | None = None
    ) -> None:
        self.answers = list(answers)
        self.result = result
        self.refusal = refusal
        self.statements: list[str] = []
        self.added: list[LibraryFile] = []
        self.steps: list[str] = []

    async def scalar(self, statement):
        self.statements.append(compiled_sql(statement))
        return self.answers.pop(0)

    async def scalars(self, statement):
        self.statements.append(compiled_sql(statement))
        return self.answers.pop(0)

    async def execute(self, statement):
        self.statements.append(compiled_sql(statement))
        return self.result

    def add(self, row: LibraryFile) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        self.steps.append("flushed")
        if self.refusal is not None:
            raise self.refusal


def _upload(
    filename: str = "report.pdf",
    *,
    meeting_id: str | None = None,
    replace: bool = False,
    keep_both: bool = False,
) -> LibraryFileCreate:
    return LibraryFileCreate(
        upload={"file_key": "documents/u/report.pdf", "filename": filename},
        meeting_id=meeting_id,
        replace=replace,
        keep_both=keep_both,
    )


class TestPrivate:
    def test_the_users_live_unpublished_files_newest_first(self) -> None:
        sql = compiled_sql(library_files.private(7))
        assert "library_file.user_id = 7" in sql
        assert "library_file.deleted_at IS NULL" in sql
        # A published file is in the public library instead.
        assert "library_file.published_at IS NULL" in sql
        assert "ORDER BY library_file.created_at DESC, library_file.id DESC" in sql
        assert "ILIKE" not in sql

    def test_a_search_matches_names_literally(self) -> None:
        sql = compiled_sql(library_files.private(7, search="q3_report"))
        # The underscore is the user's, not a wildcard: it is escaped, and
        # the clause says with what.
        assert "library_file.filename ILIKE" in sql
        assert "q3\\\\_report" in sql
        assert "ESCAPE" in sql

    def test_an_origin_and_a_kind_narrow_it(self) -> None:
        sql = compiled_sql(
            library_files.private(7, origin=LibraryFileOrigin.MEETING, kind="document")
        )
        assert "library_file.origin = 'MEETING'" in sql
        # The kind is the classifier's CASE, compared as a whole.
        assert "END = 'document'" in sql

    def test_without_them_every_origin_and_kind(self) -> None:
        sql = compiled_sql(library_files.private(7))
        assert "library_file.origin =" not in sql
        assert "END =" not in sql


class TestPublic:
    def test_everyones_published_files_with_who_published_them(self) -> None:
        sql = compiled_sql(library_files.public())
        assert "library_file.user_id =" not in sql
        assert "library_file.published_at IS NOT NULL" in sql
        assert "library_file.deleted_at IS NULL" in sql
        assert 'JOIN "user" ON "user".id = library_file.user_id' in sql
        assert "ORDER BY library_file.published_at DESC, library_file.id DESC" in sql

    def test_a_search_and_a_kind_narrow_it(self) -> None:
        sql = compiled_sql(library_files.public(search="q3", kind="document"))
        assert "library_file.filename ILIKE" in sql
        assert "END = 'document'" in sql


class TestCounts:
    async def test_live_files_by_origin(self) -> None:
        rows = [(LibraryFileOrigin.UPLOAD, 3), (LibraryFileOrigin.MEETING, 1)]
        db = _Db(result=SimpleNamespace(tuples=lambda: rows))
        assert await library_files.counts(db, 7) == {
            LibraryFileOrigin.UPLOAD: 3,
            LibraryFileOrigin.MEETING: 1,
        }
        (sql,) = db.statements
        assert "library_file.user_id = 7" in sql
        assert "library_file.deleted_at IS NULL" in sql
        assert "library_file.published_at IS NULL" in sql
        assert "GROUP BY library_file.origin" in sql


class TestGet:
    async def test_only_a_live_file_of_the_users(self) -> None:
        db = _Db(LibraryFile(id=5))
        await library_files.get(db, 7, 5)
        (sql,) = db.statements
        assert "library_file.id = 5" in sql
        assert "library_file.user_id = 7" in sql
        assert "library_file.deleted_at IS NULL" in sql

    async def test_anything_else_is_not_found(self) -> None:
        with pytest.raises(LibraryFileNotFoundError):
            await library_files.get(_Db(None), 7, 5)

    async def test_a_published_file_of_someone_elses_is_readable(self) -> None:
        db = _Db(LibraryFile(id=5))
        await library_files.get_readable(db, 7, 5)
        (sql,) = db.statements
        assert "library_file.user_id = 7 OR library_file.published_at IS NOT NULL" in sql
        assert "library_file.deleted_at IS NULL" in sql


class TestSetPublished:
    def test_publishing_stamps_it(self) -> None:
        file = LibraryFile(id=5, published_at=None)
        library_files.set_published(file, True)
        assert file.published_at is not None

    def test_publishing_again_keeps_when_it_was_first_published(self) -> None:
        when = datetime(2026, 12, 1, tzinfo=UTC)
        file = LibraryFile(id=5, published_at=when)
        library_files.set_published(file, True)
        assert file.published_at == when

    def test_taking_it_back_clears_it(self) -> None:
        file = LibraryFile(id=5, published_at=datetime(2026, 12, 1, tzinfo=UTC))
        library_files.set_published(file, False)
        assert file.published_at is None


@pytest.fixture
def steps(monkeypatch):
    """Everything ``add`` calls around its own logic, recording the order
    into the database double's ``steps``."""
    # ``scalar`` answers which file has the name: none here.
    state = SimpleNamespace(refuse_clear=False, db=_Db(None))

    async def owned(_db, *, user_id, file_keys):
        state.db.steps.append("owned")

    async def sizes(_policy, keys):
        state.db.steps.append("sized")
        return [123 for _ in keys]

    async def clear(_policy, keys):
        state.db.steps.append("cleared")
        if state.refuse_clear:
            raise FileRetentionFailedError("storage refused")

    monkeypatch.setattr(session_files, "assert_files_owned_by", owned)
    monkeypatch.setattr(file_storage, "confirmed_sizes", sizes)
    monkeypatch.setattr(file_storage, "clear_orphan_tags", clear)
    return state


class TestAdd:
    async def test_an_upload_is_checked_sized_and_written_then_kept(self, steps) -> None:
        file = await library_files.add(steps.db, 7, _upload())

        assert steps.db.steps == ["owned", "sized", "flushed", "cleared"]
        assert steps.db.added == [file]
        assert file.origin is LibraryFileOrigin.UPLOAD
        assert file.origin_session_id is None
        # OSS's size, never the client's.
        assert (file.user_id, file.size_bytes) == (7, 123)

    async def test_a_meeting_is_an_upload_listed_as_a_meeting(self, steps) -> None:
        file = await library_files.add(steps.db, 7, _upload("周会.md", meeting_id="meeting-m1"))
        assert file.origin is LibraryFileOrigin.MEETING
        assert file.origin_session_id is None
        # By Meeting's own id, as the meeting tables keep it.
        assert file.origin_meeting_id == "m1"

    async def test_a_name_the_library_has_is_a_conflict(self, steps) -> None:
        held = LibraryFile(id=4, filename="a.md", published_at=None)
        steps.db.answers = [held]
        with pytest.raises(LibraryFileNameConflictError):
            await library_files.add(steps.db, 7, _upload("a.md"))
        assert held.deleted_at is None
        assert steps.db.added == []
        # Clearing the tag cannot be taken back, so the refusal comes first.
        assert "cleared" not in steps.db.steps
        (sql,) = steps.db.statements
        assert "library_file.user_id = 7" in sql
        assert "library_file.filename = 'a.md'" in sql
        assert "library_file.deleted_at IS NULL" in sql

    async def test_the_user_may_replace_it(self, steps) -> None:
        held = LibraryFile(id=4, filename="a.md", published_at=None)
        steps.db.answers = [held]
        file = await library_files.add(steps.db, 7, _upload("a.md", replace=True))

        assert held.deleted_at is not None
        # Gone before the new file is written, for the one-name index.
        assert steps.db.steps == ["owned", "sized", "flushed", "flushed", "cleared"]
        assert steps.db.added == [file]
        assert file.published_at is None
        # The replaced file's glossary, if it was one, goes with it.
        assert (
            steps.db.statements[-1] == "DELETE FROM glossary WHERE glossary.library_file_id IN (4)"
        )

    async def test_the_user_may_keep_both(self, steps) -> None:
        # The names beside it, then which file has the one picked: none.
        steps.db.answers = [["a.md", "a (2).md"], None]
        file = await library_files.add(steps.db, 7, _upload("a.md", keep_both=True))

        assert file.filename == "a (3).md"
        assert steps.db.added == [file]
        names = steps.db.statements[0]
        assert "library_file.user_id = 7" in names
        assert "library_file.filename LIKE 'a' || '%%' ESCAPE '/'" in names
        assert "library_file.deleted_at IS NULL" in names

    def test_replacing_and_keeping_both_are_one_answer(self) -> None:
        with pytest.raises(ValidationError):
            _upload("a.md", replace=True, keep_both=True)

    async def test_a_published_file_is_never_replaced(self, steps) -> None:
        # The user does not see it among their files; others use it.
        held = LibraryFile(id=4, filename="a.md", published_at=datetime(2026, 12, 1, tzinfo=UTC))
        steps.db.answers = [held]
        with pytest.raises(LibraryFilePublishedError):
            await library_files.add(steps.db, 7, _upload("a.md", replace=True))
        assert held.deleted_at is None
        assert steps.db.added == []

    async def test_a_glossary_replaced_by_the_next_keeps_its_users(
        self, steps, monkeypatch
    ) -> None:
        async def an_export(_file):
            return object()

        async def stored(_db, _file, _parsed):
            pass

        monkeypatch.setattr(glossaries, "read", an_export)
        monkeypatch.setattr(glossaries, "store", stored)
        steps.db.answers = [LibraryFile(id=4, filename="e-Glossary.xml", published_at=None)]
        await library_files.add(steps.db, 7, _upload("e-Glossary.xml", replace=True))

        # Those who translated with the old one go on with the new one —
        # moved before the old glossary, and with it their choice, is gone.
        moved, forgotten = steps.db.statements[1:3]
        assert moved.startswith("UPDATE glossary_default SET library_file_id=")
        assert "WHERE glossary_default.library_file_id = 4" in moved
        assert forgotten == "DELETE FROM glossary WHERE glossary.library_file_id IN (4)"

    async def test_a_session_file_keeps_its_origin(self, steps, monkeypatch) -> None:
        async def bound(_db, *, user_id, session_id, file_key):
            return SimpleNamespace(
                session_id=session_id,
                file_key=file_key,
                filename=None,
                mime_type="image/png",
            )

        monkeypatch.setattr(session_files, "owned_session_file", bound)
        body = LibraryFileCreate(
            session_file={"session_id": SESSION_ID, "file_key": "outputs/s/t/0_chart.png"}
        )
        file = await library_files.add(steps.db, 7, body)

        assert file.origin is LibraryFileOrigin.SESSION_FILE
        assert file.origin_session_id == SESSION_ID
        # An older row without a filename is named from its key.
        assert file.filename == "chart.png"
        assert file.mime_type == "image/png"

    async def test_a_session_files_long_name_is_cut_to_fit(self, steps, monkeypatch) -> None:
        async def bound(db, *, user_id, session_id, file_key):
            return SimpleNamespace(
                session_id=session_id, file_key=file_key, filename="a" * 300 + ".md", mime_type=None
            )

        monkeypatch.setattr(session_files, "owned_session_file", bound)
        body = LibraryFileCreate(
            session_file={"session_id": SESSION_ID, "file_key": "outputs/s/t/0_a.md"}
        )
        file = await library_files.add(steps.db, 7, body)

        assert file.filename == "a" * 252 + ".md"

    async def test_a_save_of_the_name_that_landed_first_is_a_conflict(self, steps) -> None:
        # Clearing the tag cannot be taken back, so the index refuses first.
        steps.db.refusal = refusal("uq_library_file_user_id_filename_live")
        with pytest.raises(LibraryFileNameConflictError):
            await library_files.add(steps.db, 7, _upload())
        assert "cleared" not in steps.db.steps

    async def test_storage_refusing_to_keep_it_fails_the_save(self, steps) -> None:
        steps.refuse_clear = True
        with pytest.raises(FileRetentionFailedError):
            await library_files.add(steps.db, 7, _upload())


class TestRemove:
    async def test_the_file_and_its_glossary_go(self) -> None:
        file = LibraryFile(id=5, filename="a.md", published_at=None)
        db = _Db()
        await library_files.remove(db, file)
        assert file.deleted_at is not None
        assert db.statements == ["DELETE FROM glossary WHERE glossary.library_file_id IN (5)"]

    async def test_a_published_file_is_taken_back_first(self) -> None:
        # Others would lose it without its publisher seeing that they will.
        file = LibraryFile(id=5, filename="a.md", published_at=datetime(2026, 12, 1, tzinfo=UTC))
        with pytest.raises(LibraryFilePublishedError):
            await library_files.remove(_Db(), file)
        assert file.deleted_at is None


class TestRename:
    async def test_the_file_takes_the_name(self) -> None:
        file = LibraryFile(id=5, filename="a.md")
        await library_files.rename(_Db(), file, "b.md")
        assert file.filename == "b.md"

    async def test_a_name_without_an_extension_keeps_the_files(self) -> None:
        file = LibraryFile(id=5, filename="a.md")
        await library_files.rename(_Db(), file, "b")
        assert file.filename == "b.md"

    async def test_a_kept_extension_still_fits_the_column(self) -> None:
        file = LibraryFile(id=5, filename="a.md")
        await library_files.rename(_Db(), file, "b" * 255)
        assert file.filename == "b" * 252 + ".md"

    async def test_a_name_with_another_extension_takes_it(self) -> None:
        file = LibraryFile(id=5, filename="a.md")
        await library_files.rename(_Db(), file, "b.txt")
        assert file.filename == "b.txt"

    async def test_a_name_another_file_has_is_a_conflict(self) -> None:
        db = _Db(refusal=refusal("uq_library_file_user_id_filename_live"))
        with pytest.raises(LibraryFileNameConflictError):
            await library_files.rename(db, LibraryFile(id=5, filename="a.md"), "b.md")

    async def test_another_constraints_refusal_is_not_read_as_one(self) -> None:
        db = _Db(refusal=refusal("ck_library_file_origin_session_consistent"))
        with pytest.raises(IntegrityError):
            await library_files.rename(db, LibraryFile(id=5, filename="a.md"), "b.md")


class TestCreateBody:
    def test_only_an_upload_is_a_meeting(self) -> None:
        with pytest.raises(ValueError, match="meeting is saved as an upload"):
            LibraryFileCreate(
                session_file={"session_id": SESSION_ID, "file_key": "outputs/s/t/0_a.md"},
                meeting_id="meeting-m1",
            )

    def test_a_meeting_is_named_by_its_hosted_id(self) -> None:
        with pytest.raises(ValueError, match="should match pattern"):
            _upload("周会.md", meeting_id="m1")
