param([switch]$CachedDependencies)

$ErrorActionPreference = 'Stop'
# Protected runners reach packages only through internal proxies.
$npmRegistry = if ($env:UG_COWORK_NPM_REGISTRY) { $env:UG_COWORK_NPM_REGISTRY } else { 'https://registry.npmjs.org' }
$packageIndex = if ($env:UG_COWORK_PACKAGE_INDEX) { $env:UG_COWORK_PACKAGE_INDEX } else { 'https://pypi.org/simple' }
$runtime = Join-Path $env:RUNNER_TEMP 'desktop-ug-runtime'
# One version source for every lane: the workflow's repo-level CLAUDE_VERSION. An empty
# value would make npm resolve latest and turn the cached CLI path into cowork-claude-.
if (-not $env:CLAUDE_VERSION) { throw 'CLAUDE_VERSION is required' }
$claudeSpec = "@anthropic-ai/claude-code@$env:CLAUDE_VERSION"
if ($CachedDependencies) {
    $cliBin = Join-Path $env:RUNNER_TEMP "cowork-claude-$env:CLAUDE_VERSION/node_modules/.bin"
    $env:PATH = "$cliBin;$env:PATH"
    $cliBin | Add-Content $env:GITHUB_PATH
} else {
    $npm = (Get-Command npm.cmd -ErrorAction Stop).Source
    $py = (Get-Command python.exe -ErrorAction Stop).Source
    & $py scripts/ci_npm_install.py $npm install -g $claudeSpec --no-audit --fund=false `
        --registry $npmRegistry --fetch-retries=0 --fetch-timeout=30000
    if ($LASTEXITCODE -ne 0) { throw 'Claude CLI installation failed' }
    & $py -m venv $runtime
    if ($LASTEXITCODE -ne 0) { throw 'Could not create UG runtime' }
}
$claude = (Get-Command claude.cmd -ErrorAction Stop).Source
& $claude --version
if ($LASTEXITCODE -ne 0) { throw 'Installed Claude CLI did not start' }
$python = Join-Path $runtime 'Scripts/python.exe'
$env:PIP_EXTRA_INDEX_URL = ''
# The cached runtime already holds the uv.lock-pinned dependencies; pin the checkout
# install to them so pip cannot re-resolve the pyproject ranges on top of the cache.
# Build isolation also uses the transferred wheels instead of fetching proxy metadata.
# The @(if) wrapper keeps this an array: a bare if unrolls @('--no-deps') to a string,
# and splatting a string passes its characters, so pip would see '-' as a requirement.
$pipArgs = @(if ($CachedDependencies) {
    '--no-deps', '--no-index', '--find-links', (Join-Path $runtime 'build-wheels')
})
& $python -m pip install --disable-pip-version-check --index-url $packageIndex @pipArgs .
if ($LASTEXITCODE -ne 0) { throw 'UG installation failed' }
"UG_COWORK_TEST_BINARY=$(Join-Path $runtime 'Scripts/ug.exe')" | Add-Content $env:GITHUB_ENV
# UG writes its own path into Desktop's MCP connectors from PATH, as for an installed ug.
Join-Path $runtime 'Scripts' | Add-Content $env:GITHUB_PATH
