"""Token-authenticated Spotify playlist creation tool.

The endpoint is idempotent within the tool session: the first call starts a
background job and returns it, and repeating the same parameters (or presenting
its ``job`` id) returns the same job, either still running or with its final
result. Jobs are held in memory by
:class:`born_portal.tool.jobs.PlaylistJobs` and cleared when the access that
enabled them is disabled.
"""

from __future__ import annotations

import hashlib
import json

from blacksheep import Request
from blacksheep.server.responses import json as json_response

from born_portal import playlist
from born_portal.auth.guard import allow_anonymous
from born_portal.core import current_year
from born_portal.errors import record_error
from born_portal.tool.common import (
    ToolAuthError,
    artist_names,
    head_aware,
    json_error,
    parse_bool,
    parse_positive_int,
    parse_year,
    query_params,
)
from born_portal.utils import spotify


def _normalize_artists(names: list[str]) -> list[str]:
    """Drop case-insensitive duplicates and sort the names.

    The playlist order and the idempotency key must not depend on the order the
    caller happened to pass (or on repeated names).
    """
    unique: dict[str, str] = {}
    for name in names:
        unique.setdefault(name.casefold(), name)
    return sorted(unique.values(), key=str.casefold)


def _request_key(
    names: list[str], name: str, per_artist: int | None, public: bool
) -> str:
    """Fingerprint the inputs that determine the playlist.

    ``event_name``/``year`` are resolved into ``name`` before this is called, so
    equivalent requests produce the same key.
    """
    payload = json.dumps(
        {
            "artists": names,
            "name": name,
            "per_artist": per_artist,
            "public": public,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _job_response(job):
    """Build the response for a job's current state, without consuming it."""
    if job.status == "running":
        return json_response(
            {
                "job_id": job.id,
                "status": "running",
                "progress": job.progress,
                "poll": f"/tools/api/playlist?job={job.id}",
                "note": (
                    "Repeat this request, or poll the poll URL, until status is "
                    "done or error. There is no need to start another job."
                ),
            },
            status=202,
        )
    if job.status == "cancelled":
        return json_response(
            {
                "job_id": job.id,
                "status": "cancelled",
                "error": "The playlist job was cancelled.",
            },
            status=410,
        )
    if job.status == "error":
        return json_response(
            {
                "job_id": job.id,
                "status": "error",
                "error": job.error or "Could not create the playlist.",
            },
            status=502,
        )
    return json_response({"job_id": job.id, "status": "done", "playlist": job.result})


def tool_spec(base: str) -> dict:
    """The API reference entry for this tool."""
    return {
        "name": "playlist",
        "method": "GET",
        "path": "/tools/api/playlist",
        "capability": "general",
        "description": (
            "Create a Spotify playlist from artist names, using their top "
            "tracks. Artist names are deduplicated (case-insensitively) and "
            "sorted. ``name`` defaults to ``event_name`` plus the current year. "
            "``per_artist`` optionally overrides the track count. The call is "
            "idempotent within the tool session: repeating the same parameters "
            "returns the same job, either still running (``status`` is "
            "``running``, with ``progress``) or finished (``status`` is ``done`` "
            "and ``playlist`` is included). Present ``job`` to check a job by "
            "id without repeating the parameters. Results are kept until tool "
            "access is disabled, so a timed-out request is safe to repeat; it "
            "will not create a second playlist."
        ),
        "params": {
            "event_name": "Alive Festival",
            "year": 2026,
            "artists": ["Artist One", "Artist Two"],
            "per_artist": 4,
            "public": False,
            "job": "JOB_ID (optional; check that job instead of the parameters)",
        },
        "example": (
            f"# 1. Start the job (repeat the same call to get progress/result)\n"
            f'curl -G "{base}/tools/api/playlist" \\\n'
            '  --data-urlencode "token=YOUR_TOKEN" \\\n'
            '  --data-urlencode "event_name=Alive Festival" \\\n'
            '  --data-urlencode "artists=Artist One" \\\n'
            '  --data-urlencode "artists=Artist Two"\n\n'
            f"# 2. Check by job id, or just repeat step 1\n"
            f'curl "{base}/tools/api/playlist?token=YOUR_TOKEN&job=JOB_ID"'
        ),
    }


def register_routes(app, authorize, access_token, jobs, persist_session):
    @app.router.get("/tools/api/playlist")
    @app.router.head("/tools/api/playlist")
    @allow_anonymous()
    @head_aware
    async def tool_api_playlist(request: Request):
        try:
            row, session = authorize(request, "general")
        except ToolAuthError as e:
            return json_error(str(e), status=401)

        data = query_params(request)

        # Look up an existing job by id. Jobs are kept until the access that
        # created them is disabled, so a repeated poll always sees the same
        # state, including the final result.
        job_id = str(data.get("job") or data.get("job_id") or "").strip()
        if job_id:
            job = jobs.get(job_id)
            if job is None or job.user != row.user or job.session != row.session_id:
                return json_error("Unknown playlist job.", status=404)
            return _job_response(job)

        names = artist_names(data.get("artists"))
        if not names:
            return json_error("artists is required (a list of artist names)")
        names = _normalize_artists(names)

        event_name = str(data.get("event_name") or data.get("event") or "").strip()
        year = parse_year(data.get("year")) or current_year()
        name = str(data.get("name") or "").strip() or playlist.playlist_name(
            event_name, year
        )
        per_artist = parse_positive_int(data.get("per_artist"))
        public = parse_bool(data.get("public"))

        request_key = _request_key(names, name, per_artist, public)
        existing = jobs.find_for_request(row.session_id, request_key)
        if existing is not None:
            return _job_response(existing)

        try:
            token = await access_token(session)
        except spotify.SpotifyError as e:
            return json_error(str(e), status=503)
        if not token:
            return json_error(
                "Spotify is not connected for this tool token. "
                "Connect Spotify on /tools and create a new token.",
                status=503,
            )

        async def _work(job):
            try:
                return await playlist.build_playlist(
                    token,
                    names,
                    name,
                    per_artist=per_artist,
                    public=public,
                    on_progress=lambda done, total: setattr(job, "completed", done),
                )
            except spotify.SpotifyError:
                raise
            except Exception as e:
                await record_error(None, e, context={"tool": "playlist", "name": name})
                raise RuntimeError("Could not create the playlist.") from e
            finally:
                # Spotify may have refreshed the access token while the job ran.
                try:
                    persist_session(row, session)
                except Exception as e:  # noqa: BLE001
                    await record_error(
                        None,
                        e,
                        context={"tool": "playlist", "stage": "persist_session"},
                    )

        if request.method == "HEAD":
            return json_response({}, status=202)

        # Another identical request may have started the job while the token
        # was being fetched; start_or_get then returns that job instead.
        job, _ = jobs.start_or_get(
            user=row.user,
            session=row.session_id,
            request_key=request_key,
            total=len(names),
            work=_work,
        )
        return _job_response(job)
