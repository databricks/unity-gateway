$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/diagnostics.ps1"
. "$PSScriptRoot/prepare-task.ps1"
. "$PSScriptRoot/model-picker.ps1"

$logPath = [IO.Path]::GetTempFileName()
$python = (Get-Command python -ErrorAction Stop).Source
try {
    $arguments = @('-c', 'import sys; print("{\"outcome\":\"success\"}"); print("harmless warning", file=sys.stderr)', '--json')
    $result = Invoke-CoworkPluginCommand -Executable $python -Arguments $arguments -LogPath $logPath
    if ($result.outcome -ne 'success') { throw 'Stderr warning prevented parsing successful JSON' }
    if ((Get-Content $logPath -Raw) -notmatch 'harmless warning') { throw 'Stderr missing from diagnostics' }

    foreach ($code in @(
        'import sys; print("{}"); sys.exit(1)',
        'print("{\"outcome\":\"failed\"}")',
        'print("invalid JSON")'
    )) {
        $rejected = $false
        try {
            Invoke-CoworkPluginCommand -Executable $python -Arguments @('-c', $code, '--json') -LogPath $logPath | Out-Null
        } catch { $rejected = $true }
        if (-not $rejected) { throw 'Plugin command failure was accepted' }
    }

    $pluginId = 'cowork-probe@cowork-probe-marketplace'
    foreach ($payload in @(
        '[{"id":"cowork-probe@cowork-probe-marketplace","enabled":true,"installPath":"fixture"}]',
        '{"plugins":[{"pluginId":"cowork-probe@cowork-probe-marketplace","enabled":true,"installPath":"fixture"}]}',
        '{"result":{"plugins":[{"name":"cowork-probe","marketplace":"cowork-probe-marketplace","enabled":true,"installPath":"fixture"}]}}'
    )) {
        $installedPlugins = @(Find-CoworkPlugin -Payload ($payload | ConvertFrom-Json) -PluginId $pluginId)
        if ($installedPlugins.Count -ne 1 -or $installedPlugins[0].installPath -ne 'fixture' -or -not $installedPlugins[0].enabled) {
            throw 'Could not locate plugin installation in native CLI JSON'
        }
    }
    $unrelated = '{"plugins":[{"id":"another-plugin","enabled":true}]}' | ConvertFrom-Json
    if (@(Find-CoworkPlugin -Payload $unrelated -PluginId $pluginId).Count) {
        throw 'Unrelated plugin matched the fixture'
    }
} finally {
    Remove-Item -LiteralPath $logPath
}

# Use a local command stub only to exercise task preparation, not Desktop inference.
function Invoke-CoworkFixtureCommand {
    $global:LASTEXITCODE = 0
}
$fixtureRoot = Join-Path ([IO.Path]::GetTempPath()) ("cowork-task-test-" + [Guid]::NewGuid().ToString('N'))
$oldHome, $oldAppData, $oldCommand = $env:USERPROFILE, $env:LOCALAPPDATA, $env:UG_COWORK_TEST_BINARY
$oldExitCode = $global:LASTEXITCODE
try {
    $env:USERPROFILE = Join-Path $fixtureRoot 'home'
    $env:LOCALAPPDATA = Join-Path $fixtureRoot 'appdata'
    $env:UG_COWORK_TEST_BINARY = 'Invoke-CoworkFixtureCommand'
    $evidenceRoot = Join-Path $fixtureRoot 'evidence'
    $profileDir = Join-Path $env:LOCALAPPDATA 'Claude-3p/configLibrary'
    New-Item -ItemType Directory -Force -Path $profileDir, "$evidenceRoot/on", "$evidenceRoot/off" | Out-Null
    '{"targetModel":"parent"}' | Set-Content -LiteralPath "$evidenceRoot/configuration.json"
    '{"inferenceModels":[{"name":"parent"}]}' | Set-Content -LiteralPath "$profileDir/5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    $fixture = Get-Content -LiteralPath "$PSScriptRoot/task-fixture.json" -Raw | ConvertFrom-Json
    $prompts = @()
    foreach ($enabled in @($true, $false)) {
        $directory = if ($enabled) { "$evidenceRoot/on" } else { "$evidenceRoot/off" }
        $task = New-CoworkTask -Capability routing -EvidenceDirectory $directory -RoutingEnabled $enabled
        $prompts += $task.prompt
        if ($task.prompt -notmatch '^Task [0-9a-f]{8}\. ' -or
            ($task.prompt -replace '^Task [0-9a-f]{8}\. ', '') -ne $fixture.prompts.routing -or $task.Contains('expected') -or
            $task.Contains('expectedFile') -or $task.Contains('folder')) {
            throw 'Routing should use a nonce-prefixed shared prompt without a file or expected value'
        }
        if ($task.routingEnabled -ne $enabled -or $task.parentModel -ne 'parent') {
            throw 'Routing task lost its mode or parent model'
        }
    }
    if (@($prompts | Select-Object -Unique).Count -ne $prompts.Count) {
        throw 'Prepared tasks reused a prompt nonce'
    }
    if (Test-Path -LiteralPath (Join-Path $env:USERPROFILE 'Documents/CoworkProbe')) {
        throw 'Routing task unexpectedly created a folder'
    }
    $task = New-CoworkTask -Capability file -EvidenceDirectory $evidenceRoot
    if (-not $task.prompt.Contains($task.expectedFile) -or $task.prompt.Contains($task.expected) -or
        (Get-Content -LiteralPath $task.expectedFile -Raw) -cne $task.expected -or
        (Split-Path -Parent $task.expectedFile) -cne $task.folder -or
        $task.expected -cnotmatch '^file-proof-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}$') {
        throw 'File task must identify its selected file without exposing the answer'
    }
} finally {
    $env:USERPROFILE, $env:LOCALAPPDATA, $env:UG_COWORK_TEST_BINARY = $oldHome, $oldAppData, $oldCommand
    $global:LASTEXITCODE = $oldExitCode
    Remove-Item -LiteralPath $fixtureRoot -Recurse -Force -ErrorAction SilentlyContinue
}

foreach ($case in @(
    @{ Name = 'Claude Sonnet 4.6'; Match = $true },
    @{ Name = 'Claude Sonnet 4.6 1M'; Match = $true },
    @{ Name = 'Claude Sonnet 4.60'; Match = $false },
    @{ Name = 'Claude Haiku 4.5'; Match = $false }
)) {
    if ((Test-ModelOptionLabel -Name $case.Name -Label 'Claude Sonnet 4.6') -ne $case.Match) {
        throw "Incorrect model-option match for $($case.Name)"
    }
}
$sonnet = [pscustomobject]@{ name = 'system.ai.claude-sonnet-4-6'; labelOverride = 'Claude Sonnet 4.6' }
$haiku = [pscustomobject]@{ name = 'system.ai.claude-haiku-4-5'; labelOverride = 'Claude Haiku 4.5' }
Assert-CoworkModelLabel -Models @($sonnet, $haiku) -Label 'Claude Sonnet 4.6'
Assert-CoworkModelLabel -Models @([pscustomobject]@{ name = 'custom-model' }) -Label 'custom-model'
foreach ($case in @(
    @{ Models = @($haiku) },
    @{ Models = @($sonnet, [pscustomobject]@{ name = 'other'; labelOverride = 'Claude Sonnet 4.6 1M' }) }
)) {
    $rejected = $false
    try { Assert-CoworkModelLabel -Models $case.Models -Label 'Claude Sonnet 4.6' }
    catch { $rejected = $true }
    if (-not $rejected) { throw 'Missing or ambiguous model label was accepted' }
}
