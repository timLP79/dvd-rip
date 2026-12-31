import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import health, hostenv
from app.library import Library
from app.models import ContentType, EncoderMode, JobStatus, MovieMetadata, TitleSelection
from app.ripper import Ripper


def test_pause_recovery_and_drive_errors():
    watch = health.Activity(0, 12)
    assert watch.sample(5, 1024, 1, 12).idle_seconds == 0
    paused = watch.sample(70, 1024, 1, 15)
    assert paused.idle_seconds == 65 and paused.drive_errors == 3
    slow = watch.sample(75, 1024, 1.5, 15)
    assert slow.idle_seconds == 0 and slow.write_age_seconds == 70
    resumed = watch.sample(80, 2048, 1.5, 15)
    assert resumed.idle_seconds == 0 and resumed.longest_pause == 75
    assert resumed.output_bytes == 2048 and resumed.drive_errors == 3
    assert watch.sample(85, 2048, 2, 1).drive_errors == 3


def test_unavailable_and_reset_counters():
    assert hostenv.drive_errors('/missing-device') is None
    assert health.Activity(0, None).sample(5, None, 0, 0).drive_errors is None
    assert health.Activity(0, 10).sample(5, None, 0, 9).drive_errors is None


def enqueue(r):
    return r.enqueue(selection=TitleSelection(index=1, audio_tracks=[1], subtitle_tracks=[],
                                                duration_seconds=120),
                     encoder_mode=EncoderMode.QUALITY, content_type=ContentType.MOVIE,
                     movie=MovieMetadata(title="Test"))


@pytest.mark.parametrize("rc", [0, 1, -15])
async def test_terminal_checks(tmp_path, monkeypatch, rc):
    library = Library(str(tmp_path / "library.db"))
    library.init_db()
    r = Ripper(device="/dev/null", output_root=tmp_path, library=library)
    job = enqueue(r)
    async def encode(*args, **kwargs):
        Path(kwargs["output_path"]).write_bytes(b"video")
        return rc
    monkeypatch.setattr(r, "_run_handbrake", encode)
    check = AsyncMock(return_value=health.FileCheck(status="failed", detail="Decode failed"))
    monkeypatch.setattr(health, "verify", check)
    await r._run_job(job.id)
    library.init_db()
    record = library.list_rips(include_unsuccessful=True)[0]
    if rc:
        check.assert_not_awaited()
        assert not Path(job.output_path).exists()
        assert record.status == (JobStatus.FAILED if rc > 0 else JobStatus.CANCELLED)
    else:
        assert Path(job.output_path).exists()
        assert record.status == job.status == JobStatus.DONE
        assert record.health.check.status == "failed"
        assert record.health == job.health
        check.assert_awaited_once_with(job.output_path, 120)


@pytest.mark.parametrize("duration,code,status", [(120, 0, "passed"), (90, 0, "warning"), (120, 1, "failed")])
async def test_verify_all_audio_and_video(monkeypatch, duration, code, status):
    probe = json.dumps({"format": {"duration": str(duration)},
                        "streams": [{"codec_type": k} for k in ["video","audio","audio"]]}).encode()
    run = AsyncMock(side_effect=[(0, probe), (code, b"")])
    monkeypatch.setattr(health, "_run", run)
    result = await health.verify("/test.mp4", 120)
    assert result.status == status
    assert result.duration_seconds == duration and result.audio_tracks == 2
    args = run.await_args.args
    assert "0:v" in args and "0:a" in args and "-xerror" in args


@pytest.mark.parametrize("error", [FileNotFoundError(), asyncio.TimeoutError()])
async def test_unavailable_tools(monkeypatch, error):
    monkeypatch.setattr(health, "_run", AsyncMock(side_effect=error))
    assert (await health.verify("/test.mp4", None)).status == "unavailable"


async def test_checking_published_before_terminal_and_keeps_drive_warnings(tmp_path, monkeypatch):
    r = Ripper(device="/dev/null", output_root=tmp_path)
    job = enqueue(r)
    drive = 10

    async def encode(*args, **kwargs):
        nonlocal drive
        drive += 3
        Path(job.output_path).write_bytes(b"video")
        return 0

    async def check(*args):
        assert r.is_busy() and job.verifying
        assert not await r.cancel(job.id)
        return health.FileCheck(status="passed", detail="Decoded")

    monkeypatch.setattr(hostenv, "drive_errors", lambda device: drive)
    monkeypatch.setattr(r, "_run_handbrake", encode)
    monkeypatch.setattr(health, "verify", check)
    updates = r.subscribe(job.id)
    await anext(updates)
    await r._run_job(job.id)
    events = [event async for event in updates]
    assert events[-2].verifying and not events[-1].verifying
    assert events[-1].health.drive_errors == 3
    assert events[-1].health.check.status == "passed"
    assert events[-1].health.output_bytes == 5
    assert not r.is_busy()


async def test_cancel_during_startup(tmp_path, monkeypatch):
    r = Ripper(device="/dev/null", output_root=tmp_path)
    job = enqueue(r)

    previous = Path(job.output_path)
    previous.write_bytes(b"previous")

    async def resolve():
        assert await r.cancel(job.id)
        return "/dev/null"

    encode = AsyncMock()
    monkeypatch.setattr(r, "_resolve_device", resolve)
    monkeypatch.setattr(r, "_run_handbrake", encode)
    await r._run_job(job.id)
    assert previous.read_bytes() == b"previous"
    encode.assert_not_awaited()
    assert job.status == JobStatus.CANCELLED


@pytest.mark.parametrize("data", [b"{}", b"bad", b'{"format":{"duration":"nan"}}',
                                  b'{"format":{"duration":"42"},"streams":[{"codec_type":"video"}]}'])
async def test_incomplete_probe(monkeypatch, data):
    run = AsyncMock(return_value=(0, data))
    monkeypatch.setattr(health, "_run", run)
    assert (await health.verify("/video.mp4", None)).status == "failed"
    run.assert_awaited_once()


async def test_kill_timed_out_child(monkeypatch):
    from unittest.mock import Mock
    proc = Mock(returncode=None, communicate=AsyncMock(side_effect=asyncio.TimeoutError),
                wait=AsyncMock())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    with pytest.raises(asyncio.TimeoutError):
        await health._run("ffprobe", timeout=1)
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


async def test_periodic_sampling_during_silence(tmp_path, monkeypatch):
    job = enqueue(Ripper(device="/dev/null", output_root=tmp_path))
    seen = asyncio.Event()
    sizes = []

    def publish(sample):
        sizes.append(sample.output_bytes)
        if sample.output_bytes == 100:
            seen.set()

    monkeypatch.setattr(health, "POLL_SECONDS", 0.01)
    async with health.monitor(job, "/dev/null", publish):
        Path(job.output_path).write_bytes(b"x" * 100)
        await asyncio.wait_for(seen.wait(), 2)
    assert sizes[0] is None and sizes[-1] == 100


async def test_short_file_flagged_if_decoder_times_out(monkeypatch):
    data = b'{"format":{"duration":"30"},"streams":[{"codec_type":"video"},{"codec_type":"audio"}]}'
    run = AsyncMock(side_effect=[(0, data), asyncio.TimeoutError()])
    monkeypatch.setattr(health, "_run", run)
    result = await health.verify("/test.mp4", 120)
    assert result.status == "warning"
    assert "timed out" in result.detail and "differs" in result.detail


async def test_completed_output_protected_during_final_sample(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from app.models import RipHealth

    r = Ripper(device="/dev/null", output_root=tmp_path)
    job = enqueue(r)
    previous = Path(job.output_path)
    previous.write_bytes(b"old")

    @asynccontextmanager
    async def monitor(job, device, publish):
        assert Path(job.output_path) != previous
        publish(RipHealth())
        yield
        assert job.verifying
        assert not await r.cancel(job.id)

    async def encode(*args, **kwargs):
        Path(kwargs["output_path"]).write_bytes(b"new")
        return 0

    monkeypatch.setattr(health, "monitor", monitor)
    monkeypatch.setattr(r, "_run_handbrake", encode)
    monkeypatch.setattr(health, "verify", AsyncMock(return_value=health.FileCheck(
        status="passed", detail="Decoded")))
    await r._run_job(job.id)
    assert previous.read_bytes() == b"old"
    assert Path(job.output_path).read_bytes() == b"new"
    assert r._records[job.id].output_path == job.output_path
    assert job.status == JobStatus.DONE


def test_linux_error_counter_uses_device_numbers(monkeypatch):
    import os
    from types import SimpleNamespace

    with monkeypatch.context() as patch:
        patch.setattr(hostenv.sys, "platform", "linux")
        patch.setattr(hostenv.os, "stat", lambda device: SimpleNamespace(st_rdev=os.makedev(11, 3)))
        paths = []
        patch.setattr(Path, "read_text", lambda path: paths.append(path) or "0x2a\n")
        count = hostenv.drive_errors("/dev/sr0")
    assert count == 42
    assert paths == [Path("/sys/dev/block/11:3/device/ioerr_cnt")]


async def test_shutdown_during_monitor_cleanup_propagates(tmp_path):
    job = enqueue(Ripper(device="/dev/null", output_root=tmp_path))

    async def worker():
        async with health.monitor(job, "/dev/null", lambda _: None):
            # Shutdown lands while the context manager awaits its polling task.
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(worker())
