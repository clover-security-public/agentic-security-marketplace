#!/usr/bin/env bash
# The skill's first step: preflight.py's checks, once python3 is known to run. The macOS placeholder
# python3 (/usr/bin/python3 with no developer tools) is never run: it would open an install dialog.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
stub="${TRY_KURA_STUB_PYTHON:-/usr/bin/python3}"
py="$(command -v python3 || true)"
if [ -z "$py" ]; then
  echo "✗ python3 not found → install Python 3.9 or newer"; exit 1
fi
if [ "$py" = "$stub" ] && [ "$(uname)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; then
  echo "✗ python3 is the macOS placeholder (no developer tools) → run xcode-select --install, or install Python from python.org"; exit 1
fi
if ! python3 -c 'import sys' >/dev/null 2>&1; then
  echo "✗ python3 does not run → reinstall Python 3.9 or newer"; exit 1
fi
exec python3 "$here/preflight.py"
