# DVD Rip progress tracking

Read the [workflow](../docs/contributing.md) before creating or updating records. Search [GitHub Issues](https://github.com/timLP79/dvd-rip/issues) and Beads first. GitHub holds scope and acceptance criteria. Beads holds linked progress, blockers, dependencies and handoffs.

Use Beads 1.4.2 and the configured Dolt origin. Check `bd bootstrap --dry-run` before setup, then verify `bd dolt remote list`, `bd ready` and `bd dep cycles`. Sync the database separately from Git. Local database files, backups and JSONL exports stay outside commits. Never initialize over an existing tracker.
