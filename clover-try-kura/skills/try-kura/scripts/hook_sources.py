#!/usr/bin/env python3
"""Lists which hook events and matchers each loaded source registers, for the try-kura report.

Usage: PLUGIN_LIST=<claude plugin list --json output> MANAGED_FILES=<colon-separated managed-settings.json paths> \
       [SETTING_SOURCES=project,local] hook_sources.py <out.json> <repo toplevel> <claude config dir> <enabled Kura plugin id>...

Writes [{"source": "kura" | "<plugin id>" | "settings:<scope>", "event": "PreToolUse", "matcher": "Edit|Write" | null}].
Claude Code's hook events do not name the plugin that ran the hook; the report
times a hook as Kura's when only Kura registers a matching hook.

Sources: the enabled Kura ids' plugins (source "kura"), every other enabled
plugin, and the `hooks` key of the user, project, local and managed settings
(managed: <claude dir>/remote-settings.json, each managed-settings.json and its
managed-settings.d/*.json). A plugin's hooks are its hooks/hooks.json plus what
its .claude-plugin/plugin.json `hooks` names (a path, a list, or inline);
files outside the plugin's directory are not read. Without a parsable
PLUGIN_LIST, installed_plugins.json and the settings' enabledPlugins decide.

SETTING_SOURCES (default user,project,local) names the settings scopes the runs
load, as --setting-sources does: without "user", the user settings' hooks and
enabledPlugins and the user-scope plugins (other than Kura, which the run's own
--settings enables) are left out.
"""
import glob
import json
import os
import sys

SETTINGS_SCOPES = ("user", "project", "local")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as json_file:
            return json.load(json_file)
    except (OSError, ValueError):
        return None


def read_key(path, key):
    """path's top-level key, when path holds a JSON object."""
    value = read_json(path)
    return value.get(key) if isinstance(value, dict) else None


def setting_sources():
    """The settings scopes the runs load (SETTING_SOURCES, as --setting-sources)."""
    raw = os.environ.get("SETTING_SOURCES", "")
    scopes = tuple(scope for scope in SETTINGS_SCOPES if scope in raw.split(","))
    return scopes or SETTINGS_SCOPES


def managed_settings_files(claude_dir, managed_files):
    """The managed settings files Claude Code reads: remote settings, then each file and its managed-settings.d drop-ins."""
    files = [os.path.join(claude_dir, "remote-settings.json")]
    for path in managed_files:
        files.append(path)
        files.extend(sorted(glob.glob(os.path.join(os.path.dirname(path), "managed-settings.d", "*.json"))))
    return files


def settings_files(claude_dir, toplevel, scopes=SETTINGS_SCOPES):
    files = {
        "user": os.path.join(claude_dir, "settings.json"),
        "project": os.path.join(toplevel, ".claude", "settings.json"),
        "local": os.path.join(toplevel, ".claude", "settings.local.json"),
    }
    return {scope: path for scope, path in files.items() if scope in scopes}


def hook_entries(config):
    """(event, matcher) of every matcher group in a hooks config ({"hooks": {...}} or the {...} itself)."""
    if not isinstance(config, dict):
        return []
    events = config.get("hooks") if isinstance(config.get("hooks"), dict) else config
    entries = []
    for event, groups in events.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if isinstance(group, dict):
                matcher = group.get("matcher")
                entries.append((event, matcher if isinstance(matcher, str) and matcher not in ("", "*") else None))
    return entries


def _inside(root, relative):
    """root/relative when it stays inside root (symlinks resolved), else None."""
    root = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root, relative.replace("${CLAUDE_PLUGIN_ROOT}", ".")))
    return path if os.path.commonpath([root, path]) == root else None


def plugin_hook_entries(root):
    """(event, matcher) pairs a plugin installed at root registers."""
    configs = []
    default = _inside(root, os.path.join("hooks", "hooks.json"))
    declared = read_key(os.path.join(root, ".claude-plugin", "plugin.json"), "hooks")
    paths = [default] if default and os.path.isfile(default) else []
    for item in declared if isinstance(declared, list) else [declared]:
        if isinstance(item, dict):
            configs.append(item)
        elif isinstance(item, str):
            path = _inside(root, item)
            if path and path not in paths:
                paths.append(path)
    configs = [read_json(path) for path in paths] + configs
    return [entry for config in configs for entry in hook_entries(config)]


def _loaded(plugin, kura_ids, scopes):
    if plugin.get("projectEnabled"):
        return True
    if not plugin.get("enabled"):
        return False
    return "user" in scopes or plugin.get("scope") != "user" or plugin["id"] in kura_ids


def enabled_plugin_roots(plugins, claude_dir, toplevel, managed, kura_ids=(), scopes=SETTINGS_SCOPES):
    """{plugin id: install path} of the plugins the runs load, from `claude plugin list --json` or, without it, the install registry."""
    roots = {}
    if isinstance(plugins, list):
        for plugin in plugins:
            if isinstance(plugin, dict) and isinstance(plugin.get("id"), str) and isinstance(plugin.get("installPath"), str) \
                    and _loaded(plugin, kura_ids, scopes):
                roots.setdefault(plugin["id"], plugin["installPath"])
        return roots
    state = {}
    for path in list(settings_files(claude_dir, toplevel, scopes).values()) + managed:  # lowest precedence first
        enabled = read_key(path, "enabledPlugins")
        if isinstance(enabled, dict):
            state.update((pid, bool(on)) for pid, on in enabled.items())
    registry = read_key(os.path.join(claude_dir, "plugins", "installed_plugins.json"), "plugins")
    registry = registry if isinstance(registry, dict) else {}
    for pid, installs in registry.items():
        installs = installs if isinstance(installs, list) else [installs]
        path = next((item.get("installPath") for item in installs if isinstance(item, dict) and isinstance(item.get("installPath"), str)), None)
        if (state.get(pid) or pid in kura_ids) and path:
            roots[pid] = path
    return roots


def collect(plugins, kura_ids, claude_dir, toplevel, managed_files, scopes=SETTINGS_SCOPES):
    managed = managed_settings_files(claude_dir, managed_files)
    roots = enabled_plugin_roots(plugins, claude_dir, toplevel, managed, kura_ids, scopes)
    sources = [("kura", roots[pid]) for pid in kura_ids if pid in roots]
    sources += [(pid, roots[pid]) for pid in sorted(roots) if pid not in kura_ids]
    found = []
    for source, root in sources:
        found += [(source, event, matcher) for event, matcher in plugin_hook_entries(root)]
    for scope, path in settings_files(claude_dir, toplevel, scopes).items():
        found += [("settings:" + scope, event, matcher) for event, matcher in hook_entries(read_key(path, "hooks"))]
    for path in managed:
        found += [("settings:managed", event, matcher) for event, matcher in hook_entries(read_key(path, "hooks"))]
    unique = []
    for entry in found:
        if entry not in unique:
            unique.append(entry)
    return [{"source": source, "event": event, "matcher": matcher} for source, event, matcher in unique]


def main(argv):
    if len(argv) < 3:
        print("usage: hook_sources.py <out.json> <toplevel> <claude dir> <kura id>...", file=sys.stderr)
        return 2
    out, toplevel, claude_dir, kura_ids = argv[0], argv[1], argv[2], argv[3:]
    try:
        plugins = json.loads(os.environ.get("PLUGIN_LIST", ""))
    except ValueError:
        plugins = None
    managed_files = [path for path in os.environ.get("MANAGED_FILES", "").split(":") if path]
    with open(out, "w", encoding="utf-8") as out_file:
        json.dump(collect(plugins, kura_ids, claude_dir, toplevel, managed_files, setting_sources()), out_file, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
