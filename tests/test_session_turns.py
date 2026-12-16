"""Run the turn index and focused history queries against an offline transcript."""

import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.orm import Session as OrmSession

from app.api.dependencies import get_db
from app.api.public import session as session_api
from app.auth import authenticate_and_get_user
from app.exception_handlers import install_error_handlers
from app.models.message import Message
from app.models.message_feedback import MessageFeedback
from app.models.session import Session
from app.models.user import User
from app.schemas.session import MessageCreate
from app.services.session.enqueue import user_text_block

SESSION_ID = uuid.uuid4()
TURNS = f"/sessions/{SESSION_ID}/turns"
LONG = "文" * 180 + r"Needle 50%_off\sale"


@pytest.fixture
def api():
    # SQLite can execute the ORM queries unchanged. Only the DDL for the
    # PostgreSQL JSONB column and the two membership lookups needs a stand-in.
    project = uuid.uuid4()
    with sa.create_engine("sqlite://").connect() as conn, OrmSession(conn) as orm:
        Session.__table__.create(conn)
        MessageFeedback.__table__.create(conn)
        conn.exec_driver_sql(
            "CREATE TABLE message (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
            "blocks JSON, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.exec_driver_sql("CREATE TABLE project (id TEXT, deleted_at TIMESTAMP)")
        conn.exec_driver_sql("CREATE TABLE project_member (project_id TEXT, user_id INTEGER)")
        conn.exec_driver_sql("INSERT INTO project (id) VALUES (?)", (project.hex,))
        conn.exec_driver_sql("INSERT INTO project_member VALUES (?, 8)", (project.hex,))
        orm.add(
            Session(
                id=SESSION_ID,
                project_id=project,
                user_id=7,
                model_id="test",
                tier="FAST",
                agent_type="FULL",
                status="COMPLETE",
            )
        )
        answer = MessageCreate(answers=[{"question": "Which?", "answer": ["Blue Needle"]}])
        for mid, role, content in [
            (10, "USER", "Needle 50XXoff"),
            (11, "ASSISTANT", "reply only"),
            (20, "USER", "read /pdf now"),
            (30, "USER", LONG),
            (31, "ASSISTANT", "one"),
            (32, "ASSISTANT", "two"),
            (33, "USER", "other session"),
            (40, "USER", "fourth"),
            (41, "ASSISTANT", "four"),
            (50, "USER", answer.content),
            (51, "ASSISTANT", "five"),
            (60, "USER", "live needle"),
            (61, "ASSISTANT", "live reply"),
        ]:
            block = user_text_block(content, [], answers=answer.answers if mid == 50 else None)
            orm.add(
                Message(
                    id=mid,
                    session_id=uuid.uuid4() if mid == 33 else SESSION_ID,
                    role=role,
                    blocks=[block],
                )
            )
        orm.add(MessageFeedback(message_id=31, user_id=7, rating="UP"))
        orm.flush()

        app = FastAPI()
        install_error_handlers(app)
        app.include_router(session_api.router)
        app.dependency_overrides[get_db] = lambda: AsyncMock(wraps=orm)
        app.dependency_overrides[authenticate_and_get_user] = lambda: User(id=7)
        yield app


@pytest.fixture
async def client(api):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://test"
    ) as client:
        yield client


async def test_latest_first_pagination_and_unfiltered_positions(client):
    response = await client.get(TURNS, params={"before": 60, "offset": 1, "limit": 2})
    page = response.raise_for_status().json()
    assert page["total"] == 5
    assert [(item["id"], item["position"]) for item in page["items"]] == [(40, 4), (30, 3)]
    assert set(page["items"][0]) == {"id", "position", "title", "created_at"}
    assert page["items"][1]["title"] == LONG[:160]
    assert (await client.get(f"{TURNS}?before=10")).json() == {"items": [], "total": 0}


async def test_search_full_prompt_and_answers_before_paging(client):
    params = {"before": 60, "q": "nEeDlE", "limit": 2}
    page = (await client.get(TURNS, params=params)).raise_for_status().json()
    assert page["total"] == 3
    assert [(item["id"], item["position"]) for item in page["items"]] == [(50, 5), (30, 3)]
    empty = await client.get(TURNS, params={**params, "offset": 3})
    assert empty.json() == {"total": 3, "items": []}


@pytest.mark.parametrize(("q", "ids"), [("%", [30]), ("_", [30]), ("\\", [30]), ("reply", [])])
async def test_search_is_literal_and_user_only(client, q, ids):
    response = await client.get(TURNS, params={"before": 60, "q": q})
    assert [item["id"] for item in response.raise_for_status().json()["items"]] == ids


@pytest.mark.parametrize(
    ("q", "title"),
    [("/PDF", "read /pdf now"), ("which?", "Which?\n→ Blue Needle")],
)
async def test_search_uses_original_prompt_including_commands_and_questions(client, q, title):
    response = await client.get(TURNS, params={"before": 60, "q": q})
    assert [item["title"] for item in response.raise_for_status().json()["items"]] == [title]


@pytest.mark.parametrize(
    ("mid", "radius", "ids", "more"),
    [
        (30, 0, [30, 31, 32], True),
        (20, 0, [20], True),
        (30, 1, [20, 30, 31, 32, 40, 41], True),
        (10, 1, [10, 11, 20], False),
        (50, 1, [40, 41, 50, 51], True),
        (50, 5, [10, 11, 20, 30, 31, 32, 40, 41, 50, 51], False),
    ],
)
async def test_window_counts_users_and_keeps_whole_replies(client, mid, radius, ids, more):
    response = await client.get(f"{TURNS}/{mid}?before=60&radius={radius}")
    page = response.raise_for_status().json()
    assert [msg["id"] for msg in page["messages"]] == ids
    assert page["has_more_messages"] is more


@pytest.mark.parametrize("mid", [31, 33, 34, 60, 61])
async def test_only_a_user_message_in_this_sessions_older_history_can_be_selected(client, mid):
    response = await client.get(f"{TURNS}/{mid}?before=60")
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "message_not_found"


async def test_members_read_history_but_not_the_owners_feedback(api, client):
    async def window():
        response = await client.get(f"{TURNS}/40?before=60")
        return response.raise_for_status().json()["messages"]

    messages = await window()
    assert [m["id"] for m in messages] == [20, 30, 31, 32, 40, 41, 50, 51]
    assert messages[1]["blocks"][0]["content"] == LONG
    assert messages[2]["feedback"]["rating"] == "UP"
    api.dependency_overrides[authenticate_and_get_user] = lambda: User(id=8)
    assert (await client.get(f"{TURNS}?before=60")).json()["total"] == 5
    assert (await window())[2]["feedback"] is None


@pytest.mark.parametrize("path", [TURNS, f"{TURNS}/30"])
async def test_both_reads_require_authentication_and_access(api, client, path):
    api.dependency_overrides[authenticate_and_get_user] = lambda: User(id=9)
    assert (await client.get(f"{path}?before=60")).status_code == 404
    del api.dependency_overrides[authenticate_and_get_user]
    assert (await client.get(f"{path}?before=60")).status_code == 401


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "/30",
        "?before=60&limit=101",
        "?before=60&offset=-1",
        "/30?before=60&radius=6",
        "/30?before=60&radius=-1",
    ],
)
async def test_required_cursor_and_bounded_parameters(client, suffix):
    assert (await client.get(TURNS + suffix)).status_code == 422
