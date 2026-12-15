"""The console's expert surface: list every status, change only status.

Same harness as the other admin endpoint tests: real app, overridden
``get_db`` / ``authenticate_and_get_staff``, and a fake session.
"""

from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin import expert as admin_expert
from app.api.dependencies import get_db
from app.auth import authenticate_and_get_staff
from app.exception_handlers import install_error_handlers
from app.models.expert import Expert, ExpertStatus
from app.models.staff import Staff, StaffStatus


def _expert(status: ExpertStatus) -> Expert:
    return Expert(
        id=3,
        name="analyst",
        status=status,
        display_name="Analyst",
        title="Reads the numbers",
        icon=None,
        instructions="You are an analyst.",
        skills=["xlsx"],
        sort_order=10,
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


class _FakeDb:
    def __init__(self, expert: Expert | None) -> None:
        self.expert = expert
        self.commits = 0

    async def get(self, _model, _pk):
        return self.expert

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, _obj) -> None:
        pass


def _client(db: _FakeDb) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(admin_expert.router)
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


def test_publishing_a_staged_expert_commits_it() -> None:
    db = _FakeDb(_expert(ExpertStatus.STAGED))

    response = _client(db).patch("/experts/3", json={"status": "PUBLISHED"})

    assert response.status_code == 200
    assert response.json()["status"] == "PUBLISHED"
    assert db.commits == 1


def test_setting_the_status_it_already_has_writes_nothing() -> None:
    db = _FakeDb(_expert(ExpertStatus.PUBLISHED))

    response = _client(db).patch("/experts/3", json={"status": "PUBLISHED"})

    assert response.status_code == 200
    assert db.commits == 0


def test_only_status_is_writable() -> None:
    """``sort_order`` and the display text come from the file; the upload
    script would overwrite a console edit on the next run."""
    db = _FakeDb(_expert(ExpertStatus.STAGED))

    response = _client(db).patch("/experts/3", json={"status": "PUBLISHED", "sort_order": 1})

    assert response.status_code == 200
    assert response.json()["sort_order"] == 10


def test_an_unknown_expert_is_404() -> None:
    response = _client(_FakeDb(None)).patch("/experts/9", json={"status": "RETIRED"})

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "expert_not_found"
