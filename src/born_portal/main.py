import argparse
import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import event
from sqlmodel import SQLModel, create_engine
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from born_portal import (
    auth,
    errors,
    notifications,
    past,
    playlist,
    podcast,
    push,
    pwa,
    routes,
    show,
    tool,
    upcoming,
)
from born_portal.auth import configure as configure_auth
from born_portal.core import DB_URL, ENV, SECRET_KEY
from born_portal.utils import backup, headers, search, spotify
from born_portal.utils.sessions import SqliteSessionMiddleware, SqliteSessionStore

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    for hook in getattr(app.state, "shutdown_hooks", ()):
        hook()


app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.state.shutdown_hooks = []


async def report_header_error(request, exc, link):
    """Persist a failing header attention lookup to the error log."""
    await errors.record_error(request, exc, context={"header_attention": link})


# Header links and attention badges, registered by each page module.
header = headers.HeaderProvider(report_error=report_header_error)

# Google Cast SDK script, Google-hosted avatars/album photos, and inline
# scripts/styles used across templates.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://www.gstatic.com; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https://*.googleusercontent.com https://*.scdn.co; "
    "media-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    # Chrome/Safari enforce form-action across redirects, so the Spotify
    # authorize redirect after the create-playlist form POST must be allowed.
    "form-action 'self' https://accounts.spotify.com; "
    "frame-ancestors 'none'"
)

_SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


class SecurityHeadersMiddleware:
    """ASGI middleware that adds security headers to every HTTP response."""

    def __init__(self, app: ASGIApp, headers: dict[str, str]) -> None:
        self.app = app
        self._headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                resp_headers = MutableHeaders(scope=message)
                for name, value in self._headers.items():
                    resp_headers[name] = value
            await send(message)

        await self.app(scope, receive, send_wrapper)


class HeaderProviderMiddleware:
    """ASGI middleware that attaches the shared HeaderProvider to request.state."""

    def __init__(self, app: ASGIApp, provider: headers.HeaderProvider) -> None:
        self.app = app
        self.provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            state = scope.setdefault("state", {})
            state["header_provider"] = self.provider
        await self.app(scope, receive, send)


engine = create_engine(
    DB_URL,
    connect_args={
        "timeout": 5.0,
        "check_same_thread": False,
    },
)
SQLModel.metadata.create_all(engine)


@event.listens_for(engine, "connect")
def configure_sqlite(dbapi_connection, connection_record):

    cursor = dbapi_connection.cursor()

    # Enforce foreign keys
    cursor.execute("PRAGMA foreign_keys = ON")

    # Configure durability
    cursor.execute("PRAGMA synchronous = NORMAL")

    # Configure lock timeout
    cursor.execute("PRAGMA busy_timeout = 5000")

    # Configure cache
    cursor.execute("PRAGMA cache_size = -64000")

    # Store temporary tables in memory
    cursor.execute("PRAGMA temp_store = MEMORY")

    cursor.close()


# Session cookies: 7-day expiry, SameSite=Lax, Secure outside development.
# Lax is deliberate: the OAuth callback (/auth/callback) arrives via a
# cross-site top-level navigation, so a Strict cookie would not be sent
# there and the oauth_state check would fail. Lax still blocks all
# cross-site POSTs, and every mutating route in this app is a POST.
#
# The cookie only carries an opaque, signed session id; the payload (user
# identity, OAuth state, Spotify tokens) lives server-side in the sessions
# table, so a stolen cookie discloses no secrets.
_SESSION_MAX_AGE = 7 * 24 * 3600

session_store = SqliteSessionStore(
    engine,
    SECRET_KEY,
    session_max_age=_SESSION_MAX_AGE,
    secure=ENV != "development",
)
# Starlette wraps middlewares so the last added is outermost.
app.state.security_headers = _SECURITY_HEADERS
app.add_middleware(SqliteSessionMiddleware, store=session_store)
app.add_middleware(HeaderProviderMiddleware, provider=header)
app.add_middleware(SecurityHeadersMiddleware, headers=_SECURITY_HEADERS)
configure_auth(app)

auth.register_routes(app)
errors.register_routes(app, engine, header)
push.register_routes(app, engine)
notifications.register_routes(app, engine, header)
tool.register_routes(app, engine, header, session_store)
routes.register_routes(app)
upcoming.register_routes(app, engine, header)
past.register_routes(app, engine, header)
playlist.register_routes(app, header)
podcast.register_routes(app, header)
show.register_routes(app, header)
pwa.register_routes(app)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="main",
        description="Start the portal or fetch and parse event data from a URL.",
    )
    subparsers = parser.add_subparsers(dest="command")

    serve_parser = subparsers.add_parser("serve", help="Start the portal web server")
    serve_parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port to bind the portal server",
    )

    fetch_parser = subparsers.add_parser(
        "fetch", help="Fetch an event URL and parse event data"
    )
    fetch_parser.add_argument("url", help="URL to fetch and parse")
    fetch_parser.add_argument("--debug", action="store_true", help="Enable debug mode")

    backup_parser = subparsers.add_parser(
        "backup", help="Back up the SQLite database to a .sql file"
    )
    backup_parser.add_argument(
        "output",
        nargs="?",
        default=None,
        help="Path to the backup file (default: backup-YYYY-MM-DD.sql)",
    )
    backup_parser.add_argument(
        "--db", default="portal.db", help="Path to the SQLite database"
    )

    restore_parser = subparsers.add_parser(
        "restore", help="Restore the SQLite database from a .sql file"
    )
    restore_parser.add_argument(
        "date",
        nargs="?",
        default=None,
        help=(
            "Backup date (YYYY-MM-DD) or path to a .sql file "
            "(default: latest backup-YYYY-MM-DD.sql)"
        ),
    )
    restore_parser.add_argument(
        "--db", default="portal.db", help="Path to the SQLite database"
    )

    notify_parser = subparsers.add_parser(
        "notify", help="Add a notification to the SQLite database"
    )
    notify_parser.add_argument("title", help="Notification title")
    notify_parser.add_argument(
        "text",
        nargs="?",
        default="",
        help="Notification body text (use '-' to read from stdin)",
    )
    notify_parser.add_argument(
        "--date",
        default=None,
        help="Notification date (YYYY-MM-DD); defaults to now",
    )

    vapid_parser = subparsers.add_parser(
        "vapid-keys", help="Print (or create) the web-push VAPID key pair"
    )
    vapid_parser.add_argument(
        "--regenerate",
        action="store_true",
        help="Create a fresh key pair instead of loading the cached one",
    )
    vapid_parser.add_argument(
        "--systemd",
        action="store_true",
        help="Print systemd Environment= lines (private key on a single line)",
    )

    potential_parser = subparsers.add_parser(
        "potential", help="List events from the supported event sources"
    )
    potential_parser.add_argument(
        "source",
        nargs="?",
        help="Only list a single source (e.g. ra, raveoclock)",
    )
    potential_parser.add_argument(
        "--json", action="store_true", help="Output JSON instead of text"
    )
    potential_parser.add_argument(
        "--refresh", action="store_true", help="Bypass the in-memory cache"
    )
    potential_parser.add_argument(
        "--duplicates",
        action="store_true",
        help="Group similar events and show merge options",
    )

    search_parser = subparsers.add_parser("search", help="Search the web with Kagi")
    search_parser.add_argument("query", help="Search query")
    search_parser.add_argument(
        "--token",
        help="Session-link URL or raw token (default: KAGI_SESSION_TOKEN)",
    )
    search_parser.add_argument("--limit", type=int, help="Maximum number of results")
    search_parser.add_argument("--lens", help="Numeric lens index (e.g. 2)")
    search_parser.add_argument("--region", help="Region code (e.g. us, gb)")
    search_parser.add_argument("--time", help="Relative time window (e.g. day, week)")
    search_parser.add_argument("--from-date", help="Start date (YYYY-MM-DD)")
    search_parser.add_argument("--to-date", help="End date (YYYY-MM-DD)")
    search_parser.add_argument("--order", help="Sort order value")
    search_parser.add_argument(
        "--verbatim", action="store_true", help="Enable verbatim mode"
    )
    search_parser.add_argument(
        "--personalized",
        action="store_true",
        default=None,
        help="Force personalized search",
    )
    search_parser.add_argument(
        "--no-personalized",
        dest="personalized",
        action="store_false",
        help="Disable personalized search",
    )
    search_parser.add_argument(
        "--json", action="store_true", help="Output JSON instead of text"
    )

    artist_parser = subparsers.add_parser("artist", help="Search Spotify for artists")
    artist_parser.add_argument("query", help="Artist search query")
    artist_parser.add_argument(
        "--token",
        required=True,
        help="Spotify user access token (from a logged-in session)",
    )
    artist_parser.add_argument(
        "--limit", type=int, default=8, help="Maximum number of results"
    )
    artist_parser.add_argument(
        "--json", action="store_true", help="Output JSON instead of text"
    )

    subparsers.add_parser(
        "init-db", help="Initialize the SQLite database with WAL mode"
    )

    args = parser.parse_args(argv)

    if args.command == "fetch":
        upcoming_data = asyncio.run(upcoming.parse(args.url, debug=args.debug))
        print(json.dumps(upcoming_data.model_dump(), indent=2, ensure_ascii=False))
        return

    if args.command == "backup":
        backup.backup_db(args.db, args.output or backup.default_backup_name())
        return

    if args.command == "restore":
        try:
            source = backup.resolve_backup(args.date)
        except (FileNotFoundError, ValueError) as e:
            parser.error(str(e))
        backup.restore_db(source, args.db)
        return

    if args.command == "notify":
        text = sys.stdin.read() if args.text == "-" else args.text
        store = notifications.NotificationStore(engine)
        notification_id, created = store.add_if_new(args.title, text, args.date)
        if not created:
            print(f"Notification #{notification_id} already exists: {args.title}")
            return

        print(f"Added notification #{notification_id}: {args.title}")

        if not push.vapid_configured():
            print("Push skipped: no VAPID keys configured (run `vapid-keys`).")
            return

        subscribers = push.subscriber_count()
        if subscribers == 0:
            print("Push skipped: no subscribers.")
            return

        # Delivery errors are recorded in the error log, which needs both
        # stores pointed at the database.
        errors.configure(engine)
        push.configure(engine)
        notification = store.get_by_id(notification_id)
        if notification is None:
            return
        delivered = asyncio.run(push.send_notification(notification))
        print(f"Pushed to {delivered} of {subscribers} subscriber(s).")
        return

    if args.command == "vapid-keys":
        if args.regenerate or not push.vapid_configured():
            public_key, private_key = push.generate()
        else:
            public_key, private_key = push.load_vapid()
        if args.systemd:
            print("# Add these under [Service] in a systemd unit (single-line values).")
            print(f'Environment="VAPID_PUBLIC_KEY={public_key}"')
            escaped = push.systemd_private_key(private_key)
            print(f'Environment="VAPID_PRIVATE_KEY={escaped}"')
            return
        print("# Add these to mise.local.toml ([env]) to enable push notifications.")
        print(f'VAPID_PUBLIC_KEY="{public_key}"')
        print('VAPID_PRIVATE_KEY="""')
        print(private_key.strip())
        print('"""')
        return

    if args.command == "search":
        try:
            results = asyncio.run(
                search.search(
                    args.query,
                    token=args.token,
                    lens=args.lens,
                    region=args.region,
                    time=args.time,
                    from_date=args.from_date,
                    to_date=args.to_date,
                    order=args.order,
                    verbatim=args.verbatim,
                    personalized=args.personalized,
                    limit=args.limit,
                )
            )
        except search.KagiError as e:
            parser.error(str(e))

        if args.json:
            print(json.dumps(results, indent=2, ensure_ascii=False))
        else:
            _print_search_results(results)
        return

    if args.command == "artist":

        async def _search_artists():
            return await spotify.search_artists(args.token, args.query, args.limit)

        try:
            artists = asyncio.run(_search_artists())
        except spotify.SpotifyError as e:
            parser.error(str(e))

        if args.json:
            print(json.dumps(artists, indent=2, ensure_ascii=False))
        else:
            _print_artists(artists)
        return

    if args.command == "potential":
        _list_potential(args.source, args.json, args.refresh, args.duplicates)
        return

    if args.command == "init-db":
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode = WAL")
        return

    parser.print_help()


def _print_search_results(results: list[search.SearchResult]) -> None:
    if not results:
        print("No results")
        return
    for rank, result in enumerate(results, start=1):
        print(f"{rank}. {result['title']}")
        print(f"   {result['url']}")
        if result["published"]:
            print(f"   {result['published']}")
        if result["snippet"]:
            print(f"   {result['snippet']}")
        print()


def _print_artists(artists: list[dict]) -> None:
    if not artists:
        print("No results")
        return
    for rank, artist in enumerate(artists, start=1):
        print(f"{rank}. {artist['name']}")
        print(f"   {artist['spotify_uri']}")
        if artist.get("image"):
            print(f"   {artist['image']}")
        print()


def _list_potential(
    source_key: str | None,
    as_json: bool,
    refresh: bool,
    duplicates: bool = False,
) -> None:
    from born_portal.utils.parse_dates import upcoming_weekend

    sources = [
        source
        for source in upcoming.sources.all_sources()
        if source_key is None or source.key == source_key
    ]
    if not sources:
        print(f"Unknown source: {source_key}")
        print(
            "Supported sources: "
            + ", ".join(s.key for s in upcoming.sources.all_sources())
        )
        return

    start, end = upcoming_weekend()

    async def fetch_all():
        results = []
        for source in sources:
            try:
                events = await upcoming.potential.source_events(
                    source, start, end, refresh=refresh
                )
                results.append((source, events, None))
            except Exception as e:  # noqa: BLE001
                results.append((source, [], str(e)))
        return results

    results = asyncio.run(fetch_all())

    if duplicates:
        source_results = [
            upcoming.potential.SourceResult(source=source, events=events, error=error)
            for source, events, error in results
        ]
        clusters = upcoming.potential.cluster_results(source_results)
        if as_json:
            payload = [
                {
                    "primary": {
                        "source": cluster.primary.source.key,
                        "name": cluster.primary.source.name,
                        "event": cluster.primary.event.model_dump(),
                    },
                    "alternatives": [
                        {
                            "source": alternative.source.key,
                            "name": alternative.source.name,
                            "event": alternative.event.model_dump(),
                        }
                        for alternative in cluster.alternatives
                    ],
                }
                for cluster in clusters
            ]
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return

        print(f"Merged events — {start} to {end}")
        for cluster in clusters:
            primary = cluster.primary
            location = f"  {primary.event.location}" if primary.event.location else ""
            print(
                f"  {cluster.date or 'TBD'}  {primary.event.name}"
                f"  [{primary.source.name}]{location}"
            )
            for alternative in cluster.alternatives:
                print(
                    f"      also: {alternative.source.name} — "
                    f"{alternative.event.name}"
                )
        return

    if as_json:
        payload = [
            {
                "source": source.key,
                "name": source.name,
                "error": error,
                "events": [event.model_dump() for event in events],
            }
            for source, events, error in results
        ]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    for source, events, error in results:
        print(f"{source.name} ({source.key}) — {start} to {end}")
        if error:
            print(f"  error: {error}")
            continue
        if not events:
            print("  no events")
            continue
        for e in events:
            location = f"  {e.location}" if e.location else ""
            print(f"  {e.date or 'TBD'}  {e.name}{location}")


if __name__ == "__main__":
    main()
