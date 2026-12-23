set -euo pipefail
test "$GITHUB_ACTIONS" = true
test "$(uname -s)" = Darwin
# The workflow env pins the archive and the cache key together, so bumping one bumps both.
: "${CLAUDE_DESKTOP_MACOS_URL:?Set CLAUDE_DESKTOP_MACOS_URL to the pinned Claude Desktop archive}"
: "${CLAUDE_DESKTOP_MACOS_SHA256:?Set CLAUDE_DESKTOP_MACOS_SHA256 to the SHA256 of the pinned archive}"
/usr/bin/swiftc scripts/cowork-inference/macos/ui.swift -o "$RUNNER_TEMP/desktop-ui" &
swift_pid=$!
/usr/bin/swiftc tests/integration/utils/macos_ax.swift -o "$RUNNER_TEMP/desktop-pointer" &
pointer_pid=$!
trap 'kill "$swift_pid" "$pointer_pid" 2>/dev/null || true' EXIT
evidence="$RUNNER_TEMP/macos-cowork-evidence"
mkdir -p "$evidence"
# Gatekeeper can reject a restored bundle that still passes codesign
# verification, so a cached app must pass both before it is trusted.
if [ "${COWORK_VERIFIED_APP_CACHE_HIT:-}" = true ] &&
  /usr/bin/codesign --verify --deep --strict /Applications/Claude.app &&
  /usr/sbin/spctl --assess --type execute /Applications/Claude.app; then
  :
else
  archive="$RUNNER_TEMP/Claude.zip"
  if [ ! -f "$archive" ]; then
    curl --fail --location --retry 4 --retry-all-errors --retry-delay 30 --retry-max-time 600 --max-time 300 \
      "$CLAUDE_DESKTOP_MACOS_URL" \
      --output "$archive"
  fi
  echo "$CLAUDE_DESKTOP_MACOS_SHA256  $archive" | shasum -a 256 --check
  # Reinstall into a clean directory when a restored app fails verification.
  rm -rf /Applications/Claude.app
  /usr/bin/ditto -x -k "$archive" /Applications
fi
/usr/bin/codesign --verify --deep --strict /Applications/Claude.app
/usr/bin/codesign -dv --verbose=4 /Applications/Claude.app 2> "$evidence/signature.txt"
grep -Fx 'TeamIdentifier=Q6L2SF6YDW' "$evidence/signature.txt"
/usr/sbin/spctl --assess --type execute --verbose=2 /Applications/Claude.app
/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' /Applications/Claude.app/Contents/Info.plist > "$evidence/version.txt"
test "$(cat "$evidence/version.txt")" = 4.23118.0
sw_vers > "$evidence/os.txt"
uname -m >> "$evidence/os.txt"
/usr/bin/sudo /usr/bin/env GITHUB_ACTIONS="$GITHUB_ACTIONS" \
  "$pythonLocation/bin/python3" scripts/cowork-inference/update-policy.py
wait "$swift_pid"
wait "$pointer_pid"
trap - EXIT
