"""Tests for tool access tokens (hashing, rotation, expiry and isolation)."""

import time

from sqlalchemy import inspect, text
from sqlmodel import SQLModel, create_engine

from born_portal.tool.model import ToolToken
from born_portal.tool.store import (
    TOOL_TOKEN_TTL_SECONDS,
    ToolTokenStore,
    ensure_schema,
)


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


def test_ensure_schema_adds_expires_at_to_an_existing_table(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old-tools.db'}")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE tool_tokens ("
                "id INTEGER PRIMARY KEY, "
                "token_hash VARCHAR NOT NULL UNIQUE, "
                "user VARCHAR NOT NULL DEFAULT '', "
                "session_id VARCHAR NOT NULL DEFAULT '', "
                "session_data VARCHAR NOT NULL DEFAULT '', "
                "created_at VARCHAR NOT NULL DEFAULT '', "
                "last_used_at VARCHAR NOT NULL DEFAULT ''"
                ")"
            )
        )
        connection.execute(
            text(
                "INSERT INTO tool_tokens "
                "(token_hash, user, session_id, session_data, created_at) "
                "VALUES ('hash', 'me@example.com', '', '{}', '2026-01-01T00:00:00+00:00')"
            )
        )

    ensure_schema(engine)

    columns = {column["name"] for column in inspect(engine).get_columns("tool_tokens")}
    assert "expires_at" in columns
    with engine.connect() as connection:
        expires_at = connection.execute(
            text("SELECT expires_at FROM tool_tokens")
        ).scalar_one()
    assert expires_at > time.time() + TOOL_TOKEN_TTL_SECONDS - 5

    # Running it again is harmless.
    ensure_schema(engine)

