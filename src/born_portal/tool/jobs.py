"""In-memory tracking for long-running playlist creation jobs.

The playlist endpoint is idempotent within a tool session: repeating the same
request returns the job that was already started for those parameters, whether
it is still running or already finished. Presenting the job id does the same.
Jobs live only in this process and are kept until the user's tool access is
disabled (or the process stops); reading a result never removes it.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

JobStatus = Literal["running", "done", "error", "cancelled"]


@dataclass
class PlaylistJob:
    """One playlist creation job and its current state."""

    id: str
    user: str
    session: str
    request_key: str
    total: int
    created_at: float = field(default_factory=time.time)
    completed: int = 0
    status: JobStatus = "running"
    result: dict | None = None
    error: str = ""
    task: asyncio.Task | None = None

    @property
    def progress(self) -> dict:
        return {"completed": self.completed, "total": self.total}


Work = Callable[[PlaylistJob], Awaitable[dict | None]]


class PlaylistJobs:
    """Start jobs idempotently, look them up, and clear them on disable."""

    def __init__(self) -> None:
        self._jobs: dict[str, PlaylistJob] = {}
        # (session id, request fingerprint) -> job id. The session is part of
        # the key because idempotency only applies within the tool session
        # that enabled access.
        self._requests: dict[tuple[str, str], str] = {}

    def start_or_get(
        self,
        *,
        user: str,
        session: str,
        request_key: str,
        total: int,
        work: Work,
    ) -> tuple[PlaylistJob, bool]:
        """Return the job for this request, starting one if there is none.

        The second item is true when a new job was started. The check and the
        insert are synchronous, so two concurrent identical requests cannot
        both start a job.
        """
        existing = self.find_for_request(session, request_key)
        if existing is not None:
            return existing, False

        job = PlaylistJob(
            id=secrets.token_urlsafe(24),
            user=user,
            session=session,
            request_key=request_key,
            total=total,
        )
        self._jobs[job.id] = job
        self._requests[(session, request_key)] = job.id
        job.task = asyncio.create_task(self._run(job, work))
        return job, True

    def get(self, job_id: str) -> PlaylistJob | None:
        return self._jobs.get(job_id)

    def find_for_request(self, session: str, request_key: str) -> PlaylistJob | None:
        """Return the job already started for this request, if any."""
        return self._jobs.get(self._requests.get((session, request_key), ""))

    def cancel_for_user(self, user: str) -> int:
        """Cancel and forget every job belonging to ``user``."""
        job_ids = [job.id for job in self._jobs.values() if job.user == user]
        self._forget(job_ids)
        return len(job_ids)

    def cancel_for_session(self, session: str) -> int:
        """Cancel and forget every job started through ``session``."""
        job_ids = [job.id for job in self._jobs.values() if job.session == session]
        self._forget(job_ids)
        return len(job_ids)

    def cancel_all(self) -> None:
        self._forget(list(self._jobs))

    def _forget(self, job_ids: list[str]) -> None:
        for job_id in job_ids:
            job = self._jobs.pop(job_id, None)
            if job is None:
                continue
            self._requests.pop((job.session, job.request_key), None)
            if job.task and not job.task.done():
                job.task.cancel()

    async def _run(self, job: PlaylistJob, work: Work) -> None:
        try:
            job.result = await work(job)
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except Exception as e:  # noqa: BLE001 - surfaced to the calling client
            job.status = "error"
            job.error = str(e) or "The playlist job failed."
        else:
            job.status = "done"
