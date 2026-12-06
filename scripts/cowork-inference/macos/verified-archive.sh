set -euo pipefail
archive="$1"
url="$2"
checksum="$3"
if [ -f "$archive" ]; then
  if printf '%s  %s\n' "$checksum" "$archive" | shasum -a 256 --check --status; then
    exit 0
  fi
  rm -f "$archive"
fi
curl --fail --location --retry 2 --max-time 300 "$url" --output "$archive"
printf '%s  %s\n' "$checksum" "$archive" | shasum -a 256 --check
