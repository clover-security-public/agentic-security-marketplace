<div align="center">

# 🍀 Clover for Coding Agents

### Ship secure code at agent speed.

Clover silently reviews every plan your AI coding agent makes, surfaces the security requirements it missed, and folds them into the work **before a single line of code is written** — no questions, no detours, no slowdown.

[**📖 Full Setup Guide →**](https://docs.cloversec.io/product-guides/securing-agentic-development/connecting-clover-to-coding-agents)

</div>

---

## Quick start

> **Prerequisites:** A Clover account. Grab your API credentials from **Clover Settings → API Tokens**. You'll need: `server_url`, `auth_url`, `client_id`, and `client_secret`.

### Claude Code

1. **Add the Clover marketplace:**
   ```
   /plugin marketplace add clover-security-public/agentic-security-marketplace
   ```
2. **Install the plugin:**
   ```
   /plugin install clover
   ```
3. **Enter your credentials** when prompted (`server_url`, `auth_url`, `client_id`, `client_secret`).
4. **That's it.** From your next plan onward, Clover reviews automatically — no further action needed.

### Cursor

1. Install the **Clover** plugin from the Cursor plugin marketplace.
2. Provide your Clover API credentials.
3. Start planning — Clover reviews every plan in the background.
4. **Grok Build's Agents window:** setup adds Clover to `~/.cursor/hooks.json`
   automatically. See [Clover in the Agents window](cursor/README.md#agents-window).

### Windows

The plugin ships native Windows executables for x64 and ARM64. Claude Code's
native Windows setup already requires Git for Windows; Cursor users should
install [Git for Windows](https://git-scm.com/download/win) and make sure
`bash.exe` is available on `PATH`.

## What Clover installs

Every hook Clover registers is documented before you install it. After
installing, `claude plugin details clover` prints the resolved component
inventory and its context cost.

[**🔎 What Clover runs, and what leaves your machine →**](USAGE.md)

## Turning off automatic updates

Clover keeps itself current: at the start of each session it checks for a newer
version and installs it. To turn this off for every coding agent and every
Clover plugin at once, set one environment variable:

```bash
export CLOVER_SELF_UPDATE=0
```

`0`, `false`, `off` and `no` all work. With updates off, Clover makes no network
request to check for a new version, and you roll out updates yourself.

Set it wherever the agent gets its environment:

- **A fleet:** through your MDM, in the environment the agents start from.
- **One machine:** in your shell profile, for agents started from a terminal. An
  agent opened from the Dock or Start menu does not read your shell profile, so
  set it in that agent's own settings or through your MDM instead.
- **Claude Code:** also works in the `env` block of Claude Code's managed settings.
- **Devin cloud sessions:** in the manifest entry's `env` block, beside the credentials.

Turning it off stops Clover's own update checks. An agent's own plugin updates,
such as Claude Code's marketplace auto-update, follow that agent's settings, so
Clover moves to a new version only when the agent updates the plugin. A machine
that has already updated itself keeps that version until the plugin catches up.

To turn updates off for one agent only, use its own variable instead:
`CLOVER_CLAUDE_SELF_UPDATE`, `CLOVER_CODEX_SELF_UPDATE`,
`CLOVER_CURSOR_SELF_UPDATE`, `CLOVER_COPILOT_SELF_UPDATE`,
`CLOVER_DEVIN_SELF_UPDATE`, `CLOVER_DROID_SELF_UPDATE` or
`CLOVER_KIRO_SELF_UPDATE`. When both are set, the
agent's own variable wins. The MCP plugins (`clover-for-security-teams`,
`clover-for-developers`) follow the variable of the agent they run in. Codex
installs managed through MDM never update themselves.

---

👉 **For detailed, screenshot-by-screenshot instructions, org-wide rollout, and troubleshooting, see the [Connecting Clover to Coding Agents guide](https://docs.cloversec.io/product-guides/securing-agentic-development/connecting-clover-to-coding-agents).**

---

<div align="center">
<sub>Built by Clover Security · Protect your coding-agent experience.</sub>
</div>
