$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'windows-timing.ps1')
$dir = Join-Path ([IO.Path]::GetTempPath()) "ug-windows-timing-$([guid]::NewGuid())"
New-Item -ItemType Directory -Path $dir | Out-Null
try {
  $env:GITHUB_REPOSITORY = 'unit/repo'
  $env:GITHUB_RUN_ID = '123'
  $env:GITHUB_RUN_ATTEMPT = '2'
  $env:UG_WINDOWS_TIMING_RUNNER = 'unit-runner'
  $env:PRIVATE_SECRET = 'private-secret'
  $path = Join-Path $dir 'timing.json'
  $recorder = New-WindowsTimingRecorder $path 'windows-timing.Tests.ps1' $true
  if ($null -ne (New-WindowsTimingRecorder $path 'private-secret')) { throw 'Timing accepted an unknown test name' }
  Add-WindowsTimingEvent $recorder 'child_spawn_requested' 'clean'
  & (Join-Path $env:SystemRoot 'System32\cmd.exe') /d /c 'exit /b 7'
  Add-WindowsTimingEvent $recorder 'child_exit' 'clean' $LASTEXITCODE
  if ($LASTEXITCODE -ne 7) { throw 'Timing changed the child exit code' }
  Add-WindowsTimingEvent $recorder 'test_start' 'suite' 'private-secret'
  try { throw 'controlled original failure' }
  catch {
    if ($_.Exception.Message -ne 'controlled original failure') { throw }
    Add-WindowsTimingEvent $recorder 'test_error' 'suite'
  } finally { Save-WindowsTimingRecorder $recorder }
  $text = [IO.File]::ReadAllText($path)
  $report = $text | ConvertFrom-Json
  if ($text.Contains('private-secret') -or $text.Contains($dir) -or $text.Contains($dir.Replace('\', '\\'))) { throw 'Timing leaked private content' }
  if ($report.context.run_url -ne 'https://github.com/unit/repo/actions/runs/123/attempts/2') { throw 'Run correlation missing' }
  if (-not $report.context.synthetic -or $report.context.test -ne 'windows-timing.Tests.ps1' -or $report.context.runner -ne 'unit-runner' -or $null -ne $report.context.child_pid) { throw 'Test, runner or child identity incorrect' }
  if ($report.events.Count -ne 4 -or $report.events[1].exit_code -ne 7 -or $null -ne $report.events[2].exit_code -or $report.events[3].kind -ne 'test_error') { throw 'Timing events missing' }
  if (-not $report.events[0].timestamp_utc -or $report.events[1].elapsed_ms -lt $report.events[0].elapsed_ms) { throw 'Timing order missing' }
  if ($env:GITHUB_ACTIONS -eq 'true' -and $env:RUNNER_TEMP) {
    try { [IO.File]::Copy($path, (Join-Path $env:RUNNER_TEMP 'ug-windows-timing-self-test.json'), $true) } catch { }
  }
  $before = $recorder.Events.Count
  Add-WindowsTimingEvent $recorder 'private-secret' 'suite'
  Add-WindowsTimingEvent $recorder 'test_start' 'private-secret'
  if ($recorder.Events.Count -ne $before) { throw 'Timing accepted an unknown event or phase' }
  for ($i = 0; $i -lt 40; $i++) { Add-WindowsTimingEvent $recorder 'test_start' 'suite' }
  if ($recorder.Events.Count -ne 32) { throw 'Timing events are not bounded' }
  $broken = New-WindowsTimingRecorder (Join-Path $dir 'missing\timing.json') 'windows-timing.Tests.ps1' $true
  try {
    try { throw 'original error' }
    finally { Save-WindowsTimingRecorder $broken }
  } catch {
    if ($_.Exception.Message -ne 'original error') { throw 'Timing replaced the original error' }
  }
  Write-Output 'PASS: bounded Windows timing evidence survives controlled failure without private data'
} finally {
  Remove-Item -Recurse -Force -LiteralPath $dir -ErrorAction SilentlyContinue
}
$global:LASTEXITCODE = 0
