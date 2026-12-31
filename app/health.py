"""Observe video jobs without probing the disc or modifying encoded files."""
from __future__ import annotations

import asyncio
import json
import math
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Callable

from . import hostenv
from .models import FileCheck, Job, RipHealth

POLL_SECONDS = 5


class Activity:
    def __init__(self, now: float, baseline: int | None):
        self.last_change = now
        self.last_growth = now
        self.baseline = baseline
        self.errors = 0 if baseline is not None else None
        self.previous = (None, 0, None)
        self.longest = 0

    def sample(self, now: float, size: int | None, percent: float,
               counter: int | None, phase: str | None = None) -> RipHealth:
        current = (size, percent, phase)
        elapsed = int(now - self.last_change)
        if self.previous[0]:
            elapsed = max(elapsed, int(now - self.last_growth))
        if elapsed >= 60:
            self.longest = max(self.longest, elapsed)
        if self.previous[0] != size:
            self.last_growth = now
        if self.previous != current:
            self.previous = current
            self.last_change = now
        if self.baseline is not None:
            if counter is None or counter < self.baseline + (self.errors or 0):
                # Missing or reset counter. Preserve any errors already observed.
                self.errors = self.errors or None
                self.baseline = None
            else:
                self.errors = counter - self.baseline
        return RipHealth(output_bytes=size, idle_seconds=int(now - self.last_change),
                         write_age_seconds=int(now - self.last_growth) if size else None,
                         longest_pause=self.longest, drive_errors=self.errors)


def _read(path: str, device: str) -> tuple[int | None, int | None]:
    try:
        size = Path(path).stat().st_size
    except OSError:
        size = None
    return size, hostenv.drive_errors(device)


@asynccontextmanager
async def monitor(job: Job, device: str, publish: Callable[[RipHealth], None]):
    """Send periodic SSE updates even when no encoder output arrives."""
    baseline = await asyncio.to_thread(hostenv.drive_errors, device)
    watch = Activity(time.monotonic(), baseline)

    async def sample():
        size, count = await asyncio.to_thread(_read, job.output_path, device)
        publish(watch.sample(time.monotonic(), size, job.percent, count, job.phase))

    async def poll():
        while True:
            await asyncio.sleep(POLL_SECONDS)
            await sample()

    await sample()
    task = asyncio.create_task(poll())
    try:
        yield
    finally:
        task.cancel()
        # Collect the poller's cancellation without swallowing worker shutdown.
        await asyncio.gather(task, return_exceptions=True)
        await sample()


async def _run(*args: str, timeout: int) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return proc.returncode, output
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


async def verify(path: str, expected: int | None) -> FileCheck:
    """Probe then decode every video and audio stream. Never delete the file."""
    result = FileCheck(status="unavailable", detail="Check unavailable", expected_seconds=expected)
    try:
        code, data = await _run(
            "ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
            "-of", "json", path, timeout=30)
        if code:
            return FileCheck(status="failed", detail="Could not open video")
        info = json.loads(data)
        duration = float(info["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError
        result.duration_seconds = duration
        streams = [s["codec_type"] for s in info["streams"]]
        result.audio_tracks = streams.count("audio")
        if "video" not in streams or not result.audio_tracks:
            result.status, result.detail = "failed", "Missing video or audio"
            return result
        code, _ = await _run(
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output_stream",
            "-threads", "2",
            "-i", path, "-map", "0:v", "-map", "0:a", "-f", "null", "-", timeout=1800)
        if code:
            result.status, result.detail = "failed", "Video or audio decode failed"
        else:
            result.status, result.detail = "passed", "Video and audio decoded"
    except (KeyError, ValueError, TypeError):
        result.status, result.detail = "failed", "Invalid media information"
    except asyncio.TimeoutError:
        result.detail = "File check timed out"
    except OSError:
        result.detail = "Could not run ffprobe or FFmpeg"
    if expected and result.duration_seconds and abs(result.duration_seconds - expected) > 5:
        if result.status != "failed":
            result.status = "warning"
        result.detail += ". Runtime differs from scan"
    return result
