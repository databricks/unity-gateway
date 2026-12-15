#!/bin/bash
#
# Linux MDM provisioning script, the counterpart of macos-provision.sh for
# MDM or configuration management tools: install ug, the Databricks CLI
# and Node.js machine-wide and run `ug configure --mdm` as root, which
# installs Claude Code and Codex with npm and writes the workspace policy
# at /etc/unitygateway/managed-settings.json and their managed settings.
# It also adds `claude` and `codex` aliases to the system zsh and bash
# startup files, so users launch with `claude` or `codex` in a new
# terminal, with no sudo.
#
# Arguments match macos-provision.sh, so $1-$3 are ignored:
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
if [ "$(id -u)" -ne 0 ] || [ "$#" -lt 6 ]; then
  echo "Usage: run as root with arguments _ _ _ <workspace-url> <client-id> <client-secret>" >&2
  exit 2
fi
case "$4" in
  https://?*) ;;
  *) echo "The workspace URL must start with https://" >&2; exit 2 ;;
esac
export HOME=/root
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
NODE_SHA256_X64=c54118104acc524633b5abe106bbf44a53126ec8b4e5fa105cb92b5d7de8a1a1
NODE_SHA256_ARM64=8bd3dc69eee8f3f226315a80d7d1d4faccf217a4c8fae500168ac2e38f3bdba3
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

# ug must be in a shared path: the machine-wide agent settings
# run it by absolute path for every user.
export UV_TOOL_DIR="$PREFIX/tools"
export UV_TOOL_BIN_DIR=/usr/local/bin
export UV_PYTHON_INSTALL_DIR="$PREFIX/python"
export UV_PYTHON_PREFERENCE=only-managed
# ug's npm installer must put agents on every user's PATH, not in root's home.
export npm_config_prefix=/usr/local
mkdir -p /usr/local/bin

# python3 reads the JSON responses below; git is only needed for the git install
# path (UG_REF).
missing=()
for cmd in curl python3 tar unzip; do
  command -v "$cmd" >/dev/null || missing+=("$cmd")
done
if [ -n "$UG_REF" ]; then
  command -v git >/dev/null || missing+=("git")
fi
if [ "${#missing[@]}" -gt 0 ]; then
  if command -v apt-get >/dev/null; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}"
  elif command -v dnf >/dev/null; then
    dnf install -y -q "${missing[@]}"
  else
    echo "Install ${missing[*]} and run this again." >&2
    exit 1
  fi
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
# Claude Code needs Node.js 22 or newer.
node_major="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if [ "$node_major" -lt 22 ] || ! command -v npm >/dev/null; then
  case "$(uname -m)" in
    aarch64 | arm64) arch=arm64 sha="$NODE_SHA256_ARM64" ;;
    x86_64 | amd64) arch=x64 sha="$NODE_SHA256_X64" ;;
    *) echo "Unsupported CPU architecture: $(uname -m)" >&2; exit 1 ;;
  esac
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  package="node-v$NODE_VERSION-linux-$arch.tar.gz"
  curl -fsSL -o "$tmp/$package" \
    "https://nodejs.org/dist/v$NODE_VERSION/$package"
  printf '%s  %s\n' "$sha" "$tmp/$package" | sha256sum -c -
  mkdir -p "$PREFIX/node"
  tar -xzf "$tmp/$package" -C "$PREFIX/node" --strip-components=1 --no-same-owner
  for bin in node npm npx; do
    ln -sfn "$PREFIX/node/bin/$bin" "/usr/local/bin/$bin"
  done
fi

# Get short lived credential; curl reads the client id and secret from
# stdin (-K -) so they don't appear in its arguments.
resp="$(printf 'user = "%s:%s"\n' "$5" "$6" \
  | curl -sS --proto '=https' --max-time 60 -K - \
      -d grant_type=client_credentials \
      --data-urlencode 'scope=ai-gateway:read unity-catalog:read' \
      "$WORKSPACE/oidc/v1/token")"
if ! DATABRICKS_BEARER="$(printf '%s' "$resp" \
    | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')"; then
  echo "Token request to $WORKSPACE failed: $resp" >&2
  exit 1
fi
export DATABRICKS_BEARER

/usr/local/bin/ug configure --global --mdm --workspace "$WORKSPACE" \
  --agents claude,codex ${override[@]+"${override[@]}"} </dev/null
unset DATABRICKS_BEARER resp

# Aliases for every user's interactive zsh and bash shells, in the
# Debian and Red Hat locations. The block is rewritten on each run.
for rc in /etc/bash.bashrc /etc/bashrc /etc/zsh/zshrc /etc/zshrc; do
  [ -f "$rc" ] || continue
  if grep -q '^# BEGIN unity-gateway' "$rc" && ! grep -q '^# END unity-gateway' "$rc"; then
    echo "$rc has a BEGIN unity-gateway line with no END line. Fix it and run this again." >&2
    exit 1
  fi
  sed -i '/^# BEGIN unity-gateway/,/^# END unity-gateway/d' "$rc"
  cat >>"$rc" <<'ALIASES'
# BEGIN unity-gateway (managed by MDM)
alias claude='UG_SKIP_OS_SETTINGS=1 ug claude'
alias codex='UG_SKIP_OS_SETTINGS=1 ug codex'
# END unity-gateway
ALIASES
done
