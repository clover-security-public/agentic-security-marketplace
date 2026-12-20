# Clover for Cursor and Grok Build

Install the **Clover** plugin from the Cursor plugin marketplace and give it your
Clover API credentials. In an editor window, that is all: the plugin's own hooks
audit prompts and review plans.

## Agents window

On Grok Build, Clover sets itself up in the **Agents window** too. Open one
editor-window chat first (File → Open Folder, then chat), then restart Grok once.

**If your credentials are only in environment variables**, the Agents window can't see them. Add a `"Clover MCP"` entry with them to `~/.cursor/mcp.json`.

To check it, send a prompt in the Agents window, then run:

```bash
grep 'cmd=cursor-log-prompt' ~/.cursor/clover/.clover-hook.log | tail -n 1
```

A line from the time of your prompt means Clover saw it.

### For IT: device management

The plugin adds Clover's entry to each user's `~/.cursor/hooks.json`. To deploy
it yourself, use [`agents-window-entry.json`](agents-window-entry.json) (macOS
and Linux). If the target `hooks.json` exists, add each step's entry to its
`hooks` and keep the entries already there.

- **Keep `--headless-only`.** Editor windows read the same files. The flag keeps
  these entries to the Agents window, so nothing runs twice.
- **Windows** (not yet verified on a Windows machine): use the launcher's
  absolute path in place of `$HOME/...`, for example
  `"C:/Users/<you>/.cursor/clover/bin/clover-hook.cmd" log-prompt --headless-only`.

To cover every machine, deploy the entry to the machine-wide file. The plugin
then adds to a user's own file only the steps the machine-wide file leaves out,
and removes its own entries there for the steps it covers, so no hook runs
twice. It never touches the user's other entries.

| OS | Machine-wide `hooks.json` |
| --- | --- |
| macOS | `/Library/Application Support/Cursor/hooks.json` |
| Windows | `C:\ProgramData\Cursor\hooks.json` |
| Linux | `/etc/cursor/hooks.json` |

1. Deploy the entry to that path, owned by root (Administrators on Windows) and
   not writable by users (0644).
2. Keep the Clover plugin installed. Each user opens one editor-window chat,
   which writes their launcher, `~/.cursor/clover/bin/clover-hook.cmd`.
3. Pilot on one machine with the check above.
