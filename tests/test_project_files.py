"""A project's files (``app/services/project/files.py``).

No DB: the rules worth pinning are in the statements' predicates and in the
order ``add`` takes its steps, so the queries are compiled and the steps
around them are stubbed.
"""

import uuid
from types import SimpleNamespace

import pytest

from app.errors import (
    ProjectFileLimitError,
    ProjectFileNameConflictError,
)
from app.models.project import Project
from app.models.project_file import ProjectFile, ProjectFileOrigin
from app.schemas.project import ProjectFileSource
from app.services import file_storage
from app.services.library import files as library_files
from app.services.project import files as project_files
from app.services.session import files as session_files
from tests.compiled_sql import compiled_sql

PROJECT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
SESSION_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
# A member adding a file to a project someone else created.
ADDER = 9


class _Db:
    """Answers ``scalar`` from a queue and records every statement."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.statements: list[str] = []
        self.added: list[ProjectFile] = []

    async def scalar(self, statement):
        self.statements.append(compiled_sql(statement))
        return self.answers.pop(0)

    async def scalars(self, statement):
        self.statements.append(compiled_sql(statement))
        return self.answers.pop(0)

    async def execute(self, statement):
        self.statements.append(compiled_sql(statement))

    def add(self, row: ProjectFile) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


def _project() -> Project:
    return Project(id=PROJECT_ID, user_id=7)


def _upload(filename: str = "report.pdf", **resolution) -> ProjectFileSource:
    return ProjectFileSource(
        upload={"file_key": "documents/u/report.pdf", "filename": filename}, **resolution
    )


class TestLatest:
    def test_each_live_names_highest_version(self) -> None:
        sql = compiled_sql(project_files.latest(PROJECT_ID))
        assert "DISTINCT ON (project_file.filename)" in sql
        assert "ORDER BY project_file.filename, project_file.version DESC" in sql
        assert "project_file.deleted_at IS NULL" in sql


class TestCurrent:
    async def test_the_names_highest_live_version(self) -> None:
        db = _Db(None)
        assert await project_files._current(db, PROJECT_ID, "a.md") is None
        (sql,) = db.statements
        assert "project_file.filename = 'a.md'" in sql
        assert "project_file.deleted_at IS NULL" in sql
        assert "ORDER BY project_file.version DESC" in sql


class TestNextVersion:
    async def test_numbers_on_from_the_highest_ever_written(self) -> None:
        db = _Db(3)
        assert await project_files._next_version(db, PROJECT_ID, "a.md") == 4
        # Deleted versions included, so the unique constraint never collides.
        assert "deleted_at" not in db.statements[0]

    async def test_a_new_name_starts_at_one(self) -> None:
        assert await project_files._next_version(_Db(None), PROJECT_ID, "a.md") == 1


class TestHeadroom:
    async def test_a_new_version_is_never_refused(self) -> None:
        db = _Db(True)
        await project_files._assert_headroom(db, PROJECT_ID, "a.md")
        assert len(db.statements) == 1

    async def test_a_new_name_at_the_cap_is_refused(self) -> None:
        with pytest.raises(ProjectFileLimitError):
            await project_files._assert_headroom(
                _Db(False, project_files._MAX_FILES_PER_PROJECT), PROJECT_ID, "a.md"
            )

    async def test_a_new_name_below_the_cap_passes(self) -> None:
        await project_files._assert_headroom(
            _Db(False, project_files._MAX_FILES_PER_PROJECT - 1), PROJECT_ID, "a.md"
        )


class TestRemove:
    async def test_every_live_version_of_the_name_goes(self) -> None:
        db = _Db()
        file = ProjectFile(id=5, project_id=PROJECT_ID, filename="a.md")
        await project_files.remove(db, _project(), file)
        (sql,) = db.statements
        assert "UPDATE project_file SET deleted_at=now()" in sql
        assert "project_file.filename = 'a.md'" in sql
        assert "project_file.id" not in sql


@pytest.fixture
def steps(monkeypatch):
    """Everything ``add`` calls around its own logic, recording the order."""
    order: list[str] = []
    state = SimpleNamespace(order=order, at_cap=False, current=None)

    async def owned(_db, *, user_id, file_keys):
        order.append("owned")

    async def headroom(_db, _project_id, _filename):
        order.append("headroom")
        if state.at_cap:
            raise ProjectFileLimitError(project_files._MAX_FILES_PER_PROJECT)

    async def sizes(_policy, keys):
        order.append("sized")
        return [123 for _ in keys]

    async def retained(_policy, keys):
        order.append("retained")

    async def next_version(_db, _project_id, _filename):
        return 2

    async def current(_db, _project_id, _filename):
        return state.current

    monkeypatch.setattr(session_files, "assert_files_owned_by", owned)
    monkeypatch.setattr(project_files, "_assert_headroom", headroom)
    monkeypatch.setattr(file_storage, "confirmed_sizes", sizes)
    monkeypatch.setattr(file_storage, "retain", retained)
    monkeypatch.setattr(project_files, "_next_version", next_version)
    monkeypatch.setattr(project_files, "_current", current)
    return state


class TestAdd:
    async def test_an_upload_is_checked_and_sized_then_stored(self, steps) -> None:
        db = _Db()
        file, added = await project_files.add(db, _project(), _upload(), user_id=ADDER)

        assert steps.order == ["owned", "headroom", "sized", "retained"]
        assert added
        assert db.added == [file]
        assert file.origin is ProjectFileOrigin.UPLOAD
        assert file.origin_session_id is None
        # The member who added it, not the project's creator: the quota and
        # the key's ownership are theirs.
        assert (file.project_id, file.user_id) == (PROJECT_ID, ADDER)
        # Storage's size, never the client's.
        assert (file.size_bytes, file.version) == (123, 2)

    async def test_the_same_file_again_is_the_version_it_is(self, steps) -> None:
        steps.current = ProjectFile(id=5, file_key="documents/u/report.pdf", version=1)
        db = _Db()
        file, added = await project_files.add(db, _project(), _upload(), user_id=ADDER)

        assert (file, added) == (steps.current, False)
        # Neither counted against the cap nor stored again.
        assert steps.order == ["owned"]
        assert db.added == []

    @pytest.mark.parametrize("resolution", [{}, {"replace_file_id": 4}])
    async def test_conflict_requires_the_current_row(self, steps, resolution) -> None:
        steps.current = ProjectFile(id=5, file_key="documents/u/old.pdf", version=1)
        db = _Db(["report.pdf", "report (1).pdf"])
        with pytest.raises(ProjectFileNameConflictError) as err:
            await project_files.add(db, _project(), _upload(**resolution), user_id=ADDER)
        assert err.value.details == {
            "filename": "report.pdf",
            "current_file_id": 5,
            "suggested_filename": "report (2).pdf",
        }
        assert "project_file.deleted_at IS NULL" in db.statements[0]
        assert steps.order == ["owned"]
        assert db.added == []

    @pytest.mark.parametrize("resolution", [{"replace_file_id": 5}, {"keep_both": True}])
    async def test_a_name_freed_meanwhile_takes_the_file_as_named(self, steps, resolution) -> None:
        db = _Db()
        file, added = await project_files.add(db, _project(), _upload(**resolution), user_id=ADDER)
        assert added
        assert file.filename == "report.pdf"
        assert db.added == [file]

    async def test_confirmed_replacement_creates_the_next_version(self, steps) -> None:
        steps.current = ProjectFile(id=5, file_key="documents/u/old.pdf", version=1)
        db = _Db()
        file, added = await project_files.add(
            db, _project(), _upload(replace_file_id=5), user_id=ADDER
        )
        assert added
        assert db.added == [file]
        assert (file.filename, file.version) == ("report.pdf", 2)

    @pytest.mark.parametrize(
        ("name", "numbered"),
        [("report.pdf", "report (1).pdf"), ("report", "report (1)")],
    )
    async def test_keep_both_saves_under_a_new_name(self, steps, name, numbered) -> None:
        steps.current = ProjectFile(id=5, file_key="documents/u/old.pdf", version=1)
        db = _Db([name])
        file, added = await project_files.add(
            db, _project(), _upload(name, keep_both=True), user_id=ADDER
        )
        assert added
        assert db.added == [file]
        assert file.filename == numbered

    async def test_a_full_project_refuses_before_sizing(self, steps) -> None:
        steps.at_cap = True
        db = _Db()
        with pytest.raises(ProjectFileLimitError):
            await project_files.add(db, _project(), _upload(), user_id=ADDER)
        assert "sized" not in steps.order
        assert db.added == []

    async def test_a_session_file_keeps_its_origin(self, steps, monkeypatch) -> None:
        async def bound(_db, *, user_id, session_id, file_key):
            return SimpleNamespace(
                session_id=session_id,
                file_key=file_key,
                filename=None,
                mime_type="image/png",
            )

        monkeypatch.setattr(session_files, "owned_session_file", bound)
        body = ProjectFileSource(
            session_file={"session_id": SESSION_ID, "file_key": "outputs/s/t/0_chart.png"}
        )
        file, _ = await project_files.add(_Db(), _project(), body, user_id=ADDER)

        assert file.origin is ProjectFileOrigin.SESSION_FILE
        assert file.origin_session_id == SESSION_ID
        # An older row without a filename is named from its key.
        assert file.filename == "chart.png"
        assert file.mime_type == "image/png"

    async def test_a_library_file_is_one_the_adder_may_open(self, steps, monkeypatch) -> None:
        opened: list[tuple[int, int]] = []

        async def readable(_db, user_id, file_id):
            opened.append((user_id, file_id))
            return SimpleNamespace(
                id=file_id, file_key="documents/u/brief.md", filename="brief.md", mime_type=None
            )

        monkeypatch.setattr(library_files, "get_readable", readable)
        body = ProjectFileSource(library_file={"id": 31})
        file, _ = await project_files.add(_Db(), _project(), body, user_id=ADDER)

        assert opened == [(ADDER, 31)]
        assert file.origin is ProjectFileOrigin.LIBRARY
        assert (file.origin_library_file_id, file.origin_session_id) == (31, None)
        assert file.filename == "brief.md"

    async def test_numbering_a_library_file_keeps_its_source_unchanged(self, steps, monkeypatch):
        source = SimpleNamespace(
            id=31, file_key="documents/u/brief.md", filename="brief.md", mime_type=None
        )

        async def readable(*args):
            return source

        monkeypatch.setattr(library_files, "get_readable", readable)
        steps.current = ProjectFile(id=5, file_key="documents/u/old.md", version=1)
        body = ProjectFileSource(library_file={"id": 31}, keep_both=True)
        file, _ = await project_files.add(_Db(["brief.md"]), _project(), body, user_id=ADDER)

        assert file.filename == "brief (1).md"
        assert (file.origin_library_file_id, file.file_key) == (source.id, source.file_key)
        assert source.filename == "brief.md"


class TestSource:
    @pytest.mark.parametrize(
        "body",
        [
            {},
            {
                "upload": {"file_key": "k", "filename": "a.md"},
                "library_file": {"id": 1},
            },
        ],
    )
    def test_exactly_one_source(self, body: dict) -> None:
        with pytest.raises(ValueError):
            ProjectFileSource(**body)

    def test_only_one_conflict_resolution(self) -> None:
        with pytest.raises(ValueError, match="Choose either keep_both or replace_file_id"):
            _upload(keep_both=True, replace_file_id=5)
