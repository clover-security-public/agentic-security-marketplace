# Kura for Claude, by Clover Security

Kura equips coding agents with precise security context so they can securely
plan, implement, and test every change. When Claude finishes a plan, Kura
reviews it and hands back the security requirements it is missing, before any
code is written. When Claude finishes a change, Kura does the same for the code.

Kura needs a Clover account. Without credentials it reviews nothing and never
blocks Claude.

## Set up

Install Kura from Claude's plugin directory and enter your credentials when
asked: the server URL, the auth URL, the client ID and the client secret, all
from **Clover Settings > API Tokens**. From your next plan onward Kura reviews
by itself.

Already installed Kura from Clover's own marketplace
(`clover@clover-security`)? Keep that one. Installing both runs every review
twice.

## What it runs

| Event | What Kura does |
| --- | --- |
| Session start | Downloads its program in the background the first time and after an update, and notes the branch's state |
| Prompt submitted | Sends the prompt to your Clover tenant, in the background |
| Leaving plan mode | Reviews the plan; asks for a revision while security requirements are missing |
| Writing or editing a file | Sends Markdown files Claude writes for review if they are plans; ignores other files |
| Shell command or pull request | On a push or a new pull request, reports the branch; also notes whether a command changed your code |
| Filing a Jira ticket | Sends the ticket for review, only if your Clover tenant has ticket review on |
| End of a turn | Reviews the branch's code changes and hands back the requirements they miss |

## What leaves your machine

Your prompts, the plans Kura reviews (from plan mode, and Markdown files Claude
writes), your branch's code changes against its base, the Jira tickets Claude
files if your tenant has ticket review on, and what identifies them: repository,
branch and plan file path, the accounts and git identity you work under,
operating system, Claude and plugin version, and session id. If a hook fails,
its error goes too. All of it goes to the Clover tenant you configure, and
nowhere else. Until you enter credentials, no prompt, plan or code is sent: only
a notice to Clover that they are missing, with the session id and the Claude and
plugin version.

If anything fails (no network, bad credentials, a crash), Kura steps aside and
Claude carries on.

## The program it downloads

Kura's hooks are one small program of about 8 MB, built for macOS, Linux and
Windows on Intel and ARM. It is too large for the plugin directory, so the
plugin comes without it. The first session downloads the one for your machine,
in the background, with `curl` into the plugin's own data folder, from the release of this same
version in Clover's public repository:

`https://raw.githubusercontent.com/clover-security-public/agentic-security-marketplace/v<version>/bin/`

Kura refuses the file unless its SHA-256 matches `programs/checksums.sha256` in
this plugin, so what runs is exactly what this version was released with. The
download sends nothing about you or your code. A new program arrives only when
Claude updates the plugin.

Kura starts reviewing as soon as the program is there. Where that address is
blocked, Kura stays off, and `bin/.download-started` in that data folder holds
the error.

## Links

- [Documentation](https://docs.cloversec.io/product-guides/kura-securing-agentic-development/about-kura)
- [Kura for other agents](https://github.com/clover-security-public/agentic-security-marketplace)
- [Privacy policy](https://clover.security/privacy-policy/)
- [Support](https://clover.security/support/)
- License: AGPL-3.0-only
