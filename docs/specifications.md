# DVD Rip product specifications

This is the current behavior reference. The dated designs below explain earlier decisions. Where they differ, use this document and the linked GitHub issue for proposed changes. Update this reference alongside changes to user-visible behavior, deployment, APIs or stored data. Follow the [contribution process](contributing.md) for acceptance and release evidence.

## Runtime and boundaries

- Run one FastAPI process and one serial worker per drive. Linux uses Docker Compose. CPU Quality uses x264 by default. NVIDIA Speed requires the opt-in Compose override, a supported HandBrake encoder and a successful synthetic probe. A failed probe hides Speed and rejects explicit requests. macOS uses native tools with Quality only. See [setup](../README.md) and [hardware validation](https://github.com/timLP79/dvd-rip/issues/12).
- Resolve the device for each scan and job. A scan owns the drive exclusively. Reject competing scans or rip submissions during a scan with HTTP 409. Opening the app during a rip must leave the drive alone. Cancelling a scan releases the drive after the subprocess stops.
- Keep credentials in the local environment. Use the configured session protection for pages, API and progress streams. Keep private configuration and media outside version control. The app stores history in SQLite and keeps the live queue in memory. Verify the queue is empty before stopping or recreating the container.

### Failure recovery and progress

- While a rip request is pending, disable its submit button. Repeated requests for queued or running work reuse the existing job. After a job finishes, fails or is cancelled, the same request can start a new job.
- `POST /api/rip` matches each title by disc format and label, requested destination before filename suffixes, title number, ordered audio and subtitle selections, encoder and forced subtitle option. An empty audio selection defaults to track 1. `POST /api/cd/rip` matches the complete validated CD request, including the disc ID when supplied.
- Both endpoints return distinct `job_ids` in request order and list previously active matches in `reused_job_ids`. A partially overlapping batch queues only new work. Matching uses submitted data alone. Labels can repeat, especially the generic Blu-ray label. Keep the disc in the drive until its jobs finish.
- If the worker stops unexpectedly, mark an interrupted rip as failed and release the drive before starting the next queued video or CD job. If the queue is empty, recover on the next submission. Intentional shutdown leaves the worker stopped. The queue does not survive a process restart.
- Keep at most two pending snapshots per progress listener. A slow client can skip intermediate progress but still receives the last update before completion and the final result, including failure or cancellation. A connected listener can finish after the job leaves recent history.
- An incomplete or malformed HandBrake title set returns no titles and a warning to rescan. A failed attempt to remove a partial output logs a warning without revealing the media path or changing the job result.

## Media and acceptance

| Area | Behavior to verify | Design history |
| --- | --- | --- |
| DVD | Scan titles, map movies or episodes, choose audio and subtitles, encode MP4 and preserve Plex filenames. | [DVD](superpowers/specs/2026-05-18-dvd-rip-design.md) |
| Blu-ray | Analyze with MakeMKV, decrypt to scratch, encode MKV with selectable subtitles and clean scratch on exit. Show the current phase. | [Blu-ray](superpowers/specs/2026-06-16-bluray-support-design.md) |
| CD | Detect the audio TOC and use exact disc-ID metadata. Music produces per-track FLAC. Audiobooks default to one MP3 per disc with optional title splitting. | [Audio CD](superpowers/specs/2026-07-04-cd-rip-design.md) |
| Concurrency | Exercise a busy drive, overlapping scans, cancellation, timeout and a subsequent successful request. | [Scan coordination](superpowers/specs/2026-07-05-scan-concurrency-guard-design.md) |
| Jobs | Retrieve session jobs and subscribe to per-job server-sent events. Preserve phase, percentage, frame rate, ETA and terminal state. Verify phone layout and opt-in notifications. | [Phone progress](superpowers/specs/2026-06-18-phone-progress-tracking-design.md) |
| Library | Record outcomes, warn on duplicates and backfill existing video files. Preserve metadata, older rows and unknown aspect values during additive migrations. | [Ledger](superpowers/specs/2026-06-15-movie-library-database-design.md) and [aspect](superpowers/specs/2026-06-19-aspect-ratio-design.md) |
| Search | Default to completed entries. Filter titles, format, aspect, type, status and dates before pagination. Preserve phone usability. | [Filters](superpowers/specs/2026-06-19-library-filtering-pagination-design.md) |

The [open issues](https://github.com/timLP79/dvd-rip/issues) record known gaps and proposed work. Use synthetic or mocked tests for routine CI and record real drive, disc and encoder evidence separately.

## Video job health and file verification

[Issue #7](https://github.com/timLP79/dvd-rip/issues/7) extends the [Jobs and Library views](../README.md#job-progress-and-file-checks). Existing clients can omit the selected title's `duration_seconds`. Keep job status independent of file health.

- Sample file bytes, phase, percentage and the Linux drive I/O error counter every five seconds and at the start and end of monitoring. Use the resolved block device number and a per-job baseline. No privileged access, extra disc reads or host logs are required. An unavailable or reset counter gives no all-clear. Preserve previously observed errors.
- Publish `health` on Jobs and progress events, including when the encoder is silent. After 60 seconds without a change in output size, or without activity before output exists, suppress stale speed and ETA. Clear the live stall warning after recovery. Keep the longest pause and any drive errors.
- For successful DVD and Blu-ray encodes only, set `verifying` while the worker checks the file. Bound ffprobe to 30 seconds and FFmpeg to 30 minutes. Require positive duration, video and audio. Decode all video and audio streams. A difference greater than five seconds from a known positive scanned duration warrants review. Report unavailable tools and timeouts. Never delete encoded media because verification fails.
- Persist the final observations and optional file check in a nullable SQLite column. Preserve historical, backfilled and CD records without fabricating results. Library counts reflect current filters before pagination. Drive warnings take precedence over a clean decode. A successful decode cannot prove all source content was recovered.
