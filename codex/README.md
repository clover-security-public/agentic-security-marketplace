# Clover for Codex

## Developer installation

Run the installer and enter the API client credentials from Clover Settings:

```bash
curl -fsSL https://raw.githubusercontent.com/clover-security-public/agentic-security-marketplace/main/codex/scripts/install.sh | bash
```

The installer adds the public marketplace and plugin, verifies the downloaded
binary checksum, stores credentials with mode `0600`, and writes an explicit
installation-verification event to Clover. Codex requires one final trust step
for an ordinary marketplace plugin: start Codex and, when it reports that eleven
hooks are new or changed, choose **Trust all and continue**. If the prompt does
not appear, run `/hooks` and confirm all eleven Clover hooks are active. A changed
hook definition is reviewed again because trust is bound to the definition
hash.

For non-interactive installation, set
`CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID` and
`CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET`. The same prefix supports
`SERVER_URL`, `AUTH_URL`, `USER_EMAIL`, `LOG_MAX_MB`, and `STATE_TTL_DAYS`.
Legacy `CAS_CLOVER_PLUGIN_*` variables remain supported, but the Kura-prefixed
form takes precedence.

## Clover MCP plugins

`clover-for-security-teams` and `clover-for-developers` install from the same
marketplace. Each brings its skills (`$clover-for-security-teams:ask-clover`,
`$clover-for-developers:ask-clover-developer`, …), Clover's MCP server, and a
daily update check:

```bash
codex plugin marketplace add https://github.com/clover-security-public/agentic-security-marketplace.git
codex plugin add clover-for-security-teams@clover-security
codex mcp login clover-for-security-teams
```

Use `clover-for-developers` in both commands for the developer plugin. The
login opens Clover's browser sign-in as your own Clover user; run it again if
Clover later reports an auth error. In the Codex app, install the plugin from
**Plugins** and sign in when it asks. Start Codex and trust the plugin's one
`SessionStart` hook (or run `/hooks`) so it can keep itself current; it
re-runs `codex plugin add` when the marketplace publishes a newer version.

Codex does not interpolate variables in a plugin's MCP URL, so a self-hosted
tenant overrides the whole server in `~/.codex/config.toml`, timeout included:

```toml
[mcp_servers.clover-for-security-teams]
url = "https://streaming.acme.example.com/streaming/security-team/mcp"
tool_timeout_sec = 800
```

The developer plugin's path is `/streaming/developer/mcp`.

## Beta validation

After the source release has reached the beta marketplace, install that channel
with:

```bash
curl -fsSL https://raw.githubusercontent.com/clover-security-public/clover-security-marketplace-beta/main/codex/scripts/install.sh | bash -s -- --beta
```

This installs `clover@clover-security-beta`. Do not enable the public and beta
plugins together because both copies would run the same hooks.

## ChatGPT workspace rollout

A workspace admin can install Kura for every member without touching their
machines: import this marketplace in admin.openai.com and set **Clover
Security - Kura** to Installed. A workspace install never runs this installer,
so the credentials travel in a second plugin the admin builds once:

```bash
curl -fsSL https://raw.githubusercontent.com/clover-security-public/agentic-security-marketplace/main/codex/scripts/install.sh | bash -s -- --workspace
```

It asks for the client ID and secret and the Clover API URL (Enter keeps the
shared `https://api.cloversec.io`; the auth URL defaults to the matching
`auth.` host), verifies them against Clover, and writes
`~/Downloads/clover-credentials-<version>.zip`. Upload it under **Marketplaces →
Add → Upload plugin** and set **Clover Kura connection** to Installed. Kura
reads its `clover-credentials.json` from each member's Codex plugin cache when
no credentials are set locally. Members restart the ChatGPT app and approve
Kura's hooks once. To rotate, run the command again and upload the new zip;
the newest version wins.

A single-tenant or BYOC Clover names its host up front instead, with any mode:

```bash
curl -fsSL https://raw.githubusercontent.com/clover-security-public/agentic-security-marketplace/main/codex/scripts/install.sh | bash -s -- --workspace --server-url https://api.<your-host>
```

Add `--auth-url https://<auth-host>` when the auth host is not `auth.` beside
the API host.

## Administrator-managed installation

```bash
curl -fsSL https://raw.githubusercontent.com/clover-security-public/agentic-security-marketplace/main/codex/scripts/install.sh | bash -s -- --managed
```

This installs the verified runtime under `/opt/clover/codex` and defines the
hooks in `/etc/codex/requirements.toml`. Codex recognizes these as managed
hooks, so they are trusted by administrator policy and do not display the
per-user hook trust prompt. Every directory it creates is `755` and every file
`755` or `644`, whatever the umask, so developers' Codex can run the hooks.

An existing `requirements.toml` is merged, never replaced: Clover's hooks go
between `# BEGIN Clover Codex managed hooks` and `# END Clover Codex managed
hooks` lines, which a re-run rewrites in place. When the organization already
has a `[features]` or `[hooks]` table, `hooks = true` or `managed_dir` is added
to it on a line marked `# added by the Clover Codex installer`. The previous
file is kept as `requirements.toml.clover-backup-<time>-<pid>`. A requirements
file other users cannot read, or a symbolic link, is refused rather than
changed. The installer changes
nothing and exits non-zero, naming the table and line, when the file is not
valid TOML or cannot be merged safely: `features.hooks = false`, a different
`hooks.managed_dir`, a hook event that is not an array of tables, or Clover
hooks pasted outside the markers.

### From an MDM script (runs as root)

Run it as root with the credentials in the environment. As root it stores no
credentials: it verifies them under the logged-in developer's git email, else
the ChatGPT account they signed in to Codex with (both read as that developer),
from a private temporary file, and developers' Codex reads them
from its own environment (for example `launchctl setenv` from a LaunchAgent)
or from each developer's `env.sh`. Download the installer first, so a failed
download fails the script:

```bash
export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID="..."
export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET="..."
INSTALLER="$(curl -fsSL https://raw.githubusercontent.com/clover-security-public/agentic-security-marketplace/main/codex/scripts/install.sh)" \
  || { echo "clover: could not download the installer" >&2; exit 1; }
bash -c "$INSTALLER" -- --managed
```

With nobody logged in, the verification has no developer email and the script
exits non-zero after installing the files; set
`CLOVER_SECURITY_KURA_PLUGIN_USER_EMAIL` to verify as a given address instead,
or let the MDM retry. Every failure ends with a `clover:` line on stderr. An
audit check that the hooks are usable by developers, not only by root:

```bash
sudo -u nobody test -x /opt/clover/codex/run-hook.sh \
  && grep -q '^# BEGIN Clover Codex managed hooks$' /etc/codex/requirements.toml
```

### Without the installer

To deploy the payloads directly instead:

1. Install `bin/clover-hook` and `codex/managed/run-hook.sh` under the same
   absolute managed directory. Verify the binary with `bin/checksums.sha256`.
2. Render `codex/managed/requirements.toml.template` with that absolute path
   and merge it into the organization's managed `requirements.toml` profile
   (`clover-hook codex-managed-requirements <requirements.toml> <rendered
   template>` prints the merged file).
3. Deliver each developer's `env.sh` through the organization's per-user secret
   mechanism with mode `0600`, then run `run-hook.sh codex-doctor` as that user.
4. Pilot the profile on a managed device, restart Codex, and open `/hooks`.
   Confirm the seven Clover entries are labeled managed and active, with no
   per-user trust action. The repository test validates the rendered policy and
   installer layout; this device check validates that the deployed MDM profile
   reached Codex's active managed configuration layer.

Do not install the ordinary Clover marketplace plugin on the same managed
device: both hook sources would fire. The template intentionally does not set
`allow_managed_hooks_only`, because that organization-wide switch disables all
user, project, session, and plugin hooks—not only duplicate Clover hooks.

Managed binaries do not self-update. Re-deploy them through MDM so the binary,
checksum manifest, wrapper, and requirements remain one reviewed release.
