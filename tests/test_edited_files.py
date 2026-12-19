from uuid import uuid4

import pytest

from app.errors import FileNotEditableError, FileNotOwnedError, FileNotUploadedError
from app.models.session_files import SessionFile, SessionFileOrigin
from app.schemas.session import EditedFileCreate, EditedFileUploadUrlRequest, FileRef
from app.services import file_storage
from app.services.session import edited_files

SESSION_ID = uuid4()


class _Db:
    """Answers ``save``'s one query, for the copy's key in this session."""

    def __init__(self, bound: SessionFile | None = None) -> None:
        self.bound = bound
        self.added: list[SessionFile] = []

    async def scalar(self, _statement):
        return self.bound

    def add(self, row) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        pass


def _row(file_key: str, origin: SessionFileOrigin, edited_from: str | None = None):
    return SessionFile(
        session_id=SESSION_ID,
        user_id=7,
        file_key=file_key,
        origin=origin,
        filename=file_key.rsplit("/", 1)[-1],
        edited_from=edited_from,
    )


@pytest.fixture
def storage(monkeypatch):
    """The session's files by key, the keys others hold, the objects in
    storage by size, and the keys taken off the orphan rule."""
    state = {"files": {}, "foreign": set(), "sizes": {}, "retained": []}

    async def _owned_session_file(_db, *, user_id, session_id, file_key):
        return state["files"][file_key]

    async def _assert_owned(_db, *, user_id, file_keys):
        for key in file_keys:
            if key in state["foreign"]:
                raise FileNotOwnedError(key)

    def _head_size(_policy, file_key):
        if file_key not in state["sizes"]:
            raise file_storage.FileObjectNotFoundError(file_key)
        return state["sizes"][file_key]

    async def _retain(_policy, file_keys):
        state["retained"].extend(file_keys)

    monkeypatch.setattr(edited_files, "owned_session_file", _owned_session_file)
    monkeypatch.setattr(edited_files, "assert_files_owned_by", _assert_owned)
    monkeypatch.setattr(file_storage, "head_size", _head_size)
    monkeypatch.setattr(file_storage, "retain", _retain)
    state["files"]["outputs/deck.pptx"] = _row("outputs/deck.pptx", SessionFileOrigin.DELIVERABLE)
    state["sizes"]["session-files/copy.pptx"] = 2048
    return state


def _body(source: str, copy: str = "session-files/copy.pptx") -> EditedFileCreate:
    # The declared size is the client's and is never stored.
    upload = FileRef(file_key=copy, filename="deck (edited).pptx", size_bytes=1)
    return EditedFileCreate(source_file_key=source, upload=upload)


async def _save(db: _Db, body: EditedFileCreate) -> SessionFile:
    return await edited_files.save(db, user_id=7, session_id=SESSION_ID, body=body)  # type: ignore[arg-type]


async def test_a_copy_of_a_deliverable_is_a_new_upload_under_it(storage) -> None:
    db = _Db()

    copy = await _save(db, _body("outputs/deck.pptx"))

    assert db.added == [copy]
    assert copy.origin == SessionFileOrigin.UPLOAD
    assert copy.edited_from == "outputs/deck.pptx"
    assert copy.filename == "deck (edited).pptx"
    # What storage holds, not what the client declared.
    assert copy.size_bytes == 2048
    assert storage["retained"] == ["session-files/copy.pptx"]


async def test_a_copy_of_a_copy_is_filed_under_the_original(storage) -> None:
    storage["files"]["session-files/first.pptx"] = _row(
        "session-files/first.pptx", SessionFileOrigin.UPLOAD, edited_from="outputs/deck.pptx"
    )

    copy = await _save(_Db(), _body("session-files/first.pptx"))

    assert copy.edited_from == "outputs/deck.pptx"


async def test_an_attachment_cannot_be_edited(storage) -> None:
    storage["files"]["session-files/brief.docx"] = _row(
        "session-files/brief.docx", SessionFileOrigin.UPLOAD
    )
    db = _Db()

    with pytest.raises(FileNotEditableError):
        await _save(db, _body("session-files/brief.docx"))
    assert db.added == []


async def test_saving_a_copy_again_keeps_its_row_at_its_new_size(storage) -> None:
    earlier = _row(
        "session-files/copy.pptx", SessionFileOrigin.UPLOAD, edited_from="outputs/deck.pptx"
    )
    earlier.size_bytes = 1024
    storage["files"][earlier.file_key] = earlier
    db = _Db(bound=earlier)

    saved = await _save(db, _body("session-files/copy.pptx"))

    assert saved is earlier
    assert saved.size_bytes == 2048
    assert db.added == []
    assert storage["retained"] == []


async def test_only_an_edited_copy_is_written_over(storage, monkeypatch) -> None:
    storage["files"]["session-files/copy.pptx"] = _row(
        "session-files/copy.pptx", SessionFileOrigin.UPLOAD, edited_from="outputs/deck.pptx"
    )
    minted = []
    monkeypatch.setattr(
        file_storage,
        "generate_overwrite_url",
        lambda file_key, size_bytes, policy: minted.append(file_key),
    )

    async def _overwrite(file_key: str):
        body = EditedFileUploadUrlRequest(file_key=file_key, size_bytes=10)
        return await edited_files.overwrite_url(
            _Db(),  # type: ignore[arg-type]
            user_id=7,
            session_id=SESSION_ID,
            body=body,
        )

    await _overwrite("session-files/copy.pptx")
    with pytest.raises(FileNotEditableError):
        await _overwrite("outputs/deck.pptx")
    assert minted == ["session-files/copy.pptx"]


async def test_a_copy_that_is_already_another_file_is_refused(storage) -> None:
    db = _Db(bound=_row("session-files/copy.pptx", SessionFileOrigin.UPLOAD))

    with pytest.raises(FileNotEditableError):
        await _save(db, _body("outputs/deck.pptx"))
    assert db.added == []


async def test_an_upload_that_never_arrived_is_refused_and_not_kept(storage) -> None:
    db = _Db()

    with pytest.raises(FileNotUploadedError):
        await _save(db, _body("outputs/deck.pptx", copy="session-files/missing.pptx"))
    assert db.added == []
    assert storage["retained"] == []


async def test_an_upload_someone_else_holds_is_refused(storage) -> None:
    storage["foreign"].add("session-files/copy.pptx")
    db = _Db()

    with pytest.raises(FileNotOwnedError):
        await _save(db, _body("outputs/deck.pptx"))
    assert db.added == []
