#!/bin/bash
# Uninstall Unity Gateway and clean up its settings (works standalone or via MDM).
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin

dry_run=0
purge=0
skip=0
remove_tools=0
all_users=0
users=()
user_count=0
warnings=0
failures=0

usage() {
  printf '%s\n' \
    'Usage: sudo macos-uninstall.sh [--dry-run] [--purge-agent-settings] [--skip-revert] [--remove-mdm-tools] [--user NAME ... | --all-users]' \
    'Default: revert selected users and machine settings, remove ug-owned files, and uninstall ug (pass --all-users for unattended MDM runs).' \
    '--purge-agent-settings deletes all listed agent settings on the device, including user-authored Claude/Codex/Copilot/Gemini/Cursor configs, skills, Claude-3p profiles, .ucode backups, and machine-managed Claude/Codex configs. In Claude Desktop claude_desktop_config.json, it removes only ug entries and keeps your own servers and settings. Quit Claude Desktop before purging and reopen it afterward.' \
    '--skip-revert skips ug revert (preserving recovery state, shared managed files, and ug runtime unless --purge-agent-settings is also set; owned Desktop MDM policy is still cleaned up).' \
    '--remove-mdm-tools also removes MDM-installed companion tools (global npm @anthropic-ai/claude-code and @openai/codex under /usr/local, and symlinks into /usr/local/unity-gateway).'
}

warn() { printf 'WARNING: %s\n' "$*" >&2; warnings=$((warnings + 1)); }
fail() { warn "$@"; failures=$((failures + 1)); }

run() {
  printf '%s' "$( [ "$dry_run" -eq 1 ] && printf '[dry run] ' )"
  printf '%q ' "$@"; printf '\n'
  [ "$dry_run" -eq 1 ] || "$@"
}

remove() {
  local path parent
  for path in "$@"; do
    [ -e "$path" ] || [ -L "$path" ] || continue
    case "$path" in
      /etc/*) [ -d /private/etc ] && path="/private$path" ;;
      /var/*) [ -d /private/var ] && path="/private$path" ;;
    esac
    parent=${path%/*}
    while [ -n "$parent" ] && [ "$parent" != / ]; do
      if [ -L "$parent" ]; then fail "Leaving $path: linked parent $parent."; continue 2; fi
      parent=${parent%/*}
    done
    run rm -rf -- "$path" || fail "Could not remove $path."
  done
}

parse_args() {
  dry_run=0; purge=0; skip=0; remove_tools=0; all_users=0
  users=(); user_count=0
  # Jamf passes mount point, computer name and current user before script parameters.
  if [ "$#" -ge 3 ] && [[ "$1" != -* ]]; then shift 3; fi
  while [ "$#" -gt 0 ]; do
    case "$1" in
      '') ;;
      --help|-h) usage; exit 0 ;;
      --dry-run) dry_run=1 ;;
      --purge-agent-settings) purge=1 ;;
      --skip-revert) skip=1 ;;
      --remove-mdm-tools) remove_tools=1 ;;
      --all-users) all_users=1 ;;
      --user)
        [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != -* ]] || { usage >&2; exit 2; }
        users+=("$2"); user_count=$((user_count + 1)); shift
        ;;
      --user=*)
        local val=${1#--user=}
        [ -n "$val" ] && [[ "$val" != -* ]] || { usage >&2; exit 2; }
        users+=("$val"); user_count=$((user_count + 1))
        ;;
      '--user '*)
        local val=${1#--user }
        [ -n "$val" ] && [[ "$val" != -* ]] && [[ "$val" != *[[:space:]]* ]] || { usage >&2; exit 2; }
        users+=("$val"); user_count=$((user_count + 1))
        ;;
      *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
  done
  if [ "$all_users" -eq 1 ] && [ "$user_count" -gt 0 ]; then
    printf 'Use --user or --all-users, not both.\n' >&2
    exit 2
  fi
}

resolve_user_home() {
  local user=$1 home=
  if command -v dscacheutil >/dev/null 2>&1; then
    home=$(dscacheutil -q user -a name "$user" 2>/dev/null | awk '/^dir: /{sub(/^dir: /, ""); print; exit}' || true)
  fi
  if [ -z "$home" ] && command -v dscl >/dev/null 2>&1 && command -v plutil >/dev/null 2>&1; then
    home=$(dscl -plist . -read "/Users/$user" NFSHomeDirectory 2>/dev/null \
      | plutil -extract 'dsAttrTypeStandard:NFSHomeDirectory.0' raw - 2>/dev/null || true)
  fi
  printf '%s' "$home"
}

user_command() {
  local user=$1 home=$2; shift 2
  run /usr/bin/sudo -H -u "$user" /usr/bin/env -i "HOME=$home" "USER=$user" "LOGNAME=$user" \
    "PATH=$home/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" "$@"
}

user_has_ug_command() {
  local user=$1 home=$2
  /usr/bin/sudo -H -u "$user" /usr/bin/env -i "HOME=$home" "USER=$user" "LOGNAME=$user" \
    "PATH=$home/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
    /bin/sh -c 'command -v ug >/dev/null 2>&1'
}

user_has_ug_state() {
  local home=$1 check_path
  for check_path in "$home/.ucode" "$home/.claude/ucode-settings.json" "$home/.claude.json.ug.lock" \
    "$home/.codex/ucode.config.toml" "$home/.copilot/ucode.env" \
    "$home/.copilot/ucode-mcp-config.json" "$home/.copilot/ug-providers-"*.json \
    "$home/.gemini/ucode.env" "$home/Library/LaunchAgents/com.databricks.ug-background.plist" \
    "$home/Library/LaunchAgents/com.databricks.ug-login.plist" \
    "$home/Library/LaunchAgents/com.databricks.ug-codex-otel.plist"; do
    if [ -e "$check_path" ] || [ -L "$check_path" ]; then return 0; fi
  done
  return 1
}

# Return 0 if path has no extended ACL granting write-class rights to a non-root principal.
acl_safe() {
  local p=$1 acl_out
  [ "$(uname -s)" = Darwin ] || return 0
  acl_out=$(ls -led "$p" 2>/dev/null || true)
  # Mode column ends with '+' only when an extended ACL is present.
  case "${acl_out%% *}" in
    *+) ;;
    *) return 0 ;;
  esac
  # Reject any non-root allow ACE granting write, append, delete, or security-change rights.
  if printf '%s\n' "$acl_out" | awk '
    NR == 1 { next }
    /^[[:space:]]*[0-9]+:[[:space:]]/ {
      if ($0 ~ /allow/ && $0 !~ /user:root[[:space:]]/ &&
          $0 ~ /(write|append|delete|add_file|add_subdirectory|writeattr|writeextattr|writesecurity|chown)/) {
        exit 1
      }
    }
  '; then
    return 0
  fi
  return 1
}

list_local_users() {
  local listed=0 user uid home
  if command -v dscl >/dev/null 2>&1; then
    while read -r user uid; do
      [ -n "$user" ] && [ -n "$uid" ] || continue
      case "$uid" in *[!0-9]*) continue ;; esac
      [ "$uid" -ge 500 ] || continue
      case "$user" in _*|root|nobody|daemon) continue ;; esac
      printf '%s\n' "$user"
      listed=1
    done < <(dscl . -list /Users UniqueID 2>/dev/null || true)
  fi
  if [ "$listed" -eq 0 ]; then
    for home in /Users/*; do
      [ -d "$home" ] && [ ! -L "$home" ] || continue
      user=${home##*/}
      [ "$user" != Shared ] || continue
      if id -u "$user" >/dev/null 2>&1; then printf '%s\n' "$user"; fi
    done
  fi
}

policy_file_has_ug_ref() {
  local p=$1
  [ -e "$p" ] || [ -L "$p" ] || return 1
  # Treat linked or unreadable policy files conservatively as potentially referencing UG so purge does not strip dependencies.
  if [ -L "$p" ] || [ ! -f "$p" ] || [ ! -r "$p" ]; then return 0; fi
  grep -qE 'ucode-plugins|ug-model-catalog|/usr/local/unity-gateway/|/usr/local/bin/ug([^a-zA-Z0-9_-]|$)|(^|[^a-zA-Z0-9_-])ug[[:space:]]+(auth-token|mcp-proxy|claude|codex|copilot|gemini|opencode|kilo|pi)|^# Generated by Unity Gateway' "$p" 2>/dev/null
}

# GitHub Copilot's device managed settings, where `ug configure` points copilotInferenceUrl at the
# user's background service. Every Copilot client on the device sends its built-in model turns there, so the
# key must go before the service does. Only a URL ug wrote for the user's seat relay (on the user's port) is
# removed; other keys stay.
copilot_managed_settings='/Library/Application Support/GitHubCopilot/managed-settings.json'
strip_ug_copilot_inference_url() {
  local home=$1 config="$1/.ucode/background-service.json"
  # An earlier ug named it login-service.json.
  [ -e "$config" ] || config="$1/.ucode/login-service.json"
  [ -f "$copilot_managed_settings" ] && [ ! -L "$copilot_managed_settings" ] || return 0
  [ -f "$config" ] && [ ! -L "$config" ] || return 0
  grep -q copilotInferenceUrl "$copilot_managed_settings" 2>/dev/null || return 0
  if ! command -v python3 >/dev/null 2>&1; then
    fail "Cannot check $copilot_managed_settings without python3; remove its copilotInferenceUrl if it points at 127.0.0.1."
    return 0
  fi
  if [ "$dry_run" -eq 1 ]; then
    printf '[dry run] would remove ug'"'"'s copilotInferenceUrl from %s if it matches %s\n' "$copilot_managed_settings" "$config"
    return 0
  fi
  python3 - "$copilot_managed_settings" "$config" <<'PY' || fail "Could not update $copilot_managed_settings."
import json, os, sys, tempfile
settings_path, config_path = sys.argv[1], sys.argv[2]
try:
    settings = json.load(open(settings_path, encoding="utf-8"))
    config = json.load(open(config_path, encoding="utf-8"))
    listeners = config["listeners"]
    port = int(config["port"])
except Exception:
    sys.exit(0)
urls = set()
if "copilot-seat-relay" in listeners:
    urls.add(f"http://127.0.0.1:{port}/copilot-seat-relay")
for name in ("copilot-seat-relay", "copilot-app-relay"):
    args = (listeners.get(name) or {}).get("args") or {}
    for key in ("legacy_secret", "secret"):
        if isinstance(args.get(key), str):
            urls.add(f"http://127.0.0.1:{port}/{args[key]}")
if not isinstance(settings, dict) or settings.get("copilotInferenceUrl") not in urls:
    sys.exit(0)
del settings["copilotInferenceUrl"]
if not settings:
    os.remove(settings_path)
    sys.exit(0)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(settings_path))
with os.fdopen(fd, "w", encoding="utf-8") as handle:
    handle.write(json.dumps(settings, indent=2) + "\n")
os.chmod(tmp, 0o644)
os.replace(tmp, settings_path)
PY
}

strip_ug_claude_desktop_mcp() {
  local path="$1/Library/Application Support/Claude/claude_desktop_config.json" preview=${2:-0} python
  [ -e "$path" ] || [ -L "$path" ] || return 0
  if [ -L "$path" ] || [ ! -f "$path" ]; then
    printf 'WARNING: Leaving non-regular Claude Desktop configuration at %s.\n' "$path" >&2
    return 0
  fi
  if ! python=$(command -v python3); then
    printf 'WARNING: Cannot clean Claude Desktop MCP entries in %s without python3; leaving it untouched.\n' "$path" >&2
    return 0
  fi
  "$python" -I - "$path" "$preview" "$1" <<'PY' || printf 'WARNING: Could not clean Claude Desktop MCP entries in %s.\n' "$path" >&2
import errno, fcntl, json, ntpath, os, re, stat, sys, tempfile, time
from contextlib import ExitStack
from pathlib import Path
path, preview, home = sys.argv[1:]
tmp = None
def reject_constant(value):
    raise ValueError(f"Non-finite JSON value: {value}")
try:
    with ExitStack() as stack:
        if preview != "1":
            lock_path = Path(home) / ".ucode" / "claude-desktop-mcp.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context(lock_path.open("a+b"))
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for ug's Desktop MCP lock") from exc
                    time.sleep(0.05)
            stack.callback(fcntl.flock, lock, fcntl.LOCK_UN)
        metadata = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("configuration is not a regular file")
        original = Path(path).read_bytes()
        config = json.loads(original.decode("utf-8-sig"), parse_constant=reject_constant)
        json.dumps(config, allow_nan=False)
        if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
            raise ValueError("the root and mcpServers must be JSON objects")
        servers = config.get("mcpServers", {})
        owned = []
        for name, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            command, args = entry.get("command"), entry.get("args")
            if (isinstance(command, str) and isinstance(args, list) and args
                    and args[0] == "mcp-proxy"
                    and re.fullmatch(r"(?:ug|ucode)(?:\.(?:exe|cmd|bat))?", ntpath.basename(command), re.I)):
                owned.append(name)
        if not owned:
            sys.exit(0)
        print("Quit Claude Desktop before editing its MCP configuration; reopen it after the change.")
        if preview == "1":
            print(f"[dry run] Would remove ug MCP entries from {path}: {', '.join(owned)}")
            sys.exit(0)
        for name in owned:
            del servers[name]
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".claude-desktop-ug-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2, allow_nan=False)
            handle.write("\n")
        os.chmod(tmp, stat.S_IMODE(metadata.st_mode))
        if Path(path).is_symlink() or Path(path).read_bytes() != original:
            raise ValueError("configuration changed during cleanup; quit Claude Desktop and retry")
        os.replace(tmp, path)
except (OSError, ValueError) as exc:
    print(f"WARNING: Could not clean Claude Desktop configuration at {path}: {exc}", file=sys.stderr)
finally:
    if tmp is not None and os.path.exists(tmp):
        os.unlink(tmp)
PY
}

# Extract exact published paths from agents-state.json (agents.*.paths), matching Windows Get-PublishedManagedPaths.
extract_published_paths() {
  local marker_path=$1
  [ -f "$marker_path" ] && [ ! -L "$marker_path" ] || return 0
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import json, sys
try:
    doc = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
agents = doc.get("agents")
if isinstance(agents, dict):
    for info in agents.values():
        if isinstance(info, dict):
            for p in info.get("paths") or []:
                if isinstance(p, str) and p:
                    print(p)
' "$marker_path" 2>/dev/null || true
  fi
}

# Return 0 only if UG owns the whole shared policy file (generated header or listed in agents.*.paths).
policy_file_fully_owned_by_ug() {
  local p=$1 published_paths=$2
  [ -f "$p" ] && [ ! -L "$p" ] || return 1
  if head -n 1 "$p" 2>/dev/null | grep -q '^# Generated by Unity Gateway'; then
    return 0
  fi
  if [ -n "$published_paths" ] && printf '%s\n' "$published_paths" | grep -qxF "$p"; then
    return 0
  fi
  return 1
}

# Do not execute a user-writable ug, uv, or npm executable as root.
trusted_binary() {
  local path=$1 raw_dir dir info owner mode target count=0
  while :; do
    # Validate unresolved ancestor directories before resolving symlinks so a writable
    # intermediate directory cannot redirect the chain.
    raw_dir=${path%/*}
    [ -n "$raw_dir" ] || raw_dir=/
    while :; do
      info=$(stat -f '%u %Lp' "$raw_dir" 2>/dev/null) || return 1
      owner=${info%% *}; mode=${info#* }
      [ "$owner" = 0 ] && [ $((8#$mode & 8#22)) -eq 0 ] && acl_safe "$raw_dir" || return 1
      [ "$raw_dir" = / ] && break
      raw_dir=${raw_dir%/*}; [ -n "$raw_dir" ] || raw_dir=/
    done
    dir=$(cd -P "${path%/*}" 2>/dev/null && pwd) || return 1
    path=$dir/${path##*/}
    while :; do
      info=$(stat -f '%u %Lp' "$dir" 2>/dev/null) || return 1
      owner=${info%% *}; mode=${info#* }
      [ "$owner" = 0 ] && [ $((8#$mode & 8#22)) -eq 0 ] && acl_safe "$dir" || return 1
      [ "$dir" = / ] && break
      dir=${dir%/*}; [ -n "$dir" ] || dir=/
    done
    if [ -L "$path" ]; then
      count=$((count + 1)); [ "$count" -le 16 ] || return 1
      target=$(readlink "$path") || return 1
      case "$target" in /*) path=$target ;; *) path=${path%/*}/$target ;; esac
    else
      [ -f "$path" ] && [ -x "$path" ] || return 1
      info=$(stat -f '%u %Lp' "$path" 2>/dev/null) || return 1
      owner=${info%% *}; mode=${info#* }
      [ "$owner" = 0 ] && [ $((8#$mode & 8#22)) -eq 0 ] && acl_safe "$path" || return 1
      return 0
    fi
  done
}

strip_rc_block() {
  local rc=$1
  [ -f "$rc" ] && [ ! -L "$rc" ] || return 0
  if ! awk '/^# BEGIN unity-gateway/ { if (inside) exit 1; inside=1; next } /^# END unity-gateway/ { if (!inside) exit 1; inside=0 } { next } END { if (inside) exit 1 }' "$rc"; then
    fail "Malformed unity-gateway markers in $rc; left unchanged."
    return 0
  fi
  if grep -q '^# BEGIN unity-gateway' "$rc"; then
    if [ "$dry_run" -eq 1 ]; then
      printf '[dry run] Strip unity-gateway block from %s\n' "$rc"
    elif [ "$(uname -s)" = Darwin ]; then
      sed -i '' '/^# BEGIN unity-gateway/,/^# END unity-gateway/d' "$rc" || fail "Could not update $rc."
    else
      sed -i '/^# BEGIN unity-gateway/,/^# END unity-gateway/d' "$rc" || fail "Could not update $rc."
    fi
  fi
}

# Return codes: 0 = owned and cleaned (caller may remove helpers), 2 = foreign (leave Desktop files untouched, do not block ug uninstall), 1 = error (retain runtime).
remove_owned_desktop_plist() {
  local plist=${1:-/Library/Managed Preferences/com.anthropic.claudefordesktop.plist}
  local expected_helper=${2:-/Library/Application Support/UnityGateway/claude-desktop-mdm/ug}
  local org_plugin=${3:-/Library/Application Support/Claude/org-plugins/ug}
  local helper=
  if [ ! -e "$plist" ] && [ ! -L "$plist" ]; then
    # Without a Desktop plist, only remove org-plugins/ug if both UG's helper and UG's generated plugin manifest exist; otherwise treat as foreign.
    if [ -e "$org_plugin" ]; then
      if [ ! -e "$expected_helper" ] || [ ! -f "$org_plugin/.claude-plugin/plugin.json" ] || \
        ! grep -q '"0\.0\.0-ug-' "$org_plugin/.claude-plugin/plugin.json" 2>/dev/null || \
        ! grep -q 'Unity Gateway' "$org_plugin/.claude-plugin/plugin.json" 2>/dev/null; then
        warn "Existing $org_plugin lacks a Desktop policy or UG plugin manifest; leaving foreign Desktop files intact."
        return 2
      fi
    fi
    return 0
  fi
  if ! command -v plutil >/dev/null 2>&1; then
    fail "Cannot inspect $plist without plutil; leaving it untouched."
    return 1
  fi
  if ! plutil -lint "$plist" >/dev/null 2>&1; then
    fail "Cannot parse $plist with plutil; leaving Desktop helpers intact."
    return 1
  fi
  helper=$(plutil -extract inferenceCredentialHelper raw -o - "$plist" 2>/dev/null || true)
  if [ "$helper" = "$expected_helper" ]; then
    # Remove org-plugins/ug BEFORE deleting the ownership witness (plist + helper) so transient failures can retry.
    if [ -e "$org_plugin" ] || [ -L "$org_plugin" ]; then
      remove "$org_plugin"
      if [ "$dry_run" -eq 0 ] && { [ -e "$org_plugin" ] || [ -L "$org_plugin" ]; }; then
        fail "Desktop org plugin $org_plugin still exists; keeping Desktop policy witness for retry."
        return 1
      fi
    fi
    remove "$plist"
    if [ "$dry_run" -eq 0 ] && { [ -e "$plist" ] || [ -L "$plist" ]; }; then
      fail "Desktop policy $plist still exists after removal; leaving Desktop helpers intact."
      return 1
    fi
    return 0
  fi
  warn "Leaving $plist: inferenceCredentialHelper does not belong to Unity Gateway."
  return 2
}

main() {
  parse_args "$@"
  [ "$(id -u)" -eq 0 ] || { printf 'Run this script as root with sudo.\n' >&2; exit 1; }

  local user home uid i
  if [ "$all_users" -eq 1 ]; then
    while IFS= read -r user; do
      [ -n "$user" ] || continue
      users+=("$user"); user_count=$((user_count + 1))
    done < <(list_local_users)
  elif [ "$user_count" -eq 0 ]; then
    user=${SUDO_USER:-}
    if [ -z "$user" ] || [ "$user" = root ]; then user=$(stat -f %Su /dev/console 2>/dev/null || true); fi
    if [ -n "$user" ] && [ "$user" != root ] && [ "$user" != loginwindow ]; then
      users+=("$user"); user_count=$((user_count + 1))
    else
      # Unattended MDM run with no console user (e.g. loginwindow): fall back to all local users like Windows SYSTEM.
      all_users=1
      while IFS= read -r user; do
        [ -n "$user" ] || continue
        users+=("$user"); user_count=$((user_count + 1))
      done < <(list_local_users)
    fi
  fi
  if [ "$user_count" -eq 0 ]; then warn 'No target users found; use --user or --all-users to clean user profiles.'; fi

  # Resolve homes using the account directory rather than the caller's HOME.
  local explicit_users=0
  [ "$all_users" -eq 0 ] && [ "$user_count" -gt 0 ] && explicit_users=1
  local homes=() uids=() valid_users=() user_revert_ok=() valid_count=0
  for user in "${users[@]+"${users[@]}"}"; do
    case "$user" in ''|root|*[!a-zA-Z0-9_.-]*)
      if [ "$explicit_users" -eq 1 ]; then fail "Invalid user: $user"; else warn "Skipping invalid user: $user"; fi
      continue
      ;;
    esac
    uid=$(id -u "$user" 2>/dev/null || true)
    home=$(resolve_user_home "$user")
    if [ -z "$uid" ] || [ "$uid" -lt 500 ] || [ -z "$home" ] || [ "$home" = / ] || [ ! -d "$home" ] || [ -L "$home" ]; then
      if [ "$explicit_users" -eq 1 ]; then fail "Cannot resolve a real home for $user."; else warn "Cannot resolve a real home for $user; skipped."; fi
      continue
    fi
    valid_users+=("$user"); homes+=("$home"); uids+=("$uid"); user_revert_ok+=(0); valid_count=$((valid_count + 1))
  done

  local root_ug= candidate
  for candidate in /usr/local/unity-gateway/tools/unity-gateway/bin/ug /usr/local/bin/ug /var/root/.local/bin/ug; do
    if trusted_binary "$candidate"; then
      root_ug=$candidate
      break
    elif [ -e "$candidate" ] || [ -L "$candidate" ]; then
      warn "Skipping untrusted machine ug at $candidate (parent directory or binary is not root-owned and non-writable, e.g. Homebrew-owned /usr/local/bin)."
    fi
  done

  local prefix=/usr/local/unity-gateway had_mdm_prefix=0
  if [ -e "$prefix/tools" ] || [ -e "$prefix/codex" ] || [ -f "$prefix/uninstalled-mdm-tools.json" ]; then had_mdm_prefix=1; fi
  local agents_state_snapshot=
  agents_state_snapshot=$(extract_published_paths /etc/unitygateway/agents-state.json)

  local has_machine_state=0 check_path
  for check_path in /var/root/.ucode /etc/unitygateway/managed-settings.json /etc/unitygateway/agents-state.json \
    '/Library/Application Support/UnityGateway/claude-desktop-mdm/ug' \
    '/Library/Application Support/UnityGateway/claude-desktop-mdm/otel-headers.sh' \
    '/Library/Application Support/ClaudeCode/ucode-plugins' \
    /usr/local/unity-gateway/tools; do
    if [ -e "$check_path" ] || [ -L "$check_path" ]; then has_machine_state=1; break; fi
  done
  if [ "$has_machine_state" -eq 0 ]; then
    for check_path in '/Library/Application Support/ClaudeCode/managed-settings.json' \
      /etc/codex/managed_config.toml /etc/codex/requirements.toml /etc/codex/config.toml; do
      if policy_file_has_ug_ref "$check_path"; then
        has_machine_state=1
        break
      fi
    done
  fi

  local machine_revert_ok=0 machine_fallback=0 user_has_state
  if [ "$skip" -eq 1 ]; then
    warn 'Revert skipped; shared agent settings may still reference ug.'
  elif [ "$dry_run" -eq 1 ]; then
    if [ -n "$root_ug" ]; then
      run /usr/bin/env -i HOME=/var/root PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin "$root_ug" revert
      machine_revert_ok=1
    elif [ "$has_machine_state" -eq 0 ]; then
      printf '[dry run] No trusted machine ug or remaining machine UG state found; already uninstalled.\n'
      machine_revert_ok=1
    else
      printf '[dry run] No trusted machine ug found; fallback preserves unrelated shared managed settings and retains recovery state.\n'
      machine_fallback=1
    fi
    for ((i=0; i<valid_count; i++)); do
      strip_ug_copilot_inference_url "${homes[$i]}"
      if user_has_ug_command "${valid_users[$i]}" "${homes[$i]}"; then
        user_command "${valid_users[$i]}" "${homes[$i]}" /bin/sh -c 'command -v ug >/dev/null && UG_SKIP_OS_SETTINGS=1 ug revert </dev/null'
        user_revert_ok[$i]=1
      elif ! user_has_ug_state "${homes[$i]}"; then
        user_revert_ok[$i]=1
      else
        printf '[dry run] ug not found for %s; ~/.ucode and ug runtime would be retained unless --purge-agent-settings is set.\n' "${valid_users[$i]}"
      fi
    done
  else
    # Revert machine-wide MDM/published settings first so per-user `ug revert` does not hit root-only files.
    if [ -n "$root_ug" ]; then
      if run /usr/bin/env -i HOME=/var/root PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin "$root_ug" revert </dev/null; then
        local residual_policy=0
        if [ -e /etc/unitygateway/agents-state.json ]; then
          residual_policy=1
        else
          for check_path in '/Library/Application Support/ClaudeCode/managed-settings.json' \
            /etc/codex/managed_config.toml /etc/codex/requirements.toml /etc/codex/config.toml; do
            if policy_file_has_ug_ref "$check_path"; then residual_policy=1; break; fi
          done
        fi
        if [ "$residual_policy" -eq 1 ]; then
          machine_fallback=1
          if [ "$purge" -eq 1 ]; then
            warn 'Machine ug revert exited 0 but UG policy references or agents-state.json still remain; running purge sweep.'
          else
            fail 'Machine ug revert exited 0 but UG policy references or agents-state.json still remain; retaining recovery state and runtime.'
          fi
        else
          machine_revert_ok=1
        fi
      else
        machine_fallback=1
        if [ "$purge" -eq 1 ]; then
          warn 'Machine ug revert failed; continuing with --purge-agent-settings.'
        else
          fail 'Machine ug revert failed; using ownership-aware fallback.'
        fi
      fi
    elif [ "$has_machine_state" -eq 0 ]; then
      machine_revert_ok=1
    else
      machine_fallback=1
      if [ "$purge" -eq 1 ]; then
        warn 'No trusted machine ug found; continuing with --purge-agent-settings.'
      else
        fail 'No trusted machine ug found; using ownership-aware fallback.'
      fi
    fi
    for ((i=0; i<valid_count; i++)); do
      strip_ug_copilot_inference_url "${homes[$i]}"
      # Machine revert already ran as root; pass UG_SKIP_OS_SETTINGS=1 so per-user revert never attempts sudo -n.
      if user_command "${valid_users[$i]}" "${homes[$i]}" /bin/sh -c 'command -v ug >/dev/null && UG_SKIP_OS_SETTINGS=1 ug revert </dev/null'; then
        user_revert_ok[$i]=1
      elif ! user_has_ug_state "${homes[$i]}"; then
        user_revert_ok[$i]=1
      else
        if [ "$purge" -eq 1 ]; then
          warn "ug revert failed or ug is missing for ${valid_users[$i]}; continuing with --purge-agent-settings."
        else
          fail "ug revert failed or ug is missing for ${valid_users[$i]}; keeping ~/.ucode recovery state."
        fi
      fi
    done
  fi

  local remove_user_ucode retained_user_state=0
  for ((i=0; i<valid_count; i++)); do
    user=${valid_users[$i]} home=${homes[$i]} uid=${uids[$i]}
    # The service is about to stop, so its URL can't stay behind, even with --skip-revert.
    strip_ug_copilot_inference_url "$home"
    if [ "$purge" -eq 1 ]; then
      if [ "$dry_run" -eq 1 ]; then
        strip_ug_claude_desktop_mcp "$home" 1
      else
        user_command "$user" "$home" /bin/bash -c "$(declare -f strip_ug_claude_desktop_mcp); strip_ug_claude_desktop_mcp \"\$HOME\"" \
          || warn "Could not clean Claude Desktop MCP entries for $user; continuing uninstall."
      fi
    fi
    for label in com.databricks.ug-background com.databricks.ug-login com.databricks.ug-codex-otel; do
      if launchctl print "gui/$uid/$label" >/dev/null 2>&1; then
        run launchctl bootout "gui/$uid/$label" || fail "Could not unload $label for $user."
      fi
    done
    remove_user_ucode=0
    if [ -e "$home/.ucode/managed-backups/manifest.json" ] && [ "${user_revert_ok[$i]}" -eq 0 ]; then
      fail "User $user has machine-file backups in $home/.ucode/managed-backups; run 'ug revert' interactively as $user before uninstalling."
      retained_user_state=1
    elif [ "${user_revert_ok[$i]}" -eq 1 ] || [ "$purge" -eq 1 ]; then
      remove_user_ucode=1
    else
      if user_has_ug_state "$home"; then
        warn "Keeping UG state in $home for $user because ug revert did not succeed."
        retained_user_state=1
      fi
    fi
    # Run file cleanup as the user so links in a home cannot redirect root's deletions.
    user_command "$user" "$home" /bin/sh -c '
      set -e
      remove_ucode=$1
      purge_all=$2
      skip_flag=$3
      # The ug LaunchAgent plists hold no recovery backups; remove them on revert, purge, or skip.
      if [ "$remove_ucode" = 1 ] || [ "$skip_flag" = 1 ]; then
        for plist in "$HOME/Library/LaunchAgents/com.databricks.ug-background.plist" \
          "$HOME/Library/LaunchAgents/com.databricks.ug-login.plist" \
          "$HOME/Library/LaunchAgents/com.databricks.ug-codex-otel.plist"; do
          [ ! -e "$plist" ] && [ ! -L "$plist" ] || rm -rf -- "$plist"
        done
      fi
      if [ "$remove_ucode" = 1 ]; then
        for path in "$HOME/.ucode" "$HOME/.claude/ucode-settings.json" "$HOME/.claude.json.ug.lock" \
          "$HOME/.codex/ucode.config.toml" "$HOME/.copilot/ucode.env" "$HOME/.copilot/ucode-mcp-config.json" \
          "$HOME/.copilot/ug-providers-"*.json "$HOME/.gemini/ucode.env"; do
          [ ! -e "$path" ] && [ ! -L "$path" ] || rm -rf -- "$path"
        done
      fi
      if [ "$purge_all" = 1 ]; then
        if command -v code >/dev/null 2>&1; then code --uninstall-extension databricks.unity-gateway || :; fi
        for path in "$HOME/.claude/settings.json" "$HOME/.claude/settings.local.json" "$HOME/.claude/skills" \
          "$HOME/.claude.json" "$HOME/Library/Application Support/Claude-3p" "$HOME/.codex/config.toml" \
          "$HOME/.codex/skills" "$HOME/.copilot/mcp-config.json" "$HOME/.genie/config.toml" \
          "$HOME/.gemini/config/skills.json" \
          "$HOME/.gemini/config/mcp_config.json" "$HOME/.cursor/mcp.json" "$HOME/.agents/skills" \
          "$HOME/.vscode/extensions/databricks.unity-gateway-"* "$HOME/.vscode-insiders/extensions/databricks.unity-gateway-"*; do
          [ ! -e "$path" ] && [ ! -L "$path" ] || rm -rf -- "$path"
        done
      fi
    ' sh "$remove_user_ucode" "$purge" "$skip" || fail "Could not remove all user files for $user."
    if [ "$remove_user_ucode" -eq 1 ]; then
      user_command "$user" "$home" /bin/sh -c '
        if command -v uv >/dev/null 2>&1; then
          unset UV_TOOL_DIR UV_TOOL_BIN_DIR UV_PYTHON_INSTALL_DIR
          installed=$(uv tool list 2>/dev/null || true)
          rc=0
          for package in unity-gateway ucode; do
            if printf "%s\n" "$installed" | grep -qE "^${package} "; then
              uv tool uninstall "$package" || rc=1
            fi
          done
          exit "$rc"
        fi
      ' || fail "Could not uninstall user uv tools for $user; check their uv tool installs."
    fi
  done

  # Remove Desktop org plugin + owned policy before deleting known UG helper files.
  local desktop_policy_ok=1 desktop_rc=0
  remove_owned_desktop_plist || desktop_rc=$?
  if [ "$desktop_rc" -eq 0 ]; then
    remove '/Library/Application Support/Claude/org-plugins/ug'
    if [ "$dry_run" -eq 0 ] && { [ -e '/Library/Application Support/Claude/org-plugins/ug' ] || [ -L '/Library/Application Support/Claude/org-plugins/ug' ]; }; then
      desktop_policy_ok=0
      fail 'Desktop org plugin still exists; keeping Desktop helper files for retry.'
    else
      remove '/Library/Application Support/UnityGateway/claude-desktop-mdm/ug' \
        '/Library/Application Support/UnityGateway/claude-desktop-mdm/otel-headers.sh'
      if [ -d '/Library/Application Support/UnityGateway/claude-desktop-mdm' ] && [ ! -L '/Library/Application Support/UnityGateway/claude-desktop-mdm' ]; then
        run rmdir '/Library/Application Support/UnityGateway/claude-desktop-mdm' 2>/dev/null || true
      fi
      if [ -d '/Library/Application Support/UnityGateway' ] && [ ! -L '/Library/Application Support/UnityGateway' ]; then
        run rmdir '/Library/Application Support/UnityGateway' 2>/dev/null || true
      fi
    fi
  elif [ "$desktop_rc" -eq 2 ]; then
    # Foreign Desktop policy/plugin does not depend on UG; leave it intact and continue uninstalling UG.
    warn 'Preserving foreign Claude Desktop policy and org plugin; continuing Unity Gateway uninstall.'
  else
    desktop_policy_ok=0
    warn 'Keeping /Library/Application Support/UnityGateway and Claude Desktop org plugin because Desktop policy could not be removed.'
  fi
  local retained_machine_state=0 retained_active_policy_ref=0
  local kept_claude_policy=0 kept_codex_policy=0 shared
  if [ "$purge" -eq 1 ] && [ "$machine_revert_ok" -eq 0 ]; then
    # Inspect and purge only fully UG-owned shared policy files BEFORE removing plugin/catalog/ownership dependencies.
    for shared in '/Library/Application Support/ClaudeCode/managed-settings.json' \
      /etc/codex/managed_config.toml /etc/codex/requirements.toml /etc/codex/config.toml \
      '/Library/Application Support/kilo/kilo.json'; do
      [ -e "$shared" ] || [ -L "$shared" ] || continue
      if policy_file_fully_owned_by_ug "$shared" "$agents_state_snapshot"; then
        remove "$shared"
        if [ "$dry_run" -eq 0 ] && { [ -e "$shared" ] || [ -L "$shared" ]; }; then
          retained_active_policy_ref=1
          case "$shared" in
            *ClaudeCode*) kept_claude_policy=1 ;;
            */etc/codex/*) kept_codex_policy=1 ;;
          esac
        fi
      elif policy_file_has_ug_ref "$shared"; then
        fail "Leaving shared policy file $shared (contains UG references alongside non-UG admin policy); retaining ug runtime so agents keep working until UG fields are removed."
        retained_active_policy_ref=1
        case "$shared" in
          *ClaudeCode*) kept_claude_policy=1 ;;
          */etc/codex/*) kept_codex_policy=1 ;;
        esac
      else
        warn "Leaving shared policy file $shared (no Unity Gateway markers found)."
      fi
    done
    if [ "$kept_codex_policy" -eq 0 ]; then
      remove /etc/codex/ug-model-catalog.json
    else
      warn 'Keeping /etc/codex/ug-model-catalog.json because a preserved Codex policy may still reference it.'
    fi
  elif [ "$machine_fallback" -eq 1 ] || [ "$skip" -eq 1 ]; then
    for shared in '/Library/Application Support/ClaudeCode/managed-settings.json' \
      /etc/codex/managed_config.toml /etc/codex/requirements.toml /etc/codex/config.toml \
      '/Library/Application Support/kilo/kilo.json'; do
      if [ -e "$shared" ] || [ -L "$shared" ]; then
        warn "Leaving shared policy file $shared (revert did not run or failed; remove manually or re-run with --purge-agent-settings)."
        retained_machine_state=1
      fi
    done
  fi
  if [ "$machine_revert_ok" -eq 1 ] || { [ "$purge" -eq 1 ] && [ "$retained_active_policy_ref" -eq 0 ]; }; then
    # Leave /etc/codex/ug-model-catalog.json cleanup to ownership-aware ug revert unless purging above.
    remove /var/root/.ucode /etc/unitygateway/managed-settings.json /etc/unitygateway/agents-state.json
    if [ "$kept_claude_policy" -eq 0 ]; then
      remove '/Library/Application Support/ClaudeCode/ucode-plugins'
    else
      warn 'Keeping /Library/Application Support/ClaudeCode/ucode-plugins because a preserved Claude policy may still reference it.'
    fi
  else
    # Keep ownership records, ucode-plugins, and managed-settings.json alongside preserved shared policies.
    if [ -e /var/root/.ucode ]; then
      warn 'Keeping /var/root/.ucode because machine policy cleanup did not complete.'
      retained_machine_state=1
    fi
    if [ -e /etc/unitygateway/agents-state.json ]; then
      warn 'Keeping /etc/unitygateway/agents-state.json because machine policy cleanup did not complete.'
      retained_machine_state=1
    fi
    if [ -e /etc/unitygateway/managed-settings.json ]; then
      warn 'Keeping /etc/unitygateway/managed-settings.json because machine policy cleanup did not complete.'
      retained_machine_state=1
    fi
    if [ -e '/Library/Application Support/ClaudeCode/ucode-plugins' ]; then
      warn 'Keeping /Library/Application Support/ClaudeCode/ucode-plugins because shared Claude policy may still reference it.'
      retained_machine_state=1
    fi
  fi
  if [ -d /etc/unitygateway ] && [ ! -L /etc/unitygateway ]; then run rmdir /etc/unitygateway 2>/dev/null || true; fi

  local rc
  for rc in /etc/zshrc /etc/bashrc; do strip_rc_block "$rc"; done

  # Always check unselected local accounts (including homes outside /Users) so removing ug does not strand configs.
  local other_user other_home other_uid is_selected j
  while IFS= read -r other_user; do
    case "$other_user" in ''|root|*[!a-zA-Z0-9_.-]*) continue ;; esac
    other_uid=$(id -u "$other_user" 2>/dev/null || true)
    other_home=$(resolve_user_home "$other_user")
    [ -n "$other_uid" ] && [ "$other_uid" -ge 500 ] && [ -n "$other_home" ] && [ "$other_home" != / ] && [ -d "$other_home" ] && [ ! -L "$other_home" ] || continue
    is_selected=0
    for ((j=0; j<valid_count; j++)); do
      if [ "${homes[$j]}" = "$other_home" ]; then is_selected=1; break; fi
    done
    [ "$is_selected" -eq 0 ] || continue
    if user_has_ug_state "$other_home"; then
      warn "Unselected user profile $other_home still has UG state; keeping ug runtime (re-run with --all-users to clean all profiles)."
      retained_user_state=1
    fi
  done < <(list_local_users)

  # Keep the ug runtime if Desktop policy, active policy refs, uncleaned user state, or recovery state depends on it.
  local retain_runtime=0
  if [ "$desktop_policy_ok" -eq 0 ] || [ "$retained_active_policy_ref" -eq 1 ] || [ "$retained_user_state" -eq 1 ]; then
    retain_runtime=1
  elif [ "$purge" -eq 0 ] && [ "$retained_machine_state" -eq 1 ]; then
    retain_runtime=1
  fi

  local installed package bin link target pkg
  if [ "$retain_runtime" -eq 1 ]; then
    if [ "$skip" -eq 1 ] && [ "$desktop_policy_ok" -eq 1 ] && [ "$retained_active_policy_ref" -eq 0 ]; then
      warn 'Keeping ug runtime (/usr/local/bin/ug and /usr/local/unity-gateway) because revert was skipped and policy or recovery state was retained; retry ug revert or re-run with --purge-agent-settings.'
    else
      fail 'Keeping ug runtime (/usr/local/bin/ug and /usr/local/unity-gateway) because Desktop policy, shared policy, or user UG state was retained; resolve the warnings above and retry.'
    fi
  else
    if trusted_binary /usr/local/bin/uv; then
      installed=$(/usr/bin/env -i HOME=/var/root PATH=/usr/local/bin:/usr/bin:/bin UV_TOOL_DIR="$prefix/tools" UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR="$prefix/python" /usr/local/bin/uv tool list 2>/dev/null || true)
      for package in unity-gateway ucode; do
        if printf '%s\n' "$installed" | grep -qE "^${package} "; then
          run /usr/bin/env -i HOME=/var/root PATH=/usr/local/bin:/usr/bin:/bin UV_TOOL_DIR="$prefix/tools" UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR="$prefix/python" /usr/local/bin/uv tool uninstall "$package" || true
        fi
      done
    elif [ -e "$prefix/tools" ]; then
      warn 'No trusted MDM uv found; removing the MDM tool directory directly.'
    fi
    for bin in ug ucode; do
      link=/usr/local/bin/$bin
      if [ -L "$link" ]; then
        target=$(readlink "$link")
        case "$target" in
          "$prefix"/*) remove "$link" ;;
          *) warn "Leaving $link (not linked into $prefix)." ;;
        esac
      elif [ -e "$link" ]; then
        warn "Leaving $link (not linked into $prefix)."
      fi
    done
    remove "$prefix/tools" "$prefix/python" "$prefix"/.tmp-*
    if [ "$remove_tools" -eq 1 ]; then
      if [ "$had_mdm_prefix" -eq 0 ]; then
        warn "Skipping --remove-mdm-tools: no MDM deployment found under $prefix."
      else
        for bin in codex codex-code-mode-host claude; do
          link=/usr/local/bin/$bin
          if [ -L "$link" ]; then
            target=$(readlink "$link")
            case "$target" in
              "$prefix"/*) remove "$link" ;;
              ../lib/node_modules/@anthropic-ai/claude-code/*|*/lib/node_modules/@anthropic-ai/claude-code/*)
                if trusted_binary "$link"; then
                  if trusted_binary /usr/local/bin/npm && trusted_binary /usr/local/bin/node; then
                    run /usr/bin/env -i HOME=/var/root PATH=/usr/local/bin:/usr/bin:/bin npm_config_prefix=/usr/local /usr/local/bin/npm uninstall -g @anthropic-ai/claude-code || fail 'Could not uninstall global npm @anthropic-ai/claude-code.'
                  else
                    remove "$link" /usr/local/lib/node_modules/@anthropic-ai/claude-code
                  fi
                else
                  warn "Leaving $link (not root-owned; may be user/Homebrew-installed)."
                fi
                ;;
              ../lib/node_modules/@openai/codex/*|*/lib/node_modules/@openai/codex/*)
                if trusted_binary "$link"; then
                  if trusted_binary /usr/local/bin/npm && trusted_binary /usr/local/bin/node; then
                    run /usr/bin/env -i HOME=/var/root PATH=/usr/local/bin:/usr/bin:/bin npm_config_prefix=/usr/local /usr/local/bin/npm uninstall -g @openai/codex || fail 'Could not uninstall global npm @openai/codex.'
                  else
                    remove "$link" /usr/local/lib/node_modules/@openai/codex
                  fi
                else
                  warn "Leaving $link (not root-owned; may be user/Homebrew-installed)."
                fi
                ;;
              *) warn "Leaving $link (not linked into $prefix or MDM npm packages)." ;;
            esac
          elif [ -e "$link" ]; then warn "Leaving $link (MDM ownership cannot be established)."; fi
        done
        remove "$prefix/codex" "$prefix/uninstalled-mdm-tools.json"
      fi
    elif [ "$had_mdm_prefix" -eq 1 ]; then
      # Keep a follow-up marker when MDM companion tools remain so a subsequent --remove-mdm-tools succeeds.
      local has_companion_tools=0
      [ -e "$prefix/codex" ] && has_companion_tools=1
      for bin in codex claude; do
        if [ -L "/usr/local/bin/$bin" ]; then has_companion_tools=1; break; fi
      done
      if [ "$has_companion_tools" -eq 1 ] && [ ! -e "$prefix/uninstalled-mdm-tools.json" ]; then
        if [ "$dry_run" -eq 1 ]; then
          printf '[dry run] Record %s/uninstalled-mdm-tools.json for follow-up --remove-mdm-tools\n' "$prefix"
        else
          mkdir -p "$prefix" 2>/dev/null || true
          printf '{"uninstalled":true}\n' > "$prefix/uninstalled-mdm-tools.json" 2>/dev/null || warn "Could not write $prefix/uninstalled-mdm-tools.json."
        fi
      fi
    fi
    if [ -d "$prefix" ] && [ ! -L "$prefix" ]; then
      run rmdir "$prefix" 2>/dev/null || printf 'Keeping companion files in %s\n' "$prefix"
    fi
    if command -v pkgutil >/dev/null 2>&1 && pkgutil --pkg-info com.databricks.unitygateway.dev >/dev/null 2>&1; then
      run pkgutil --forget com.databricks.unitygateway.dev || fail 'Could not forget legacy package receipt.'
    fi
  fi
  printf '\nUnity Gateway uninstall %s. Warnings: %s; failures: %s.\n' \
    "$( [ "$dry_run" -eq 1 ] && printf 'previewed' || printf 'finished' )" "$warnings" "$failures"
  [ "$failures" -eq 0 ] || exit 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
