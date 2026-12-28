"""Tests for tool access tokens (hashing, rotation, expiry and isolation)."""

import asyncio
import time

import httpx2
from fastapi import FastAPI
from sqlmodel import Session, SQLModel, create_engine, select

from born_portal import tool
from born_portal.tool.model import EventInfo, ToolToken
from born_portal.tool.store import (
    TOOL_TOKEN_TTL_SECONDS,
    EventInfoStore,
    ToolTokenStore,
)
from born_portal.utils.headers import HeaderProvider
from born_portal.utils.sessions import Session as PortalSession


def _make_store(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'tools.db'}")
    SQLModel.metadata.create_all(engine)
    return ToolTokenStore(engine), engine


def test_create_returns_raw_token_but_stores_only_a_hash(tmp_path):
    store, engine = _make_store(tmp_path)
    row, token = store.create("me@example.com", "session-1")

    assert token
    assert row.token_hash != token
    assert token not in row.token_hash
    found = store.find_by_token(token)
    assert found is not None
    assert found.id == row.id
    assert store.find_by_token("wrong-token") is None


def test_token_references_the_session_without_copying_its_data(tmp_path):
    store, engine = _make_store(tmp_path)
    row, _ = store.create("me@example.com", "session-1")

    assert row.session_id == "session-1"
    assert not hasattr(row, "session_data")


def test_token_expires_after_default_ttl(tmp_path):
    store, _ = _make_store(tmp_path)
    row, token = store.create("me@example.com", "session-1")

    remaining = row.expires_at - time.time()
    assert TOOL_TOKEN_TTL_SECONDS - 5 < remaining <= TOOL_TOKEN_TTL_SECONDS
    assert store.find_by_token(token) is not None


def test_expired_token_is_rejected_and_pruned(tmp_path):
    store, _ = _make_store(tmp_path)
    _, token = store.create("me@example.com", "session-1", ttl=-1)

    assert store.find_by_token(token) is None
    assert store.list_for_user("me@example.com") == []


def test_rotating_a_token_revokes_the_previous_one(tmp_path):
    store, _ = _make_store(tmp_path)
    _, first = store.create("me@example.com", "session-1")
    _, second = store.create("me@example.com", "session-1")

    assert store.find_by_token(first) is None
    assert store.find_by_token(second) is not None


def test_tokens_are_isolated_per_user(tmp_path):
    store, _ = _make_store(tmp_path)
    _, mine = store.create("me@example.com", "session-1")
    _, theirs = store.create("other@example.com", "session-2")

    assert store.find_by_token(mine) is not None
    assert store.find_by_token(theirs) is not None

    store.disable("me@example.com")
    assert store.find_by_token(mine) is None
    assert store.find_by_token(theirs) is not None


def test_tool_token_table_is_registered():
    assert getattr(ToolToken, "__tablename__") == "tool_tokens"


def test_store_session_is_bound_to_event_url_and_expires(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'tools.db'}")
    SQLModel.metadata.create_all(engine)
    store = ToolTokenStore(engine)

    row, token = store.create_store("me@example.com", "session-1", "https://event/a")
    assert row.caps == ["store"]
    assert row.capabilities == ["store"]
    assert row.event_url == "https://event/a"
    assert store.find_by_token(token) is not None

    # A new activation for the same event rotates that event's session only.
    row2, token2 = store.create_store("me@example.com", "session-1", "https://event/a")
    assert store.find_by_token(token) is None
    found = store.find_by_token(token2)
    assert found is not None
    assert found.id == row2.id

    _, other = store.create_store("me@example.com", "session-1", "https://event/b")
    assert store.find_by_token(other) is not None
    store.disable("me@example.com")
    assert store.find_by_token(token2) is None
    assert store.find_by_token(other) is None

    _, expired = store.create_store(
        "me@example.com", "session-1", "https://event/c", ttl=-1
    )
    assert store.find_by_token(expired) is None

    row3, token3 = store.create_store("me@example.com", "session-1", "https://event/d")
    store.revoke(row3)
    assert store.find_by_token(token3) is None
    assert getattr(ToolToken, "__tablename__") == "tool_tokens"


def test_revoking_a_rotated_token_does_not_delete_its_replacement(tmp_path):
    store, _ = _make_store(tmp_path)

    old_row, _ = store.create_store("me@example.com", "session-1", "https://event/a")
    store.revoke(old_row)
    new_row, new_token = store.create_store(
        "me@example.com", "session-1", "https://event/a"
    )

    # SQLite reuses the deleted rowid, so a detached old row can share the new id.
    assert old_row.id == new_row.id
    store.revoke(old_row)
    assert store.find_by_token(new_token) is not None


def test_capabilities_are_stored_on_the_token(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'tools.db'}")
    SQLModel.metadata.create_all(engine)
    store = ToolTokenStore(engine)

    regular_row, regular = store.create("me@example.com", "session-1")
    store_row, store_token = store.create_store(
        "me@example.com", "session-1", "https://event/a"
    )

    assert regular_row.capabilities == ["general"]
    assert regular_row.event_url is None
    assert store_row.capabilities == ["store"]
    assert store_row.event_url == "https://event/a"

    with Session(engine) as db:
        rows = list(db.exec(select(ToolToken)))
    assert {row.id for row in rows} == {regular_row.id, store_row.id}
    assert {row.token_hash for row in rows} == {
        regular_row.token_hash,
        store_row.token_hash,
    }

    # Rotating the regular token does not revoke store tokens.
    _, rotated = store.create("me@example.com", "session-1")
    assert store.find_by_token(regular) is None
    assert store.find_by_token(store_token) is not None
    assert store.find_by_token(rotated) is not None


def test_store_tool_rejects_non_http_ticket_links(tmp_path):
    class _FakeSessions:
        def load_by_id(self, session_id):
            return PortalSession({}) if session_id else None

        def save_by_id(self, session_id, session):
            pass

        def read_session_id(self, request):
            return "sid"

    engine = create_engine(f"sqlite:///{tmp_path / 'portal.db'}")
    SQLModel.metadata.create_all(engine)
    tokens = ToolTokenStore(engine)
    _, token = tokens.create_store("me@example.com", "sid", "https://event/a")

    app = FastAPI()
    tool.register_routes(app, engine, HeaderProvider(), _FakeSessions())

    async def main():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver", follow_redirects=False
        ) as client:
            rejected = await client.head(
                f"/tools/api/store?token={token}&ticket_link=javascript:alert(1)"
            )
            assert rejected.status_code == 400
            assert rejected.text == ""

            checked = await client.head(
                f"/tools/api/store?token={token}&location=Venue"
                "&ticket_link=https://tickets.example.com/event"
            )
            assert checked.status_code == 200
            assert checked.text == ""
            # HEAD must not consume the single-use session or store anything.
            assert tokens.find_by_token(token) is not None
            assert EventInfoStore(engine).get("https://event/a") is None

            stored = await client.get(
                f"/tools/api/store?token={token}&location=Venue"
                "&ticket_link=https://tickets.example.com/event"
            )
            assert stored.status_code == 302
            assert stored.headers["location"] == "/upcoming/potential"
            assert tokens.find_by_token(token) is None
            info = EventInfoStore(engine).get("https://event/a")
            assert info is not None
            assert info.ticket_link == "https://tickets.example.com/event"

    asyncio.run(main())


def test_event_info_save_updates_only_supplied_fields(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'tools.db'}")
    SQLModel.metadata.create_all(engine)
    info = EventInfoStore(engine)

    info.save(
        "https://event/a",
        {
            "location": "Venue",
            "ticket_link": "https://tickets/a",
            "description": "A party",
        },
    )
    updated = info.save("https://event/a", {"location": "New venue"})

    assert updated.location == "New venue"
    assert updated.ticket_link == "https://tickets/a"
    assert updated.description == "A party"
    found = info.find_any(["https://other", "https://event/a"])
    assert found is not None
    assert found.location == "New venue"
    assert info.find_any(["https://other"]) is None
    assert getattr(EventInfo, "__tablename__") == "tool_event_info"
