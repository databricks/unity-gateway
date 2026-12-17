set -euo pipefail
test "$GITHUB_ACTIONS" = true
test "$(uname -s)" = Darwin
"$RUNNER_TEMP/cowork-claude-2.1.290/node_modules/.bin/claude" --version
echo "$RUNNER_TEMP/cowork-claude-2.1.290/node_modules/.bin" >> "$GITHUB_PATH"
runtime="$RUNNER_TEMP/macos-desktop-runtime"
if [ "${COWORK_RUNTIME_CACHE_HIT:-}" != true ]; then
  "$runtime/bin/uv" export --frozen --no-dev --no-emit-project --format requirements-txt \
    --output-file "$RUNNER_TEMP/cowork-requirements.txt" > /dev/null
  PIP_CONFIG_FILE=/dev/null PIP_EXTRA_INDEX_URL='' "$runtime/bin/python" -m pip install \
    --disable-pip-version-check --index-url https://pypi.org/simple \
    --require-hashes -r "$RUNNER_TEMP/cowork-requirements.txt"
fi
PIP_CONFIG_FILE=/dev/null PIP_EXTRA_INDEX_URL='' "$runtime/bin/python" -m pip install \
  --disable-pip-version-check --no-index --find-links "$runtime/build-wheels" --no-deps .
echo "UG_COWORK_PYTHON=$runtime/bin/python" >> "$GITHUB_ENV"
# UG writes its own path into Desktop's MCP connectors from PATH, as for an installed ug.
echo "$runtime/bin" >> "$GITHUB_PATH"
