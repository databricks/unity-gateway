#!/bin/bash
# Uninstall Unity Gateway and clean up its settings on Linux (works standalone or via MDM).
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
runtime_failure=0
shared_policy_paths=(
  /etc/claude-code/managed-settings.json
  /etc/codex/managed_config.toml
  /etc/codex/requirements.toml
  /etc/codex/config.toml
  /etc/kilo/kilo.json
  /etc/opencode/opencode.json
  /etc/github-copilot/managed-settings.json
)
user_sidecar_paths=(
  .ucode .claude/ucode-settings.json .claude.json.ug.lock .codex/ucode.config.toml
  .copilot/ucode.env .copilot/ucode-mcp-config.json '.copilot/ug-providers-*.json'
  .gemini/ucode.env
)

usage() {
  printf '%s\n' \
    'Usage: sudo linux-uninstall.sh [--dry-run] [--purge-agent-settings] [--skip-revert] [--remove-mdm-tools] [--user NAME ... | --all-users]' \
    'Default: revert selected users and machine settings, remove ug-owned files, and uninstall ug (pass --all-users for unattended MDM runs).' \
    '--purge-agent-settings deletes listed agent settings on the device, including user-authored configs, skills, Claude-3p profiles, and .ucode backups; it removes shared policy only when fully UG-owned and machine revert did not clear it, leaving foreign or unmarked mixed policy intact.' \
    '--skip-revert skips ug revert (preserving recovery state, shared managed files, and ug runtime unless --purge-agent-settings removes fully UG-owned policy).' \
    '--remove-mdm-tools also removes MDM companion tools (global npm @anthropic-ai/claude-code and @openai/codex under /usr/local, the shared Node.js under /usr/local/unity-gateway only when global module directories are safe to inspect and no unrelated packages remain, and symlinks into /usr/local/unity-gateway).'
}

warn() { printf 'WARNING: %s\n' "$*" >&2; warnings=$((warnings + 1)); }
fail() { warn "$@"; failures=$((failures + 1)); runtime_failure=1; }

run() {
  printf '%s' "$( [ "$dry_run" -eq 1 ] && printf '[dry run] ' )"
  printf '%q ' "$@"; printf '\n'
  [ "$dry_run" -eq 1 ] || "$@"
}

# True when any directory component above the final entry is a symlink.
linked_parent() {
  local parent=${1%/*}
  while [ -n "$parent" ] && [ "$parent" != / ]; do
    [ -L "$parent" ] && return 0
    parent=${parent%/*}
  done
  return 1
}

remove() {
  local path
  for path in "$@"; do
    [ -e "$path" ] || [ -L "$path" ] || continue
    if linked_parent "$path"; then
      fail "Leaving $path: linked parent."
      continue
    fi
    run rm -rf -- "$path" || fail "Could not remove $path."
  done
}

parse_args() {
  dry_run=0; purge=0; skip=0; remove_tools=0; all_users=0
  users=(); user_count=0
  # Configuration-management runners may pass positional arguments before script options,
  # matching the Jamf convention the macOS script tolerates.
  if [ "$#" -ge 3 ] && { [ -z "$1" ] || [ "$1" = / ] || [ "$1" = _ ]; } && [[ "$2" != -* ]] && [[ "$3" != -* ]]; then
    shift 3
  fi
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

valid_username() {
  case "$1" in ''|root|-*|*[!a-zA-Z0-9_.@-]*) return 1 ;; esac
}

trusted_linked_parent() {
  local parent=${1%/*} dir target resolved
  while [ -n "$parent" ] && [ "$parent" != / ]; do
    if [ -L "$parent" ]; then
      dir=${parent%/*}; [ -n "$dir" ] || dir=/
      [ "$(stat -c '%u' -- "$parent" 2>/dev/null)" = 0 ] || return 1
      trusted_directory "$dir" || return 1
      target=$(readlink -- "$parent") || return 1
      case "$target" in /*) ;; *) target=$dir/$target ;; esac
      # Refuse an indirect target through another symlink, which could be redirected after validation.
      [ ! -L "$target" ] && ! linked_parent "$target" && trusted_directory "$target" || return 1
      resolved=$(readlink -f -- "$parent") || return 1
      trusted_directory "$resolved" || return 1
    fi
    parent=${parent%/*}
  done
}

safe_user_home() {
  local uid=$1 home=$2 uid_min=$3
  case "$uid" in ''|*[!0-9]*) return 1 ;; esac
  case "$home" in /*) ;; *) return 1 ;; esac
  case "$home" in */) return 1 ;; esac
  case "$home/" in */../*|*/./*) return 1 ;; esac
  [ "$uid" -ge "$uid_min" ] && [ "$home" != / ] && \
    [ ! -L "$home" ] && trusted_linked_parent "$home" && { [ ! -e "$home" ] || [ -d "$home" ]; }
}

resolve_user_home() {
  local user=$1 home=
  if command -v getent >/dev/null 2>&1; then
    home=$(getent passwd "$user" 2>/dev/null | awk -F: 'NR == 1 { print $6; exit }' || true)
  fi
  if [ -z "$home" ] && [ -f /etc/passwd ]; then
    home=$(awk -F: -v u="$user" '$1 == u { print $6; exit }' /etc/passwd 2>/dev/null || true)
  fi
  while [ "$home" != / ] && [[ "$home" == */ ]]; do home=${home%/}; done
  printf '%s' "$home"
}

read_uid_min() {
  local value=
  if [ -r /etc/login.defs ]; then
    value=$(awk '$1 == "UID_MIN" { print $2; exit }' /etc/login.defs 2>/dev/null || true)
  fi
  case "$value" in ''|*[!0-9]*) value=1000 ;; esac
  printf '%s' "$value"
}

resolve_runuser() {
  local binary
  binary=$(command -v runuser 2>/dev/null || true)
  case "$binary" in
    /*) ;;
    *) fail 'Cannot find runuser in the fixed PATH; install util-linux or restore the trusted system binary.'; return 1 ;;
  esac
  trusted_runuser_binary "$binary" || {
    fail "Refusing untrusted runuser at $binary; restore a root-owned, non-writable system binary."
    return 1
  }
  RUNUSER_BIN=$binary
  printf '%s' "$binary"
}

trusted_runuser_binary() { trusted_binary "$1"; }
trusted_setsid_binary() { trusted_binary "$1"; }

resolve_setsid() {
  local binary
  for binary in "$(command -v setsid 2>/dev/null || true)" /usr/bin/setsid /bin/setsid; do
    case "$binary" in /*) ;; *) continue ;; esac
    if trusted_setsid_binary "$binary"; then SETSID_BIN=$binary; return 0; fi
  done
  fail 'Cannot find a trusted setsid; install util-linux or restore the trusted system binary.'
  return 1
}

ensure_user_switching() {
  [ -n "${RUNUSER_BIN:-}" ] || resolve_runuser >/dev/null || return 1
  [ -n "${SETSID_BIN:-}" ] || resolve_setsid || return 1
}

user_command() {
  local user=$1 home=$2; shift 2
  local command=("$SETSID_BIN" -w "$RUNUSER_BIN" -u "$user" -- /usr/bin/env -i "HOME=$home" "USER=$user" "LOGNAME=$user"
    "PATH=$home/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" "$@")
  if [ "${1:-}" = /bin/sh ] && [ "${2:-}" = -c ] && [[ "${3:-}" == *$'\n'* ]]; then
    printf '%sRun user cleanup for %s\n' "$( [ "$dry_run" -eq 1 ] && printf '[dry run] ' )" "$user"
    [ "$dry_run" -eq 1 ] || "${command[@]}" </dev/null
  else
    run "${command[@]}" </dev/null
  fi
}

user_has_ug_command() {
  local user=$1 home=$2
  "$SETSID_BIN" -w "$RUNUSER_BIN" -u "$user" -- /usr/bin/env -i "HOME=$home" "USER=$user" "LOGNAME=$user" \
    "PATH=$home/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
    /bin/sh -c 'command -v ug >/dev/null 2>&1' </dev/null
}

# Inspect backup paths without following links; errors retain recovery state.
run_backup_manifest_probe() {
  local python=$1; shift
  "$@" "$python" -I -c '
import os, stat, sys
from pathlib import Path
home = Path(os.environ["HOME"])
try:
    for path in (home, home / ".ucode", home / ".ucode/managed-backups"):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or not os.access(path, os.R_OK | os.X_OK):
            sys.exit(0)
    (home / ".ucode/managed-backups/manifest.json").lstat()
    sys.exit(0)
except FileNotFoundError:
    sys.exit(42)
except OSError:
    sys.exit(0)
  ' </dev/null
}

root_has_managed_backup_manifest() {
  local python status=0
  python=$(resolve_trusted_python) || return 0
  run_backup_manifest_probe "$python" /usr/bin/env -i HOME=/root || status=$?
  [ "$status" -ne 42 ]
}

# Root may not see backups on root-squashed user homes.
user_has_managed_backup_manifest() {
  local user=$1 home=$2 python status=0
  python=$(resolve_trusted_python) || return 0
  run_backup_manifest_probe "$python" "$SETSID_BIN" -w "$RUNUSER_BIN" -u "$user" -- /usr/bin/env -i "HOME=$home" || status=$?
  [ "$status" -ne 42 ]
}

# Inspect user-controlled unit paths without granting them root privileges.
user_has_retained_relay() {
  local user=$1 home=$2 status=0
  "$SETSID_BIN" -w "$RUNUSER_BIN" -u "$user" -- /usr/bin/env -i "HOME=$home" "USER=$user" "LOGNAME=$user" \
    "PATH=$home/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" /bin/sh -c '
      [ -r "$HOME" ] && [ -x "$HOME" ] || exit 0
      state_dir="$HOME/.ucode"
      [ -L "$state_dir" ] && exit 0
      if [ -e "$state_dir" ]; then
        [ -d "$state_dir" ] && [ -r "$state_dir" ] && [ -x "$state_dir" ] || exit 0
        for cfg in "$state_dir/background-service.json" "$state_dir/login-service.json"; do
          { [ -e "$cfg" ] || [ -L "$cfg" ]; } && exit 0
        done
      fi
      for name in ug-background.service ug-login.service; do
        unit="$HOME/.config/systemd/user/$name"
        parent=${unit%/*}
        while [ -n "$parent" ] && [ "$parent" != "$HOME" ] && [ "$parent" != / ]; do
          [ -L "$parent" ] && exit 0
          if [ -e "$parent" ]; then
            [ -d "$parent" ] && [ -r "$parent" ] && [ -x "$parent" ] || exit 0
          fi
          parent=${parent%/*}
        done
        [ -L "$unit" ] && exit 0
        if [ -f "$unit" ]; then
          [ -r "$unit" ] || exit 0
          PATH=/usr/bin:/bin grep -qF "# Managed by unity-gateway; do not edit." "$unit" && exit 0
          [ "$?" -eq 1 ] || exit 0
        fi
      done
      exit 42
    ' </dev/null || status=$?
  # A failed privilege switch or unit inspection must not stop a potentially live relay.
  [ "$status" -ne 42 ]
}

# Legacy secrets have no fixed syntax. Compare saved user state only under that user's identity.
user_has_legacy_copilot_policy() {
  local user=$1 home=$2 python status=0
  python=$(resolve_trusted_python) || return 0
  "$SETSID_BIN" -w "$RUNUSER_BIN" -u "$user" -- /usr/bin/env -i "HOME=$home" "USER=$user" "LOGNAME=$user" \
    "$python" -I -c '
import json, os, re, stat, sys
from pathlib import Path

def read_json(path, *, follow_symlinks=False):
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    with os.fdopen(fd, encoding="utf-8") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1048576:
            raise ValueError("unsafe state file")
        data = f.read(1048577)
        if len(data) > 1048576:
            raise ValueError("oversized state file")
        return json.loads(data)

try:
    policy = read_json(Path(sys.argv[1]), follow_symlinks=True)
    url = policy.get("copilotInferenceUrl")
    match = re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/(.+)", url) if isinstance(url, str) else None
    if not match:
        sys.exit(42)
    for name in ("background-service.json", "login-service.json"):
        path = Path(os.environ["HOME"]) / ".ucode" / name
        try:
            doc = read_json(path)
        except FileNotFoundError:
            continue
        listeners = doc.get("listeners", {})
        if not isinstance(listeners, dict):
            sys.exit(2)
        for listener in ("copilot-seat-relay", "copilot-app-relay"):
            entry = listeners.get(listener, {})
            args = entry.get("args", {}) if isinstance(entry, dict) else {}
            if isinstance(args, dict) and match.group(1) in (args.get("legacy_secret"), args.get("secret")):
                sys.exit(0)
    sys.exit(42)
except (OSError, ValueError, AttributeError):
    sys.exit(2)
    ' /etc/github-copilot/managed-settings.json </dev/null || status=$?
  [ "$status" -ne 42 ]
}

# The same probe runs as root or as the profile owner; all unexpected failures retain state.
run_ug_state_probe() {
  local python=$1; shift
  "$@" "$python" -I -c '
import fnmatch, os, stat, sys
from pathlib import Path

def directory(path):
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and os.access(path, os.R_OK | os.X_OK)

home = Path(os.environ["HOME"])
try:
    home_info = home.lstat()
except FileNotFoundError:
    sys.exit(44)
except OSError:
    sys.exit(43)

try:
    if not stat.S_ISDIR(home_info.st_mode) or not os.access(home, os.R_OK | os.X_OK):
        sys.exit(43)
    found = False
    for pattern in sys.argv[1:]:
        parts = Path(pattern).parts
        parent = home
        missing = False
        for part in parts[:-1]:
            parent /= part
            try:
                if not directory(parent):
                    sys.exit(43)
            except FileNotFoundError:
                missing = True
                break
        if missing:
            continue
        name = parts[-1]
        if any(c in name for c in "*?["):
            with os.scandir(parent) as entries:
                for entry in entries:
                    if fnmatch.fnmatchcase(entry.name, name):
                        entry.stat(follow_symlinks=False)
                        found = True
                        break
        else:
            try:
                (parent / name).lstat()
            except FileNotFoundError:
                continue
            found = True
    sys.exit(0 if found else 42)
except OSError:
    sys.exit(43)
  ' "${user_sidecar_paths[@]}" .config/systemd/user/ug-background.service \
    .config/systemd/user/ug-login.service .config/systemd/user/ug-codex-otel.service </dev/null
}

user_has_ug_state() {
  local home=$1 python status=0
  python=$(resolve_trusted_python) || return 0
  run_ug_state_probe "$python" /usr/bin/env -i "HOME=$home" || status=$?
  [ "$status" -ne 42 ]
}

# The owner can see root-squashed state; unexpected inspection failures retain recovery data.
user_has_ug_state_for_user() {
  local user=$1 home=$2 python status=0
  UG_USER_STATE_UNCERTAIN=0; UG_USER_HOME_ABSENT=0
  if [ -z "${RUNUSER_BIN:-}" ] || [ -z "${SETSID_BIN:-}" ] || ! python=$(resolve_trusted_python); then
    UG_USER_STATE_UNCERTAIN=1
    return 0
  fi
  run_ug_state_probe "$python" "$SETSID_BIN" -w "$RUNUSER_BIN" -u "$user" -- /usr/bin/env -i "HOME=$home" || status=$?
  case "$status" in
    42) return 1 ;;
    44) UG_USER_HOME_ABSENT=1; return 1 ;;
    0) return 0 ;;
    *) UG_USER_STATE_UNCERTAIN=1; return 0 ;;
  esac
}

handle_invalid_enumerated_user() {
  local user=$1 home
  if [ "$#" -ge 2 ]; then home=$2; else home=$(resolve_user_home "$user"); fi
  case "$home" in /*) ;; *) retained_user_state=1; fail "Cannot safely inspect invalid enumerated user $user; retaining ug runtime."; return ;; esac
  case "$home/" in */../*|*/./*) retained_user_state=1; fail "Cannot safely inspect invalid enumerated user $user; retaining ug runtime."; return ;; esac
  if [ -n "$home" ] && home_absent_for_root "$home" && trusted_linked_parent "$home"; then
    warn "Skipping invalid enumerated user entry: $user (home absent)."
  elif [ -n "$home" ] && [ "$home" != / ] && [ ! -L "$home" ] && [ -d "$home" ] && \
    [ -r "$home" ] && [ -x "$home" ] && trusted_linked_parent "$home" && ! user_has_ug_state "$home"; then
    warn "Skipping invalid enumerated user entry: $user (no UG state)."
  else
    retained_user_state=1
    fail "Cannot safely inspect invalid enumerated user $user; retaining ug runtime."
  fi
}

trusted_home_scan_directory() {
  local dir=$1
  [ -d "$dir" ] && [ -r "$dir" ] && [ -x "$dir" ] || return 1
  if [ -L "$dir" ]; then trusted_linked_parent "$dir/.scan"; else trusted_directory "$dir"; fi
}

list_home_entries() {
  local base resolved previous= home uid uid_min canonical
  uid_min=$(read_uid_min)
  for base in /home /var/home; do
    trusted_home_scan_directory "$base" || continue
    resolved=$(readlink -f -- "$base") || continue
    [ "$resolved" != "$previous" ] || continue
    previous=$resolved
    for home in "$base"/*; do
      canonical=${resolved%/}/${home##*/}
      if [ "${1:-}" = skip-selected ] && { [ -n "${selected_home_set["$home"]+x}" ] || [ -n "${selected_home_set["$canonical"]+x}" ]; }; then continue; fi
      if [ -L "$home" ]; then printf '%s\0\0' "$home"; continue; fi
      [ -d "$home" ] || continue
      if [ "${1:-}" = skip-known ] && { [ -n "${seen_homes["$home"]+x}" ] || [ -n "${seen_homes["$canonical"]+x}" ]; }; then continue; fi
      uid=$(stat -c '%u' -- "$home" 2>/dev/null || true)
      case "$uid" in ''|*[!0-9]*) printf '%s\0\0' "$home"; continue ;; esac
      [ "$uid" -ge "$uid_min" ] && [ "$uid" -ne 65534 ] || continue
      printf '%s\0%s\0' "$home" "$uid"
    done
  done
}

list_home_directories() {
  local home uid
  while IFS= read -r -d '' home && IFS= read -r -d '' uid; do
    printf '%s\0' "$home"
  done < <(list_home_entries "${1:-}")
}

list_local_user_records() {
  local uid_min user uid home accounts= entry offset lookup_count=0
  local lookup_uids=()
  declare -A seen_users=() seen_homes=() seen_uids=()
  uid_min=$(read_uid_min)
  if command -v getent >/dev/null 2>&1; then
    accounts=$(getent passwd 2>/dev/null || true)
  fi
  if [ -z "$accounts" ] && [ -r /etc/passwd ]; then
    accounts=$(< /etc/passwd)
  fi
  while IFS=: read -r user _ uid _ _ home _; do
    [ -n "$user" ] && [ -n "$uid" ] || continue
    case "$uid" in *[!0-9]*) continue ;; esac
    [ "$uid" -ge "$uid_min" ] && [ "$uid" -ne 65534 ] || continue
    case "$user" in nobody|nfsnobody) continue ;; esac
    [ -z "${seen_users["$user"]+x}" ] || continue
    seen_users["$user"]=1
    while [ "$home" != / ] && [[ "$home" == */ ]]; do home=${home%/}; done
    [ -z "$home" ] || seen_homes["$home"]=1
    printf '%s\t%s\t%s\n' "$user" "$uid" "$home"
  done <<< "$accounts"
  while IFS= read -r -d '' entry && IFS= read -r -d '' uid; do
    [ ! -L "$entry" ] && [ -n "$uid" ] || continue
    [ -z "${seen_uids["$uid"]+x}" ] || continue
    seen_uids["$uid"]=1
    lookup_uids+=("$uid"); lookup_count=$((lookup_count + 1))
  done < <(list_home_entries skip-known)
  for ((offset=0; offset<lookup_count; offset+=256)); do
    accounts=$(getent passwd "${lookup_uids[@]:offset:256}" 2>/dev/null || true)
    while IFS=: read -r user _ uid _ _ home _; do
      [ -n "$user" ] && [ -n "$uid" ] && [ -n "${seen_uids["$uid"]+x}" ] || continue
      [ -z "${seen_users["$user"]+x}" ] || continue
      seen_users["$user"]=1
      while [ "$home" != / ] && [[ "$home" == */ ]]; do home=${home%/}; done
      printf '%s\t%s\t%s\n' "$user" "$uid" "$home"
    done <<< "$accounts"
  done
}

list_local_users() {
  local user uid home
  while IFS=$'\t' read -r user uid home; do printf '%s\n' "$user"; done < <(list_local_user_records)
}

policy_file_has_ug_ref() {
  local p=$1 status
  local subcommands='auth-token|mcp-proxy|otel-[a-z0-9-]+|smart-router(-[a-z0-9-]+)?|claude(-router-hook|-desktop-auth)?|codex(-router-hook)?|cowork(-router-hook|-hook|-smart-routing)?|background-service|copilot|gemini|opencode|kilo|pi'
  [ -e "$p" ] || [ -L "$p" ] || return 1
  # An unreadable or non-regular policy may still reference the runtime.
  if [ ! -f "$p" ] || [ ! -r "$p" ]; then return 0; fi
  # Legacy secret paths are matched against saved state under the user's identity below.
  if grep -qE 'ucode-plugins|ug-model-catalog|"copilotInferenceUrl"[[:space:]]*:[[:space:]]*"http://127\.0\.0\.1:[0-9]+/(copilot-seat-relay|copilot-app-relay)/?"|/usr/local/unity-gateway/|/usr/local/bin/(ug|ucode)([^a-zA-Z0-9_-]|$)|/root/\.local/bin/(ug|ucode)([^a-zA-Z0-9_-]|$)|(^|[^a-zA-Z0-9_-])(ug|ucode)[[:space:]]+('"$subcommands"')([^a-zA-Z0-9_-]|$)|^# Generated by Unity Gateway' "$p" 2>/dev/null; then
    return 0
  else
    status=$?
    [ "$status" -eq 1 ] || return 0
  fi
  # OpenCode writes argv arrays over multiple lines.
  if tr '\n' ' ' < "$p" | grep -qE '"([^"[:space:]]*/)?(ug|ucode)"[[:space:]]*,[[:space:]]*"('"$subcommands"')"'; then
    return 0
  else
    status=$?
    [ "$status" -ne 1 ]
  fi
}

# Never inspect a user's background-service.json as root: only trusted machine ug revert may
# clear the device-wide Copilot URL. A surviving reference retains its relay and runtime.

trusted_published_marker() {
  local marker_path=$1 info owner mode
  trusted_directory "${marker_path%/*}" || return 1
  info=$(stat -c '%u %a' "$marker_path" 2>/dev/null) || return 1
  owner=${info%% *}; mode=${info#* }
  case "$mode" in ''|*[!0-9]*) return 1 ;; esac
  [ "$owner" = 0 ] && [ $((8#$mode & 8#022)) -eq 0 ]
}

# Extract exact published paths from agents-state.json (agents.*.paths), matching Windows Get-PublishedManagedPaths.
extract_published_paths() {
  local marker_path=$1 python
  [ -f "$marker_path" ] && [ ! -L "$marker_path" ] && trusted_published_marker "$marker_path" || return 0
  if python=$(resolve_trusted_python); then
    "$python" -I -c '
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

trusted_directory() {
  local dir=$1 info owner mode
  while :; do
    info=$(stat -c '%u %a' "$dir" 2>/dev/null) || return 1
    owner=${info%% *}; mode=${info#* }
    case "$mode" in ''|*[!0-9]*) return 1 ;; esac
    # NSS enumeration may hide group members, so no group-writable ancestor is trusted.
    [ "$owner" = 0 ] && [ $((8#$mode & 8#022)) -eq 0 ] || return 1
    [ "$dir" = / ] && return 0
    dir=${dir%/*}
    [ -n "$dir" ] || dir=/
  done
}

# Do not execute a user-writable ug, uv, or npm executable as root.
trusted_binary() {
  local path=$1 dir target info owner mode count=0
  while :; do
    # Validate unresolved ancestor directories before resolving symlinks so a writable
    # intermediate directory cannot redirect the chain.
    trusted_directory "${path%/*}" || return 1
    dir=$(cd -P "${path%/*}" 2>/dev/null && pwd) || return 1
    trusted_directory "$dir" || return 1
    if [ -L "$path" ]; then
      count=$((count + 1)); [ "$count" -le 16 ] || return 1
      target=$(readlink "$path") || return 1
      case "$target" in /*) path=$target ;; *) path=${path%/*}/$target ;; esac
    else
      [ -f "$path" ] && [ -x "$path" ] || return 1
      info=$(stat -c '%u %a' "$path" 2>/dev/null) || return 1
      owner=${info%% *}; mode=${info#* }
      case "$mode" in ''|*[!0-9]*) return 1 ;; esac
      [ "$owner" = 0 ] && [ $((8#$mode & 8#022)) -eq 0 ] || return 1
      return 0
    fi
  done
}

resolve_trusted_python() {
  local candidate fallback
  fallback=$(command -v python3 2>/dev/null || true)
  for candidate in /usr/bin/python3 /bin/python3 "$fallback"; do
    case "$candidate" in /*) ;; *) continue ;; esac
    if trusted_binary "$candidate"; then printf '%s' "$candidate"; return 0; fi
  done
  return 1
}

# Avoid runuser/PAM home creation only when root can confirm the path is absent.
home_absent_for_root() {
  local python
  if [ -e "$1" ] || [ -L "$1" ]; then return 1; fi
  python=$(resolve_trusted_python) || return 1
  "$python" -I -c '
import os, sys
try:
    os.lstat(sys.argv[1])
except FileNotFoundError:
    sys.exit(0)
except OSError:
    sys.exit(1)
sys.exit(1)
  ' "$1" </dev/null
}

# Batch lstat keeps ENOENT distinct from EACCES without a Python process per account.
filter_absent_user_records() {
  local python
  python=$(resolve_trusted_python) || return 1
  "$python" -I -c '
import os, stat, sys
trusted_links = {os.fsencode(path) for path in sys.argv[1:]}
for line in sys.stdin.buffer:
    fields = line.rstrip(b"\n").split(b"\t", 2)
    if len(fields) != 3:
        sys.stdout.buffer.write(line)
        continue
    _, _, home = fields
    if not home.startswith(b"/") or b"/../" in home + b"/" or b"/./" in home + b"/":
        sys.stdout.buffer.write(line)
        continue
    try:
        os.lstat(home)
    except FileNotFoundError:
        parent = os.path.dirname(home)
        while parent not in (b"", b"/"):
            try:
                info = os.lstat(parent)
            except FileNotFoundError:
                parent = os.path.dirname(parent)
                continue
            except OSError:
                break
            if stat.S_ISLNK(info.st_mode) and parent not in trusted_links:
                break
            parent = os.path.dirname(parent)
        else:
            continue
    except OSError:
        pass
    sys.stdout.buffer.write(line)
  ' "$@"
}

load_filtered_user_records() {
  local records=$1 filtered; shift
  FILTERED_USER_RECORDS=$records; FILTERED_USER_RECORDS_CHECKED=0
  if [ -z "$records" ]; then FILTERED_USER_RECORDS_CHECKED=1; return 0; fi
  if filtered=$(printf '%s\n' "$records" | filter_absent_user_records "$@"); then
    FILTERED_USER_RECORDS=$filtered
    FILTERED_USER_RECORDS_CHECKED=1
  fi
}

# Resolve only the two trusted scan roots once; do not follow individual home entries.
home_scan_key() {
  HOME_SCAN_KEY=$1
  case "$1" in
    /home/*) [ -z "$scan_home_root" ] || HOME_SCAN_KEY=${scan_home_root%/}/${1#/home/} ;;
    /var/home/*) [ -z "$scan_var_home_root" ] || HOME_SCAN_KEY=${scan_var_home_root%/}/${1#/var/home/} ;;
  esac
}

record_mdm_witness() {
  local prefix=$1 witness=$1/uninstalled-mdm-tools.json python
  if [ -L "$prefix" ] || linked_parent "$prefix" || ! trusted_directory "$prefix" || [ -L "$witness" ]; then
    fail "Refusing unsafe MDM witness path $witness."
  elif [ ! -e "$witness" ]; then
    if [ "$dry_run" -eq 1 ]; then
      printf '[dry run] Record %s for follow-up --remove-mdm-tools\n' "$witness"
    elif ! python=$(resolve_trusted_python) || ! "$python" -I -c '
import os, sys
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
with os.fdopen(fd, "w") as f:
    f.write("{\"uninstalled\":true}\n")
' "$witness"; then
      fail "Could not safely write $witness."
    fi
  elif [ ! -f "$witness" ]; then
    fail "Refusing unsafe MDM witness path $witness."
  fi
}

strip_rc_block() {
  local rc=$1 status
  [ -e "$rc" ] || [ -L "$rc" ] || return 0
  if [ -L "$rc" ] || [ ! -f "$rc" ] || linked_parent "$rc"; then
    fail "Leaving unsafe rc file $rc (linked, non-regular, or beneath a linked parent)."
    return 0
  fi
  if ! awk '/^# BEGIN unity-gateway/ { if (inside) exit 1; inside=1; next } /^# END unity-gateway/ { if (!inside) exit 1; inside=0 } { next } END { if (inside) exit 1 }' "$rc"; then
    fail "Malformed unity-gateway markers in $rc; left unchanged."
    return 0
  fi
  if grep -q '^# BEGIN unity-gateway' "$rc"; then
    if [ "$dry_run" -eq 1 ]; then
      printf '[dry run] Strip unity-gateway block from %s\n' "$rc"
    else
      sed -i '/^# BEGIN unity-gateway/,/^# END unity-gateway/d' "$rc" || fail "Could not update $rc."
    fi
  else
    status=$?
    [ "$status" -eq 1 ] || fail "Could not inspect $rc."
  fi
}

main() {
  parse_args "$@"
  [ "$(id -u)" -eq 0 ] || { printf 'Run this script as root with sudo.\n' >&2; exit 1; }

  local user home uid i uid_min account_records FILTERED_USER_RECORDS FILTERED_USER_RECORDS_CHECKED
  local scan_home_root scan_var_home_root HOME_SCAN_KEY
  local retained_user_state=0
  local homes=() uids=() valid_users=() user_revert_ok=() trusted_batch_links=() valid_count=0
  declare -A account_uids=() account_homes=() handled_users=() selected_home_set=() inspected_home_set=() batch_present_users=()
  uid_min=$(read_uid_min)
  scan_home_root=$(readlink -f -- /home 2>/dev/null || true)
  scan_var_home_root=$(readlink -f -- /var/home 2>/dev/null || true)
  if [ -L /home ] && trusted_home_scan_directory /home; then trusted_batch_links+=(/home); fi
  if [ -L /var/home ] && trusted_home_scan_directory /var/home; then trusted_batch_links+=(/var/home); fi
  if [ "$all_users" -eq 0 ] && [ "$user_count" -eq 0 ]; then
    user=${SUDO_USER:-}
    if [ -n "$user" ] && [ "$user" != root ]; then
      users+=("$user"); user_count=$((user_count + 1))
    else
      all_users=1
    fi
  fi
  local selected_records_checked=0
  if [ "$all_users" -eq 1 ]; then
    account_records=$(list_local_user_records)
    load_filtered_user_records "$account_records" "${trusted_batch_links[@]+"${trusted_batch_links[@]}"}"
    selected_records_checked=$FILTERED_USER_RECORDS_CHECKED
    if [ "$selected_records_checked" -eq 1 ]; then
      while IFS=$'\t' read -r user uid home; do
        [ -n "$user" ] || continue
        batch_present_users["$user"]=1
      done <<< "$FILTERED_USER_RECORDS"
    fi
    while IFS=$'\t' read -r user uid home; do
      [ -n "$user" ] || continue
      if [ "$selected_records_checked" -eq 1 ] && [ -z "${batch_present_users["$user"]+x}" ]; then
        handled_users["$user"]=1
        if ! valid_username "$user"; then warn "Skipping invalid enumerated user entry: $user (home absent)."; fi
        continue
      fi
      users+=("$user"); user_count=$((user_count + 1))
      account_uids["$user"]=$uid; account_homes["$user"]=$home
    done <<< "$account_records"
  fi
  if [ "$user_count" -eq 0 ]; then warn 'No target users found; use --user or --all-users to clean user profiles.'; fi

  # Resolve homes from the account database; refuse symlinked homes and untrusted linked parents.
  local explicit_users=0
  [ "$all_users" -eq 0 ] && [ "$user_count" -gt 0 ] && explicit_users=1
  for user in "${users[@]+"${users[@]}"}"; do
    handled_users["$user"]=1
    if ! valid_username "$user"; then
      if [ "$explicit_users" -eq 1 ]; then
        retained_user_state=1
        fail "Refusing invalid user entry: $user; retaining ug runtime."
      else
        handle_invalid_enumerated_user "$user" "${account_homes["$user"]}"
      fi
      continue
    fi
    if [ "$all_users" -eq 1 ]; then
      uid=${account_uids["$user"]}; home=${account_homes["$user"]}
    else
      uid=$(id -u "$user" 2>/dev/null || true)
      home=$(resolve_user_home "$user")
    fi
    if ! safe_user_home "$uid" "$home" "$uid_min"; then
      retained_user_state=1
      fail "Cannot resolve a safe home for $user; retaining ug runtime."
      continue
    fi
    if { [ "$all_users" -eq 0 ] || [ "$selected_records_checked" -eq 0 ] || linked_parent "$home"; } && home_absent_for_root "$home"; then
      if [ "$explicit_users" -eq 1 ]; then
        retained_user_state=1
        fail "Cannot resolve a safe home for $user; retaining ug runtime."
      fi
      continue
    fi
    home_scan_key "$home"; selected_home_set["$HOME_SCAN_KEY"]=1
    valid_users+=("$user"); homes+=("$home"); uids+=("$uid"); user_revert_ok+=(0); valid_count=$((valid_count + 1))
  done
  local RUNUSER_BIN= SETSID_BIN= user_switching_failed=0
  if [ "$valid_count" -gt 0 ] && ! ensure_user_switching; then
    retained_user_state=1
    user_switching_failed=1
    valid_count=0
  fi

  local root_ug= candidate
  for candidate in /usr/local/unity-gateway/tools/unity-gateway/bin/ug /usr/local/bin/ug /root/.local/bin/ug; do
    if trusted_binary "$candidate"; then
      root_ug=$candidate
      break
    elif [ -e "$candidate" ] || [ -L "$candidate" ]; then
      warn "Skipping untrusted machine ug at $candidate (parent directory or binary is not root-owned and non-writable)."
    fi
  done

  local prefix=/usr/local/unity-gateway had_mdm_prefix=0
  if [ -e "$prefix/tools" ] || [ -e "$prefix/python" ] || [ -e "$prefix/node" ] || [ -f "$prefix/uninstalled-mdm-tools.json" ]; then had_mdm_prefix=1; fi
  local agents_state_snapshot=
  agents_state_snapshot=$(extract_published_paths /etc/unitygateway/agents-state.json)

  local has_machine_state=0 check_path
  for check_path in /root/.ucode /etc/unitygateway/managed-settings.json /etc/unitygateway/agents-state.json \
    /etc/claude-code/ucode-plugins /usr/local/unity-gateway/tools; do
    if [ -e "$check_path" ] || [ -L "$check_path" ]; then has_machine_state=1; break; fi
  done
  if [ "$has_machine_state" -eq 0 ]; then
    for check_path in "${shared_policy_paths[@]}"; do
      if policy_file_has_ug_ref "$check_path"; then
        has_machine_state=1
        break
      fi
    done
  fi

  if [ "$dry_run" -eq 1 ] && [ -f /etc/github-copilot/managed-settings.json ] && [ -r /etc/github-copilot/managed-settings.json ] && \
    grep -qE '"copilotInferenceUrl"[[:space:]]*:[[:space:]]*"http://127\.0\.0\.1:[0-9]+/' /etc/github-copilot/managed-settings.json 2>/dev/null; then
    printf '[dry run] If machine revert leaves the Copilot relay URL, the real run retains its user relay, ~/.ucode, and ug runtime and exits nonzero.\n'
  fi
  local machine_revert_ok=0 machine_fallback=0 user_has_state
  if [ "$skip" -eq 1 ]; then
    warn 'Revert skipped; shared agent settings may still reference ug.'
  elif [ "$dry_run" -eq 1 ]; then
    if [ -n "$root_ug" ]; then
      run /usr/bin/env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin "$root_ug" revert
      printf '[dry run] Preview assumes machine revert clears shared policy; a real run re-checks for residue.\n'
      machine_revert_ok=1
    elif [ "$has_machine_state" -eq 0 ]; then
      printf '[dry run] No trusted machine ug or remaining machine UG state found; already uninstalled.\n'
      machine_revert_ok=1
    else
      printf '[dry run] No trusted machine ug found; fallback preserves unrelated shared managed settings and retains recovery state.\n'
      machine_fallback=1
    fi
  else
    # Revert machine-wide MDM/published settings first so per-user `ug revert` does not hit root-only files.
    if [ -n "$root_ug" ]; then
      if run /usr/bin/env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin "$root_ug" revert </dev/null; then
        local residual_policy=0
        if [ -e /etc/unitygateway/agents-state.json ]; then
          residual_policy=1
        else
          for check_path in "${shared_policy_paths[@]}"; do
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
  fi

  local retained_machine_state=0 retained_active_policy_ref=0
  local kept_claude_policy=0 kept_codex_policy=0 shared
  if [ "$purge" -eq 1 ] && [ "$machine_revert_ok" -eq 0 ]; then
    # Inspect and purge only fully UG-owned shared policy files BEFORE removing plugin/catalog/ownership dependencies.
    for shared in "${shared_policy_paths[@]}"; do
      [ -e "$shared" ] || [ -L "$shared" ] || continue
      if policy_file_fully_owned_by_ug "$shared" "$agents_state_snapshot"; then
        remove "$shared"
        if [ "$dry_run" -eq 0 ] && { [ -e "$shared" ] || [ -L "$shared" ]; }; then
          retained_active_policy_ref=1
          case "$shared" in
            *claude-code*) kept_claude_policy=1 ;;
            /etc/codex/*) kept_codex_policy=1 ;;
          esac
        fi
      elif policy_file_has_ug_ref "$shared"; then
        fail "Leaving shared policy file $shared (contains UG references alongside non-UG admin policy); retaining ug runtime so agents keep working until UG fields are removed."
        retained_active_policy_ref=1
        case "$shared" in
          *claude-code*) kept_claude_policy=1 ;;
          /etc/codex/*) kept_codex_policy=1 ;;
        esac
      else
        warn "Leaving shared policy file $shared (no Unity Gateway markers found)."
      fi
    done
    if [ -e /etc/codex/ug-model-catalog.json ] || [ -L /etc/codex/ug-model-catalog.json ]; then
      if [ "$kept_codex_policy" -ne 0 ]; then
        warn 'Keeping /etc/codex/ug-model-catalog.json because a preserved Codex policy may still reference it.'
      elif policy_file_fully_owned_by_ug /etc/codex/ug-model-catalog.json "$agents_state_snapshot"; then
        remove /etc/codex/ug-model-catalog.json
      else
        warn 'Keeping /etc/codex/ug-model-catalog.json because UG ownership is not established.'
      fi
    fi
  elif [ "$machine_fallback" -eq 1 ] || [ "$skip" -eq 1 ]; then
    for shared in "${shared_policy_paths[@]}"; do
      if policy_file_has_ug_ref "$shared"; then
        warn "Leaving shared policy file $shared (revert did not run or failed; remove manually or re-run with --purge-agent-settings)."
        retained_machine_state=1
      fi
    done
  fi

  local remove_user_ucode cleanup_status copilot_relay_retained=0 legacy_relay_users=()
  if { [ "$dry_run" -eq 0 ] || [ "$skip" -eq 1 ] || [ "$machine_revert_ok" -eq 0 ]; }; then
    if policy_file_has_ug_ref /etc/github-copilot/managed-settings.json; then
      copilot_relay_retained=1
    elif grep -qE '"copilotInferenceUrl"[[:space:]]*:[[:space:]]*"http://127\.0\.0\.1:[0-9]+/' /etc/github-copilot/managed-settings.json 2>/dev/null; then
      for ((i=0; i<valid_count; i++)); do
        if user_has_legacy_copilot_policy "${valid_users[$i]}" "${homes[$i]}"; then
          legacy_relay_users[$i]=1
          copilot_relay_retained=1
          machine_revert_ok=0
          machine_fallback=1
          retained_machine_state=1
        fi
      done
      if [ "$purge" -eq 1 ] && [ "$copilot_relay_retained" -eq 1 ]; then
        retained_active_policy_ref=1
        fail 'A preserved Copilot policy may still reference a user relay; retaining ug runtime.'
      fi
    fi
  fi
  local relay_user_retained=() user_state_uncertain=() user_home_absent=() user_state_present
  for ((i=0; i<valid_count; i++)); do
    relay_user_retained+=(0); user_state_uncertain+=(0); user_home_absent+=(0)
    if [ "$copilot_relay_retained" -eq 1 ] && { [ "${legacy_relay_users[$i]:-0}" -eq 1 ] || user_has_retained_relay "${valid_users[$i]}" "${homes[$i]}"; }; then
      relay_user_retained[$i]=1
      retained_user_state=1
      warn "Device Copilot relay policy may depend on ${valid_users[$i]}'s background service; skipping user revert and cleanup. Run 'ug revert' as ${valid_users[$i]} or resolve the surviving /etc/github-copilot/managed-settings.json policy before retrying."
      continue
    fi
    user_state_present=0; UG_USER_HOME_ABSENT=0
    if user_has_ug_state_for_user "${valid_users[$i]}" "${homes[$i]}"; then user_state_present=1; fi
    if [ "$UG_USER_HOME_ABSENT" -eq 1 ]; then
      user_home_absent[$i]=1
      if [ "$explicit_users" -eq 1 ]; then
        retained_user_state=1
        fail "Cannot resolve a safe home for ${valid_users[$i]}; retaining ug runtime."
      fi
      continue
    fi
    if [ "$UG_USER_STATE_UNCERTAIN" -eq 1 ]; then
      user_state_uncertain[$i]=1
      retained_user_state=1
      fail "Cannot inspect UG state for ${valid_users[$i]}; retaining recovery state and runtime."
      if [ "$copilot_relay_retained" -eq 1 ]; then
        relay_user_retained[$i]=1
        continue
      fi
    fi
    [ "$skip" -eq 0 ] || continue
    if [ "$user_state_present" -eq 0 ]; then
      user_revert_ok[$i]=1
    elif [ "$dry_run" -eq 1 ]; then
      if user_has_ug_command "${valid_users[$i]}" "${homes[$i]}"; then
        user_command "${valid_users[$i]}" "${homes[$i]}" /bin/sh -c 'command -v ug >/dev/null && UG_SKIP_OS_SETTINGS=1 ug revert </dev/null'
        user_revert_ok[$i]=1
      else
        printf '[dry run] ug not found for %s; ~/.ucode and ug runtime would be retained unless --purge-agent-settings is set.\n' "${valid_users[$i]}"
      fi
    elif user_command "${valid_users[$i]}" "${homes[$i]}" /bin/sh -c 'command -v ug >/dev/null && UG_SKIP_OS_SETTINGS=1 ug revert </dev/null'; then
      # Machine revert already ran as root; per-user revert never attempts elevation.
      user_revert_ok[$i]=1
    elif ! user_has_ug_state_for_user "${valid_users[$i]}" "${homes[$i]}"; then
      if [ "$UG_USER_HOME_ABSENT" -eq 1 ]; then
        user_home_absent[$i]=1
        if [ "$explicit_users" -eq 1 ]; then
          retained_user_state=1
          fail "Cannot resolve a safe home for ${valid_users[$i]}; retaining ug runtime."
        fi
      else
        user_revert_ok[$i]=1
      fi
    elif [ "$UG_USER_STATE_UNCERTAIN" -eq 1 ]; then
      user_state_uncertain[$i]=1
      retained_user_state=1
      fail "Cannot inspect UG state for ${valid_users[$i]}; retaining recovery state and runtime."
    elif [ "$purge" -eq 1 ]; then
      warn "ug revert failed or ug is missing for ${valid_users[$i]}; continuing with --purge-agent-settings."
    else
      fail "ug revert failed or ug is missing for ${valid_users[$i]}; keeping ~/.ucode recovery state."
    fi
  done

  for ((i=0; i<valid_count; i++)); do
    [ "${relay_user_retained[$i]}" -eq 0 ] && [ "${user_state_uncertain[$i]}" -eq 0 ] && [ "${user_home_absent[$i]}" -eq 0 ] || continue
    user=${valid_users[$i]} home=${homes[$i]} uid=${uids[$i]}
    remove_user_ucode=0
    if [ -e "$home/.ucode/managed-backups/manifest.json" ] || [ -L "$home/.ucode/managed-backups/manifest.json" ] || user_has_managed_backup_manifest "$user" "$home"; then
      fail "User $user has machine-file backups or they could not be inspected in $home/.ucode/managed-backups; run 'ug revert' interactively as $user. If admin files are already restored, inspect and remove $home/.ucode/managed-backups/manifest.json before retrying."
      retained_user_state=1
    elif [ "${user_revert_ok[$i]}" -eq 1 ] || [ "$purge" -eq 1 ]; then
      remove_user_ucode=1
    else
      if user_has_ug_state_for_user "$user" "$home"; then
        retained_user_state=1
        if [ "$UG_USER_STATE_UNCERTAIN" -eq 1 ]; then
          fail "Cannot inspect UG state for $user; retaining recovery state and runtime."
          continue
        fi
        warn "Keeping UG state in $home for $user because ug revert did not succeed."
      fi
    fi
    # Clean user-owned files as the user so links cannot redirect root's deletions.
    if user_command "$user" "$home" /bin/sh -c '
      set -e
      relay_blocked=0
      trap '\''status=$?; if [ "$status" -ne 0 ] && [ "$relay_blocked" -ne 1 ]; then exit 1; fi'\'' EXIT
      remove_ucode=$1
      purge_all=$2
      relay_retained=$3
      user_uid=$4
      shift 4
      linked_parent() {
        local parent=${1%/*}
        while [ -n "$parent" ] && [ "$parent" != "$HOME" ] && [ "$parent" != / ]; do
          [ -L "$parent" ] && return 0
          parent=${parent%/*}
        done
        return 1
      }
      remove_user_path() {
        local path=$1
        [ -e "$path" ] || [ -L "$path" ] || return 0
        linked_parent "$path" && { printf "Refusing linked parent for %s\\n" "$path" >&2; return 1; }
        rm -rf -- "$path"
      }
      if [ "$remove_ucode" = 1 ] && [ "$relay_retained" = 1 ]; then
        state_dir="$HOME/.ucode"
        if [ -L "$state_dir" ] || { [ -e "$state_dir" ] && { [ ! -d "$state_dir" ] || [ ! -r "$state_dir" ] || [ ! -x "$state_dir" ]; }; }; then
          relay_blocked=1
          exit 3
        fi
        for cfg in "$state_dir/background-service.json" "$state_dir/login-service.json"; do
          if [ -e "$cfg" ] || [ -L "$cfg" ]; then
            relay_blocked=1
            exit 3
          fi
        done
        for unit_name in ug-background.service ug-login.service; do
          unit_path="$HOME/.config/systemd/user/$unit_name"
          if linked_parent "$unit_path"; then
            printf "Refusing linked parent for systemd unit %s\n" "$unit_name" >&2
            exit 1
          fi
          if [ -L "$unit_path" ] || { [ -f "$unit_path" ] && PATH=/usr/bin:/bin grep -qF "# Managed by unity-gateway; do not edit." "$unit_path"; }; then
            relay_blocked=1
            exit 3
          fi
        done
      fi
      if [ "$remove_ucode" = 1 ]; then
        [ -r "$HOME" ] && [ -x "$HOME" ] || exit 1
        for dir in "$HOME/.ucode" "$HOME/.ucode/managed-backups"; do
          [ -L "$dir" ] && exit 1
          [ -e "$dir" ] || break
          [ -d "$dir" ] && [ -r "$dir" ] && [ -x "$dir" ] || exit 1
        done
        manifest="$HOME/.ucode/managed-backups/manifest.json"
        if [ -e "$manifest" ] || [ -L "$manifest" ]; then exit 1; fi
      fi
      if [ "$remove_ucode" = 1 ]; then
        for unit_name in ug-background.service ug-login.service ug-codex-otel.service; do
          unit_path="$HOME/.config/systemd/user/$unit_name"
          wants_link="$HOME/.config/systemd/user/default.target.wants/$unit_name"
          if linked_parent "$unit_path" || linked_parent "$wants_link"; then
            printf "Refusing linked parent for systemd unit %s\\n" "$unit_name" >&2
            exit 1
          fi
          [ -f "$unit_path" ] && [ ! -L "$unit_path" ] && \
            PATH=/usr/bin:/bin grep -qF "# Managed by unity-gateway; do not edit." "$unit_path" || continue
          if command -v systemctl >/dev/null 2>&1; then
            if ! out=$(XDG_RUNTIME_DIR="/run/user/$user_uid" systemctl --user disable --now "$unit_name" 2>&1); then
              if [ -S "/run/user/$user_uid/bus" ] || ! printf "%s\n" "$out" | grep -Eq "Failed to connect to bus|System has not been booted with systemd|No such file or directory|Unit .* not loaded|not-found"; then
                printf "Could not disable and stop %s: %s\n" "$unit_name" "$out" >&2
                exit 1
              fi
            fi
          elif [ -S "/run/user/$user_uid/bus" ]; then
            printf "Cannot disable and stop %s: systemctl not found\n" "$unit_name" >&2
            exit 1
          fi
          if [ -L "$wants_link" ]; then
            linked_parent "$wants_link" && { printf "Refusing linked parent for %s\\n" "$wants_link" >&2; exit 1; }
            rm -f -- "$wants_link"
          fi
          if [ -e "$unit_path" ] || [ -L "$unit_path" ]; then
            linked_parent "$unit_path" && { printf "Refusing linked parent for %s\\n" "$unit_path" >&2; exit 1; }
            [ ! -d "$unit_path" ] || { printf "Refusing non-file unit %s\\n" "$unit_path" >&2; exit 1; }
            rm -f -- "$unit_path"
          fi
        done
        XDG_RUNTIME_DIR="/run/user/$user_uid" systemctl --user daemon-reload 2>/dev/null || :
      fi
      if [ "$remove_ucode" = 1 ]; then
        for pattern in "$@"; do
          for path in "$HOME"/$pattern; do
            remove_user_path "$path"
          done
        done
      fi
      if [ "$purge_all" = 1 ]; then
        if command -v code >/dev/null 2>&1; then code --uninstall-extension databricks.unity-gateway || :; fi
        for path in "$HOME/.claude/settings.json" "$HOME/.claude/settings.local.json" "$HOME/.claude/skills" \
          "$HOME/.claude.json" "$HOME/.config/Claude-3p" "$HOME/.codex/config.toml" \
          "$HOME/.codex/skills" "$HOME/.copilot/mcp-config.json" "$HOME/.genie/config.toml" \
          "$HOME/.gemini/config/skills.json" "$HOME/.gemini/config/mcp_config.json" \
          "$HOME/.cursor/mcp.json" "$HOME/.agents/skills" \
          "$HOME/.vscode/extensions/databricks.unity-gateway-"* "$HOME/.vscode-insiders/extensions/databricks.unity-gateway-"*; do
          remove_user_path "$path"
        done
      fi
    ' sh "$remove_user_ucode" "$purge" "$copilot_relay_retained" "$uid" "${user_sidecar_paths[@]}"; then
      :
    else
      cleanup_status=$?
      retained_user_state=1
      if [ "$cleanup_status" -eq 3 ]; then
        fail "Device Copilot relay policy still depends on $user's background service; keeping the unit, ~/.ucode, and ug runtime."
      else
        fail "Could not remove all user files for $user; retaining user tools and ug runtime."
      fi
      continue
    fi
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

  local root_backups_retained=0
  if root_has_managed_backup_manifest; then
    root_backups_retained=1
    retained_machine_state=1
    retained_active_policy_ref=1
    fail "Root has machine-file backups in /root/.ucode/managed-backups; run 'ug revert' as root before uninstalling (or inspect and remove /root/.ucode/managed-backups/manifest.json if admin files are already restored)."
  fi
  if [ "$root_backups_retained" -eq 0 ] && { [ "$machine_revert_ok" -eq 1 ] || { [ "$purge" -eq 1 ] && [ "$retained_active_policy_ref" -eq 0 ]; }; }; then
    # Leave /etc/codex/ug-model-catalog.json cleanup to ownership-aware ug revert unless purging above.
    remove /root/.ucode /etc/unitygateway/managed-settings.json /etc/unitygateway/agents-state.json
    if [ "$kept_claude_policy" -eq 0 ]; then
      remove /etc/claude-code/ucode-plugins
    else
      warn 'Keeping /etc/claude-code/ucode-plugins because a preserved Claude policy may still reference it.'
    fi
  else
    # Keep ownership records, ucode-plugins, and managed-settings.json alongside preserved shared policies.
    if [ -e /root/.ucode ]; then
      warn 'Keeping /root/.ucode because machine policy cleanup did not complete.'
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
    if [ -e /etc/claude-code/ucode-plugins ]; then
      warn 'Keeping /etc/claude-code/ucode-plugins because shared Claude policy may still reference it.'
      retained_machine_state=1
    fi
  fi
  if [ -d /etc/unitygateway ] && [ ! -L /etc/unitygateway ]; then run rmdir /etc/unitygateway 2>/dev/null || true; fi

  local rc
  for rc in /etc/bash.bashrc /etc/bashrc /etc/zsh/zshrc /etc/zshrc; do strip_rc_block "$rc"; done

  # Always check unselected local accounts so removing ug does not strand configs.
  local other_user other_home other_uid
  account_records=$(list_local_user_records)
  load_filtered_user_records "$account_records" "${trusted_batch_links[@]+"${trusted_batch_links[@]}"}"
  local unselected_records_checked=$FILTERED_USER_RECORDS_CHECKED
  batch_present_users=()
  if [ "$unselected_records_checked" -eq 1 ]; then
    while IFS=$'\t' read -r other_user other_uid other_home; do
      [ -n "$other_user" ] || continue
      batch_present_users["$other_user"]=1
    done <<< "$FILTERED_USER_RECORDS"
  fi
  while IFS=$'\t' read -r other_user other_uid other_home; do
    [ -n "$other_user" ] || continue
    [ -z "${handled_users["$other_user"]+x}" ] || continue
    if [ "$unselected_records_checked" -eq 1 ] && [ -z "${batch_present_users["$other_user"]+x}" ]; then
      if ! valid_username "$other_user"; then warn "Skipping invalid enumerated user entry: $other_user (home absent)."; fi
      continue
    fi
    if ! valid_username "$other_user"; then
      handle_invalid_enumerated_user "$other_user" "$other_home"
      continue
    fi
    # Reading state below a linked parent is safe; mutating a selected home there is not.
    if ! safe_user_home "$other_uid" "$other_home" "$uid_min" && ! {
      [ -n "$other_home" ] && [ "$other_home" != / ] && [ ! -L "$other_home" ] &&
        linked_parent "$other_home" && [ -d "$other_home" ] &&
        [[ "$other_uid" =~ ^[0-9]+$ ]] && [ "$other_uid" -ge "$uid_min" ]
    }; then
      retained_user_state=1
      fail "Cannot resolve a safe home for local user $other_user; retaining ug runtime."
      continue
    fi
    home_scan_key "$other_home"
    [ -z "${selected_home_set["$HOME_SCAN_KEY"]+x}" ] || continue
    if { [ "$unselected_records_checked" -eq 0 ] || linked_parent "$other_home"; } && home_absent_for_root "$other_home"; then continue; fi
    [ "$user_switching_failed" -eq 0 ] || continue
    if ! ensure_user_switching; then
      retained_user_state=1
      user_switching_failed=1
      continue
    fi
    if user_has_ug_state_for_user "$other_user" "$other_home"; then
      warn "Unselected user profile $other_home may have UG state; keeping ug runtime (re-run with --all-users to clean all profiles)."
      retained_user_state=1
    elif [ "$UG_USER_HOME_ABSENT" -eq 0 ] && [ "$UG_USER_STATE_UNCERTAIN" -eq 0 ]; then
      home_scan_key "$other_home"; inspected_home_set["$HOME_SCAN_KEY"]=1
    fi
  done <<< "$account_records"

  # NSS may resolve a user by UID without listing it, or not resolve the UID at all.
  local discovered_home
  while IFS= read -r -d '' discovered_home; do
    home_scan_key "$discovered_home"
    [ -z "${selected_home_set["$HOME_SCAN_KEY"]+x}" ] || continue
    if [ -L "$discovered_home" ]; then
      retained_user_state=1
      fail "Discovered symlinked home $discovered_home; retaining ug runtime."
      continue
    fi
    [ -z "${inspected_home_set["$HOME_SCAN_KEY"]+x}" ] || continue
    if [ ! -r "$discovered_home" ] || [ ! -x "$discovered_home" ]; then
      retained_user_state=1
      fail "Cannot inspect discovered home $discovered_home; retaining ug runtime."
    elif user_has_ug_state "$discovered_home"; then
      warn "Discovered unselected home $discovered_home still has UG state; retaining ug runtime."
      retained_user_state=1
    fi
  done < <(list_home_directories skip-selected)

  # Keep the ug runtime if active policy refs, uncleaned user state, or recovery state depends on it.
  local retain_runtime=0
  if [ "$retained_active_policy_ref" -eq 1 ] || [ "$retained_user_state" -eq 1 ] || [ "$runtime_failure" -eq 1 ]; then
    retain_runtime=1
  elif [ "$purge" -eq 0 ] && [ "$retained_machine_state" -eq 1 ]; then
    retain_runtime=1
  fi

  local installed package bin link target entry
  if [ "$retain_runtime" -eq 1 ]; then
    if [ "$dry_run" -eq 1 ] && [ "$skip" -eq 1 ] && [ "$retained_active_policy_ref" -eq 0 ]; then
      warn 'Keeping ug runtime (/usr/local/bin/ug and /usr/local/unity-gateway) because revert was skipped and policy or recovery state was retained; retry ug revert or re-run with --purge-agent-settings.'
    else
      fail 'Keeping ug runtime (/usr/local/bin/ug and /usr/local/unity-gateway) because shared policy or user UG state was retained; resolve the warnings above and retry.'
    fi
  else
    if trusted_binary /usr/local/bin/uv; then
      installed=$(/usr/bin/env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin UV_TOOL_DIR="$prefix/tools" UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR="$prefix/python" /usr/local/bin/uv tool list 2>/dev/null || true)
      for package in unity-gateway ucode; do
        if printf '%s\n' "$installed" | grep -qE "^${package} "; then
          run /usr/bin/env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin UV_TOOL_DIR="$prefix/tools" UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR="$prefix/python" /usr/local/bin/uv tool uninstall "$package" || warn "Could not uninstall machine uv tool $package."
        fi
      done
    elif [ -e "$prefix/tools" ]; then
      warn 'No trusted MDM uv found; removing the MDM tool directory directly.'
    fi
    local root_uv=
    for candidate in /root/.local/bin/uv /usr/local/bin/uv /usr/bin/uv; do
      if trusted_binary "$candidate"; then root_uv=$candidate; break; fi
    done
    if [ -n "$root_uv" ]; then
      if installed=$(/usr/bin/env -i HOME=/root PATH=/root/.local/bin:/usr/local/bin:/usr/bin:/bin "$root_uv" tool list); then
        for package in unity-gateway ucode; do
          if printf '%s\n' "$installed" | grep -qE "^${package} "; then
            run /usr/bin/env -i HOME=/root PATH=/root/.local/bin:/usr/local/bin:/usr/bin:/bin "$root_uv" tool uninstall "$package" || fail "Could not uninstall root uv tool $package."
          fi
        done
      else
        fail 'Could not list root user uv tools.'
      fi
    elif [ -e /root/.local/bin/ug ] || [ -L /root/.local/bin/ug ] || [ -e /root/.local/bin/ucode ] || [ -L /root/.local/bin/ucode ]; then
      fail 'Cannot uninstall root user uv tool: no trusted uv found.'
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
        local has_other_modules=0 node_modules_safe=1 companions_ok=1 node_modules_dir=/usr/local/lib/node_modules
        local skipped_claude=0 skipped_codex=0 attempted_claude=0 attempted_codex=0
        local scope scan_modules_dir pkg pkg_dir skipped attempted
        for scan_modules_dir in "$node_modules_dir" "$prefix/node/lib/node_modules"; do
          [ -e "$scan_modules_dir" ] || [ -L "$scan_modules_dir" ] || continue
          if [ -L "$scan_modules_dir" ] || linked_parent "$scan_modules_dir" || [ ! -d "$scan_modules_dir" ] || [ ! -r "$scan_modules_dir" ]; then
            has_other_modules=1; node_modules_safe=0
            fail "Cannot safely inspect $scan_modules_dir; retaining MDM Node and its symlinks."
            continue
          fi
          for scope in "$scan_modules_dir"/@*; do
            [ -e "$scope" ] || [ -L "$scope" ] || continue
            if [ -L "$scope" ] || [ ! -d "$scope" ] || [ ! -r "$scope" ]; then
              has_other_modules=1; node_modules_safe=0
              fail "Cannot safely inspect scoped npm directory $scope; retaining MDM Node and its symlinks."
              continue
            fi
            for entry in "$scope"/*; do
              [ -e "$entry" ] || [ -L "$entry" ] || continue
              case "$entry" in
                "$scan_modules_dir/@anthropic-ai/claude-code"|"$scan_modules_dir/@openai/codex")
                  if [ -L "$entry" ] || [ ! -d "$entry" ] || [ ! -r "$entry" ]; then
                    has_other_modules=1; node_modules_safe=0
                    fail "Cannot safely inspect MDM npm package $entry; retaining MDM Node and its symlinks."
                  fi
                  ;;
                *) has_other_modules=1 ;;
              esac
            done
          done
          for entry in "$scan_modules_dir"/*; do
            [ -e "$entry" ] || [ -L "$entry" ] || continue
            case "$entry" in
              "$scan_modules_dir"/@*) ;;
              "$prefix/node/lib/node_modules/npm"|"$prefix/node/lib/node_modules/corepack")
                if [ -L "$entry" ] || [ ! -d "$entry" ] || [ ! -r "$entry" ]; then
                  has_other_modules=1; node_modules_safe=0
                  fail "Cannot safely inspect bundled npm package $entry; retaining MDM Node and its symlinks."
                fi
                ;;
              *) has_other_modules=1 ;;
            esac
          done
        done
        if [ "$node_modules_safe" -eq 1 ]; then
          # Classify foreign links before uninstalling either package; links can share a target.
          for bin in claude codex; do
            link=/usr/local/bin/$bin
            if [ -L "$link" ] && ! trusted_binary "$link"; then
              target=$(readlink "$link")
              warn "Leaving $link (not root-owned; may be user-installed)."
              has_other_modules=1
              case "$bin" in claude) skipped_claude=1 ;; codex) skipped_codex=1 ;; esac
              case "$target" in
                */node_modules/@anthropic-ai/claude-code/*) skipped_claude=1 ;;
                */node_modules/@openai/codex/*) skipped_codex=1 ;;
              esac
            elif [ -e "$link" ] && [ ! -L "$link" ]; then
              warn "Leaving $link (MDM ownership cannot be established)."
              has_other_modules=1
              case "$bin" in claude) skipped_claude=1 ;; codex) skipped_codex=1 ;; esac
            fi
          done
          for bin in claude codex; do
            case "$bin" in claude) [ "$skipped_claude" -eq 0 ] || continue ;; codex) [ "$skipped_codex" -eq 0 ] || continue ;; esac
            link=/usr/local/bin/$bin
            if [ -L "$link" ]; then
              target=$(readlink "$link")
              case "$target" in
                "$prefix"/*) remove "$link" ;;
                ../lib/node_modules/@anthropic-ai/claude-code/*|/usr/local/lib/node_modules/@anthropic-ai/claude-code/*)
                  if [ "$skipped_claude" -ne 0 ]; then
                    warn "Leaving $link because its package is user-installed."
                    has_other_modules=1
                    case "$bin" in claude) skipped_claude=1 ;; codex) skipped_codex=1 ;; esac
                    continue
                  fi
                  attempted_claude=1
                  if trusted_binary /usr/local/bin/npm && trusted_binary /usr/local/bin/node; then
                    run /usr/bin/env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin npm_config_prefix=/usr/local /usr/local/bin/npm uninstall -g @anthropic-ai/claude-code || { companions_ok=0; fail 'Could not uninstall global npm @anthropic-ai/claude-code.'; }
                  else
                    remove "$link" "$node_modules_dir/@anthropic-ai/claude-code"
                  fi
                  ;;
                ../lib/node_modules/@openai/codex/*|/usr/local/lib/node_modules/@openai/codex/*)
                  if [ "$skipped_codex" -ne 0 ]; then
                    warn "Leaving $link because its package is user-installed."
                    has_other_modules=1
                    case "$bin" in claude) skipped_claude=1 ;; codex) skipped_codex=1 ;; esac
                    continue
                  fi
                  attempted_codex=1
                  if trusted_binary /usr/local/bin/npm && trusted_binary /usr/local/bin/node; then
                    run /usr/bin/env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin npm_config_prefix=/usr/local /usr/local/bin/npm uninstall -g @openai/codex || { companions_ok=0; fail 'Could not uninstall global npm @openai/codex.'; }
                  else
                    remove "$link" "$node_modules_dir/@openai/codex"
                  fi
                  ;;
                *) warn "Leaving $link (not linked into $prefix or MDM npm packages)." ;;
              esac
            fi
          done
          for pkg in @anthropic-ai/claude-code @openai/codex; do
            case "$pkg" in
              @anthropic-ai/claude-code) skipped=$skipped_claude; attempted=$attempted_claude ;;
              @openai/codex) skipped=$skipped_codex; attempted=$attempted_codex ;;
            esac
            [ "$skipped" -eq 0 ] && [ "$attempted" -eq 0 ] || continue
            pkg_dir=$node_modules_dir/$pkg
            [ -e "$pkg_dir" ] || [ -L "$pkg_dir" ] || continue
            if ! trusted_directory "$pkg_dir"; then
              warn "Leaving $pkg_dir (not root-owned; may be user-installed)."
              has_other_modules=1
              case "$pkg" in @anthropic-ai/claude-code) skipped_claude=1 ;; @openai/codex) skipped_codex=1 ;; esac
            elif trusted_binary /usr/local/bin/npm && trusted_binary /usr/local/bin/node; then
              run /usr/bin/env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin npm_config_prefix=/usr/local /usr/local/bin/npm uninstall -g "$pkg" || { companions_ok=0; fail "Could not uninstall global npm $pkg."; }
            else
              remove "$pkg_dir"
            fi
          done
        else
          warn "Leaving MDM npm companions because $node_modules_dir is unsafe."
        fi
        if [ "$dry_run" -eq 0 ]; then
          for entry in "$node_modules_dir/@anthropic-ai/claude-code" "$node_modules_dir/@openai/codex"; do
            case "$entry" in
              "$node_modules_dir/@anthropic-ai/claude-code") [ "$skipped_claude" -eq 0 ] || continue ;;
              "$node_modules_dir/@openai/codex") [ "$skipped_codex" -eq 0 ] || continue ;;
            esac
            if [ -e "$entry" ] || [ -L "$entry" ]; then
              companions_ok=0
              fail "MDM npm package $entry remains; retaining Node and retry witness."
            fi
          done
          for bin in claude codex; do
            case "$bin" in claude) [ "$skipped_claude" -eq 0 ] || continue ;; codex) [ "$skipped_codex" -eq 0 ] || continue ;; esac
            link=/usr/local/bin/$bin
            if [ -L "$link" ]; then
              target=$(readlink "$link")
              case "$target" in
                "$prefix"/*|../lib/node_modules/@anthropic-ai/claude-code/*|/usr/local/lib/node_modules/@anthropic-ai/claude-code/*|../lib/node_modules/@openai/codex/*|/usr/local/lib/node_modules/@openai/codex/*)
                  companions_ok=0; fail "MDM companion link $link remains; retaining Node and retry witness." ;;
              esac
            fi
          done
        fi
        # Keep Node and the witness if any prerequisite cleanup failed.
        if [ "$has_other_modules" -ne 0 ] || [ "$companions_ok" -ne 1 ] || [ "$failures" -ne 0 ]; then
          warn "Leaving $prefix/node and its symlinks (unrelated or unsafe global npm packages or failed companion cleanup remain)."
          if [ "$companions_ok" -ne 1 ] || [ "$node_modules_safe" -ne 1 ]; then record_mdm_witness "$prefix"; fi
        else
          remove "$prefix/node"
          for bin in node npm npx; do
            [ "$failures" -eq 0 ] || break
            link=/usr/local/bin/$bin
            if [ -L "$link" ]; then
              target=$(readlink "$link")
              case "$target" in
                "$prefix"/node/*) remove "$link" ;;
                *) warn "Leaving $link (not linked into $prefix/node)." ;;
              esac
            elif [ -e "$link" ]; then warn "Leaving $link (not linked into $prefix/node)."; fi
          done
          if [ "$failures" -eq 0 ]; then remove "$prefix/uninstalled-mdm-tools.json"; fi
        fi
      fi
    elif [ "$had_mdm_prefix" -eq 1 ]; then
      # Keep a follow-up marker when MDM companion tools remain so a subsequent --remove-mdm-tools succeeds.
      local has_companion_tools=0
      [ -e "$prefix/node" ] && has_companion_tools=1
      for bin in claude codex; do
        if [ -L "/usr/local/bin/$bin" ]; then has_companion_tools=1; break; fi
      done
      if [ "$has_companion_tools" -eq 1 ]; then record_mdm_witness "$prefix"; fi
    fi
    if [ -d "$prefix" ] && [ ! -L "$prefix" ]; then
      run rmdir "$prefix" 2>/dev/null || printf 'Keeping companion files in %s\n' "$prefix"
    fi
  fi
  printf '\nUnity Gateway uninstall %s. Warnings: %s; failures: %s.\n' \
    "$( [ "$dry_run" -eq 1 ] && printf 'previewed' || printf 'finished' )" "$warnings" "$failures"
  [ "$failures" -eq 0 ] || exit 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
