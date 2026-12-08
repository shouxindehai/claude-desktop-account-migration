# Where the Claude desktop app keeps Code-tab data (macOS)

Observed on Claude desktop for macOS 18.35363.2 (December 2026). These files are undocumented and may change. Before writing anything by hand, check that they still look like this.

`APP` below is `~/Library/Application Support/Claude`.

## Per account / organization

| Data | Location | Format |
|---|---|---|
| One file per Code session | `APP/claude-code-sessions/<account>/<org>/local_<uuid>.json` | compact JSON |
| Deleted-session marker | same folder, `deleted_<uuid>` (no `local_` prefix) | empty file |
| Archived index | same folder, `archived-sessions.idx` | `{"v":1,"archived":[...]}` |
| Desktop scheduled tasks | same folder, `scheduled-tasks.json` | `{"scheduledTasks":[...],"recordedSkips":{}}` |
| Sidebar sections | `APP/claude_desktop_config.json` → `preferences.epitaxyPrefs["dframe-code-sections"]["<account>/<org>"]` | `{"sections":[...], "prefsSeeded":..., "migratedFrom":...}` |
| Section membership | same file → `preferences.epitaxyPrefs["dframe-group-scopes"]["<account>/<org>"]` | `{"groups":[...], "assignments":{"code:<sessionId>":"<sectionId>"}, "order":{...}}` |
| Session presets | `APP/ccd-session-presets.json` → `byAccount["<account>"]` | tab-indented JSON |
| Scratch folders ("No folder" sessions) | `APP/scratch-workspaces/<account>/<org>/scratch-YYYY-MM-DD-xxxxxx/` | folders |
| Signed-in account | `APP/config.json` → `lastKnownAccountUuid` | **also holds tokens: read that one key, never copy the file** |

### Session file fields that matter

- `sessionId` (`local_<uuid>`), `title`, `cwd`, `cliSessionId` (the transcript's file name), `createdAt` / `lastActivityAt` (ms), `isArchived`, `model`, `effort`.
- Fork / nesting: `spawnedFrom.sessionId` is the parent shown in the sidebar. `lineageDetached: true` means the user un-nested it. `forkedFromSessionId` is kept as history.
- Permission state, which the tool resets on restore:
  - `permissionMode` is set to `default`.
  - `sessionPermissionUpdates` and `alwaysAllowedReasons` are emptied.
  - `cuAllowedApps`, `cuGrantFlags`, `cuFlagsGrantedAt` and `chromePermissionMode` are removed.
  - `bypassChosenInApp` is set to `null` and `autoChosenInApp` to `false`.
- `scheduledTaskId` links a session to a scheduled task.

### Scheduled task fields reset on restore

`enabled` is set to `false`, `permissionMode` and `permissionModeCarried` are removed, and `approvedPermissions` is emptied.

### Sidebar sections

`sections[]` holds the built-ins `pinned`, `routines` and `sessions` (kind = id) and the user's sections (`kind: "manual"`, `id: "cg-<uuid>"`, `name`, `order`, `collapsed`, `shown`). Two sections can share a name, because ids are what count. `groups[]` in `dframe-group-scopes` repeats `{id, name, mode:"code"}` for the manual sections. A session nested under a parent usually has no assignment of its own and shows up wherever its parent is filed.

## Not per account (nothing to migrate)

- Transcripts: `~/.claude/projects/<cwd with every non-alphanumeric character replaced by ->/<cliSessionId>.jsonl`.
- Memory: `~/.claude/projects/<encoded cwd>/memory/`.
- `~/.claude/CLAUDE.md`, `~/.claude/skills/`, `~/.claude/settings.json`, local MCP servers in `~/.claude.json`.

## Behaviour that shapes the tool

1. **The app rewrites `claude_desktop_config.json` while running and on quit.** Edits made while it runs are lost, so `apply` quits it first, using `osascript` with the bundle id `com.anthropic.claudefordesktop`. It waits until the process `/Applications/Claude.app/Contents/MacOS/Claude` is gone, then writes, then runs `open -b com.anthropic.claudefordesktop`.
2. **A process started by the app dies when the app quits.** That includes Claude's Bash tool and the in-app terminal. `apply` walks its parent processes and refuses to run if one of them is inside `Claude.app/Contents`.
   - A Terminal.app window opened with `open` is a child of launchd, so it is safe.
   - Such a window inherits `CLAUDECODE=1` from Claude, though. Do not use environment variables to decide whether the process is inside the app.
3. **The app can drop sidebar sections written behind its back.** In one real restore, all sessions arrived. But after relaunch, the new account's sidebar kept only the sections that already existed there before `apply`; the 7 written by `apply` were gone, along with their membership. Sections created through the app's own sidebar tools persist. This is why `verify` and `sidebar-plan --missing` work from where each old section's sessions are filed **now**. A section rebuilt through the app gets a new id, and the user may have merged or reorganized sections in the meantime. An old section whose sessions are all filed somewhere counts as merged; only sessions filed nowhere lead to `create_section` / `move_sessions` steps.
4. **Deleted sessions leave `deleted_<uuid>` markers.** A restore must not bring back a session the user deleted in the new account. Snapshot-only sessions also count as deleted when the old account's live folder has a marker for them.
5. **More than one org folder can exist for an account.** Some are empty folders created when the app touched another org. The tool picks, in order: a folder with sessions, then one registered in sidebar prefs, then the newest.
