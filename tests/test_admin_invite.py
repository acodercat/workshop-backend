"""The console's invite mutations and the per-code redemption filter.

An invite is an access grant, so the properties worth pinning are what
the console is *not* allowed to issue and what the trail must record.
Same harness as the other admin endpoint tests: real app, overridden
``get_db`` / ``authenticate_and_get_staff``, and a fake session that
records what the endpoint added.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin import invite as admin_invite
from app.api.dependencies import get_db
from app.auth import authenticate_and_get_staff
from app.exception_handlers import install_error_handlers
from app.models.invite_code import InviteCode, InviteCodeOrigin
from app.models.invite_redemption import InviteRedemption
from app.models.staff import Staff, StaffStatus

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _FakeSavepoint:
    """The service inserts inside a savepoint so a code collision can be
    retried without losing the surrounding transaction."""

    async def __aenter__(self) -> "_FakeSavepoint":
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False


class _FakeDb:
    """Serves the service's collision probe and records the insert."""

    def __init__(self, existing: InviteCode | None = None) -> None:
        self.added: list = []
        self.commits = 0
        self.existing = existing
        self.statements: list = []

    async def scalar(self, _stmt):
        return None  # no code collides

    def begin_nested(self) -> _FakeSavepoint:
        return _FakeSavepoint()

    async def get(self, _model, _id, **_options):
        return self.existing

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _EmptyResult()

    def add(self, obj) -> None:
        self.added.append(obj)
        if isinstance(obj, InviteCode):
            obj.id = len(self.added)
            obj.used_count = 0
            obj.enabled = True
            obj.created_at = _NOW

    async def flush(self) -> None:
        pass

    async def commit(self) -> None:
        self.commits += 1


class _EmptyResult:
    def all(self) -> list:
        return []


def _client(db: _FakeDb) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(admin_invite.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[authenticate_and_get_staff] = lambda: Staff(
        id=7,
        username="alice",
        password_hash="x",
        name="Alice",
        status=StaffStatus.ACTIVE,
        token_version=0,
    )
    return TestClient(app)


def test_issuing_mints_a_system_code_and_commits_it() -> None:
    db = _FakeDb()

    response = _client(db).post(
        "/invite-codes",
        json={"max_uses": 5, "note": "conference booth"},
    )

    assert response.status_code == 201
    [body] = response.json()
    assert body["origin"] == "SYSTEM"
    # A console-issued code is the platform's, never a user's — an
    # operator must not be able to mint someone else's referral code
    # and hand out the reward attached to it.
    assert body["owner_user_id"] is None
    assert body["used_count"] == 0
    assert db.commits == 1


@pytest.mark.parametrize(
    "body",
    [
        {"max_uses": 0},  # below the floor
        {"max_uses": 10_001},  # above the ceiling
        {"count": 0},
        {"count": 101},
        {"expires_at": "2000-01-01T00:00:00Z"},  # already past
        {"expires_at": "2999-01-01T00:00:00"},  # no timezone
    ],
)
def test_a_rejected_body_writes_nothing(body: dict) -> None:
    db = _FakeDb()

    response = _client(db).post("/invite-codes", json=body)

    assert response.status_code == 422
    assert db.added == [] and db.commits == 0


def test_a_batch_is_issued_in_one_commit() -> None:
    db = _FakeDb()
    expires_at = (datetime.now(UTC) + timedelta(days=7)).replace(microsecond=0)

    response = _client(db).post(
        "/invite-codes",
        json={"count": 3, "max_uses": 1, "expires_at": expires_at.isoformat()},
    )

    assert response.status_code == 201
    codes = response.json()
    assert len(codes) == 3
    assert len({code["code"] for code in codes}) == 3
    assert {datetime.fromisoformat(code["expires_at"]) for code in codes} == {expires_at}
    # All or nothing: a batch that half-landed would leave the operator
    # holding codes they never saw.
    assert db.commits == 1


def _system_code(*, enabled: bool) -> InviteCode:
    return InviteCode(
        id=5,
        code="ABCD1234",
        origin="SYSTEM",
        owner_user_id=None,
        max_uses=1,
        used_count=0,
        enabled=enabled,
        created_at=_NOW,
    )


def test_disabling_a_code_commits_the_flag() -> None:
    db = _FakeDb(existing=_system_code(enabled=True))

    response = _client(db).patch("/invite-codes/5", json={"enabled": False})

    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert db.commits == 1


def test_setting_the_flag_it_already_has_writes_nothing() -> None:
    db = _FakeDb(existing=_system_code(enabled=False))

    response = _client(db).patch("/invite-codes/5", json={"enabled": False})

    assert response.status_code == 200
    assert db.commits == 0


def test_raising_the_capacity_commits_it() -> None:
    db = _FakeDb(existing=_system_code(enabled=True))

    response = _client(db).patch("/invite-codes/5", json={"max_uses": 20})

    assert response.status_code == 200
    assert response.json()["max_uses"] == 20
    assert db.commits == 1


def test_a_capacity_below_the_uses_is_refused() -> None:
    code = _system_code(enabled=True)
    code.max_uses, code.used_count = 5, 3
    db = _FakeDb(existing=code)

    response = _client(db).patch("/invite-codes/5", json={"max_uses": 2})

    assert response.status_code == 422
    assert response.json()["error"]["type"] == "invalid_invite_capacity"
    assert response.json()["error"]["details"] == {"used_count": 3}
    assert db.commits == 0


def test_a_referral_code_takes_no_capacity() -> None:
    code = _system_code(enabled=True)
    code.origin, code.owner_user_id, code.max_uses = InviteCodeOrigin.REFERRAL, 7, None
    db = _FakeDb(existing=code)

    response = _client(db).patch("/invite-codes/5", json={"max_uses": 10})

    assert response.status_code == 422
    assert db.commits == 0


def test_an_empty_update_is_refused() -> None:
    response = _client(_FakeDb(existing=_system_code(enabled=True))).patch(
        "/invite-codes/5", json={}
    )

    assert response.status_code == 422


def test_updating_an_unknown_code_is_404() -> None:
    response = _client(_FakeDb()).patch("/invite-codes/404", json={"enabled": False})

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "invite_code_not_found"


def test_redemptions_can_be_narrowed_to_one_code() -> None:
    db = _FakeDb()

    async def no_rows(_stmt) -> int:
        return 0

    db.scalar = no_rows  # type: ignore[method-assign]

    response = _client(db).get("/invite-redemptions", params={"invite_code_id": 5})

    assert response.status_code == 200
    [page_query] = db.statements
    assert "invite_redemption.invite_code_id = :invite_code_id_1" in str(page_query)


def test_a_redemption_carries_names_and_emails() -> None:
    db = _FakeDb()
    redemption = InviteRedemption(
        id=1, invite_code_id=5, invitee_user_id=9, referrer_user_id=None, created_at=_NOW
    )
    code = _system_code(enabled=True)

    async def one(_stmt) -> int:
        return 1

    class _OneRow:
        def all(self) -> list:
            return [(redemption, code, "陈一", "chen@example.com", None, None)]

    async def execute(_stmt) -> _OneRow:
        return _OneRow()

    db.scalar = one  # type: ignore[method-assign]
    db.execute = execute  # type: ignore[method-assign]

    response = _client(db).get("/invite-redemptions")

    assert response.status_code == 200
    [item] = response.json()["items"]
    assert (item["invitee_name"], item["invitee_email"]) == ("陈一", "chen@example.com")
    assert (item["referrer_name"], item["referrer_email"]) == (None, None)
