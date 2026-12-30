$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/diagnostics.ps1"
if (-not $env:UCODE_TEST_WORKSPACE -or -not ($env:DATABRICKS_BEARER -or $env:DATABRICKS_BEARER_COMMAND)) {
    throw 'Existing CI workspace and a bearer or bearer command are required'
}
$python = Join-Path (Split-Path -Parent $env:UG_COWORK_TEST_BINARY) 'python.exe'
$provider = $env:UG_COWORK_PROVIDER
$relay = $env:UG_COWORK_RELAY -eq 'true'
$targetModel = if ($env:UG_COWORK_MODEL) { $env:UG_COWORK_MODEL } else { 'system.ai.claude-haiku-4-5' }
if ($relay -and -not $provider) { throw 'A relay test requires a model provider service' }
$config = Join-Path $env:USERPROFILE '.databrickscfg'
# Desktop gives connectors a near-empty environment, so MCP lanes use a PAT profile read from disk.
$usePat = $env:UG_COWORK_MCP -eq 'true'
if ($usePat) {
    $pat = & $python "$PSScriptRoot/desktop-pat.py" create --config $config `
        --state (Join-Path $env:RUNNER_TEMP 'cowork-pat-id')
    if ($LASTEXITCODE -ne 0 -or -not $pat) { throw 'Could not mint the Desktop PAT' }
    "::add-mask::$pat"
    "UG_COWORK_PAT=$pat" | Add-Content $env:GITHUB_ENV
} else {
    @('[desktop-ci]', "host = $env:UCODE_TEST_WORKSPACE", 'auth_type = databricks-cli') |
        Set-Content -LiteralPath $config
}
$root = Join-Path $env:LOCALAPPDATA 'Claude-3p'
$rootExisted = Test-Path $root
if (-not $env:CLAUDE_DESKTOP_EXECUTABLE -or
    -not (Test-Path -LiteralPath $env:CLAUDE_DESKTOP_EXECUTABLE -PathType Leaf)) {
    throw 'Verified Claude Desktop installation is required before preparing application data'
}
if (@(Get-Process -Name Claude -ErrorAction SilentlyContinue).Count) {
    throw 'Desktop must not be running before the first configured launch'
}
$report = [ordered]@{
    claude3pRootExistedAfterInstall = $rootExisted
    profile = 'desktop-ci'
    modelProvider = $provider
    relay = $relay
    usePat = $usePat
}
$report | ConvertTo-Json |
    Set-Content "$env:RUNNER_TEMP/cowork-inference/configuration.json"
$providerArgs = if ($provider) { @('--provider', $provider) } else { @() }
$mcpService = (Get-Content -Raw -LiteralPath "$PSScriptRoot/task-fixture.json" | ConvertFrom-Json).mcpService
$mcpArgs = if ($env:UG_COWORK_MCP -eq 'true') { @('--mcp', $mcpService) } else { @() }
# @(...) keeps a one-item list an array, so splatting passes the flag, not its characters.
$patArgs = @(if ($usePat) { '--use-pat' })
& $env:UG_COWORK_TEST_BINARY configure --profile desktop-ci `
    --agents claude --user --disable-databricks-ai-tools --skip-validate --skip-upgrade @providerArgs @mcpArgs @patArgs |
    ForEach-Object {
        Write-Host $_
        try {
            Save-CoworkPackageProbeEvidence -Line ([string]$_) -Report $report `
                -OutputPath "$env:RUNNER_TEMP/cowork-inference/configuration.json"
        } catch { Write-Warning "Package probe evidence capture failed: $($_.Exception.GetType().Name)" }
    }
$configureExitCode = $LASTEXITCODE
# The recheck times only the package query, so it cannot explain a stall in a later probe phase.
if ($report.desktopPackageProbePhase -in @('not-observed', 'query-packages')) {
    try {
        $report.packageQueryRecheck = Measure-CoworkPackageQuery
        $report | ConvertTo-Json | Set-Content "$env:RUNNER_TEMP/cowork-inference/configuration.json"
    } catch { Write-Warning "Package query recheck failed: $($_.Exception.GetType().Name)" }
}
if ($configureExitCode -ne 0) { throw 'UG configure failed' }
$profilePath = Join-Path $env:LOCALAPPDATA 'Claude-3p/configLibrary/5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json'
if (-not (Test-Path $profilePath)) { throw 'UG did not create its Desktop profile' }
$desktopProfile = Get-Content -Raw $profilePath | ConvertFrom-Json
if ($desktopProfile.inferenceProvider -ne 'gateway') { throw 'Desktop profile is not using gateway inference' }
$configuredProvider = [string]$desktopProfile.inferenceCustomHeaders.'Databricks-Model-Provider-Service'
if ($configuredProvider -cne [string]$provider) {
    throw "Desktop profile routes to model provider service '$configuredProvider', expected '$provider'"
}
$parentSchema = $desktopProfile.inferenceCustomHeaders.'Databricks-Model-Service-Parent-Schema'
if (-not $provider -and $parentSchema -and $parentSchema -ne 'system.ai') {
    throw 'This test requires the system.ai model-service schema'
}
$helperArgs = @($desktopProfile.inferenceCredentialHelperArgs)
if (($helperArgs -ccontains '--relay') -ne $relay) {
    throw "Desktop credential helper relay mode is $(-not $relay), expected $relay"
}
if (($helperArgs -ccontains '--claude-binary') -ne $relay) {
    throw "Desktop credential helper Claude CLI binary presence is $(-not $relay), expected $relay"
}
$modelIdHelper = Join-Path $PSScriptRoot '../../tests/integration/utils/model_discovery.py'
$targetModelId = $targetModel
if (-not $provider) {
    $targetModelId = & $python $modelIdHelper $targetModel
    if ($LASTEXITCODE -ne 0 -or -not $targetModelId) { throw 'Could not resolve the Desktop model ID' }
}
$models = @($desktopProfile.inferenceModels | Where-Object { $_.name -ceq $targetModelId })
if ($models.Count -ne 1) { throw "Expected Claude model $targetModel is missing from the configured profile" }
$label = $models[0].labelOverride
if (-not $label) { $label = $targetModelId }
$matchingLabels = @($desktopProfile.inferenceModels | Where-Object { $_.labelOverride -ceq $label -or $_.name -ceq $label })
if ($matchingLabels.Count -ne 1) { throw 'Configured target model label is ambiguous' }
$report.configured = $true
$report.provider = $desktopProfile.inferenceProvider
$report.targetModel = $targetModel
$report.targetModelId = $targetModelId
$report.targetModelLabel = $label
$report | ConvertTo-Json |
    Set-Content "$env:RUNNER_TEMP/cowork-inference/configuration.json"
