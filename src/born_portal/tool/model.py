from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, Column, Engine, inspect, text
from sqlmodel import Field, SQLModel


def now_iso() -> str:
    """Current UTC time as a seconds-precision ISO string."""
    return datetime.now(UTC).isoformat(timespec="seconds")


class ToolToken(SQLModel, table=True):
    """An access token for the unauthenticated tool endpoints.

    Only a SHA-256 hash of the token is stored, so a database leak does not
    expose usable tokens. ``session_id`` references the admin's server-side
    session row, which supplies the Spotify credentials the tool calls need.
    The session data is not copied here: when the session expires or is logged
    out, the token stops working with it.

    Capabilities are stored in the ``caps`` column: a general-purpose token has
    ``["general"]`` and no extra data, while a store token has ``["store"]``
    and an ``event_url`` binding it to one event. ``event_url`` stays a column
    (and is indexed) so store tokens can be looked up and rotated per event.
    """

    __tablename__ = "tool_tokens"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    token_hash: str = Field(index=True, unique=True)
    user: str = Field(default="", index=True)
    session_id: str = Field(default="", index=True)
    caps: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, default=list),
    )
    event_url: str | None = Field(default=None, index=True)
    created_at: str = Field(default_factory=now_iso, index=True)
    # Unix timestamp after which the token is invalid; 0 means "no expiry".
    expires_at: float = 0.0

    @property
    def capabilities(self) -> list[str]:
        """Capabilities granted by this token."""
        return list(self.caps or [])

    @property
    def expires_at_iso(self) -> str:
        if not self.expires_at:
            return ""
        return datetime.fromtimestamp(self.expires_at, UTC).isoformat(
            timespec="seconds"
        )


class EventInfo(SQLModel, table=True):
    """Information gathered for an event URL by the store tool."""

    __tablename__ = "tool_event_info"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    event_url: str = Field(index=True, unique=True)
    location: str = ""
    store_location: str = ""
    ticket_link: str = ""
    description: str = ""
    updated_at: str = Field(default_factory=now_iso)


def migrate_tool_tokens(engine: Engine) -> None:
    """Add the new columns to an existing original ``tool_tokens`` table."""
    inspector = inspect(engine)
    if not inspector.has_table("tool_tokens"):
        return

    columns = {column["name"] for column in inspector.get_columns("tool_tokens")}
    with engine.begin() as conn:
        if "caps" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE tool_tokens ADD COLUMN caps JSON NOT NULL "
                    """DEFAULT '["general"]'"""
                )
            )
        if "event_url" not in columns:
            conn.execute(text("ALTER TABLE tool_tokens ADD COLUMN event_url VARCHAR"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_tool_tokens_event_url "
                    "ON tool_tokens (event_url)"
                )
            )
