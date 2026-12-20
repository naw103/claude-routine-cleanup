---
name: routine-cleanup
description: Bulk-delete old run sessions of a Claude Code scheduled task (routine) in the Claude desktop app, keeping the newest N runs or the last N days, and every run a human replied in. Use when the user asks to clean up, prune, or delete a routine's old runs or sessions (one routine or all of them), shrink a routine's Runs list, save keep limits for routines, reclaim the disk and memory old runs use, or when a routine-cleanup reminder appears in context. Run it from an ordinary conversation, not from inside a routine run.
argument-hint: "[routine name] [keep N]"
license: MIT
---

# routine-cleanup

Deletes past **run sessions of one scheduled task (routine)** in the Claude desktop
app, with safety rails. Three modes: bulk for one routine ("keep the newest N"), a
sweep of every routine with a saved keep limit (`--all`), and single run.

`cleanup_runs.py` (next to this file, at `${CLAUDE_SKILL_DIR}/cleanup_runs.py`; if that
variable is not expanded, use the skill's base directory shown when it loaded) PLANS.
Apart from trash mode below, it never deletes. Deletion goes through the app's own tool,
`mcp__ccd_session_mgmt__delete_session` (load it with ToolSearch
`select:mcp__ccd_session_mgmt__delete_session` if it is deferred). Why:

- The app keeps its Runs list in memory and writes a run's record back when it saves
  or the run is clicked. Runs whose files are deleted directly come back as
  "Session not found on disk". Never delete run files yourself; trash mode moves them
  only through `--trash`, which checks each run is archived first.
- `delete_session` accepts at most 25 ids per call and shows the user an approval card
  listing every session, so the planner prints ids in batches of 25.
- `delete_session` is unavailable inside scheduled-task runs. If this conversation is a
  routine run, plan only and tell the user to run the cleanup from a normal
  conversation.

## Safety rules

1. **Identify the routine exactly.** Run the planner with no arguments to list every
   routine (`scheduledTaskId`, title, run count). Match the user's words to one id; if
   more than one could fit, ask. Then always pass `--routine <exact id>`. The planner
   refuses inexact ids and prints suggestions; never guess between them.
2. **Never delete a run a human replied in** ("engaged") without a separate, explicit
   yes for that. Only then add `--include-engaged`.
3. **Runs whose transcript is gone** ("unverifiable") are protected by default. Add
   `--include-unverifiable` only when the user says they can go. A user can make that
   the default in `~/.claude/routine-cleanup.json`: `{"include_unverifiable": true}`.
4. **Show the plan and get a clear yes before deleting.** Deletion is permanent.
5. Pass `delete_session` only the exact ids the planner printed for the approved plan.
   Never set `force_worktree_cleanup`.
6. The current conversation and runs active in the last 15 minutes are never selected.

## What counts as a reply

The planner reads each run's transcript and counts messages a person typed after the
scheduled kickoff: plain messages and typed slash commands. It ignores the kickoff,
tool results, sidechain (subagent) messages, and harness-injected entries (`isMeta`
entries such as skill loads and loop prompts, `<system-reminder>`,
`<task-notification>`, `<local-command-*>`). Buckets:

- **autonomous**: no human reply. Selected.
- **engaged**: at least one human reply. Protected (rule 2).
- **unverifiable**: transcript gone. Protected unless rule 3 allows it.

## Flow

`P` below means `python3 ${CLAUDE_SKILL_DIR}/cleanup_runs.py`.

If the user asks to clean up "my routines" (no routine named), or a reminder in your
context says a sweep is due, start with the sweep below instead.

1. **Pick the routine.** If the user named one, still run `P` to list routines and map
   their words to an exact id (rule 1).
2. **Ask what to keep** if they did not say: a number of runs (`--keep N`), the last D
   days (`--keep-days D`), both (`--keep-days 30 --keep 5`: the last 30 days, never fewer
   than 5), or everything since a date (`--older-than YYYY-MM-DD`). A run counts as recent
   if it started or was last active within the window. For a single run, ask which.
3. **Plan.** `P --routine <id>` with those flags (or `--session <id-or-unique-prefix>`). For
   long plans add `--brief` for per-bucket counts and date ranges. Show the user the
   routine, the counts and sizes per bucket, what is protected, and the batch count.
4. **Approval.** Get a clear yes for exactly that plan. Mention it is permanent and
   that each batch of 25 will show an approval card in the app.
5. **Delete.** Re-run the same command with `--ids`. For each printed JSON array, call
   `mcp__ccd_session_mgmt__delete_session` with `session_ids` set to that array and a
   short `reason` such as "routine-cleanup: <id>, keep newest N". Send all the calls in
   one message (up to 20 per message), so every card is waiting at once and the user
   approves them back to back. Never approve a card yourself. Report what each call
   deleted and skipped (the app skips runs that are working, pinned, or open on screen).
6. **Retention tip.** If the plan printed a RETENTION note, pass it on once: Claude Code's
   `cleanupPeriodDays` (default 30) deletes old session history by age; raising it to 3650
   and pruning routine runs with this skill keeps the sessions that matter. Never edit the
   user's settings yourself unless they ask.
7. **Remember the limit.** If the routine has no saved keep limit (the plan prints a
   TIP), offer once to save it: the same `--keep` / `--keep-days` flags plus
   `--save-policy` (a fixed `--older-than` date cannot be saved). Saving
   writes `~/.claude/routine-cleanup.json`, so do it only on a yes.
8. **Verify.** Re-run the plan. Deleted runs no longer appear, and the app's Runs list
   has already updated; no restart needed.

## Trash mode: no approval cards

An alternative to step 5 for big cleanups. It needs one app restart instead of a card
per 25 runs. Offer it when a plan needs more than two cards. It works best in auto
mode, where archiving asks nothing.

Why it works: the app writes a run's record back only if it has that run loaded (opened,
clicked or just archived) and saves again; after a restart it reads records from disk.

0. **Every cleanup run starts with** `P --empty-trash`. It deletes for good the trash
   batches older than `trash_days` (config, default 14) and reports what it freed. It
   also lists runs it kept because a file never reached the trash (with that file's
   path: pass it on, the user decides) and anything it could not delete.
1. Plan with `--ids-file <scratch path>` and get a clear yes as in steps 1 to 4. Say
   there are no cards, but the user must quit and reopen the app afterwards, and must not
   open those runs before then. That file is the approved plan.
2. `P <same plan flags> --to-archive --approved <that path>` lists the approved runs not
   archived yet. Archive each with `mcp__ccd_session_mgmt__archive_session` (up to 20
   calls per message).
3. `P <same plan flags> --trash --approved <that path>` moves the archived runs' files
   into `~/.claude/routine-cleanup-trash/`. Both steps act only on runs in the approved
   plan that a fresh plan still selects; runs added since are reported, not touched (show
   a new plan for them). `--trash` refuses runs that are not archived, pinned, or opened
   or active in the last 15 minutes, and lists any whose files did not all move.
4. Tell the user to quit the app completely and reopen it, without opening those runs
   first.

A run opened before the restart comes back as a "transcript unavailable" entry. Nothing
is lost and nothing needs restoring: its id and its no-reply classification are still in
the trash, so the next cleanup selects it again, even when unverifiable runs are
protected. If its transcript exists again, or any trashed copy of it had a human reply,
it keeps the usual protection. `P --list-trash` shows the trash. There is no restore
command: trashed runs were approved for deletion, and the trash only delays it.

## Sweep: every saved routine at once

Saved keep limits (`--save-policy`) let one approval cover runs from many routines:
the sweep packs them into full batches of 25, where one routine at a time leaves a
part-filled batch per routine.

1. `P --all` shows each saved routine's keep limit, what it would delete and what is
   protected, plus the total and the card count. Rules 2 to 6 apply unchanged.
2. Get a clear yes for that plan, then `P --all --ids` and delete as in step 5, with a
   reason such as "routine-cleanup sweep: saved keep limits".
3. Verify with `P --all`. It also refreshes the count the reminder uses.

The plugin's reminder hook does nothing until a keep limit is saved. After that it
checks at most once an hour and, at most once a day, adds one line to your context
when the saved routines have a full card (25 runs) to delete. Mention it to the user
once; never start a sweep on the reminder alone. `{"remind": false}` in the config file
turns it off; `"remind_at": N` changes the threshold and `"remind_every_hours": N` the
interval (default 24). The hook looks at most once an hour; that is fixed.

## Examples

- "/routine-cleanup nightly-report keep 10": list routines, confirm `nightly-report`,
  `P --routine nightly-report --keep 10`, approve, `--ids`, delete per batch.
- "Delete just the 3am run from yesterday": `P --routine <id> --session <prefix>`,
  show it, approve, one `delete_session` call.
- "Keep the last month of my inbox routine": `P --routine <id> --keep-days 30`.
- "Delete everything before November": `P --routine <id> --older-than 2026-11-01`.
- "Also drop the ones I chatted in": get an explicit yes, add `--include-engaged`.
- "Clean up my routines": `P --all`; if nothing is saved, list routines and offer to
  save keep limits for the busiest ones.

## Options

| Flag | Meaning |
| --- | --- |
| `--routine ID` | exact scheduledTaskId (omit to list routines) |
| `--keep N` / `--session ID` | bulk or single-run mode |
| `--keep-days D` / `--older-than YYYY-MM-DD` | keep the last D days / consider only runs before a date; `--keep N` then acts as a floor |
| `--save-policy` / `--forget-policy` | with `--routine` (and `--keep` and/or `--keep-days`): remember or drop its limit |
| `--all` | sweep every routine with a saved keep limit, in shared batches |
| `--to-archive` / `--trash` + `--approved PATH` | trash mode: list approved runs to archive / move them to the trash |
| `--empty-trash` / `--list-trash` | delete trash older than `trash_days` / show the trash |
| `--include-engaged` | also select runs a human replied in |
| `--include-unverifiable` / `--exclude-unverifiable` | override the config default |
| `--live-window-minutes M` | skip runs active this recently (default 15) |
| `--brief` | counts and date ranges instead of one line per run |
| `--ids` | print id batches for `delete_session` |
| `--ids-file PATH` | also write the batches as JSON |
| `--json` | machine-readable plan |
