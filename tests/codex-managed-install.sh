#!/usr/bin/env bash
# The administrator-managed Codex install (codex/scripts/install.sh --managed)
# as an MDM runs it: as root, with no terminal, credentials only in the
# environment, HOME=/var/root, a restrictive umask, and often an organization
# /etc/codex/requirements.toml already in place.
#
# Root is simulated (an `id` that answers 0, a `sudo` that fails if called);
# the backend is a fake doctor that, like the real server, refuses a
# verification with no credentials or no developer email. The requirements
# merge is the real clover-hook binary's, and every merged file is also read by
# Python's TOML decoder.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO="$(cd "$ROOT/.." && pwd)"
# Developers reach the install through every directory above it, so the
# installer refuses one other users cannot traverse; mktemp -d (and macOS's
# per-user TMPDIR) is 700, hence a 755 directory under /tmp.
TEST_DIR="$(mktemp -d /tmp/clover-codex-managed.XXXXXX)"
chmod 755 "$TEST_DIR"
trap 'chmod -R u+rwx "$TEST_DIR" 2>/dev/null; rm -rf "$TEST_DIR"' EXIT

PYTHON=""
for candidate in python3 python3.13 python3.12 python3.11; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import tomllib' 2>/dev/null; then
    PYTHON="$(command -v "$candidate")"
    break
  fi
done
[ -n "$PYTHON" ] || { printf 'codex-managed-install: needs Python 3.11+ (tomllib)\n' >&2; exit 1; }

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$OS" in darwin*) OS=darwin ;; linux*) OS=linux ;; esac
ARCH="$(uname -m)"
case "$ARCH" in x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; esac
BINARY_NAME="clover-hook-${OS}-${ARCH}"

# The real binary does the merge: CLOVER_HOOK_BIN, the published tree's own,
# or one built from this repository.
REAL_CLOVER_HOOK="${CLOVER_HOOK_BIN:-}"
if [ -z "$REAL_CLOVER_HOOK" ] && [ -f "$ROOT/bin/$BINARY_NAME" ]; then
  REAL_CLOVER_HOOK="$TEST_DIR/real-clover-hook"
  cp "$ROOT/bin/$BINARY_NAME" "$REAL_CLOVER_HOOK"
  chmod +x "$REAL_CLOVER_HOOK"
fi
if [ -z "$REAL_CLOVER_HOOK" ]; then
  REAL_CLOVER_HOOK="$TEST_DIR/real-clover-hook"
  (cd "$REPO" && CGO_ENABLED=0 go build -o "$REAL_CLOVER_HOOK" ./cmd/clover-hook/)
fi

FAKE_MARKETPLACE="$TEST_DIR/marketplace"
mkdir -p "$FAKE_MARKETPLACE/.codex-plugin" "$FAKE_MARKETPLACE/.claude-plugin" \
  "$FAKE_MARKETPLACE/bin" "$FAKE_MARKETPLACE/codex/managed"
cp "$ROOT/.codex-plugin/plugin.json" "$FAKE_MARKETPLACE/.codex-plugin/plugin.json"
cp "$ROOT/.claude-plugin/plugin.json" "$FAKE_MARKETPLACE/.claude-plugin/plugin.json"
cp "$ROOT/codex/managed/run-hook.sh" "$FAKE_MARKETPLACE/codex/managed/run-hook.sh"
cp "$ROOT/codex/managed/requirements.toml.template" "$FAKE_MARKETPLACE/codex/managed/requirements.toml.template"
cat > "$FAKE_MARKETPLACE/bin/$BINARY_NAME" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  codex-managed-requirements|codex-account-email) exec "$REAL_CLOVER_HOOK" "$@" ;;
  codex-doctor)
    sed -n '1p' >/dev/null
    config_mode="$(stat -c %a "${CLOVER_CODEX_CONFIG_FILE:-/nonexistent}" 2>/dev/null || stat -f %Lp "${CLOVER_CODEX_CONFIG_FILE:-/nonexistent}" 2>/dev/null || echo none)"
    printf 'home=%s data=%s config=%s config_mode=%s email=%s\n' "$HOME" "$CLAUDE_PLUGIN_DATA" "${CLOVER_CODEX_CONFIG_FILE:-}" "$config_mode" "${CLOVER_SECURITY_KURA_PLUGIN_USER_EMAIL:-}" >> "$DOCTOR_LOG"
    if [ -z "${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET:-}" ]; then
      printf '%s\n' '{"ok":false,"stage":"authentication","message":"no credentials"}'
    elif [ -z "${CLOVER_SECURITY_KURA_PLUGIN_USER_EMAIL:-}" ] && [ -z "$(git config --global user.email 2>/dev/null)" ]; then
      printf '%s\n' '{"ok":false,"stage":"backend_write","message":"The Email field is required"}'
    else
      printf '%s\n' '{"ok":true,"stage":"complete"}'
    fi
    ;;
  *) printf 'fake clover hook: %s\n' "$*" >&2 ;;
esac
EOF
chmod +x "$FAKE_MARKETPLACE/bin/$BINARY_NAME"
(
  cd "$FAKE_MARKETPLACE/bin"
  if command -v sha256sum >/dev/null; then
    sha256sum "$BINARY_NAME" > checksums.sha256
  else
    shasum -a 256 "$BINARY_NAME" > checksums.sha256
  fi
)
INSTALLER="$TEST_DIR/install.sh"
cp "$ROOT/codex/scripts/install.sh" "$INSTALLER"

# A sudo that must never run (root needs none), and, for root runs, an id
# that answers 0.
MOCK_BIN="$TEST_DIR/mock-bin"
ROOT_BIN="$TEST_DIR/root-bin"
mkdir -p "$MOCK_BIN" "$ROOT_BIN"
cat > "$MOCK_BIN/sudo" <<'EOF'
#!/usr/bin/env bash
printf 'sudo must not be called: %s\n' "$*" >&2
exit 97
EOF
cat > "$ROOT_BIN/id" <<'EOF'
#!/usr/bin/env bash
if [ "${1:-}" = "-u" ]; then echo 0; exit 0; fi
exec /usr/bin/id "$@"
EOF
# Root's sudo: only the developer's git email lookup, run as them (their
# HOME is FAKE_DEV_HOME); anything else fails.
cat > "$ROOT_BIN/sudo" <<'EOF'
#!/usr/bin/env bash
if [ "$*" = "-n -u devuser -H git config --global user.email" ]; then
  printf 'sudo -u devuser git config\n' >> "$DOCTOR_LOG.sudo"
  HOME="$FAKE_DEV_HOME" exec git config --global user.email
fi
case "$*" in
  "-n -u devuser -H "*"/bin/clover-hook codex-account-email")
    printf 'sudo -u devuser codex-account-email\n' >> "$DOCTOR_LOG.sudo"
    shift 4
    HOME="$FAKE_DEV_HOME" exec env -u CODEX_HOME "$@"
    ;;
esac
printf 'sudo must not be called: %s\n' "$*" >&2
exit 97
EOF
chmod +x "$MOCK_BIN/sudo" "$ROOT_BIN/id" "$ROOT_BIN/sudo"
DOCTOR_LOG="$TEST_DIR/doctor.log"

FINAL_LINES='clover: managed Codex hooks installed in %s\nclover: hooks are trusted by administrator policy; restart Codex to load them\n'

# A clean environment per run, as MDM gives: nothing inherited from this
# machine (no SUDO_USER, CLOVER_* settings or git identity).
BASE_ENV=(
  "PATH=$MOCK_BIN:/usr/bin:/bin:/usr/sbin:/sbin"
  "CLOVER_MARKETPLACE_URL=file://$FAKE_MARKETPLACE"
  "CLOVER_NO_PROMPT=1"
  "XDG_CONFIG_HOME=$TEST_DIR/xdg"
  "GIT_CONFIG_NOSYSTEM=1"
  "REAL_CLOVER_HOOK=$REAL_CLOVER_HOOK"
  "DOCTOR_LOG=$DOCTOR_LOG"
)
mkdir -p "$TEST_DIR/xdg"
CREDS=(
  "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=test-client"
  "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=test-secret-value"
)

CASE=""
fail() {
  printf 'FAIL %s: %s\n' "$CASE" "$*" >&2
  for stream in out err; do
    [ -f "$TEST_DIR/$CASE.$stream" ] && { printf -- '--- %s\n' "$stream" >&2; cat "$TEST_DIR/$CASE.$stream" >&2; }
  done
  exit 1
}
pass() { printf 'PASS %s\n' "$CASE"; }

# start_case <name>: per-case install directory and requirements file.
start_case() {
  CASE="$1"
  CASE_DIR="$TEST_DIR/$CASE"
  SYSTEM_DIR="$CASE_DIR/opt/clover/codex"
  REQUIREMENTS_FILE="$CASE_DIR/etc/codex/requirements.toml"
  mkdir -p "$CASE_DIR"
  chmod 755 "$CASE_DIR"
  : > "$DOCTOR_LOG"
  rm -f "$DOCTOR_LOG.sudo"
}

# run_install [VAR=value ...]: the managed install with the case's paths;
# records stdout, stderr and the exit status.
run_install() {
  local status=0
  env -i "${BASE_ENV[@]}" \
    "CLOVER_CODEX_SYSTEM_DIR=$SYSTEM_DIR" \
    "CLOVER_CODEX_REQUIREMENTS_FILE=$REQUIREMENTS_FILE" \
    "$@" bash -c 'umask "${TEST_UMASK:-022}"; exec bash "$0" --managed' "$INSTALLER" \
    > "$TEST_DIR/$CASE.out" 2> "$TEST_DIR/$CASE.err" || status=$?
  STATUS="$status"
}

# As a developer runs it themselves (CLOVER_CODEX_NO_SUDO stands in for sudo).
run_user_install() {
  mkdir -p "$CASE_DIR/home"
  printf '[user]\n\temail = dev@example.com\n' > "$CASE_DIR/home/.gitconfig"
  run_install "HOME=$CASE_DIR/home" "CLOVER_CODEX_NO_SUDO=1" "CLOVER_CODEX_DATA_DIR=$CASE_DIR/user-data" "${CREDS[@]}" "$@"
}

# As MDM runs it: root, HOME=/var/root (empty), credentials in the environment.
run_root_install() {
  mkdir -p "$CASE_DIR/var-root"
  run_install "PATH=$ROOT_BIN:$MOCK_BIN:/usr/bin:/bin:/usr/sbin:/sbin" "HOME=$CASE_DIR/var-root" "${CREDS[@]}" "$@"
}

expect_success() {
  [ "$STATUS" = 0 ] || fail "exit $STATUS, want 0"
  [ ! -s "$TEST_DIR/$CASE.err" ] || fail "stderr not empty"
  local want got
  want="$(printf "$FINAL_LINES" "$SYSTEM_DIR")"
  got="$(tail -n 2 "$TEST_DIR/$CASE.out")"
  [ "$got" = "$want" ] || fail "final lines: got [$got], want [$want]"
  grep -q '^clover: backend verification succeeded$' "$TEST_DIR/$CASE.out" || fail "no verification line"
}

# expect_failure <stderr pattern>: non-zero, and the last stderr line is the
# clover: line that names the problem.
expect_failure() {
  [ "$STATUS" != 0 ] || fail "exit 0, want a failure"
  grep -q "$1" "$TEST_DIR/$CASE.err" || fail "stderr lacks [$1]"
  tail -n 1 "$TEST_DIR/$CASE.err" | grep -q '^clover: ' || fail "stderr does not end with a clover: line"
  ! grep -q 'managed Codex hooks installed' "$TEST_DIR/$CASE.out" || fail "reported success"
}

expect_untouched() { # expect_untouched <original copy>
  cmp -s "$1" "$REQUIREMENTS_FILE" || fail "requirements file changed"
  [ ! -e "$SYSTEM_DIR" ] || fail "installed files although the merge was refused"
  ! ls "$REQUIREMENTS_FILE".clover-* >/dev/null 2>&1 || fail "left a backup or staged file"
  [ ! -e "$CASE_DIR/user-data/env.sh" ] || fail "wrote credentials although the merge was refused"
}

mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }

expect_modes() {
  local path want
  for entry in "$CASE_DIR/opt/clover:755" "$SYSTEM_DIR:755" "$SYSTEM_DIR/bin:755" "$SYSTEM_DIR/.claude-plugin:755" \
    "$SYSTEM_DIR/run-hook.sh:755" "$SYSTEM_DIR/bin/clover-hook:755" "$SYSTEM_DIR/.claude-plugin/plugin.json:644" \
    "$(dirname "$REQUIREMENTS_FILE"):755" "$REQUIREMENTS_FILE:644"; do
    path="${entry%:*}"
    want="${entry##*:}"
    [ "$(mode "$path")" = "$want" ] || fail "$path is $(mode "$path"), want $want"
  done
}

# requirements_check <mode>: Python's TOML decoder reads the file; Clover's
# hooks are there exactly once each, under managed_dir. mode "full" also checks
# the shipped wiring (matchers, timeouts, sync/async) and that nothing else is.
requirements_check() {
  "$PYTHON" - "$REQUIREMENTS_FILE" "$SYSTEM_DIR" "$1" <<'PY' || fail "requirements check failed"
import pathlib, sys, tomllib
path, managed_dir, mode = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
text = path.read_text()
config = tomllib.loads(text)
assert text.count("# BEGIN Clover Codex managed hooks") == 1 and text.count("# END Clover Codex managed hooks") == 1, text
assert config["features"]["hooks"] is True
assert config["hooks"]["managed_dir"] == managed_dir
assert "allow_managed_hooks_only" not in config
events = ("SessionStart", "PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit")
commands = [hook["command"] for event in events for group in config["hooks"].get(event, []) for hook in group.get("hooks", [])]
clover = sorted(command.split()[-1] for command in commands if command.startswith(managed_dir + "/run-hook.sh "))
assert clover == sorted(["codex-session-start", "codex-should-review-plan", "codex-snapshot-working-tree",
    "codex-log-edited-files", "codex-log-edited-files", "codex-review-shell-markdown", "codex-review-plan", "codex-stop-implementation-review",
    "codex-inject-implementation-requirements", "codex-log-prompt"]), clover
if mode == "full":
    assert set(config) == {"features", "hooks"}, config.keys()
    assert set(config["hooks"]) == {"managed_dir", *events}
    assert all(command.startswith(managed_dir + "/run-hook.sh ") for command in commands), commands
    assert [group["matcher"] for group in config["hooks"]["PreToolUse"]] == ["^apply_patch$", "^(apply_patch|Bash)$"]
    shell_pre = config["hooks"]["PreToolUse"][1]["hooks"][0]
    assert "async" not in shell_pre and shell_pre["timeout"] == 15, shell_pre
    assert [group["matcher"] for group in config["hooks"]["PostToolUse"]] == ["^apply_patch$", "^Bash$"]
    post = config["hooks"]["PostToolUse"][0]["hooks"][0]
    assert "async" not in post and post["timeout"] == 20, post
    shell_post = config["hooks"]["PostToolUse"][1]["hooks"][0]
    assert "async" not in shell_post and shell_post["timeout"] == 10, shell_post
    shell_markdown = config["hooks"]["PostToolUse"][1]["hooks"][1]
    assert shell_markdown["command"].endswith("codex-review-shell-markdown") and "async" not in shell_markdown and shell_markdown["timeout"] == 300, shell_markdown
    assert "async" not in config["hooks"]["SessionStart"][0]["hooks"][0]
    stop = config["hooks"]["Stop"][0]["hooks"]
    assert [hook["command"] for hook in stop] == [managed_dir + "/run-hook.sh codex-review-plan", managed_dir + "/run-hook.sh codex-stop-implementation-review"], stop
    assert "async" not in stop[0] and stop[1]["async"] is True and stop[1]["timeout"] == 30, stop
    prompt = config["hooks"]["UserPromptSubmit"][0]["hooks"]
    assert [hook["command"] for hook in prompt] == [managed_dir + "/run-hook.sh codex-inject-implementation-requirements", managed_dir + "/run-hook.sh codex-log-prompt"], prompt
    assert "async" not in prompt[0] and prompt[0]["timeout"] == 10 and prompt[1]["async"] is True, prompt
PY
}

# 1. umask 077 (MDM agents run with it), no requirements file yet, and an
# /opt/clover a failed earlier run left 700: every level ends up 755 / 644.
start_case umask077
mkdir -p "$CASE_DIR/opt/clover"
chmod 700 "$CASE_DIR/opt/clover"
run_user_install TEST_UMASK=077
expect_success
expect_modes
requirements_check full
[ "$(mode "$CASE_DIR/user-data/env.sh")" = 600 ] || fail "developer env.sh is not 600"
pass

# 2. Root, HOME=/var/root, credentials only in the environment, a developer
# logged in: verified under that developer's git email, read as them (never
# their git config as root), with the credentials in a private temporary file
# only; nothing written to root's or the developer's home.
start_case root
mkdir -p "$CASE_DIR/dev-home"
printf '[user]\n\temail = dev@example.com\n' > "$CASE_DIR/dev-home/.gitconfig"
run_root_install TEST_UMASK=077 "CLOVER_CODEX_VERIFY_USER=devuser" "FAKE_DEV_HOME=$CASE_DIR/dev-home"
expect_success
expect_modes
requirements_check full
grep -q '^clover: running as root: credentials were used for verification only' "$TEST_DIR/$CASE.out" || fail "no root credentials note"
doctor="$(cat "$DOCTOR_LOG")"
run_temp="${doctor#*data=}"
run_temp="${run_temp%%/doctor-data *}"
[ "$doctor" = "home=$CASE_DIR/var-root data=$run_temp/doctor-data config=$run_temp/env.sh config_mode=600 email=dev@example.com" ] \
  || fail "doctor ran with [$doctor]"
[ ! -e "$run_temp" ] || fail "left the temporary directory $run_temp"
[ "$(cat "$DOCTOR_LOG.sudo")" = "sudo -u devuser git config" ] || fail "email not read as the developer"
[ -z "$(ls -A "$CASE_DIR/var-root")" ] || fail "wrote into root's home: $(ls -A "$CASE_DIR/var-root")"
[ "$(ls -A "$CASE_DIR/dev-home")" = ".gitconfig" ] || fail "wrote into the developer's home"
! grep -rqs 'test-secret-value' "$CASE_DIR" "$DOCTOR_LOG" || fail "client secret left on disk"
pass

# 2b. Failsafe: the developer has no git user.email but is signed in to Codex
# with ChatGPT: verified under that account's address, also read as them.
start_case root-codex-account
mkdir -p "$CASE_DIR/dev-home/.codex"
segment() { printf '%s' "$1" | base64 | tr -d '=\n' | tr '/+' '_-'; }
printf '{"tokens":{"id_token":"%s.%s.c2ln"}}\n' "$(segment '{"alg":"RS256"}')" "$(segment '{"email":"codex-dev@example.com"}')" \
  > "$CASE_DIR/dev-home/.codex/auth.json"
run_root_install "CLOVER_CODEX_VERIFY_USER=devuser" "FAKE_DEV_HOME=$CASE_DIR/dev-home"
expect_success
grep -q ' email=codex-dev@example.com$' "$DOCTOR_LOG" || fail "not verified under the Codex account: $(cat "$DOCTOR_LOG")"
[ "$(cat "$DOCTOR_LOG.sudo")" = "$(printf 'sudo -u devuser git config\nsudo -u devuser codex-account-email')" ] \
  || fail "email not read as the developer: $(cat "$DOCTOR_LOG.sudo")"
pass

# 2b'. A git user.email with spaces around it is trimmed, as the doctor does,
# not replaced by the Codex account.
start_case root-git-email-spaces
mkdir -p "$CASE_DIR/dev-home/.codex"
printf '[user]\n\temail = "  git-dev@example.com "\n' > "$CASE_DIR/dev-home/.gitconfig"
printf '{"tokens":{"id_token":"%s.%s.c2ln"}}\n' "$(segment '{"alg":"RS256"}')" "$(segment '{"email":"codex-dev@example.com"}')" \
  > "$CASE_DIR/dev-home/.codex/auth.json"
run_root_install "CLOVER_CODEX_VERIFY_USER=devuser" "FAKE_DEV_HOME=$CASE_DIR/dev-home"
expect_success
grep -q ' email=git-dev@example.com$' "$DOCTOR_LOG" || fail "git email not used: $(cat "$DOCTOR_LOG")"
pass

# 2c. The failsafe also covers a git user.email that is not an address, which
# the doctor would refuse.
start_case root-codex-account-bad-git
mkdir -p "$CASE_DIR/dev-home/.codex"
printf '[user]\n\temail = none\n' > "$CASE_DIR/dev-home/.gitconfig"
printf '{"tokens":{"id_token":"%s.%s.c2ln"}}\n' "$(segment '{"alg":"RS256"}')" "$(segment '{"email":"codex-dev@example.com"}')" \
  > "$CASE_DIR/dev-home/.codex/auth.json"
run_root_install "CLOVER_CODEX_VERIFY_USER=devuser" "FAKE_DEV_HOME=$CASE_DIR/dev-home"
expect_success
grep -q ' email=codex-dev@example.com$' "$DOCTOR_LOG" || fail "not verified under the Codex account: $(cat "$DOCTOR_LOG")"
pass

# 3. Root with nobody logged in and no email setting: the files are in place,
# but the verification, which would otherwise credit root's own identity, is
# not run, and the failure says how to fix that.
start_case root-nobody
run_root_install "CLOVER_CODEX_VERIFY_USER="
expect_failure '^clover: no developer email to verify as'
[ ! -s "$DOCTOR_LOG" ] || fail "verified under no developer's identity: $(cat "$DOCTOR_LOG")"
pass

# 4. The same with CLOVER_SECURITY_KURA_PLUGIN_USER_EMAIL: verified.
start_case root-email
run_root_install "CLOVER_CODEX_VERIFY_USER=" "CLOVER_SECURITY_KURA_PLUGIN_USER_EMAIL=admin@example.com"
expect_success
pass

# 5. An organization file with only policy keys: kept byte for byte, Clover's
# block after it, the original backed up.
start_case policy-only
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf '# Acme policy\nallowed_sandbox_modes = ["read-only"]\n' > "$REQUIREMENTS_FILE"
cp "$REQUIREMENTS_FILE" "$CASE_DIR/original.toml"
run_user_install
expect_success
requirements_check merged
head -c "$(wc -c < "$CASE_DIR/original.toml")" "$REQUIREMENTS_FILE" | cmp -s - "$CASE_DIR/original.toml" || fail "organization content changed"
"$PYTHON" -c 'import sys, tomllib; assert tomllib.load(open(sys.argv[1], "rb"))["allowed_sandbox_modes"] == ["read-only"]' "$REQUIREMENTS_FILE" || fail "policy lost"
backup="$(ls "$REQUIREMENTS_FILE".clover-backup-*)"
cmp -s "$backup" "$CASE_DIR/original.toml" || fail "backup differs from the original"
grep -q "^clover: merged Clover hooks into $REQUIREMENTS_FILE (previous file: $backup)$" "$TEST_DIR/$CASE.out" || fail "no merge line"
pass

# 6. Re-run on case 5's result: nothing written, no second backup.
cp "$REQUIREMENTS_FILE" "$CASE_DIR/merged.toml"
CASE=policy-only-rerun
run_user_install
expect_success
cmp -s "$REQUIREMENTS_FILE" "$CASE_DIR/merged.toml" || fail "re-run changed the file"
[ "$(ls "$REQUIREMENTS_FILE".clover-backup-* | wc -l | tr -d ' ')" = 1 ] || fail "re-run made another backup"
grep -q 'already has the current Clover hooks' "$TEST_DIR/$CASE.out" || fail "no unchanged line"
pass

# 7. An organization [features] table: hooks = true goes into it, not into a
# second [features].
start_case features
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf '[features]\nweb_search = false\n' > "$REQUIREMENTS_FILE"
run_user_install
expect_success
requirements_check merged
[ "$(grep -c '^\[features\]' "$REQUIREMENTS_FILE")" = 1 ] || fail "duplicate [features]"
"$PYTHON" -c 'import sys, tomllib; assert tomllib.load(open(sys.argv[1], "rb"))["features"] == {"web_search": False, "hooks": True}' "$REQUIREMENTS_FILE" || fail "features table wrong"
pass

# 8. Organization [hooks] and [[hooks.PreToolUse]]: managed_dir joins their
# table, their hook stays first, Clover's are appended to the same array.
start_case org-hooks
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf '[hooks]\n\n[[hooks.PreToolUse]]\nmatcher = "^Bash$"\n\n[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "%s/acme-audit.sh"\n' "$SYSTEM_DIR" > "$REQUIREMENTS_FILE"
run_user_install
expect_success
requirements_check merged
[ "$(grep -c '^\[hooks\]' "$REQUIREMENTS_FILE")" = 1 ] || fail "duplicate [hooks]"
"$PYTHON" - "$REQUIREMENTS_FILE" "$SYSTEM_DIR" <<'PY' || fail "organization hook not kept first"
import sys, tomllib
config = tomllib.load(open(sys.argv[1], "rb"))
pre = config["hooks"]["PreToolUse"]
assert pre[0]["hooks"][0]["command"] == sys.argv[2] + "/acme-audit.sh", pre
assert len(pre) == 3, pre
PY
pass

# 9. Invalid TOML: refused, nothing changed or installed.
start_case invalid-toml
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf '[a]\nx = 1\n[a]\ny = 2\n' > "$REQUIREMENTS_FILE"
cp "$REQUIREMENTS_FILE" "$CASE_DIR/original.toml"
run_user_install
expect_failure "clover: $REQUIREMENTS_FILE: is not valid TOML: line 3: \[a\] is defined twice"
expect_untouched "$CASE_DIR/original.toml"
pass

# 10. Another managed_dir: refused, naming the key and line.
start_case managed-dir-conflict
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf '[hooks]\nmanaged_dir = "/opt/acme/hooks"\n' > "$REQUIREMENTS_FILE"
cp "$REQUIREMENTS_FILE" "$CASE_DIR/original.toml"
run_user_install
expect_failure 'hooks.managed_dir = "/opt/acme/hooks" (line 2)'
expect_untouched "$CASE_DIR/original.toml"
pass

# 11. A file an older installer wrote whole (template + header, no markers):
# adopted as the block, never doubled.
start_case legacy
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
sed "s|@CLOVER_CODEX_MANAGED_DIR@|$SYSTEM_DIR|g" "$ROOT/codex/managed/requirements.toml.template" > "$REQUIREMENTS_FILE"
run_user_install
expect_success
requirements_check full
pass

# 12. The template pasted beside organization settings (the old installer
# would have overwritten them): refused, nothing changed.
start_case pasted-template
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
{ printf 'allowed_sandbox_modes = ["read-only"]\n\n'; sed "s|@CLOVER_CODEX_MANAGED_DIR@|$SYSTEM_DIR|g" "$ROOT/codex/managed/requirements.toml.template"; } > "$REQUIREMENTS_FILE"
cp "$REQUIREMENTS_FILE" "$CASE_DIR/original.toml"
run_user_install
expect_failure 'Clover hooks outside the installer.s markers'
expect_untouched "$CASE_DIR/original.toml"
pass

# 13. A directory above the install that other users cannot enter: refused,
# since developers' Codex could not run the hooks.
start_case unreachable
SYSTEM_DIR="$CASE_DIR/locked/codex"
mkdir -p "$CASE_DIR/locked"
chmod 700 "$CASE_DIR/locked"
run_user_install
expect_failure "clover: $CASE_DIR/locked is not accessible to other users (mode 700)"
pass

# 14. A step that fails outright (the install directory under a file) still
# ends with a clover: line and a non-zero exit.
start_case install-error
: > "$CASE_DIR/not-a-dir"
SYSTEM_DIR="$CASE_DIR/not-a-dir/codex"
run_user_install
expect_failure '^clover: managed install failed at install.sh line'
pass

# 15. No credentials and no terminal, as root: refused before anything is
# installed.
start_case root-no-credentials
run_install "PATH=$ROOT_BIN:$MOCK_BIN:/usr/bin:/bin:/usr/sbin:/sbin" "HOME=$CASE_DIR/var-root"
expect_failure 'client credentials are required'
[ ! -e "$SYSTEM_DIR" ] && [ ! -e "$REQUIREMENTS_FILE" ] || fail "installed without credentials"
pass

# 16. A symlinked requirements file: replacing it would detach it from the
# organization's file, so it is refused before anything is installed.
start_case symlink
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf 'allowed_sandbox_modes = ["read-only"]\n' > "$CASE_DIR/org.toml"
ln -s "$CASE_DIR/org.toml" "$REQUIREMENTS_FILE"
run_user_install
expect_failure 'is a symbolic link'
[ -L "$REQUIREMENTS_FILE" ] && [ ! -e "$SYSTEM_DIR" ] || fail "changed the link or installed"
pass

# 17. A requirements file only its owner can read: developers' Codex cannot
# load it, and the installer will not widen it (it may hold secrets), so it is
# refused before anything changes.
start_case unreadable
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf 'allowed_sandbox_modes = ["read-only"]\n' > "$REQUIREMENTS_FILE"
chmod 600 "$REQUIREMENTS_FILE"
cp "$REQUIREMENTS_FILE" "$CASE_DIR/original.toml"
run_user_install
expect_failure "is not readable by other users (mode 600)"
expect_untouched "$CASE_DIR/original.toml"
[ "$(mode "$REQUIREMENTS_FILE")" = 600 ] || fail "mode changed"
pass

# 18. Another install holding the lock (an MDM retry while a run is going):
# refused, nothing changed. A lock older than 10 minutes is a killed run's,
# and is taken over.
start_case locked
mkdir -p "$(dirname "$REQUIREMENTS_FILE")"
printf 'allowed_sandbox_modes = ["read-only"]\n' > "$REQUIREMENTS_FILE"
cp "$REQUIREMENTS_FILE" "$CASE_DIR/original.toml"
mkdir "$REQUIREMENTS_FILE.clover-lock"
run_user_install
expect_failure 'another Clover install is updating'
cmp -s "$CASE_DIR/original.toml" "$REQUIREMENTS_FILE" && [ ! -e "$SYSTEM_DIR" ] || fail "changed things while locked"
[ -d "$REQUIREMENTS_FILE.clover-lock" ] || fail "removed another run's lock"
touch -t 202001010000 "$REQUIREMENTS_FILE.clover-lock"
CASE=locked-stale
run_user_install
expect_success
[ ! -e "$REQUIREMENTS_FILE.clover-lock" ] || fail "lock left behind"
pass

printf 'Codex managed install: OK\n'
