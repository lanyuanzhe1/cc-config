#!/usr/bin/env python3
"""update-skill — 检查并更新本机已安装的 agent 配置（只读检查 + 确认后执行）。

用法:
  update_skill.py check [--json]
  update_skill.py apply --only <id,...> [--dry-run] [--json]

类别 id: cli / claude-plugins / codex-plugins / skills / mcp
  check 只读，不写任何文件。
  apply 只对选中的类别或条目执行，且永不删除 skill/plugin。

依赖: Python 3.11+（tomllib）、git、brew、claude、codex 均在 PATH 中。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    print("update-skill: 需要 Python 3.11+（缺 tomllib），请用高版本 python3 运行", file=sys.stderr)
    sys.exit(2)

HOME = Path.home()
AGENTS_SKILLS = HOME / ".agents" / "skills"
CODEX_HOME = HOME / ".codex"
CODEX_CONFIG = CODEX_HOME / "config.toml"
CODEX_SKILLS = CODEX_HOME / "skills"
CODEX_MARKETS = CODEX_HOME / ".tmp" / "marketplaces"
CLAUDE_HOME = HOME / ".claude"
CLAUDE_PLUGINS = CLAUDE_HOME / "plugins"

CATEGORIES = {
    "cli": "CLI 工具",
    "claude-plugins": "Claude 插件 / marketplace",
    "codex-plugins": "Codex 插件 / marketplace",
    "skills": "独立 git skill",
    "mcp": "MCP 服务器",
}

CATALOG_PATHS = (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json")
GH_RE = re.compile(r"https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$")
PIN_RE = re.compile(r"^(?P<pkg>@?[A-Za-z0-9_.\-/]+)@(?P<ver>\d+(?:\.\d+)+(?:[-+][A-Za-z0-9.\-]+)?)$")

_HTTP_CACHE = {}


# ---------------------------------------------------------------- 基础工具


def run(cmd, timeout=300):
    """返回 (returncode, stdout, stderr)。不抛异常。"""
    env = dict(os.environ)
    env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
    try:
        p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", "command not found: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "", "timeout after %ss" % timeout
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def http_json(url, timeout=20):
    if url in _HTTP_CACHE:
        return _HTTP_CACHE[url]
    value = None
    # 用 curl 读取：本机 urllib 走 IPv6 会卡 30-40 秒，curl 走 IPv4 约 1 秒
    try:
        rc, out, _ = run(["curl", "-sS", "--max-time", str(timeout), "-H",
                          "User-Agent: update-skill/1.0", url], timeout + 5)
        if rc == 0 and out:
            value = json.loads(out)
    except Exception:  # noqa: BLE001
        value = None
    if value is None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "update-skill/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                value = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            value = None
    _HTTP_CACHE[url] = value
    return value


def ver_text(value):
    nums = re.findall(r"\d+", str(value or ""))
    return tuple(int(n) for n in nums[:4])


def ver_gt(a, b):
    ta, tb = ver_text(a), ver_text(b)
    if not ta or not tb:
        return False
    n = max(len(ta), len(tb))
    ta = ta + (0,) * (n - len(ta))
    tb = tb + (0,) * (n - len(tb))
    return ta > tb


def judge(current, latest):
    """status: update / current / unknown"""
    if not current or not latest:
        return "unknown"
    if str(latest) == str(current):
        return "current"
    if ver_gt(latest, current):
        return "update"
    if ver_text(current) and ver_text(latest):
        return "current"  # 本地更新
    return "update"


def item(category, iid, label, current="", latest="", status="unknown", action="", note="", detail=None):
    entry = {
        "id": iid,
        "category": category,
        "label": label,
        "current": str(current or ""),
        "latest": str(latest or ""),
        "status": status,
        "action": action,
        "note": note,
    }
    if detail:
        entry["detail"] = detail
    return entry


def snapshot_head(path):
    """marketplace 快照的源 commit：git clone 读 HEAD，归档分发读 .gcs-sha。"""
    head = git_head(path)
    if head:
        return head
    if not path:
        return ""
    marker = Path(path) / ".gcs-sha"
    try:
        value = marker.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""
    return value if re.fullmatch(r"[0-9a-f]{7,40}", value) else ""


def git_head(path):
    if not path:
        return ""
    rc, out, _ = run(["git", "-C", str(path), "rev-parse", "HEAD"], timeout=20)
    return out if rc == 0 and re.fullmatch(r"[0-9a-f]{7,40}", out or "") else ""


def git_remote(path):
    rc, out, _ = run(["git", "-C", str(path), "remote", "get-url", "origin"], timeout=20)
    return out if rc == 0 else ""


def ls_remote(url, ref=None):
    if not url:
        return ""
    args = ["git", "ls-remote", "--quiet", url] + ([ref] if ref else ["HEAD"])
    rc, out, _ = run(args, timeout=60)
    if rc != 0:
        return ""
    match = re.search(r"^([0-9a-f]{40})\s", out, re.M)
    if match:
        return match.group(1)
    if ref:  # 指定的 ref 不存在（分支改名 / tag 未推送）时退回 HEAD
        return ls_remote(url)
    return ""


def catalog_versions(repo_url):
    """读远程 marketplace 目录 → {plugin_name: version}。无网/无目录时返回 {}。"""
    match = GH_RE.match(repo_url or "")
    if not match:
        return {}
    owner, repo = match.group(1), match.group(2)
    for path in CATALOG_PATHS:
        data = http_json("https://raw.githubusercontent.com/%s/%s/HEAD/%s" % (owner, repo, path))
        if not isinstance(data, dict):
            continue
        versions = {}
        for plugin in data.get("plugins") or []:
            name = plugin.get("name")
            if name:
                versions[name] = plugin.get("version") or ""
        return versions
    return {}


def pypi_latest(pkg):
    data = http_json("https://pypi.org/pypi/%s/json" % pkg)
    return ((data or {}).get("info") or {}).get("version", "")


def npm_latest(pkg):
    data = http_json("https://registry.npmjs.org/%s/latest" % urllib.parse.quote(pkg, safe="@"))
    return (data or {}).get("version", "")


def resolve_exe(command):
    if not command:
        return ""
    if os.path.isabs(command):
        return command if os.path.exists(command) else ""
    return shutil.which(command) or ""


def load_codex_config():
    try:
        return tomllib.loads(CODEX_CONFIG.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------- 检查


def check_cli():
    items = []

    _, out, _ = run(["claude", "--version"], 60)
    match = re.search(r"\d+\.\d+\.\d+", out)
    current = match.group(0) if match else ""
    brew = http_json("https://formulae.brew.sh/api/cask/claude-code.json") or {}
    latest = brew.get("version", "")
    items.append(item("cli", "cli:claude-code", "Claude Code (brew cask)", current, latest, judge(current, latest),
                      "brew upgrade --cask claude-code"))

    _, out, _ = run(["codex", "--version"], 60)
    match = re.search(r"\d+\.\d+\.\d+", out)
    current = match.group(0) if match else ""
    latest = npm_latest("@openai/codex")
    items.append(item("cli", "cli:codex", "Codex CLI (standalone)", current, latest, judge(current, latest),
                      "codex update", note="npm 版本仅作参考，实际以 codex update 结果为准"))

    _, out, _ = run(["officecli", "--version"], 60)
    current = (out.splitlines() or [""])[0].strip()
    items.append(item("cli", "cli:officecli", "officecli", current, "", "unknown", "",
                      note="运行时自动更新，通常无需手动处理"))

    rc, out, _ = run(["brew", "outdated", "--formula"], 180)
    if rc == 0:
        names = [line.split()[0] for line in out.splitlines() if line.strip()]
        items.append(item("cli", "cli:brew-formulas", "Homebrew formulae", "", "%d 个可升级" % len(names),
                          "update" if names else "current", "brew upgrade",
                          note=", ".join(names[:8]) + (" ..." if len(names) > 8 else "")))
    return items


def repo_url_of(source):
    source = source or {}
    if source.get("source") == "github" and source.get("repo"):
        return "https://github.com/%s.git" % source["repo"]
    return source.get("url", "") or ""


def check_claude_plugins():
    items = []
    try:
        known = json.loads((CLAUDE_PLUGINS / "known_marketplaces.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        known = {}
    catalogs = {}
    for name, meta in known.items():
        meta = meta or {}
        url = repo_url_of(meta.get("source"))
        location = meta.get("installLocation", "")
        local = snapshot_head(location)
        remote = ls_remote(url)
        status = "current" if local and remote and local == remote else ("update" if local and remote else "unknown")
        items.append(item("claude-plugins", "claude-mkt:%s" % name, "marketplace %s" % name,
                          local[:7], remote[:7], status, "claude plugin marketplace update",
                          detail={"name": name, "url": url, "path": location}))
        catalogs[name] = catalog_versions(url) if url else {}

    rc, out, _ = run(["claude", "plugin", "list", "--json"], 180)
    installed = []
    if rc == 0 and out.strip().startswith("["):
        try:
            installed = json.loads(out)
        except Exception:  # noqa: BLE001
            installed = []
    for plugin in installed:
        pid = plugin.get("id", "")
        if "@" not in pid:
            continue
        name, _, market = pid.partition("@")
        latest = (catalogs.get(market) or {}).get(name, "")
        current = plugin.get("version", "")
        status = judge(current, latest) if latest else "unknown"
        note = "" if latest else "marketplace 目录未给版本号，以 apply 的 CLI 结果为准"
        items.append(item("claude-plugins", "claude-plugin:%s" % pid, "plugin %s" % pid,
                          current, latest or "?", status, "claude plugin update %s" % pid, note,
                          detail={"id": pid}))
    return items


def check_codex_plugins():
    items = []
    config = load_codex_config()
    for name, meta in (config.get("marketplaces") or {}).items():
        meta = meta or {}
        if meta.get("source_type") != "git":
            continue
        url = meta.get("source", "")
        location = CODEX_MARKETS / name
        local = git_head(location)
        remote = ls_remote(url)
        status = "current" if local and remote and local == remote else ("update" if local and remote else "unknown")
        items.append(item("codex-plugins", "codex-mkt:%s" % name, "marketplace %s" % name,
                          local[:7], remote[:7], status, "codex plugin marketplace upgrade",
                          detail={"name": name, "url": url}))

    rc, out, _ = run(["codex", "plugin", "list", "--json"], 180)
    data = {}
    if rc == 0 and "{" in out:
        try:
            data = json.loads(out[out.index("{"):])
        except Exception:  # noqa: BLE001
            data = {}
    for plugin in data.get("installed") or []:
        source = plugin.get("source") or {}
        if source.get("source") != "git":
            continue
        url = source.get("url", "")
        ref = source.get("ref") or ""
        sha = source.get("sha", "")
        remote = ls_remote(url, ref) if ref else ls_remote(url)
        status = "current" if remote and sha and remote == sha else ("update" if remote and sha else "unknown")
        pid = plugin.get("pluginId", "")
        items.append(item("codex-plugins", "codex-plugin:%s" % pid, "plugin %s" % pid,
                          sha[:7], remote[:7], status, "codex plugin add %s" % pid,
                          note="已装版本 %s" % plugin.get("version", "?"), detail={"pluginId": pid}))
    return items


def check_skills():
    items = []
    broken = []
    seen = {}
    for root, root_label in ((AGENTS_SKILLS, "~/.agents"), (CODEX_SKILLS, "~/.codex")):
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir())
        except Exception:  # noqa: BLE001
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_symlink():
                if not entry.exists():
                    broken.append(str(entry))
                continue
            if not entry.is_dir():
                continue
            real = entry.resolve()
            if real in seen or not (real / ".git").exists():
                continue
            seen[real] = (entry, root_label)

    for real, (entry, root_label) in seen.items():
        local = git_head(real)
        url = git_remote(real)
        remote = ls_remote(url) if url else ""
        status = "current" if local and remote and local == remote else ("update" if local and remote else "unknown")
        note = ""
        rc, out, _ = run(["git", "-C", str(real), "status", "--porcelain"], 60)
        if rc == 0 and out.strip():
            note = "本地有未提交改动，apply 时会跳过"
        items.append(item("skills", "skill:%s" % entry.name, "skill %s (%s)" % (entry.name, root_label),
                          local[:7], remote[:7], status, "git -C %s pull --ff-only" % real, note,
                          detail={"path": str(real)}))
    return items, broken


def check_mcp():
    items = []
    missing = []
    config = load_codex_config()
    for name, server in (config.get("mcp_servers") or {}).items():
        server = server or {}
        command = server.get("command", "") or ""
        args = list(server.get("args") or [])
        exe = resolve_exe(command)
        if command and not exe:
            missing.append("%s → %s" % (name, command))
        base = os.path.basename(exe or command)
        for arg in args:
            match = PIN_RE.match(arg)
            if not match:
                continue
            pkg, current = match.group("pkg"), match.group("ver")
            if base in ("uvx", "uv", "pipx"):
                latest = pypi_latest(pkg)
            elif base in ("npx", "npm", "pnpm", "bunx"):
                latest = npm_latest(pkg)
            else:
                latest = ""
            if not latest:
                continue
            items.append(item("mcp", "mcp:%s" % name, "MCP %s (%s)" % (name, pkg),
                              current, latest, judge(current, latest),
                              '改 config.toml: "%s" → "%s@%s"' % (arg, pkg, latest),
                              detail={"server": name, "old": arg, "new": "%s@%s" % (pkg, latest)}))
    return items, missing


def dir_size_mb(path):
    total = 0
    try:
        for f in Path(path).rglob("*"):
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
    except Exception:  # noqa: BLE001
        pass
    return round(total / 1e6)


def live_symlink_targets():
    targets = set()
    for root in (AGENTS_SKILLS, CODEX_SKILLS, CLAUDE_HOME / "skills", HOME / ".cc-switch" / "skills"):
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if entry.is_symlink():
                targets.add(str(Path(os.path.realpath(entry))))
    return targets


def installed_claude_paths():
    paths = set()
    try:
        data = json.loads((CLAUDE_PLUGINS / "installed_plugins.json").read_text(encoding="utf-8"))
        for records in (data.get("plugins") or {}).values():
            for record in records:
                if record.get("installPath"):
                    paths.add(str(Path(record["installPath"]).resolve()))
    except Exception:  # noqa: BLE001
        pass
    return paths


def collect_stale():
    """旧版本残留：可删的插件缓存版本、旧 CLI release、断链。"""
    stale = []
    referenced = installed_claude_paths()
    live = live_symlink_targets()

    cache = CLAUDE_HOME / "plugins" / "cache"
    if cache.is_dir():
        for path in sorted(cache.glob("*/*/*")):
            if not path.is_dir() or path.is_symlink():
                continue
            resolved = str(path.resolve())
            if resolved in referenced:
                continue
            orphaned = (path / ".orphaned_at").exists()
            has_live_link = any(t.startswith(resolved + os.sep) for t in live)
            if orphaned and not has_live_link:
                stale.append({"kind": "旧插件版本", "path": str(path), "mb": dir_size_mb(path),
                              "deletable": True, "reason": "已标记 orphaned 且无技能链接引用"})

    releases = CODEX_HOME / "packages" / "standalone" / "releases"
    current = CODEX_HOME / "packages" / "standalone" / "current"
    if releases.is_dir():
        current_name = os.path.basename(os.path.realpath(current)) if current.exists() else ""
        others = [p for p in releases.iterdir() if p.is_dir() and p.name != current_name]
        others.sort(key=lambda p: ver_text(p.name), reverse=True)
        rollback = others[0].name if others else ""  # 保留最近一个旧版用于回滚
        for path in others:
            if path.name == rollback:
                continue
            stale.append({"kind": "旧 CLI release", "path": str(path), "mb": dir_size_mb(path),
                          "deletable": True,
                          "reason": "current=%s，仅保留最近一个旧版（%s）用于回滚" % (current_name, rollback)})

    for root in (AGENTS_SKILLS, CODEX_SKILLS, CLAUDE_HOME / "skills"):
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if entry.is_symlink() and not entry.exists():
                stale.append({"kind": "断链", "path": str(entry), "mb": 0,
                              "deletable": True, "reason": "指向不存在的目标 %s" % os.readlink(entry)})
    return stale


def prune(dry_run=False):
    stale = collect_stale()
    results = []
    for entry in stale:
        path = Path(entry["path"])
        if not entry.get("deletable"):
            results.append({**entry, "result": "skipped", "message": "仍被引用，未删除"})
            continue
        if path.is_symlink():
            if dry_run:
                results.append({**entry, "result": "planned", "message": "(dry-run) 删除链接"})
                continue
            path.unlink()
            results.append({**entry, "result": "deleted", "message": "链接已删除"})
            continue
        if not path.is_dir():
            results.append({**entry, "result": "skipped", "message": "已不存在"})
            continue
        if dry_run:
            results.append({**entry, "result": "planned", "message": "(dry-run) 释放约 %d MB" % entry["mb"]})
            continue
        shutil.rmtree(path)
        results.append({**entry, "result": "deleted", "message": "已删除，释放约 %d MB" % entry["mb"]})
    return {"generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "dry_run": dry_run,
            "total_mb": sum(e["mb"] for e in stale if e.get("deletable")),
            "results": results}


def collect():
    items = []
    items.extend(check_cli())
    items.extend(check_claude_plugins())
    items.extend(check_codex_plugins())
    skill_items, broken = check_skills()
    items.extend(skill_items)
    mcp_items, missing = check_mcp()
    items.extend(mcp_items)

    stale = collect_stale()
    health = {
        "codex_config": "missing",
        "claude_settings": "missing",
        "broken_symlinks": broken[:10],
        "broken_symlink_count": len(broken),
        "missing_mcp_commands": missing,
        "stale_count": len([s for s in stale if s.get("deletable")]),
        "stale_mb": sum(s["mb"] for s in stale if s.get("deletable")),
    }
    try:
        tomllib.loads(CODEX_CONFIG.read_text(encoding="utf-8"))
        health["codex_config"] = "ok"
    except Exception as exc:  # noqa: BLE001
        health["codex_config"] = "error: %s" % exc
    try:
        json.loads((CLAUDE_HOME / "settings.json").read_text(encoding="utf-8"))
        health["claude_settings"] = "ok"
    except Exception as exc:  # noqa: BLE001
        health["claude_settings"] = "error: %s" % exc

    summary = {
        "update": sum(1 for i in items if i["status"] == "update"),
        "current": sum(1 for i in items if i["status"] == "current"),
        "unknown": sum(1 for i in items if i["status"] == "unknown"),
        "error": len(missing) + len(broken),
    }
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "categories": CATEGORIES,
        "items": items,
        "health": health,
        "summary": summary,
    }


# ---------------------------------------------------------------- 执行


def _do(cmd, timeout, dry_run):
    if dry_run:
        return {"rc": 0, "out": "(dry-run) %s" % " ".join(str(c) for c in cmd), "err": "", "changed": False}
    rc, out, err = run(cmd, timeout)
    return {"rc": rc, "out": out, "err": err, "changed": None}


def cmd_version(cmd):
    """命令输出版本号（取第一个 x.y.z）；CLI 自更新后用它判断是否真的有变化。"""
    _, out, _ = run(cmd, 60)
    match = re.search(r"\d+\.\d+\.\d+", out)
    return match.group(0) if match else ""


def _changed_hint(text):
    lowered = (text or "").lower()
    if not lowered.strip():
        return False
    for marker in ("already", "up to date", "up-to-date", "no update", "nothing to"):
        if marker in lowered:
            return False
    return True


def apply_mcp_pin(entry, dry_run):
    detail = entry.get("detail") or {}
    old, new = detail.get("old", ""), detail.get("new", "")
    token_old, token_new = '"%s"' % old, '"%s"' % new
    text = CODEX_CONFIG.read_text(encoding="utf-8")
    occurrences = text.count(token_old)
    if occurrences != 1:
        return {"rc": 1, "err": "config.toml 中 %s 出现 %d 次，未自动修改" % (token_old, occurrences)}
    updated = text.replace(token_old, token_new)
    try:
        tomllib.loads(updated)
    except Exception as exc:  # noqa: BLE001
        return {"rc": 1, "err": "改后 TOML 校验失败，未写入: %s" % exc}
    if dry_run:
        return {"rc": 0, "out": "(dry-run) %s → %s，并备份 config.toml" % (token_old, token_new), "changed": True}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = CODEX_CONFIG.with_name("config.toml.bak.update-skill-%s" % stamp)
    shutil.copy2(CODEX_CONFIG, backup)
    CODEX_CONFIG.write_text(updated, encoding="utf-8")
    return {"rc": 0, "out": "%s → %s（备份 %s）" % (old, new, backup.name), "changed": True}


def repair_skill_links(roots=None, dry_run=False):
    """插件换版本后，把技能链接改指到现存最新版本目录。

    只处理形如 .../plugins/cache/<publisher>/<plugin>/<version>/skills/<name> 的目标；
    新版本目录里必须仍有同名 skill，否则不动。
    """
    roots = roots or [AGENTS_SKILLS, CODEX_SKILLS, CLAUDE_HOME / "skills"]
    pattern = re.compile(r"^(?P<base>.*/plugins/cache/[^/]+/[^/]+/)(?P<ver>[^/]+)(?P<rest>/skills/.+)$")
    fixed = []
    for root in roots:
        if not Path(root).is_dir():
            continue
        for entry in Path(root).iterdir():
            if not entry.is_symlink():
                continue
            target = os.readlink(entry)
            match = pattern.match(target)
            if not match:
                continue
            plugin_dir = Path(match.group("base"))
            rest = match.group("rest").lstrip("/")
            if not plugin_dir.is_dir():
                continue
            candidates = [p for p in plugin_dir.iterdir() if p.is_dir() and (p / rest).exists()]
            if not candidates:
                continue
            newest = max(candidates, key=lambda p: ver_text(p.name))
            if newest.name == match.group("ver"):
                continue
            new_target = str(newest) + match.group("rest")
            if new_target == target:
                continue
            if not dry_run:
                entry.unlink()
                entry.symlink_to(new_target)
            fixed.append((str(entry), target, new_target))
    return fixed


def matches(entry, selection):
    if not selection or "all" in selection:
        return True
    return entry["category"] in selection or entry["id"] in selection


def apply(selection, dry_run=False):
    data = collect()
    todo = [entry for entry in data["items"] if matches(entry, selection)]
    results = []
    refreshed = {"claude": False, "codex": False}

    for entry in todo:
        iid = entry["id"]
        detail = entry.get("detail") or {}
        outcome = None

        if entry["status"] == "current" and iid != "cli:brew-formulas":
            results.append({"id": iid, "label": entry["label"], "result": "unchanged", "message": "已是最新"})
            continue

        if iid == "cli:claude-code":
            before = cmd_version(["claude", "--version"])
            outcome = _do(["brew", "upgrade", "--cask", "claude-code"], 1800, dry_run)
            if outcome.get("rc") == 0 and not dry_run:
                outcome["changed"] = cmd_version(["claude", "--version"]) != before
        elif iid == "cli:codex":
            before = cmd_version(["codex", "--version"])
            outcome = _do(["codex", "update"], 1200, dry_run)
            if outcome.get("rc") == 0 and not dry_run:
                outcome["changed"] = cmd_version(["codex", "--version"]) != before
        elif iid == "cli:brew-formulas":
            outcome = _do(["brew", "upgrade"], 2400, dry_run)
        elif iid == "cli:officecli":
            results.append({"id": iid, "label": entry["label"], "result": "skipped",
                            "message": "运行时自动更新，无需手动处理"})
            continue
        elif iid.startswith("claude-mkt:"):
            if refreshed["claude"] and not dry_run:
                results.append({"id": iid, "label": entry["label"], "result": "unchanged",
                                "message": "本次已刷新过 marketplace"})
                continue
            outcome = _do(["claude", "plugin", "marketplace", "update"], 900, dry_run)
            refreshed["claude"] = True
        elif iid.startswith("claude-plugin:"):
            if not refreshed["claude"]:
                _do(["claude", "plugin", "marketplace", "update"], 900, dry_run)
                refreshed["claude"] = True
            outcome = _do(["claude", "plugin", "update", detail.get("id", "")], 1200, dry_run)
        elif iid.startswith("codex-mkt:"):
            if refreshed["codex"] and not dry_run:
                results.append({"id": iid, "label": entry["label"], "result": "unchanged",
                                "message": "本次已刷新过 marketplace"})
                continue
            outcome = _do(["codex", "plugin", "marketplace", "upgrade"], 900, dry_run)
            refreshed["codex"] = True
        elif iid.startswith("codex-plugin:"):
            if not refreshed["codex"]:
                _do(["codex", "plugin", "marketplace", "upgrade"], 900, dry_run)
                refreshed["codex"] = True
            outcome = _do(["codex", "plugin", "add", detail.get("pluginId", "")], 900, dry_run)
        elif iid.startswith("skill:"):
            path = detail.get("path", "")
            rc, out, _ = run(["git", "-C", path, "status", "--porcelain"], 60)
            if rc == 0 and out.strip():
                results.append({"id": iid, "label": entry["label"], "result": "skipped",
                                "message": "本地有未提交改动，未执行 pull"})
                continue
            outcome = _do(["git", "-C", path, "pull", "--ff-only"], 600, dry_run)
        elif iid.startswith("mcp:"):
            outcome = apply_mcp_pin(entry, dry_run)
        else:
            results.append({"id": iid, "label": entry["label"], "result": "skipped", "message": "不支持的条目"})
            continue

        if outcome is None:
            results.append({"id": iid, "label": entry["label"], "result": "failed", "message": "未执行"})
            continue
        if outcome.get("rc") != 0:
            message = (outcome.get("err") or outcome.get("out") or "").strip().splitlines()
            results.append({"id": iid, "label": entry["label"], "result": "failed",
                            "message": message[0][:200] if message else "rc=%s" % outcome.get("rc")})
            continue
        changed = outcome.get("changed")
        if dry_run and outcome.get("rc") == 0:
            results.append({"id": iid, "label": entry["label"], "result": "planned",
                            "message": (outcome.get("out") or "")[:200]})
            continue
        if changed is None:
            changed = _changed_hint(outcome.get("out", ""))
        first = (outcome.get("out") or "").strip().splitlines()
        results.append({"id": iid, "label": entry["label"],
                        "result": "changed" if changed else "unchanged",
                        "message": (first[-1][:200] if first else "ok")})

    fixed = repair_skill_links(dry_run=dry_run)
    for entry_path, old_target, new_target in fixed:
        results.append({"id": "link:%s" % os.path.basename(entry_path),
                        "label": "技能链接 %s" % os.path.basename(entry_path),
                        "result": "planned" if dry_run else "changed",
                        "message": "%s → %s" % (os.path.basename(os.path.dirname(old_target)),
                                                 os.path.basename(os.path.dirname(new_target)))})

    return {"generated_at": data["generated_at"], "dry_run": dry_run,
            "selection": sorted(selection or []), "results": results}


# ---------------------------------------------------------------- 输出


MARKS = {"update": "▲", "current": "●", "unknown": "?", "error": "✗"}
STATUS_CN = {"update": "可更新", "current": "已最新", "unknown": "无法判断"}
RESULT_CN = {"changed": "已更新", "planned": "计划执行", "unchanged": "无变化", "skipped": "跳过", "failed": "失败"}


def print_check(data):
    print("update-skill 检查 %s" % data["generated_at"])
    print("")
    for cat_id, cat_name in data["categories"].items():
        group = [i for i in data["items"] if i["category"] == cat_id]
        if not group:
            continue
        print("[%s] %s" % (cat_id, cat_name))
        for entry in group:
            current = entry["current"] or "-"
            latest = entry["latest"] or "-"
            line = "  %s %-46s %-14s → %-14s %s" % (
                MARKS.get(entry["status"], "?"), entry["label"][:46], current[:14], latest[:14],
                entry["action"] if entry["status"] == "update" else "")
            print(line.rstrip())
            if entry["note"]:
                print("      %s" % entry["note"])
        print("")

    health = data["health"]
    print("配置体检: config.toml=%s  settings.json=%s  断链=%d  缺失 MCP 命令=%d"
          % (health["codex_config"], health["claude_settings"],
             health["broken_symlink_count"], len(health["missing_mcp_commands"])))
    for missing in health["missing_mcp_commands"]:
        print("  ✗ MCP 命令不存在: %s" % missing)
    for link in health["broken_symlinks"]:
        print("  ✗ 断链: %s" % link)
    if health.get("stale_count"):
        print("旧版残留: %d 项 / 约 %d MB（python3 %s prune --dry-run 查看）"
              % (health["stale_count"], health["stale_mb"], Path(__file__)))

    summary = data["summary"]
    print("")
    print("汇总: 可更新 %d，已最新 %d，无法判断 %d，错误 %d"
          % (summary["update"], summary["current"], summary["unknown"], summary["error"]))
    if summary["update"]:
        ids = sorted({i["category"] for i in data["items"] if i["status"] == "update"})
        print("可执行: python3 %s apply --only %s" % (Path(__file__), ",".join(ids)))


def print_apply(data):
    print("update-skill 执行%s %s" % ("（dry-run）" if data["dry_run"] else "", data["generated_at"]))
    print("")
    for entry in data["results"]:
        print("  %-8s %-46s %s" % (RESULT_CN.get(entry["result"], entry["result"]),
                                   entry["label"][:46], entry["message"]))
    counts = {}
    for entry in data["results"]:
        counts[entry["result"]] = counts.get(entry["result"], 0) + 1
    print("")
    print("汇总: " + "，".join("%s %d" % (RESULT_CN.get(k, k), v) for k, v in sorted(counts.items())))
    if any(e["result"] == "changed" for e in data["results"]):
        print("提示: Claude/Codex 需重启会话或应用后才生效；配置有变动时建议再跑一次 /cc-sync push")


# ---------------------------------------------------------------- 入口


def print_prune(data):
    print("update-skill 清理旧版残留%s %s" % ("（dry-run）" if data["dry_run"] else "", data["generated_at"]))
    print("")
    if not data["results"]:
        print("  没有可清理的残留")
    for entry in data["results"]:
        label = entry["kind"] + " " + entry["path"].replace(str(HOME), "~")
        print("  %-8s %-64s %s" % (RESULT_CN.get(entry["result"], entry["result"]), label[:64], entry["message"]))
        if entry.get("reason"):
            print("           %s" % entry["reason"])
    print("")
    print("可回收合计: %d MB" % data["total_mb"])


def main(argv):
    parser = argparse.ArgumentParser(prog="update-skill", description="检查/更新本机 agent 配置")
    sub = parser.add_subparsers(dest="command")
    check_p = sub.add_parser("check", help="只读检查（默认）")
    check_p.add_argument("--json", action="store_true")
    apply_p = sub.add_parser("apply", help="执行选中条目的更新")
    apply_p.add_argument("--only", default="all", help="类别或条目 id，逗号分隔；默认 all")
    apply_p.add_argument("--dry-run", action="store_true", help="只打印将执行的命令")
    apply_p.add_argument("--json", action="store_true")
    prune_p = sub.add_parser("prune", help="清理旧版本残留（插件旧版本、旧 CLI release、断链）")
    prune_p.add_argument("--dry-run", action="store_true")
    prune_p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "apply":
        selection = [s.strip() for s in (args.only or "all").split(",") if s.strip()]
        result = apply(selection, args.dry_run)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print_apply(result)
        return 0 if all(r["result"] != "failed" for r in result["results"]) else 1

    if args.command == "prune":
        result = prune(args.dry_run)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print_prune(result)
        return 0 if all(r["result"] != "failed" for r in result["results"]) else 1

    data = collect()
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print_check(data)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
