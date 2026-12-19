"""Registration-level tests for skill uploads — DB and storage are mocked,
so these exercise ``register_skill_bundle``'s dispatch/normalization
without touching Postgres or object storage. Bundle *parsing* itself is
covered by ``test_skill_bundle.py``.
"""

import io
import uuid
import zipfile
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.errors import FileNotOwnedError, FileNotUploadedError, SkillBundleTooLargeError
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.schemas.file import SessionFileRef
from app.services import skill_registration
from app.services.file_storage import FileObjectNotFoundError


def _skill_zip(
    name: str = "renamed", *, icon: str | None = None, sort_order: int | None = None
) -> bytes:
    fields = {"icon": icon, "sort_order": sort_order}
    lines = "".join(f"  {key}: {value}\n" for key, value in fields.items() if value is not None)
    metadata = f"metadata:\n{lines}" if lines else ""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", f"---\nname: {name}\n{metadata}---\nbody")
    return buf.getvalue()


def _user_db() -> MagicMock:
    db = MagicMock()
    db.scalar = AsyncMock(return_value=0)  # under the per-user quota
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


async def test_dot_skill_upload_parsed_as_zip_and_stored_as_zip(monkeypatch):
    """A ``.skill`` file is a renamed zip: it must be accepted, parsed via
    the zip path, and stored under a ``.zip`` key — the worker's staging
    dispatches on the ``.zip`` suffix, so a ``.skill`` key would break it."""
    captured: dict[str, str] = {}
    monkeypatch.setattr(
        skill_registration.file_storage,
        "upload",
        lambda policy, key, data: captured.update(key=key),
    )

    skill = await skill_registration.register_skill_bundle(
        _user_db(), user_id=1, filename="My-Skill.skill", data=_skill_zip("renamed")
    )

    assert skill.name == "renamed"  # parsed via the zip path, not as bare md
    assert captured["key"].endswith("/renamed.zip")  # canonicalized to .zip


async def test_a_bundle_names_its_skills_icon(monkeypatch):
    monkeypatch.setattr(skill_registration.file_storage, "upload", lambda policy, key, data: None)

    skill = await skill_registration.register_skill_bundle(
        _user_db(), user_id=1, filename="probe.zip", data=_skill_zip("probe", icon="telescope")
    )

    assert skill.icon == "telescope"


async def test_replace_ships_a_new_version_of_the_same_named_skill(monkeypatch):
    monkeypatch.setattr(skill_registration.file_storage, "upload", lambda policy, key, data: None)
    release = AsyncMock()
    monkeypatch.setattr(skill_registration, "release_bundle", release)
    existing = Skill(
        id=5,
        user_id=1,
        origin=SkillOrigin.CUSTOM,
        name="probe",
        display_name="Old",
        bundle_key="user_skills/1/old/probe.zip",
        status=SkillStatus.PUBLISHED,
    )
    db = _user_db()
    db.scalar = AsyncMock(return_value=existing)  # the lookup; no quota check follows

    skill = await skill_registration.register_skill_bundle(
        db, user_id=1, filename="probe.skill", data=_skill_zip("probe"), replace=True
    )

    assert skill is existing  # updated in place: id and toggle carry over
    assert skill.display_name == "probe"  # the listing is read from the new SKILL.md
    assert skill.bundle_key != "user_skills/1/old/probe.zip"
    db.scalar.assert_awaited_once()
    release.assert_awaited_once_with(db, "user_skills/1/old/probe.zip")


async def test_replace_with_no_skill_of_that_name_registers_one(monkeypatch):
    monkeypatch.setattr(skill_registration.file_storage, "upload", lambda policy, key, data: None)
    release = AsyncMock()
    monkeypatch.setattr(skill_registration, "release_bundle", release)
    db = _user_db()
    db.scalar = AsyncMock(side_effect=[None, 0])  # no such skill, then under the quota

    skill = await skill_registration.register_skill_bundle(
        db, user_id=1, filename="probe.zip", data=_skill_zip("probe"), replace=True
    )

    db.add.assert_called_once_with(skill)
    release.assert_not_awaited()


def _stub_session_file(monkeypatch, *, size: int) -> MagicMock:
    bound = MagicMock(file_key="session-files/9/abc/probe.skill", filename="probe.skill")
    monkeypatch.setattr(skill_registration, "owned_session_file", AsyncMock(return_value=bound))
    monkeypatch.setattr(skill_registration, "assert_files_owned_by", AsyncMock())
    monkeypatch.setattr(skill_registration.file_storage, "head_size", lambda policy, key: size)
    monkeypatch.setattr(
        skill_registration.file_storage,
        "download",
        lambda policy, key, max_bytes: _skill_zip("probe"),
    )
    monkeypatch.setattr(skill_registration.file_storage, "upload", lambda policy, key, data: None)
    return _user_db()


async def test_a_session_file_becomes_an_enabled_skill(monkeypatch):
    db = _stub_session_file(monkeypatch, size=100)
    set_enabled = AsyncMock()
    monkeypatch.setattr(skill_registration.skill_enablement, "set_enabled", set_enabled)

    skill = await skill_registration.register_skill_from_session_file(
        db,
        user_id=1,
        session_file=SessionFileRef(
            session_id=uuid.uuid4(), file_key="session-files/9/abc/probe.skill"
        ),
    )

    assert skill.name == "probe"
    set_enabled.assert_awaited_once_with(db, 1, skill.id, True)


async def test_an_oversized_session_file_is_refused_before_it_is_read(monkeypatch):
    db = _stub_session_file(monkeypatch, size=skill_registration.SKILL_POLICY.max_bytes + 1)
    download = MagicMock()
    monkeypatch.setattr(skill_registration.file_storage, "download", download)

    with pytest.raises(SkillBundleTooLargeError):
        await skill_registration.register_skill_from_session_file(
            db,
            user_id=1,
            session_file=SessionFileRef(session_id=uuid.uuid4(), file_key="k"),
        )
    download.assert_not_called()


async def test_a_session_file_gone_from_storage_is_refused_as_not_uploaded(monkeypatch):
    db = _stub_session_file(monkeypatch, size=100)

    def missing(policy: object, key: str) -> int:
        raise FileObjectNotFoundError(key)

    monkeypatch.setattr(skill_registration.file_storage, "head_size", missing)

    with pytest.raises(FileNotUploadedError):
        await skill_registration.register_skill_from_session_file(
            db,
            user_id=1,
            session_file=SessionFileRef(session_id=uuid.uuid4(), file_key="k"),
        )


class _FlushFails:
    """A session whose flush fails. It has no ``rollback``: the transaction
    is the caller's, so the service reaching for one fails the test."""

    def add(self, row: object) -> None:
        pass

    async def scalar(self, statement: object) -> None:
        return None  # the platform name is free

    async def flush(self) -> None:
        raise RuntimeError("flush failed")


async def test_a_session_file_the_user_lost_access_to_is_refused_before_it_is_read(monkeypatch):
    db = _stub_session_file(monkeypatch, size=100)
    monkeypatch.setattr(
        skill_registration,
        "assert_files_owned_by",
        AsyncMock(side_effect=FileNotOwnedError("not yours")),
    )
    download = MagicMock()
    monkeypatch.setattr(skill_registration.file_storage, "download", download)

    with pytest.raises(FileNotOwnedError):
        await skill_registration.register_skill_from_session_file(
            db,
            user_id=1,
            session_file=SessionFileRef(session_id=uuid.uuid4(), file_key="k"),
        )
    download.assert_not_called()


async def test_a_platform_flush_failure_removes_the_upload_and_leaves_the_rollback(monkeypatch):
    uploaded: list[str] = []
    deleted: list[str] = []
    monkeypatch.setattr(
        skill_registration.file_storage, "upload", lambda policy, key, data: uploaded.append(key)
    )
    monkeypatch.setattr(
        skill_registration, "_best_effort_delete_bundle", AsyncMock(side_effect=deleted.append)
    )

    with pytest.raises(RuntimeError, match="flush failed"):
        await skill_registration.register_platform_skill_bundle(
            _FlushFails(), origin=SkillOrigin.OFFICIAL, filename="pdf.zip", data=_skill_zip("pdf")
        )

    assert uploaded and deleted == uploaded


async def test_keep_listing_keeps_a_curated_listing_over_the_bundles(monkeypatch):
    """New bytes under a listing an operator curated: the bundle supplies
    the object, the named row supplies what users read."""
    monkeypatch.setattr(skill_registration.file_storage, "upload", lambda policy, key, data: None)
    existing = Skill(
        user_id=None,
        origin=SkillOrigin.OFFICIAL,
        name="pdf",
        display_name="PDF toolkit",
        display_name_i18n={"zh": "PDF 工具"},
        description="Curated by an operator.",
        icon="file-pen",
        bundle_key="official/pdf/old/pdf.zip",
        bundle_size=1,
        status=SkillStatus.PUBLISHED,
    )
    db = MagicMock()
    db.scalar = AsyncMock(return_value=existing)
    db.flush = AsyncMock()

    skill, replaced_key = await skill_registration.register_platform_skill_bundle(
        db,
        origin=SkillOrigin.OFFICIAL,
        filename="pdf.zip",
        data=_skill_zip("pdf", icon="telescope"),
        keep_listing=True,
    )

    assert skill is existing
    assert replaced_key == "official/pdf/old/pdf.zip"
    assert skill.bundle_key != replaced_key
    assert (skill.display_name, skill.display_name_i18n, skill.description, skill.icon) == (
        "PDF toolkit",
        {"zh": "PDF 工具"},
        "Curated by an operator.",
        "file-pen",
    )
    assert skill.status is SkillStatus.PUBLISHED


async def test_a_platform_reupload_without_an_icon_or_position_keeps_the_rows(monkeypatch):
    """The platform bundles predate ``metadata.icon`` and ``sort_order``:
    re-uploading one must not wipe what an operator chose, while a bundle
    that names one wins."""
    monkeypatch.setattr(skill_registration.file_storage, "upload", lambda policy, key, data: None)
    existing = Skill(
        user_id=None,
        origin=SkillOrigin.OFFICIAL,
        name="pdf",
        display_name="pdf",
        description="d",
        icon="file-pen",
        sort_order=30,
        bundle_key="official/pdf/old/pdf.zip",
        bundle_size=1,
        status=SkillStatus.PUBLISHED,
    )
    db = MagicMock()
    db.scalar = AsyncMock(return_value=existing)
    db.flush = AsyncMock()

    await skill_registration.register_platform_skill_bundle(
        db, origin=SkillOrigin.OFFICIAL, filename="pdf.zip", data=_skill_zip("pdf")
    )
    assert (existing.icon, existing.sort_order) == ("file-pen", 30)

    await skill_registration.register_platform_skill_bundle(
        db,
        origin=SkillOrigin.OFFICIAL,
        filename="pdf.zip",
        data=_skill_zip("pdf", icon="telescope", sort_order=10),
    )
    assert (existing.icon, existing.sort_order) == ("telescope", 10)
