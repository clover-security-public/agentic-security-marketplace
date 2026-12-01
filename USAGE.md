# What Clover runs

What each plugin in the `clover-security` marketplace installs, what its hooks
do, and what leaves your machine. `claude plugin details <plugin>` prints the
resolved inventory once a plugin is installed.

---

## `clover`

Reviews implementation plans for missing security requirements before code is
written.

| Event | Matcher | What we do | `async` |
| :-- | :-- | :-- | :-- |
| `SessionStart` | — | Set the plugin up on this machine, checksum-verified (10 s) | `false` |
| `SessionStart` | — | Check for a newer plugin version and install it, giving up after 6 s (30 s) | `true` |
| `SessionStart` | — | Pin the branch diff the session starts from (15 s) | `false` |
| `PreToolUse` | `ExitPlanMode` | Review the plan; return any missing security requirements | `false` |
| `PreToolUse` | `Edit\|Write\|MultiEdit` | For `.md` writes, check whether the file is a plan worth reviewing | `false` |
| `UserPromptSubmit` | — | Enrich the session's security context with the prompt | `true` |
| `Stop` | — | Submit the branch diff when new, wait up to 90 s, and return finished requirements to Claude as context (120 s; fails open) | `false` |

**What leaves your machine:** the plan text, the content of `.md` files the
agent writes, your prompts, your branch's diff against its base (when a turn
ends with new changes), and the repository, branch, and developer identity
they belong to — sent to the Clover tenant you configure at install, and
nowhere else. GitHub is contacted only for update checks.

**Fail-open:** if anything goes wrong — no network, bad credentials, a crash —
the hook steps aside and your session carries on unaffected.

---

## `clover-for-security-teams` · `clover-for-developers`

| Component | `clover-for-security-teams` | `clover-for-developers` |
| :-- | :-- | :-- |
| `SessionStart` hook | Check for a newer version, at most once a day (`async`); off with `CLOVER_SELF_UPDATE=0`, or the agent's own `CLOVER_CLAUDE_SELF_UPDATE=0` / `CLOVER_CODEX_SELF_UPDATE=0` ([details](README.md#turning-off-automatic-updates)) | Same |
| Skill | `ask-clover` — security reviews, threats, required controls | `ask-clover-developer` — review the change you are working on, read back your reviews |
| MCP server | HTTP, at your Clover environment | HTTP, at your Clover environment |

The MCP endpoint defaults to `https://streaming.cloversec.io` and is
overridable at install for self-hosted tenants. In Codex the hook runs only
once you trust it, and a self-hosted endpoint is set in `~/.codex/config.toml`
instead (see [codex/README.md](codex/README.md#clover-mcp-plugins)).
