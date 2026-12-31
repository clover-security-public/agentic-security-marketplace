# Clover for Factory Droid

## Installation

```bash
droid plugin marketplace add https://github.com/clover-security-public/agentic-security-marketplace
droid plugin install clover@agentic-security-marketplace
```

Droid names a marketplace after the repository it was added from, so the plugin
is `clover@agentic-security-marketplace`, not `clover@clover-security`.

Droid has no prompt for plugin options, so credentials come from one of:

- **The environment Droid starts in**: `CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID`
  and `CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET` (plus `_SERVER_URL` /
  `_AUTH_URL` for a non-default tenant). This is the one fleet tooling should
  use.
- **`configure.sh`** on macOS and Linux, which writes `env.sh` (mode `0600`) into
  the plugin's data directory. That directory's name ends in a hash, so the
  first session without credentials prints the exact command, data directory
  included:

  ```bash
  bash <plugin tree>/droid/scripts/configure.sh <plugin data dir>
  ```

## How it works

Droid reads `.factory-plugin/plugin.json` and `.factory-plugin/marketplace.json`
ahead of the `.claude-plugin/` pair, so a Droid install runs
`droid/hooks/hooks.json` and never the Claude hooks, whose tool names Droid's
do not match. The empty `hooks/hooks.json` at the tree's root keeps Droid from
also loading the root `hooks.json`, which is Devin's.

| Event | Matcher | Subcommand | Does |
| --- | --- | --- | --- |
| `SessionStart` | | `droid-setup` | Shows the user the setup command when credentials are missing, and tells the model |
| `SessionStart` | | `droid-session-baseline` | Records the branch diff the session starts from, so only its own changes are reviewed |
| `SessionStart` | | `droid-check-update` | Starts `droid plugin update` for this plugin in the background when the channel has a newer version (at most every 6 hours; `CLOVER_SELF_UPDATE=0` or `CLOVER_DROID_SELF_UPDATE=0` turns it off) |
| `UserPromptSubmit` | | `droid-log-prompt` | Queues the prompt for a detached sender (`droid-send-prompt`) and returns at once |
| `PreToolUse` | `ExitSpecMode` | `droid-review-plan` | Reviews the spec; denies with Clover's requirements until it passes |
| `PreToolUse` | `Create\|Edit\|ApplyPatch` | `droid-should-review-plan` | Reviews a Markdown plan written into the workspace |
| `PreToolUse` | `Execute` | `droid-snapshot-working-tree` | Fingerprints the working tree before a command |
| `PostToolUse` | `^(Create\|Edit\|ApplyPatch\|Execute\|.*create_(pull\|merge)_request)$` | `droid-mark-session-edit` | Records that the session edited code; for a push or a new pull request, starts a detached branch report (`droid-log-git-state`) |
| `Stop` | | `droid-stop-implementation-review` | Reviews the session's code changes; when requirements are unmet, keeps Droid working on them (at most 3 times in a row per turn) |

Every hook returns `suppressOutput`, so Droid's terminal does not list its command
and raw JSON. A rejected plan still shows its reason.

`scripts/run-hook.sh` deploys the bundled binary into the data directory after
verifying it against `bin/checksums.sha256`, then runs it. It ends in exit 0 on
every path, because Droid blocks an event on exit 2 and shows a hook error on
any other failure.

## Not covered yet

- A command that fails or is cancelled: Droid runs no `PostToolUse` for it, so
  files it changed are reviewed with the session's next edit.
- A `Task` subagent's edits are reviewed once the session that launched it
  edits.
- Windows: Droid runs plugin hooks in Git Bash when it is installed, which the
  launcher supports but has not been validated live. Without Git Bash (cmd.exe)
  the hooks do not run.
