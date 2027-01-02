"""Failure and backpressure checks without a real drive or encoder."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app import cd, ripper
from app.models import (
    CDRipRequest, ContentType, EncoderMode, JobStatus, MovieMetadata, TitleSelection,
)


@pytest.fixture
def worker(tmp_path):
    return ripper.Ripper(device="/dev/null", output_root=tmp_path, scratch_dir=str(tmp_path))


def video(worker, index=1):
    return worker.enqueue(
        selection=TitleSelection(index=index, audio_tracks=[1], subtitle_tracks=[]),
        encoder_mode=EncoderMode.QUALITY, content_type=ContentType.MOVIE,
        movie=MovieMetadata(title="Example"),
    )


def audio(worker, index=1):
    return worker.enqueue_cd(request=CDRipRequest(
        mode="music", creator="Artist", title="Album", tracks=[{"number": index}],
    ))


@pytest.mark.parametrize("submit", [video, audio])
async def test_lost_idle_worker_recovers_once_on_submission(worker, monkeypatch, submit):
    seen = asyncio.Queue()
    monkeypatch.setattr(worker, "_run_job", seen.put)
    await worker.start()
    try:
        old = worker._worker_task
        await asyncio.sleep(0)
        old.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old
        first = submit(worker)
        replacement = worker._worker_task
        second = submit(worker, index=2)
        assert replacement is not old and worker._worker_task is replacement
        assert await asyncio.wait_for(seen.get(), 1) == first.id
        assert await asyncio.wait_for(seen.get(), 1) == second.id
        assert seen.empty()
    finally:
        await worker.stop()


async def test_worker_loss_during_job_releases_drive_and_continues_queue(worker, monkeypatch):
    started = asyncio.Event()

    async def rip(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(cd, "rip_disc", rip)
    encode = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_run_handbrake", encode)
    await worker.start()
    try:
        first, second = audio(worker), video(worker)
        await asyncio.wait_for(started.wait(), 1)
        old = worker._worker_task
        old.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old
        assert first.status == JobStatus.FAILED
        async with asyncio.timeout(2):
            events = [event async for event in worker.subscribe(second.id)]
        assert events[-1].status == JobStatus.FAILED
        encode.assert_awaited_once()
        assert not worker.is_busy()
    finally:
        await worker.stop()


@pytest.mark.parametrize("source", ["video", "cd"])
async def test_interrupted_worker_reaps_child_before_next_job(worker, monkeypatch, source):
    started = asyncio.Event()
    proc = Mock(returncode=None)

    async def read(*args):
        started.set()
        await asyncio.Event().wait()

    async def communicate():
        if not proc.kill.called:
            await read()
        proc.returncode = -9
        return b"", None

    proc.stdout.read = read
    proc.communicate = communicate
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

    async def rip(*args, **kwargs):
        if source == "cd" and not started.is_set():
            await cd._spawn(["reader"], register_proc=kwargs["register_proc"])
        assert proc.returncode == -9
        return []

    monkeypatch.setattr(cd, "rip_disc", rip)
    await worker.start()
    try:
        first = video(worker) if source == "video" else audio(worker)
        second = audio(worker, index=2)
        await asyncio.wait_for(started.wait(), 2)
        if source == "video":
            Path(first.output_path).write_bytes(b"partial")
        worker._worker_task.cancel()
        async with asyncio.timeout(2):
            events = [event async for event in worker.subscribe(second.id)]
        assert events[-1].status == JobStatus.DONE
        proc.kill.assert_called_once()
        assert first.status == JobStatus.FAILED
        assert not Path(first.output_path).exists()
    finally:
        await worker.stop()


async def test_deliberate_stop_does_not_revive_worker(worker, monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(worker, "_run_job", run)
    await worker.start()
    video(worker)
    await worker.stop()
    audio(worker)
    await asyncio.sleep(0)
    run.assert_not_awaited()
    assert worker._worker_task is None or worker._worker_task.done()


@pytest.mark.parametrize("status", [JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED])
async def test_slow_listener_keeps_latest_progress_and_terminal(worker, status):
    job = video(worker)
    slow, fast = worker.subscribe(job.id), worker.subscribe(job.id)
    for stream in (slow, fast):
        assert (await anext(stream)).status == JobStatus.QUEUED
    worker._update(job.id, status=JobStatus.RUNNING)
    for i in range(1000):
        worker._update(job.id, percent=i / 10)
    assert all(q.qsize() <= 2 for q in worker._subscribers[job.id])
    assert (await anext(fast)).status == JobStatus.RUNNING
    await fast.aclose()
    worker._update(job.id, status=status)
    events = [event async for event in slow]
    assert events[-2].percent == 99.9
    assert events[-1].status == status
    assert worker._subscribers[job.id] == []
    assert [e.status async for e in worker.subscribe(job.id)] == [status]


async def test_subscriber_can_finish_after_history_eviction(worker, monkeypatch):
    monkeypatch.setattr(ripper, "_MAX_FINISHED_JOBS", 0)
    job = video(worker)
    stream = worker.subscribe(job.id)
    await anext(stream)
    worker._update(job.id, status=JobStatus.DONE)
    audio(worker)
    assert worker.get(job.id) is None
    assert [e.status async for e in stream] == [JobStatus.DONE]
    assert job.id not in worker._subscribers


@pytest.mark.parametrize("rc,status", [(1, JobStatus.FAILED), (-15, JobStatus.CANCELLED)])
async def test_cleanup_failure_warns_without_disclosing_path(worker, monkeypatch, caplog, rc, status):
    job = video(worker)
    monkeypatch.setattr(worker, "_run_handbrake", AsyncMock(return_value=rc))
    monkeypatch.setattr(Path, "unlink", Mock(side_effect=PermissionError(13, "denied", job.output_path)))
    await worker._run_job(job.id)
    assert job.status == status
    assert "partial" in caplog.text.lower() and "PermissionError" in caplog.text
    assert job.output_path not in caplog.text


async def test_stop_does_not_consume_more_jobs_if_cleanup_raises(worker, monkeypatch):
    started = asyncio.Event()
    seen = []

    async def run(job_id):
        seen.append(job_id)
        if len(seen) > 1:
            raise asyncio.CancelledError  # fail the assertion below without hanging
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise OSError("cleanup failed")

    monkeypatch.setattr(worker, "_run_job", run)
    await worker.start()
    first, second = video(worker), audio(worker)
    await asyncio.wait_for(started.wait(), 1)
    async with asyncio.timeout(1):
        await worker.stop()
    assert seen == [first.id]
    assert second.status == JobStatus.QUEUED


async def test_ordinary_job_exception_keeps_same_worker(worker, monkeypatch):
    async def run(job_id):
        if job_id == first.id:
            raise RuntimeError("synthetic failure")
        worker._update(job_id, status=JobStatus.DONE)

    monkeypatch.setattr(worker, "_run_job", run)
    first, second = video(worker), audio(worker)
    await worker.start()
    try:
        original = worker._worker_task
        async with asyncio.timeout(2):
            events = [event async for event in worker.subscribe(second.id)]
        assert first.status == JobStatus.FAILED
        assert events[-1].status == JobStatus.DONE
        assert worker._worker_task is original and not original.done()
    finally:
        await worker.stop()
