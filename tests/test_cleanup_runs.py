"""Tests for cleanup_runs.py. Standard library only: python -m unittest discover tests"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "skills", "routine-cleanup"))
import cleanup_runs as cr  # noqa: E402

DAY = 86400 * 1000
NOW = int(time.time() * 1000)
KICKOFF = '<scheduled-task name="nightly" file="/x/SKILL.md">\nDo the thing.\n</scheduled-task>'


def user(text, **extra):
    o = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
    o.update(extra)
    return o


def assistant(text="ok"):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def tool_result():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "output"}]}}


class Sandbox(unittest.TestCase):
    """A fake Claude config dir and desktop app dir."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.claude = os.path.join(self.tmp, "claude")
        self.app = os.path.join(self.tmp, "app")
        self.sessions = os.path.join(self.app, "claude-code-sessions", "ws", "win")
        self.projects = os.path.join(self.claude, "projects", "-proj")
        os.makedirs(self.sessions)
        os.makedirs(self.projects)
        self.env = {k: os.environ.get(k) for k in
                    ("CLAUDE_CONFIG_DIR", "ROUTINE_CLEANUP_APP_DIR",
                     "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID")}
        os.environ["CLAUDE_CONFIG_DIR"] = self.claude
        os.environ["ROUTINE_CLEANUP_APP_DIR"] = self.app
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("CLAUDE_CODE_HOST_SESSION_ID", None)
        self.n = 0

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_(self, task="nightly", age_days=10, messages=None, transcript=True, title="Nightly", **rec):
        """Create one run: a desktop record plus (optionally) a transcript."""
        self.n += 1
        cli = "cli-%04d" % self.n
        local = "local_%04d" % self.n
        created = NOW - int(age_days * DAY)
        d = {"sessionId": local, "cliSessionId": cli, "title": title, "scheduledTaskId": task,
             "createdAt": created, "lastActivityAt": created + 60000}
        d.update(rec)
        with open(os.path.join(self.sessions, local + ".json"), "w") as fh:
            json.dump(d, fh)
        if transcript:
            lines = [user(KICKOFF), assistant()] + (messages or [])
            with open(os.path.join(self.projects, cli + ".jsonl"), "w") as fh:
                for o in lines:
                    fh.write(json.dumps(o) + "\n")
        return local

    def plan(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cr.main(list(argv) + ["--json"])
        text = out.getvalue()
        return code, (json.loads(text) if text.strip().startswith("{") else text)

    def text(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cr.main(list(argv))
        return code, out.getvalue()


class EngagementTests(Sandbox):
    def bucket_of(self, local, plan):
        for b, v in plan["buckets"].items():
            if any(r["sessionId"] == local for r in v["runs"]):
                return b
        return None

    def test_classification(self):
        auto = self.run_()
        typed = self.run_(messages=[user("thanks, now fix the other one")])
        slash = self.run_(messages=[user("<command-name>/goal</command-name>\n<command-args>x</command-args>")])
        skill = self.run_(messages=[user("Base directory for this skill: /x\n# Skill", isMeta=True)])
        notif = self.run_(messages=[user("<task-notification>\n<summary>done</summary>")])
        remind = self.run_(messages=[user("<system-reminder>\nnote\n</system-reminder>")])
        tool = self.run_(messages=[tool_result()])
        stdout = self.run_(messages=[user("<local-command-stdout>Set model</local-command-stdout>")])
        side = self.run_(messages=[user("subagent prompt", isSidechain=True)])
        gone = self.run_(transcript=False)
        code, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertEqual(code, 0)
        for local in (auto, skill, notif, remind, tool, stdout, side):
            self.assertEqual(self.bucket_of(local, p), "autonomous", local)
        self.assertEqual(self.bucket_of(typed, p), "engaged")
        self.assertEqual(self.bucket_of(slash, p), "engaged")
        self.assertEqual(self.bucket_of(gone, p), "unverifiable")

    def test_string_content_and_bad_lines(self):
        local = self.run_()
        path = os.path.join(self.projects, "cli-%04d.jsonl" % self.n)
        with open(path, "a") as fh:
            fh.write("not json\n\n")
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "plain string"}}) + "\n")
        code, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertEqual(self.bucket_of(local, p), "engaged")


class SelectionTests(Sandbox):
    def ids(self, p):
        return [i for b in p["selected"]["batches"] for i in b]

    def test_keep_newest(self):
        old = [self.run_(age_days=d) for d in (30, 20, 10)]
        newest = self.run_(age_days=5)
        code, p = self.plan("--routine", "nightly", "--keep", "1")
        self.assertEqual(sorted(self.ids(p)), sorted(old))
        self.assertNotIn(newest, self.ids(p))

    def test_engaged_protected_unless_flag(self):
        e = self.run_(messages=[user("hi")])
        _, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertNotIn(e, self.ids(p))
        _, p = self.plan("--routine", "nightly", "--keep", "0", "--include-engaged")
        self.assertIn(e, self.ids(p))

    def test_unverifiable_default_config_and_flags(self):
        g = self.run_(transcript=False)
        _, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertNotIn(g, self.ids(p))
        _, p = self.plan("--routine", "nightly", "--keep", "0", "--include-unverifiable")
        self.assertIn(g, self.ids(p))
        with open(os.path.join(self.claude, "routine-cleanup.json"), "w") as fh:
            json.dump({"include_unverifiable": True}, fh)
        _, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertIn(g, self.ids(p))
        _, p = self.plan("--routine", "nightly", "--keep", "0", "--exclude-unverifiable")
        self.assertNotIn(g, self.ids(p))

    def test_recent_and_current_skipped(self):
        live = self.run_(age_days=0)
        cur = self.run_(age_days=3)
        os.environ["CLAUDE_CODE_HOST_SESSION_ID"] = cur
        _, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertNotIn(live, self.ids(p))
        self.assertNotIn(cur, self.ids(p))
        self.assertEqual(p["skipped"]["recentlyActive"], [live])
        self.assertEqual(p["skipped"]["current"], [cur])

    def test_other_routines_untouched(self):
        mine = self.run_(task="nightly")
        other = self.run_(task="nightly-2")
        _, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertEqual(self.ids(p), [mine])
        self.assertNotIn(other, self.ids(p))

    def test_batches_of_25(self):
        for i in range(60):
            self.run_(age_days=100 - i)
        _, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertEqual([len(b) for b in p["selected"]["batches"]], [25, 25, 10])

    def test_ids_file(self):
        a = self.run_()
        path = os.path.join(self.tmp, "ids.json")
        self.text("--routine", "nightly", "--keep", "0", "--ids-file", path)
        with open(path) as fh:
            data = json.load(fh)
        self.assertEqual(data["batches"], [[a]])
        self.assertEqual(data["scheduledTaskId"], "nightly")


class SafetyTests(Sandbox):
    def test_lists_routines_without_routine(self):
        self.run_(task="nightly")
        code, out = self.text()
        self.assertEqual(code, 0)
        self.assertIn("nightly", out)
        code, _ = self.text("--keep", "3")
        self.assertEqual(code, 2)

    def test_inexact_routine_refused_with_suggestions(self):
        self.run_(task="acme-bug-fixes", title="Acme bug fixes")
        code, out = self.text("--routine", "bug-fixes", "--keep", "0")
        self.assertEqual(code, 2)
        self.assertIn("REFUSE", out)
        self.assertIn("acme-bug-fixes", out)

    def test_ambiguous_session_prefix_refused(self):
        self.run_()
        self.run_()
        code, out = self.text("--routine", "nightly", "--session", "local_000")
        self.assertEqual(code, 2)
        self.assertIn("matches 2 runs", out)

    def test_unique_session(self):
        self.run_()
        b = self.run_()
        code, p = self.plan("--routine", "nightly", "--session", b)
        self.assertEqual(p["selected"]["batches"], [[b]])

    def test_needs_keep_or_session(self):
        self.run_()
        code, out = self.text("--routine", "nightly")
        self.assertEqual(code, 2)

    def test_corrupt_record_ignored(self):
        with open(os.path.join(self.sessions, "broken.json"), "w") as fh:
            fh.write("{not json")
        a = self.run_()
        code, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertEqual(p["selected"]["batches"], [[a]])

    def test_never_deletes_files(self):
        a = self.run_()
        before = sorted(os.listdir(self.sessions)) + sorted(os.listdir(self.projects))
        self.text("--routine", "nightly", "--keep", "0", "--ids")
        after = sorted(os.listdir(self.sessions)) + sorted(os.listdir(self.projects))
        self.assertEqual(before, after)

    def test_retention_reminder(self):
        self.run_()
        _, out = self.text("--routine", "nightly", "--keep", "0")
        self.assertIn("cleanupPeriodDays is 30 (the default)", out)
        with open(os.path.join(self.claude, "settings.json"), "w") as fh:
            json.dump({"cleanupPeriodDays": 3650, "desktopSessionCleanupPeriodDays": 14}, fh)
        _, out = self.text("--routine", "nightly", "--keep", "0")
        self.assertNotIn("cleanupPeriodDays is", out)
        self.assertIn("desktopSessionCleanupPeriodDays is 14", out)
        with open(os.path.join(self.claude, "settings.json"), "w") as fh:
            json.dump({"cleanupPeriodDays": 3650}, fh)
        _, out = self.text("--routine", "nightly", "--keep", "0")
        self.assertNotIn("RETENTION", out)
        _, p = self.plan("--routine", "nightly", "--keep", "0")
        self.assertEqual(p["retentionNotes"], [])

    def test_text_output(self):
        self.run_()
        self.run_(messages=[user("hello")])
        code, out = self.text("--routine", "nightly", "--keep", "0", "--ids")
        self.assertIn("WILL DELETE", out)
        self.assertIn("PROTECTED (needs --include-engaged)", out)
        self.assertIn("PLAN ONLY", out)
        self.assertIn("SESSION ID BATCHES", out)
        code, out = self.text("--routine", "nightly", "--keep", "0", "--brief")
        self.assertIn("AUTONOMOUS", out)


class PolicyTests(Sandbox):
    def cfg(self):
        with open(os.path.join(self.claude, "routine-cleanup.json")) as fh:
            return json.load(fh)

    def test_save_and_forget_policy(self):
        self.run_()
        code, out = self.text("--routine", "nightly", "--keep", "3", "--save-policy")
        self.assertIn("Saved: nightly, keeping newest 3", out)
        self.assertEqual(self.cfg()["routines"], {"nightly": {"keep": 3}})
        self.text("--routine", "nightly", "--forget-policy")
        self.assertEqual(self.cfg()["routines"], {})

    def test_save_policy_keeps_other_settings_and_refuses_unknown(self):
        with open(os.path.join(self.claude, "routine-cleanup.json"), "w") as fh:
            json.dump({"include_unverifiable": True}, fh)
        self.run_()
        code, out = self.text("--routine", "nightl", "--keep", "3", "--save-policy")
        self.assertEqual(code, 2)
        self.assertNotIn("routines", self.cfg())
        self.text("--routine", "nightly", "--keep", "3", "--save-policy")
        self.assertTrue(self.cfg()["include_unverifiable"])

    def test_save_policy_needs_keep(self):
        self.run_()
        code, _ = self.text("--routine", "nightly", "--save-policy")
        self.assertEqual(code, 2)

    def test_all_packs_routines_into_shared_batches(self):
        for task, n in (("a", 30), ("b", 30), ("c", 15)):
            for i in range(n):
                self.run_(task=task, age_days=100 - i)
        self.run_(task="b", messages=[user("hi")], age_days=1)  # engaged, protected
        for task, keep in (("a", 0), ("b", 0), ("c", 5)):
            self.text("--routine", task, "--keep", str(keep), "--save-policy")
        code, p = self.plan("--all")
        self.assertEqual(code, 0)
        self.assertEqual(p["selected"]["count"], 70)
        # One routine at a time would need 2 + 2 + 1 cards; packed it is 3.
        self.assertEqual([len(b) for b in p["selected"]["batches"]], [25, 25, 20])
        b = next(r for r in p["routines"] if r["scheduledTaskId"] == "b")
        self.assertEqual(b["protected"], {"engaged": 1, "unverifiable": 0})

    def test_all_reports_missing_and_needs_policies(self):
        code, out = self.text("--all")
        self.assertEqual(code, 2)
        self.assertIn("--save-policy", out)
        self.run_()
        self.text("--routine", "nightly", "--keep", "0", "--save-policy")
        cfg = self.cfg()
        cfg["routines"]["gone-routine"] = {"keep": 2}
        with open(os.path.join(self.claude, "routine-cleanup.json"), "w") as fh:
            json.dump(cfg, fh)
        code, p = self.plan("--all")
        self.assertEqual(p["missingRoutines"], ["gone-routine"])

    def test_all_rejects_single_routine_flags(self):
        code, _ = self.text("--all", "--routine", "nightly")
        self.assertEqual(code, 2)


class HookTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.spawned = 0
        self._spawn = cr.spawn_refresh
        cr.spawn_refresh = lambda: setattr(self, "spawned", self.spawned + 1)

    def tearDown(self):
        cr.spawn_refresh = self._spawn
        super().tearDown()

    def hook(self, prompt="hello"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cr.hook(json.dumps({"prompt": prompt}))
        self.assertEqual(code, 0)
        return out.getvalue()

    def backlog(self, n=30):
        for i in range(n):
            self.run_(age_days=100 - i)
        self.text("--routine", "nightly", "--keep", "0", "--save-policy")

    def test_silent_without_policies(self):
        for i in range(30):
            self.run_(age_days=100 - i)
        self.assertEqual(self.hook(), "")
        self.assertEqual(self.spawned, 0)

    def test_stale_cache_refreshes_in_background_then_reminds_once(self):
        self.backlog()
        self.assertEqual(self.hook(), "")
        self.assertEqual(self.spawned, 1)
        self.assertEqual(self.hook(), "")
        self.assertEqual(self.spawned, 1)  # no second refresh while one is running
        self.text("--all", "--refresh-cache")  # what the background refresh runs
        out = self.hook()
        self.assertIn("30 old routine runs", out)
        self.assertIn("2 approval cards", out)
        self.assertEqual(self.hook(), "")  # at most once a day

    def test_no_reminder_below_one_card_or_in_routine_runs(self):
        self.backlog(10)
        self.text("--all", "--refresh-cache")
        self.assertEqual(self.hook(), "")
        for i in range(20):
            self.run_(age_days=50 - i)
        self.text("--all", "--refresh-cache")
        self.assertEqual(self.hook(KICKOFF), "")
        self.assertIn("reminder", self.hook())

    def test_remind_false_and_bad_stdin(self):
        self.backlog()
        self.text("--all", "--refresh-cache")
        cfg = json.load(open(os.path.join(self.claude, "routine-cleanup.json")))
        cfg["remind"] = False
        json.dump(cfg, open(os.path.join(self.claude, "routine-cleanup.json"), "w"))
        self.assertEqual(self.hook(), "")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cr.hook("not json"), 0)


class AgeTests(Sandbox):
    def ids(self, *argv):
        code, p = self.plan(*argv)
        return code, [i for b in p["selected"]["batches"] for i in b] if isinstance(p, dict) else p

    def test_keep_days(self):
        old = [self.run_(age_days=d) for d in (90, 60, 45)]
        recent = [self.run_(age_days=d) for d in (20, 5)]
        code, ids = self.ids("--routine", "nightly", "--keep-days", "30")
        self.assertEqual(ids, old)
        self.assertTrue(set(recent).isdisjoint(ids))

    def test_recent_activity_counts_as_recent(self):
        a = self.run_(age_days=60, lastActivityAt=NOW - 2 * DAY)
        b = self.run_(age_days=60)
        code, ids = self.ids("--routine", "nightly", "--keep-days", "30")
        self.assertEqual(ids, [b])

    def test_keep_is_a_floor_for_keep_days(self):
        runs = [self.run_(age_days=d) for d in (90, 80, 70, 60)]
        code, ids = self.ids("--routine", "nightly", "--keep-days", "30", "--keep", "2")
        self.assertEqual(ids, runs[:2])
        _, p = self.plan("--routine", "nightly", "--keep-days", "30", "--keep", "2")
        self.assertEqual(p["mode"], "keeping newest 2 and last 30 days")

    def test_older_than_date(self):
        import datetime
        cutoff = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
        old = self.run_(age_days=60)
        self.run_(age_days=5)
        code, ids = self.ids("--routine", "nightly", "--older-than", cutoff)
        self.assertEqual(ids, [old])

    def test_bad_combinations(self):
        a = self.run_(age_days=60)
        for argv in (("--keep-days", "3", "--older-than", "2026-01-01"),
                     ("--session", a, "--keep-days", "3"),
                     ("--older-than", "31/12/2026"),
                     ("--keep-days", "-1"),
                     ("--older-than", "2026-01-01", "--save-policy")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                try:
                    code = cr.main(["--routine", "nightly"] + list(argv))
                except SystemExit as e:  # argparse refuses mutually exclusive flags
                    code = e.code
            self.assertEqual(code, 2, argv)

    def test_saved_day_policy_in_sweep(self):
        old = self.run_(task="a", age_days=60)
        self.run_(task="a", age_days=5)
        self.text("--routine", "a", "--keep-days", "30", "--save-policy")
        with open(os.path.join(self.claude, "routine-cleanup.json")) as fh:
            self.assertEqual(json.load(fh)["routines"], {"a": {"keep_days": 30}})
        code, p = self.plan("--all")
        self.assertEqual(p["selected"]["batches"], [[old]])
        self.assertEqual(p["routines"][0]["keepDays"], 30)
        self.assertIsNone(p["routines"][0]["keep"])


class TrashTests(Sandbox):
    def archived(self, **kw):
        return self.run_(isArchived=True, **kw)

    def record_path(self, local):
        return os.path.join(self.sessions, local + ".json")

    def transcript(self, n):
        return os.path.join(self.projects, "cli-%04d.jsonl" % n)

    def trash_root(self):
        return os.path.join(self.claude, "routine-cleanup-trash")

    def trash_dirs(self):
        return sorted(os.listdir(self.trash_root())) if os.path.isdir(self.trash_root()) else []

    def manifest(self, batch):
        return json.load(open(os.path.join(self.trash_root(), batch, "manifest.json")))

    def approve(self, *plan):
        path = os.path.join(self.tmp, "approved-%d.json" % len(os.listdir(self.tmp)))
        self.text(*(plan + ("--ids-file", path)))
        return path

    def trash(self, *plan, approved=None):
        approved = approved or self.approve(*plan)
        return self.text(*(plan + ("--trash", "--approved", approved)))

    PLAN = ("--routine", "nightly", "--keep", "0")

    def test_needs_an_approved_plan(self):
        self.archived(age_days=40)
        code, out = self.text(*(self.PLAN + ("--trash",)))
        self.assertEqual(code, 2)
        self.assertIn("--approved", out)
        empty = os.path.join(self.tmp, "empty.json")
        json.dump({"batches": []}, open(empty, "w"))
        code, out = self.text(*(self.PLAN + ("--trash", "--approved", empty)))
        self.assertEqual(code, 2)
        self.assertEqual(self.trash_dirs(), [])

    def test_to_archive_lists_unarchived(self):
        a = self.run_(age_days=50)
        b = self.archived(age_days=40)
        approved = self.approve(*self.PLAN)
        code, out = self.text(*(self.PLAN + ("--to-archive", "--approved", approved)))
        self.assertIn(a, out)
        self.assertNotIn(b, out)

    def test_trash_moves_only_archived_runs(self):
        a = self.run_(age_days=50)
        b = self.archived(age_days=40)
        code, out = self.trash(*self.PLAN)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(self.record_path(a)))
        self.assertFalse(os.path.exists(self.record_path(b)))
        self.assertFalse(os.path.exists(self.transcript(2)))
        self.assertIn("not archived", out)
        self.assertIn("quit the Claude app", out)
        [batch] = self.trash_dirs()
        self.assertEqual([r["sessionId"] for r in self.manifest(batch)["runs"]], [b])

    def test_runs_added_after_approval_are_left_alone(self):
        b = self.archived(age_days=40)
        approved = self.approve(*self.PLAN)
        c = self.archived(age_days=39)  # a run that appeared after the user said yes
        code, out = self.trash(*self.PLAN, approved=approved)
        self.assertFalse(os.path.exists(self.record_path(b)))
        self.assertTrue(os.path.exists(self.record_path(c)))
        self.assertIn("1 run the plan now selects was not approved", out)

    def test_pinned_and_recently_opened_runs_are_refused(self):
        p = self.archived(age_days=40, isStarred=True)
        f = self.archived(age_days=40, lastFocusedAt=NOW - 60000)
        code, out = self.trash(*self.PLAN)
        self.assertTrue(os.path.exists(self.record_path(p)))
        self.assertTrue(os.path.exists(self.record_path(f)))
        self.assertIn("pinned", out)
        self.assertIn("opened or active", out)

    def test_record_that_cannot_move_keeps_the_whole_run(self):
        b = self.archived(age_days=40)
        real = cr.shutil.move if hasattr(cr, "shutil") else None
        import shutil
        orig = shutil.move

        def flaky(src, dest):
            if src.endswith(b + ".json"):
                raise OSError("permission denied")
            return orig(src, dest)
        shutil.move = flaky
        try:
            code, out = self.trash(*self.PLAN)
        finally:
            shutil.move = orig
        self.assertTrue(os.path.exists(self.record_path(b)))
        self.assertTrue(os.path.exists(self.transcript(1)))  # transcript not moved either
        self.assertIn("Moved 0 runs", out)
        self.assertEqual(code, 1)
        self.assertIn("could not be moved", out)
        self.assertEqual(self.trash_dirs(), [])

    def test_later_file_failure_is_reported(self):
        b = self.archived(age_days=40)
        import shutil
        orig = shutil.move

        def flaky(src, dest):
            if src.endswith(".jsonl"):
                raise OSError("disk full")
            return orig(src, dest)
        shutil.move = flaky
        try:
            code, out = self.trash(*self.PLAN)
        finally:
            shutil.move = orig
        self.assertIn("some files stayed behind", out)
        [batch] = self.trash_dirs()
        self.assertEqual(self.manifest(batch)["runs"][0]["failed"][0]["error"], "disk full")
        self.assertEqual(code, 1)

    def test_interrupted_move_is_still_listed(self):
        b = self.archived(age_days=40)
        import shutil
        orig = shutil.move
        calls = []

        def crash(src, dest):
            calls.append(src)
            if len(calls) == 2:
                raise KeyboardInterrupt  # killed between the record and the transcript
            return orig(src, dest)
        shutil.move = crash
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.trash(*self.PLAN)
        finally:
            shutil.move = orig
        code, out = self.text("--list-trash")
        self.assertIn(b, out)
        [batch] = self.trash_dirs()
        [entry] = self.manifest(batch)["runs"]
        # The record's move is recorded; the transcript's planned destination is still listed.
        self.assertEqual(len(entry["files"]), 1)
        self.assertTrue(entry["pending"][0]["from"].endswith(".jsonl"))
        self.assertTrue(entry["pending"][0]["to"].startswith(b))

    def test_returned_run_is_selected_again_even_when_unverifiable_is_protected(self):
        b = self.archived(age_days=40)
        rec = json.load(open(self.record_path(b)))
        self.trash(*self.PLAN)
        rec["transcriptUnavailable"] = True  # the app writes the record back
        json.dump(rec, open(self.record_path(b), "w"))
        code, p = self.plan(*(self.PLAN + ("--exclude-unverifiable",)))
        self.assertEqual(p["selected"]["batches"], [[b]])
        code, out = self.trash(*self.PLAN)
        self.assertFalse(os.path.exists(self.record_path(b)))
        self.assertEqual(len(self.trash_dirs()), 2)

    def test_returned_run_with_a_new_human_reply_is_protected(self):
        b = self.archived(age_days=40)
        rec = json.load(open(self.record_path(b)))
        self.trash(*self.PLAN)
        json.dump(rec, open(self.record_path(b), "w"))
        with open(self.transcript(1), "w") as fh:  # a transcript with a reply exists again
            fh.write(json.dumps(user(KICKOFF)) + "\n" + json.dumps(user("keep this one")) + "\n")
        code, p = self.plan(*self.PLAN)
        self.assertEqual(p["selected"]["batches"], [])
        self.assertEqual(len(p["buckets"]["engaged"]["runs"]), 1)

    def test_empty_trash_after_configured_days(self):
        self.archived(age_days=40)
        self.trash(*self.PLAN)
        [batch] = self.trash_dirs()
        mpath = os.path.join(self.trash_root(), batch, "manifest.json")
        man = json.load(open(mpath))
        man["trashed_at"] -= 5 * DAY
        json.dump(man, open(mpath, "w"))
        self.text("--empty-trash")
        self.assertEqual(self.trash_dirs(), [batch])  # 5 days old, default 14
        with open(os.path.join(self.claude, "routine-cleanup.json"), "w") as fh:
            json.dump({"trash_days": 3}, fh)
        code, out = self.text("--empty-trash")
        self.assertIn("1 run older than 3 days", out)
        self.assertEqual(self.trash_dirs(), [])

    def test_list_trash_shows_session_ids(self):
        code, out = self.text("--list-trash")
        self.assertIn("empty", out)
        b = self.archived(age_days=40)
        self.trash(*self.PLAN)
        code, out = self.text("--list-trash")
        self.assertIn("1 runs", out)
        self.assertIn(b, out)

    def test_trash_with_saved_policies(self):
        b = self.archived(task="a", age_days=40)
        self.text("--routine", "a", "--keep", "0", "--save-policy")
        code, out = self.trash("--all")
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.record_path(b)))


    def test_any_reply_in_trash_history_keeps_protection(self):
        b = self.archived(age_days=40)
        rec = json.load(open(self.record_path(b)))
        self.trash(*self.PLAN)  # trashed with no reply
        json.dump(rec, open(self.record_path(b), "w"))
        with open(self.transcript(1), "w") as fh:  # came back and got a reply
            fh.write(json.dumps(user(KICKOFF)) + "\n" + json.dumps(user("keep this")) + "\n")
        self.trash(*(self.PLAN + ("--include-engaged",)))  # trashed again, with the override
        json.dump(rec, open(self.record_path(b), "w"))  # written back once more
        code, p = self.plan(*(self.PLAN + ("--exclude-unverifiable",)))
        self.assertEqual(p["selected"]["batches"], [])

    def test_nothing_moved_is_a_failure_exit(self):
        self.run_(age_days=40)  # not archived
        code, out = self.trash(*self.PLAN)
        self.assertEqual(code, 1)


    def test_engaged_history_survives_missing_or_regenerated_transcript(self):
        b = self.archived(age_days=40, messages=[user("keep this")])
        rec = json.load(open(self.record_path(b)))
        self.trash(*(self.PLAN + ("--include-engaged",)))  # trashed with an explicit yes
        json.dump(rec, open(self.record_path(b), "w"))  # written back, transcript gone
        code, p = self.plan(*(self.PLAN + ("--include-unverifiable",)))
        self.assertEqual(p["selected"]["batches"], [])
        self.assertEqual(len(p["buckets"]["engaged"]["runs"]), 1)
        with open(self.transcript(1), "w") as fh:  # a transcript with no replies appears
            fh.write(json.dumps(user(KICKOFF)) + "\n")
        code, p = self.plan(*(self.PLAN + ("--include-unverifiable",)))
        self.assertEqual(p["selected"]["batches"], [])

    def age_batch(self, batch, days=30):
        mpath = os.path.join(self.trash_root(), batch, "manifest.json")
        man = json.load(open(mpath))
        man["trashed_at"] -= days * DAY
        json.dump(man, open(mpath, "w"))

    def test_partial_move_is_kept_and_reported_never_finished_later(self):
        a = self.archived(age_days=41)
        b = self.archived(age_days=40)
        import shutil
        orig = shutil.move

        def flaky(src, dest):
            if src.endswith("cli-0002.jsonl"):
                raise OSError("busy")
            return orig(src, dest)
        shutil.move = flaky
        try:
            self.trash(*self.PLAN)
        finally:
            shutil.move = orig
        [batch] = self.trash_dirs()
        self.age_batch(batch)
        code, out = self.text("--empty-trash")
        self.assertIn("Kept " + b, out)
        self.assertIn(self.transcript(2), out)
        self.assertTrue(os.path.exists(self.transcript(2)))  # never moved after the fact
        self.assertEqual([r["sessionId"] for r in self.manifest(batch)["runs"]], [b])  # a purged
        self.assertFalse(os.path.isdir(os.path.join(self.trash_root(), batch, a)))
        os.remove(self.transcript(2))  # the user deletes the leftover by hand
        code, out = self.text("--empty-trash")
        self.assertEqual(self.trash_dirs(), [])

    def test_failed_purge_keeps_the_run_listed(self):
        b = self.archived(age_days=40)
        self.trash(*self.PLAN)
        [batch] = self.trash_dirs()
        self.age_batch(batch)
        import shutil
        orig = shutil.rmtree
        shutil.rmtree = lambda path, *a, **k: (_ for _ in ()).throw(OSError(13, "denied", path))
        try:
            code, out = self.text("--empty-trash")
        finally:
            shutil.rmtree = orig
        self.assertEqual(code, 1)
        self.assertIn("0 runs older than", out)
        self.assertIn("Could not delete " + b, out)
        code, out = self.text("--list-trash")
        self.assertIn(b, out)  # still listed, not orphaned
        self.text("--empty-trash")
        self.assertEqual(self.trash_dirs(), [])

    def test_to_archive_skips_runs_trash_would_refuse(self):
        a = self.run_(age_days=40)
        p = self.run_(age_days=41, isStarred=True)
        approved = self.approve(*self.PLAN)
        code, out = self.text(*(self.PLAN + ("--to-archive", "--approved", approved)))
        head = out.split("Skipped")[0]
        self.assertIn(a, head)
        self.assertNotIn(p, head)
        self.assertIn("pinned", out)


class RemindIntervalTests(HookTests):
    def test_remind_every_hours(self):
        self.backlog()
        self.text("--all", "--refresh-cache")
        self.assertIn("reminder", self.hook())
        cache_p = os.path.join(self.claude, "routine-cleanup-cache.json")
        cache = json.load(open(cache_p))
        cache["nudged_at"] -= 3 * 3600 * 1000
        json.dump(cache, open(cache_p, "w"))
        self.assertEqual(self.hook(), "")  # default: once a day
        cfg = json.load(open(os.path.join(self.claude, "routine-cleanup.json")))
        cfg["remind_every_hours"] = 2
        json.dump(cfg, open(os.path.join(self.claude, "routine-cleanup.json"), "w"))
        self.assertIn("reminder", self.hook())

    def test_one_off_overrides_do_not_feed_the_reminder(self):
        for i in range(30):
            self.run_(age_days=100 - i, messages=[user("hi")])  # all engaged
        self.text("--routine", "nightly", "--keep", "0", "--save-policy")
        self.text("--all", "--include-engaged")
        self.assertEqual(self.hook(), "")  # no count from the override run: recount instead
        self.text("--all", "--refresh-cache")
        self.assertEqual(self.hook(), "")  # default protections select nothing

    def test_policy_change_invalidates_the_count(self):
        self.backlog()
        self.text("--all", "--refresh-cache")
        self.text("--routine", "nightly", "--keep", "100", "--save-policy")
        self.assertEqual(self.hook(), "")  # stale count discarded: recount, no reminder
        self.assertEqual(self.spawned, 1)


@unittest.skipIf(os.name == "nt" or not shutil.which("sh"), "the hook command is a POSIX shell line")
class HookCommandTests(Sandbox):
    """Runs the exact command from hooks/hooks.json, not a mock."""

    def run_hook(self):
        import subprocess
        root = os.path.join(HERE, "..")
        with open(os.path.join(root, "hooks", "hooks.json")) as fh:
            cmd = json.load(fh)["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        env = dict(os.environ, CLAUDE_PLUGIN_ROOT=os.path.abspath(root))
        return subprocess.run(["sh", "-c", cmd], input='{"prompt": "hi"}', env=env,
                              capture_output=True, text=True, timeout=60)

    def test_silent_without_policies_and_gated_after_a_run(self):
        stamp = os.path.join(self.claude, "routine-cleanup-hook.stamp")
        r = self.run_hook()
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertFalse(os.path.exists(stamp))  # no saved limit: Python never ran
        with open(os.path.join(self.claude, "routine-cleanup.json"), "w") as fh:
            json.dump({"routines": {"nightly": {"keep": 1}}}, fh)
        r = self.run_hook()
        self.assertEqual(r.returncode, 0)
        self.assertTrue(os.path.exists(stamp))  # Python ran
        with open(stamp, "w") as fh:
            fh.write("marker\n")
        ten_min_ago = time.time() - 600
        os.utime(stamp, (ten_min_ago, ten_min_ago))
        r = self.run_hook()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(open(stamp).read(), "marker\n")  # within the hour: Python skipped
        hour_ago = time.time() - 3700
        os.utime(stamp, (hour_ago, hour_ago))
        self.run_hook()
        self.assertNotEqual(open(stamp).read(), "marker\n")  # past the hour: Python ran


if __name__ == "__main__":
    unittest.main()
