"""In-memory playlist job lifecycle (start, idempotent lookup, cleanup, cancel)."""

import asyncio

import pytest

from born_portal.tool.jobs import PlaylistJobs


def _run(coro):
    return asyncio.run(coro)


def test_job_runs_in_the_background_and_keeps_its_result():
    async def main():
        jobs = PlaylistJobs()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def work(job):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            job.completed = job.total
            return {"id": "pl1", "url": "https://open.spotify.com/playlist/pl1"}

        job, created = jobs.start_or_get(
            user="me@example.com",
            session="sid",
            request_key="key",
            total=2,
            work=work,
        )
        assert created is True
        await started.wait()

        running = jobs.get(job.id)
        assert running is not None
        assert running.status == "running"
        assert running.result is None

        release.set()
        assert job.task is not None
        await job.task

        done = jobs.get(job.id)
        assert done is not None
        assert done.status == "done"
        assert done.completed == 2
        assert done.result is not None
        assert done.result["id"] == "pl1"

        # Reading the result does not remove it; it stays until access is
        # disabled.
        assert jobs.get(job.id) is done
        assert jobs.find_for_request("sid", "key") is done
        assert calls == 1

    _run(main())


def test_the_same_request_returns_the_same_job():
    async def main():
        jobs = PlaylistJobs()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def work(job):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"id": "pl1"}

        first, created = jobs.start_or_get(
            user="me@example.com",
            session="sid",
            request_key="same",
            total=1,
            work=work,
        )
        assert created is True
        await started.wait()

        again, created = jobs.start_or_get(
            user="me@example.com",
            session="sid",
            request_key="same",
            total=1,
            work=work,
        )
        assert created is False
        assert again is first
        assert calls == 1

        # A different request, or the same one in another session, is a
        # different job.
        other, created = jobs.start_or_get(
            user="me@example.com",
            session="sid",
            request_key="different",
            total=1,
            work=work,
        )
        assert created is True
        assert other.id != first.id
        other_session, created = jobs.start_or_get(
            user="me@example.com",
            session="other-sid",
            request_key="same",
            total=1,
            work=work,
        )
        assert created is True
        assert other_session.id != first.id

        release.set()
        for job in (first, other, other_session):
            assert job.task is not None
            await job.task
        assert calls == 3

    _run(main())


def test_failed_job_records_an_error_for_the_response():
    async def main():
        jobs = PlaylistJobs()

        async def work(job):
            raise RuntimeError("Spotify said no")

        job, _ = jobs.start_or_get(
            user="me@example.com",
            session="sid",
            request_key="key",
            total=1,
            work=work,
        )
        assert job.task is not None
        await job.task

        failed = jobs.get(job.id)
        assert failed is not None
        assert failed.status == "error"
        assert failed.error == "Spotify said no"
        # Repeated reads keep returning the same failure.
        assert jobs.find_for_request("sid", "key") is failed

    _run(main())


def test_disable_cancels_and_forgets_that_users_jobs():
    async def main():
        jobs = PlaylistJobs()
        started = asyncio.Event()

        async def work(job):
            started.set()
            await asyncio.Event().wait()  # Run until cancelled.

        job, _ = jobs.start_or_get(
            user="me@example.com",
            session="sid",
            request_key="key",
            total=1,
            work=work,
        )
        other, _ = jobs.start_or_get(
            user="other@example.com",
            session="other-sid",
            request_key="key",
            total=1,
            work=work,
        )
        await started.wait()

        assert jobs.cancel_for_user("me@example.com") == 1
        assert jobs.get(job.id) is None
        assert jobs.find_for_request("sid", "key") is None
        assert jobs.get(other.id) is not None

        with pytest.raises(asyncio.CancelledError):
            assert job.task is not None
            await job.task

        assert jobs.cancel_for_session("other-sid") == 1
        assert jobs.get(other.id) is None

        with pytest.raises(asyncio.CancelledError):
            assert other.task is not None
            await other.task

    _run(main())


def test_jobs_are_only_visible_to_their_owner_at_the_route_layer():
    # The route compares job.user and job.session with the token's; this locks
    # in the fields the check relies on.
    async def main():
        jobs = PlaylistJobs()

        async def work(job):
            return {}

        job, _ = jobs.start_or_get(
            user="me@example.com",
            session="sid",
            request_key="key",
            total=0,
            work=work,
        )
        assert job.task is not None
        await job.task
        found = jobs.get(job.id)
        assert found is not None
        assert found.user == "me@example.com"
        assert found.session == "sid"

    _run(main())
