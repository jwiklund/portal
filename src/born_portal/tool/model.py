from __future__ import annotations

from datetime import UTC, datetime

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
    """

    __tablename__ = "tool_tokens"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    token_hash: str = Field(index=True, unique=True)
    user: str = Field(default="", index=True)
    session_id: str = Field(default="", index=True)
    created_at: str = Field(default_factory=now_iso, index=True)
    # Unix timestamp after which the token is invalid; 0 means "no expiry".
    expires_at: float = 0.0

    @property
    def expires_at_iso(self) -> str:
        if not self.expires_at:
            return ""
        return datetime.fromtimestamp(self.expires_at, UTC).isoformat(
            timespec="seconds"
        )
