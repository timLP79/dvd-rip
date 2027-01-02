"""Job queue and HandBrake subprocess orchestration.

A single background worker processes one rip at a time. We only have one optical drive and
one GPU; running rips in parallel just thrashes both, so serializing is the right default.

Progress is parsed from HandBrakeCLI's stdout (the plain-text 'Encoding: task ... %' lines)
and published to per-job asyncio.Queues that the SSE endpoint subscribes to.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shlex
import time
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Deque, Optional

from .models import (
    ContentType,
    EncoderMode,
    Job,
    JobStatus,
    MovieMetadata,
    RipRecord,
    TitleSelection,
    TVMetadata,
    CDRipRequest,
)
from .library import Library
from .paths import audiobook_path, movie_path, sanitize, tv_episode_path, unique_path
from .presets import build_handbrake_args
from .push import PushSender
from . import bluray, cd, health

log = logging.getLogger(__name__)

# Matches:  Encoding: task 1 of 1, 12.34 % (45.67 fps, avg 50.00 fps, ETA 00h05m23s)
_PROGRESS_RE = re.compile(
    r"Encoding:\s*task\s+\d+\s+of\s+\d+,\s+(?P<pct>\d+\.\d+)\s*%"
    r"(?:\s+\((?P<fps>\d+\.\d+)\s*fps,\s*avg\s*[\d.]+\s*fps,"
    r"\s*ETA\s*(?P<h>\d+)h(?P<m>\d+)m(?P<s>\d+)s\))?"
)

_MAX_FINISHED_JOBS = 50


class Ripper:
    """Owns the job queue, the worker task, and progress fanout."""

    def __init__(self, *, device: str, output_root: Path, library: Optional[Library] = None,
                 scratch_dir: str = "/data/scratch", push: Optional[PushSender] = None,
                 device_provider: Optional[Callable[[], Awaitable[str]]] = None):
        self.device = device
        # macOS has no stable optical device path (see hostenv), so the device is
        # re-resolved when a job starts rather than pinned at construction —
        # otherwise a drive plugged in after startup would never be found. Left
        # None on Linux, where `device` is a fixed configured path.
        self.device_provider = device_provider
        self.output_root = output_root
        self.library = library
        self.scratch_dir = scratch_dir
        self.push = push
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._jobs: dict[str, Job] = {}
        self._active_requests: dict[str, tuple] = {}
        self._job_order: list[str] = []
        self._selections: dict[str, tuple[TitleSelection, EncoderMode, str, bool, str]] = {}
        self._records: dict[str, RipRecord] = {}
        self._cd_requests: dict[str, CDRipRequest] = {}
        self._subscribers: dict[str, list[asyncio.Queue[Job]]] = {}
        self._current_process: Optional[asyncio.subprocess.Process] = None
        self._current_job_id: Optional[str] = None
        self._worker_task: Optional[asyncio.Task[None]] = None
        self._cancelling: set[str] = set()
        # Strong refs to fire-and-forget push-notify tasks. asyncio keeps only a
        # weak ref to tasks, so an un-retained create_task() can be garbage-collected
        # mid-flight — silently dropping the notification before its send completes.
        self._notify_tasks: set[asyncio.Task] = set()

    async def _resolve_device(self) -> str:
        """The optical device to use for the job about to run.

        Refreshes the cached value so the UI's displayed device and any later job
        agree with what was actually used.
        """
        if self.device_provider is None:
            return self.device
        self.device = await self.device_provider()
        return self.device

    async def start(self) -> None:
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker(), name="ripper-worker")
            self._worker_task.add_done_callback(self._worker_finished)

    def _worker_finished(self, task: asyncio.Task[None]) -> None:
        error = None if task.cancelled() else task.exception()
        if task is not self._worker_task:
            return  # stopped or already replaced by a new submission
        log.warning("Rip worker stopped unexpectedly", exc_info=error)
        if not self._queue.empty():
            self._ensure_worker()

    def _matching_job(self, request_key: tuple) -> Optional[Job]:
        # Both enqueue paths run synchronously on the single worker's event loop.
        # No other submission can intervene between this lookup and _queue_job.
        for job_id, key in self._active_requests.items():
            if key == request_key:
                return self._jobs[job_id]
        return None

    def _queue_job(self, job_id: str, request_key: tuple) -> None:
        self._active_requests[job_id] = request_key
        self._queue.put_nowait(job_id)
        # None means start() has not run or shutdown is intentional.
        if self._worker_task is not None:
            self._ensure_worker()
        self._trim_finished()

    async def stop(self) -> None:
        task, self._worker_task = self._worker_task, None
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def enqueue(
        self,
        *,
        selection: TitleSelection,
        encoder_mode: EncoderMode,
        content_type: ContentType,
        burn_forced: bool = True,
        disc_format: str = "dvd",
        disc_label: str = "",
        movie: Optional[MovieMetadata] = None,
        tv: Optional[TVMetadata] = None,
    ) -> Job:
        # Blu-ray outputs MKV so the disc's PGS subtitles embed as soft/selectable
        # tracks (MP4 can't carry PGS); DVD stays MP4.
        ext = "mkv" if disc_format == "bluray" else "mp4"
        if content_type is ContentType.MOVIE:
            if movie is None:
                raise ValueError("movie metadata required for content_type=movie")
            output_path = movie_path(
                self.output_root,
                title=movie.title,
                year=movie.year,
                part_index=selection.part_index,
                ext=ext,
            )
        else:
            if tv is None:
                raise ValueError("tv metadata required for content_type=tv")
            if selection.episode_number is None:
                raise ValueError("episode_number required for TV titles")
            output_path = tv_episode_path(
                self.output_root,
                show=tv.show,
                season=tv.season,
                episode=selection.episode_number,
                ext=ext,
            )

        # Match the requested destination before unique_path adds a suffix.
        # Match HandBrake's track 1 fallback and preserve explicit track order.
        request_key = (
            disc_format, disc_label, output_path, selection.index, encoder_mode, burn_forced,
            tuple(selection.audio_tracks or [1]), tuple(selection.subtitle_tracks),
        )
        existing = self._matching_job(request_key)
        if existing is not None:
            return existing
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path = unique_path(output_path)

        job_id = secrets.token_hex(6)
        job = Job(
            id=job_id,
            title_index=selection.index,
            output_path=str(output_path),
            status=JobStatus.QUEUED,
        )
        self._jobs[job_id] = job
        self._job_order.append(job_id)
        self._selections[job_id] = (selection, encoder_mode, str(output_path), burn_forced, disc_format)
        self._subscribers[job_id] = []
        self._records[job_id] = RipRecord(
            content_type=content_type,
            title=(movie.title if content_type is ContentType.MOVIE else tv.show),  # type: ignore[union-attr]
            year=(movie.year if movie else None),
            season=(tv.season if tv else None),
            episode=(selection.episode_number if content_type is ContentType.TV else None),
            tmdb_id=(movie.tmdb_id if movie else (tv.tmdb_id if tv else None)),
            output_path=str(output_path),
            encoder_mode=encoder_mode,
            burn_forced=burn_forced,
            disc_format=disc_format,
            aspect=selection.aspect,
            status=JobStatus.QUEUED,
        )
        self._queue_job(job_id, request_key)
        return job

    def enqueue_cd(self, *, request: CDRipRequest) -> Job:
        request_key = ("cd", request)
        existing = self._matching_job(request_key)
        if existing is not None:
            return existing
        # Display path = the album/book folder (one disc = one queue job).
        if request.mode == "audiobook":
            folder = audiobook_path(
                self.output_root, author=request.creator, book=request.title,
                disc_number=request.disc_number, total_discs=request.total_discs).parent
        else:
            folder = self.output_root / "Music" / sanitize(request.creator) / sanitize(request.title)
        job_id = secrets.token_hex(6)
        job = Job(id=job_id, title_index=request.disc_number,
                  output_path=str(folder), status=JobStatus.QUEUED)
        self._jobs[job_id] = job
        self._job_order.append(job_id)
        self._cd_requests[job_id] = request
        self._subscribers[job_id] = []
        self._records[job_id] = RipRecord(
            content_type=ContentType(request.mode),
            title=request.title,
            artist=request.creator,
            year=request.year,
            output_path=str(folder),
            disc_format="cd",
            status=JobStatus.QUEUED,
        )
        self._queue_job(job_id, request_key)
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def is_busy(self) -> bool:
        """True while a rip is actively running (the optical drive is in use)."""
        return self._current_job_id is not None

    def list_jobs(self) -> list[Job]:
        return [self._jobs[jid] for jid in self._job_order if jid in self._jobs]

    async def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job:
            return False
        if job.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
            return False
        if job.verifying:
            return False
        if job_id == self._current_job_id and (
            self._current_process is not None or job_id in self._selections
        ):
            self._cancelling.add(job_id)
            if self._current_process is None:
                return True
            try:
                self._current_process.terminate()
            except ProcessLookupError:
                pass
            return True
        self._update(job_id, status=JobStatus.CANCELLED)
        return True

    async def subscribe(self, job_id: str) -> AsyncIterator[Job]:
        job = self._jobs.get(job_id)
        if not job:
            return
        # Keep the last progress snapshot (including verification) and the result.
        queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=2)
        subscribers = self._subscribers[job_id]
        subscribers.append(queue)
        try:
            initial = job.model_copy()
            yield initial
            if initial.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
                return
            while True:
                update = await queue.get()
                yield update
                if update.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
                    return
        finally:
            # History may have evicted the job while the client was reading.
            subscribers.remove(queue)

    async def _worker(self) -> None:
        # Cleanup can turn cancellation into a regular exception. Once stop()
        # detaches us, never take another job, even if that exception was caught.
        while self._worker_task is asyncio.current_task():
            job_id = await self._queue.get()
            job = self._jobs.get(job_id)
            if not job or job.status == JobStatus.CANCELLED:
                continue
            try:
                await self._run_job(job_id)
            except asyncio.CancelledError:
                if self._worker_task is asyncio.current_task():
                    error = "Rip worker stopped unexpectedly."
                    self._update(job_id, status=JobStatus.FAILED, verifying=False,
                                 phase=None, error=error)
                    self._save_record(job_id, JobStatus.FAILED, error=error)
                raise
            except Exception as exc:
                log.exception("Unhandled error in rip job %s", job_id)
                self._update(job_id, status=JobStatus.FAILED, verifying=False,
                             phase=None, error=str(exc))
                self._save_record(job_id, JobStatus.FAILED, error=str(exc))

    async def _run_job(self, job_id: str) -> None:
        if job_id in self._cd_requests:
            await self._run_cd_job(job_id)
            return
        selection, encoder_mode, output_path, burn_forced, disc_format = self._selections[job_id]
        started = time.monotonic()
        job = self._jobs[job_id]
        self._current_job_id = job_id
        log.info("starting %s rip job %s", disc_format, job_id)
        self._update(job_id, status=JobStatus.RUNNING)
        tail: Deque[str] = deque(maxlen=25)
        mkv_path = None
        try:
            device = await self._resolve_device()
            # An earlier queued job could have claimed the destination after enqueue.
            output_path = str(unique_path(Path(output_path)))
            self._records[job_id].output_path = output_path
            self._update(job_id, output_path=output_path)
            async with health.monitor(job, device, lambda h: self._update(job_id, health=h)):
                if disc_format == "bluray" and job_id not in self._cancelling:
                    self._update(job_id, phase="Analyzing disc")
                    try:
                        mkv_path = await bluray.decrypt_title(
                            device, selection.index, self.scratch_dir,
                            on_progress=lambda p: self._update(job_id, percent=p),
                            on_stage=lambda label: self._update(job_id, phase=label, percent=0.0),
                            register_proc=lambda proc: self._register_video_proc(job_id, proc),
                        )
                    except Exception as exc:
                        _sweep_scratch(self.scratch_dir)
                        if job_id not in self._cancelling:
                            raise RuntimeError(_friendly_makemkv_error(str(exc))) from exc
                    finally:
                        self._current_process = None
                    self._update(job_id, phase="Encoding video", percent=0.0)
                rc = None
                if job_id not in self._cancelling:
                    rc = await self._run_handbrake(
                        job_id, input_file=str(mkv_path) if mkv_path else None,
                        output_path=output_path, selection=selection, encoder_mode=encoder_mode,
                        burn_forced=burn_forced, tail=tail)
                    if rc == 0 and job_id not in self._cancelling:
                        # Close the cancellation window before the final monitor sample.
                        self._update(job_id, verifying=True, phase="Checking video and audio",
                                     percent=100.0, fps=None, eta_seconds=None)

            if rc != 0 or job_id in self._cancelling:
                if rc is not None:
                    _cleanup_partial(output_path)
                cancelled = rc is None or rc < 0 or job_id in self._cancelling
                status = JobStatus.CANCELLED if cancelled else JobStatus.FAILED
                error = None if cancelled else "\n".join([f"HandBrakeCLI exited with code {rc}", *tail])
                self._update(job_id, status=status, phase=None, error=error)
                self._save_record(job_id, status, error=error)
                return

            elapsed = int(time.monotonic() - started)
            try:
                check = await health.verify(output_path, selection.duration_seconds)
            except Exception:
                log.exception("File verification unavailable for job %s", job_id)
                check = health.FileCheck(status="unavailable", detail="File check interrupted")
            result = job.health.model_copy(update={"check": check})
            self._update(job_id, status=JobStatus.DONE, verifying=False, phase=None, health=result)
            self._save_record(job_id, JobStatus.DONE, rip_seconds=elapsed)
        finally:
            self._current_process = None
            self._current_job_id = None
            self._cancelling.discard(job_id)
            if mkv_path is not None:
                try:
                    Path(mkv_path).unlink(missing_ok=True)
                except OSError:
                    pass

    def _register_video_proc(self, job_id: str, proc: asyncio.subprocess.Process) -> None:
        self._current_process = proc
        if proc is not None and job_id in self._cancelling:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

    async def _run_handbrake(self, job_id: str, *, input_file: Optional[str], output_path: str,
                             selection: TitleSelection, encoder_mode: EncoderMode,
                             burn_forced: bool, tail: Deque[str]) -> int:
        args = build_handbrake_args(
            device=self.device,
            title_index=selection.index,
            output_path=output_path,
            audio_tracks=selection.audio_tracks,
            subtitle_tracks=selection.subtitle_tracks,
            burn_forced=burn_forced,
            encoder_mode=encoder_mode,
            input_file=input_file,
        )
        log.info("handbrake job %s: %s", job_id, shlex.join(args))
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self._register_video_proc(job_id, proc)
        try:
            await self._consume_progress(job_id, proc, tail)
            return await proc.wait()
        except asyncio.CancelledError:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.communicate()
            if proc.returncode:
                _cleanup_partial(output_path)
            raise
        finally:
            self._current_process = None

    async def _run_cd_job(self, job_id: str) -> None:
        request = self._cd_requests[job_id]
        started = time.monotonic()
        self._update(job_id, status=JobStatus.RUNNING, phase="Starting", percent=0.0)
        self._current_job_id = job_id
        try:
            written = await cd.rip_disc(
                await self._resolve_device(), mode=request.mode, output_root=self.output_root,
                creator=request.creator, title=request.title, year=request.year,
                disc_number=request.disc_number, total_discs=request.total_discs,
                tracks=request.tracks, scratch_dir=self.scratch_dir,
                split=request.split_tracks,
                on_progress=lambda p: self._update(job_id, percent=p),
                on_stage=lambda s: self._update(job_id, phase=s),
                register_proc=lambda pr: setattr(self, "_current_process", pr),
            )
        except Exception as exc:
            _sweep_scratch_wavs(self.scratch_dir)
            if job_id in self._cancelling or self._jobs[job_id].status == JobStatus.CANCELLED:
                self._update(job_id, status=JobStatus.CANCELLED, phase=None)
                self._save_record(job_id, JobStatus.CANCELLED)
            else:
                msg = str(exc)
                self._update(job_id, status=JobStatus.FAILED, phase=None, error=msg)
                self._save_record(job_id, JobStatus.FAILED, error=msg)
            return
        finally:
            self._current_process = None
            self._current_job_id = None
            self._cancelling.discard(job_id)
        elapsed = int(time.monotonic() - started)
        record = self._records.get(job_id)
        if record is not None:
            try:
                record.file_size_bytes = sum(p.stat().st_size for p in written)
            except OSError:
                record.file_size_bytes = None
        self._update(job_id, status=JobStatus.DONE, phase=None, percent=100.0)
        self._save_record(job_id, JobStatus.DONE, rip_seconds=elapsed)

    async def _consume_progress(
        self,
        job_id: str,
        proc: asyncio.subprocess.Process,
        tail: Deque[str],
    ) -> None:
        # HandBrakeCLI emits "Encoding: task X of Y, P.PP %" lines terminated
        # with \r so they overwrite each other in a terminal. asyncio's
        # readline() blocks until \n — so we must read raw chunks and split
        # on either \r or \n ourselves, otherwise the UI sits at 0% the entire
        # rip even though encoding is happening.
        assert proc.stdout is not None
        buffer = bytearray()
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                if buffer:
                    self._handle_line(job_id, buffer.decode(errors="replace"), tail)
                return
            buffer.extend(chunk)
            while True:
                # Find the earliest \r or \n in the buffer.
                idx = -1
                for i, b in enumerate(buffer):
                    if b == 0x0a or b == 0x0d:
                        idx = i
                        break
                if idx < 0:
                    break
                line = bytes(buffer[:idx])
                del buffer[: idx + 1]
                if line:
                    self._handle_line(job_id, line.decode(errors="replace"), tail)

    def _handle_line(self, job_id: str, line: str, tail: Deque[str]) -> None:
        match = _PROGRESS_RE.search(line)
        if not match:
            # Not a progress tick — keep it for failure diagnostics. HandBrake's
            # actual error (decryption, disk full, no audio) lands here.
            stripped = line.strip()
            if stripped:
                tail.append(stripped)
            return
        pct = float(match.group("pct"))
        fps = float(match.group("fps")) if match.group("fps") else None
        eta: Optional[int] = None
        if match.group("h") is not None:
            eta = (
                int(match.group("h")) * 3600
                + int(match.group("m")) * 60
                + int(match.group("s"))
            )
        self._update(job_id, percent=pct, fps=fps, eta_seconds=eta)

    def _save_record(
        self,
        job_id: str,
        status: JobStatus,
        *,
        rip_seconds: Optional[int] = None,
        error: Optional[str] = None,
    ) -> None:
        """Persist a finished job to the library. Best-effort: never crash the worker."""
        if self.library is None:
            return
        record = self._records.get(job_id)
        if record is None:
            return
        if job_id in self._jobs:
            record.health = self._jobs[job_id].health
        record.status = status
        record.error = error
        record.rip_seconds = rip_seconds
        if status is JobStatus.DONE and record.file_size_bytes is None:
            try:
                record.file_size_bytes = os.path.getsize(record.output_path)
            except OSError:
                record.file_size_bytes = None
        try:
            self.library.record_rip(record)
        except Exception:
            log.exception("failed to record rip %s to library", job_id)
        if self.push is not None and self.push.enabled:
            try:
                task = asyncio.get_running_loop().create_task(self.push.notify(record))
            except RuntimeError:
                pass  # no running loop (e.g. a unit test calling _save_record directly)
            else:
                # Retain a strong reference until the task finishes, else it can be
                # garbage-collected before the send completes (asyncio weak-ref footgun).
                self._notify_tasks.add(task)
                task.add_done_callback(self._notify_tasks.discard)

    def _update(self, job_id: str, **fields: object) -> None:
        job = self._jobs.get(job_id)
        if not job:
            return
        for key, value in fields.items():
            setattr(job, key, value)
        if job.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
            self._active_requests.pop(job_id, None)
        snapshot = job.model_copy()
        for queue in self._subscribers.get(job_id, []):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(snapshot)

    def _trim_finished(self) -> None:
        finished = [
            jid for jid in self._job_order
            if self._jobs.get(jid)
            and self._jobs[jid].status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED)
        ]
        excess = len(finished) - _MAX_FINISHED_JOBS
        if excess <= 0:
            return
        for jid in finished[:excess]:
            self._jobs.pop(jid, None)
            self._selections.pop(jid, None)
            self._records.pop(jid, None)
            self._subscribers.pop(jid, None)
            self._cd_requests.pop(jid, None)
            try:
                self._job_order.remove(jid)
            except ValueError:
                pass


def _cleanup_partial(path_str: str) -> None:
    """Remove a partial output file from a cancelled or failed job.

    HandBrake writes the MP4 progressively, but only finalizes the moov atom
    (and applies faststart) on clean exit. A non-zero exit leaves an
    unplayable file regardless of size, so we delete it unconditionally
    rather than letting hundreds of MB of garbage accumulate in the library.
    """
    try:
        Path(path_str).unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not remove partial output (%s, errno %s)",
                    type(exc).__name__, exc.errno)


def _sweep_scratch(scratch_dir: str) -> None:
    """Remove any leftover .mkv files from a failed/cancelled decrypt (single worker,
    so scratch only ever holds the current job's output)."""
    try:
        for mkv in Path(scratch_dir).glob("*.mkv"):
            mkv.unlink(missing_ok=True)
    except OSError:
        pass


def _sweep_scratch_wavs(scratch_dir: str) -> None:
    """Remove leftover .wav files from a failed/cancelled CD rip."""
    try:
        for wav in Path(scratch_dir).glob("*.wav"):
            wav.unlink(missing_ok=True)
    except OSError:
        pass


def _friendly_makemkv_error(raw: str) -> str:
    """Map known makemkvcon failures to actionable messages."""
    low = raw.lower()
    if any(k in low for k in ("registration", "evaluation", "expired", "app_key", "key ")):
        return ("MakeMKV beta key missing or expired — update MAKEMKV_APP_KEY in .env "
                "(get the current free beta key from the MakeMKV forum) and restart.\n\n" + raw)
    return raw
