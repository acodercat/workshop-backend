"""Glossaries (``app/services/library/glossary.py``): what an e-Glossary
export is read as, and what the page's queries ask for. No DB: the
statements are compiled and the reads around them stubbed."""

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from app.api.public import glossary as glossary_api
from app.errors import (
    GlossaryCategoryLastTermError,
    GlossaryCategoryUnknownError,
    GlossaryInvalidError,
)
from app.models.glossary import Glossary, GlossaryTerm
from app.models.library_file import LibraryFile
from app.services import file_storage
from app.services.library import glossary as glossaries
from tests.compiled_sql import compiled_sql


def _export(*categories: str, count: int | None = None) -> bytes:
    body = "".join(categories)
    declared = len(categories) if count is None else count
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<GlossaryInterface CreateDate="2026-06-11" NumOfCategory="{declared}" Output="PARTIAL">'
        f"{body}</GlossaryInterface>"
    ).encode()


def _category(*terms: tuple[str, str], declared: int | None = None) -> str:
    rows = "".join(f'<Glossary Chi="{chi}" Eng="{eng}"/>' for eng, chi in terms)
    count = len(terms) if declared is None else declared
    return (
        '<Category CatCode="Water" CatName="Water Supply" ChiName="水務" '
        f'NumOfGlossary="{count}">{rows}</Category>'
    )


class TestParse:
    def test_an_export_is_read_with_its_source(self) -> None:
        parsed = glossaries.parse(_export(_category(("Water Supplies Department", "水務署"))))
        assert parsed is not None
        assert (parsed.source_date, parsed.coverage) == (date(2026, 6, 11), "PARTIAL")
        ((category, eng, chi),) = parsed.terms
        assert (category.code, category.name, category.name_zh) == ("Water", "Water Supply", "水務")
        assert (eng, chi) == ("Water Supplies Department", "水務署")

    def test_entities_are_read_as_text(self) -> None:
        parsed = glossaries.parse(_export(_category(("Agriculture &amp; Fisheries", "漁農"))))
        assert parsed is not None
        assert parsed.terms[0][1] == "Agriculture & Fisheries"

    def test_any_other_file_is_not_a_glossary(self) -> None:
        assert glossaries.parse(b'<?xml version="1.0"?><svg/>') is None
        assert glossaries.parse(b"plain text") is None

    @pytest.mark.parametrize(
        "data",
        [
            # A category short of what it declares: a truncated export.
            _export(_category(("a", "甲"), declared=2)),
            # Fewer categories than declared.
            _export(_category(("a", "甲")), count=2),
            _export(_category(("", "甲"))),
            # Text wider than the columns it is kept in.
            _export(_category(("a", "甲"))).replace(
                b'CatCode="Water"', b'CatCode="' + b"W" * 101 + b'"'
            ),
            _export(_category(("a", "甲"))).replace(
                b'Output="PARTIAL"', b'Output="' + b"P" * 21 + b'"'
            ),
            _export(),
            b'<?xml version="1.0"?><GlossaryInterface NumOfCategory="1"><Category',
        ],
    )
    def test_an_export_that_cannot_be_read_is_refused(self, data: bytes) -> None:
        with pytest.raises(GlossaryInvalidError):
            glossaries.parse(data)

    def test_an_export_declaring_entities_is_refused_unread(self) -> None:
        data = _export(_category(("a", "甲"))).replace(
            b"<GlossaryInterface", b'<!DOCTYPE x [<!ENTITY a "b">]><GlossaryInterface'
        )
        with pytest.raises(GlossaryInvalidError, match="DOCTYPE"):
            glossaries.parse(data)


class _Db:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.statements: list[str] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        pass

    async def execute(self, statement, params=None):
        self.statements.append(compiled_sql(statement))
        self.params = params


class TestReadAndStore:
    async def test_an_export_saved_becomes_a_glossary(self, monkeypatch) -> None:
        data = _export(_category(("Water Supplies Department", "水務署"), ("dam", "水壩")))
        monkeypatch.setattr(file_storage, "download", lambda policy, key: data)
        db = _Db()
        file = LibraryFile(id=5, filename="e-Glossary.XML", file_key="k", size_bytes=len(data))

        parsed = await glossaries.read(file)
        assert parsed is not None
        await glossaries.store(db, file, parsed)

        (glossary,) = db.added
        assert isinstance(glossary, Glossary)
        assert (glossary.library_file_id, glossary.coverage) == (5, "PARTIAL")
        assert [row["eng"] for row in db.params] == ["Water Supplies Department", "dam"]
        assert {row["library_file_id"] for row in db.params} == {5}

    async def test_only_an_xml_file_is_read(self, monkeypatch) -> None:
        def unread(policy, key):
            raise AssertionError("downloaded a file that cannot be a glossary")

        monkeypatch.setattr(file_storage, "download", unread)
        file = LibraryFile(id=5, filename="report.pdf", file_key="k", size_bytes=10)
        assert await glossaries.read(file) is None

    async def test_an_xml_file_of_another_kind_stays_a_file(self, monkeypatch) -> None:
        monkeypatch.setattr(file_storage, "download", lambda policy, key: b"<?xml?><svg/>")
        file = LibraryFile(id=5, filename="logo.xml", file_key="k", size_bytes=10)
        assert await glossaries.read(file) is None


class TestTerms:
    def test_in_export_order_narrowed_by_search_and_category(self) -> None:
        sql = compiled_sql(
            glossaries.terms(Glossary(library_file_id=5), search="dam", category_code="Water")
        )
        assert "glossary_term.library_file_id = 5" in sql
        assert "glossary_term.eng ILIKE" in sql
        assert "OR glossary_term.chi ILIKE" in sql
        assert "glossary_term.category_code = 'Water'" in sql
        assert sql.endswith("ORDER BY glossary_term.id")


class _Found:
    def __init__(self, row: tuple[str, str] | None) -> None:
        self.row = row

    def first(self) -> tuple[str, str] | None:
        return self.row


class _CategoryDb(_Db):
    """Answers the category lookup with ``row``."""

    def __init__(self, row: tuple[str, str] | None) -> None:
        super().__init__()
        self.row = row

    async def execute(self, statement, params=None):
        await super().execute(statement, params)
        return _Found(self.row)


class TestWriteTerm:
    async def test_a_term_takes_its_categorys_names(self) -> None:
        db = _CategoryDb(("Water Supply", "水務"))
        term = await glossaries.write_term(
            db, Glossary(library_file_id=5), None, category_code="Water", eng="dam", chi="水壩"
        )
        assert db.added == [term]
        assert isinstance(term, GlossaryTerm)
        assert (term.library_file_id, term.category_name, term.category_name_zh) == (
            5,
            "Water Supply",
            "水務",
        )
        (lookup,) = db.statements
        assert "glossary_term.category_code = 'Water'" in lookup

    async def test_a_category_the_glossary_lacks_is_refused(self) -> None:
        with pytest.raises(GlossaryCategoryUnknownError):
            await glossaries.write_term(
                _CategoryDb(None),
                Glossary(library_file_id=5),
                SimpleNamespace(),
                category_code="Nope",
                eng="a",
                chi="甲",
            )


class _DeleteDb:
    """Holds ``others`` more terms in the deleted term's category."""

    def __init__(self, others: int) -> None:
        self.others = others
        self.statements: list[str] = []
        self.deleted: list[object] = []

    async def execute(self, statement):
        self.statements.append(compiled_sql(statement))

    async def scalar(self, statement):
        self.statements.append(compiled_sql(statement))
        return self.others

    async def delete(self, row) -> None:
        self.deleted.append(row)

    async def flush(self) -> None:
        pass


class TestDeleteTerm:
    async def test_a_term_with_others_in_its_category_is_deleted(self) -> None:
        db = _DeleteDb(others=1)
        term = GlossaryTerm(id=7, category_code="Water")
        await glossaries.delete_term(db, Glossary(library_file_id=5), term)
        assert db.deleted == [term]
        lock, count = db.statements
        assert "FOR UPDATE" in lock
        assert "glossary_term.category_code = 'Water'" in count

    async def test_the_last_of_its_category_is_kept(self) -> None:
        db = _DeleteDb(others=0)
        with pytest.raises(GlossaryCategoryLastTermError):
            await glossaries.delete_term(
                db, Glossary(library_file_id=5), GlossaryTerm(id=7, category_code="Water")
            )
        assert db.deleted == []


class _ChoiceDb:
    """Answers the chosen glossary's lookup with ``chosen`` and the
    published ones' with ``published``."""

    def __init__(self, chosen: int | None, published: list[int]) -> None:
        self.chosen = chosen
        self.published = published
        self.statements: list[str] = []

    async def scalar(self, statement):
        self.statements.append(compiled_sql(statement))
        return self.chosen

    async def scalars(self, statement):
        self.statements.append(compiled_sql(statement))
        return SimpleNamespace(all=lambda: self.published)


class TestInUse:
    async def test_the_chosen_glossary_while_it_may_be_opened(self) -> None:
        db = _ChoiceDb(chosen=5, published=[8])
        assert await glossaries.in_use(db, 7) == 5
        (sql,) = db.statements
        assert "glossary_default.user_id = 7" in sql
        assert "library_file.deleted_at IS NULL" in sql
        assert "library_file.user_id = 7 OR library_file.published_at IS NOT NULL" in sql

    async def test_without_a_choice_the_one_published_glossary(self) -> None:
        assert await glossaries.in_use(_ChoiceDb(chosen=None, published=[8]), 7) == 8

    async def test_none_when_several_are_published_and_none_chosen(self) -> None:
        assert await glossaries.in_use(_ChoiceDb(chosen=None, published=[8, 9]), 7) is None
        assert await glossaries.in_use(_ChoiceDb(chosen=None, published=[]), 7) is None


class _Statements:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, statement) -> None:
        self.statements.append(compiled_sql(statement))


class TestSetDefault:
    async def test_a_choice_is_one_upsert(self) -> None:
        # Two choices made at once do not collide on the user's one row.
        db = _Statements()
        await glossaries.set_default(db, 7, Glossary(library_file_id=5))
        (sql,) = db.statements
        assert sql.startswith(
            "INSERT INTO glossary_default (user_id, library_file_id) VALUES (7, 5)"
        )
        assert (
            "ON CONFLICT (user_id) DO UPDATE SET library_file_id = excluded.library_file_id" in sql
        )

    async def test_no_choice_deletes_the_users_row(self) -> None:
        db = _Statements()
        await glossaries.set_default(db, 7, None)
        assert db.statements == ["DELETE FROM glossary_default WHERE glossary_default.user_id = 7"]


class TestPage:
    @pytest.mark.parametrize("platform", [False, True])
    async def test_only_a_personal_glossary_has_an_editor(self, monkeypatch, platform) -> None:
        file = SimpleNamespace(
            id=3,
            user_id=None if platform else 1,
            is_platform_owned=platform,
            file_key="k",
            filename="terms.xml",
            mime_type="application/xml",
            size_bytes=10,
            origin="UPLOAD" if platform else "SESSION_FILE",
            origin_session_id=None if platform else uuid.uuid4(),
            team_id=None,
            kind="other",
            created_at=datetime.now(UTC),
            published_at=datetime.now(UTC) if platform else None,
            is_glossary=True,
        )

        async def readable(_db, _user_id, _file_id):
            return file

        async def glossary(_db, _file):
            return Glossary(library_file_id=3)

        async def nothing(*_args):
            return None

        async def no_categories(*_args):
            return []

        monkeypatch.setattr(glossary_api.library_files, "get_readable", readable)
        monkeypatch.setattr(glossaries, "get", glossary)
        monkeypatch.setattr(glossaries, "categories", no_categories)
        monkeypatch.setattr(glossaries, "default_of", nothing)
        monkeypatch.setattr(glossaries, "in_use", nothing)

        seen = await glossary_api.get_glossary(3, db=None, current_user=SimpleNamespace(id=1))
        assert seen.can_manage is not platform
        assert seen.file.origin_session_id == file.origin_session_id
