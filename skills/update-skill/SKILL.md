---
name: update-skill
description: 检查并更新本机已安装的 agent 配置——Claude / Codex 的插件与 marketplace、带 git 源的独立 skill、MCP 服务器版本、CLI 工具。默认只做只读检查并列清单，用户确认后才执行更新。用于 /update-skill、"检查更新"、"更新 skill"、"更新插件"、"把插件升到最新"。
triggers:
  - /update-skill
  - update-skill
  - 更新skill
  - 更新Skill
  - 更新插件
  - 检查更新
  - 检查配置更新
  - update my skills
---

# update-skill

一条命令检查本机 agent 生态（插件 / skill / MCP / CLI）是否最新，按清单确认后执行更新。

## 铁律

1. **先检查，再确认，最后才写。** `check` 绝不修改任何文件；没有用户明确同意，不执行 `apply`。
2. **不删正在用的东西。** `apply` 不删除任何 skill、插件、MCP 条目；只有 `prune` 会删旧版本残留和断链，且先给清单。
3. **只动本 skill 覆盖的范围。** 不改 `AGENTS.md` / `CLAUDE.md`、不改 `~/.codex/config.toml` 里除 MCP 版本号之外的内容、不碰任何密钥。
4. **失败如实报。** 不把 "无法判断" 说成 "已最新"，不把失败藏进备注。

## 覆盖范围

| 类别 id | 内容 | 检查依据 | 更新手段 |
|---|---|---|---|
| `claude-plugins` | Claude Code 的 marketplace 快照 + 已装插件 | `git ls-remote` 对比本地 HEAD；远程 marketplace 目录里的版本号 | `claude plugin marketplace update`、`claude plugin update <id>` |
| `codex-plugins` | Codex 的 git marketplace + 已装插件 | 同上，插件按 source sha 比对 | `codex plugin marketplace upgrade`、`codex plugin add <id>` |
| `skills` | 带 `.git` 的独立 skill（`~/.agents/skills`、`~/.codex/skills`） | 本地 HEAD 对比远端 HEAD | `git pull --ff-only` |
| `mcp` | `~/.codex/config.toml` 中 `uvx` / `npx` 固定版本号 | PyPI / npm 上的最新版本 | 改 config.toml 里的版本号（先备份再校验） |
| `cli` | Claude Code（brew cask）、Codex CLI、officecli、Homebrew formulae | brew cask API、npm registry、`brew outdated` | `brew upgrade --cask claude-code`、`codex update`、`brew upgrade` |

**旧版残留清理**（`prune` 子命令）：Claude 插件缓存中已标记 orphaned 且无技能链接引用的旧版本目录、`~/.codex/packages/standalone/releases/` 里 `current` 之外的旧 CLI 版本、skill 根目录的断链。当前版本、仍被引用的版本、废纸篓一律不动。

**不覆盖**（查到时只说明，不处理）：DSH Desktop 本体与其插件、cc-switch 的 skill 数据库与 `skill-backups`、conda 环境里的 Python 包（如 LLM 环境的 `apple-calendar-mcp`）、`npx ...@latest` 这类跟随最新的 MCP、插件缓存里的 bundled skill。

## 安装位置

规范位置是 `~/.agents/skills/update-skill/`（DSH、Codex 都会扫这个根）。要让 Claude Code 等其他工具也能触发，把入口链过去：

```bash
ln -sfn ~/.agents/skills/update-skill ~/.claude/skills/update-skill   # Claude Code
ln -sfn ~/.agents/skills/update-skill ~/.codex/skills/update-skill    # Codex
```

cc-sync 只同步 `~/.agents/skills/`，符号链接不入库，换机器后重跑上面两行即可。

## 流程

### 1. 检查（只读）

```bash
python3 ~/.agents/skills/update-skill/scripts/update_skill.py check --json
```

拿到 JSON 后，把结果整理成清单给用户，按类别分组，每行：项目 / 当前 / 最新 / 建议动作。只列 `status=update` 和 `status=unknown` 的；`summary` 与 `health` 一并说明。约 20 秒，会联网。

状态：`update` 有更新，`current` 已最新，`unknown` 无法判断（多半仍值得点一次更新，以 CLI 结果为准）。

### 2. 确认（等用户点头）

用 `ask_user_question` 问一次，`multi_select=true`，选项来自"有更新的类别"：

- 每个有 `update` 条目的类别一个选项（推荐，粒度合适）
- `全部更新`、`取消`

用户要逐项决定时，改用条目 id（`check --json` 的 `items[].id`）作为选项，再 `apply --only <id1,id2>`。

### 3. 执行

```bash
python3 ~/.agents/skills/update-skill/scripts/update_skill.py apply --only claude-plugins,codex-plugins
python3 ~/.agents/skills/update-skill/scripts/update_skill.py apply --only all
python3 ~/.agents/skills/update-skill/scripts/update_skill.py apply --only mcp --dry-run   # 只看命令
```

`--only` 接受类别 id 或条目 id，逗号分隔，默认 `all`。执行时会重新检查一次（拿最新数据），只处理选中的条目。

### 3.5 清理旧版残留（可选，先预演）

插件升级后旧版本会留在缓存里（claude-mem 这类插件一个旧版本能占几百 MB）。先看清单，再决定：

```bash
python3 ~/.agents/skills/update-skill/scripts/update_skill.py prune --dry-run
python3 ~/.agents/skills/update-skill/scripts/update_skill.py prune
```

`prune` 只删三类：orphaned 且无技能链接引用的旧插件版本、`current` 之外的旧 CLI release、断链。`check` 的体检行会显示"旧版残留 N 项 / 约 X MB"作为提示。

### 4. 收尾

报告每个条目的结果：`已更新` / `计划执行` / `无变化` / `跳过` / `失败`。

- Claude / Codex 的插件与 CLI 更新后，**重启对应会话或应用**才生效。
- 插件换版本号后，`apply` 结束会自动把 skill 根目录里指向旧版本目录的链接改指到现存最新版本（2026-12 本机 claude-mem 15→17 一次涉及 29 个链接）；新版本里已删掉的 skill 会变成断链，交给 `prune` 清。
- 只读检查阶段不要提"重启"；有实际改动才提。
- 若改动涉及插件 / skill / MCP 配置，收尾建议一句：可以跑 `/cc-sync push` 把新状态同步到远程仓库。

## 安全与回滚

- 改 `config.toml` 前先备份为 `config.toml.bak.update-skill-<时间戳>`；改完用 `tomllib` 校验，校验不过就不写入。
- 同一版本号字符串若在 config.toml 中出现多次，拒绝自动改（避免误伤其他 server）。
- git skill 只做 `--ff-only`；工作区有未提交改动就跳过并报告。
- 网络失败：该项标 `failed` 或 `unknown`，继续处理其他项，不中断整体流程。

## 已知边界

- `check` 里的 `health` 会报断链与缺失的 MCP 命令，这类历史问题只报告、不自动修。
- Homebrew formulae 有几十个可升级项，`brew upgrade` 耗时且影响面大，让用户单独决定。
- 远程 marketplace 目录没有 `version` 字段的插件（如 `superpowers`）判为 `unknown`，`apply` 时以 CLI 自身判断为准。
