"""A user's contacts (``app/services/contact/``, ``app/schemas/contact.py``).

No DB: the rules worth pinning are the statements' predicates, the duplicate
check's place before the write, and the form the body is stored in.
"""

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.errors import ContactDuplicateError, ContactNotFoundError
from app.models.contact import Contact
from app.schemas.contact import CONTACT_VALUES_MAX, ContactCreate, ContactInput
from app.services.contact import contacts
from app.services.contact.matching import distinct, normalize_phone, phone_query


def _sql(statement) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


class _Rows:
    def __init__(self, rows: list[Contact]) -> None:
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)


class _Db:
    """Answers ``scalar`` and ``scalars`` from queues and records every
    statement and every step."""

    def __init__(self, *, scalar=None, scalars: list[Contact] | None = None) -> None:
        self.scalar_answer = scalar
        self.scalars_answer = scalars or []
        self.statements: list[str] = []
        self.steps: list[str] = []
        self.added: list[Contact] = []

    async def scalar(self, statement):
        self.statements.append(_sql(statement))
        return self.scalar_answer

    async def scalars(self, statement):
        self.statements.append(_sql(statement))
        self.steps.append("checked")
        return _Rows(self.scalars_answer)

    def add(self, row: Contact) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        self.steps.append("flushed")


class TestMatching:
    @pytest.mark.parametrize(
        ("typed", "stored"),
        [
            ("+852 9123-4567", "+85291234567"),
            ("(010) 8888 6666", "01088886666"),
            (" 13800138000 ", "13800138000"),
            ("--", ""),
        ],
    )
    def test_a_phone_number_is_its_digits(self, typed: str, stored: str) -> None:
        assert normalize_phone(typed) == stored

    @pytest.mark.parametrize(
        ("search", "digits"),
        [
            ("9123 4567", "91234567"),
            ("+852-9123", "8529123"),
            ("(010) 8888", "0108888"),
            ("张伟2", None),
            ("Room 1", None),
            ("- -", None),
        ],
    )
    def test_only_a_search_typed_like_a_number_looks_at_phones(
        self, search: str, digits: str | None
    ) -> None:
        assert phone_query(search) == digits

    def test_repeats_are_dropped_in_order(self) -> None:
        assert distinct(["b", "a", "b"]) == ["b", "a"]


class TestInput:
    def test_text_is_trimmed_and_an_empty_field_is_absent(self) -> None:
        body = ContactInput(name="  张伟 ", organization="  ", notes="")
        assert (body.name, body.organization, body.notes) == ("张伟", None, None)

    def test_numbers_and_addresses_are_stored_canonical_and_once(self) -> None:
        body = ContactInput(
            name="a",
            phones=["+852 9123-4567", "+85291234567"],
            emails=["Wei@Example.com", "wei@example.com"],
        )
        assert body.phones == ["+85291234567"]
        assert body.emails == ["wei@example.com"]

    @pytest.mark.parametrize(
        "fields",
        [
            {"name": "  "},
            {"name": "a", "website": "ftp://example.com"},
            {"name": "a", "phones": ["--"]},
            {"name": "a", "emails": ["not an address"]},
            {"name": "a", "notes": "x" * 5001},
            {"name": "a", "phones": [str(n) for n in range(CONTACT_VALUES_MAX + 1)]},
        ],
    )
    def test_refused(self, fields: dict) -> None:
        with pytest.raises(ValidationError):
            ContactInput(**fields)

    def test_a_website_is_kept_as_typed(self) -> None:
        assert ContactInput(name="a", website="https://example.com").website == (
            "https://example.com"
        )


class TestLive:
    def test_the_users_live_contacts_by_name(self) -> None:
        sql = _sql(contacts.live(7))
        assert "contact.user_id = 7" in sql
        assert "contact.deleted_at IS NULL" in sql
        assert "ORDER BY contact.name, contact.id" in sql
        assert "ILIKE" not in sql

    def test_a_search_reads_every_field_that_identifies_someone(self) -> None:
        sql = _sql(contacts.live(7, search="hk_ai"))
        for column in ("contact.name", "contact.organization", "contact.job_title"):
            assert f"{column} ILIKE" in sql
        assert "array_to_string(contact.emails" in sql
        # The underscore is the user's, not a wildcard.
        assert "hk\\\\_ai" in sql
        # No digits, so no number to look for.
        assert "array_to_string(contact.phones" not in sql

    def test_text_with_digits_in_it_is_not_a_number(self) -> None:
        sql = _sql(contacts.live(7, search="张伟2"))
        assert "array_to_string(contact.phones" not in sql

    def test_a_number_is_searched_by_its_digits(self) -> None:
        sql = _sql(contacts.live(7, search="+852 9123-4567"))
        # Only the phones' clause is given the bare digits.
        assert "array_to_string(contact.phones, ' ') ILIKE '%%85291234567%%'" in sql


class TestGet:
    async def test_only_a_live_contact_of_the_users(self) -> None:
        db = _Db(scalar=Contact(id=5))
        await contacts.get(db, 7, 5)
        (sql,) = db.statements
        assert "contact.id = 5" in sql
        assert "contact.user_id = 7" in sql
        assert "contact.deleted_at IS NULL" in sql

    async def test_anything_else_is_not_found(self) -> None:
        with pytest.raises(ContactNotFoundError):
            await contacts.get(_Db(), 7, 5)


class TestCreate:
    async def test_a_contact_sharing_a_number_or_address_is_named_back(self) -> None:
        db = _Db(scalars=[Contact(id=3, name="张伟", organization="HKGAI")])
        body = ContactCreate(name="张伟", phones=["13800138000"], emails=["wei@example.com"])

        with pytest.raises(ContactDuplicateError) as refused:
            await contacts.create(db, 7, body)

        assert refused.value.details == {
            "matches": [{"id": 3, "name": "张伟", "organization": "HKGAI"}]
        }
        assert db.added == []
        (sql,) = db.statements
        assert "contact.user_id = 7" in sql
        assert "contact.deleted_at IS NULL" in sql
        assert "contact.phones && ARRAY['13800138000']" in sql
        assert "contact.emails && ARRAY['wei@example.com']" in sql

    async def test_checked_then_written(self) -> None:
        db = _Db()
        contact = await contacts.create(db, 7, ContactCreate(name="a", phones=["1"]))
        assert db.steps == ["checked", "flushed"]
        assert db.added == [contact]
        assert (contact.user_id, contact.phones) == (7, ["1"])

    async def test_someone_else_by_the_users_word_is_not_checked(self) -> None:
        db = _Db()
        await contacts.create(db, 7, ContactCreate(name="a", phones=["1"], allow_duplicate=True))
        assert db.steps == ["flushed"]

    async def test_nothing_to_compare_is_not_checked(self) -> None:
        db = _Db()
        await contacts.create(db, 7, ContactCreate(name="a"))
        assert db.steps == ["flushed"]


class TestReplace:
    def test_every_field_is_the_bodys(self) -> None:
        contact = Contact(name="old", organization="Old Co", notes="kept?")
        contacts.replace(contact, ContactInput(name="new", emails=["a@b.co"]))
        assert (contact.name, contact.organization, contact.notes) == ("new", None, None)
        assert contact.emails == ["a@b.co"]
