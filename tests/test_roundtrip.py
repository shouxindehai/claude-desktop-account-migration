"""End-to-end tests against a fake Claude app folder and ~/.claude in a temp directory.

Nothing here reads or writes the real app data: every path the tool uses is redirected with the
CLAUDE_MIGRATE_* environment variables, and apply runs with --no-quit --no-relaunch.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "plugins" / "account-migration" / "skills" / "account-migration" / "scripts" / "claude_migrate.py"

OLD_A, OLD_O = "aaaaaaaa-0000-4000-8000-000000000001", "oooooooo-0000-4000-8000-000000000001"
NEW_A, NEW_O = "bbbbbbbb-0000-4000-8000-000000000002", "pppppppp-0000-4000-8000-000000000002"
EMPTY_O = "eeeeeeee-0000-4000-8000-000000000009"
OLD_KEY, NEW_KEY = OLD_A + "/" + OLD_O, NEW_A + "/" + NEW_O

SEC_WORK = "cg-11111111-0000-4000-8000-000000000001"
SEC_PHD = "cg-22222222-0000-4000-8000-000000000002"
SEC_HIDDEN = "cg-33333333-0000-4000-8000-000000000003"
SEC_PHD_NEW = "cg-99999999-0000-4000-8000-000000000099"  # same name as SEC_PHD, made in the new account


def enc(p):
    import re
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest() if Path(p).exists() else None


def section(sid, name, order, shown=True):
    return {"id": sid, "kind": "manual", "name": name, "order": order, "collapsed": False, "shown": shown, "v": 2}


def builtin(kind, order):
    return {"id": kind, "kind": kind, "name": "", "order": order, "collapsed": False, "shown": True, "v": 2}


class Fake(object):
    def __init__(self, root):
        self.root = Path(root)
        self.app = self.root / "app"
        self.home = self.root / "home" / ".claude"
        self.kit = self.root / "kit"
        self.work = self.root / "work"
        self.old_dir = self.app / "claude-code-sessions" / OLD_A / OLD_O
        self.new_dir = self.app / "claude-code-sessions" / NEW_A / NEW_O
        self.cfg = self.app / "claude_desktop_config.json"
        self.scratch = self.app / "scratch-workspaces" / OLD_A / OLD_O / "scratch-2026-01-01-abcdef"

    # ------------------------------------------------------------ old account
    def build_old(self):
        self.old_dir.mkdir(parents=True)
        (self.work / "proj").mkdir(parents=True)
        self.scratch.mkdir(parents=True)
        (self.scratch / "notes.txt").write_text("scratch file")
        sessions = [
            self.sess("local_s1", "Thesis proposal", str(self.work / "proj"), 1000, mode="bypassPermissions", cu=True),
            self.sess("local_s2", "Fork of proposal", str(self.work / "proj"), 2000, parent="local_s1"),
            self.sess("local_s3", "Shop dashboard", str(self.work / "proj"), 3000, mode="auto"),
            self.sess("local_s4", "Old archived", str(self.work / "proj"), 500, archived=True),
            self.sess("local_s5", "Scratch idea", str(self.scratch), 4000),
        ]
        for d in sessions:
            self.write_session(self.old_dir, d)
        (self.old_dir / "archived-sessions.idx").write_text(json.dumps({"v": 1, "archived": ["local_s4"]}))
        (self.old_dir / "scheduled-tasks.json").write_text(json.dumps({
            "scheduledTasks": [{"id": "daily-report", "displayName": "Daily report", "cronExpression": "0 9 * * *", "enabled": True,
                                "cwd": str(self.work / "proj"), "permissionMode": "bypassPermissions", "approvedPermissions": ["Bash(*)"]}],
            "recordedSkips": {}}))
        cfg = {"preferences": {"epitaxyPrefs": {
            "dframe-code-sections": {OLD_KEY: {"sections": [
                builtin("pinned", 0), builtin("routines", 1),
                section(SEC_WORK, "Work", 2), section(SEC_PHD, "PhD", 3), section(SEC_HIDDEN, "Hidden stuff", 4, shown=False),
                builtin("sessions", 5)], "prefsSeeded": True}},
            "dframe-group-scopes": {OLD_KEY: {
                "groups": [{"id": SEC_WORK, "name": "Work", "mode": "code"}, {"id": SEC_PHD, "name": "PhD", "mode": "code"},
                           {"id": SEC_HIDDEN, "name": "Hidden stuff", "mode": "code"}],
                "assignments": {"code:local_s1": SEC_PHD, "code:local_s3": SEC_WORK, "code:local_s4": SEC_WORK},
                "order": {}}},
            "unrelated": {"keep": True}}}, "otherTopLevel": 1}
        self.cfg.write_text(json.dumps(cfg, indent=2))
        (self.app / "config.json").write_text(json.dumps({"lastKnownAccountUuid": OLD_A, "oauth:tokenCache": "SECRET"}))
        (self.app / "ccd-session-presets.json").write_text(json.dumps({"byAccount": {OLD_A: {"presets": [
            {"name": "Thesis", "target": {"cwd": str(self.work / "proj")}, "settings": {"model": "x"}}]}}}, indent="\t"))
        mem = self.home / "projects" / enc(str(self.work / "proj")) / "memory"
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("- a memory\n")
        self.home.joinpath("CLAUDE.md").write_text("# My notes\n\nkeep me\n")

    def sess(self, sid, title, cwd, t, mode="default", parent=None, archived=False, cu=False):
        d = {"sessionId": sid, "cliSessionId": "cli-" + sid, "cwd": cwd, "title": title, "createdAt": t, "lastActivityAt": t,
             "isArchived": archived, "permissionMode": mode, "model": "claude-x", "sessionPermissionUpdates": [{"rule": "Bash(*)"}],
             "alwaysAllowedReasons": ["x"]}
        if parent:
            d["spawnedFrom"] = {"sessionId": parent, "name": "fork", "userFork": True}
            d["forkedFromSessionId"] = parent
        if cu:
            d["cuAllowedApps"] = ["Finder"]
            d["chromePermissionMode"] = "skip_all_permission_checks"
        if mode == "bypassPermissions":
            d["bypassChosenInApp"] = True
        return d

    def write_session(self, folder, d):
        (folder / (d["sessionId"] + ".json")).write_text(json.dumps(d, separators=(",", ":")))
        tr = self.home / "projects" / enc(d["cwd"]) / (d["cliSessionId"] + ".jsonl")
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.write_text('{"type":"user"}\n')

    # ------------------------------------------------------------ new account
    def switch(self, deleted=(), pre_section=False):
        self.new_dir.mkdir(parents=True)
        (self.app / "claude-code-sessions" / NEW_A / EMPTY_O).mkdir(parents=True)  # an empty extra org folder
        self.write_session(self.new_dir, self.sess("local_n1", "First session in new account", str(self.work / "proj"), 9000))
        for sid in deleted:
            (self.new_dir / ("deleted_" + sid[len("local_"):])).write_text("")
        cfg = json.loads(self.cfg.read_text())
        if pre_section:
            ep = cfg["preferences"]["epitaxyPrefs"]
            ep["dframe-code-sections"][NEW_KEY] = {"sections": [builtin("pinned", 0), section(SEC_PHD_NEW, "PhD", 1), builtin("sessions", 2)]}
            ep["dframe-group-scopes"][NEW_KEY] = {"groups": [{"id": SEC_PHD_NEW, "name": "PhD", "mode": "code"}],
                                                  "assignments": {"code:local_n1": SEC_PHD_NEW}, "order": {}}
        self.cfg.write_text(json.dumps(cfg, indent=2))
        (self.app / "config.json").write_text(json.dumps({"lastKnownAccountUuid": NEW_A, "oauth:tokenCache": "SECRET2"}))

    def prefs(self):
        return json.loads(self.cfg.read_text())["preferences"]["epitaxyPrefs"]


class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cam-test-")
        self.f = Fake(self.tmp)
        self.f.build_old()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_tool(self, *args, ok=True, codes=(0,)):
        env = dict(os.environ)
        env.update({"CLAUDE_MIGRATE_APP_DIR": str(self.f.app), "CLAUDE_MIGRATE_CLAUDE_HOME": str(self.f.home),
                    "CLAUDE_MIGRATE_KIT_DIR": str(self.f.kit), "CLAUDE_MIGRATE_LANG": "en"})
        r = subprocess.run([sys.executable, str(TOOL)] + list(args), capture_output=True, text=True, env=env, input="")
        if ok:
            self.assertIn(r.returncode, codes, "%s\nSTDOUT:\n%s\nSTDERR:\n%s" % (args, r.stdout, r.stderr))
        return r

    def apply(self, *extra):
        return self.run_tool("apply", "--yes", "--no-quit", "--no-relaunch", "--force-inside", *extra)

    def new_session(self, sid):
        p = self.f.new_dir / (sid + ".json")
        return json.loads(p.read_text()) if p.exists() else None

    # ---------------------------------------------------------------- tests
    def test_full_roundtrip(self):
        f = self.f
        out = self.run_tool("accounts").stdout
        self.assertIn(OLD_KEY, out)
        self.assertIn("signed in", out)

        out = self.run_tool("snapshot").stdout
        self.assertIn("5 sessions, 3 sections, 3 assignments, 1 fork links", out)
        m = json.loads((f.kit / "manifest.json").read_text())
        self.assertEqual(m["oldKey"], OLD_KEY)
        child = [r for r in m["sessions"] if r["sessionId"] == "local_s2"][0]
        self.assertEqual(child["nestedUnder"], "local_s1")
        self.assertEqual(child["groupName"], "PhD")  # follows its parent
        for name in ("HANDOFF.md", "SESSIONS.md", "claude_migrate.py", "restore.command"):
            self.assertTrue((f.kit / name).exists(), name)
        self.assertIn("unset CLAUDECODE", (f.kit / "restore.command").read_text())
        self.assertTrue((f.kit / "snapshot" / "claude-home" / "projects" / enc(str(f.work / "proj")) / "memory" / "MEMORY.md").exists())
        self.assertNotIn("SECRET", "".join(p.read_text(errors="ignore") for p in f.kit.rglob("*") if p.is_file()))

        # NOTES.md is embedded and survives a re-snapshot; the diff reports a new session
        (f.kit / "NOTES.md").write_text("- artifact: Sales dashboard\n")
        f.write_session(f.old_dir, f.sess("local_s6", "Late addition", str(f.work / "proj"), 5000))
        out = self.run_tool("snapshot").stdout
        self.assertIn("1 new sessions: Late addition", out)
        self.assertIn("artifact: Sales dashboard", (f.kit / "HANDOFF.md").read_text())

        self.run_tool("pointer")
        cm = (f.home / "CLAUDE.md").read_text()
        self.assertIn("keep me", cm)
        self.assertIn("claude-desktop-account-migration:begin", cm)
        self.assertIn("status: pending", cm)
        self.assertTrue((f.home / "CLAUDE.md.before-migration-pointer").exists())

        # still the old account -> plan refuses
        r = self.run_tool("plan", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Still signed in to the old account", r.stdout)

        # switch; the scratch folder gets cleaned up in between
        f.switch(deleted=["local_s3"], pre_section=True)
        shutil.rmtree(f.scratch)

        before = sha(f.cfg)
        out = self.run_tool("plan").stdout
        self.assertEqual(sha(f.cfg), before, "plan must not write")
        self.assertIn(NEW_KEY, out)  # the org with sessions wins over the empty one
        self.assertIn("Sessions: add 5 (1 archived), skip 1", out)  # s3 was deleted in the new account
        self.assertIn("Sidebar sections: add 2 → Work, Hidden stuff", out)  # PhD exists there by name

        out = self.apply().stdout
        self.assertIn("Restore done", out)
        s1 = self.new_session("local_s1")
        self.assertEqual(s1["permissionMode"], "default")
        self.assertEqual(s1["sessionPermissionUpdates"], [])
        self.assertEqual(s1["alwaysAllowedReasons"], [])
        self.assertNotIn("cuAllowedApps", s1)
        self.assertNotIn("chromePermissionMode", s1)
        self.assertIsNone(s1["bypassChosenInApp"])
        self.assertEqual(self.new_session("local_s2")["spawnedFrom"]["sessionId"], "local_s1")
        self.assertIsNone(self.new_session("local_s3"), "a session deleted in the new account must not come back")
        self.assertEqual(self.new_session("local_n1")["title"], "First session in new account")
        self.assertIn("local_s4", json.loads((f.new_dir / "archived-sessions.idx").read_text())["archived"])
        task = json.loads((f.new_dir / "scheduled-tasks.json").read_text())["scheduledTasks"][0]
        self.assertFalse(task["enabled"])
        self.assertNotIn("permissionMode", task)
        self.assertEqual(task["approvedPermissions"], [])

        ep = f.prefs()
        secs = ep["dframe-code-sections"][NEW_KEY]["sections"]
        names = [s["name"] for s in secs if s["kind"] == "manual"]
        self.assertEqual(sorted(names), ["Hidden stuff", "PhD", "Work"])
        self.assertEqual([s["kind"] for s in secs][-1], "sessions")
        self.assertEqual([s["order"] for s in secs], list(range(len(secs))))
        asg = ep["dframe-group-scopes"][NEW_KEY]["assignments"]
        self.assertEqual(asg["code:local_s1"], SEC_PHD_NEW, "assignment points at the existing same-name section")
        self.assertEqual(asg["code:local_n1"], SEC_PHD_NEW)
        self.assertEqual(ep["dframe-code-sections"][OLD_KEY]["sections"][2]["id"], SEC_WORK, "old account untouched")
        self.assertEqual(ep["unrelated"], {"keep": True})
        self.assertEqual(json.loads(f.cfg.read_text())["otherTopLevel"], 1)
        pres = json.loads((f.app / "ccd-session-presets.json").read_text())
        self.assertEqual([p["name"] for p in pres["byAccount"][NEW_A]["presets"]], ["Thesis"])
        self.assertEqual((f.scratch / "notes.txt").read_text(), "scratch file")
        restored = json.loads((f.kit / "restored.json").read_text())
        self.assertEqual(restored["newKey"], NEW_KEY)
        self.assertTrue(Path(restored["backup"], "claude_desktop_config.json").exists())
        self.assertTrue(Path(restored["backup"], "target-sessions", "local_n1.json").exists())

        out = self.run_tool("verify").stdout
        self.assertIn("all in place", out)
        self.assertIn("deleted in the new account", out)

        # idempotent
        out = self.apply().stdout
        self.assertIn("Everything is already in the new account", out)

        # the app drops the sections it did not create itself. Work now has nothing to show (s3 was deleted
        # in the new account, s4 is archived) and Hidden stuff was empty: neither is recreated.
        cfg = json.loads(f.cfg.read_text())
        sp = cfg["preferences"]["epitaxyPrefs"]["dframe-code-sections"][NEW_KEY]
        sp["sections"] = [s for s in sp["sections"] if s.get("name") not in ("Work", "Hidden stuff")]
        f.cfg.write_text(json.dumps(cfg, indent=2))
        r = self.run_tool("verify")
        self.assertIn("not recreated unless the user wants them: 'Work', 'Hidden stuff'", r.stdout)
        rec = {x["name"]: x for x in json.loads(self.run_tool("sidebar-plan", "--missing", "--json").stdout)}
        self.assertEqual({k: v["status"] for k, v in rec.items()}, {"Work": "empty", "PhD": "ok", "Hidden stuff": "empty"})
        self.assertEqual(rec["Work"]["archivedMembers"], 1)
        full = json.loads(self.run_tool("sidebar-plan", "--json").stdout)
        phd = [x for x in full if x["name"] == "PhD"][0]
        self.assertEqual([x["sessionId"] for x in phd["move"]], ["local_s1"], "fork child follows its parent")
        self.assertFalse([x for x in full if x["name"] == "Hidden stuff"][0]["shown"])

        self.run_tool("pointer", "--restored")
        cm = (f.home / "CLAUDE.md").read_text()
        self.assertIn("restored on", cm)
        self.assertNotIn("status: pending", cm)
        self.assertEqual(cm.count("claude-desktop-account-migration:begin"), 1)
        self.run_tool("pointer", "--remove")
        self.assertNotIn("account-migration:begin", (f.home / "CLAUDE.md").read_text())

    def set_new_sidebar(self, sections, assignments):
        cfg = json.loads(self.f.cfg.read_text())
        ep = cfg["preferences"]["epitaxyPrefs"]
        ep["dframe-code-sections"][NEW_KEY] = {"sections": [builtin("pinned", 0)] + [section(i, n, k + 1) for k, (i, n) in enumerate(sections)] + [builtin("sessions", len(sections) + 1)]}
        ep["dframe-group-scopes"][NEW_KEY] = {"groups": [{"id": i, "name": n, "mode": "code"} for i, n in sections],
                                              "assignments": {"code:" + k: v for k, v in assignments.items()}, "order": {}}
        self.f.cfg.write_text(json.dumps(cfg, indent=2))

    def reconcile(self):
        return {x["name"]: x for x in json.loads(self.run_tool("sidebar-plan", "--missing", "--json").stdout)}

    def test_reorganized_sidebar_is_reconciled_not_recreated(self):
        f = self.f
        f.write_session(f.old_dir, f.sess("local_s7", "Shop analytics", str(f.work / "proj"), 3500))
        cfg = json.loads(f.cfg.read_text())
        cfg["preferences"]["epitaxyPrefs"]["dframe-group-scopes"][OLD_KEY]["assignments"]["code:local_s7"] = SEC_WORK
        f.cfg.write_text(json.dumps(cfg, indent=2))
        self.run_tool("snapshot")
        f.switch()
        self.apply()
        EVE, SHOP = "cg-eeeeeeee-0000-4000-8000-0000000000ee", "cg-ssssssss-0000-4000-8000-0000000000ss"

        # the app dropped the old sections; the user made one "Everything" section and filed PhD's and one of Work's sessions
        self.set_new_sidebar([(EVE, "Everything")], {"local_s1": EVE, "local_s3": EVE})
        rec = self.reconcile()
        self.assertEqual(rec["PhD"]["status"], "merged", "all of PhD (s1, its fork child follows) is filed already")
        self.assertEqual(rec["PhD"]["into"], {"Everything": 1})
        self.assertEqual(rec["Work"]["status"], "file")
        self.assertEqual(rec["Work"]["target"], "Everything", "the loose session joins its old section-mates")
        self.assertEqual([x["sessionId"] for x in rec["Work"]["move"]], ["local_s7"])
        self.assertEqual(rec["Hidden stuff"]["status"], "empty")
        r = self.run_tool("verify", codes=(2,))
        self.assertIn("'PhD': its sessions are all filed under Everything(1) already; not recreated", r.stdout)
        self.assertIn("file them under 'Everything'", r.stdout)
        self.assertNotIn("＋", r.stdout, "nothing is to be recreated")

        # once the loose one is filed too, nothing is left to do
        self.set_new_sidebar([(EVE, "Everything")], {"local_s1": EVE, "local_s3": EVE, "local_s7": EVE})
        r = self.run_tool("verify")
        self.assertIn("all in place", r.stdout)

        # split across two sections: still merged, but flagged so the user can check for a misfile
        self.set_new_sidebar([(EVE, "Everything"), (SHOP, "Shop")], {"local_s1": EVE, "local_s3": EVE, "local_s7": SHOP})
        rec = self.reconcile()
        self.assertEqual(rec["Work"]["status"], "merged")
        self.assertEqual(rec["Work"]["into"], {"Everything": 1, "Shop": 1})
        self.assertIn("went to more than one section", self.run_tool("verify").stdout)

        # the same-name section exists but the user moved one session elsewhere: it is not moved back
        self.set_new_sidebar([(SEC_WORK, "Work"), (SHOP, "Shop")], {"local_s3": SEC_WORK, "local_s7": SHOP, "local_s1": SHOP})
        rec = self.reconcile()
        self.assertEqual(rec["Work"]["status"], "ok")
        self.assertEqual(rec["Work"]["elsewhere"], [{"title": "Shop analytics", "now": "Shop"}])

        # nothing filed at all (the app dropped everything, the user changed nothing): recreate the old sections
        self.set_new_sidebar([], {})
        rec = self.reconcile()
        self.assertEqual(rec["Work"]["status"], "create")
        self.assertEqual(sorted(x["sessionId"] for x in rec["Work"]["move"]), ["local_s3", "local_s7"])
        self.assertEqual(rec["PhD"]["status"], "create")
        self.assertEqual([x["sessionId"] for x in rec["PhD"]["move"]], ["local_s1"])
        self.assertEqual(rec["Hidden stuff"]["status"], "empty")
        out = self.run_tool("sidebar-plan", "--missing").stdout
        self.assertIn("recreate 'Work' with 2 sessions", out)
        self.assertIn("local_s7  Shop analytics", out)

    def test_restore_from_snapshot_only(self):
        f = self.f
        self.run_tool("snapshot")
        shutil.rmtree(f.old_dir)  # the old account's live files are gone
        f.switch()
        out = self.run_tool("plan").stdout
        self.assertIn("source: snapshot", out)
        self.assertIn("Sessions: add 5", out)
        self.apply()
        self.assertEqual(self.new_session("local_s1")["permissionMode"], "default")
        ep = f.prefs()
        self.assertEqual(len([s for s in ep["dframe-code-sections"][NEW_KEY]["sections"] if s["kind"] == "manual"]), 3)
        self.assertIn("all in place", self.run_tool("verify").stdout)

    def test_live_deletion_after_snapshot_is_honored(self):
        f = self.f
        self.run_tool("snapshot")
        (f.old_dir / "local_s5.json").unlink()
        (f.old_dir / "deleted_s5").write_text("")
        f.switch()
        out = self.run_tool("plan").stdout
        self.assertIn("Sessions: add 4", out)

    def test_snapshot_refuses_kit_of_another_account(self):
        self.run_tool("snapshot")
        m = json.loads((self.f.kit / "manifest.json").read_text())
        m["oldKey"] = "someone/else"
        (self.f.kit / "manifest.json").write_text(json.dumps(m))
        r = self.run_tool("snapshot", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("belongs to another account", r.stdout)

    def test_chinese_output(self):
        env_lang = os.environ.get("CLAUDE_MIGRATE_LANG")
        r = self.run_tool("--lang", "zh", "snapshot")
        self.assertIn("快照完成", r.stdout)
        self.assertTrue((self.f.kit / "会话清单.md").exists())
        self.assertIn("交接文档", (self.f.kit / "HANDOFF.md").read_text())
        self.assertIn("--lang zh apply", (self.f.kit / "restore.command").read_text())
        self.assertEqual(env_lang, os.environ.get("CLAUDE_MIGRATE_LANG"))


if __name__ == "__main__":
    unittest.main()
