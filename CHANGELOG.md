# Changelog

## 1.2.1 (2026-12-20)

- Plugin description mentions keeping the last N days, saved limits, the sweep, the reminder and trash mode.

## 1.2.0 (2026-12-16)

- Saved keep limits: `--routine ID --keep N --save-policy` remembers a routine's limit in `~/.claude/routine-cleanup.json`; `--forget-policy` drops it. The routine list shows saved limits.
- Keep by age: `--keep-days D` keeps runs started or active in the last D days, and `--older-than YYYY-MM-DD` considers only runs before a date. With `--keep N` as well, N is a floor (the last 30 days, never fewer than 5). Saved limits take `keep_days` too.
- `--all` sweeps every routine with a saved limit in one plan, packing their runs into shared batches of 25 so each approval card is full.
- Trash mode, for big cleanups without a card per 25 runs: `--to-archive` lists the runs to archive, `--trash` moves the archived runs' files into `~/.claude/routine-cleanup-trash/`, then you restart the app. A run opened before the restart comes back as "transcript unavailable" and the next cleanup selects it again. `--empty-trash` (run at the start of each cleanup) deletes batches older than `trash_days` (default 14); `--list-trash` shows the trash. Trash mode acts only on the plan you approved (`--ids-file`, then `--approved`), skips pinned and recently opened runs, lists a run in its manifest before moving it, and stops moving a run whose record cannot move. Nothing is moved after the fact: a run with a file that never reached the trash is kept and reported with that file's path until it is gone. `--empty-trash` deletes run by run, the manifest last, and reports any deletion that fails. `--to-archive` skips runs that `--trash` would refuse.
- `remind_every_hours` sets the reminder interval (default 24).
- Daily reminder: a plugin `UserPromptSubmit` hook adds one line to Claude's context, at most once a day, when saved routines have at least a full card to delete. It does nothing until a limit is saved, runs Python at most once an hour, counts in the background, and never fires inside routine runs. `"remind": false` turns it off; `"remind_at": N` sets the threshold.
- The skill sends every batch's delete call in one message, so all approval cards wait together.
- Fix: the transcript index is rebuilt on every run instead of once per process.

## 1.1.0 (2026-10-03)

- README: recommends raising `cleanupPeriodDays` (default 30 days) so Claude Code's age-based sweep stops deleting history, and pruning routine runs with this skill instead. Explains why older desktop runs show up as "unverifiable".
- Planner prints a RETENTION reminder (and `retentionNotes` in `--json`) when `cleanupPeriodDays` or `desktopSessionCleanupPeriodDays` is under a year.
- README: documents the 25-runs-per-approval limit of the app's delete tool and how to live with it.
- Size figures now include each run's checkpoint snapshots (`file-history/`).

## 1.0.0 (2026-10-03)

First public release.

- Plans bulk (`--keep N`) or single-run (`--session`) cleanup of one scheduled task's runs.
- Deletes through the desktop app's `delete_session` tool in batches of 25, so the Runs list stays in sync.
- Protects runs a human replied in; ignores skill loads, tool output, sidechains and harness notifications when deciding.
- Protects runs whose transcript is gone unless `--include-unverifiable` or `~/.claude/routine-cleanup.json` allows it.
- Refuses inexact routine ids and ambiguous session prefixes, with suggestions.
- Skips the current conversation and runs active in the last 15 minutes.
- `--brief`, `--json`, `--ids`, `--ids-file` outputs; `CLAUDE_CONFIG_DIR` and `ROUTINE_CLEANUP_APP_DIR` overrides.
