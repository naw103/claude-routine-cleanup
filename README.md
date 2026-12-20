# Routine Cleanup for Claude Code

Scheduled tasks (routines) in the Claude desktop app leave a session behind every
time they run. An hourly routine makes 700+ sessions a month. They pile up in the
routine's Runs list, take disk space, and slow the app down when it loads them.
Until now, the only way to remove them was one click at a time.

**Routine Cleanup** is a Claude Code skill that prunes a routine's old runs in bulk:

- **Keeps the newest N runs, or the last N days**, as you choose (or both: the last
  30 days, never fewer than 5).
- **Never touches a run you replied in.** It reads each transcript and only
  counts what a person actually typed, not skill loads, tool output, or background
  notifications.
- **Shows the full plan first** and deletes nothing until you approve it.
- **Deletes through the desktop app itself**, so the Runs list updates
  immediately, instead of leaving "Session not found on disk" ghosts behind.
- **Remembers your keep limits** and sweeps every routine in one go, packing runs
  from all of them into full batches, and reminds you once a day when a sweep is due.

## First: stop the 30-day expiry from deleting your history

Claude Code already deletes old session data on its own. Anything under `~/.claude`
older than [`cleanupPeriodDays`](https://code.claude.com/docs/en/claude-directory#cleaned-up-automatically)
is swept: transcripts, subagent transcripts, checkpoint snapshots, plans. The default is
**30 days**, so a terminal session you want to resume or search next month is gone.

Desktop app sessions (including routine runs) are kept at any age since Claude Code
v2.1.248, unless you set `desktopSessionCleanupPeriodDays`. Earlier versions deleted
them after `cleanupPeriodDays` too, and the sweep removes only the transcript, not the
app's Runs entry. That leaves runs you can no longer open, which this skill reports as
"unverifiable".

An age cutoff can't tell the sessions you care about from routine noise, so it deletes
both. We recommend turning the expiry up so nothing is lost to age, and pruning routine
runs with this skill instead:

```json
// ~/.claude/settings.json
{ "cleanupPeriodDays": 3650 }
```

Leave `desktopSessionCleanupPeriodDays` unset. (`0` is not "keep forever": Claude Code
rejects it. The minimum is 1.) The planner prints a reminder when your setting is
below a year.

## What a plan looks like

```
Routine        : Nightly report
scheduledTaskId: nightly-report
Total runs     : 618

Plan (keeping newest 4):

AUTONOMOUS (no human reply)       332 runs   403.3 MB  WILL DELETE  2026-07-16 .. 2026-10-02
ENGAGED (a human replied)          43 runs   120.0 MB  PROTECTED (needs --include-engaged)
UNVERIFIABLE (transcript gone)    239 runs    47.2 MB  PROTECTED (needs --include-unverifiable)

Selected for deletion: 332 runs, 403.3 MB, in 14 batches of <=25

PLAN ONLY: nothing was deleted. Deletion goes through the app's delete_session tool.
```

## Install

**As a plugin** (Claude Code CLI or the desktop app's Code tab):

```
/plugin marketplace add naw103/claude-routine-cleanup
/plugin install routine-cleanup@routine-cleanup
```

**As a plain skill:** copy `skills/routine-cleanup/` to `~/.claude/skills/routine-cleanup/`.

```bash
git clone https://github.com/naw103/claude-routine-cleanup
cp -r claude-routine-cleanup/skills/routine-cleanup ~/.claude/skills/
```

Requires Python 3.9+ (standard library only) and the Claude desktop app.

## Use

In an ordinary conversation in the Code tab (not inside a routine run):

```
/routine-cleanup nightly-report keep 10
```

or just ask: *"clean up my bug-fix routine's old runs, keep the last 10"*.

Claude lists your routines, confirms which one you mean, shows the plan, and waits
for your yes. The app then shows its own approval card for each batch of 25 runs.

### Set it and forget it

Save a keep limit once per routine, and you never have to pick routines or numbers again:

```
/routine-cleanup nightly-report keep 10, and remember it
```

(or `cleanup_runs.py --routine nightly-report --keep 10 --save-policy`). Limits live in
`~/.claude/routine-cleanup.json`:

```json
{ "routines": {
    "nightly-report": { "keep": 10 },
    "inbox-triage":   { "keep_days": 14 },
    "bug-fixes":      { "keep_days": 30, "keep": 5 }
} }
```

`keep` keeps the newest N runs; `keep_days` keeps every run that started or was last
active in the last D days. Set both and the run is kept if either rule keeps it, so
`bug-fixes` above keeps a month of runs and never fewer than 5.

Then *"clean up my routines"* sweeps every saved routine at once (`--all`), and the
plugin reminds you when a sweep is due: once a day at most, and only when the saved
routines have at least one full card (25 runs) to delete. The reminder is a single line
Claude mentions in whatever conversation you are in; it never deletes anything by
itself. Turn it off with `"remind": false`, change the threshold with `"remind_at": 50`, or the
interval with `"remind_every_hours": 72` (default 24; the hook looks at most hourly).
It runs only with the plugin install; a plain skill copy has no hook.

## How it decides what to delete

Each run lands in one bucket:

| Bucket | Meaning | Default |
| --- | --- | --- |
| autonomous | nobody typed anything after the scheduled kickoff | deleted |
| engaged | you typed a message or a slash command in it | protected |
| unverifiable | the transcript is gone, so replies can't be checked | protected |

Also never selected: the newest N runs, the conversation you are in, and any run
active in the last 15 minutes.

If your old transcripts were pruned by Claude Code's `cleanupPeriodDays` and you are
happy to delete those runs too, either say so when asked or make it the default:

```json
// ~/.claude/routine-cleanup.json
{ "include_unverifiable": true }
```

## Trash mode: hundreds of runs, no approval cards

For a big cleanup there is a second way to delete, which needs one app restart instead
of a card per 25 runs. Claude offers it when a plan would need more than two cards.

1. Claude archives the runs in the plan you approved (no prompts in auto mode).
2. It moves their files into `~/.claude/routine-cleanup-trash/`. Only runs from the
   approved plan move; it skips pinned runs and anything opened in the last 15 minutes.
3. You quit the Claude app and reopen it. The runs are gone.

Why this works when deleting files normally does not: the app writes a run's record
back only if it has that run loaded, because you opened or clicked it, and saves again.
After a restart it reads from disk. So **don't open those runs before restarting**. If
you do, the run comes back as "transcript unavailable"; nothing is lost, and the next
cleanup deletes it again.

The trash is emptied at the start of each cleanup, for batches older than 14 days, so you
have two weeks to change your mind (`--restore <id>` puts a run back). Change the window
with `"trash_days"` in `~/.claude/routine-cleanup.json`; 0 deletes on the next run.

This mode is new: it relies on how the desktop app stores runs, which Anthropic could
change. The card-per-25 path through the app's own delete tool stays the default.

## Why it deletes through the app

Two things learned the hard way, so you don't have to:

1. **Deleting the files while the app has a run loaded does not work.** The app keeps
   loaded runs in memory and writes a run's record back when it saves or you click the
   run, and you get "Session not found on disk" entries. So by default Claude deletes
   through the app's own `delete_session` tool. Trash mode (above) is the one exception:
   it moves archived runs' files and has you restart the app before opening them.
2. **That tool is off inside routine runs**, and accepts 25 sessions per call. So the
   skill runs from a normal conversation and works in batches of 25.

## Known limitation: 25 runs per approval

The desktop app's delete tool accepts at most 25 sessions per call, and every call
shows its own approval card. That limit is the app's, not this skill's, and there is
no way around it: deleting the files directly is exactly what leaves the ghost entries
described above.

In practice:

| Runs to delete | Approval cards |
| --- | --- |
| 100 | 4 |
| 571 | 23 |
| 1,338 | 54 |

What this skill does about it:

- **All cards at once.** Claude sends every batch in one message, so the cards are all
  waiting and you approve them back to back without waiting between them.
- **Full cards.** The `--all` sweep packs runs from every saved routine into shared
  batches. Twenty routines with 10 old runs each is 8 cards, not 20.
- **No backlog.** The daily reminder means you sweep when there is about one card's
  worth, instead of finding hundreds months later. After the first cleanup, a sweep is
  usually one or two clicks.

The plan tells you the card count up front, so you know how many clicks it will be
before you start.

If you know a way to delete more per call, or Anthropic raises the limit, please
open an issue.

## The planner on its own

`skills/routine-cleanup/cleanup_runs.py` only plans unless you pass `--trash` (moves
files to its trash) or `--empty-trash` (deletes old trash), so it is safe to run by hand
to see where your disk went:

```bash
python3 skills/routine-cleanup/cleanup_runs.py                       # list routines
python3 skills/routine-cleanup/cleanup_runs.py --routine ID --keep 10 --brief
python3 skills/routine-cleanup/cleanup_runs.py --routine ID --keep 10 --json
```

| Flag | Meaning |
| --- | --- |
| `--routine ID` | exact scheduledTaskId (omit to list routines) |
| `--keep N` / `--session ID` | bulk, or one run by id or unique prefix |
| `--keep-days D` | keep runs active in the last D days (with `--keep N`, never fewer than N) |
| `--older-than YYYY-MM-DD` | consider only runs last active before that date |
| `--to-archive` / `--trash` + `--approved PATH` | trash mode, on a plan saved with `--ids-file`: runs still to archive / move them to the trash |
| `--empty-trash` / `--restore ID` / `--list-trash` | empty trash past `trash_days` / put one run back / show the trash |
| `--save-policy` / `--forget-policy` | remember or drop a routine's keep limit |
| `--all` | sweep every routine with a saved keep limit, in shared batches |
| `--include-engaged` | also select runs you replied in |
| `--include-unverifiable` / `--exclude-unverifiable` | override the config default |
| `--live-window-minutes M` | skip runs active this recently (default 15) |
| `--brief` | counts and date ranges instead of one line per run |
| `--ids` / `--ids-file PATH` | session ids in batches of 25 |
| `--json` | machine-readable plan |

Environment overrides: `CLAUDE_CONFIG_DIR` (default `~/.claude`) and
`ROUTINE_CLEANUP_APP_DIR` (default: the app's data dir for your OS).

## Platform notes

Built and tested on macOS with the Claude desktop app. The app data paths for
Windows (`%APPDATA%\Claude`) and Linux (`~/.config/Claude`) follow the app's usual
layout but are untested; `ROUTINE_CLEANUP_APP_DIR` overrides them. Issues and PRs welcome.

## Development

```bash
python3 -m unittest discover -s tests -v
claude plugin validate . --strict
```

## Privacy

Routine Cleanup runs entirely on your machine. It has no server, no analytics and no network calls.

- **What it reads:** your Claude settings (`~/.claude/settings.json`, plus `~/.claude/routine-cleanup.json` if you create one), the desktop app's records of routine runs, and each run's transcript. It reads transcripts only to count runs and to see whether a person typed in them.
- **What it writes:** your saved keep limits (`~/.claude/routine-cleanup.json`, only when you pass `--save-policy` or `--forget-policy`); for the reminder, a count of runs due per routine (`~/.claude/routine-cleanup-cache.json`) and a timestamp file; in trash mode, the trashed runs' files and a manifest under `~/.claude/routine-cleanup-trash/` until the trash is emptied; and, if you pass `--ids-file`, the list of run ids it plans to delete, at the path you choose.
- **What it sends:** nothing. Deletion goes through the Claude desktop app's own session tool, which asks you to approve each batch.
- **What it keeps:** nothing. No data leaves your computer, and the plugin stores none.

## License

MIT. Not affiliated with Anthropic.
