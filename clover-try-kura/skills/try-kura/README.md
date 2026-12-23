# try-kura

A Claude Code skill, the `clover-try-kura` plugin, that shows what Kura (Clover's Claude Code plugin) adds to your existing setup on your own code. `/clover-try-kura:try-kura` runs one development task twice from the same commit (your remote's default branch, `origin/HEAD`, fetched first, so Kura's code review sees only the run's own changes), each in its own git worktree on its own local branch (`try-kura/<run id>/without` or `/with`, never pushed): a baseline without Kura intervening, and the same with Kura; neither loads your personal setup (see below). Each run is a normal interactive Claude Code session that opens in its own terminal window (Terminal or iTerm on macOS) in auto permission mode (set `TRY_KURA_PERMISSION_MODE` to start it in another mode), so you experience it as you would your own work: you watch it, answer it, steer it, and type `/exit` when it is done. The baseline session comes first; when you end it, the Kura session opens, started from the baseline's plan. When both are done, the skill opens a local before/after report. If no terminal window can be opened, the skill gives you the command to run in one. A new window starts from your login shell's environment: the provider settings Claude Code uses (Bedrock, Vertex, base URL, region) are carried into it, but an API key or token set only in the current shell is not (it is never written to disk), so set it in your shell profile or use `--headless`. Pass `--headless` to `prepare` to run both in the background with `claude -p` instead. Pass `--no-tests` (`/clover-try-kura:try-kura --no-tests`, or say "skip tests") to tell both runs not to run tests and to build at most once (`prepare`, `run` and `compete` take it); builds and tests take much of each run's time.

## Requirements

- Claude Code, signed in, with the Kura plugin (`clover`) installed and enabled
- macOS or Linux with `bash`, `git` and `python3`
- A git repository with at least one commit

## Install

Install or update the `clover-try-kura` plugin from the Clover marketplace (`/plugin`, or `claude plugin install clover-try-kura@<Clover marketplace>`), then start a new Claude Code session in your repository.

## Use

```
/clover-try-kura:try-kura                 # picks the task itself (see below)
/clover-try-kura:try-kura ABC-123         # a Jira ticket (read through your connected Jira MCP)
/clover-try-kura:try-kura add password reset by email
```

Without an argument, the skill picks up to 3 tasks itself, without asking, runs each with Kura at once in the background (from one base commit), keeps the one where Kura did the most (plan denials, then Must or High requirements, then threats checked), runs only that one again without Kura, and removes the others' worktrees. All of it takes an hour at most, plus the time to switch Kura off and on where that is needed: each task gets up to half an hour with Kura, and the run without Kura gets what is left. If that run is cut off, the report says it did not finish and does not count what is missing from its code. If Kura finds nothing in any of the tasks, the skill tries up to 3 others once, within the same hour (not when under 10 minutes are left, or when Kura could not review any of them). It says why: the tasks it picked were probably not security-sensitive enough, so the second round prefers work that touches permissions, sign-in, uploads, webhooks, secrets or customer data. If those find nothing either, it stops without a comparison: it says what happened with each task, removes their worktrees, and offers to run a task you choose. The report's Run details then say how many tasks were tried, that this is the one where Kura did the most, and what Kura found in the others. The tasks come first from Clover context when it is already connected (your application's High/Critical security requirements, design decisions and threat model that the code does not show, recorded privately so the report can show what Kura knew), then from Jira or Linear tickets when connected, and only then from the repository itself (what it does, recent work, open TODOs, and GitHub issues when signed in), each ranked by how much security-relevant surface it touches. Nothing asks you to sign in. Candidates are realistic work, never written to be insecure.

Both runs start without your personal setup, so it does not shape either side: no auto-memory, no personal `~/.claude/CLAUDE.md`, and none of your user settings' hooks, plugins, skills, agents or commands (your files are not touched). Your login, model, provider settings and Kura's own settings still apply, and so does anything your organization manages; a secret or credential helper set only in your user settings is not carried (the skill says which), so use `--user-settings` if you sign in that way. Ask for your own setup (`--user-settings`) or memory (`--keep-user-memory`) to keep them.

Before the Kura run, the skill checks that Clover answers Kura (Kura's own install check, which logs one check prompt) and does not start the run while Clover is down; if Kura still could not review during the run, the report says the comparison is not valid.

Each run plans and implements, without committing (about 10–30 min per run, plus however long you spend in the session). Pass `--base <rev>` to `prepare` to start from another commit; if it has commits no remote has, Kura's code review sees those too and may fail open on a large diff, and the skill warns you.

How the baseline turns Kura off depends on how Kura is enabled:
- **Enabled from your own or the project's settings**: Kura is switched off for the baseline run alone. The runs go one after the other (see below).
- **Enforced by your organization** (managed settings): a single run cannot turn it off. The skill opens Kura's on/off page in Clover in your own browser (Chrome if installed) and asks you to set **When to intervene** to **Off** for the baseline, then back **On** for the Kura run; it always asks you to switch it back On before it ends. If Clover's developer tools that can pause Kura for you alone are already loaded in your session, it uses them instead (at most 60 minutes, resumed right after the baseline; Claude Code asks before each call). The runs go one after the other, so it takes about twice as long.

The Kura run starts from the baseline's original plan (the first version it wrote, even if it edited it later): it writes that plan unchanged, and revises it only where Kura asks. The report shows that original on the baseline side, and on the Kura side Kura's verdict and what Kura changed after it pushed back. Pass `--fresh-plan` to `prepare` to let each run write its own plan instead (the runs can then go in parallel).

Both runs see the repository's code but none of its agent instruction files, as in most repositories: they go without the repo's CLAUDE.md, AGENTS.md and `.claude/rules`, `skills` and `agents` (settings stay). The hidden files show in no diff, and a hook in each run denies tool calls that would read them another way, such as from git history.

What the runs leave behind:
- Local branches only: each run's changes stay uncommitted in its worktree, on a branch of its own that is never pushed, and its diff against the base (staged, unstaged and new files) is saved in the run dir
- Two worktrees and the run data (both sessions' transcripts, diffs, both runs' plans, each run's lines of Kura's log, the report) under `$TMPDIR/try-kura/<timestamp>/`

The report opens with a top row: the result of both runs, the threats Kura found and its suggestions. Below it come what Kura did and what it changed. The report also lists anything you wrote during a session. The collapsed Run details hold how the task was chosen (when the skill picked it), the task both runs received, Kura's full messages, both plans and both code changes. The report shows no time, cost, turns or tokens. To keep either run from reusing the other's prompt cache, ask for prompt caching off (`--no-prompt-cache`, or `TRY_KURA_NO_PROMPT_CACHE=1`): both runs then cost about 2–3× more.

`git add`, `git commit`, `git push`, `gh` and `git remote` are always denied in the runs, whatever your settings allow, and the prompt tells the agent never to push or open a pull request. Other tools your settings allow, such as a GitHub MCP server, are not denied. The agent gets file tools and read-only `git` commands, plus any test command you allow, and also keeps whatever your own Claude Code settings already allow. Each run writes its plan to `.try-kura/plans/` in its own worktree, which is git-ignored and left out of the diff.

When a run finishes, try-kura sends Clover a short summary of it, using Kura's credentials: the result numbers (each run's time, cost and files changed, and the counts of risks, required items and suggestions Kura raised), how the task was picked, whether the run was valid and why not, the try-kura and Kura versions, the run ID, and your email and the Kura run's session ID. It never sends code, diffs, the report, file paths, task text or titles. Set TRY_KURA_NO_RESULT_EVENT=1 to turn this off.

## Remove

1. Remove a run's worktrees and its two local branches (`try-kura/<run id>/without` and `/with`, never pushed): ask Claude to clean up the try-kura run, or run `scripts/cleanup.sh <run dir>` from this skill's folder in the installed plugin. (`--delete-branches` also removes the `try-kura/*` branches of runs made by older versions.)
2. Remove the skill: disable or uninstall the `clover-try-kura` plugin (`/plugin`).
