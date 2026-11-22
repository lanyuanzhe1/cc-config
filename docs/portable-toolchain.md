# Portable research toolchain

Captured on 2026-11-22. Versions and the verified claude-mem source are in `config/toolchain.json`.

## Git and GitHub CLI

On macOS, install with `brew install git gh git-lfs`. On Windows, install Git, GitHub CLI, and Git LFS with the platform package manager. Run `git lfs install` after installation. Authenticate GitHub CLI separately with `gh auth login`; configure your Git author identity locally.

## Office CLI

Office CLI 1.0.160 is installed on the source machine. Its complete skill is synchronized in `skills/officecli/`. On macOS/Linux, install using the skill's documented command:

```sh
curl -fsSL https://d.officecli.ai/install.sh | bash
```

On Windows PowerShell:

```powershell
irm https://d.officecli.ai/install.ps1 | iex
```

Confirm installation with `officecli --version`. The installer may provide a newer version. For office document work, prefer Office CLI and consult `skills/officecli/SKILL.md`. The executable is installed separately on each machine.

## claude-mem

The active Codex plugin is `claude-mem@claude-mem-local`; the older `claude-mem@thedotmack` entry is disabled. Both flags are already captured in `config/plugins.json`. The source version and checkout commit are recorded in `config/toolchain.json`. The verified source repository is <https://github.com/thedotmack/claude-mem>.

The active marketplace uses a local checkout. Install that source following its current instructions and register it as `claude-mem-local` on the target machine before enabling the plugin. Copying configuration alone does not install or start the plugin. Restart Codex after changing plugin configuration, then verify `session_start_context` and memory search are available.

Use claude-mem as the common memory source across sessions and agents: cross-project conventions belong to `lanyuanzhe`, and project knowledge belongs to the corresponding project. This sync records installation metadata; it does not export memory records.

## MCP

`config/mcp-servers.json` includes the local Playwright definition. Install Node.js/npm before using its `npx` command. Existing MCP server definitions are retained.

Configure these values in the target machine's ignored `config/platform-map.json`:

- `{{HOME}}`: the target user's home directory.
- `{{NODE_BIN}}`: the installed Node.js executable.
- `{{APPLE_CALENDAR_MCP_BIN}}`: the Apple Calendar MCP executable in a non-base Conda environment; skip this server on unsupported platforms.
- `{{NODE_REPL_BIN}}`: the installed application's node_repl executable; skip this server when unavailable.

Expand placeholders before applying MCP definitions. Install each referenced executable or script separately; never write unresolved placeholders to the active configuration. Runtime-generated environment values are not part of this sync.
