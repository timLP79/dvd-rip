# From issue to verified change

[GitHub Issues](https://github.com/timLP79/dvd-rip/issues) define the outcome. Beads holds progress and evidence. A reviewed pull request delivers the change. [Current product specifications](specifications.md) describe the behavior contributors should preserve.

## Start or resume

Use one trusted checkout at a time. Inspect the branch, upstream, untracked files and running jobs. Confirm that no other worker is editing the same task. Use Beads 1.4.2 with this repository's embedded Dolt database. Git and Dolt use the same repository URL and separate refs.

```sh
git status --short --branch
git remote -v
bd version
bd bootstrap --dry-run
bd bootstrap
bd dolt remote list
bd dolt pull origin
bd prime
gh issue list --state open
gh pr list
bd list --status in_progress
bd list --status deferred
bd ready
```

On a fresh clone, expect a clone from the configured origin. On an existing checkout, expect validation. Stop if bootstrap proposes an empty database, an unexpected source or a JSONL restore. The historical JSONL file is a local export and can be stale. Keep database files, exports, gate locks, backups and credentials outside commits. A Git push alone does not transfer Beads progress.

For schema mismatch or unrelated histories, preserve a private copy of the entire idle tracker and a full export using a compatible client. Compare a separate clone of the configured remote with local issue IDs, fields, links, comments and memories. Reconcile unique records on the shared history, investigate conflicts and verify counts and cycles. Coordinate one designated upgrade and compatible clients before a one-way migration. Never force-push a tracker, initialize a replacement over existing work or change the remote to hide divergence.

## Define and claim work

1. Search open and closed GitHub issues and PRs, then search Beads, including deferred work. Reuse both records where possible. Preserve original IDs, owners, prior decisions, deferrals, priority and blockers.
2. Write the problem, scope, exclusions, expected outcome and independently testable acceptance criteria in GitHub. Explain required environments and distinguish fixture tests from physical drive checks. Update the issue first if the scope changes.
3. Link exactly one Beads record to each active or deferred issue. Put the full issue URL in its external reference and the Beads ID in the issue body. Use matching topic labels. Keep sensitive logs, tokens, private paths, media details and host identifiers out of both systems. The remote is public.
4. Claim only available work. Use a feature, fix or maintenance branch from current main. Append meaningful milestones, evidence, blockers and the next action in Beads. Keep requirements in the issue. Use `bd remember` only for durable project facts.

```sh
gh issue list --state all --search "$topic"
bd search "$topic"
gh issue view "$number"
bd show "$id"
bd update "$id" --claim
bd update "$id" --append-notes "$milestone"
```

### Epics and overlap

For multiple deliverables serving one outcome, define parent acceptance criteria and pair a GitHub parent with a Beads epic. Label both `epic`. Add formal GitHub sub-issues and matching Beads children, one primary parent each. Keep standalone work independent. Reuse short lowercase labels for recurring topics. Preserve existing labels.

Cross-reference related issues and use `bd dep relate A B` for overlap. Use `bd dep add A B` only when A must wait for B. Designate one record for common evidence, link it from participants and check each issue separately under matching conditions. Verify reciprocal links, parentage and labels, then run `bd blocked` and `bd dep cycles`. Resolve children and the parent's own criteria before closing an epic.

## Review and delivery

| Gate | Evidence |
| --- | --- |
| Local | Run `make test`, `git diff --check` and inspect the complete staged diff. Check changed JavaScript with `node --check` and run `node tests/health.test.js`. Validate Compose with `docker compose config --quiet` and build changed images with `make build`. Run any applicable lint and type checks. |
| Operator-facing UI | Exercise active, empty, error and recovered states on desktop and phone. Use isolated fixtures. Keep the live drive and output directory untouched. |
| Encoder and host changes | Run the hostenv, API, presets and Compose suites. Record physical Linux or macOS validation separately. Keep missing hardware evidence open. |
| Independent review | Before opening a PR, have a separate read-only reviewer compare the diff with the criteria. Request defects, regressions and missing tests. Verify findings, fix significant problems, rerun checks and repeat review after material changes. Disclose missing checks or unavailable review. |
| Pull request | Reference the issue and Beads ID, describe the implementation, map tests to criteria and list remaining risks. Use a closing reference only when the PR resolves the full issue. Review the final diff and check the exact head. |
| Merge | [CI](../.github/workflows/ci.yml) runs the Python 3.12 suite on pushes and PRs with Docker Compose available. Require green PR checks before squash merge. A separate human approval is optional for solo work unless branch rules require one. |
| Verification | Verify green CI for the exact merged main SHA, confirm the changes landed and all criteria hold, then check GitHub closure. Close Beads last with the PR URL, SHA and results. Keep unresolved work visible in both systems. |

Preserve protected, shared, default and metadata branches, including `__dolt_remote_info__`. Check all worktrees, stashes, open and dependent PRs. After verified merge and green main CI, remove only completed branches whose tips match the reviewed head. Guard remote deletion against a changed SHA, prune stale refs and verify remaining branches. Keep uncertain work and explain why.

## Switch computers

When installed, run `project-start` on receipt and `project-stop` on departure in the intended tracking branch. Inspect the scripts' results. Otherwise verify the upstream, fast-forward only, use `bd dolt pull origin` on receipt and `bd dolt push --no-adopt origin` on departure. Review ready and blocked work, install dependencies with `make venv` and check Git and Beads separately.

Before departure, inspect untracked files, local branches, stashes and worktrees. Publish only authorized, reviewed, nonsecret changes on the feature branch. Keep unfinished work open. Append the issue, PR, branch, SHA, checks, blockers, local-only work and next action to Beads. Verify upstream equality and successful tracker synchronization. On conflict, divergence or missing upstream, preserve the work and report the gap. Never merge, rebase, reset, stash or discard changes just to pass handoff checks. Running jobs belong to the original machine.
