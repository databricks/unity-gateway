# Bounded, best-effort test timing evidence; never record command arguments or paths.
function Get-WindowsTimingId($Value) {
  if ($Value -is [string] -and $Value -cmatch '^[a-zA-Z0-9_. :/-]{1,160}$') { return $Value }
  return $null
}

function New-WindowsTimingRecorder([string]$Path, [string]$TestName, [bool]$Synthetic = $false) {
  try {
    if (-not $Path -or $TestName -notin @('windows-uninstall.Tests.ps1', 'windows-timing.Tests.ps1')) { return $null }
    $repository = Get-WindowsTimingId $env:GITHUB_REPOSITORY
    $run = Get-WindowsTimingId $env:GITHUB_RUN_ID
    $attempt = Get-WindowsTimingId $env:GITHUB_RUN_ATTEMPT
    $url = $null
    if ($repository -and $run -and $attempt) {
      $url = "https://github.com/$repository/actions/runs/$run/attempts/$attempt"
    }
    return [pscustomobject]@{
      Path = $Path
      Clock = [Diagnostics.Stopwatch]::StartNew()
      Events = [Collections.ArrayList]::new()
      Context = [ordered]@{
        synthetic = $Synthetic
        repository = $repository
        run_id = $run
        run_attempt = $attempt
        run_url = $url
        job = (Get-WindowsTimingId $env:GITHUB_JOB)
        commit = (Get-WindowsTimingId $env:GITHUB_SHA)
        runner = (Get-WindowsTimingId $env:UG_WINDOWS_TIMING_RUNNER)
        runner_os = (Get-WindowsTimingId $env:RUNNER_OS)
        runner_arch = (Get-WindowsTimingId $env:RUNNER_ARCH)
        powershell_version = $PSVersionTable.PSVersion.ToString()
        test = $TestName
        parent_pid = $PID
        child_pid = $null
        request_id = $null
        trace_id = $null
      }
    }
  } catch { return $null }
}

function Add-WindowsTimingEvent($Recorder, [string]$Kind, [string]$Phase, $ExitCode = $null) {
  try {
    if ($null -eq $Recorder -or $Recorder.Events.Count -ge 32) { return }
    if ($Kind -notin @('test_start', 'test_error', 'test_exit', 'child_spawn_requested', 'child_exit')) { return }
    if ($Phase -notin @('suite', 'clean', 'retain', 'purge', 'linked_ancestor', 'dry_run_clean', 'dry_run_skip')) { return }
    if ($null -ne $ExitCode -and $ExitCode -isnot [int]) { $ExitCode = $null }
    [void]$Recorder.Events.Add([ordered]@{
      kind = $Kind
      phase = $Phase
      timestamp_utc = [DateTime]::UtcNow.ToString('o')
      elapsed_ms = $Recorder.Clock.ElapsedMilliseconds
      exit_code = $ExitCode
    })
  } catch { }
}

function Save-WindowsTimingRecorder($Recorder) {
  try {
    if ($null -eq $Recorder) { return }
    $data = [ordered]@{ schema_version = 1; context = $Recorder.Context; events = @($Recorder.Events.ToArray()) }
    $json = ConvertTo-Json -InputObject $data -Depth 6 -Compress
    [IO.File]::WriteAllText($Recorder.Path, $json, [Text.UTF8Encoding]::new($false))
  } catch { }
}
