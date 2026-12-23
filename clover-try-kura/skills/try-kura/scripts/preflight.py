#!/usr/bin/env python3
"""The skill's first step: can this machine run try-kura at all? A second or two.

    preflight.py

One line per check ("✓ ..." or "✗ <reason> → <fix>"); exit 1 when any fails, so nothing starts:
  python3   3.9 or newer (preflight.sh has already checked that python3 runs at all);
  claude    on PATH;
  git       on PATH, and the current directory is in a git repository.
"""
import shutil
import subprocess
import sys

MIN_PYTHON = (3, 9)


def check_python(version=None):
    version = tuple(version or sys.version_info[:3])
    shown = ".".join(str(part) for part in version[:3])
    if version[:2] < MIN_PYTHON:
        return False, "python3 %s is too old → install Python 3.9 or newer" % shown
    return True, "python3 %s" % shown


def check_claude():
    if not shutil.which("claude"):
        return False, "claude not found \u2192 install Claude Code and make sure `claude` is on PATH"
    return True, "claude"


def check_git(cwd=None):
    if not shutil.which("git"):
        return False, "git not found \u2192 install git"
    try:
        inside = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=5).stdout.strip() == b"true"
    except (OSError, subprocess.TimeoutExpired):
        inside = False
    if not inside:
        return False, "not a git repository \u2192 cd into the repository you want to try Kura on"
    return True, "git, in a git repository"


def main():
    results = [check_python(), check_claude(), check_git()]
    for ok, line in results:
        print(("\u2713 " if ok else "\u2717 ") + line)
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
