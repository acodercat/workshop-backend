"""A team's library against Postgres: who may open, reference and change a
team file, and that it stays apart from its uploader's own library.

Readability is a subquery over live memberships and the name rule is a pair
of partial unique indexes, which a fake cannot check, so these run against
a scratch database (``RUN_DB_TESTS=1``). Storage is stubbed.
"""

import secrets
from collections.abc import AsyncIterator, Callable

import pytest

from app.api.public import (
    library as library_endpoint,
    team as team_endpoint,
    team_files as endpoint,
)
from app.database import AsyncSessionLocal
from app.errors import (
    FileNotOwnedError,
    GlossaryInvalidError,
    LibraryFileNameConflictError,
    LibraryFileNotFoundError,
    TeamPermissionError,
)
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.team_member import TeamRole
from app.models.user import User
from app.schemas.file import FileRef
from app.schemas.library import LibraryFileRename, LibraryFileSave
from app.schemas.team import TeamArchive, TeamCreate, TeamMembersAdd, TeamMemberUpdate
from app.services import file_storage
from app.services.library import files as library_files
from app.services.session.enqueue import bind_session_files
from app.services.session.files import assert_files_owned_by, owned_session_file
from tests.conftest import requires_database

pytestmark = requires_database

_RUN = secrets.token_hex(4)


@pytest.fixture(autouse=True)
def _storage(monkeypatch) -> None:
    async def sizes(policy, keys):
        return [1] * len(keys)

    async def retain(policy, keys):
        return None

    monkeypatch.setattr(file_storage, "confirmed_sizes", sizes)
    monkeypatch.setattr(file_storage, "retain", retain)


@pytest.fixture
async def make_user() -> AsyncIterator[Callable[..., object]]:
    """Throwaway users; their teams, memberships and files cascade away."""
    made: list[int] = []

    async def make(**fields: object) -> User:
        # Every account here may start teams: the switch itself is tested in
        # test_team.py.
        fields.setdefault("can_create_teams", True)
        async with AsyncSessionLocal() as db:
            name = f"teamlib-{_RUN}-{secrets.token_hex(3)}"
            user = User(name=name, username=name, email=f"{name}@example.com", **fields)
            db.add(user)
            await db.commit()
            made.append(user.id)
            return user

    yield make
    async with AsyncSessionLocal() as db:
        for user_id in made:
            await db.delete(await db.get(User, user_id))
        await db.commit()


def _upload(name: str = "plan.pdf", **fields: bool) -> LibraryFileSave:
    key = f"uploads/{_RUN}/{secrets.token_hex(6)}/{name}"
    return LibraryFileSave(upload=FileRef(file_key=key, filename=name), **fields)


async def _team(owner: User, *members: User):
    async with AsyncSessionLocal() as db:
        team = await team_endpoint.create_team.__wrapped__(
            request=None, body=TeamCreate(name="Policy"), db=db, current_user=owner
        )
    for member in members:
        async with AsyncSessionLocal() as db:
            await team_endpoint.add_team_members.__wrapped__(
                request=None,
                team_id=team.id,
                body=TeamMembersAdd(emails=[member.email]),
                db=db,
                current_user=owner,
            )
    return team.id


async def _add(team_id, user: User, body: LibraryFileSave):
    async with AsyncSessionLocal() as db:
        return await endpoint.add_team_file.__wrapped__(
            request=None, team_id=team_id, body=body, db=db, current_user=user
        )


async def _readable(user: User, file_id: int):
    async with AsyncSessionLocal() as db:
        return await library_files.get_readable(db, user.id, file_id)


async def _reference(user: User, file_key: str) -> None:
    async with AsyncSessionLocal() as db:
        await assert_files_owned_by(db, user_id=user.id, file_keys=[file_key])


async def test_members_open_and_reference_a_team_file_and_no_one_else(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    stranger = await make_user()
    team_id = await _team(owner, ann)
    added = await _add(team_id, owner, _upload())

    assert added.mine and added.uploader == owner.name
    assert (await _readable(ann, added.id)).team_id == team_id
    await _reference(ann, added.file_key)
    with pytest.raises(LibraryFileNotFoundError):
        await _readable(stranger, added.id)
    with pytest.raises(FileNotOwnedError):
        await _reference(stranger, added.file_key)


async def test_a_team_file_is_not_in_its_uploaders_own_library(make_user) -> None:
    owner = await make_user()
    team_id = await _team(owner)
    added = await _add(team_id, owner, _upload("same.pdf"))

    async with AsyncSessionLocal() as db:
        own = (await db.scalars(library_files.private(owner.id))).all()
        assert added.id not in [file.id for file in own]
        # Its own namespace: the same name is free in the uploader's library…
        mine = await library_files.add(db, owner.id, _upload("same.pdf"))
        await db.commit()
        # …and the library's change path does not reach the team file.
        with pytest.raises(LibraryFileNotFoundError):
            await library_files.get(db, owner.id, added.id)
    assert mine.team_id is None


async def test_a_taken_name_is_refused_and_only_its_editor_replaces_it(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)
    await _add(team_id, owner, _upload("brief.docx"))

    with pytest.raises(LibraryFileNameConflictError):
        await _add(team_id, ann, _upload("brief.docx"))
    with pytest.raises(TeamPermissionError):
        await _add(team_id, ann, _upload("brief.docx", replace=True))
    kept = await _add(team_id, ann, _upload("brief.docx", keep_both=True))
    assert kept.filename == "brief (2).docx"


async def test_whoever_added_a_file_or_an_admin_changes_it(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    bob = await make_user()
    team_id = await _team(owner, ann, bob)
    added = await _add(team_id, ann, _upload("notes.md"))

    async with AsyncSessionLocal() as db:
        with pytest.raises(TeamPermissionError):
            await endpoint.delete_team_file.__wrapped__(
                request=None, team_id=team_id, file_id=added.id, db=db, current_user=bob
            )
    async with AsyncSessionLocal() as db:
        renamed = await endpoint.rename_team_file.__wrapped__(
            request=None,
            team_id=team_id,
            file_id=added.id,
            body=LibraryFileRename(filename="minutes"),
            db=db,
            current_user=ann,
        )
    assert renamed.filename == "minutes.md" and renamed.uploader == ann.name
    async with AsyncSessionLocal() as db:
        await team_endpoint.update_team_member.__wrapped__(
            request=None,
            team_id=team_id,
            user_id=bob.id,
            body=TeamMemberUpdate(role=TeamRole.ADMIN),
            db=db,
            current_user=owner,
        )
    async with AsyncSessionLocal() as db:
        await endpoint.delete_team_file.__wrapped__(
            request=None, team_id=team_id, file_id=added.id, db=db, current_user=bob
        )
    with pytest.raises(LibraryFileNotFoundError):
        await _readable(ann, added.id)


async def test_leaving_or_deleting_the_team_ends_access(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    team_id = await _team(owner, ann)
    added = await _add(team_id, ann, _upload())

    async with AsyncSessionLocal() as db:
        await team_endpoint.remove_team_member.__wrapped__(
            request=None, team_id=team_id, user_id=ann.id, db=db, current_user=ann
        )
    # What they added stays the team's, and is no longer theirs to open.
    with pytest.raises(LibraryFileNotFoundError):
        await _readable(ann, added.id)
    assert (await _readable(owner, added.id)).id == added.id
    with pytest.raises(FileNotOwnedError):
        await _reference(ann, added.file_key)

    async with AsyncSessionLocal() as db:
        await team_endpoint.delete_team.__wrapped__(
            request=None, team_id=team_id, db=db, current_user=owner
        )
    with pytest.raises(LibraryFileNotFoundError):
        await _readable(owner, added.id)
    with pytest.raises(FileNotOwnedError):
        await _reference(owner, added.file_key)


async def _preview(user: User, file_id: int):
    async with AsyncSessionLocal() as db:
        return await library_endpoint.get_team_file_text.__wrapped__(
            request=None, file_id=file_id, db=db, current_user=user
        )


async def test_team_text_tracks_current_membership_and_revision(make_user, monkeypatch):
    owner, member, outsider = await make_user(), await make_user(), await make_user()
    team = await _team(owner, member)
    old = await _add(team, owner, _upload("summary.md"))
    reads = []

    def download(policy, key):
        reads.append(key)
        return b"old" if key == old.file_key else b"new"

    monkeypatch.setattr(file_storage, "download", download)
    with pytest.raises(LibraryFileNotFoundError):
        await _preview(outsider, old.id)
    assert (await _preview(member, old.id)).text == "old"
    new = await _add(team, owner, _upload("summary.md", replace=True))
    with pytest.raises(LibraryFileNotFoundError):
        await _preview(member, old.id)
    assert (await _preview(owner, new.id)).text == "new"
    async with AsyncSessionLocal() as db:
        await team_endpoint.set_team_archive.__wrapped__(
            request=None, team_id=team, body=TeamArchive(archived=True), db=db, current_user=owner
        )
    with pytest.raises(LibraryFileNotFoundError):
        await _preview(member, new.id)
    assert reads == [old.file_key, new.file_key]


async def test_team_xml_checks_exports_before_replacing_and_keeps_other_xml(make_user, monkeypatch):
    owner = await make_user()
    team = await _team(owner)
    data = b"<ordinary>ok</ordinary>"
    monkeypatch.setattr(file_storage, "download", lambda *_: data)
    original = await _add(team, owner, _upload("terms.XML"))
    assert (await _preview(owner, original.id)).text == "<ordinary>ok</ordinary>"
    data = b'<GlossaryInterface NumOfCategory="1"></GlossaryInterface>'
    with pytest.raises(GlossaryInvalidError):
        await _add(team, owner, _upload("terms.XML", replace=True))
    assert (await _readable(owner, original.id)).file_key == original.file_key
    data = (
        '<GlossaryInterface NumOfCategory="1">'
        '<Category CatCode="W" CatName="Water" ChiName="水務" NumOfGlossary="1">'
        '<Glossary Chi="水壩" Eng="dam"/></Category></GlossaryInterface>'
    ).encode()
    replaced = await _add(team, owner, _upload("terms.XML", replace=True))
    assert replaced.id != original.id and not replaced.is_glossary
    assert (await _preview(owner, replaced.id)).text == "dam — 水壩"


async def test_old_attachment_stays_readable_but_does_not_grant_a_new_reference(make_user):
    owner, member = await make_user(), await make_user()
    team = await _team(owner, member)
    original = await _add(team, owner, _upload())
    ref = FileRef(team_file_id=original.id, filename=original.filename, file_key=original.file_key)
    async with AsyncSessionLocal() as db:
        session = Session(
            user_id=member.id,
            model_id="m",
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            status=SessionStatus.COMPLETE,
        )
        db.add(session)
        await db.flush()
        assert await bind_session_files(
            db, session_id=session.id, user_id=member.id, files=[ref]
        ) == [original.file_key]
        await db.commit()
    replaced = await _add(team, owner, _upload(replace=True))
    async with AsyncSessionLocal() as db:
        history = await owned_session_file(
            db, user_id=member.id, session_id=session.id, file_key=ref.file_key
        )
        assert history.filename == ref.filename
        for stale in (ref, ref.model_copy(update={"team_file_id": replaced.id})):
            with pytest.raises(LibraryFileNotFoundError):
                await bind_session_files(
                    db, session_id=session.id, user_id=member.id, files=[stale]
                )
        with pytest.raises(FileNotOwnedError):
            await bind_session_files(
                db,
                session_id=session.id,
                user_id=member.id,
                files=[ref.model_copy(update={"team_file_id": None})],
            )
    await _reference(member, replaced.file_key)


async def test_independent_personal_original_is_not_lost_with_team_copy(make_user):
    owner = await make_user()
    team = await _team(owner)
    source = _upload()
    async with AsyncSessionLocal() as db:
        personal = await library_files.add(db, owner.id, source)
        await db.commit()
    copy = await _add(team, owner, source)
    async with AsyncSessionLocal() as db:
        await endpoint.delete_team_file.__wrapped__(
            request=None, team_id=team, file_id=copy.id, db=db, current_user=owner
        )
    assert personal.file_key == copy.file_key
    await _reference(owner, personal.file_key)
    async with AsyncSessionLocal() as db:
        with pytest.raises(LibraryFileNotFoundError):
            await library_files.add(
                db,
                owner.id,
                LibraryFileSave(
                    upload=FileRef(
                        team_file_id=copy.id, filename=copy.filename, file_key=personal.file_key
                    )
                ),
            )


async def _listed(user: User, team_id=None) -> list[tuple[int, str]]:
    async with AsyncSessionLocal() as db:
        page = await library_endpoint.list_team_library_files(
            page=1, page_size=100, team_id=team_id, search=None, kind=None, db=db, current_user=user
        )
    return [(item.id, item.team_name) for item in page.items]


async def test_the_list_holds_the_callers_teams_and_one_on_request(make_user) -> None:
    owner = await make_user()
    ann = await make_user()
    stranger = await make_user()
    first = await _team(owner, ann)
    second = await _team(owner)
    shared = await _add(first, ann, _upload("a.pdf"))
    own = await _add(second, owner, _upload("b.pdf"))

    assert {file_id for file_id, _ in await _listed(owner)} == {shared.id, own.id}
    assert [file_id for file_id, _ in await _listed(owner, first)] == [shared.id]
    assert [file_id for file_id, _ in await _listed(ann)] == [shared.id]
    assert await _listed(stranger) == []
    assert await _listed(stranger, first) == []
