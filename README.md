# claude-desktop-account-migration

[中文说明](#中文说明)

Switching to a new Claude account on the same Mac? The Claude desktop app's **Code tab** forgets your sessions, because it keeps its index per account. This tool and Claude Code skill carry that index over to the new account:

- every Code session (archived ones too), with the same ids, titles, folders and models
- sidebar sections and which session sits in which section
- fork / nested-session links
- desktop scheduled tasks (restored **disabled**) and session presets
- "No folder" scratch workspaces, if they were cleaned up in between

Your conversations (`~/.claude/projects/**.jsonl`) and file-based memory are not tied to an account, so they stay where they are. Once the index is restored, they show up again in the new account.

> **Unofficial.** Not affiliated with or endorsed by Anthropic. It edits undocumented files of the Claude desktop app, which may change in any release. Tested on macOS with Claude desktop 18.35363.2. Everything it changes is backed up first.

## What it does not move

These belong to the account itself, so export or note them before the old account goes away:

- Artifacts
- claude.ai chats, projects and memory
- cloud connectors
- cloud scheduled tasks
- Code sessions that ran in the cloud

The skill helps you list them in the handoff kit.

## Install

Requirements: macOS, the Claude desktop app, and `python3`. Only the Python standard library is used.

**As a Claude Code plugin**, in a Code session:

```
/plugin marketplace add shouxindehai/claude-desktop-account-migration
/plugin install account-migration@desktop-account-migration
```

**As a personal skill**, copy the skill folder:

```bash
git clone https://github.com/shouxindehai/claude-desktop-account-migration.git
```

```bash
cp -R claude-desktop-account-migration/plugins/account-migration/skills/account-migration ~/.claude/skills/
```

**Script only**: `plugins/account-migration/skills/account-migration/scripts/claude_migrate.py` runs on its own (`--help`).

## Use it

**Before switching**, with the old account still signed in, tell Claude:

> I'm switching Claude accounts soon. Prepare the account handoff.

Claude will:

1. Run `snapshot`. This writes a handoff kit to `~/Documents/Claude-Account-Migration/`: raw copies, a session tree, `HANDOFF.md`, a copy of the tool and `restore.command`.
2. List your account-bound assets in `NOTES.md`.
3. Run `pointer`. This adds a short marked block to `~/.claude/CLAUDE.md`, so Claude in the next account finds the kit.

Ask it to "refresh the migration snapshot" any time before you switch. It reports what changed since the last snapshot.

**After switching**:

1. Sign in with the new account, open the **Code** tab and start a session in any folder.
2. Say: **"restore from the account handoff"**. Claude shows a read-only plan, then opens `restore.command` in Terminal.
3. Type `y` there. Claude quits, the files are written, and Claude reopens.
4. Start a session and say **"verify the account migration"**. Claude checks everything. It compares your old sidebar sections with the sidebar as it is now, and treats sections you have already merged or reorganized as done. Then it proposes how to file what is left, and makes those changes with the app's own sidebar tools after you approve.

Then switch permission modes back yourself where you want them, and re-enable scheduled tasks. Both are left off on purpose.

### By hand

```bash
python3 claude_migrate.py accounts      # what is on this Mac
python3 claude_migrate.py snapshot      # old account: build / refresh the kit
python3 claude_migrate.py pointer       # old account: note in ~/.claude/CLAUDE.md
python3 claude_migrate.py plan          # new account: read-only preview
open ~/Documents/Claude-Account-Migration/restore.command   # new account: restore (Terminal)
python3 claude_migrate.py verify        # new account: check
python3 claude_migrate.py sidebar-plan --missing   # old sections vs. the sidebar now: what is left to do
python3 claude_migrate.py pointer --restored
```

Options: `--kit DIR`, `--lang zh|en`, `--old-key` / `--new-key <account-uuid>/<org-uuid>`, `--source auto|live|snapshot`.

## Safety

- **No credentials.** It reads only the signed-in account id from the app's `config.json`, and never copies that file.
- **Permission modes are not carried over.** Restored sessions come back in `default` mode. Session "always allow" rules, computer-use grants and browser skip-checks are cleared, and scheduled tasks are disabled. A new account should not silently inherit auto/bypass.
- **Additive.** Nothing that already exists in the new account is overwritten, and sessions you deleted there are not brought back. Each restore backs up first to `restore-backups/<timestamp>/`.
- **`apply` refuses to run inside the Claude app.** That includes Claude's own shell and the app's terminal, because the app quitting would kill it halfway. It runs in Terminal.app.

## Known quirks

- After the relaunch, the app may drop sidebar sections that were written while it was closed. Sessions and fork links stay. Old sections are then reconciled rather than copied back:
  - `verify` and `sidebar-plan --missing` compare each old section with your sidebar as it is now.
  - A section whose sessions you already filed elsewhere counts as merged.
  - Sessions you moved stay where you put them.
  - Only sessions filed nowhere get `create_section` / `move_sessions` steps.
- The sidebar tools cannot move archived sessions or hide a section. Hide sections yourself if they were hidden before.
- If an account has several organization folders, the one with sessions wins. Override it with `--new-key`.

How it works and where the files are: [storage-layout.md](plugins/account-migration/skills/account-migration/references/storage-layout.md).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests build a fake app folder and `~/.claude` in a temp directory and never touch your real files.

---

## 中文说明

同一台 Mac 换了 Claude 账号以后，桌面版 **Code 标签页**会"忘掉"之前的会话，因为会话目录是按账号分开存的。这个工具（同时也是 Claude Code 技能）负责把这份目录搬到新账号下，恢复的内容包括：

- 全部 Code 会话（含已归档），会话 ID、标题、目录、模型都不变
- 侧边栏分组，以及每个会话属于哪个分组
- fork / 子会话的嵌套关系
- 桌面版定时任务（恢复后为**停用**）和会话预设
- 期间被清理掉的「无文件夹」临时工作区

对话记录（`~/.claude/projects/**.jsonl`）和记忆不跟账号绑定，本来就在原处，目录恢复以后就能重新接上。

> **非官方工具**，与 Anthropic 无关。它修改的是 Claude 桌面版未公开的文件，随时可能因版本更新而失效。已在 macOS、Claude 桌面版 18.35363.2 上实测。每次改动前都会先备份。

**迁不了的**：Artifacts、claude.ai 聊天/项目/记忆、云端连接器、云端定时任务、在云端跑的 Code 会话。这些属于账号本身，旧号到期前请导出或记下来。技能会帮你把清单写进交接包。

**安装**：

- 插件方式：在 Code 会话里运行 `/plugin marketplace add shouxindehai/claude-desktop-account-migration`，再运行 `/plugin install account-migration@desktop-account-migration`。
- 技能方式：把 `plugins/account-migration/skills/account-migration` 复制到 `~/.claude/skills/`。

**换号前**（旧账号还登录着），对 Claude 说：

> 我要换 Claude 账号了，帮我准备交接。

Claude 会做三件事：

1. 生成交接包 `~/Documents/Claude-Account-Migration/`
2. 把 Artifacts 等账号级资产记进 `NOTES.md`
3. 在 `~/.claude/CLAUDE.md` 里留一段指引

切号前随时可以说「更新迁移快照」，它会告诉你和上次相比多了什么。

**换号后**：

1. 登录新账号 → 打开 **Code** 标签 → 随便新建一个会话。
2. 说「**按交接文档恢复**」。Claude 会先给出只读的恢复计划，再打开「终端」。
3. 在「终端」里输入 `y`。Claude 会被自动退出、写入、重新打开。
4. 新开一个会话说「**核对账号迁移**」。Claude 会拿旧分组和你**现在的**侧边栏逐个对照：已经被你合并或整理过的旧分组不会重建，你挪过的会话也不会被移回去。它只把没归组的会话整理成方案给你看，你同意后再用 App 自带的侧边栏工具调整。

**安全约定**：

- 不读也不拷贝登录凭据。
- 权限模式不迁移：恢复的会话都是 default 模式，需要 auto/bypass 请自己在 App 里切回。
- 只增不改：新账号里已有的内容不会被覆盖，你在新账号里删掉的会话不会被恢复回来。
- 每次恢复前都会备份到 `restore-backups/<时间>/`。
- `apply` 只能在 macOS「终端」里跑，不能在 Claude 内部跑。

## License

MIT
