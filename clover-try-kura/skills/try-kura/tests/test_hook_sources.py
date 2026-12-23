import importlib.util
import json
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")

_spec = importlib.util.spec_from_file_location("hook_sources", os.path.join(SCRIPTS, "hook_sources.py"))
hook_sources = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook_sources)

KURA_HOOKS = {"hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "a"}, {"type": "command", "command": "b"}]}],
    "PreToolUse": [{"matcher": "ExitPlanMode", "hooks": []}, {"matcher": "Edit|Write|MultiEdit", "hooks": []}],
    "Stop": [{"hooks": []}],
}}


def write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as json_file:
        json.dump(value, json_file)


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="try-kura-hooks-")
        self.claude_dir = os.path.join(self.tmp, "home", ".claude")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.claude_dir)
        os.makedirs(self.repo)
        # Kura names its hooks file in plugin.json; the other plugin uses the default hooks/hooks.json.
        self.kura_root = os.path.join(self.tmp, "cache", "clover")
        write_json(os.path.join(self.kura_root, ".claude-plugin", "plugin.json"), {"name": "clover", "hooks": "./claude/hooks/hooks.json"})
        write_json(os.path.join(self.kura_root, "claude", "hooks", "hooks.json"), KURA_HOOKS)
        self.other_root = os.path.join(self.tmp, "cache", "other")
        write_json(os.path.join(self.other_root, "hooks", "hooks.json"),
                   {"hooks": {"SessionStart": [{"hooks": []}], "PostToolUse": [{"matcher": "Bash", "hooks": []}]}})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def collect(self, plugins, managed_files=()):
        return hook_sources.collect(plugins, ["clover@clover-security"], self.claude_dir, self.repo, list(managed_files))

    def plugins(self, **extra):
        listed = [
            {"id": "clover@clover-security", "scope": "managed", "enabled": True, "installPath": self.kura_root},
            {"id": "other@x", "scope": "user", "enabled": True, "installPath": self.other_root},
            {"id": "off@x", "scope": "user", "enabled": False, "installPath": self.other_root},
        ]
        listed.extend(extra.get("more", []))
        return listed

    def test_kura_and_other_enabled_plugins(self):
        self.assertEqual(self.collect(self.plugins()), [
            {"source": "kura", "event": "SessionStart", "matcher": None},
            {"source": "kura", "event": "PreToolUse", "matcher": "ExitPlanMode"},
            {"source": "kura", "event": "PreToolUse", "matcher": "Edit|Write|MultiEdit"},
            {"source": "kura", "event": "Stop", "matcher": None},
            {"source": "other@x", "event": "SessionStart", "matcher": None},
            {"source": "other@x", "event": "PostToolUse", "matcher": "Bash"},
        ])

    def test_project_enabled_plugin_counts_and_repeated_ids_count_once(self):
        plugins = [{"id": "other@x", "scope": "project", "enabled": False, "projectEnabled": True, "installPath": self.other_root},
                   {"id": "other@x", "scope": "user", "enabled": True, "installPath": self.other_root}]

        sources = self.collect(plugins)

        self.assertEqual([entry["source"] for entry in sources], ["other@x", "other@x"])

    def test_inline_hooks_in_plugin_json_and_default_file_both_count(self):
        write_json(os.path.join(self.other_root, ".claude-plugin", "plugin.json"),
                   {"name": "other", "hooks": {"hooks": {"Stop": [{"hooks": []}]}}})

        sources = self.collect([self.plugins()[1]])

        self.assertEqual([(entry["event"], entry["matcher"]) for entry in sources],
                         [("SessionStart", None), ("PostToolUse", "Bash"), ("Stop", None)])

    def test_hooks_file_outside_the_plugin_is_not_read(self):
        write_json(os.path.join(self.tmp, "outside.json"), {"hooks": {"Stop": [{"hooks": []}]}})
        write_json(os.path.join(self.kura_root, ".claude-plugin", "plugin.json"), {"name": "clover", "hooks": "../outside.json"})

        sources = self.collect([self.plugins()[0]])

        self.assertEqual(sources, [])

    def test_settings_hooks_by_scope_and_only_the_hooks_key(self):
        write_json(os.path.join(self.claude_dir, "settings.json"),
                   {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": []}]}, "enabledPlugins": {"x@y": True}})
        write_json(os.path.join(self.repo, ".claude", "settings.json"), {"hooks": {"Stop": [{"matcher": "", "hooks": []}]}})
        write_json(os.path.join(self.repo, ".claude", "settings.local.json"), {"permissions": {}})
        write_json(os.path.join(self.claude_dir, "remote-settings.json"), {"hooks": {"SessionStart": [{"hooks": []}]}})
        managed = os.path.join(self.tmp, "managed", "managed-settings.json")
        write_json(managed, {"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": []}]}})
        write_json(os.path.join(self.tmp, "managed", "managed-settings.d", "10-org.json"),
                   {"hooks": {"UserPromptSubmit": [{"hooks": []}]}})

        sources = self.collect([], [managed])

        self.assertEqual(sources, [
            {"source": "settings:user", "event": "PreToolUse", "matcher": "Write"},
            {"source": "settings:project", "event": "Stop", "matcher": None},
            {"source": "settings:managed", "event": "SessionStart", "matcher": None},
            {"source": "settings:managed", "event": "PostToolUse", "matcher": "Bash"},
            {"source": "settings:managed", "event": "UserPromptSubmit", "matcher": None},
        ])

    def test_without_a_plugin_list_the_install_registry_and_settings_decide(self):
        write_json(os.path.join(self.claude_dir, "plugins", "installed_plugins.json"), {"version": 2, "plugins": {
            "clover@clover-security": [{"scope": "user", "installPath": self.kura_root}],
            "other@x": [{"scope": "user", "installPath": self.other_root}],
            "off@x": [{"scope": "user", "installPath": self.other_root}],
        }})
        write_json(os.path.join(self.claude_dir, "settings.json"),
                   {"enabledPlugins": {"clover@clover-security": True, "other@x": True, "off@x": False}})

        sources = self.collect(None)

        self.assertEqual(sorted({entry["source"] for entry in sources}), ["kura", "other@x"])

    def test_without_user_settings_user_hooks_and_user_plugins_are_left_out(self):
        # --no-user-settings: the runs load neither; Kura is enabled by the run's own --settings.
        write_json(os.path.join(self.claude_dir, "settings.json"), {"hooks": {"Stop": [{"hooks": []}]}})
        write_json(os.path.join(self.repo, ".claude", "settings.json"), {"hooks": {"SubagentStop": [{"hooks": []}]}})
        kura_user = [dict(p, scope="user") if p["id"] == "clover@clover-security" else p for p in self.plugins(more=[
            {"id": "proj@x", "scope": "project", "enabled": True, "installPath": self.other_root},
            {"id": "userproj@x", "scope": "user", "enabled": True, "projectEnabled": True, "installPath": self.other_root},
        ])]

        sources = {e["source"] for e in hook_sources.collect(kura_user, ["clover@clover-security"], self.claude_dir,
                                                              self.repo, [], ("project", "local"))}

        self.assertEqual(sorted(sources), ["kura", "proj@x", "settings:project", "userproj@x"])

    def test_without_user_settings_and_a_plugin_list_user_enabled_plugins_are_left_out(self):
        write_json(os.path.join(self.claude_dir, "plugins", "installed_plugins.json"), {"version": 2, "plugins": {
            "clover@clover-security": [{"scope": "user", "installPath": self.kura_root}],
            "other@x": [{"scope": "user", "installPath": self.other_root}],
        }})
        write_json(os.path.join(self.claude_dir, "settings.json"), {"enabledPlugins": {"other@x": True}})
        # Kura is in no enabledPlugins the run loads: the run's own --settings enables it.

        sources = hook_sources.collect(None, ["clover@clover-security"], self.claude_dir, self.repo, [], ("project", "local"))

        self.assertEqual(sorted({entry["source"] for entry in sources}), ["kura"])

    def test_setting_sources_comes_from_the_environment(self):
        os.environ["SETTING_SOURCES"] = "project,local"
        try:
            self.assertEqual(hook_sources.setting_sources(), ("project", "local"))
        finally:
            del os.environ["SETTING_SOURCES"]
        self.assertEqual(hook_sources.setting_sources(), ("user", "project", "local"))

    def test_unreadable_files_are_skipped(self):
        with open(os.path.join(self.other_root, "hooks", "hooks.json"), "w") as hooks_file:
            hooks_file.write("{not json")

        self.assertEqual(self.collect([self.plugins()[1]]), [])

    def test_main_writes_the_list(self):
        out = os.path.join(self.tmp, "hook-sources.json")
        os.environ["PLUGIN_LIST"] = json.dumps(self.plugins())
        os.environ["MANAGED_FILES"] = ""
        try:
            code = hook_sources.main([out, self.repo, self.claude_dir, "clover@clover-security"])
        finally:
            del os.environ["PLUGIN_LIST"], os.environ["MANAGED_FILES"]

        self.assertEqual(code, 0)
        with open(out) as out_file:
            self.assertEqual(len(json.load(out_file)), 6)


if __name__ == "__main__":
    unittest.main()
