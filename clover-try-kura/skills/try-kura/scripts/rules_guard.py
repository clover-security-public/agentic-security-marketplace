#!/usr/bin/env python3
"""PreToolUse hook for the try-kura runs: keeps the repository's agent rule
files out of the run. prepare deletes them from both worktrees (skip-worktree,
so no diff shows it), but they are still in git history and in the user's own
checkout. This denies the tool calls that would read them there:

- a file tool (Read, Write, Edit, Grep, Glob, ...) whose path names a hidden
  file (CLAUDE.md, CLAUDE.local.md, AGENTS.md, .claude/ other than its
  settings, and the run's private kura-target.json), or points into the
  user's own checkout (argv[1]);
- a Bash command that names one of those, or runs a git command that can print
  file contents from history without a path that rules them out (git log -p,
  git show <commit>, git diff <rev>, git grep, git cat-file -p, git archive,
  ...), or that could bring the files back (git worktree, clone,
  sparse-checkout, update-index, read-tree, checkout-index).

git log, git show --stat, git show <rev>:<path>, git show <rev> -- <paths>,
git diff, git diff HEAD, git diff <rev> -- <paths> and git grep ... -- <paths>
go through. A shell can always find another way: this closes the ways an agent
reaches for, not a sandbox.

    rules_guard.py <user's checkout>     (the hook payload on stdin)

Prints a PreToolUse deny, or nothing: never "allow", which would skip the
user's own permission prompt. Bad input prints nothing.
"""
import json
import os
import re
import shlex
import sys

# A hidden file or directory, as a whole path component anywhere in a string
# (docs/using-claude.md is not CLAUDE.md). `.claude` itself is hidden except its
# settings files, so a glob or tree listing over .claude is too.
_START = r"(?:^|(?<=[\\/\s'\"`:=,;(|&<>*{]))"
HIDDEN = re.compile(
    r"(?i)" + _START + r"(?:(?:claude(?:\.local)?|agents)\.md(?![\w.-])"
    r"|\.claude(?![\\/]settings[\w.-]*\.json)(?=$|[\\/\s'\":*?\[{])"
    # The Clover context item the task targets (prepare --context-target), in the run dir above both worktrees.
    r"|kura-target\.json(?![\w.-])"
    # Clover's requirement rows for both sessions (build_report.py --considered-*), saved in the run dir after the runs.
    r"|kura-considered\.with(?:out)?\.json(?![\w.-]))")

REASON = ("try-kura runs without the repository's agent rule files (CLAUDE.md, AGENTS.md, .claude/rules, "
          "skills and agents), as most repositories have none: do not read them, from the working tree, "
          "git history or another checkout.")
GIT_REASON = (REASON + " This git command can print files from history without a path that leaves them out: "
              "name the paths you need after `--` (e.g. `git show <rev> -- src/`, `git diff <rev> -- src/`), "
              "use `<rev>:<path>`, or use --stat / --name-only.")

# Fields of the file tools that hold a path or glob; free text (content, a Grep
# pattern, a todo) may mention a rule file without reading it.
PATH_FIELDS = {
    "Read": ("file_path",), "Write": ("file_path",), "Edit": ("file_path",), "MultiEdit": ("file_path",),
    "NotebookEdit": ("notebook_path",), "NotebookRead": ("notebook_path",), "Grep": ("path", "glob"),
    "Glob": ("pattern", "path"), "LS": ("path",),
}
FREE_TEXT_TOOLS = {"TodoWrite", "Task", "Agent", "ExitPlanMode", "AskUserQuestion", "WebSearch", "WebFetch"}

GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
# Bring hidden files back, or copy the repository somewhere they are not hidden.
GIT_DENIED = {"worktree", "clone", "sparse-checkout", "update-index", "read-tree", "checkout-index",
              "archive", "fast-export", "bundle", "format-patch", "cat-file"}
PATCH_FLAGS = re.compile(r"^(-p|-u|--patch|--patch-with-stat|--patch-with-raw|-U\d*|--unified(=\d+)?|--full-diff|"
                         r"--cc|-c|-m|--word-diff.*|--color-words.*|--raw)$")
NO_PATCH_FLAGS = {"-s", "--no-patch", "--stat", "--shortstat", "--numstat", "--name-only", "--name-status",
                  "--summary", "--dirstat", "--compact-summary"}
UNRESTRICTED_PATHS = {".", "./", ":/", ":", "*", "**"}


def _spellings(toplevel):
    """The checkout's path as a tool may write it: as given, resolved, and without macOS's /private."""
    tops = set()
    for top in (toplevel, os.path.realpath(toplevel)):
        top = top.rstrip("/")
        if top:
            tops.add(top)
            if top.startswith("/private/"):
                tops.add(top[len("/private"):])
            elif top.startswith(("/var/", "/tmp/", "/etc/")):
                tops.add("/private" + top)
    return tops


def _names_checkout(text, toplevel):
    for top in _spellings(toplevel) if toplevel else ():
        i = text.find(top)
        while i >= 0:
            end = i + len(top)
            if end == len(text) or text[end] in "/\\ '\"\t\n;:)":
                return True
            i = text.find(top, end)
    return False


def _hidden(text, toplevel):
    return bool(HIDDEN.search(text)) or _names_checkout(text, toplevel)


def _path_hidden(value, toplevel):
    """A file tool's path: by its text, and (it may go through a symlink) by where it resolves."""
    if _hidden(value, toplevel):
        return True
    if toplevel and not any(c in value for c in "*?[{"):
        try:
            return _names_checkout(os.path.realpath(value), toplevel)
        except (OSError, ValueError):
            return False
    return False


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _split_commands(command):
    """The simple commands of a shell line, as token lists (None when it does not parse)."""
    lexer = shlex.shlex(command.replace("`", " ; "), posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    commands, current = [], []
    for token in tokens:
        if token and all(c in ";&|()<>" for c in token):
            if current:
                commands.append(current)
            current = []
        else:
            current.append(token.lstrip("$") if token.startswith("$") and len(token) > 1 else token)
    if current:
        commands.append(current)
    return commands


def _split_pathspec(args):
    if "--" in args:
        i = args.index("--")
        return args[:i], args[i + 1:], True
    return args, [], False


def _restricted(paths):
    return bool(paths) and not any(p in UNRESTRICTED_PATHS or p.startswith(":(") or p.startswith(":!")
                                   or p.startswith(":^") for p in paths)


def _git_denied(args):
    """args after `git`: True when the git command can print hidden content."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in GIT_GLOBAL_WITH_VALUE:
            i += 1
        i += 1
    if i >= len(args):
        return False
    sub, rest = args[i], args[i + 1:]
    if sub in GIT_DENIED:
        if sub == "cat-file":
            return not any(a in ("-t", "-s", "-e") for a in rest)
        return True
    opts = [a for a in rest if a.startswith("-") and a != "--"]
    before, paths, has_dashdash = _split_pathspec(rest)
    positional = [a for a in before if not a.startswith("-")]
    patch = any(PATCH_FLAGS.match(a) for a in opts)
    no_patch = any(a in NO_PATCH_FLAGS or a.startswith("--stat=") or a.startswith("--dirstat=") for a in opts)
    if sub in ("log", "whatchanged", "reflog", "shortlog"):
        return patch and not _restricted(paths)
    if sub == "stash":
        return bool(positional) and positional[0] == "show" and patch
    if sub == "show":
        if has_dashdash:
            return not _restricted(paths)
        if positional and all(":" in a and a.split(":", 1)[1] for a in positional):
            return False  # <rev>:<path>: the path itself was checked
        return patch or not no_patch
    if sub == "diff":
        if has_dashdash and _restricted(paths):
            return False
        if no_patch and not patch:
            return False
        # The worktree against HEAD (the base: runs never commit): hidden files are skip-worktree, so unchanged.
        return any(a not in ("HEAD", "@") for a in positional)
    if sub == "grep":
        return not (has_dashdash and _restricted(paths))
    return False


def _bash_denied(command, toplevel, depth=0):
    if _hidden(command, toplevel):
        return REASON
    commands = _split_commands(command)
    if commands is None:
        return GIT_REASON if re.search(r"\bgit\b", command) else None
    for tokens in commands:
        for j, token in enumerate(tokens):
            if os.path.basename(token) == "git" and _git_denied(tokens[j + 1:]):
                return GIT_REASON
            # A quoted command line (bash -c '...', eval "...") is checked as one.
            if depth < 3 and re.search(r"\s", token) and re.search(r"\bgit\b", token):
                reason = _bash_denied(token, toplevel, depth + 1)
                if reason:
                    return reason
    return None


def check(tool_name, tool_input, toplevel):
    """The reason to deny the call, or None."""
    if not isinstance(tool_input, dict) or tool_name in FREE_TEXT_TOOLS:
        return None
    if tool_name == "Bash":
        command = tool_input.get("command")
        return _bash_denied(command, toplevel) if isinstance(command, str) else None
    fields = PATH_FIELDS.get(tool_name)
    values = [tool_input.get(f) for f in fields] if fields else list(_strings(tool_input))
    if any(isinstance(v, str) and _path_hidden(v, toplevel) for v in values):
        return REASON
    return None


def main():
    toplevel = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        payload = json.load(sys.stdin)
        reason = check(payload.get("tool_name"), payload.get("tool_input"), toplevel)
    except Exception:
        return
    if reason:
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                          "permissionDecisionReason": reason}}, sys.stdout)


if __name__ == "__main__":
    main()
