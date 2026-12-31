# Kura for GitHub Copilot, by Clover Security

Kura equips coding agents with precise security context so they can securely
plan, implement, and test every change. When Copilot finishes a plan, Kura
reviews it and hands back the security requirements it is missing, before any
code is written.

Kura needs a Clover account. Without credentials it reviews nothing and never
blocks Copilot.

## Install

```bash
copilot plugin install clover@awesome-copilot
```

Then start Copilot in a trusted folder. The first session prints the command
that connects your Clover account; the client id and secret come from
**Clover Settings > API Tokens**. On Windows, or for a fleet, set
`CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID` and
`CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET` in the environment instead.

Already installed Kura from Clover's own marketplace
(`clover@clover-security`)? Keep that one. Installing both runs every review
twice.

Copilot updates Kura by itself when GitHub's plugin list moves to a newer
version.

## What it runs

| Event | What Kura does |
| --- | --- |
| Session start | Deploys its checksum-verified binary and checks for credentials |
| Prompt submitted | Sends the prompt to your Clover tenant, in the background |
| Leaving plan mode | Reviews the plan; asks for a revision while security requirements are missing |
| Creating or editing a file | Sends Markdown files the agent writes for review if they are plans; ignores other files |
| Shell command or pull request | On a push or a new pull request, reports the branch in the background |

## What leaves your machine

Your prompts, the plans Kura reviews (from plan mode, and Markdown files the
agent writes), and what identifies them: repository, branch and plan file path,
the accounts and git identity you work under, operating system, Copilot and
plugin version, and session id. If a hook fails, its error goes too. All of it
goes to the Clover tenant you configure, and nowhere else.

If anything fails (no network, bad credentials, a crash), Kura steps aside and
Copilot carries on.

## Links

- [Documentation](https://docs.cloversec.io/product-guides/kura-securing-agentic-development/about-kura)
- [Kura for other agents](https://github.com/clover-security-public/agentic-security-marketplace)
- [Privacy policy](https://clover.security/privacy-policy/)
- [Support](https://clover.security/support/)
- License: AGPL-3.0-only
