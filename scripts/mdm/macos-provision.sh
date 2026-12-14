#!/bin/bash
#
# macOS MDM provisioning script, written for Jamf Pro policies: install
# ug, the Databricks CLI, Claude Code and Codex machine-wide and run
# `ug configure` as root, which installs the workspace policy at
# /etc/unitygateway/managed-settings.json. It also adds `claude` and
# `codex` aliases to /etc/zshrc and /etc/bashrc, so users launch with
# `claude` or `codex` in a new terminal, with no sudo.
#
# Jamf parameters ($1-$3 are reserved by Jamf):
#   $4  Databricks workspace URL, starting with https://
#   $5  Service principal OAuth client id
#   $6  Service principal OAuth client secret
#   $7  Optional user email or username to resolve overrides for
#   $8  Optional comma-separated group names to resolve overrides for
#       ($7 and $8 are mutually exclusive)
#
# The token is used for this run only; developers sign in with their own
# OAuth. Needs access to PyPI, GitHub, astral.sh, nodejs.org and npmjs.org.

set -euo pipefail
umask 022
export HOME=/var/root
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
WORKSPACE="${4%/}"
# The optional override target: $7 principal or $8 comma-separated groups, mutually
# exclusive. Trimmed and validated before anything is installed, so a bad argument
# fails fast.
PRINCIPAL="${7:-}"
GROUP_NAMES="${8:-}"
PRINCIPAL="${PRINCIPAL#"${PRINCIPAL%%[![:space:]]*}"}"
PRINCIPAL="${PRINCIPAL%"${PRINCIPAL##*[![:space:]]}"}"
if [ -n "${7:-}" ] && [ -z "$PRINCIPAL" ]; then
  echo "The principal (\$7) must be a user email or username, not only whitespace." >&2
  exit 2
fi
GROUP_NAMES="${GROUP_NAMES#"${GROUP_NAMES%%[![:space:]]*}"}"
GROUP_NAMES="${GROUP_NAMES%"${GROUP_NAMES##*[![:space:]]}"}"
if [ -n "${8:-}" ] && [ -z "$GROUP_NAMES" ]; then
  echo "The groups (\$8) must be a comma-separated list of group names, not only whitespace." >&2
  exit 2
fi
if [ -n "$PRINCIPAL" ] && [ -n "$GROUP_NAMES" ]; then
  echo "Set either the principal (\$7) or the groups (\$8), not both." >&2
  exit 2
fi
if [ -n "$GROUP_NAMES" ]; then
  cleaned_groups=""
  remainder="$GROUP_NAMES,"
  while [ -n "$remainder" ]; do
    segment="${remainder%%,*}"
    remainder="${remainder#*,}"
    segment="${segment#"${segment%%[![:space:]]*}"}"
    segment="${segment%"${segment##*[![:space:]]}"}"
    if [ -z "$segment" ]; then
      echo "The groups (\$8) must be a comma-separated list of non-empty group names." >&2
      exit 2
    fi
    cleaned_groups="${cleaned_groups:+$cleaned_groups,}$segment"
  done
  GROUP_NAMES="$cleaned_groups"
fi
override=()
[ -n "$PRINCIPAL" ] && override=(--principal "$PRINCIPAL")
[ -n "$GROUP_NAMES" ] && override=(--group "$GROUP_NAMES")
PREFIX=/usr/local/unity-gateway
NODE_VERSION=22.23.5
NODE_SHA256=89fadefd7798158d8990ca9ed7dbb58f8ca7593adb92fe3da8a445db99415533
# ug release: latest PyPI release by default. Production fleets should pin a
# version with UG_VERSION (e.g. 0.2.3): releases ship daily and this installs
# as root. UG_REF installs a git ref (tag or commit) instead.
UG_REPO=https://github.com/databricks/unity-gateway
UG_VERSION="${UG_VERSION:-}"
UG_REF="${UG_REF:-}"
if [ -n "$UG_VERSION" ] && [ -n "$UG_REF" ]; then
  echo "Set either UG_VERSION or UG_REF, not both." >&2
  exit 1
fi
if [ -n "$UG_VERSION" ] && \
  ! [[ "$UG_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$ ]]; then
  echo "UG_VERSION '$UG_VERSION' is not a release or pre-release version " >&2
  echo "(e.g. 0.2.3, 0.2.3rc1)." >&2
  exit 1
fi
UV_URL=https://astral.sh/uv/install.sh
CLI_URL=https://raw.githubusercontent.com
CLI_URL="$CLI_URL/databricks/setup-cli/main/install.sh"
CLT_MARKER=/tmp/.com.apple.dt.CommandLineTools
CLT_MARKER="$CLT_MARKER.installondemand.in-progress"

# ug must be in a shared path: the machine-wide agent settings
# run it by absolute path for every user.
export UV_TOOL_DIR="$PREFIX/tools"
export UV_TOOL_BIN_DIR=/usr/local/bin
export UV_PYTHON_INSTALL_DIR="$PREFIX/python"
export UV_PYTHON_PREFERENCE=only-managed
# ug's npm installer must put agents on every user's PATH, not in root's home.
export npm_config_prefix=/usr/local
mkdir -p /usr/local/bin

# The Command Line Tools are only needed for the git install path (they provide git).
if [ -n "$UG_REF" ] && ! xcode-select -p >/dev/null 2>&1; then
  touch "$CLT_MARKER"
  clt="$(softwareupdate -l 2>/dev/null \
    | sed -n 's/^\* Label: \(Command Line Tools.*\)$/\1/p' \
    | tail -n1)"
  softwareupdate -i "$clt"
  rm -f "$CLT_MARKER"
fi

if ! command -v uv >/dev/null; then
  curl -LsSf "$UV_URL" \
    | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi
if [ -n "$UG_REF" ]; then
  uv tool install --force --reinstall "git+$UG_REPO@$UG_REF"
elif [ -n "$UG_VERSION" ]; then
  uv tool install --force --reinstall "unity-gateway==$UG_VERSION"
else
  uv tool install --force --reinstall unity-gateway
fi

# Log the resolved installed version so fleet logs show it on every OS. Never
# fails provisioning over a parse problem.
ug_version_output="$(ug --version 2>/dev/null || true)"
echo "Installed Unity Gateway version: ${ug_version_output:-unknown}"

if [ ! -x /usr/local/bin/databricks ]; then
  curl -fsSL "$CLI_URL" | sh
fi

# ug configure installs missing agents with npm; provide a shared Node.js runtime.
if ! command -v node >/dev/null || ! command -v npm >/dev/null; then
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  package="node-v$NODE_VERSION.pkg"
  /usr/bin/curl -fsSL -o "$tmp/$package" \
    "https://nodejs.org/dist/v$NODE_VERSION/$package"
  printf '%s  %s\n' "$NODE_SHA256" "$tmp/$package" | /usr/bin/shasum -a 256 -c -
  /usr/sbin/installer -pkg "$tmp/$package" -target /
fi

# Get short lived credential; curl reads the client id and secret from
# stdin (-K -) so they don't appear in its arguments.
resp="$(printf 'user = "%s:%s"\n' "$5" "$6" \
  | curl -sS -K - \
      -d grant_type=client_credentials \
      --data-urlencode 'scope=ai-gateway:read unity-catalog:read' \
      "$WORKSPACE/oidc/v1/token")"
if ! DATABRICKS_BEARER="$(printf '%s' "$resp" \
    | plutil -extract access_token raw -o - -)"; then
  echo "Token request to $WORKSPACE failed: $resp" >&2
  exit 1
fi
export DATABRICKS_BEARER

/usr/local/bin/ug configure --global --mdm --workspace "$WORKSPACE" \
  --agents claude,codex ${override[@]+"${override[@]}"} </dev/null
unset DATABRICKS_BEARER resp

# Aliases for every user's interactive zsh and bash shells. The block is
# rewritten on each run, which restores it if a macOS update resets
# the file.
for rc in /etc/zshrc /etc/bashrc; do
  [ -f "$rc" ] || continue
  sed -i '' '/^# BEGIN unity-gateway/,/^# END unity-gateway/d' "$rc"
  cat >>"$rc" <<'ALIASES'
# BEGIN unity-gateway (managed by MDM)
alias claude='UG_SKIP_OS_SETTINGS=1 ug claude'
alias codex='UG_SKIP_OS_SETTINGS=1 ug codex'
# END unity-gateway
ALIASES
done
