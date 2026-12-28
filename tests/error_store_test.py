import asyncio

from sqlmodel import SQLModel, create_engine
from starlette.requests import Request

from born_portal.errors import configure, record_error
from born_portal.errors.model import ErrorRecord
from born_portal.errors.store import ErrorStore


def make_store(tmp_path) -> tuple[ErrorStore, object]:
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    SQLModel.metadata.create_all(engine)
    return ErrorStore(engine), engine


def _make_request(method: str, path: str, query: bytes, headers: list, body: bytes):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }

    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return Request(scope, receive=receive)


def test_save_list_get_clear(tmp_path):
    store, _ = make_store(tmp_path)
    row_id = store.save(ErrorRecord(method="GET", path="/x", message="boom"))

    assert store.count() == 1
    rows = store.list_recent()
    assert [r.id for r in rows] == [row_id]

    loaded = store.get_by_id(row_id)
    assert loaded is not None
    assert loaded.message == "boom"

    assert store.clear() == 1
    assert store.count() == 0
    assert store.get_by_id(row_id) is None


def test_record_error_redacts_query_and_json_body(tmp_path):
    store, engine = make_store(tmp_path)
    configure(engine)

    request = _make_request(
        "POST",
        "/spotify/callback",
        b"code=SECRET-CODE&state=SECRET-STATE&q=music",
        [(b"content-type", b"application/json")],
        b'{"code": "SECRET-CODE", "name": "keep", "access_token": "SECRET-TOKEN"}',
    )

    asyncio.run(record_error(request, ValueError("boom")))

    record = store.list_recent()[0]
    assert record.method == "POST"
    assert record.path == "/spotify/callback"
    assert record.exception_type == "ValueError"
    # Sensitive query values are masked, non-sensitive ones are kept.
    assert "code=%5Bredacted%5D" in record.query
    assert "state=%5Bredacted%5D" in record.query
    assert "q=music" in record.query
    # Sensitive JSON fields are masked, safe ones are kept.
    assert '"name": "keep"' in record.input
    assert "SECRET-CODE" not in record.query
    assert "SECRET-CODE" not in record.input
    assert "SECRET-TOKEN" not in record.input
    assert "ValueError: boom" in record.traceback


def test_record_error_without_request(tmp_path):
    store, engine = make_store(tmp_path)
    configure(engine)

    asyncio.run(record_error(None, RuntimeError("nope"), context={"file": "x.mkv"}))

    record = store.list_recent()[0]
    assert record.method == ""
    assert record.path == ""
    assert record.exception_type == "RuntimeError"
    assert record.context == '{"file": "x.mkv"}'
