#!/bin/bash
#
# Clean uninstall or machine-reassignment reset for the macOS Unity Gateway daemon.
#
# Usage (direct CLI):
#   sudo ./macos-daemon-uninstall.sh                  # Uninstall daemon, plists, ACLs, aliases, and _ugwriter
#   sudo ./macos-daemon-uninstall.sh --purge-policies # Also remove managed agent settings & marker
#   sudo ./macos-daemon-uninstall.sh --reset-user     # Clear bound user & restore pre-login baselines
#
# Usage (Jamf Pro policy):
#   Parameter 4 ($4): optional mode ("uninstall", "--purge-policies", or "--reset-user")

set -euo pipefail
umask 022
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

if [ "$(id -u)" -ne 0 ]; then
  echo "macos-daemon-uninstall.sh must be run as root." >&2
  exit 1
fi

# Support both Jamf Pro ($4) and direct CLI invocation ($1).
if [ -n "${4:-}" ]; then
  MODE="${4}"
elif [ "${1:-}" = "--purge-policies" ] || [ "${1:-}" = "--reset-user" ] || [ "${1:-}" = "uninstall" ]; then
  MODE="${1}"
else
  MODE="uninstall"
fi
WRITER_USER="_ugwriter"
WRITER_LABEL="com.databricks.ugwriter"
AGENT_LABEL="com.databricks.ugagent"
MENUBAR_LABEL="com.databricks.ugmenubar"
WRITER_PLIST="/Library/LaunchDaemons/${WRITER_LABEL}.plist"
AGENT_PLIST="/Library/LaunchAgents/${AGENT_LABEL}.plist"
MENUBAR_PLIST="/Library/LaunchAgents/${MENUBAR_LABEL}.plist"
MENUBAR_APP="/usr/local/unity-gateway/UGMenuBar.app"
UG_PYTHON="/usr/local/unity-gateway/tools/unity-gateway/bin/python"
STATE_FILE="/Library/Application Support/UnityGateway/writer-state.json"
RUN_DIR="/private/var/run/unitygateway"
DAEMON_CONFIG_DIR="/private/etc/unitygateway-daemon"
LOG_DIR="/Library/Logs/UnityGateway"
CLAUDE_DIR="/Library/Application Support/ClaudeCode"
CODEX_DIR="/private/etc/codex"
POLICY_DIR="/private/etc/unitygateway"
DESKTOP_PLIST="/Library/Managed Preferences/com.anthropic.claudefordesktop.plist"

TMP_STAGE="$(/usr/bin/mktemp -d /private/tmp/ug-daemon-uninstall.XXXXXX)"
trap 'rm -rf "${TMP_STAGE}"' EXIT
chmod 0700 "${TMP_STAGE}"

if [ -x "${UG_PYTHON}" ]; then
  "${UG_PYTHON}" -I -m ucode.daemon.macos_install --out-dir "${TMP_STAGE}" --baselines-only || true
fi

ug_owns_desktop_plist() {
  [ -f "${DESKTOP_PLIST}" ] && [ ! -L "${DESKTOP_PLIST}" ] || return 1
  local ug_managed url helper
  ug_managed="$(/usr/bin/plutil -extract ugManaged raw -o - "${DESKTOP_PLIST}" 2>/dev/null || true)"
  url="$(/usr/bin/plutil -extract inferenceGatewayBaseUrl raw -o - "${DESKTOP_PLIST}" 2>/dev/null || true)"
  helper="$(/usr/bin/plutil -extract inferenceCredentialHelper raw -o - "${DESKTOP_PLIST}" 2>/dev/null || true)"
  [ "${ug_managed}" = "true" ] || [ "${ug_managed}" = "1" ] \
    || [ "${url}" = "https://prelogin.invalid" ] \
    || [[ "${helper}" == *"unity-gateway"* ]] \
    || [[ "${helper}" == *"UnityGateway"* ]]
}

if [ "${MODE}" = "--reset-user" ]; then
  /bin/launchctl bootout "system/${WRITER_LABEL}" 2>/dev/null || true
  if [ -f "${STATE_FILE}" ] && [ ! -L "${STATE_FILE}" ]; then
    rm -f "${STATE_FILE}"
  fi
  # Restore secret-free pre-login deny baselines so the previous user's policy is cleared.
  if [ -f "${TMP_STAGE}/baselines/claude_code_managed_settings.json" ] && [ -d "${CLAUDE_DIR}" ] && [ ! -L "${CLAUDE_DIR}" ]; then
    install -o root -g wheel -m 0644 \
      "${TMP_STAGE}/baselines/claude_code_managed_settings.json" \
      "${CLAUDE_DIR}/managed-settings.json"
  fi
  if [ -f "${TMP_STAGE}/baselines/codex_requirements.toml" ] && [ -d "${CODEX_DIR}" ] && [ ! -L "${CODEX_DIR}" ]; then
    install -o root -g wheel -m 0644 \
      "${TMP_STAGE}/baselines/codex_requirements.toml" \
      "${CODEX_DIR}/requirements.toml"
  fi
  if ug_owns_desktop_plist && [ -f "${TMP_STAGE}/baselines/claude_desktop.plist" ]; then
    install -o root -g wheel -m 0644 \
      "${TMP_STAGE}/baselines/claude_desktop.plist" \
      "${DESKTOP_PLIST}"
    /bin/chmod -a "user:${WRITER_USER} allow read,write,readattr" "${DESKTOP_PLIST}" 2>/dev/null || true
    /bin/chmod +a "user:${WRITER_USER} allow read,write,readattr" "${DESKTOP_PLIST}"
  fi
  rm -f "${POLICY_DIR}/managed-settings.json" "${POLICY_DIR}/agents-state.json"
  if [ -f "${WRITER_PLIST}" ]; then
    /bin/launchctl bootstrap system "${WRITER_PLIST}" || true
    /bin/launchctl kickstart -k "system/${WRITER_LABEL}" || true
  fi
  echo "Cleared daemon user binding and restored pre-login baselines."
  exit 0
fi

# Unload active GUI LaunchAgents if a user is logged in.
CONSOLE_USER="$(/usr/bin/stat -f '%Su' /dev/console 2>/dev/null || true)"
if [ -n "${CONSOLE_USER}" ] && [ "${CONSOLE_USER}" != "root" ] && [ "${CONSOLE_USER}" != "loginwindow" ]; then
  CONSOLE_UID="$(/usr/bin/id -u "${CONSOLE_USER}" 2>/dev/null || true)"
  if [ -n "${CONSOLE_UID}" ]; then
    /bin/launchctl bootout "gui/${CONSOLE_UID}/${AGENT_LABEL}" 2>/dev/null || true
    /bin/launchctl bootout "gui/${CONSOLE_UID}/${MENUBAR_LABEL}" 2>/dev/null || true
  fi
fi

/bin/launchctl bootout "system/${WRITER_LABEL}" 2>/dev/null || true

# Strip _ugwriter ACL entries from every provisioned policy directory and Desktop plist.
if [ -f "${TMP_STAGE}/policy_dirs.txt" ]; then
  while IFS= read -r dir; do
    [ -z "${dir}" ] && continue
    if [ -d "${dir}" ] && [ ! -L "${dir}" ]; then
      /bin/chmod -a "user:${WRITER_USER} allow list,search,readattr,add_file,delete_child" "${dir}" 2>/dev/null || true
    fi
  done < "${TMP_STAGE}/policy_dirs.txt"
fi
if [ -f "${DESKTOP_PLIST}" ] && [ ! -L "${DESKTOP_PLIST}" ]; then
  /bin/chmod -a "user:${WRITER_USER} allow read,write,readattr" "${DESKTOP_PLIST}" 2>/dev/null || true
fi

# Remove shell aliases added by the installer (only when both BEGIN and END markers exist).
for rc in /etc/zshrc /etc/bashrc; do
  [ -f "${rc}" ] || continue
  if /usr/bin/grep -q '^# BEGIN unity-gateway-daemon' "${rc}" \
     && /usr/bin/grep -q '^# END unity-gateway-daemon' "${rc}"; then
    /usr/bin/sed -i '' '/^# BEGIN unity-gateway-daemon/,/^# END unity-gateway-daemon/d' "${rc}"
  fi
done

rm -f "${WRITER_PLIST}" "${AGENT_PLIST}" "${MENUBAR_PLIST}" "${STATE_FILE}"
rm -rf "${RUN_DIR}" "${LOG_DIR}" "${DAEMON_CONFIG_DIR}" "${MENUBAR_APP}"

if [ "${MODE}" = "--purge-policies" ]; then
  rm -f "${CLAUDE_DIR}/managed-settings.json" \
        "${CODEX_DIR}/requirements.toml" \
        "${CODEX_DIR}/config.toml" \
        "${CODEX_DIR}/managed_config.toml" \
        "${CODEX_DIR}/ug-model-catalog.json" \
        "${POLICY_DIR}/managed-settings.json" \
        "${POLICY_DIR}/agents-state.json"
  rm -rf "${CLAUDE_DIR}/ucode-plugins"
  if ug_owns_desktop_plist; then
    rm -f "${DESKTOP_PLIST}"
  fi
fi

if id "${WRITER_USER}" >/dev/null 2>&1; then
  /usr/bin/dscl . -delete "/Users/${WRITER_USER}" || true
fi
if /usr/bin/dscl . -read "/Groups/${WRITER_USER}" >/dev/null 2>&1; then
  /usr/bin/dscl . -delete "/Groups/${WRITER_USER}" || true
fi

echo "Unity Gateway daemon uninstalled (mode: ${MODE})."
