#!/usr/bin/env python3
"""The user's own memory files, for each try-kura run's claudeMdExcludes.

    user_memory.py <claude config dir> [<home>]

Prints a JSON list: <config dir>/CLAUDE.md (and its target, if it is a
symlink), every file it @-imports, recursively, and <config dir>/rules/**.
Claude Code then loads none of them in the runs, so the operator's personal
rules ("run a review after every change") do not shape the baseline. The files
themselves are only read, never changed. User settings, plugins and permissions
are unaffected.
"""
import json
import os
import re
import sys

# An @-import: @ at the start of a word, then a path (an email's @ follows a word character).
IMPORT = re.compile(r"(?<![\w@])@((?:~/|/|\.{1,2}/|[\w.-]+/)?[^\s`'\"()<>]+)")
MAX_DEPTH = 5  # Claude Code follows imports five levels deep


def _imports(path, home):
    try:
        with open(path, encoding="utf-8", errors="replace") as memory:
            text = memory.read()
    except OSError:
        return []
    text = re.sub(r"```.*?```", "", text, flags=re.S)  # imports inside code blocks are not followed
    text = re.sub(r"`[^`\n]*`", "", text)
    found = []
    for target in IMPORT.findall(text):
        target = target.rstrip(".,;:")
        if target.startswith("~/"):
            target = os.path.join(home, target[2:])
        elif not os.path.isabs(target):
            target = os.path.join(os.path.dirname(path), target)
        found.append(os.path.normpath(target))
    return found


def _add(items, path):
    for value in (path, os.path.realpath(path)):
        if value not in items:
            items.append(value)


def excludes(config_dir, home=None):
    home = home or os.path.expanduser("~")
    memory = os.path.join(config_dir, "CLAUDE.md")
    found = []
    _add(found, memory)
    queue, seen = [(memory, 0)], set()
    while queue:
        path, depth = queue.pop(0)
        real = os.path.realpath(path)
        if real in seen or depth >= MAX_DEPTH:
            continue
        seen.add(real)
        for target in _imports(path, home):
            _add(found, target)
            queue.append((target, depth + 1))
    found.append(os.path.join(config_dir, "rules", "**"))
    return found


def main(argv):
    if not argv:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    print(json.dumps(excludes(argv[0], argv[1] if len(argv) > 1 else None)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
