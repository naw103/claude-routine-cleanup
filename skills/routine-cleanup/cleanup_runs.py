#!/usr/bin/env python3
"""
routine-cleanup planner.

Plans the deletion of past RUN sessions of one Claude Code scheduled task
("routine") in the Claude desktop app. It deletes nothing unless asked: --trash
moves archived runs' files into its trash, --empty-trash deletes old trash.

The desktop app keeps its Runs list in memory and writes a run's record file
back when it saves or the run is clicked, so files removed behind its back come
back as "Session not found on disk". Deletion therefore goes through the app's
own delete_session tool (mcp__ccd_session_mgmt__delete_session), which takes at
most 25 session ids per call. This script prints those ids in batches.

The app's delete_session tool is unavailable inside scheduled-task runs, so the
cleanup is driven from an ordinary conversation that names the routine with
--routine <exact scheduledTaskId>.

Safety model
------------
* --routine must match a scheduledTaskId exactly. Near misses are listed, never
  picked.
* The current session is never selected.
* Runs active in the last 15 minutes (configurable) are skipped as possibly live.
* "Engaged" runs, where a human typed a message or slash command after the
  scheduled kickoff, are protected unless --include-engaged is passed.
* "Unverifiable" runs, whose transcript is gone so engagement cannot be
  checked, are protected unless --include-unverifiable is passed or the config
  file sets include_unverifiable.
* --session must match exactly one run.

Exit codes: 0 plan printed, 1 nothing matched, 2 usage error or refusal.
"""
import argparse
import datetime
import difflib
import glob
import json
import os
import sys

__version__ = "1.2.0"

BATCH_SIZE = 25  # delete_session's per-call limit
DEFAULT_LIVE_WINDOW_MIN = 15
KICKOFF_MARKER = "<scheduled-task name="
INJECTED_PREFIXES = (
    "<system-reminder",
    "<task-notification",
    "<local-command-stdout",
    "<local-command-stderr",
    "<local-command-caveat",
)


# ---------------------------------------------------------------- locations

def claude_dir():
    """Claude Code's config dir (honours CLAUDE_CONFIG_DIR)."""
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def app_dir():
    """The Claude desktop app's data dir."""
    override = os.environ.get("ROUTINE_CLEANUP_APP_DIR")
    if override:
        return override
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "Claude")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"), "Claude")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "Claude")


RETENTION_ADVICE_DAYS = 365


def retention_note():
    """A reminder when Claude Code's age-based sweep will delete history soon.

    cleanupPeriodDays (default 30) deletes transcripts, checkpoints and more for
    every session older than it. Desktop sessions are exempt since v2.1.248 unless
    desktopSessionCleanupPeriodDays is set.
    """
    try:
        with open(os.path.join(claude_dir(), "settings.json"), encoding="utf-8") as fh:
            settings = json.load(fh)
    except (OSError, ValueError):
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    days = settings.get("cleanupPeriodDays", 30)
    desk = settings.get("desktopSessionCleanupPeriodDays")
    notes = []
    if isinstance(days, (int, float)) and days < RETENTION_ADVICE_DAYS:
        notes.append("cleanupPeriodDays is %s%s: Claude Code deletes session transcripts older than that."
                     % (days, " (the default)" if "cleanupPeriodDays" not in settings else ""))
    if isinstance(desk, (int, float)) and desk < RETENTION_ADVICE_DAYS:
        notes.append("desktopSessionCleanupPeriodDays is %s: desktop and routine transcripts expire too." % desk)
    if notes:
        notes.append('To keep your history, set "cleanupPeriodDays": 3650 in ~/.claude/settings.json '
                     "and prune routine runs with this skill instead.")
    return notes


def config_path():
    return os.path.join(claude_dir(), "routine-cleanup.json")


def cache_path():
    return os.path.join(claude_dir(), "routine-cleanup-cache.json")


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, data):
    """Atomic write, so a crash never leaves half a config file."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def load_config():
    return _read_json(config_path())


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def policies(cfg):
    """Saved keep limits, {"<scheduledTaskId>": {"keep": N, "keep_days": D}} with
    either or both set. Config: {"routines": {"<id>": {"keep": 10, "keep_days": 30}}}."""
    out = {}
    rs = cfg.get("routines")
    if isinstance(rs, dict):
        for task_id, p in rs.items():
            if not isinstance(p, dict):
                continue
            rule = {"keep": _count(p.get("keep")), "keep_days": _count(p.get("keep_days"))}
            if rule["keep"] is not None or rule["keep_days"] is not None:
                out[task_id] = rule
    return out


DAY_MS = 86400 * 1000


def activity_ms(d):
    """When a run was last touched: its last activity, else its start."""
    return max(d.get("createdAt") or 0, d.get("lastActivityAt") or 0)


def outside_keep(runs, keep=None, keep_days=None, before_ms=None, now_ms=None):
    """Runs (sorted oldest first) that no keep rule protects. A run is kept if it is
    among the newest `keep`, or was active within `keep_days` days / since `before_ms`.
    Rules combine: keep 5 + keep_days 30 keeps the last 30 days and never fewer than 5."""
    cand = runs[:-keep] if keep else list(runs)
    if keep_days is not None:
        now_ms = now_ms if now_ms is not None else datetime.datetime.now().timestamp() * 1000
        before_ms = now_ms - keep_days * DAY_MS
    if before_ms is not None:
        cand = [d for d in cand if activity_ms(d) < before_ms]
    return cand


def describe_rule(keep=None, keep_days=None, before_ms=None):
    parts = []
    if keep is not None:
        parts.append("newest %d" % keep)
    if keep_days is not None:
        parts.append("last %d day%s" % (keep_days, "" if keep_days == 1 else "s"))
    if before_ms is not None:
        parts.append("everything active since %s" % loc(before_ms)[:10])
    return "keeping " + " and ".join(parts)


def short_rule(rule):
    bits = []
    if rule.get("keep") is not None:
        bits.append("keep %d" % rule["keep"])
    if rule.get("keep_days") is not None:
        bits.append("%dd" % rule["keep_days"])
    return ", ".join(bits)


def parse_date(text):
    """YYYY-MM-DD, local midnight, as epoch ms."""
    return datetime.datetime.strptime(text, "%Y-%m-%d").timestamp() * 1000


# ---------------------------------------------------------------- records

def load_records():
    """Desktop session records: <app>/claude-code-sessions/<ws>/<win>/local_<id>.json"""
    recs = []
    for f in glob.glob(os.path.join(app_dir(), "claude-code-sessions", "*", "*", "*.json")):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
            if '"scheduledTaskId"' not in raw:
                continue  # an ordinary session; only routine runs matter here
            d = json.loads(raw)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("sessionId"):
            d["_file"] = f
            recs.append(d)
    return recs


_TRANSCRIPTS = {}


def transcript_path(cli):
    """<claude>/projects/<slug>/<cli>.jsonl, from a one-time index of all projects."""
    if not cli:
        return None
    root = os.path.join(claude_dir(), "projects")
    index = _TRANSCRIPTS.get(root)
    if index is None:
        index = {}
        try:
            slugs = list(os.scandir(root))
        except OSError:
            slugs = []
        for slug in slugs:
            if not slug.is_dir():
                continue
            try:
                for f in os.scandir(slug.path):
                    if f.name.endswith(".jsonl"):
                        index.setdefault(f.name[:-len(".jsonl")], f.path)
            except OSError:
                continue
        _TRANSCRIPTS[root] = index
    return index.get(cli)


def message_text(content):
    """(text, is_tool_result) for a user message's content."""
    if isinstance(content, str):
        return content, False
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return "", True
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text"), False
    return "", False


def is_human_message(o):
    """True when a transcript entry is something a person typed."""
    if o.get("type") != "user" or o.get("isMeta") or o.get("isSidechain"):
        return False
    m = o.get("message")
    if not isinstance(m, dict) or m.get("role") != "user":
        return False
    text, is_tool = message_text(m.get("content"))
    if is_tool:
        return False
    s = text.lstrip()
    if not s:
        return False
    if KICKOFF_MARKER in text:
        return False  # the scheduled kickoff prompt
    if s.startswith(INJECTED_PREFIXES):
        return False  # injected by the harness, not typed
    return True  # typed text, or a typed slash command (<command-name>...)


def human_turns(cli):
    """Messages a human typed after the kickoff. None when the transcript is gone."""
    p = transcript_path(cli)
    if not p:
        return None
    n = 0
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"user"' not in line:
                    continue  # cheap prefilter: most lines are assistant or tool output
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if isinstance(o, dict) and is_human_message(o):
                    n += 1
    except OSError:
        return None
    return n


def artifacts(rec):
    """Every on-disk path belonging to a run (used for size reporting only)."""
    cli = rec.get("cliSessionId") or ""
    local = rec.get("sessionId") or ""
    cd = claude_dir()
    paths = [rec["_file"]]
    tp = transcript_path(cli)
    if tp:
        paths.append(tp)
        side = tp[:-len(".jsonl")]
        if os.path.isdir(side):
            paths.append(side)  # tool-results/, subagents/
    if cli:
        for sub in ("session-env", "tasks", "file-history"):
            d = os.path.join(cd, sub, cli)
            if os.path.isdir(d):
                paths.append(d)
    if local:
        paths.extend(glob.glob(os.path.join(app_dir(), "local-agent-mode-sessions", "*", "*", glob.escape(local))))
    return paths


def size_of(paths):
    total = 0
    for p in paths:
        if os.path.isdir(p):
            for root, _, files in os.walk(p):
                for x in files:
                    try:
                        total += os.path.getsize(os.path.join(root, x))
                    except OSError:
                        pass
        else:
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
    return total


# ---------------------------------------------------------------- formatting

def loc(ms):
    try:
        return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def iso(ms):
    try:
        return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def mb(n):
    return "%.1f MB" % (n / 1e6)


def routines_summary(recs):
    out = {}
    for d in recs:
        k = d.get("scheduledTaskId")
        if not k:
            continue
        r = out.setdefault(k, {"scheduledTaskId": k, "title": "", "runs": 0, "newest": 0})
        r["runs"] += 1
        if (d.get("createdAt") or 0) >= r["newest"]:
            r["newest"] = d.get("createdAt") or 0
            r["title"] = d.get("title") or r["title"]
    return sorted(out.values(), key=lambda r: -r["runs"])


def suggest(task_id, routines):
    ids = [r["scheduledTaskId"] for r in routines]
    low = task_id.lower()
    near = [i for i in ids if low in i.lower()]
    near += [r["scheduledTaskId"] for r in routines if low in (r["title"] or "").lower()]
    near += difflib.get_close_matches(task_id, ids, n=5, cutoff=0.5)
    seen, res = set(), []
    for i in near:
        if i not in seen:
            seen.add(i)
            res.append(i)
    return res[:8]


# ---------------------------------------------------------------- planning

def chunk(ids):
    return [ids[i:i + BATCH_SIZE] for i in range(0, len(ids), BATCH_SIZE)]


def make_plan(task_id, runs, cand, mode, cfg, cur_ids, include_engaged=False,
              unverifiable=None, window_min=None, with_sizes=True):
    """Classify one routine's candidate runs. Pure planning: reads, never deletes."""
    if window_min is None:
        window_min = int(cfg.get("live_window_minutes", DEFAULT_LIVE_WINDOW_MIN))
    now_ms = datetime.datetime.now().timestamp() * 1000
    skipped_live, skipped_current, pool = [], [], []
    for d in cand:
        if d.get("sessionId") in cur_ids or d.get("cliSessionId") in cur_ids:
            skipped_current.append(d)
        elif now_ms - (d.get("lastActivityAt") or d.get("createdAt") or 0) <= window_min * 60000:
            skipped_live.append(d)
        else:
            pool.append(d)

    buckets = {"autonomous": [], "engaged": [], "unverifiable": []}
    gone = trashed_ids()
    for d in pool:
        ht = human_turns(d.get("cliSessionId"))
        known = gone.get(d.get("sessionId"))
        if known:
            # A trashed copy had human replies: it stays engaged whatever the
            # current transcript says, or if there is none.
            ht = max(ht or 0, known)
        elif ht is None and known == 0:
            # Its transcript is in the trash and had no human reply when it went
            # there; the app wrote its record back (it was opened before the
            # restart). A transcript that exists again is always read instead.
            d["_returned"], ht = True, 0
        d["_human"] = ht
        buckets["unverifiable" if ht is None else ("engaged" if ht > 0 else "autonomous")].append(d)
    for rows in buckets.values():
        rows.sort(key=lambda d: d.get("createdAt") or 0)

    inc_unv = unverifiable
    if inc_unv is None:
        inc_unv = bool(cfg.get("include_unverifiable", False))
    will = {"autonomous": True, "engaged": bool(include_engaged), "unverifiable": inc_unv}
    selected = sorted((d for b in BUCKETS if will[b] for d in buckets[b]),
                      key=lambda d: d.get("createdAt") or 0)
    if with_sizes:
        sizes = {b: sum(size_of(artifacts(d)) for d in rows) for b, rows in buckets.items()}
    else:
        sizes = {b: 0 for b in buckets}
    return {
        "task_id": task_id, "title": runs[-1].get("title") or "(untitled)", "mode": mode,
        "runs": runs, "buckets": buckets, "will": will, "selected": selected, "sizes": sizes,
        "freed": sum(sizes[b] for b in buckets if will[b]), "window_min": window_min,
        "skipped_live": skipped_live, "skipped_current": skipped_current, "now_ms": now_ms,
    }


BUCKETS = ("autonomous", "engaged", "unverifiable")
LABELS = {"autonomous": "AUTONOMOUS (no human reply)",
          "engaged": "ENGAGED (a human replied)",
          "unverifiable": "UNVERIFIABLE (transcript gone)"}
FLAGS = {"engaged": "--include-engaged", "unverifiable": "--include-unverifiable"}


def protected_counts(plan):
    return {b: len(plan["buckets"][b]) for b in ("engaged", "unverifiable") if not plan["will"][b]}


# ---------------------------------------------------------------- trash
#
# Trash mode deletes without approval cards. The app writes a run's record back
# only if it has that run loaded (opened, clicked or just archived) and it saves
# again; after a restart it reads records from disk. So: archive the runs, move
# their files here, quit and reopen the app. A run someone opens before the
# restart comes back (as a "transcript unavailable" entry): the next run sees
# its id in the trash and selects it again. Batches are deleted for good after
# trash_days (default 14) by --empty-trash, which the skill runs at the start of
# every cleanup.

DEFAULT_TRASH_DAYS = 14
_TRASHED = None


def trash_root():
    return os.path.join(claude_dir(), "routine-cleanup-trash")


def trash_days(cfg):
    d = _count(cfg.get("trash_days"))
    return DEFAULT_TRASH_DAYS if d is None else d


def trash_batches():
    """[(batch_dir, manifest)] oldest first."""
    out = []
    try:
        names = sorted(os.listdir(trash_root()))
    except OSError:
        return out
    for name in names:
        bdir = os.path.join(trash_root(), name)
        man = _read_json(os.path.join(bdir, "manifest.json"))
        if isinstance(man.get("runs"), list):
            out.append((bdir, man))
    return out


def trashed_ids():
    """{sessionId: replies} for runs in the trash (cached per process).

    A positive number: some trashed copy had that many human replies, so the run
    stays engaged for good. 0: the trash vouches it had none (a trashed copy of
    its transcript had none and no copy had any). None: the trash cannot say."""
    global _TRASHED
    if _TRASHED is None:
        seen = {}
        for _, m in trash_batches():
            for r in m["runs"]:
                sid = r.get("sessionId")
                had_transcript = any(f["from"].endswith(".jsonl") for f in r.get("files", []))
                h = r.get("humanReplies", 0 if had_transcript else None)
                prev = seen.get(sid)
                if h is not None and h > 0:
                    seen[sid] = max(h, prev or 0)
                elif had_transcript and h == 0 and not prev:
                    seen[sid] = 0
                else:
                    seen.setdefault(sid, None)
        _TRASHED = seen
    return _TRASHED


def trash_blockers(d, cur, now_ms, window_min, need_archived=True):
    """Why a run must not be moved, or None. `cur` is its record as now on disk.
    Archiving already passed the app's own checks (not working, no unsaved
    edits, worktree cleaned up); these cover what can change after that.
    --to-archive uses them too (without the archive check), so nothing is
    archived that --trash would then refuse."""
    if not cur:
        return "its record is gone"
    if need_archived and not cur.get("isArchived"):
        return "not archived"
    if cur.get("isStarred") or cur.get("pinned") or cur.get("isPinned"):
        return "pinned"
    if any("worktree" in k.lower() and v for k, v in cur.items()):
        return "has a worktree"
    recent = max(cur.get("lastActivityAt") or 0, cur.get("lastFocusedAt") or 0)
    if now_ms - recent <= window_min * 60000:
        return "opened or active in the last %d min" % window_min
    return None


def move_to_trash(selected, now_ms, window_min=DEFAULT_LIVE_WINDOW_MIN):
    """Move each eligible run's files into a new trash batch.

    The manifest lists a run before any of its files move and is rewritten after
    every move, so an interrupted run never leaves files the trash cannot find.
    The record moves first: if it cannot move, nothing else of that run does.
    Returns (moved, refused, partial): refused is [(run, reason)], partial lists
    runs whose record moved but some other file did not.
    """
    import shutil
    stamp = datetime.datetime.fromtimestamp(now_ms / 1000).strftime("%Y-%m-%d-%H%M%S")
    bdir = os.path.join(trash_root(), stamp)
    n = 1
    while os.path.exists(bdir):
        n += 1
        bdir = os.path.join(trash_root(), "%s-%d" % (stamp, n))
    os.makedirs(bdir)
    mpath = os.path.join(bdir, "manifest.json")
    man = {"version": __version__, "trashed_at": int(now_ms), "runs": []}
    moved, refused, partial = [], [], []
    for d in selected:
        reason = trash_blockers(d, _read_json(d["_file"]), now_ms, window_min)
        if reason:
            refused.append((d, reason))
            continue
        sub = os.path.join(bdir, d["sessionId"])
        plan = [{"from": src, "to": os.path.join(d["sessionId"], "%02d-%s" % (i, os.path.basename(src)))}
                for i, src in enumerate(artifacts(d))]  # the record first
        entry = {k: d.get(k) for k in ("sessionId", "cliSessionId", "scheduledTaskId", "title", "createdAt")}
        entry.update({"returned": bool(d.get("_returned")), "humanReplies": d.get("_human"),
                      "pending": [dict(f) for f in plan], "files": [], "failed": []})
        man["runs"].append(entry)
        _write_json(mpath, man)  # every source and destination is on disk before anything moves
        os.makedirs(sub, exist_ok=True)
        for i, f in enumerate(plan):
            try:
                shutil.move(f["from"], os.path.join(bdir, f["to"]))
            except OSError as e:
                entry["failed"].append({"from": f["from"], "to": f["to"], "path": f["from"], "error": str(e)})
            else:
                entry["files"].append(f)
            # Only a finished move or a reported failure leaves `pending`: if the
            # process dies mid-move, the manifest still names both ends.
            entry["pending"] = [x for x in entry["pending"] if x["from"] != f["from"]]
            _write_json(mpath, man)
            if i == 0 and entry["failed"]:
                break  # the record stayed: leave the whole run in place
        if entry["failed"] and not entry["files"]:
            entry["pending"] = []
        if not entry["pending"]:
            entry.pop("pending")
        if not entry["files"]:
            man["runs"].remove(entry)
            refused.append((d, "its record could not be moved (%s)" % entry["failed"][0]["error"]))
        else:
            moved.append(d)
            if entry["failed"]:
                partial.append((d, entry["failed"]))
        _write_json(mpath, man)
    if not man["runs"]:
        shutil.rmtree(bdir, ignore_errors=True)
    return moved, refused, partial


def unfinished(entry):
    return entry.get("pending") or entry.get("failed")


def settle(entry, bdir):
    """Bookkeeping only, never a move: an unfinished item whose file already
    sits at its trash destination (moved just before an interruption) counts as
    moved; one whose source is gone and never reached the trash is dropped.
    Returns the items still unfinished, with their sources still in place."""
    left = []
    for item in list(entry.get("pending") or []) + list(entry.get("failed") or []):
        src = item["from"]
        dest = os.path.join(bdir, item["to"]) if item.get("to") else None
        if os.path.exists(src):
            left.append(item)
        elif dest and os.path.exists(dest):
            entry["files"].append({"from": src, "to": item["to"]})
    entry.pop("pending", None)
    entry["failed"] = left
    return left


def empty_trash(cfg, now_ms=None):
    """Delete for good the trashed runs in batches older than trash_days.

    Nothing is ever moved after the fact. A run with a file that never reached
    the trash (a move failed or was interrupted) is kept and reported with that
    file's path until the file is gone; the rest of its batch is still deleted.
    Each run's folder goes first and the batch's manifest last, so a failure
    part-way never leaves files the trash no longer lists.
    Returns (runs, bytes, kept, failed): kept is [(run id, [paths still in place])],
    failed is [(run id or batch, path)]."""
    import shutil
    now_ms = now_ms if now_ms is not None else datetime.datetime.now().timestamp() * 1000
    limit = trash_days(cfg) * DAY_MS
    runs = freed = 0
    kept, failed = [], []
    for bdir, man in trash_batches():
        if now_ms - int(man.get("trashed_at") or now_ms) < limit:
            continue
        mpath = os.path.join(bdir, "manifest.json")
        for entry in list(man["runs"]):
            if unfinished(entry) and settle(entry, bdir):
                kept.append((entry["sessionId"], [i["from"] for i in entry["failed"]]))
                continue
            sub = os.path.join(bdir, entry["sessionId"])
            size = size_of([sub])
            try:
                if os.path.exists(sub):
                    shutil.rmtree(sub)
            except OSError as e:
                failed.append((entry["sessionId"], getattr(e, "filename", None) or str(e)))
                continue
            man["runs"].remove(entry)
            runs += 1
            freed += size
        if man["runs"]:
            _write_json(mpath, man)
            continue
        try:
            os.remove(mpath)
            os.rmdir(bdir)
        except OSError as e:
            failed.append((os.path.basename(bdir), getattr(e, "filename", None) or str(e)))
    return runs, freed, kept, failed


def trash_summary(cfg):
    now = datetime.datetime.now().timestamp() * 1000
    rows = []
    for bdir, man in trash_batches():
        age = (now - int(man.get("trashed_at") or now)) / DAY_MS
        rows.append((os.path.basename(bdir), man["runs"], size_of([bdir]), age))
    return rows


def approved_ids(path):
    """Session ids from a plan saved with --ids-file."""
    data = _read_json(path)
    return {i for b in data.get("batches") or [] for i in b if isinstance(i, str)}


def act_on_selection(args, selected, now_ms, window_min=DEFAULT_LIVE_WINDOW_MIN):
    """--to-archive / --trash. Returns an exit code, or None for the normal output.

    Both act only on runs in the approved plan (--approved, a file written by
    --ids-file when the user approved it) that a fresh plan still selects: a run
    added since, or one a moved retention boundary now catches, needs approval."""
    if not (args.to_archive or args.trash):
        return None
    ok = approved_ids(args.approved)
    if not ok:
        print("REFUSE: %s holds no approved session ids. Plan with --ids-file <path>, get the "
              "user's yes, then pass --approved <path>." % args.approved)
        return 2
    in_plan = [d for d in selected if d["sessionId"] in ok]
    new = [d["sessionId"] for d in selected if d["sessionId"] not in ok]
    dropped = sorted(ok - {d["sessionId"] for d in selected})
    if args.to_archive:
        skip = {}
        for d in in_plan:
            r = trash_blockers(d, _read_json(d["_file"]), now_ms, window_min, need_archived=False)
            if r:
                skip[d["sessionId"]] = r
        ready = [d for d in in_plan if d["sessionId"] not in skip]
        todo = [d["sessionId"] for d in ready if not d.get("isArchived")]
        if args.json:
            print(json.dumps({"toArchive": todo, "alreadyArchived": len(ready) - len(todo),
                              "skipped": skip, "notApproved": len(new), "noLongerSelected": dropped}))
            return 0
        print("Runs to archive first (%d; %d already archived):" % (len(todo), len(ready) - len(todo)))
        for sid in todo:
            print(sid)
        if skip:
            print("Skipped, trash mode would refuse them (%d):" % len(skip))
            for sid, r in skip.items():
                print("  %s  %s" % (sid, r))
    else:
        if not in_plan:
            print("Nothing approved is still selected; nothing moved.")
            return 1
        moved, refused, partial = move_to_trash(in_plan, now_ms, window_min)
        invalidate_cache()
        if args.json:
            print(json.dumps({"trashed": [d["sessionId"] for d in moved],
                              "refused": {d["sessionId"]: r for d, r in refused},
                              "partial": {d["sessionId"]: f for d, f in partial},
                              "notApproved": len(new), "noLongerSelected": dropped}))
            return 0 if moved and not partial else 1
        print("Moved %d run%s to the trash (%s)." % (len(moved), "" if len(moved) == 1 else "s", trash_root()))
        if refused:
            print("Not moved (%d):" % len(refused))
            for d, r in refused:
                print("  %s  %s" % (d["sessionId"], r))
        if partial:
            print("Moved, but some files stayed behind (%d). They are not moved later; --empty-trash "
                  "reports them until they are gone:" % len(partial))
            for d, f in partial:
                print("  %s  %s" % (d["sessionId"], "; ".join(x["path"] for x in f)))
        code = 0 if moved and not partial else 1
        if moved:
            print("\nNEXT: quit the Claude app completely and reopen it. Until then, do not open any of "
                  "these runs: opening one makes the app write its record back. If that happens it "
                  "shows as 'transcript unavailable' and the next cleanup deletes it again.")
    if new:
        print("\n%d run%s the plan now selects %s not approved and %s left alone: show a new plan "
              "to include them." % (len(new), "" if len(new) == 1 else "s",
                                    "was" if len(new) == 1 else "were", "was" if len(new) == 1 else "were"))
    if dropped:
        print("%d approved run%s no longer selected and left alone." % (len(dropped), " is" if len(dropped) == 1 else "s are"))
    return code if args.trash else 0


# ---------------------------------------------------------------- reminder

REMIND_EVERY_MS = 24 * 3600 * 1000      # at most one reminder a day
CACHE_MAX_AGE_MS = 24 * 3600 * 1000     # refresh the backlog count daily
REFRESH_RETRY_MS = 30 * 60 * 1000       # don't start a refresh more than every 30 min


def write_cache(count, batches, per_routine):
    cache = _read_json(cache_path())
    cache.update({"checked_at": int(datetime.datetime.now().timestamp() * 1000),
                  "count": count, "batches": batches, "routines": per_routine})
    cache.pop("refresh_started_at", None)
    try:
        _write_json(cache_path(), cache)
    except OSError:
        pass


def invalidate_cache():
    """Make the reminder recount on its next check (policy change, trash)."""
    cache = _read_json(cache_path())
    if cache:
        cache["checked_at"] = 0
        cache.pop("refresh_started_at", None)
        try:
            _write_json(cache_path(), cache)
        except OSError:
            pass


def spawn_refresh():
    """Recount the backlog in the background so the hook itself stays instant."""
    import subprocess
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
          "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--all", "--refresh-cache"], **kw)


def hook(stdin_text):
    """UserPromptSubmit hook. Prints a one-line reminder (added to Claude's context)
    at most once a day, only when saved policies exist and the backlog fills a card."""
    try:
        payload = json.loads(stdin_text) if stdin_text and stdin_text.strip() else {}
    except ValueError:
        payload = {}
    prompt = payload.get("prompt") if isinstance(payload, dict) else None
    if isinstance(prompt, str) and KICKOFF_MARKER in prompt:
        return 0  # a routine run's kickoff: never remind inside routine runs
    try:  # the hook command's shell gate skips Python for an hour after this
        with open(os.path.join(claude_dir(), "routine-cleanup-hook.stamp"), "w") as fh:
            fh.write("%d\n" % int(datetime.datetime.now().timestamp()))
    except OSError:
        pass
    cfg = load_config()
    if cfg.get("remind") is False or not policies(cfg):
        return 0
    cache = _read_json(cache_path())
    now = int(datetime.datetime.now().timestamp() * 1000)
    if now - int(cache.get("checked_at") or 0) > CACHE_MAX_AGE_MS:
        if now - int(cache.get("refresh_started_at") or 0) > REFRESH_RETRY_MS:
            cache["refresh_started_at"] = now
            _write_json(cache_path(), cache)
            spawn_refresh()
        return 0
    threshold = cfg.get("remind_at", BATCH_SIZE)
    threshold = threshold if isinstance(threshold, int) and threshold > 0 else BATCH_SIZE
    count = int(cache.get("count") or 0)
    every = cfg.get("remind_every_hours")
    every_ms = every * 3600 * 1000 if isinstance(every, (int, float)) and every > 0 else REMIND_EVERY_MS
    if count < threshold or now - int(cache.get("nudged_at") or 0) < every_ms:
        return 0
    cache["nudged_at"] = now
    _write_json(cache_path(), cache)
    cards = int(cache.get("batches") or 0)
    print("routine-cleanup reminder: %d old routine runs are past the keep limits saved in "
          "~/.claude/routine-cleanup.json (%d approval card%s). Mention this to the user once, in "
          "one short line, at a natural point; if they want it, use the routine-cleanup skill's "
          "sweep of all saved routines. Do not raise it again in this conversation."
          % (count, cards, "" if cards == 1 else "s"))
    return 0


# ---------------------------------------------------------------- main

def build_parser():
    ap = argparse.ArgumentParser(
        description="Plan the deletion of a Claude Code routine's past runs. Only plans, "
                    "except --trash (moves archived runs to the trash) and --empty-trash.")
    ap.add_argument("--version", action="version", version="%(prog)s " + __version__)
    ap.add_argument("--routine", help="exact scheduledTaskId of the routine (omit to list routines)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--keep", type=int, help="keep the newest N runs; consider older ones")
    g.add_argument("--session", help="one run, by local id, CLI session id, or unique prefix")
    age = ap.add_mutually_exclusive_group()
    age.add_argument("--keep-days", type=int,
                     help="keep runs active in the last D days (with --keep N: and never fewer than N)")
    age.add_argument("--older-than", metavar="YYYY-MM-DD",
                     help="consider only runs last active before this date (local time)")
    ap.add_argument("--all", action="store_true",
                    help="plan every routine that has a saved keep limit, packed into shared batches")
    ap.add_argument("--save-policy", action="store_true",
                    help="with --routine and --keep and/or --keep-days: remember the limit for --all and reminders")
    ap.add_argument("--forget-policy", action="store_true",
                    help="with --routine: drop its saved keep limit")
    ap.add_argument("--include-engaged", action="store_true",
                    help="also select runs a human replied in (needs explicit user approval)")
    unv = ap.add_mutually_exclusive_group()
    unv.add_argument("--include-unverifiable", dest="unverifiable", action="store_true", default=None,
                     help="also select runs whose transcript is gone (overrides the config file)")
    unv.add_argument("--exclude-unverifiable", dest="unverifiable", action="store_false",
                     help="protect runs whose transcript is gone (overrides the config file)")
    ap.add_argument("--live-window-minutes", type=int, default=None,
                    help="skip runs active this recently (default %d)" % DEFAULT_LIVE_WINDOW_MIN)
    ap.add_argument("--brief", action="store_true",
                    help="per-bucket counts and date ranges instead of one line per run")
    ap.add_argument("--ids", action="store_true",
                    help="print selected session ids as JSON batches for delete_session")
    ap.add_argument("--ids-file", help="also write the batches to this JSON file")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    tr = ap.add_mutually_exclusive_group()
    tr.add_argument("--to-archive", action="store_true",
                    help="trash mode, step 1: list the selected runs that still need archiving")
    tr.add_argument("--trash", action="store_true",
                    help="trash mode, step 2: move the selected (archived) runs' files to the plugin's trash")
    ap.add_argument("--approved", metavar="PATH",
                    help="with --to-archive/--trash: the plan the user approved, saved with --ids-file")
    tr.add_argument("--empty-trash", action="store_true",
                    help="delete for good the trash batches older than trash_days (default %d)" % DEFAULT_TRASH_DAYS)
    tr.add_argument("--list-trash", action="store_true", help="show what is in the trash")
    ap.add_argument("--hook", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--refresh-cache", action="store_true", help=argparse.SUPPRESS)
    return ap


def current_ids():
    return {i for i in (os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip(),
                        os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "").strip()) if i}


def refuse_unknown(task_id, routines):
    print("REFUSE: no runs for scheduledTaskId %r (it must match exactly)." % task_id)
    near = suggest(task_id, routines)
    if near:
        print("Did you mean: %s" % ", ".join(near))
    return 2


def sweep(args, cfg, recs, routines, cur_ids):
    """--all: every routine with a saved keep limit, one combined set of batches."""
    pol = policies(cfg)
    if not pol:
        if not args.refresh_cache:
            print("No saved keep limits yet. Save one per routine with:\n"
                  "  --routine <scheduledTaskId> --keep N --save-policy")
        return 2
    by_task = {}
    for d in recs:
        if d.get("scheduledTaskId"):
            by_task.setdefault(d["scheduledTaskId"], []).append(d)
    plans, missing = [], []
    for task_id in sorted(pol):
        runs = sorted(by_task.get(task_id, []), key=lambda d: (d.get("createdAt") or 0, d.get("sessionId")))
        if not runs:
            missing.append(task_id)
            continue
        rule = pol[task_id]
        cand = outside_keep(runs, rule["keep"], rule["keep_days"])
        plans.append(make_plan(task_id, runs, cand, describe_rule(rule["keep"], rule["keep_days"]), cfg, cur_ids,
                               include_engaged=args.include_engaged, unverifiable=args.unverifiable,
                               window_min=args.live_window_minutes,
                               with_sizes=not args.refresh_cache))
    ids = [d["sessionId"] for p in plans for d in p["selected"]]
    batches = chunk(ids)
    if not (args.include_engaged or args.unverifiable is not None or args.live_window_minutes is not None):
        # The reminder counts what the saved limits and default protections select;
        # a one-off override must not feed it.
        write_cache(len(ids), len(batches), {p["task_id"]: len(p["selected"]) for p in plans})
    if args.refresh_cache:
        return 0
    now_ms = plans[0]["now_ms"] if plans else datetime.datetime.now().timestamp() * 1000
    acted = act_on_selection(args, [d for p in plans for d in p["selected"]], now_ms,
                             plans[0]["window_min"] if plans else DEFAULT_LIVE_WINDOW_MIN)
    if acted is not None:
        return acted
    freed = sum(p["freed"] for p in plans)
    unmanaged = [r for r in routines if r["scheduledTaskId"] not in pol]
    now_ms = plans[0]["now_ms"] if plans else datetime.datetime.now().timestamp() * 1000

    if args.ids_file:
        with open(args.ids_file, "w", encoding="utf-8") as fh:
            json.dump({"mode": "all", "created": iso(now_ms), "count": len(ids),
                       "routines": {p["task_id"]: [d["sessionId"] for d in p["selected"]] for p in plans},
                       "batches": batches}, fh, indent=2)

    if args.json:
        print(json.dumps({
            "version": __version__, "mode": "all",
            "routines": [{"scheduledTaskId": p["task_id"], "title": p["title"], "keep": pol[p["task_id"]]["keep"],
                          "keepDays": pol[p["task_id"]]["keep_days"],
                          "totalRuns": len(p["runs"]), "selected": len(p["selected"]), "bytes": p["freed"],
                          "protected": protected_counts(p),
                          "skipped": {"current": len(p["skipped_current"]),
                                      "recentlyActive": len(p["skipped_live"])}} for p in plans],
            "missingRoutines": missing,
            "routinesWithoutPolicy": len(unmanaged),
            "selected": {"count": len(ids), "bytes": freed, "batches": batches},
            "retentionNotes": retention_note(),
        }, indent=2))
        return 0

    print("Sweep of %d routine%s with saved keep limits (%s)\n"
          % (len(pol), "" if len(pol) == 1 else "s", config_path()))
    for p in sorted(plans, key=lambda p: -len(p["selected"])):
        prot = protected_counts(p)
        extra = ", ".join("%d %s protected" % (n, b) for b, n in prot.items() if n)
        print("  %-38s %-14s %5d runs  delete %5d  %9s%s"
              % (p["task_id"], short_rule(pol[p["task_id"]]), len(p["runs"]), len(p["selected"]), mb(p["freed"]),
                 ("  (" + extra + ")") if extra else ""))
    for task_id in missing:
        print("  %-38s no runs on this machine (renamed or deleted?)" % task_id)
    if unmanaged:
        print("\n%d other routine%s have no saved keep limit and are not included."
              % (len(unmanaged), "" if len(unmanaged) == 1 else "s"))
    print("\nSelected for deletion: %d runs, %s, in %d batch%s of <=%d (one approval card each)"
          % (len(ids), mb(freed), len(batches), "" if len(batches) == 1 else "es", BATCH_SIZE))
    print("\nPLAN ONLY: nothing was deleted. Deletion goes through the app's delete_session tool.")
    notes = retention_note()
    if notes:
        print("\nRETENTION: " + "\n           ".join(notes))
    if args.ids and batches:
        print("\nSESSION ID BATCHES (%d ids, %d batches):" % (len(ids), len(batches)))
        for bt in batches:
            print(json.dumps(bt))
    if args.ids_file:
        print("\nBatches written to %s" % args.ids_file)
    return 0 if ids else 1


def trash_command(args):
    cfg = load_config()
    if args.empty_trash:
        runs, freed, kept, failed = empty_trash(cfg)
        print("Emptied the trash: %d run%s older than %d days deleted for good, %s freed."
              % (runs, "" if runs == 1 else "s", trash_days(cfg), mb(freed)))
        for sid, paths in kept:
            print("Kept %s: these files of it never reached the trash and are still in place. "
                  "Delete them by hand if you want the space; the trash forgets the run once they are gone:"
                  % sid)
            for path in paths:
                print("  " + path)
        for name, path in failed:
            print("Could not delete %s (at %s); it stays listed and is tried again next time." % (name, path))
        return 1 if failed else 0
    rows = trash_summary(cfg)
    if not rows:
        print("The trash is empty.")
        return 0
    print("Trash (%s), emptied after %d days:" % (trash_root(), trash_days(cfg)))
    for name, runs, size, age in rows:
        print("  %s  %4d runs  %9s  %.1f days old" % (name, len(runs), mb(size), age))
        for r in runs:
            note = "  (came back once)" if r.get("returned") else ""
            if r.get("failed"):
                note += "  (%d file(s) stayed behind)" % len(r["failed"])
            print("      %s  %s  %s%s" % (r.get("sessionId"), loc(r.get("createdAt")), r.get("title") or "", note))
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.hook:
        try:
            return hook(sys.stdin.read())
        except Exception:  # a reminder must never get in the way of a prompt
            return 0
    global _TRASHED
    _TRASHED = None
    if args.empty_trash or args.list_trash:
        return trash_command(args)
    bulk = args.keep is not None or args.keep_days is not None or args.older_than is not None
    if (args.trash or args.to_archive) and not (args.all or bulk):
        print("--trash and --to-archive act on a plan: add --all, or --routine with --keep/--keep-days/--older-than.")
        return 2
    if (args.trash or args.to_archive) and not args.approved:
        print("--trash and --to-archive need --approved <path>: the plan the user approved, saved with --ids-file.")
        return 2
    if args.all and (args.routine or bulk or args.session or args.save_policy or args.forget_policy):
        print("--all plans every saved routine; it does not combine with --routine, --keep, "
              "--keep-days, --older-than, --session or the policy flags.")
        return 2
    if args.session and bulk:
        print("--session picks one run; it does not combine with --keep, --keep-days or --older-than.")
        return 2
    if any(v is not None and v < 0 for v in (args.keep, args.keep_days)):
        print("--keep and --keep-days take a number of 0 or more.")
        return 2
    before_ms = None
    if args.older_than is not None:
        try:
            before_ms = parse_date(args.older_than)
        except ValueError:
            print("--older-than takes a date as YYYY-MM-DD, e.g. 2026-11-01.")
            return 2
    if args.save_policy and (not args.routine or (args.keep is None and args.keep_days is None)):
        print("--save-policy needs --routine <exact id> and --keep N and/or --keep-days D.")
        return 2
    if args.save_policy and before_ms is not None:
        print("A fixed date cannot be a standing limit; save --keep-days D instead of --older-than.")
        return 2
    if args.forget_policy and not args.routine:
        print("--forget-policy needs --routine <exact id>.")
        return 2

    _TRANSCRIPTS.clear()  # a fresh index per run: transcripts appear between runs
    cfg = load_config()
    recs = load_records()
    routines = routines_summary(recs)
    cur_ids = current_ids()

    if args.all:
        return sweep(args, cfg, recs, routines, cur_ids)

    if args.forget_policy:
        rs = cfg.get("routines")
        if isinstance(rs, dict) and args.routine in rs:
            del rs[args.routine]
            _write_json(config_path(), cfg)
            invalidate_cache()
            print("Forgot the saved keep limit for %s." % args.routine)
        else:
            print("No saved keep limit for %s." % args.routine)
        if not bulk and not args.session:
            return 0

    cur = next((d for d in recs if d.get("sessionId") in cur_ids or d.get("cliSessionId") in cur_ids), None)
    in_routine = bool(cur and cur.get("scheduledTaskId"))

    task_id = args.routine or (cur.get("scheduledTaskId") if in_routine else None)
    if not task_id:
        if args.json:
            pol = policies(cfg)
            print(json.dumps({"routines": [dict(r, newest=iso(r["newest"]), policy=pol.get(r["scheduledTaskId"]))
                                           for r in routines]}, indent=2))
        elif not routines:
            print("No scheduled-task runs found under %s" % os.path.join(app_dir(), "claude-code-sessions"))
        else:
            pol = policies(cfg)
            print("Pass --routine <scheduledTaskId>. Routines on this machine:")
            for r in routines:
                k = pol.get(r["scheduledTaskId"])
                print("  %6d runs  %-40s %-14s %s" % (r["runs"], r["scheduledTaskId"],
                                                     short_rule(k) if k else "", r["title"]))
        return 2 if (bulk or args.session) else 0

    runs = sorted((d for d in recs if d.get("scheduledTaskId") == task_id),
                  key=lambda d: (d.get("createdAt") or 0, d.get("sessionId")))
    if not runs:
        return refuse_unknown(task_id, routines)

    if args.save_policy:
        rs = cfg.get("routines")
        if not isinstance(rs, dict):
            rs = cfg["routines"] = {}
        rule = {k: v for k, v in (("keep", args.keep), ("keep_days", args.keep_days)) if v is not None}
        rs[task_id] = rule
        _write_json(config_path(), cfg)
        invalidate_cache()
        if not args.json:
            print("Saved: %s, %s. --all and the daily reminder now include it.\n"
                  % (task_id, describe_rule(rule.get("keep"), rule.get("keep_days"))))

    if not bulk and not args.session:
        print("Pass --keep N and/or --keep-days D or --older-than DATE (bulk), or --session <id> (single).")
        return 2

    # ---- candidates
    if args.session:
        s = args.session
        cand = [d for d in runs if s in (d.get("sessionId"), d.get("cliSessionId"))]
        if not cand:
            cand = [d for d in runs
                    if (d.get("sessionId") or "").startswith(s) or (d.get("cliSessionId") or "").startswith(s)
                    or (d.get("sessionId") or "").startswith("local_" + s)]
        if not cand:
            print("No run of %s matches --session %r." % (task_id, s))
            return 1
        if len(cand) > 1:
            print("REFUSE: --session %r matches %d runs; use a longer prefix:" % (s, len(cand)))
            for d in cand:
                print("    %s  %s" % (loc(d.get("createdAt")), d.get("sessionId")))
            return 2
        mode = "single run"
    else:
        cand = outside_keep(runs, args.keep, args.keep_days, before_ms)
        mode = describe_rule(args.keep, args.keep_days, before_ms)

    p = make_plan(task_id, runs, cand, mode, cfg, cur_ids, include_engaged=args.include_engaged,
                  unverifiable=args.unverifiable, window_min=args.live_window_minutes)
    title, buckets, will, sizes = p["title"], p["buckets"], p["will"], p["sizes"]
    ids = [d["sessionId"] for d in p["selected"]]
    batches = chunk(ids)
    freed, now_ms, window_min = p["freed"], p["now_ms"], p["window_min"]
    skipped_current, skipped_live = p["skipped_current"], p["skipped_live"]
    acted = act_on_selection(args, p["selected"], now_ms, window_min)
    if acted is not None:
        return acted

    if args.ids_file:
        with open(args.ids_file, "w", encoding="utf-8") as fh:
            json.dump({"scheduledTaskId": task_id, "title": title, "mode": mode,
                       "created": iso(now_ms), "count": len(ids), "batches": batches}, fh, indent=2)

    if args.json:
        def row(d):
            return {"sessionId": d.get("sessionId"), "cliSessionId": d.get("cliSessionId"),
                    "createdAt": iso(d.get("createdAt")), "humanReplies": d.get("_human"),
                    "archived": bool(d.get("isArchived"))}
        print(json.dumps({
            "version": __version__, "scheduledTaskId": task_id, "title": title, "mode": mode,
            "totalRuns": len(runs), "currentSessionInRoutine": in_routine,
            "savedPolicy": policies(load_config()).get(task_id),
            "buckets": {b: {"willDelete": will[b], "bytes": sizes[b], "runs": [row(d) for d in buckets[b]]}
                        for b in buckets},
            "skipped": {"current": [d.get("sessionId") for d in skipped_current],
                        "recentlyActive": [d.get("sessionId") for d in skipped_live]},
            "selected": {"count": len(ids), "bytes": freed, "batches": batches},
            "retentionNotes": retention_note(),
        }, indent=2))
        return 0

    print("Routine        : %s" % title)
    print("scheduledTaskId: %s" % task_id)
    print("Total runs     : %d" % len(runs))
    if in_routine:
        print("NOTE: this conversation is a routine run. The app's delete_session tool does not")
        print("      work here; run the deletion from an ordinary conversation.")
    print("\nPlan (%s):\n" % mode)
    for b in BUCKETS:
        rows = buckets[b]
        if not rows:
            continue
        state = "WILL DELETE" if will[b] else "PROTECTED (needs %s)" % FLAGS[b]
        if args.brief:
            print("%-32s %4d runs  %9s  %s  %s .. %s" % (LABELS[b], len(rows), mb(sizes[b]), state,
                                                       loc(rows[0].get("createdAt")), loc(rows[-1].get("createdAt"))))
            continue
        print("%s  (%d runs, %s)  %s" % (LABELS[b], len(rows), mb(sizes[b]), state))
        for d in rows:
            extra = "" if not d["_human"] else "  (%d human repl%s)" % (d["_human"], "y" if d["_human"] == 1 else "ies")
            if d.get("_returned"):
                extra = "  (came back after the trash: opened before the app restarted)"
            print("    %s  %s  %s%s" % (loc(d.get("createdAt")), d.get("sessionId"), title, extra))
        print()
    if args.brief:
        print()
    if skipped_current:
        print("Skipped (this conversation): %d" % len(skipped_current))
    if skipped_live:
        print("Skipped (active in the last %d min): %d" % (window_min, len(skipped_live)))
    print("Selected for deletion: %d runs, %s, in %d batch%s of <=%d" % (
        len(ids), mb(freed), len(batches), "" if len(batches) == 1 else "es", BATCH_SIZE))
    for b in ("engaged", "unverifiable"):
        if buckets[b] and not will[b]:
            print("  (%d %s run(s) protected; %s selects them)" % (len(buckets[b]), b, FLAGS[b]))
    print("\nPLAN ONLY: nothing was deleted. Deletion goes through the app's delete_session tool.")
    if (args.keep is not None or args.keep_days is not None) and not args.save_policy \
            and task_id not in policies(cfg):
        print("TIP: add --save-policy to remember this limit for the routine; then --all sweeps every "
              "saved routine at once and a daily reminder says when a sweep is due.")
    notes = retention_note()
    if notes:
        print("\nRETENTION: " + "\n           ".join(notes))
    if args.ids and batches:
        print("\nSESSION ID BATCHES (%d ids, %d batches):" % (len(ids), len(batches)))
        for bt in batches:
            print(json.dumps(bt))
    if args.ids_file:
        print("\nBatches written to %s" % args.ids_file)
    return 0 if ids else 1


if __name__ == "__main__":
    sys.exit(main())
