#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
claude-desktop-account-migration
================================

Move your Claude desktop app (Code tab) sessions from one account to another on the
same Mac: the session list, sidebar sections, which session sits in which section,
fork / nested-session links, scheduled tasks and session presets.

The transcripts (~/.claude/projects/**.jsonl) and file-based memory
(~/.claude/projects/*/memory/) are not tied to an account, so they stay where they
are; only the per-account index that points at them has to be carried over.

Commands
--------
  accounts  List every account / organization this Mac has Code-tab data for.
  snapshot  (old account) Build or refresh the handoff kit: raw copies, manifest,
            session tree, HANDOFF.md, a copy of this tool and restore.command.
            Re-run it any time; it reports what changed since the last snapshot.
  pointer   Add a marked block to ~/.claude/CLAUDE.md so that Claude, signed in to
            the next account, finds the handoff kit. --restored / --remove later.
  plan      (new account, read-only) Show what a restore would add.
  apply     (new account, macOS Terminal only) Quit Claude, back up, write, reopen.
  verify    (new account, read-only) Check the result file by file.
  sidebar-plan  With --missing: compare the old sections with the new sidebar as it is
            now and list only what is left to do (sections the user already merged are
            not recreated). Without: every old section, for rebuilding from scratch.

Safety
------
* No credentials are read or copied (config.json is only read for the account id).
* Permission modes are NOT carried over: restored sessions come back in `default`
  mode, session-level "always allow" rules, computer-use app grants and browser
  "skip checks" are cleared, and scheduled tasks come back disabled. The user turns
  them back on in the app if they want them.
* Additive only: sessions / sections that already exist in the new account are
  never overwritten. Everything apply touches is backed up first.

This relies on undocumented files of the Claude desktop app and may break when the
app changes. macOS only.
"""

import argparse
import copy
import datetime as _dt
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

VERSION = "1.1.0"
REPO_URL = "https://github.com/shouxindehai/claude-desktop-account-migration"

HOME = Path.home()
APP = Path(os.environ.get("CLAUDE_MIGRATE_APP_DIR") or (HOME / "Library" / "Application Support" / "Claude"))
CLAUDE_HOME = Path(os.environ.get("CLAUDE_MIGRATE_CLAUDE_HOME") or (HOME / ".claude"))
DEFAULT_KIT = Path(os.environ.get("CLAUDE_MIGRATE_KIT_DIR") or (HOME / "Documents" / "Claude-Account-Migration"))
SCRIPT = Path(__file__).resolve()
BUNDLE_ID = "com.anthropic.claudefordesktop"
APP_EXE = "/Applications/Claude.app/Contents/MacOS/Claude"

SESS_ROOT = APP / "claude-code-sessions"
SCRATCH_ROOT = APP / "scratch-workspaces"
DESKTOP_CFG = APP / "claude_desktop_config.json"
APP_CFG = APP / "config.json"
PRESETS = APP / "ccd-session-presets.json"

SECTIONS_KEY = "dframe-code-sections"
GROUPS_KEY = "dframe-group-scopes"
MARK_BEGIN = "<!-- claude-desktop-account-migration:begin -->"
MARK_END = "<!-- claude-desktop-account-migration:end -->"

LANG = "en"


def T(zh, en):
    return zh if LANG == "zh" else en


def detect_lang():
    for k in ("CLAUDE_MIGRATE_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        v = os.environ.get(k) or ""
        if v:
            return "zh" if v.lower().startswith("zh") else "en"
    try:
        out = subprocess.run(["defaults", "read", "-g", "AppleLanguages"], capture_output=True, text=True).stdout
        first = re.findall(r'"?([A-Za-z\-]+)"?', out)
        if first and first[0].lower().startswith("zh"):
            return "zh"
    except Exception:
        pass
    return "en"


# ---------------------------------------------------------------- helpers
def load_json(p, default=None):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(p, obj, style="pretty2"):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".migrate-tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if style == "compact":
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        elif style == "tab":
            json.dump(obj, f, ensure_ascii=False, indent="\t")
        else:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def write_text(p, s):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".migrate-tmp")
    tmp.write_text(s, encoding="utf-8")
    os.replace(tmp, p)


def now_stamp():
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def now_human():
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def fmt_ms(ms):
    if not ms:
        return ""
    return _dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.1f %s" % (n, unit)) if unit != "B" else ("%d B" % n)
        n /= 1024.0


def enc_cwd(p):
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def q(p):
    """Shell-quote a path for display in copy-pasteable commands."""
    s = str(p)
    return '"%s"' % s.replace('"', '\\"') if re.search(r"[^\w@%+=:,./-]", s) else s


def die(msg, code=1):
    print("\n" + T("[错误] ", "[error] ") + msg)
    sys.exit(code)


def current_account():
    cfg = load_json(APP_CFG, {}) or {}
    return cfg.get("lastKnownAccountUuid")


def epitaxy_prefs(cfg=None):
    cfg = cfg if cfg is not None else (load_json(DESKTOP_CFG, {}) or {})
    return (cfg.get("preferences") or {}).get("epitaxyPrefs") or {}


def orgs_of(acct):
    """Org folders of an account, best first: has sessions > registered in sidebar prefs > newest."""
    out = []
    d = SESS_ROOT / acct
    prefs = epitaxy_prefs()
    seeded = {
        k.partition("/")[2]
        for k in list((prefs.get(SECTIONS_KEY) or {}).keys()) + list((prefs.get(GROUPS_KEY) or {}).keys())
        if k.partition("/")[0] == acct
    }
    if d.is_dir():
        def rank(x):
            ts = [f.stat().st_mtime for f in x.glob("local_*.json")]
            return (1 if ts else 0, 1 if x.name in seeded else 0, max(ts) if ts else x.stat().st_mtime)

        out = [x.name for x in sorted([x for x in d.iterdir() if x.is_dir()], key=rank, reverse=True)]
    for o in sorted(seeded):
        if o not in out:
            out.append(o)
    return out


def resolve_key(acct, label):
    if not acct:
        die(T("找不到%s账号 ID（Claude 桌面版是否登录过？）。" % label, "Cannot find the %s account id (has the Claude desktop app been signed in?)." % label))
    orgs = orgs_of(acct)
    if not orgs:
        die(T(
            "%s账号 %s 在本机还没有 Code 会话目录。\n请先用这个账号登录 Claude 桌面版，打开 Code 标签页并新建一个会话，然后再运行。" % (label, acct),
            "The %s account %s has no Code-tab folder on this Mac yet.\nSign in to it in the Claude desktop app, open the Code tab and start one session, then run this again." % (label, acct),
        ))
    if len(orgs) > 1:
        print(T(
            "[提示] %s账号有多个组织目录：%s，选用 %s（有会话/已登记侧边栏的优先；可用 --old-key/--new-key 指定）" % (label, orgs, orgs[0]),
            "[note] the %s account has several organization folders: %s; using %s (the one with sessions / sidebar prefs wins; override with --old-key/--new-key)" % (label, orgs, orgs[0]),
        ), file=sys.stderr)
    return acct + "/" + orgs[0]


def app_running():
    try:
        out = subprocess.run(["ps", "-axo", "comm"], capture_output=True, text=True).stdout
    except Exception:
        return False
    return any(line.strip() == APP_EXE for line in out.splitlines())


def inside_claude_app():
    """True when this process descends from the Claude app (it would be killed when the app quits).

    Only the real process ancestry counts. Environment variables such as CLAUDECODE are not
    used: a Terminal.app that Claude launched with `open` inherits them, yet its processes are
    children of launchd and survive the app quitting.
    """
    pid = os.getppid()
    for _ in range(30):
        if pid <= 1:
            break
        try:
            r = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        except Exception:
            break
        if not r:
            break
        parts = r.split(None, 1)
        ppid, comm = int(parts[0]), (parts[1] if len(parts) > 1 else "")
        if "Claude.app/Contents" in comm or "Application Support/Claude/claude-code" in comm:
            return True
        pid = ppid
    return False


# ---------------------------------------------------------------- kit
class Kit(object):
    def __init__(self, path):
        self.dir = Path(path).expanduser().resolve()
        self.snap = self.dir / "snapshot"
        self.manifest = self.dir / "manifest.json"
        self.sessions_md = self.dir / T("会话清单.md", "SESSIONS.md")
        self.handoff = self.dir / "HANDOFF.md"
        self.notes = self.dir / "NOTES.md"
        self.tool = self.dir / "claude_migrate.py"
        self.restore_cmd = self.dir / "restore.command"
        self.backups = self.dir / "restore-backups"
        self.restored = self.dir / "restored.json"


def pick_kit(args):
    if getattr(args, "kit", None):
        return Kit(args.kit)
    if (SCRIPT.parent / "manifest.json").exists():
        return Kit(SCRIPT.parent)
    return Kit(DEFAULT_KIT)


# ---------------------------------------------------------------- source (old account data)
class Source(object):
    """Old-account data: the live files on this Mac when present (newest), else the kit snapshot."""

    def __init__(self, old_key, kit, prefer="auto"):
        self.key = old_key
        self.kit = kit
        self.acct, _, self.org = old_key.partition("/")
        live_dir = SESS_ROOT / self.acct / self.org
        snap_dir = kit.snap / "claude-code-sessions"
        use_live = live_dir.is_dir() and any(live_dir.glob("local_*.json"))
        if prefer == "snapshot":
            use_live = False
        if not use_live and not snap_dir.is_dir():
            die(T("旧账号的本机数据和快照都不存在，无法恢复。", "Neither the old account's live data nor a snapshot exists; nothing to restore."))
        self.kind = "live" if use_live else "snapshot"
        self.sess_dir = live_dir if use_live else snap_dir
        if use_live:
            prefs = epitaxy_prefs()
            self.sections = copy.deepcopy((prefs.get(SECTIONS_KEY) or {}).get(old_key))
            self.groups = copy.deepcopy((prefs.get(GROUPS_KEY) or {}).get(old_key))
            self.presets = copy.deepcopy(((load_json(PRESETS, {}) or {}).get("byAccount") or {}).get(self.acct))
        else:
            sp = load_json(kit.snap / "sidebar-prefs.json", {}) or {}
            self.sections = sp.get("sections")
            self.groups = sp.get("groups")
            self.presets = load_json(kit.snap / "session-presets.json")
        self.scratch_live = SCRATCH_ROOT / self.acct / self.org
        self.scratch_snap = kit.snap / "scratch-workspaces"

    def sessions(self):
        """Live wins; snapshot-only sessions are added unless the live folder marks them deleted."""
        out = {}
        if self.kind == "live":
            tomb = {f.name[len("deleted_"):] for f in self.sess_dir.glob("deleted_*")}
            snap_dir = self.kit.snap / "claude-code-sessions"
            if snap_dir.is_dir():
                for f in sorted(snap_dir.glob("local_*.json")):
                    d = load_json(f)
                    if d and d.get("sessionId") and d["sessionId"][len("local_"):] not in tomb:
                        out[d["sessionId"]] = d
        for f in sorted(self.sess_dir.glob("local_*.json")):
            d = load_json(f)
            if d and d.get("sessionId"):
                out[d["sessionId"]] = d
        return out

    def archived_idx(self):
        return load_json(self.sess_dir / "archived-sessions.idx", {"v": 1, "archived": []}) or {"v": 1, "archived": []}

    def scheduled(self):
        return load_json(self.sess_dir / "scheduled-tasks.json", {}) or {}


# ---------------------------------------------------------------- sanitizing
def sanitize_session(d):
    d = copy.deepcopy(d)
    d["permissionMode"] = "default"
    d["sessionPermissionUpdates"] = []
    d["alwaysAllowedReasons"] = []
    for k in ("cuAllowedApps", "cuGrantFlags", "cuFlagsGrantedAt", "chromePermissionMode"):
        d.pop(k, None)
    if "bypassChosenInApp" in d:
        d["bypassChosenInApp"] = None
    if "autoChosenInApp" in d:
        d["autoChosenInApp"] = False
    return d


def sanitize_task(t):
    t = copy.deepcopy(t)
    t["enabled"] = False
    t.pop("permissionMode", None)
    t.pop("permissionModeCarried", None)
    t["approvedPermissions"] = []
    return t


# ---------------------------------------------------------------- merging
def section_id_map(src, dst):
    """Old section id -> new-account section id for sections that already exist there: same id, or the
    same name (a section the user or Claude recreated through the app gets a new id)."""
    src_secs = [s for s in (src or {}).get("sections", []) if s.get("kind") == "manual"]
    dst_secs = [s for s in (dst or {}).get("sections", []) if s.get("kind") == "manual"]
    dst_ids = {s.get("id") for s in dst_secs}
    src_ids = {s.get("id") for s in src_secs}
    out = {s.get("id"): s.get("id") for s in src_secs if s.get("id") in dst_ids}
    free = [s for s in dst_secs if s.get("id") not in src_ids]
    for s in src_secs:
        if s.get("id") in out:
            continue
        hit = next((d for d in free if d.get("name") == s.get("name")), None)
        if hit:
            out[s.get("id")] = hit.get("id")
            free.remove(hit)
    return out


def merge_sections(src, dst):
    if not src:
        return dst, []
    if not dst or not [s for s in dst.get("sections", []) if s.get("kind") == "manual"]:
        return copy.deepcopy(src), [s.get("name") for s in src.get("sections", []) if s.get("kind") == "manual"]
    merged = copy.deepcopy(dst)
    known = section_id_map(src, dst)
    add = [copy.deepcopy(s) for s in src.get("sections", []) if s.get("kind") == "manual" and s.get("id") not in known]
    secs = merged.get("sections", [])
    idx = next((i for i, s in enumerate(secs) if s.get("kind") == "sessions"), len(secs))
    secs[idx:idx] = add
    for i, s in enumerate(secs):
        s["order"] = i
    merged["sections"] = secs
    return merged, [s.get("name") for s in add]


def merge_groups(src, dst, idmap=None):
    """Add the old account's groups and assignments; assignments into a section the new account already
    has under another id (idmap) are pointed at that id. Existing assignments are never changed."""
    if not src:
        return dst, 0
    idmap = {k: v for k, v in (idmap or {}).items() if k != v}
    merged = copy.deepcopy(dst) if dst else {}
    gids = {g.get("id") for g in merged.get("groups", [])}
    for g in src.get("groups", []):
        if g.get("id") not in gids and g.get("id") not in idmap:
            merged.setdefault("groups", []).append(copy.deepcopy(g))
    n = 0
    asg = merged.setdefault("assignments", {})
    for k, v in (src.get("assignments") or {}).items():
        if k not in asg:
            asg[k] = idmap.get(v, v)
            n += 1
    order = merged.setdefault("order", {})
    for gid, lst in (src.get("order") or {}).items():
        gid = idmap.get(gid, gid)
        cur = order.get(gid) or []
        order[gid] = list(lst) + [x for x in cur if x not in lst]
    return merged, n


# ---------------------------------------------------------------- manifest
def parent_of(d, ids):
    sp = d.get("spawnedFrom") or {}
    p = sp.get("sessionId")
    if p and not d.get("lineageDetached") and p in ids:
        return p
    return None


def transcript_path(d):
    return CLAUDE_HOME / "projects" / enc_cwd(d.get("cwd") or "") / (str(d.get("cliSessionId")) + ".jsonl")


def build_manifest(src):
    sess = src.sessions()
    ids = set(sess)
    sections = (src.sections or {}).get("sections", [])
    groups = src.groups or {}
    asg = groups.get("assignments") or {}
    gname = {g.get("id"): g.get("name") for g in groups.get("groups", [])}
    for s in sections:
        if s.get("kind") == "manual":
            gname.setdefault(s.get("id"), s.get("name"))

    def group_of(sid, seen):
        g = asg.get("code:" + sid)
        if g:
            return g
        p = parent_of(sess[sid], ids)
        if p and p not in seen:
            seen.add(sid)
            return group_of(p, seen)
        return None

    rows = []
    tsize = 0
    for sid, d in sess.items():
        tp = transcript_path(d)
        if tp.exists():
            tsize += tp.stat().st_size
        sp = d.get("spawnedFrom") or {}
        g = group_of(sid, set())
        rows.append({
            "sessionId": sid,
            "title": d.get("title"),
            "cwd": d.get("cwd") or "",
            "cliSessionId": d.get("cliSessionId"),
            "transcript": str(tp),
            "transcriptExists": tp.exists(),
            "isArchived": bool(d.get("isArchived")),
            "createdAt": fmt_ms(d.get("createdAt")),
            "lastActivityAt": fmt_ms(d.get("lastActivityAt")),
            "groupId": g,
            "groupName": gname.get(g),
            "nestedUnder": parent_of(d, ids),
            "forkedFromSessionId": d.get("forkedFromSessionId"),
            "spawnedFrom": {k: sp.get(k) for k in ("sessionId", "name", "userFork", "sideSession")} if sp else None,
            "lineageDetached": bool(d.get("lineageDetached")),
            "scheduledTaskId": d.get("scheduledTaskId"),
            "model": d.get("model"),
            "effort": d.get("effort"),
            "formerPermissionMode": d.get("permissionMode"),
        })
    rows.sort(key=lambda r: r["lastActivityAt"], reverse=True)
    sched = src.scheduled()
    mem_dirs = glob.glob(str(CLAUDE_HOME / "projects" / "*" / "memory"))
    return {
        "tool": "claude-desktop-account-migration",
        "toolVersion": VERSION,
        "generatedAt": _dt.datetime.now().isoformat(timespec="seconds"),
        "source": src.kind,
        "oldKey": src.key,
        "oldAccountUuid": src.acct,
        "oldOrgUuid": src.org,
        "sections": [{k: s.get(k) for k in ("id", "kind", "name", "order", "collapsed", "shown")} for s in sections],
        "groups": groups.get("groups", []),
        "groupAssignments": asg,
        "groupOrder": groups.get("order", {}),
        "sessions": rows,
        "scheduledTasks": [
            {k: t.get(k) for k in ("id", "displayName", "cronExpression", "enabled", "cwd", "filePath", "notifySessionId", "permissionMode")}
            for t in sched.get("scheduledTasks", [])
        ],
        "presets": [{"name": p.get("name"), "target": p.get("target"), "settings": p.get("settings")} for p in ((src.presets or {}).get("presets") or [])],
        "stats": {"transcriptBytes": tsize, "memoryDirs": len(mem_dirs)},
    }


def manual_sections(m):
    return [s for s in m.get("sections", []) if s.get("kind") == "manual"]


def render_sessions_md(m):
    rows = m["sessions"]
    by_id = {r["sessionId"]: r for r in rows}
    kids = {}
    for r in rows:
        if r["nestedUnder"]:
            kids.setdefault(r["nestedUnder"], []).append(r)

    def line(r, depth):
        tag = []
        if r["isArchived"]:
            tag.append(T("已归档", "archived"))
        if r["spawnedFrom"] and r["spawnedFrom"].get("name"):
            tag.append("fork:" + str(r["spawnedFrom"]["name"]))
        if not r["transcriptExists"]:
            tag.append(T("⚠无对话记录", "⚠ no transcript"))
        t = (" (" + ", ".join(tag) + ")") if tag else ""
        out = ["%s- **%s**%s  `%s`" % ("  " * depth, r["title"], t, r["sessionId"])]
        out.append("%s  - %s `%s` · %s %s" % ("  " * depth, T("目录", "folder"), r["cwd"], T("最后活动", "last active"), r["lastActivityAt"]))
        for c in sorted(kids.get(r["sessionId"], []), key=lambda x: x["lastActivityAt"], reverse=True):
            out += line(c, depth + 1)
        return out

    out = [T("# 会话清单（旧账号 %s）", "# Session list (old account %s)") % m["oldAccountUuid"], ""]
    out.append(T("生成时间 %s · 共 %d 个会话（含已归档）。缩进 = fork / 子会话（侧边栏里的嵌套）。`local_…` 是会话 ID，恢复后不变。",
                 "Generated %s · %d sessions (archived included). Indent = fork / child session (nested in the sidebar). `local_…` is the session id; it does not change on restore.")
               % (m["generatedAt"], len(rows)))
    out.append("")
    for s in sorted(manual_sections(m), key=lambda s: s["order"]):
        members = [r for r in rows if r["groupId"] == s["id"] and not (r["nestedUnder"] and by_id[r["nestedUnder"]]["groupId"] == s["id"])]
        hidden = "" if s.get("shown", True) else T("（侧边栏中已隐藏）", " (hidden in the sidebar)")
        out += ["## %s%s" % (s["name"], hidden), ""]
        if not members:
            out.append(T("_（空）_", "_(empty)_"))
        for r in sorted(members, key=lambda x: x["lastActivityAt"], reverse=True):
            out += line(r, 0)
        out.append("")
    out += [T("## 未分组", "## Not in a section"), ""]
    for r in [r for r in rows if not r["groupId"] and not r["nestedUnder"]]:
        out += line(r, 0)
    out.append("")
    if m["scheduledTasks"]:
        out += [T("## 定时任务", "## Scheduled tasks"), ""]
        for t in m["scheduledTasks"]:
            out.append("- **%s** `%s` cron `%s` (%s)" % (t["displayName"], t["id"], t["cronExpression"], T("启用", "enabled") if t["enabled"] else T("停用", "disabled")))
        out.append("")
    if m["presets"]:
        out += [T("## 会话预设", "## Session presets"), ""]
        for p in m["presets"]:
            out.append("- %s → `%s`" % (p["name"], (p.get("target") or {}).get("cwd")))
        out.append("")
    return "\n".join(out)


def diff_manifests(prev, cur):
    """Human-readable list of changes between two manifests of the same account."""
    lines = []
    P = {r["sessionId"]: r for r in prev.get("sessions", [])}
    C = {r["sessionId"]: r for r in cur.get("sessions", [])}
    new = [C[s] for s in C if s not in P]
    gone = [P[s] for s in P if s not in C]
    if new:
        lines.append(T("新增 %d 个会话：", "%d new sessions: ") % len(new) + T("、", ", ").join("%s%s" % (r["title"], (" [" + r["groupName"] + "]") if r["groupName"] else "") for r in sorted(new, key=lambda r: r["lastActivityAt"])))
    if gone:
        lines.append(T("消失 %d 个会话（已删除）：", "%d sessions gone (deleted): ") % len(gone) + T("、", ", ").join(r["title"] or "?" for r in gone))
    fields = (("title", T("标题", "title")), ("groupName", T("分组", "section")), ("nestedUnder", T("嵌套", "nesting")), ("isArchived", T("归档", "archived")), ("cwd", T("目录", "folder")))
    changed, active = [], []
    for s in P:
        if s in C:
            a, b = P[s], C[s]
            ch = ["%s %s→%s" % (lbl, a[k], b[k]) for k, lbl in fields if a.get(k) != b.get(k)]
            if ch:
                changed.append("%s（%s）" % (b["title"], "; ".join(ch)) if LANG == "zh" else "%s (%s)" % (b["title"], "; ".join(ch)))
            if a.get("lastActivityAt") != b.get("lastActivityAt"):
                active.append(b["title"])
    if changed:
        lines.append(T("属性变化：", "Changed: ") + T("、", ", ").join(changed))
    if active:
        lines.append(T("%d 个会话有新对话：", "%d sessions have new messages: ") % len(active) + T("、", ", ").join(active))
    ps = {s["id"]: s for s in prev.get("sections", [])}
    cs = {s["id"]: s for s in cur.get("sections", [])}
    for i, s in cs.items():
        if s["kind"] != "manual":
            continue
        if i not in ps:
            lines.append(T("新分组：", "New section: ") + str(s["name"]))
        else:
            d = [k for k in ("name", "shown", "collapsed") if ps[i].get(k) != s.get(k)]
            if d:
                lines.append(T("分组「%s」变化：", "Section '%s' changed: ") % s["name"] + ", ".join("%s %s→%s" % (k, ps[i].get(k), s.get(k)) for k in d))
    for i, s in ps.items():
        if s["kind"] == "manual" and i not in cs:
            lines.append(T("删除分组：", "Section removed: ") + str(s["name"]))
    pt = {t["id"]: t for t in prev.get("scheduledTasks", [])}
    ct = {t["id"]: t for t in cur.get("scheduledTasks", [])}
    for i, t in ct.items():
        if i not in pt:
            lines.append(T("新定时任务：", "New scheduled task: ") + str(t["displayName"]))
        elif pt[i].get("enabled") != t.get("enabled"):
            lines.append(T("定时任务「%s」%s", "Scheduled task '%s' %s") % (t["displayName"], T("已启用", "enabled") if t.get("enabled") else T("已停用", "disabled")))
    for i, t in pt.items():
        if i not in ct:
            lines.append(T("删除定时任务：", "Scheduled task removed: ") + str(t["displayName"]))
    pp = {p["name"] for p in prev.get("presets", [])}
    cp = {p["name"] for p in cur.get("presets", [])}
    if cp - pp:
        lines.append(T("新预设：", "New presets: ") + ", ".join(sorted(cp - pp)))
    if pp - cp:
        lines.append(T("删除预设：", "Presets removed: ") + ", ".join(sorted(pp - cp)))
    return lines


# ---------------------------------------------------------------- HANDOFF.md
def render_handoff(m, kit, changes, prev_at):
    rows = m["sessions"]
    n, na = len(rows), sum(1 for r in rows if r["isArchived"])
    secs = manual_sections(m)
    nest = sum(1 for r in rows if r["nestedUnder"])
    modes = Counter(r["formerPermissionMode"] for r in rows)
    modes_s = ", ".join("%s %d" % (k, v) for k, v in modes.most_common())
    tasks = m["scheduledTasks"]
    presets = [p["name"] for p in m["presets"]]
    tool = q(kit.tool)
    rc = q(kit.restore_cmd)
    tsize = fmt_size(m.get("stats", {}).get("transcriptBytes", 0))
    notes = kit.notes.read_text(encoding="utf-8").strip() if kit.notes.exists() else ""
    sec_names = T("、", ", ").join("%s%s" % (s["name"], "" if s.get("shown", True) else T("（隐藏）", " (hidden)")) for s in secs) or "-"
    task_s = T("、", ", ").join("%s（%s）" % (t["displayName"], T("启用", "enabled") if t["enabled"] else T("停用", "disabled")) for t in tasks) or T("无", "none")

    if LANG == "zh":
        out = """# Claude 换账号交接文档

> 由 [claude-desktop-account-migration](%(repo)s) v%(ver)s 于 %(now)s 生成。旧账号 `%(acct)s`（组织 `%(org)s`）。
> 目标：换新账号后，把 Claude 桌面版 Code 标签页里的会话、侧边栏分组、会话归组、fork/嵌套关系、定时任务、会话预设恢复回来；对话记录和记忆原地保留，无缝接上。

---

## 0. 新账号里的 Claude：先读这一节

用户让你「按交接文档恢复」时，按下面做：

1. **只读预检**：`python3 %(tool)s plan`，把结果整理给用户看。
   - 报「当前登录的仍是旧账号」：用户还没切号，停下。
   - 报「新账号在本机还没有 Code 会话目录」：让用户在新账号里先新建任意一个 Code 会话。
   - 提示「有多个组织目录」：说明选中了哪个；选错时用 `--new-key <账号UUID>/<组织UUID>`。
2. **用户同意后**：`open %(rc)s`。这会打开 macOS「终端」窗口，再显示一遍计划，**由用户在窗口里输入 `y`**；随后脚本退出 Claude → 写入 → 重新打开 Claude。事先告诉用户当前对话会中断。
   - 不要用 Bash 工具或 App 内置终端直接跑 `apply`：App 退出时会把它一起杀掉（脚本也会拒绝）。
   - 窗口里报「不能在 Claude App 内部运行」或打不开时，不要反复重试：用 `open -R %(rc)s` 在访达里选中它，请用户**自己双击**；或让用户在「终端」App 里运行 `python3 %(tool)s apply`。
3. **重开后核对**（用户说「核对账号迁移」时）：`python3 %(tool)s verify`。
   - **对照，不要照搬**：App 重启时可能丢掉直接写进配置的分组，用户也可能已经在新账号里重新整理过（把几个旧分组并成一个、改名、挪会话）。按名字把旧分组全部建回来会和用户的新方案重复。verify 和 `python3 %(tool)s sidebar-plan --missing` 是拿旧分组和**现在的**侧边栏逐个对照：会话都已经归到别处的旧分组算「已并入」，不重建；用户挪走的会话不移回；空的旧分组默认不建；只处理没有归组的会话（放进同名分组，或它的老同组会话去了的分组，实在没有才重建旧分组）。
   - 把对照结果整理成方案给用户看（保留什么、新建什么、移哪些会话；「⚠ 分到了不止一个分组」的要请用户确认有没有放错），用户同意后再用 create_section 拿 id、move_sessions 移入列出的会话（只移父会话，fork 子会话会跟着走；已归档的移不了）。
   - 隐藏的分组，工具不能放入、删除或隐藏，请用户自己在侧边栏里操作。
   - 新账号里已有、旧账号没有的分组是用户自己建的，不要动。
   - 随机打开 1～2 个会话确认能看到旧对话。
4. 提醒用户第 3 节「恢复后要手动做的」。
5. 最后运行 `python3 %(tool)s pointer --restored`，更新 CLAUDE.md 里的状态。

**安全约定**：权限模式故意不迁移（恢复后都是 default，会话级「始终允许」、computer-use 授权、浏览器跳过检查清空，定时任务恢复为停用）。不要替用户改回 auto/bypass，也不要改 settings.json 的默认权限。

---

## 1. 换号之前

| 事项 | 说明 |
|---|---|
| 不要删这些位置 | `~/.claude/`（尤其 `projects/` = 所有对话记录和记忆）、`~/Library/Application Support/Claude/`（尤其 `claude-code-sessions/`、`scratch-workspaces/`）、本文件夹。清理登录痕迹只能在恢复完成之后，且必须保留 `~/.claude/projects/`。 |
| 快照 | 最近一次：%(now)s。换号前可以再跑 `python3 %(tool)s snapshot`；不跑也行，恢复时优先读本机实时数据。 |
| 账号级资产 | Artifacts、claude.ai 聊天/项目/记忆、云端连接器跟随旧账号，换号后打不开。清单见第 6 节，到期前导出。 |
| 切号 | Claude 桌面版左下角头像 → 退出登录 → 登录新账号。 |

## 2. 换号之后（用户只需三步）

1. 登录新账号 → 打开 **Code** 标签 → 随便选个文件夹**新建一个会话**。
2. 在这个会话里说：**「按交接文档恢复」**。
3. 同意计划 → 在弹出的「终端」里输入 `y`（没弹出就在访达里双击 `restore.command`）→ 等 Claude 自动重启 → 再开一个会话说「**核对账号迁移**」，Claude 会拿旧分组和你现在的侧边栏对照，给出合并方案。

## 3. 迁移范围

**自动恢复**
- %(n)d 个 Code 会话（含 %(na)d 个已归档），会话 ID、标题、目录、模型、归档状态不变
- %(ns)d 个侧边栏分组：%(sec_names)s（顺序、折叠、隐藏状态不变）
- %(ng)d 条会话归组；%(nest)d 条 fork / 子会话嵌套关系
- 定时任务：%(task_s)s → 恢复为停用
- 会话预设：%(presets)s

**原地保留，不用迁**
- 对话记录 `~/.claude/projects/**.jsonl`（本清单涉及 %(tsize)s）和 %(nmem)d 个项目的记忆 `~/.claude/projects/*/memory/`
- `~/.claude/CLAUDE.md`、本地技能 `~/.claude/skills/`、`~/.claude.json` 里的本机 MCP

**恢复后要手动做的**
- 权限模式（原来：%(modes)s）：打开要继续用的会话，自己在模式选择里切回去。
- 定时任务：确认后手动启用。
- 账号级连接器、插件、computer-use / 浏览器授权：在新账号里重新启用或批准。

## 4. 原理、兜底与回滚

Code 会话的「目录信息」按 `账号UUID/组织UUID` 分开存，换号后新账号看不到；对话记录不分账号。恢复 = 把旧账号那份目录信息复制到新账号名下。

| 内容 | 位置 |
|---|---|
| 会话元数据（含 fork 父会话 `spawnedFrom`） | `~/Library/Application Support/Claude/claude-code-sessions/<账号>/<组织>/local_<id>.json` |
| 已归档索引 / 定时任务 | 同目录 `archived-sessions.idx` / `scheduled-tasks.json` |
| 侧边栏分组 | `claude_desktop_config.json` → `preferences.epitaxyPrefs["dframe-code-sections"]["<账号>/<组织>"]` |
| 会话归组 | `claude_desktop_config.json` → `preferences.epitaxyPrefs["dframe-group-scopes"]["<账号>/<组织>"]` |
| 会话预设 | `ccd-session-presets.json` → `byAccount["<账号>"]` |
| 当前账号 | `config.json` → `lastKnownAccountUuid`（只读这一项，不碰 token） |
| 对话记录 | `~/.claude/projects/<cwd 中非字母数字换成 ->/<cliSessionId>.jsonl` |

App 运行时会写回 `claude_desktop_config.json`，所以必须先退出 App 再改。
**兜底**：脚本失效时，退出 App，把 `snapshot/claude-code-sessions/local_*.json` 复制到新账号目录（不覆盖已有，跳过新账号里有 `deleted_<id>` 标记的，`permissionMode` 改为 `default`），重开后按 `sidebar-plan` 用侧边栏工具建分组、归组。最差情况下对话也还在：`cd <会话目录> && claude --resume <cliSessionId>`。
**回滚**：每次 apply 前的现状都备份在 `restore-backups/<时间戳>/`，退出 App 后拷回原位即可。

## 5. 与上次快照相比的变化

%(changes)s

## 6. 账号级资产与备注（NOTES.md）

%(notes)s

## 7. 本文件夹里有什么

| 文件 | 用途 |
|---|---|
| `HANDOFF.md` | 本文档（每次 snapshot 重新生成，不要手改；备注写进 `NOTES.md`） |
| `NOTES.md` | 手写备注：Artifacts 清单、连接器、要注意的事（snapshot 不会覆盖） |
| `会话清单.md` | 分组 → 会话 → fork 子会话，带会话 ID、目录、最后活动时间 |
| `manifest.json` | 机器读的清单 |
| `claude_migrate.py` / `restore.command` | 工具本体 / 双击在「终端」里恢复 |
| `snapshot/` | 原始副本：会话元数据、分组配置、预设、临时工作区、记忆副本 |
"""
    else:
        out = """# Claude account switch — handoff

> Generated by [claude-desktop-account-migration](%(repo)s) v%(ver)s at %(now)s. Old account `%(acct)s` (organization `%(org)s`).
> Goal: after signing in to a new account, bring back the Claude desktop Code tab's sessions, sidebar sections, section membership, fork / nested links, scheduled tasks and presets. Transcripts and memory stay on disk and simply reconnect.

---

## 0. Claude in the new account: read this first

When the user asks you to restore from this handoff:

1. **Read-only preview**: `python3 %(tool)s plan`, and summarize it for the user.
   - "still signed in to the old account": the user has not switched yet; stop.
   - "no Code-tab folder yet": ask the user to start any one Code session in the new account first.
   - "several organization folders": say which one was picked; override with `--new-key <account>/<org>` if wrong.
2. **After the user agrees**: `open %(rc)s`. It opens a macOS Terminal window that shows the plan again; **the user types `y` there**. The tool then quits Claude, writes, and reopens Claude. Warn the user that this conversation will be interrupted.
   - Do not run `apply` through your Bash tool or the app's built-in terminal: they die with the app (the tool refuses anyway).
   - If the window says it "cannot run inside the Claude app" or does not open, do not keep retrying: reveal it in Finder with `open -R %(rc)s` and ask the user to **double-click it themselves**, or to run `python3 %(tool)s apply` in Terminal.app.
3. **After the relaunch** (user says "verify the account migration"): `python3 %(tool)s verify`.
   - **Reconcile, do not copy back.** When the app restarts it may drop sections that were written straight into its config. The user may also have reorganized the new sidebar already: merged old sections, renamed some, moved sessions. Recreating every old section by name would then duplicate their new structure.
     - verify and `python3 %(tool)s sidebar-plan --missing` compare each old section with the sidebar **as it is now**:
       - An old section whose sessions are all filed somewhere counts as merged and is not recreated.
       - Sessions the user moved are not moved back.
       - Empty old sections are not recreated by default.
       - Only sessions filed nowhere need action. They go into the same-name section, or the section that took their old section-mates; if neither exists, the old section is recreated.
     - Present the result as a proposal: what stays, what gets created, which sessions move. Ask the user to check anything marked "⚠ went to more than one section".
     - After they agree, call create_section to get each id, then move_sessions with the listed sessions. Move parents only: fork children follow, and archived sessions cannot be moved.
   - The tools cannot file into, delete or hide a hidden section; ask the user to do that in the sidebar.
   - Sections that only the new account has were made by the user; leave them alone.
   - Open one or two sessions to confirm the old messages show.
4. Remind the user of the manual items in section 3.
5. Finally run `python3 %(tool)s pointer --restored` to update the note in CLAUDE.md.

**Safety**: permission modes are deliberately not migrated (restored sessions are `default`; session allow-rules, computer-use grants and browser skip-checks are cleared; scheduled tasks are disabled). Do not switch them back to auto / bypass for the user and do not edit default permissions in settings.json.

---

## 1. Before switching

| Item | Notes |
|---|---|
| Do not delete | `~/.claude/` (above all `projects/`: every transcript and memory), `~/Library/Application Support/Claude/` (above all `claude-code-sessions/`, `scratch-workspaces/`), and this folder. Any "clean up Claude traces" step must wait until the restore is done and must keep `~/.claude/projects/`. |
| Snapshot | Latest: %(now)s. You may re-run `python3 %(tool)s snapshot` right before switching; the restore prefers live data anyway. |
| Account-bound assets | Artifacts, claude.ai chats / projects / memory and cloud connectors stay with the old account. See section 6 and export what you need before it expires. |
| Switch | Claude desktop → avatar (bottom left) → Log out → sign in with the new account. |

## 2. After switching (three steps for the user)

1. Sign in → open the **Code** tab → start a session in any folder.
2. In that session say: **"restore from the account handoff"**.
3. Approve the plan → type `y` in the Terminal window (if none appears, double-click `restore.command` in Finder) → wait for Claude to reopen → in a new session say "**verify the account migration**". Claude compares the old sections with your sidebar as it is now and proposes how to merge them.

## 3. Scope

**Restored automatically**
- %(n)d Code sessions (%(na)d archived) with the same ids, titles, folders, models, archive state
- %(ns)d sidebar sections: %(sec_names)s (order, collapsed, hidden kept)
- %(ng)d section assignments; %(nest)d fork / nested links
- Scheduled tasks: %(task_s)s → restored disabled
- Session presets: %(presets)s

**Stay in place (nothing to migrate)**
- Transcripts `~/.claude/projects/**.jsonl` (%(tsize)s for these sessions) and %(nmem)d project memory folders `~/.claude/projects/*/memory/`
- `~/.claude/CLAUDE.md`, local skills `~/.claude/skills/`, local MCP servers in `~/.claude.json`

**Do by hand after the restore**
- Permission modes (before: %(modes)s): switch them back in the sessions you keep using.
- Scheduled tasks: review and enable.
- Account-level connectors, plugins, computer-use / browser grants: re-enable or re-approve.

## 4. How it works, fallback, rollback

The desktop app keeps the Code-tab index per `account/organization`, so a new account does not see the old index; transcripts are not per account. Restoring = copying the old index under the new account.

| What | Where |
|---|---|
| Session metadata (incl. fork parent `spawnedFrom`) | `~/Library/Application Support/Claude/claude-code-sessions/<account>/<org>/local_<id>.json` |
| Archived index / scheduled tasks | same folder: `archived-sessions.idx` / `scheduled-tasks.json` |
| Sidebar sections | `claude_desktop_config.json` → `preferences.epitaxyPrefs["dframe-code-sections"]["<account>/<org>"]` |
| Section membership | `claude_desktop_config.json` → `preferences.epitaxyPrefs["dframe-group-scopes"]["<account>/<org>"]` |
| Session presets | `ccd-session-presets.json` → `byAccount["<account>"]` |
| Current account | `config.json` → `lastKnownAccountUuid` (the only key read; no tokens) |
| Transcripts | `~/.claude/projects/<cwd with non-alphanumerics as ->/<cliSessionId>.jsonl` |

The app writes `claude_desktop_config.json` back while it runs, so it must be quit before editing.
**Fallback**: if the tool breaks, quit the app, copy `snapshot/claude-code-sessions/local_*.json` into the new account's folder (never overwrite, skip ids with a `deleted_<id>` marker there, set `permissionMode` to `default`), reopen, and rebuild sections from `sidebar-plan` with the sidebar tools. Worst case the conversations are still there: `cd <folder> && claude --resume <cliSessionId>`.
**Rollback**: each apply backs up the previous state to `restore-backups/<timestamp>/`; quit the app and copy the files back.

## 5. Changes since the previous snapshot

%(changes)s

## 6. Account-bound assets and notes (NOTES.md)

%(notes)s

## 7. What is in this folder

| File | Purpose |
|---|---|
| `HANDOFF.md` | This document (regenerated by every snapshot; put your notes in `NOTES.md`) |
| `NOTES.md` | Hand-written notes: artifacts list, connectors, caveats (never overwritten) |
| `SESSIONS.md` | Sections → sessions → fork children, with ids, folders, last activity |
| `manifest.json` | Machine-readable list |
| `claude_migrate.py` / `restore.command` | The tool / double-click to restore in Terminal |
| `snapshot/` | Raw copies: session metadata, sidebar prefs, presets, scratch folders, memory copy |
"""
    if changes:
        ch = (T("对比 %s 的快照：", "Compared with the snapshot of %s:") % prev_at) + "\n\n" + "\n".join("- " + c for c in changes)
    elif prev_at:
        ch = T("与 %s 的快照相比没有变化。", "No changes since the snapshot of %s.") % prev_at
    else:
        ch = T("这是第一次快照。", "This is the first snapshot.")
    return out % {
        "repo": REPO_URL, "ver": VERSION, "now": now_human(), "acct": m["oldAccountUuid"], "org": m["oldOrgUuid"],
        "tool": tool, "rc": rc, "n": n, "na": na, "ns": len(secs), "sec_names": sec_names,
        "ng": len(m["groupAssignments"]), "nest": nest, "task_s": task_s,
        "presets": T("、", ", ").join(presets) or T("无", "none"), "tsize": tsize,
        "nmem": m.get("stats", {}).get("memoryDirs", 0), "modes": modes_s or "-",
        "changes": ch,
        "notes": notes or T("_（还没有备注。在旧账号里让 Claude 列出 Artifacts 等账号级资产写进 `NOTES.md`，再跑一次 snapshot。）_",
                            "_(No notes yet. In the old account, have Claude list artifacts and other account-bound assets into `NOTES.md`, then run snapshot again.)_"),
    }


RESTORE_COMMAND = """#!/bin/bash
# Double-click: restore the old account's Claude desktop Code sessions into the account now signed in.
# Shows the plan, asks for y, then quits Claude -> writes -> reopens Claude.
cd "$(dirname "$0")" || exit 1
# A Terminal.app opened by Claude can inherit Claude's environment; it is not inside the app.
unset CLAUDECODE CLAUDE_CODE_ENTRYPOINT
PY=""
for c in python3 /usr/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then echo "python3 not found"; read -n 1 -s -r -p "Press any key to close"; exit 1; fi
"$PY" ./claude_migrate.py --lang %s apply "$@"
echo
read -n 1 -s -r -p "Press any key to close this window"
"""


# ---------------------------------------------------------------- commands
def cmd_accounts(args):
    cur = current_account()
    kit = pick_kit(args)
    old = (load_json(kit.manifest, {}) or {}).get("oldKey")
    prefs = epitaxy_prefs()
    print(T("本机 Claude 桌面版 Code 标签页数据：", "Claude desktop Code-tab data on this Mac:"))
    if not SESS_ROOT.is_dir():
        print(T("  （没有）", "  (none)"))
        return
    for a in sorted(SESS_ROOT.iterdir()):
        if not a.is_dir():
            continue
        for o in sorted(a.iterdir()):
            if not o.is_dir():
                continue
            files = list(o.glob("local_*.json"))
            arch = last = 0
            for f in files:
                d = load_json(f) or {}
                arch += 1 if d.get("isArchived") else 0
                last = max(last, d.get("lastActivityAt") or 0)
            key = a.name + "/" + o.name
            nsec = len([s for s in ((prefs.get(SECTIONS_KEY) or {}).get(key) or {}).get("sections", []) if s.get("kind") == "manual"])
            tags = []
            if a.name == cur:
                tags.append(T("当前登录", "signed in"))
            if key == old:
                tags.append(T("交接包里的旧账号", "old account in kit"))
            print("  %s  %s %3d (%s %d)  %s %2d  %s %s  %s" % (
                key, T("会话", "sessions"), len(files), T("归档", "archived"), arch, T("分组", "sections"), nsec,
                T("最后活动", "last"), fmt_ms(last) or "-", ("[" + ", ".join(tags) + "]") if tags else ""))


def cmd_snapshot(args):
    kit = pick_kit(args)
    acct = args.old_key.split("/")[0] if args.old_key else current_account()
    key = args.old_key or resolve_key(acct, T("当前", "current"))
    src = Source(key, kit, prefer="live")
    if src.kind != "live":
        die(T("snapshot 必须在旧账号数据还在本机时运行。", "snapshot needs the old account's data to be on this Mac."))
    prev = load_json(kit.manifest)
    if prev and prev.get("oldKey") not in (None, key):
        die(T("交接包 %s 属于另一个账号（%s）。换一个 --kit 目录。" % (kit.dir, prev.get("oldKey")),
              "The kit %s belongs to another account (%s). Use a different --kit folder." % (kit.dir, prev.get("oldKey"))))
    kit.dir.mkdir(parents=True, exist_ok=True)
    kit.snap.mkdir(parents=True, exist_ok=True)

    dst = kit.snap / "claude-code-sessions"
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for f in src.sess_dir.iterdir():
        if f.is_file() and (f.name.startswith("local_") or f.name in ("archived-sessions.idx", "scheduled-tasks.json")):
            shutil.copy2(f, dst / f.name)
    write_json(kit.snap / "sidebar-prefs.json", {"key": key, "sections": src.sections, "groups": src.groups})
    write_json(kit.snap / "session-presets.json", src.presets)
    if src.scratch_live.is_dir():
        if src.scratch_snap.exists():
            shutil.rmtree(src.scratch_snap)
        shutil.copytree(src.scratch_live, src.scratch_snap, symlinks=True, ignore=shutil.ignore_patterns("node_modules", ".venv", "__pycache__", ".git"))
    ch = kit.snap / "claude-home"
    if ch.exists():
        shutil.rmtree(ch)
    (ch / "projects").mkdir(parents=True)
    for mem in glob.glob(str(CLAUDE_HOME / "projects" / "*" / "memory")):
        shutil.copytree(mem, ch / "projects" / Path(mem).parent.name / "memory", symlinks=True)
    if (CLAUDE_HOME / "CLAUDE.md").exists():
        shutil.copy2(CLAUDE_HOME / "CLAUDE.md", ch / "CLAUDE.md")
    if (CLAUDE_HOME / "scheduled-tasks").is_dir():
        shutil.copytree(CLAUDE_HOME / "scheduled-tasks", ch / "scheduled-tasks", symlinks=True)

    m = build_manifest(src)
    changes, prev_at = [], None
    if prev and prev.get("oldKey") == key:
        prev_at = prev.get("generatedAt")
        changes = diff_manifests(prev, m)
        m["previousSnapshotAt"] = prev_at
    write_json(kit.manifest, m)
    write_text(kit.sessions_md, render_sessions_md(m))
    if not (kit.tool.exists() and kit.tool.resolve() == SCRIPT):
        shutil.copy2(SCRIPT, kit.tool)
    write_text(kit.restore_cmd, RESTORE_COMMAND % LANG)
    os.chmod(kit.restore_cmd, 0o755)
    os.chmod(kit.tool, 0o755)
    write_text(kit.handoff, render_handoff(m, kit, changes, prev_at))

    print(T("快照完成：%d 个会话、%d 个分组、%d 条归组、%d 条 fork 嵌套 → %s",
            "Snapshot done: %d sessions, %d sections, %d assignments, %d fork links → %s")
          % (len(m["sessions"]), len(manual_sections(m)), len(m["groupAssignments"]), sum(1 for r in m["sessions"] if r["nestedUnder"]), kit.dir))
    missing = [r["title"] for r in m["sessions"] if not r["transcriptExists"]]
    if missing:
        print(T("注意：%d 个会话找不到对话记录：%s", "Note: %d sessions have no transcript on disk: %s") % (len(missing), missing[:10]))
    if prev_at:
        print(T("与 %s 的快照相比：", "Since the snapshot of %s:") % prev_at)
        for c in changes or [T("没有变化", "no changes")]:
            print("  - " + c)
    print(T("交接文档：", "Handoff: ") + str(kit.handoff))


def pointer_block(m, kit, restored=None):
    tool = q(kit.tool)
    if restored:
        if LANG == "zh":
            return "%s\n## Claude 换账号交接（已于 %s 恢复到账号 %s）\n\n交接包仍在 `%s`，确认一切正常后可以删除该文件夹和本段。\n%s" % (MARK_BEGIN, restored[0], restored[1], kit.dir, MARK_END)
        return "%s\n## Claude account switch (restored on %s into account %s)\n\nThe kit is still at `%s`; once everything looks right you can delete it and this block.\n%s" % (MARK_BEGIN, restored[0], restored[1], kit.dir, MARK_END)
    n = len(m.get("sessions", []))
    ns = len(manual_sections(m))
    if LANG == "zh":
        body = """## Claude 换账号交接（%(date)s 准备，状态：待恢复）

旧账号 `%(acct)s` 到期后，用户会在本机登录新账号，并要求把 Code 标签页的会话、侧边栏分组、fork 关系、定时任务、预设原样恢复（快照：%(n)d 个会话、%(ns)d 个分组）。

- **交接文档**：`%(handoff)s`。用户说「按交接文档恢复」「恢复会话/分组」「核对账号迁移」，或提到换号后会话/分组不见了，先完整读该文档第 0 节并照做。
- 工具：`python3 %(tool)s plan|verify|sidebar-plan --missing|snapshot`；`apply` 只能通过 `open %(rc)s`（或用户在访达里双击它）在「终端」App 里运行，不能用 Bash 工具跑。
- 权限模式故意不迁移，不要替用户改回 auto/bypass。
- 恢复完成前，不要删除 `~/.claude/projects/`、`~/Library/Application Support/Claude/claude-code-sessions/`、`scratch-workspaces/` 和交接包文件夹。
- 旧账号还没到期时，用户说「更新迁移快照」就运行 `snapshot`；恢复并核对后运行 `pointer --restored`。"""
    else:
        body = """## Claude account switch handoff (prepared %(date)s, status: pending)

After the old account `%(acct)s` expires the user will sign in to a new account on this Mac and want the Code tab's sessions, sidebar sections, fork links, scheduled tasks and presets restored (snapshot: %(n)d sessions, %(ns)d sections).

- **Handoff document**: `%(handoff)s`. When the user says "restore from the account handoff", "restore my sessions / sections", "verify the account migration", or mentions sessions or sections missing after switching accounts, read section 0 of that document first and follow it.
- Tool: `python3 %(tool)s plan|verify|sidebar-plan --missing|snapshot`; `apply` only through `open %(rc)s` (or the user double-clicking it in Finder) in Terminal.app, never through the Bash tool.
- Permission modes are deliberately not migrated; do not switch them back to auto / bypass for the user.
- Until the restore is done, do not delete `~/.claude/projects/`, `~/Library/Application Support/Claude/claude-code-sessions/`, `scratch-workspaces/` or the kit folder.
- While the old account is still active, "refresh the migration snapshot" means run `snapshot`; after restoring and verifying, run `pointer --restored`."""
    body = body % {"date": now_human()[:10], "acct": m.get("oldAccountUuid"), "n": n, "ns": ns, "handoff": kit.handoff, "tool": tool, "rc": q(kit.restore_cmd)}
    return MARK_BEGIN + "\n" + body + "\n" + MARK_END


def cmd_pointer(args):
    kit = pick_kit(args)
    path = CLAUDE_HOME / "CLAUDE.md"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    pat = re.compile(re.escape(MARK_BEGIN) + r".*?" + re.escape(MARK_END), re.S)
    if args.remove:
        new = pat.sub("", text).rstrip() + "\n"
        action = T("已删除", "removed")
    else:
        m = load_json(kit.manifest)
        if not m:
            die(T("交接包里还没有 manifest.json，先运行 snapshot。", "The kit has no manifest.json yet; run snapshot first."))
        restored = None
        if args.restored:
            r = load_json(kit.restored, {}) or {}
            restored = ((r.get("appliedAt") or now_human())[:10], (r.get("newKey") or current_account() or "?").split("/")[0])
        block = pointer_block(m, kit, restored)
        if pat.search(text):
            new = pat.sub(lambda _: block, text)
            action = T("已更新", "updated")
        else:
            new = (text.rstrip() + "\n\n" if text.strip() else "") + block + "\n"
            action = T("已添加", "added")
    if text and not (path.with_name("CLAUDE.md.before-migration-pointer")).exists():
        shutil.copy2(path, path.with_name("CLAUDE.md.before-migration-pointer"))
    write_text(path, new)
    print(T("%s CLAUDE.md 里的交接指引：%s", "%s the handoff note in CLAUDE.md: %s") % (action, path))


def resolve_pair(args, kit):
    old_key = args.old_key or (load_json(kit.manifest, {}) or {}).get("oldKey")
    if not old_key:
        die(T("不知道旧账号是哪个：%s 里没有 manifest.json（用 --kit 指定交接包，或 --old-key）。" % kit.dir,
              "No old account known: %s has no manifest.json (point --kit at the kit, or pass --old-key)." % kit.dir))
    if args.new_key:
        new_key = args.new_key
    else:
        acct = current_account()
        if acct == old_key.split("/")[0]:
            die(T("当前登录的仍是旧账号（%s）。请先在 Claude 桌面版里退出并登录新账号。" % acct,
                  "Still signed in to the old account (%s). Log out in the Claude desktop app and sign in to the new one first." % acct))
        new_key = resolve_key(acct, T("新", "new"))
    if new_key == old_key:
        die(T("新旧账号相同，无需恢复。", "Old and new account are the same; nothing to do."))
    return old_key, new_key


def deleted_in(d):
    """Session ids the user deleted in this account folder (the app leaves deleted_<uuid> markers)."""
    return {"local_" + f.name[len("deleted_"):] for f in Path(d).glob("deleted_*")} if Path(d).is_dir() else set()


def compute_plan(kit, old_key, new_key, prefer):
    src = Source(old_key, kit, prefer=prefer)
    na, _, no = new_key.partition("/")
    tdir = SESS_ROOT / na / no
    src_sess = src.sessions()
    exist = {p.name for p in tdir.glob("local_*.json")} if tdir.is_dir() else set()
    gone = deleted_in(tdir)
    to_copy = [d for sid, d in src_sess.items() if (sid + ".json") not in exist and sid not in gone]
    skipped = [d for sid, d in src_sess.items() if (sid + ".json") in exist or sid in gone]
    prefs = epitaxy_prefs()
    dsec = (prefs.get(SECTIONS_KEY) or {}).get(new_key)
    msec, added_secs = merge_sections(src.sections, dsec)
    mgrp, added_asg = merge_groups(src.groups, (prefs.get(GROUPS_KEY) or {}).get(new_key), section_id_map(src.sections, dsec))
    tsched = load_json(tdir / "scheduled-tasks.json", {}) or {}
    have_t = {t.get("id") for t in tsched.get("scheduledTasks", [])}
    add_tasks = [t for t in src.scheduled().get("scheduledTasks", []) if t.get("id") not in have_t]
    pres = load_json(PRESETS, {}) or {}
    tp_names = {p.get("name") for p in (((pres.get("byAccount") or {}).get(na) or {}).get("presets") or [])}
    add_presets = [p for p in ((src.presets or {}).get("presets") or []) if p.get("name") not in tp_names]
    scratch_missing = []
    for d in src_sess.values():
        cwd = d.get("cwd") or ""
        if cwd.startswith(str(SCRATCH_ROOT)) and not os.path.isdir(cwd):
            snap = src.scratch_snap / os.path.relpath(cwd, str(src.scratch_live))
            scratch_missing.append((cwd, str(snap), snap.is_dir()))
    return {"src": src, "tdir": tdir, "to_copy": to_copy, "skipped": skipped, "sections": msec, "added_secs": added_secs,
            "groups": mgrp, "added_asg": added_asg, "tsched": tsched, "add_tasks": add_tasks, "add_presets": add_presets,
            "scratch_missing": scratch_missing}


def print_plan(p, old_key, new_key):
    src = p["src"]
    print("=" * 64)
    print(T("旧账号：%s （数据来源：%s）", "Old account: %s (source: %s)") % (old_key, T("本机实时数据", "live data on this Mac") if src.kind == "live" else T("快照", "snapshot")))
    print(T("新账号：%s", "New account: %s") % new_key)
    print("-" * 64)
    arch = sum(1 for d in p["to_copy"] if d.get("isArchived"))
    print(T("会话：将新增 %d 个（其中已归档 %d），已存在跳过 %d", "Sessions: add %d (%d archived), skip %d already present") % (len(p["to_copy"]), arch, len(p["skipped"])))
    for d in sorted(p["to_copy"], key=lambda d: d.get("lastActivityAt") or 0, reverse=True)[:12]:
        print("   + %s%s" % (d.get("title"), T("（已归档）", " (archived)") if d.get("isArchived") else ""))
    if len(p["to_copy"]) > 12:
        print(T("   … 其余 %d 个见会话清单", "   … %d more, see the session list") % (len(p["to_copy"]) - 12))
    print(T("侧边栏分组：新增 %d 个 → %s", "Sidebar sections: add %d → %s") % (len(p["added_secs"]), T("、", ", ").join(str(x) for x in p["added_secs"]) or "-"))
    print(T("会话归组：新增 %d 条", "Section assignments: add %d") % p["added_asg"])
    print(T("定时任务：新增 %d 个（恢复为停用）", "Scheduled tasks: add %d (restored disabled)") % len(p["add_tasks"]))
    print(T("会话预设：新增 %d 个", "Session presets: add %d") % len(p["add_presets"]))
    if p["scratch_missing"]:
        print(T("临时工作区：缺 %d 个，可从快照补回 %d 个", "Scratch folders: %d missing, %d recoverable from the snapshot") % (len(p["scratch_missing"]), sum(1 for x in p["scratch_missing"] if x[2])))
    print(T("权限：恢复的会话一律为 default 模式（auto/bypass 不迁移）", "Permissions: restored sessions are all in default mode (auto / bypass are not carried over)"))
    print("=" * 64)


def cmd_plan(args):
    kit = pick_kit(args)
    old_key, new_key = resolve_pair(args, kit)
    print_plan(compute_plan(kit, old_key, new_key, args.source), old_key, new_key)
    print(T("（plan 只读，没有改任何文件。恢复请 open %s）", "(plan is read-only; nothing changed. To restore: open %s)") % q(kit.restore_cmd))


def quit_app():
    if not app_running():
        return True
    print(T("正在退出 Claude 桌面版 …", "Quitting the Claude desktop app …"))
    subprocess.run(["osascript", "-e", 'tell application id "%s" to quit' % BUNDLE_ID], capture_output=True)
    for i in range(300):
        if not app_running():
            time.sleep(2)
            return True
        if i == 20:
            print(T("Claude 还没退出：如有确认框请点确认，或手动按 ⌘Q。继续等待（最多 5 分钟）…",
                    "Claude has not quit yet: confirm any dialog or press ⌘Q yourself. Waiting (up to 5 minutes) …"))
        time.sleep(1)
    return not app_running()


def nothing_to_do(p):
    return not (p["to_copy"] or p["added_secs"] or p["added_asg"] or p["add_tasks"] or p["add_presets"] or any(x[2] for x in p["scratch_missing"]))


def cmd_apply(args):
    kit = pick_kit(args)
    if inside_claude_app() and not args.force_inside:
        die(T("apply 不能在 Claude App 内部运行（App 退出时会把它一起杀掉）。\n请双击 %s，或在 macOS「终端」App 里运行：python3 %s apply" % (kit.restore_cmd, q(kit.tool)),
              "apply cannot run inside the Claude app (it would be killed when the app quits).\nDouble-click %s, or run in Terminal.app: python3 %s apply" % (kit.restore_cmd, q(kit.tool))))
    old_key, new_key = resolve_pair(args, kit)
    p = compute_plan(kit, old_key, new_key, args.source)
    print_plan(p, old_key, new_key)
    if nothing_to_do(p):
        print(T("新账号里已经全部到位，无需恢复。Claude 不会被退出。", "Everything is already in the new account. Claude will not be quit."))
        return
    if not args.yes:
        if input(T("确认恢复？Claude 会被自动退出再重新打开。输入 y 继续：", "Restore now? Claude will be quit and reopened. Type y to continue: ")).strip().lower() not in ("y", "yes"):
            die(T("已取消，什么都没改。", "Cancelled; nothing changed."), 0)
    if not args.no_quit and not quit_app():
        die(T("Claude 仍在运行，已中止，什么都没改。", "Claude is still running; aborted, nothing changed."))

    # the app writes its config on quit, so read and plan again now
    old_key, new_key = resolve_pair(args, kit)
    p = compute_plan(kit, old_key, new_key, args.source)
    na = new_key.partition("/")[0]
    tdir, src = p["tdir"], p["src"]

    bdir = kit.backups / now_stamp()
    i = 1
    while bdir.exists():
        i += 1
        bdir = kit.backups / ("%s-%d" % (now_stamp(), i))
    bdir.mkdir(parents=True)
    for f in (DESKTOP_CFG, PRESETS):
        if f.exists():
            shutil.copy2(f, bdir / f.name)
    if tdir.is_dir():
        shutil.copytree(tdir, bdir / "target-sessions", symlinks=True)
    print(T("已备份新账号现状 → %s", "Backed up the new account's current state → %s") % bdir)

    tdir.mkdir(parents=True, exist_ok=True)
    for d in p["to_copy"]:
        write_json(tdir / (d["sessionId"] + ".json"), sanitize_session(d), style="compact")
    tidx = load_json(tdir / "archived-sessions.idx", {"v": 1, "archived": []}) or {"v": 1, "archived": []}
    merged = list(tidx.get("archived") or [])
    for x in src.archived_idx().get("archived") or []:
        if x not in merged:
            merged.append(x)
    tidx["archived"] = sorted(merged)
    tidx.setdefault("v", 1)
    write_json(tdir / "archived-sessions.idx", tidx, style="compact")

    if p["add_tasks"]:
        ts = p["tsched"] or {k: v for k, v in src.scheduled().items() if k != "scheduledTasks"}
        ts.setdefault("recordedSkips", {})
        ts.setdefault("scheduledTasks", [])
        ts["scheduledTasks"] += [sanitize_task(t) for t in p["add_tasks"]]
        write_json(tdir / "scheduled-tasks.json", ts)

    cfg = load_json(DESKTOP_CFG, {}) or {}
    ep = cfg.setdefault("preferences", {}).setdefault("epitaxyPrefs", {})
    if p["sections"] is not None:
        ep.setdefault(SECTIONS_KEY, {})[new_key] = p["sections"]
    if p["groups"] is not None:
        ep.setdefault(GROUPS_KEY, {})[new_key] = p["groups"]
    write_json(DESKTOP_CFG, cfg)

    if p["add_presets"]:
        pres = load_json(PRESETS, {}) or {}
        ba = pres.setdefault("byAccount", {})
        if na not in ba:
            ba[na] = copy.deepcopy(src.presets) or {}
            ba[na]["presets"] = []
        ba[na].setdefault("presets", []).extend(copy.deepcopy(p["add_presets"]))
        write_json(PRESETS, pres, style="tab")

    restored_scratch = 0
    for cwd, snap, ok in p["scratch_missing"]:
        if ok and not os.path.exists(cwd):
            shutil.copytree(snap, cwd, symlinks=True)
            restored_scratch += 1

    result = {
        "appliedAt": _dt.datetime.now().isoformat(timespec="seconds"), "oldKey": old_key, "newKey": new_key, "source": src.kind,
        "sessionsAdded": len(p["to_copy"]), "sessionsSkipped": len(p["skipped"]), "sectionsAdded": p["added_secs"],
        "assignmentsAdded": p["added_asg"], "tasksAdded": [t.get("id") for t in p["add_tasks"]],
        "presetsAdded": [x.get("name") for x in p["add_presets"]], "scratchRestored": restored_scratch, "backup": str(bdir),
    }
    write_json(kit.restored, result)
    print("\n" + T("恢复完成：", "Restore done:"))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not args.no_relaunch:
        print("\n" + T("正在重新打开 Claude …", "Reopening Claude …"))
        subprocess.run(["open", "-b", BUNDLE_ID])
    print("\n" + T("下一步：回到 Claude，开一个新会话说「核对账号迁移」。", "Next: back in Claude, start a session and say \"verify the account migration\"."))


def effective_groups(sess, sections, groups):
    """sessionId -> id of the manual section the session shows under (its own assignment, else its
    fork parent's), or None when it shows under no section."""
    asg = (groups or {}).get("assignments") or {}
    live = {x.get("id") for x in (sections or {}).get("sections", []) if x.get("kind") == "manual"}
    ids = set(sess)
    out = {}
    for sid in sess:
        cur, seen, g = sid, set(), None
        while cur and cur not in seen:
            seen.add(cur)
            a = asg.get("code:" + cur)
            if a:
                g = a if a in live else None
                break
            cur = parent_of(sess[cur], ids)
        out[sid] = g
    return out


def new_account_state(new_key):
    na, _, no = new_key.partition("/")
    tdir = SESS_ROOT / na / no
    prefs = epitaxy_prefs()
    sections = (prefs.get(SECTIONS_KEY) or {}).get(new_key) or {}
    groups = (prefs.get(GROUPS_KEY) or {}).get(new_key) or {}
    sess = {}
    for f in tdir.glob("local_*.json"):
        d = load_json(f)
        if d and d.get("sessionId"):
            sess[d["sessionId"]] = d
    return tdir, sections, groups, sess


def reconcile(src, new_key):
    """Compare each old section with the new account's sidebar as it is NOW, without recreating blindly.

    The user may have reorganized the sidebar in the new account (merged sections, renamed, moved
    sessions). So an old section is looked at through its sessions:
      ok      the same section exists (same id, or same name); nothing is loose
      merged  it is gone, but every one of its sessions is already filed somewhere: not recreated
      file    some of its sessions are filed nowhere: file them into the same-name section, else into
              the section that took most of their old section-mates
      create  it is gone and none of its sessions is filed anywhere: recreate it
      empty   it has nothing to show any more (no sessions, or only archived / deleted ones)
    Sessions the user filed into another section are never moved back. Archived sessions and fork
    children (they follow their parent) are skipped: the sidebar tools cannot move them.
    """
    want = src.sessions()
    _, nsec, ngrp, nsess = new_account_state(new_key)
    ids = set(want)
    old_eff = effective_groups(want, src.sections, src.groups)
    new_eff = effective_groups(nsess, nsec, ngrp)
    new_manual = [x for x in nsec.get("sections", []) if x.get("kind") == "manual"]
    new_names = {x.get("id"): x.get("name") for x in new_manual}
    new_shown = {x.get("id"): x.get("shown", True) for x in new_manual}
    same = section_id_map(src.sections, nsec)
    out = []
    for s in sorted([x for x in (src.sections or {}).get("sections", []) if x.get("kind") == "manual"], key=lambda x: x.get("order", 0)):
        oid = s.get("id")
        members, archived = [], 0
        for k, g in old_eff.items():
            if g != oid:
                continue
            p = parent_of(want[k], ids)
            if p and old_eff.get(p) == oid:
                continue  # a fork child follows its parent
            cur = nsess.get(k)
            if cur is None:
                continue  # deleted in the new account, or not restored (verify reports that separately)
            if cur.get("isArchived"):
                archived += 1
                continue
            members.append({"sessionId": k, "title": cur.get("title"), "now": new_eff.get(k)})
        loose = [m for m in members if not m["now"]]
        filed = [m for m in members if m["now"]]
        e = {
            "name": s.get("name"), "oldId": oid, "shown": s.get("shown", True), "collapsed": s.get("collapsed", False),
            "archivedMembers": archived, "target": None, "targetId": None, "targetShown": True,
            "into": dict(Counter(new_names.get(m["now"]) for m in filed)),
            "members": [{"sessionId": m["sessionId"], "title": m["title"], "now": new_names.get(m["now"])} for m in filed],
            "move": [{"sessionId": m["sessionId"], "title": m["title"]} for m in loose],
            "elsewhere": [],
        }
        if oid in same:
            tid = same[oid]
            e["target"], e["targetId"], e["targetShown"] = new_names.get(tid), tid, new_shown.get(tid, True)
            e["elsewhere"] = [{"title": m["title"], "now": new_names.get(m["now"])} for m in filed if m["now"] != tid]
            e["status"] = "file" if loose else "ok"
        elif not members:
            e["status"] = "empty"
        elif not loose:
            e["status"] = "merged"
        elif filed:
            tid = Counter(m["now"] for m in filed).most_common(1)[0][0]
            e["target"], e["targetId"], e["targetShown"] = new_names.get(tid), tid, new_shown.get(tid, True)
            e["status"] = "file"
        else:
            e["status"] = "create"
        out.append(e)
    return out


def print_reconcile(rec, steps=False):
    names = lambda xs: T("、", ", ").join("「%s」" % e["name"] if LANG == "zh" else "'%s'" % e["name"] for e in xs)
    ok = [e for e in rec if e["status"] == "ok"]
    merged = [e for e in rec if e["status"] == "merged"]
    empty = [e for e in rec if e["status"] == "empty"]
    todo = [e for e in rec if e["status"] in ("file", "create")]
    print(T("侧边栏（旧账号的分组逐个和现在的侧边栏对照）：", "Sidebar (each old section compared with the sidebar as it is now):"))
    if ok:
        print("  ✓ " + T("已在：", "in place: ") + names(ok))
    for e in merged:
        dest = T("、", ", ").join("%s(%d)" % (k, v) for k, v in e["into"].items())
        print("  ↪ " + T("%s 的会话都已归到 %s，不用重建", "%s: its sessions are all filed under %s already; not recreated")
              % (names([e]), dest))
        if len(e["into"]) > 1:
            print("      " + T("⚠ 分到了不止一个分组，确认一下每个是否放对：", "⚠ they went to more than one section; check each:"))
            for m in e["members"]:
                print("        - %s → %s" % (m["title"], m["now"]))
    for e in rec:
        if e["elsewhere"]:
            print("  · " + T("%s 原来的 %d 个会话现在在别的分组（保持现状，不移回）：", "%s: %d of its sessions are now in other sections (left as they are): ")
                  % (names([e]), len(e["elsewhere"])) + T("、", ", ").join("%s → %s" % (m["title"], m["now"]) for m in e["elsewhere"]))
    if empty:
        print("  ○ " + T("没有可显示会话的旧分组，默认不重建（用户想要再建）：", "old sections with nothing to show; not recreated unless the user wants them: ") + names(empty))
    for e in todo:
        if e["status"] == "create":
            print("  ＋ " + T("重建 %s，放入 %d 个会话%s", "recreate %s with %d sessions%s")
                  % (names([e]), len(e["move"]), "" if e["shown"] else T("（原为隐藏：建好后请用户自己隐藏）", " (was hidden: ask the user to hide it afterwards)")))
        else:
            hidden = "" if e["targetShown"] else T("（该分组是隐藏的，工具放不进去：请用户先把它显示出来）", " (that section is hidden, the tools cannot file into it: ask the user to show it first)")
            print("  → " + T("%s 有 %d 个会话没归组，放进「%s」%s", "%s: %d sessions are filed nowhere; file them under '%s'%s")
                  % (names([e]), len(e["move"]), e["target"], hidden))
        if steps:
            for r in e["move"]:
                print("      - %s  %s" % (r["sessionId"], r["title"]))
    return todo


def cmd_verify(args):
    kit = pick_kit(args)
    old_key, new_key = resolve_pair(args, kit)
    src = Source(old_key, kit, prefer=args.source)
    want = src.sessions()
    tdir, _, _, have = new_account_state(new_key)
    gone = deleted_in(tdir)
    missing = [d.get("title") for sid, d in want.items() if sid not in have and sid not in gone]
    deleted = [d.get("title") for sid, d in want.items() if sid not in have and sid in gone]
    no_tr = [d.get("title") for d in want.values() if not transcript_path(d).exists()]
    print(T("新账号：%s", "New account: %s") % new_key)
    print(T("会话文件：应有 %d，缺 %d %s", "Session files: expected %d, missing %d %s") % (len(want), len(missing), missing[:10] if missing else ""))
    if deleted:
        print(T("   （另有 %d 个恢复后被你在新账号里删除，不算缺：%s）", "   (%d more were deleted in the new account after the restore; not counted: %s)") % (len(deleted), deleted[:10]))
    todo = print_reconcile(reconcile(src, new_key))
    print(T("对话记录(.jsonl)：缺 %d %s", "Transcripts (.jsonl): missing %d %s") % (len(no_tr), no_tr[:10] if no_tr else ""))
    ok = not missing and not todo
    print(T("结论：%s", "Result: %s") % (T("✅ 全部到位", "✅ all in place") if ok else T("⚠ 有待处理项，见上", "⚠ something to fix, see above")))
    if todo:
        print(T("运行 `sidebar-plan --missing` 看具体步骤，和用户确认后用侧边栏工具 create_section + move_sessions 处理。",
                "Run `sidebar-plan --missing` for the exact steps; after the user agrees, use the sidebar tools create_section + move_sessions."))
    sys.exit(0 if ok else 2)


def sidebar_plan(m):
    """All old sections with their sessions, from the manifest alone (for rebuilding from scratch).

    Only top-level members are listed: nested (fork) children follow their parent when it is moved,
    and archived sessions cannot be moved by the sidebar tools.
    """
    rows = m["sessions"]
    by_id = {r["sessionId"]: r for r in rows}
    out = []
    for s in sorted(manual_sections(m), key=lambda s: s["order"]):
        top = [r for r in rows if r["groupId"] == s["id"] and not (r["nestedUnder"] and by_id[r["nestedUnder"]]["groupId"] == s["id"])]
        out.append({
            "name": s["name"], "status": "create", "oldId": s["id"], "order": s["order"],
            "shown": s.get("shown", True), "collapsed": s.get("collapsed", False),
            "move": [{"sessionId": r["sessionId"], "title": r["title"]} for r in top if not r["isArchived"]],
            "archivedMembers": sum(1 for r in top if r["isArchived"]),
        })
    return out


def cmd_sidebar_plan(args):
    kit = pick_kit(args)
    m = load_json(kit.manifest)
    if not m:
        die(T("交接包里没有 manifest.json。", "The kit has no manifest.json."))
    if args.missing:
        old_key, new_key = resolve_pair(args, kit)
        rec = reconcile(Source(old_key, kit, prefer=args.source), new_key)
        if args.json:
            print(json.dumps(rec, ensure_ascii=False, indent=2))
            return
        todo = print_reconcile(rec, steps=True)
        print()
        if not todo:
            print(T("没有要处理的：侧边栏不用改。", "Nothing to do: the sidebar needs no change."))
        else:
            print(T("步骤：先把上面的方案给用户看，同意后：「重建」的用 create_section 拿到 id；再对每一项用 move_sessions 一次移入列出的会话（fork 子会话会跟着父会话走）。",
                    "Steps: show the above to the user first; once they agree, create_section for each 'recreate' to get its id, then move_sessions with the listed sessions for each item (fork children follow their parent)."))
        return
    plan = sidebar_plan(m)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return
    print(T("旧账号的全部分组和会话（从零重建时用；新账号里已经整理过的话，请改用 --missing）：",
            "All old sections and their sessions (for rebuilding from scratch; if the new sidebar has been reorganized, use --missing):"))
    for x in plan:
        flags = []
        if not x["shown"]:
            flags.append(T("原为隐藏", "was hidden"))
        if x["collapsed"]:
            flags.append(T("原为折叠", "was collapsed"))
        print("\n## %s%s" % (x["name"], (" (" + ", ".join(flags) + ")") if flags else ""))
        for r in x["move"]:
            print("  - %s  %s" % (r["sessionId"], r["title"]))
        if x["archivedMembers"]:
            print(T("  （另有 %d 个已归档会话，工具无法移动）", "  (%d archived members cannot be moved by the tools)") % x["archivedMembers"])


def main():
    global LANG
    def make_common(sub):
        # On subcommands the defaults are SUPPRESSed so that an option given before the
        # subcommand (e.g. `--lang zh apply`) is not overwritten by the subparser's default.
        c = argparse.ArgumentParser(add_help=False)
        dflt = (lambda v: argparse.SUPPRESS) if sub else (lambda v: v)
        c.add_argument("--kit", default=dflt(None), help="handoff kit folder (default: the folder this script is in if it holds a manifest, else %s)" % DEFAULT_KIT)
        c.add_argument("--lang", choices=["zh", "en"], default=dflt(None), help="output language (default: from the system)")
        c.add_argument("--old-key", default=dflt(None), help="old account as <account-uuid>/<org-uuid> (default: from the kit manifest / signed-in account)")
        c.add_argument("--new-key", default=dflt(None), help="new account as <account-uuid>/<org-uuid> (default: the signed-in account)")
        c.add_argument("--source", choices=["auto", "live", "snapshot"], default=dflt("auto"), help="where to read the old account from (default: live data first)")
        return c

    common = make_common(True)
    ap = argparse.ArgumentParser(prog="claude_migrate.py", description="Move Claude desktop Code-tab sessions between accounts on one Mac.", parents=[make_common(False)])
    ap.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("accounts", parents=[common], help="list accounts with Code-tab data on this Mac")
    sub.add_parser("snapshot", parents=[common], help="(old account) build / refresh the handoff kit")
    s = sub.add_parser("pointer", parents=[common], help="add / update / remove the handoff note in ~/.claude/CLAUDE.md")
    s.add_argument("--restored", action="store_true", help="mark the handoff as restored")
    s.add_argument("--remove", action="store_true", help="remove the note")
    sub.add_parser("plan", parents=[common], help="(new account) read-only preview")
    s = sub.add_parser("apply", parents=[common], help="(new account, Terminal.app only) restore")
    s.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    s.add_argument("--no-relaunch", action="store_true", help="do not reopen Claude afterwards")
    s.add_argument("--force-inside", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--no-quit", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("verify", parents=[common], help="(new account) check the result")
    s = sub.add_parser("sidebar-plan", parents=[common], help="sections + sessions to rebuild with the app's sidebar tools")
    s.add_argument("--missing", action="store_true", help="compare with the signed-in (new) account's sidebar as it is now; only what is left to do")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()
    LANG = args.lang or detect_lang()
    if sys.platform != "darwin" and not os.environ.get("CLAUDE_MIGRATE_APP_DIR"):
        die(T("目前只支持 macOS。", "macOS only for now."))
    cmds = {"accounts": cmd_accounts, "snapshot": cmd_snapshot, "pointer": cmd_pointer, "plan": cmd_plan, "apply": cmd_apply,
            "verify": cmd_verify, "sidebar-plan": cmd_sidebar_plan}
    if args.cmd not in cmds:
        ap.print_help()
        return
    cmds[args.cmd](args)


if __name__ == "__main__":
    main()
