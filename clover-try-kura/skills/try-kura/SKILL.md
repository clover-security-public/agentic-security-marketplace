---
name: try-kura
description: Shows what the Kura (Clover) plugin adds on the user's own code. With no task given, it runs up to 3 candidate tasks with Kura at once in the background, keeps the one where Kura did the most, runs that task again without Kura, and opens a before/after report; with a task given, it runs that task twice, with Kura first, in the background (or in terminal windows with --interactive). Use only when the user runs /clover-try-kura:try-kura (or /try-kura) or asks to try or compare Kura with and without on a task.
argument-hint: "[JIRA-KEY | task description] [--interactive] (none: the skill picks the task)"
---

# try-kura

Run a task twice, from the same commit (the remote's default branch, `origin/HEAD`, fetched first), in two throwaway git worktrees of the current repo, each on its own local branch: with Kura, and the baseline (without the user's personal setup, Kura not intervening). With no task given (the default), you pick up to 3 candidates yourself, `compete` runs each with Kura at once and keeps the one where Kura did the most, and only that one gets its baseline (4b). `scripts/run-pair.sh` (in this skill's base directory, `$SKILL_DIR` below) does the work; you pick the tasks, drive the steps, and report back.

**How you talk.** Everything you say or write here (chat messages, picker lines, run updates, the final summary, `outcomes.json` text) is plain English and brief:
- Short, everyday words; no jargon; no file or class names unless the user needs them to act.
- One or two sentences per point; no preambles, setup explanations or recaps.

With a task given, both runs go in the background (`prepare --headless`, `claude -p`, up to 30 minutes each) unless the user asks to watch or work in them ("interactive", "in a terminal", or `--interactive` in the arguments; `--headless` there changes nothing; neither flag is part of the task). Then each run is an interactive `claude` session that `run-pair.sh` opens in a new terminal window, in that run's worktree, started with the task prompt in auto permission mode (`--permission-mode auto`; `TRY_KURA_PERMISSION_MODE` overrides it). `git add`, `git commit`, `git push`, `gh` and `git remote` stay denied in auto mode. The user works in it as usual and types `/exit` when the run is done; `run-pair.sh` waits for that, then moves on. You never answer inside those sessions: tell the user what to do at each step. If the output of a background `run` shows `session command (<run>): bash <script>`, no window could open: give the user that command to run in a terminal.

## 1. Preflight

First, in every flow, from the repo root: `bash "$SKILL_DIR/scripts/preflight.sh"` (a second or two; python3 3.9+, `claude`, `git` in a git repository). Any `✗` line: show those lines as they are and stop. All `✓`: go on without a word.
- Both runs start from `origin/HEAD` (after a fetch). Pass `--base <rev>` to `prepare` only if the user asks for a specific base; relay `prepare`'s warning if it has commits no remote has.
- `run-pair.sh` checks the rest (`claude`, `python3`, Kura installed and enabled) and exits with a clear message. Relay it as-is.

Do not explain the setup before the run (hidden CLAUDE.md/AGENTS.md/rules, base commit, excluded user memory). Just start.

## 2. Pick the task

- **Jira key** (`ABC-123`): read the issue through the user's Atlassian/Jira MCP tools if they are already loaded. Source `jira`, key the key. If they are not loaded, or the read fails, say in one line that the ticket could not be read and to run the skill again with the ticket's text instead, and stop: never run other tasks in its place.
- **Free text**: use it. Source `text`.
- **No argument** (the default flow): build up to 3 candidates (below) and run them with `compete` (4b). Do not ask the user to choose.

For a task the user gave, write the final task text (with any ticket details) to a `.txt` file outside the repo, e.g. `${TMPDIR:-/tmp}/try-kura-task-<timestamp>.txt` (never `.md`: Kura reviews every Markdown write in this session as a plan), and pick a short title.

### Suggesting candidates

Never ask the user anything here. Sources are used silently when already connected and skipped silently when not: never search for a tool, start a sign-in or wait for one. Fill 3 slots from the sources in this order, moving to the next only while fewer than 3 usable tasks are found. Within each source, rank by the attack-surface score below and skip what it says to skip.

**Score.** Feature-sized tasks with real attack surface: count how many of these each touches: writes or deletes user- or tenant-owned data; permissions or roles; file upload or download; calls to outside systems (webhooks, OAuth, outbound URLs); secrets or credentials; data crossing tenant or customer lines; a new public or API entry point. Rank by that count; on a tie, a change across several layers (endpoint, service, storage) beats a one-file one. **Skip** read-only listings, renames, copy or text changes, config tweaks, refactors, test- or docs-only work and single small method changes.

1. **Clover first**, only when `developer_clover_agent` or `ask_clover_agent` is already loaded and callable. When none is, or a call fails for sign-in, print once "Suggested: sign in to Clover (/mcp) so try-kura picks tasks from its security requirements." and go to 2. With one, in one conversation (`chat_id` passed back), reads only, never a write: ask which tenant it is signed in to and which Clover applications this repository maps to (give its remote URL and name); with several, use the one holding the most High/Critical requirements, threat-model items and Kura's past Musts for this repo. Say "Using <app> in tenant X." in one line. Ask for those items, keep the ones the code does not show (grep for the rule), and write one realistic feature task per item that touches its area without naming or hinting at the rule. Keep its private target `{"item": "<the rule>", "source": "<where it is recorded>", "priority": "<High|Critical|…>", "why": "<why this task touches it>"}` as `contextTarget`. Source `suggested`. Nothing for this repo: go to 2.
2. **Then Jira or Linear**, only when their MCP tools are already loaded: open tickets for this repository (source `jira`, key the key).
3. **Then the repository itself**, only for the slots still empty: read what it does (README, top-level layout), its recent work (`git log --oneline -50`, never re-doing a merged change) and its open TODOs (`git grep -n -E "TODO|FIXME" -- . ':!*test*' | head -50`), and write realistic tickets from that: a sibling of recent work, a TODO worth a feature, or an ordinary product ticket for what the repo does (source `text` for a sibling or TODO, `suggested` for a written one). Add GitHub issues too, only when `gh auth status >/dev/null 2>&1` succeeds: `gh issue list --state open --limit 100` and siblings of `gh pr list --state all --limit 30` (otherwise skip it without a word).
4. **Take 3** (earlier sources first, each ranked by its score) and do not ask. Write them to a JSON file outside the repo (e.g. `${TMPDIR:-/tmp}/try-kura-candidates-<timestamp>.json`, never `.md`): `[{"title": "<short title>", "source": "<jira|text|suggested>", "key": "<KEY or omit>", "task": "<the full task text>", "contextTarget": {...} or omit}]`. Tell the user in one line per task what will run: `[clover|jira|repo] <title>`. No scores, rationale or predictions.

**Honesty.** Candidates are realistic work a developer here could be assigned. Never write a task to be insecure, plant a flaw, or hint at the control Kura should ask for; never drop security details a ticket already has.

**Operator's own setup.** Both runs start without the user's personal setup: no auto-memory, no personal `CLAUDE.md`, hooks, plugins, skills, agents or commands. Their login, model, provider settings and Kura's own settings still apply. Don't ask about it. Pass `--user-settings` only if the user asks for their own setup in the runs, and `--keep-user-memory` only if they ask to keep their memory.

## 3. Mode

Always **full**: each run plans and implements, about 10–30 minutes per run; nothing is committed (the report reads each worktree against the base). Never offer a plan-only run.

The runs get file tools and read-only `git` commands, and also keep whatever your own Claude Code settings already allow. `git add`, `git commit`, `git push`, `gh` and `git remote` are always denied. Any other tool your settings allow, such as a GitHub MCP server, is not, so the prompt also tells the agent never to push or open a pull request. `prepare` also allows the repository's own build and test commands, detected from the files the base commit tracks (`dotnet build`/`test`, `npm test`/`run`, `pytest`, `go test`, `cargo test`, `make`, …), and prints them as `build tools:`; do not ask about them. If the task needs another command that detection missed (a script under `scripts/`, say), pass it with `--allow-tool "Bash(<command>:*)"` yourself, without asking. Never allow plain `Bash`.

## 4. Prepare (a task the user gave)

Run in the foreground, from the repo root (it takes seconds and starts no agent):

```
"$SKILL_DIR/scripts/run-pair.sh" prepare --task-file <file> --title "<title>" --source <jira|text|suggested> [--key <KEY>] --mode full --fresh-plan [--allow-tool "<spec>"]...
```

Always pass `--fresh-plan`: each run writes its own plan, and the Kura run goes first, then the baseline, as when the skill picks the task. Add `--user-settings` or `--keep-user-memory` only if the user asked for them (step 2). Pass `--headless` unless the user asked for interactive runs (above). Add `--no-tests` when the user runs `/clover-try-kura:try-kura --no-tests` or says "without tests" or "skip tests": pass it to `prepare`, `run` and `compete` (the only commands that take it). Both prompts then say not to run tests and to build at most once. Add `--model <id>` only if the user asks for a specific model. Add `--no-prompt-cache` only if the user asks for it: both runs then skip Anthropic's prompt cache, so neither reuses the other's, at about 2–3× the cost. Read `run dir:`, `strategy:`, `strategy reason:` and `settings:` from the output. `R` below is `"$SKILL_DIR/scripts/run-pair.sh"` and `D` the run dir.

## 4b. Compete (no task given)

Run with the Bash tool and `run_in_background: true`, from the repo root:

```
"$SKILL_DIR/scripts/run-pair.sh" compete --candidates <file> [--allow-tool "<spec>"]...
```

It prepares each task from one base commit (each with its own run dir, worktree and branch, a fresh plan, headless), runs every Kura run at once, measures each (`finish --which with`) and keeps the task where Kura did the most: plan denials first, then Must or High requirements, then threats the plan review checked, then code review threats, then Optional requirements; a run that hit its time limit ranks below an equal one that finished. The other tasks' worktrees and branches are removed; their scores stay in the winner's `selection.json`, and one line in the report's Run details says how many tasks were tried (a second round counts the first one's too), that this is the one where Kura did the most, and what Kura found in the others. The candidates, a second round when the first finds nothing, and the baseline together take 60 minutes at most (`--timeout-min N` changes that total): each candidate gets up to half, and the baseline what is left, which `compete` already set in its run dir. Tell the user in one sentence that up to 3 tasks run with Kura in the background, then one again without it (about an hour at most in all, plus the time to switch Kura off and on if that is needed), and they can keep working here.

**Nothing found.** When the output has a line starting `nothing found:`, there is nothing to compare: run no baseline, never ask the user to switch Kura off, and build no report. The worktrees and branches are already removed. The last line says what to do:
- `try again: <options>`: tell the user in one line that Kura found nothing in these tasks, probably because they don't touch much that is security-sensitive, and that three others are starting; don't ask. For example: "Kura reviewed these tasks and found nothing to add, probably because they don't touch much that is security-sensitive. I'm trying three others." Give that reason only for tasks a `task` line says Kura reviewed; for any other, give its own line's reason (it did not finish, or Kura could not or did not review it). Keep "probably": the cause is not known. Pick up to 3 new candidates by the rules of step 2 (**Honesty** too), none already tried or the same work reworded, preferring realistic work that touches permissions, sign-in, user input, file uploads, webhooks, secrets or customer data where the sources have it: this is about which existing work you choose, never how a task is worded; write them to a new file, and run `compete` again in the background with that file, the same `--allow-tool` and `--no-tests` as before, and `<options>` exactly as printed (the time left, and the tasks already tried, for the report). With no other realistic task, stop as below.
- `stop: <why>`: say plainly that there is no comparison to show, and why for each `task` line (both rounds' are listed), only as that line puts it: Kura found nothing to add in a task only where the line says Kura reviewed it, never where the run did not finish or Kura could not or did not review it. For the tasks Kura reviewed, give the same reason as before the retry: probably they don't touch much that is security-sensitive. Then offer to run a task the user chooses, and suggest one that touches permissions, file uploads or webhooks; never write or reword one to get a finding. A task they give goes through steps 2–4. If Kura could not review any of the tasks, say so and to try again later instead of offering a task. End there.

Otherwise read its output: one `chosen` line and up to two `not chosen` lines (task and what Kura did), then `strategy:`, `settings:` and `run dir:` (the winner, `D`). Say in two lines which task was kept and why, in plain words. Then run the winner's baseline, headless:
- `per-run-settings`: `R run --run-dir D --which without && R finish --run-dir D` in the background.
- `clover-toggle`: follow 5b from step 3, for the baseline only (the Clover page, whose switch is the one question you ask, right before the baseline, or the pause when its tool is already loaded; **Observed** counts as off), then have the user switch it back **On** (or resume the pause) before anything else, then `R finish --run-dir D`. The Kura run already ran: never run it again. If the `per-run-settings` baseline exits with code 4 (the org enforces Kura after all), only the baseline was reset: continue with the `clover-toggle` line on the same run dir.

Then 6.

## 5a. Strategy `per-run-settings`

Kura can be switched off for the baseline run alone, so one call runs the Kura session, then the baseline session (with `--headless`, both at once). Run with the Bash tool and `run_in_background: true`:

```
R run --run-dir D --which both && R finish --run-dir D
```

Tell the user in one sentence that both runs go in the background, up to 30 minutes each, and they can keep working here. With interactive runs, say instead: a window opens with Kura; work there and type `/exit` when done; then a second window opens without Kura; `/exit` it too and the report opens.

If it exits with code 4, Kura was still loaded in the baseline (the org enforces it after all): the script stopped the baseline within seconds and switched the run dir to `clover-toggle`. Tell the user and continue with 5b on the same run dir: from step 3 when the output says the Kura run is kept, else from step 1.

**Clover must answer Kura.** Kura fails open, so a Kura run while Clover does not answer goes unreviewed and would look like a review that found nothing. Before any Kura run, `run` asks Kura's own binary whether Clover answers (retrying for about a minute) and exits with code 5, starting and resetting nothing, if it still does not: tell the user in one line that Clover is not answering Kura right now and to run the skill again in a few minutes, and stop. If `run` prints `kura review not valid:` after the Kura run, tell the user right away that the Kura run is not valid (Kura could not review: Clover did not answer) and offer to rerun only the Kura side: `R run --run-dir D --which with && R finish --run-dir D`.

## 5b. Strategy `clover-toggle`

The organization enforces Kura through managed settings, so it cannot be switched off for one run. The runs go one after the other, Kura first: the Kura run, then Kura's review switched off for this developer while the baseline runs, then switched back on. It takes about twice as long: about 20–60 min.

Switching Kura off on its Clover page is the normal path. The one exception is a shortcut: if `pause_kura_review` is already loaded in this session (never search for it or start a sign-in), use the pause below instead; if any pause call fails, go to the page without a word about why. Never mention another plugin.

**Clover page (normal path).**
1. Run the Kura run in the background (`run_in_background: true`): `R run --run-dir D --which with`. It first checks that Clover answers Kura (exit 5: as in "Clover must answer Kura"). Tell the user it runs in the background, up to 30 minutes, and they can keep working (interactive: the Kura session opens in a new terminal window; work with Claude there and type `/exit` when it is done).
2. When it ends, if it printed `kura review not valid:`, tell the user right away that the Kura run is not valid (Kura could not review: Clover did not answer) and offer to rerun it (`R run --run-dir D --which with`) before anything is switched off. Never ask to switch Kura off for an invalid Kura run.
3. Do not ask whether to proceed: run `R open-settings --run-dir D --to off` at once. It opens Kura's on/off page in the user's system browser (Chrome if installed) and prints its URL (`unknown`: it names the page in Clover instead). In the same message, give its URL, ask the user to set **When to intervene** to **Off** and to tell you when it is, and add one line: this setting may apply to their whole Clover organization, so keep the window short. That confirmation is the only question.
4. Run the baseline in the background: `R run --run-dir D --which without`. Tell the user it runs in the background, up to 30 minutes (interactive: the baseline session opens in a new terminal window; `/exit` it when done).
5. When it ends, whatever the result, run `R open-settings --run-dir D --to on` and ask them to set it back **On** and confirm before anything else.
6. Then `R finish --run-dir D`: the report opens.

Never open this page yourself with a browser tool (the built-in browser pane or Claude in Chrome): the script opens it, and you only tell the user what to switch.

**Pause (shortcut, only when `pause_kura_review` is already loaded).** `pause_kura_review` (`minutes`, 1–60), `resume_kura_review` and `get_kura_review_pause` act only on the developer's own Clover login, expire on their own after at most 60 minutes, and Claude Code asks the developer before each call.
1. Run the Kura run and check it, as in page steps 1–2.
2. Say in one sentence that Kura's review will be paused only for them, for at most 60 minutes, and that their prompts are still logged.
3. Call `pause_kura_review` with `minutes: 60`. Show the `email` and `paused_until` it returns. If `email` matches neither their Claude Code account email nor `git config user.email`, the pause may not reach Kura's hooks: call `resume_kura_review`, then switch Kura off on the Clover page (page steps 3–6) instead.
4. Run the baseline as in page step 4. If it is still running when 45 minutes have passed since the pause and you are in a turn, call `pause_kura_review` with `minutes: 60` again.
5. When it ends, whatever the result, call `resume_kura_review` before anything else.
6. Then `R finish --run-dir D`: the report opens.

**Safety: never leave Kura off.** From the switch Off (or the pause) until the user confirms **When to intervene** is back **On** (or `resume_kura_review` succeeds), every way this skill stops — the baseline fails or times out, a command errors, the user aborts, changes the subject or asks to stop — must first ask the user to switch it back On and wait for their confirmation (or call `resume_kura_review`). Do not end your turn with Kura still paused or Off without that. If `resume_kura_review` fails, say the pause still expires on its own at `paused_until`. If the user will not switch the setting back On, say plainly that Kura is not protecting their organization until it is.

## 6. When it finishes

Read the output of `finish`: `run dir`, `report`, both worktrees and `settings`.
- **Non-zero exit**: show the error. Exit code 3 means the comparison is invalid (Kura loaded in a baseline it should have been off for, or missing from the Kura run). Do not retry on your own.
- **Success**: read `<run dir>/meta.json` and skim both transcripts (`without.jsonl`, `with.jsonl`), plan files (`plans/without/`, `plans/with/`) and diffs. In two or three sentences, give the threats Kura found and what differs in the output: what it asked for, plans it denied, and what the with-Kura code does that the code without Kura does not. When `runs.without.timedOut` is true, say that the run without Kura did not finish, and never call something missing from its code a miss or a gain from Kura. Never mention time, cost, turns or tokens otherwise. Name both worktrees (each run's changes are left uncommitted there). The report opens in the browser through `finish` or `open-report` (below): never open it yourself. Say it opened only when the command printed `report opened: yes`; otherwise (`Open the report: <path>`, or nothing) give the path for the user to open.
- **What Kura knew**: `finish` fetches it itself (`kura_considered.py fetch`: what Clover's reviews raised in each run's session, with the Kura plugin's own credentials) and prints one `what kura knew:` line. On `skipped`, the run and the report still finish: the report shows one grey line that Kura's review details could not be loaded, with the reason. Say that in one line, never that Kura found none. Never stop, retry or ask the user about it. Whenever `finish` prints `report opened: no`, write `<run dir>/outcomes.json` following `$SKILL_DIR/references/writing-outcomes.md`: `{"risks": ["..."], "planRisks": [...], "requirements": [...], "codeReview": [...]}`. One `planRisks` entry per threat the Kura run's plan review found (`threat`: its title as Clover gave it, in `kura-considered.with.json`), with `title` and `plain`. One `requirements` entry for **every** requirement the report lists (its `requirement` is the name or text the report shows), each with `title` (3–7 plain words) and `plain` (one sentence: what could go wrong, what Kura asked); a Required or High/Critical one also gets both sides judged from `without.diff` and `with.diff`: `"without": {"handled": false, "plain": "<one sentence>", "evidence": [{"plain": "<what the code does>", "file": "<path>", "line": <n or null>}]}, "with": {...}`. Write `handled: true` only with a line that shows it; at most 3 evidence points per side; when the Kura run's code does the same as the baseline's, give it the same points. One `codeReview` entry per threat the Kura run's code review raised (`threat`: its title as the report shows it): `title`, `plain`, `outcome` (`fixed` / `already_safe` / `not_fixed`), `safeBecause` (already safe: one sentence on what in the code keeps it out) and `withoutHandled` (true when `without.diff` guards against it too). Then run `python3 "$SKILL_DIR/scripts/build_report.py" check-outcomes D` and reword every line it lists until it prints `outcomes check: ok` (`open-report --skip-check` only if a word cannot be avoided). Then, and also when there is nothing to judge or you cannot judge it, run `R open-report --run-dir D`: it rebuilds the report and opens it, every time it is run. Say it opened only when it printed `report opened: yes`; otherwise give its path for the user to open. Requirement files saved by hand can be passed with `--considered-without FILE --considered-with FILE` (and `--outcomes FILE`).
- In `clover-toggle`, if the report warns that Kura intervened in the baseline, the pause did not apply (a different email, or it lapsed) or enforcement was not Off during it, and the comparison is not valid: say so in one line and that running the skill again redoes it.

## 7. Clean up

Ask nothing. End with one line: both worktrees are left for them to look at, and saying "clean up try-kura" removes them. When they say so, run `"$SKILL_DIR/scripts/cleanup.sh" <run dir>`: it removes both worktrees and their local branches (`try-kura/<run id>/without` and `/with`, never pushed); the diffs stay in the run dir. Never remove the skill itself: it belongs to the plugin.
