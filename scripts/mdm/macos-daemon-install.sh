#!/bin/bash
#
# macOS standalone MDM daemon installer for Unity Gateway (Jamf Pro ready).
#
# Installs:
#   1. Shared Unity Gateway (`ug`) + Databricks CLI under /usr/local/unity-gateway
#   2. Non-login service account `_ugwriter` (disabled password, /usr/bin/false)
#      with narrow directory ACLs on all managed policy dirs (including nested
#      Claude Code `ucode-plugins` subdirectories) and optional single-file ACL
#      on `/Library/Managed Preferences/com.anthropic.claudefordesktop.plist`
#   3. Root-only `/private/etc/unitygateway-daemon/daemon.json` (NO _ugwriter ACL)
#   4. LaunchDaemon `com.databricks.ugwriter` (privileged config writer + TTL expiry)
#   5. LaunchAgent  `com.databricks.ugagent`  (inactive at OS login; intercepts
#      Claude Desktop / Codex Desktop launches when unconfigured or expired)
#   6. Secret-free pre-login deny baselines + `/etc/zshrc` & `/etc/bashrc` aliases
#      so `claude` / `codex` lazily trigger Databricks login + elevated configure
#
# Jamf Pro parameters ($1-$3 are reserved by Jamf):
#   $4  Databricks workspace URL (REQUIRED), e.g. https://dbc-xxxx.cloud.databricks.com
#   $5  Optional comma-separated agents (default: claude,codex)
#   $6  Optional expected Databricks user email (default: blank = any workspace user)
#   $7  Optional pinned unity-gateway git ref / tag / commit SHA (default: main)
#   $8  Optional bind_first_user ("true" or "false", default: false)
#   $9  Optional session_ttl_seconds (default: 86400 = 24h; 0 disables expiry; min 60)
#
# Supply-chain note: for production rollouts, pre-install `uv`, `databricks` CLI,
# and Command Line Tools via your organization's signed Jamf .pkg policies (this
# script skips downloading any tool already present in /usr/local/bin) and pin $7
# to a reviewed release tag or commit SHA.
#
# Idempotent: safe to re-run from Jamf to update the workspace URL, TTL, or ug.
# Contains ZERO Service Principal secrets.

set -euo pipefail
umask 022

export HOME=/var/root
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin

if [ "$(id -u)" -ne 0 ]; then
  echo "macos-daemon-install.sh must be run as root (via Jamf Pro or sudo)." >&2
  exit 1
fi

WORKSPACE="${4:-}"
AGENTS="${5:-claude,codex}"
EXPECTED_USER="${6:-}"
UG_REF="${7:-main}"
[ -z "${UG_REF}" ] && UG_REF="main"
BIND_FIRST_USER="${8:-false}"
SESSION_TTL="${9:-86400}"
[ -z "${SESSION_TTL}" ] && SESSION_TTL="86400"

if [ -z "${WORKSPACE}" ]; then
  echo "Usage: macos-daemon-install.sh '' '' '' <https://workspace-url> [agents] [expected_user] [ug_ref] [bind_first_user] [session_ttl_seconds]" >&2
  exit 2
fi

stop() {
  echo "UG daemon install stopped: $*" >&2
  exit 1
}

refuse_symlink() {
  if [ -L "$1" ]; then
    stop "Refusing symlink at protected path: $1"
  fi
}

# Validate git ref before passing to uv (no fragments, URLs, or path traversal).
if [[ ! "${UG_REF}" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] || [[ "${UG_REF}" == *".."* ]]; then
  stop "Invalid unity-gateway git ref in Parameter 7: ${UG_REF}"
fi

# Validate session TTL is a non-negative integer.
if [[ ! "${SESSION_TTL}" =~ ^[0-9]+$ ]]; then
  stop "Invalid session_ttl_seconds in Parameter 9: ${SESSION_TTL}"
fi

PREFIX="/usr/local/unity-gateway"
UG_REPO="https://github.com/databricks/unity-gateway"
UV_URL="https://astral.sh/uv/install.sh"
CLI_URL="https://raw.githubusercontent.com/databricks/setup-cli/main/install.sh"

WRITER_USER="_ugwriter"
WRITER_LABEL="com.databricks.ugwriter"
AGENT_LABEL="com.databricks.ugagent"
MENUBAR_LABEL="com.databricks.ugmenubar"
WRITER_PLIST="/Library/LaunchDaemons/${WRITER_LABEL}.plist"
AGENT_PLIST="/Library/LaunchAgents/${AGENT_LABEL}.plist"
MENUBAR_PLIST="/Library/LaunchAgents/${MENUBAR_LABEL}.plist"
MENUBAR_APP="${PREFIX}/UGMenuBar.app"
MENUBAR_BIN="${MENUBAR_APP}/Contents/MacOS/ug-menubar"

# daemon.json lives in its OWN root-only directory with ZERO _ugwriter ACL.
DAEMON_CONFIG_DIR="/private/etc/unitygateway-daemon"
DAEMON_CONFIG_FILE="${DAEMON_CONFIG_DIR}/daemon.json"
LOG_DIR="/Library/Logs/UnityGateway"
CLAUDE_DIR="/Library/Application Support/ClaudeCode"
CODEX_DIR="/private/etc/codex"
MANAGED_PREFS_DIR="/Library/Managed Preferences"
DESKTOP_PLIST="${MANAGED_PREFS_DIR}/com.anthropic.claudefordesktop.plist"

# 1. Install shared uv, unity-gateway, and Databricks CLI under root-owned paths.
#    Pre-stage uv, databricks, and Command Line Tools via signed Jamf packages to
#    avoid running remote install scripts at runtime.
export UV_TOOL_DIR="${PREFIX}/tools"
export UV_TOOL_BIN_DIR="/usr/local/bin"
export UV_PYTHON_INSTALL_DIR="${PREFIX}/python"
export UV_PYTHON_PREFERENCE="only-managed"

install -d -o root -g wheel -m 0755 /usr/local/bin "${PREFIX}"

if ! /usr/bin/xcode-select -p >/dev/null 2>&1; then
  stop "Apple Command Line Tools (git) are required before installing unity-gateway from git."
fi

if [ ! -x /usr/local/bin/uv ]; then
  /usr/bin/curl -LsSf "${UV_URL}" \
    | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 /bin/sh
fi

/usr/local/bin/uv tool install --force "git+${UG_REPO}@${UG_REF}"

if [ ! -x /usr/local/bin/databricks ] && [ ! -x /opt/homebrew/bin/databricks ]; then
  /usr/bin/curl -fsSL "${CLI_URL}" | /bin/sh
fi

UG_PYTHON="${UV_TOOL_DIR}/unity-gateway/bin/python"
if [ ! -x "${UG_PYTHON}" ]; then
  stop "Expected shared Python binary at ${UG_PYTHON}"
fi
chown -R root:wheel "${PREFIX}"
chmod -R a+rX,go-w "${PREFIX}"

# 2. Provision the non-login `_ugwriter` system account idempotently (password disabled).
create_service_account() {
  if id "${WRITER_USER}" >/dev/null 2>&1; then
    /usr/bin/dscl . -create "/Users/${WRITER_USER}" Password '*'
    /usr/bin/dscl . -create "/Users/${WRITER_USER}" UserShell /usr/bin/false
    return 0
  fi

  local candidate_id=""
  local i
  for i in $(/usr/bin/seq 350 499); do
    if ! /usr/bin/dscl . -search /Users UniqueID "$i" | /usr/bin/grep -q UniqueID \
       && ! /usr/bin/dscl . -search /Groups PrimaryGroupID "$i" | /usr/bin/grep -q PrimaryGroupID; then
      candidate_id="$i"
      break
    fi
  done
  if [ -z "${candidate_id}" ]; then
    stop "Could not find an unused system UID/GID in 350-499 for ${WRITER_USER}"
  fi

  /usr/bin/dscl . -create "/Groups/${WRITER_USER}"
  /usr/bin/dscl . -create "/Groups/${WRITER_USER}" PrimaryGroupID "${candidate_id}"
  /usr/bin/dscl . -create "/Groups/${WRITER_USER}" RealName "Unity Gateway Writer Daemon"

  /usr/bin/dscl . -create "/Users/${WRITER_USER}"
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" UniqueID "${candidate_id}"
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" PrimaryGroupID "${candidate_id}"
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" Password '*'
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" AuthenticationAuthority ';Disabled;'
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" UserShell /usr/bin/false
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" NFSHomeDirectory /var/empty
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" RealName "Unity Gateway Writer Daemon"
  /usr/bin/dscl . -create "/Users/${WRITER_USER}" IsHidden 1
}

create_service_account

# 3. Check whether we can safely adopt Claude Desktop's managed plist (never overwrite a
#    competing non-UG MDM profile, and never grant a directory ACL on Managed Preferences).
DESKTOP_PLIST_ARG=()
refuse_symlink "${MANAGED_PREFS_DIR}"
if [ -L "${DESKTOP_PLIST}" ]; then
  echo "Notice: refusing symlink at ${DESKTOP_PLIST}; leaving Claude Desktop policy untouched." >&2
elif [ ! -e "${DESKTOP_PLIST}" ]; then
  DESKTOP_PLIST_ARG=(--desktop-plist-path "${DESKTOP_PLIST}")
elif [ -f "${DESKTOP_PLIST}" ]; then
  ug_managed="$(/usr/bin/plutil -extract ugManaged raw -o - "${DESKTOP_PLIST}" 2>/dev/null || true)"
  existing_url="$(/usr/bin/plutil -extract inferenceGatewayBaseUrl raw -o - "${DESKTOP_PLIST}" 2>/dev/null || true)"
  existing_helper="$(/usr/bin/plutil -extract inferenceCredentialHelper raw -o - "${DESKTOP_PLIST}" 2>/dev/null || true)"
  if [ "${ug_managed}" = "true" ] || [ "${ug_managed}" = "1" ] \
     || [ "${existing_url}" = "https://prelogin.invalid" ] \
     || [[ "${existing_helper}" == *"unity-gateway"* ]] \
     || [[ "${existing_helper}" == *"UnityGateway"* ]]; then
    DESKTOP_PLIST_ARG=(--desktop-plist-path "${DESKTOP_PLIST}")
  else
    echo "Notice: leaving existing non-UG Claude Desktop policy untouched at ${DESKTOP_PLIST}." >&2
  fi
fi

# 4. Render validated daemon.json, plists, baselines, and canonical policy_dirs.txt.
TMP_STAGE="$(/usr/bin/mktemp -d /private/tmp/ug-daemon-stage.XXXXXX)"
trap 'rm -rf "${TMP_STAGE}"' EXIT
chmod 0700 "${TMP_STAGE}"

# Bash 3.2 (macOS stock /bin/bash) throws "unbound variable" on "${empty_array[@]}" under set -u.
"${UG_PYTHON}" -I -m ucode.daemon.macos_install \
  --out-dir "${TMP_STAGE}" \
  --workspace "${WORKSPACE}" \
  --python "${UG_PYTHON}" \
  --agents "${AGENTS}" \
  --expected-user "${EXPECTED_USER}" \
  --bind-first-user "${BIND_FIRST_USER}" \
  --session-ttl "${SESSION_TTL}" \
  --config-path "${DAEMON_CONFIG_FILE}" \
  ${DESKTOP_PLIST_ARG[@]+"${DESKTOP_PLIST_ARG[@]}"}

# 5. Provision every policy directory emitted by macos_install (including nested ucode-plugins dirs).
provision_policy_dir() {
  local dir="$1"
  refuse_symlink "${dir}"
  install -d -o root -g wheel -m 0755 "${dir}"
  /bin/chmod -a "user:${WRITER_USER} allow list,search,readattr,add_file,delete_child" "${dir}" 2>/dev/null || true
  /bin/chmod +a "user:${WRITER_USER} allow list,search,readattr,add_file,delete_child" "${dir}"
}

while IFS= read -r policy_dir; do
  [ -z "${policy_dir}" ] && continue
  provision_policy_dir "${policy_dir}"
done < "${TMP_STAGE}/policy_dirs.txt"

# Provision root-only daemon.json directory with NO _ugwriter ACL.
refuse_symlink "${DAEMON_CONFIG_DIR}"
install -d -o root -g wheel -m 0755 "${DAEMON_CONFIG_DIR}"
/bin/chmod -N "${DAEMON_CONFIG_DIR}" 2>/dev/null || true
refuse_symlink "${DAEMON_CONFIG_FILE}"
install -o root -g wheel -m 0644 "${TMP_STAGE}/daemon.json" "${DAEMON_CONFIG_FILE}"
/bin/chmod -N "${DAEMON_CONFIG_FILE}" 2>/dev/null || true

refuse_symlink "${LOG_DIR}"
install -d -o "${WRITER_USER}" -g wheel -m 0750 "${LOG_DIR}"

# 6. Install secret-free pre-login deny baselines ONLY if no managed file exists yet.
if [ ! -e "${CLAUDE_DIR}/managed-settings.json" ]; then
  refuse_symlink "${CLAUDE_DIR}/managed-settings.json"
  install -o root -g wheel -m 0644 \
    "${TMP_STAGE}/baselines/claude_code_managed_settings.json" \
    "${CLAUDE_DIR}/managed-settings.json"
fi

if [ ! -e "${CODEX_DIR}/requirements.toml" ]; then
  refuse_symlink "${CODEX_DIR}/requirements.toml"
  install -o root -g wheel -m 0644 \
    "${TMP_STAGE}/baselines/codex_requirements.toml" \
    "${CODEX_DIR}/requirements.toml"
fi

# Provision Claude Desktop single-file ACL ONLY on com.anthropic.claudefordesktop.plist.
if [ "${#DESKTOP_PLIST_ARG[@]}" -gt 0 ]; then
  if [ ! -d "${MANAGED_PREFS_DIR}" ]; then
    install -d -o root -g wheel -m 0755 "${MANAGED_PREFS_DIR}"
  fi
  if [ ! -e "${DESKTOP_PLIST}" ]; then
    refuse_symlink "${DESKTOP_PLIST}"
    install -o root -g wheel -m 0644 \
      "${TMP_STAGE}/baselines/claude_desktop.plist" \
      "${DESKTOP_PLIST}"
  fi
  /bin/chmod -a "user:${WRITER_USER} allow read,write,readattr" "${DESKTOP_PLIST}" 2>/dev/null || true
  /bin/chmod +a "user:${WRITER_USER} allow read,write,readattr" "${DESKTOP_PLIST}"
fi

# 7. Route bare `claude` and `codex` shell invocations through `/usr/local/bin/ug`
#    so CLI launches trigger the lazy sign-in & expiry gate automatically.
for rc in /etc/zshrc /etc/bashrc; do
  [ -f "${rc}" ] || continue
  if /usr/bin/grep -q '^# BEGIN unity-gateway-daemon' "${rc}" \
     && /usr/bin/grep -q '^# END unity-gateway-daemon' "${rc}"; then
    /usr/bin/sed -i '' '/^# BEGIN unity-gateway-daemon/,/^# END unity-gateway-daemon/d' "${rc}"
  fi
  cat >>"${rc}" <<'ALIASES'
# BEGIN unity-gateway-daemon (managed by MDM)
alias claude='UG_SKIP_OS_SETTINGS=1 /usr/local/bin/ug claude'
alias codex='UG_SKIP_OS_SETTINGS=1 /usr/local/bin/ug codex'
# END unity-gateway-daemon
ALIASES
done

# 8. Build the native macOS menu bar item (Databricks icon in top bar) if swiftc is present.
#    Compile in TMP_STAGE first so a failed build never leaves a partial .app bundle behind.
MENUBAR_READY=0
if /usr/bin/xcrun --find swiftc >/dev/null 2>&1 && [ -f "${TMP_STAGE}/menubar_macos.swift" ]; then
  if /usr/bin/swiftc -swift-version 5 -O -framework AppKit -framework Foundation \
      -o "${TMP_STAGE}/ug-menubar" "${TMP_STAGE}/menubar_macos.swift"; then
    refuse_symlink "${MENUBAR_APP}"
    install -d -o root -g wheel -m 0755 "${MENUBAR_APP}/Contents/MacOS"
    install -o root -g wheel -m 0644 "${TMP_STAGE}/UGMenuBar-Info.plist" "${MENUBAR_APP}/Contents/Info.plist"
    install -o root -g wheel -m 0755 "${TMP_STAGE}/ug-menubar" "${MENUBAR_BIN}"
    if [ -x /usr/bin/codesign ]; then
      /usr/bin/codesign --force --sign - "${MENUBAR_APP}" || echo "Warning: ad-hoc codesign returned non-zero for ${MENUBAR_APP}." >&2
    fi
    /usr/bin/plutil -lint "${TMP_STAGE}/${MENUBAR_LABEL}.plist" >/dev/null
    refuse_symlink "${MENUBAR_PLIST}"
    install -o root -g wheel -m 0644 "${TMP_STAGE}/${MENUBAR_LABEL}.plist" "${MENUBAR_PLIST}"
    MENUBAR_READY=1
  else
    echo "Warning: failed to compile Unity Gateway menu bar helper; continuing without menu bar icon." >&2
  fi
else
  echo "Notice: swiftc (Apple Command Line Tools) not found; skipping menu bar icon installation." >&2
fi

# 9. Validate and install LaunchDaemon and LaunchAgent plists.
/usr/bin/plutil -lint "${TMP_STAGE}/${WRITER_LABEL}.plist" >/dev/null
/usr/bin/plutil -lint "${TMP_STAGE}/${AGENT_LABEL}.plist" >/dev/null

refuse_symlink "${WRITER_PLIST}"
refuse_symlink "${AGENT_PLIST}"
install -o root -g wheel -m 0644 "${TMP_STAGE}/${WRITER_LABEL}.plist" "${WRITER_PLIST}"
install -o root -g wheel -m 0644 "${TMP_STAGE}/${AGENT_LABEL}.plist" "${AGENT_PLIST}"

# 10. Bootstrap (or reload) LaunchDaemon and active GUI user's LaunchAgents.
/bin/launchctl bootout "system/${WRITER_LABEL}" 2>/dev/null || true
/bin/launchctl bootstrap system "${WRITER_PLIST}"
/bin/launchctl kickstart -k "system/${WRITER_LABEL}"

CONSOLE_USER="$(/usr/bin/stat -f '%Su' /dev/console 2>/dev/null || true)"
if [ -n "${CONSOLE_USER}" ] && [ "${CONSOLE_USER}" != "root" ] && [ "${CONSOLE_USER}" != "loginwindow" ]; then
  CONSOLE_UID="$(/usr/bin/id -u "${CONSOLE_USER}" 2>/dev/null || true)"
  if [ -n "${CONSOLE_UID}" ]; then
    /bin/launchctl bootout "gui/${CONSOLE_UID}/${AGENT_LABEL}" 2>/dev/null || true
    /bin/launchctl bootstrap "gui/${CONSOLE_UID}" "${AGENT_PLIST}" || true
    if [ "${MENUBAR_READY}" -eq 1 ]; then
      /bin/launchctl bootout "gui/${CONSOLE_UID}/${MENUBAR_LABEL}" 2>/dev/null || true
      /bin/launchctl bootstrap "gui/${CONSOLE_UID}" "${MENUBAR_PLIST}" || true
    fi
  fi
fi

echo "Unity Gateway daemon installed for ${WORKSPACE} (agents: ${AGENTS}, session_ttl: ${SESSION_TTL}s)."
