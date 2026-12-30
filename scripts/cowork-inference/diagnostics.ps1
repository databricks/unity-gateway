function Set-CoworkLaunchEvidence {
    param([Collections.IDictionary]$Report, [Diagnostics.Process]$Process, [DateTime]$StartedAt)
    $evidence = [ordered]@{
        startedAt = $StartedAt.ToUniversalTime().ToString('o')
        observedAt = [DateTime]::UtcNow.ToString('o')
        runId = $env:GITHUB_RUN_ID
        runAttempt = $env:GITHUB_RUN_ATTEMPT
        job = $env:GITHUB_JOB
        commit = $env:GITHUB_SHA
        processReturned = $null -ne $Process
    }
    if ($Process) {
        try { $evidence.processId = $Process.Id }
        catch { $evidence.processIdError = $_.Exception.GetType().Name }
        try {
            $Process.Refresh()
            $evidence.exited = $Process.HasExited
        } catch { $evidence.exitStateError = $_.Exception.GetType().Name }
        if ($evidence.exited) {
            try {
                $evidence.exitCode = $Process.ExitCode
                $evidence.exitCodeAvailable = $true
            } catch {
                $evidence.exitCodeAvailable = $false
                $evidence.exitCodeError = $_.Exception.GetType().Name
            }
        }
    }
    $Report.launch = $evidence
}

function Protect-DiagnosticText {
    param([string]$Text)
    $secrets = @($env:DATABRICKS_BEARER, $env:CLAUDE_CODE_OAUTH_TOKEN, $env:DATABRICKS_CLIENT_SECRET, $env:UG_COWORK_PAT) |
        Where-Object { $_ } | ForEach-Object {
            $_
            $json = ConvertTo-Json -InputObject $_ -Compress
            $json.Substring(1, $json.Length - 2)
        } | Sort-Object { $_.Length } -Descending
    foreach ($secret in $secrets) { $Text = $Text.Replace($secret, '[REDACTED]') }
    $Text = $Text -replace '\bsk-ant-[A-Za-z0-9_-]+', '[REDACTED]'
    $Text = $Text -replace '\bdapi[0-9a-f]{32}(-\d+)?\b', '[REDACTED]'
    $Text = $Text -replace '(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+', 'Bearer [REDACTED]'
    $Text = $Text -replace '\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', '[REDACTED]'
    $Text = $Text -replace '(?i)([?&](?:code|state)=)[^&#\s"''<>]+', '$1[REDACTED]'
    return $Text
}

function Save-CoworkLogTail {
    param([string]$LogPath, [string]$OutputPath)
    if (-not (Test-Path -LiteralPath $LogPath)) { return }
    $text = (Get-Content -LiteralPath $LogPath -Tail 2000) -join "`n"
    Protect-DiagnosticText $text | Set-Content -LiteralPath $OutputPath -Encoding utf8
}

function Get-CoworkProxyLogs {
    param([string]$Root)
    Get-ChildItem $Root -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @('backend.log', 'transport.log', 'transport.log.1') }
}

function Save-CoworkDiagnosticLogs {
    param($Logs, [string]$HomePath, [string]$OutputDirectory)
    New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
    foreach ($log in $Logs) {
        $name = 'log-' + ($log.FullName.Substring($HomePath.Length) -replace '[\\/:]', '-').Trim('-')
        Save-CoworkLogTail -LogPath $log.FullName -OutputPath (Join-Path $OutputDirectory $name)
    }
}

function Get-CoworkLogPrefixHash {
    param([IO.Stream]$Stream, [long]$Length)
    [void]$Stream.Seek(0, [IO.SeekOrigin]::Begin)
    $hash = [Security.Cryptography.IncrementalHash]::CreateHash([Security.Cryptography.HashAlgorithmName]::SHA256)
    try {
        $buffer = [byte[]]::new(65536)
        while ($Length -gt 0) {
            $count = $Stream.Read($buffer, 0, [int][Math]::Min($buffer.Length, $Length))
            if ($count -eq 0) { return $null }
            $hash.AppendData($buffer, 0, $count)
            $Length -= $count
        }
        return [Convert]::ToBase64String($hash.GetHashAndReset())
    } finally { $hash.Dispose() }
}

function Get-CoworkLogCheckpoint {
    param([string]$LogPath)
    if (-not (Test-Path -LiteralPath $LogPath)) { return @{ offset = 0; prefixHash = '' } }
    try {
        $stream = [IO.File]::Open($LogPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
    } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
        return @{ offset = 0; prefixHash = '' }
    }
    try {
        $offset = $stream.Length
        return @{ offset = $offset; prefixHash = Get-CoworkLogPrefixHash $stream $offset }
    }
    finally { $stream.Dispose() }
}

function Get-CoworkVmLogSince {
    param([string]$LogPath, [long]$Offset, [string]$PrefixHash)
    if (-not (Test-Path -LiteralPath $LogPath)) { return $null }
    try {
        $stream = [IO.File]::Open($LogPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
    } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
        return $null
    } catch [IO.IOException] {
        # EAGAIN and Windows sharing/lock violations mean another process temporarily owns the file.
        if ($_.Exception.HResult -in @(11, -2147024864, -2147024863)) { return $null }
        throw
    }
    try {
        if ($stream.Length -lt $Offset -or ($Offset -gt 0 -and (Get-CoworkLogPrefixHash $stream $Offset) -ne $PrefixHash)) { $Offset = 0 }
        [void]$stream.Seek($Offset, [IO.SeekOrigin]::Begin)
        $reader = [IO.StreamReader]::new($stream)
        try { return $reader.ReadToEnd() }
        finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
}

function Test-CoworkVmReady {
    param([string]$LogPath, [long]$Offset, [string]$PrefixHash)
    $text = Get-CoworkVmLogSince -LogPath $LogPath -Offset $Offset -PrefixHash $PrefixHash
    return $null -ne $text -and ($text.Contains('[VM:start] Startup complete') -or $text.Contains('[startVM] VM already connected'))
}

# Desktop's native startup recovery deletes part of the VM bundle and quits after this marker.
function Test-CoworkVmStartupFailed {
    param([string]$LogPath, [long]$Offset, [string]$PrefixHash)
    $text = Get-CoworkVmLogSince -LogPath $LogPath -Offset $Offset -PrefixHash $PrefixHash
    return $null -ne $text -and $text.Contains('[VM:start] Startup failed')
}

function Wait-CoworkVmReady {
    param([DateTime]$Deadline, [scriptblock]$IsReady)
    do {
        if ([DateTime]::UtcNow -ge $Deadline) { throw 'Cowork VM did not become ready within the task deadline' }
        if (& $IsReady) { return }
        Start-Sleep -Milliseconds 500
    } while ($true)
}

function Convert-CoworkUiControl {
    param($Current, $Value, [scriptblock]$GetClass)
    $id = [string]$Current.AutomationId
    $row = @{
        name = Protect-DiagnosticText ([string]$Current.Name)
        type = $Current.ControlType.ProgrammaticName
        id = Protect-DiagnosticText $id
        enabled = $Current.IsEnabled
        offscreen = $Current.IsOffscreen
        focused = $Current.HasKeyboardFocus
        value = if ($null -ne $Value) { Protect-DiagnosticText ([string]$Value) } else { $null }
    }
    if ($id -eq '1152' -and $null -ne $Current.NativeWindowHandle) {
        $handle = [IntPtr]$Current.NativeWindowHandle
        if ($handle -ne [IntPtr]::Zero) {
            $row.nativeHandle = $handle.ToInt64()
            try { $row.handleClass = & $GetClass $handle }
            catch [ComponentModel.Win32Exception] { $row.handleClassError = $_.Exception.NativeErrorCode }
        }
    }
    return $row
}

function Initialize-CoworkFolderActivation {
    $script:CoworkCheckoutCommit = $null
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        try {
            $git = (Get-Command git.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
            $checkoutCommit = & $git -C $PSScriptRoot rev-parse HEAD
            if ($LASTEXITCODE -ne 0 -or $checkoutCommit -notmatch '^[0-9a-f]{40}$') { throw 'Checkout revision unavailable' }
            $script:CoworkCheckoutCommit = $checkoutCommit
        } catch { Write-Warning "Folder activation checkout identity unavailable: $($_.Exception.GetType().FullName)" }
    }
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT -and -not ('CoworkForegroundWindow' -as [type])) {
        try {
            # Compile before UI interaction so first-capture latency cannot settle a race.
            Add-Type -ErrorAction Stop @'
using System;
using System.Runtime.InteropServices;
public static class CoworkForegroundWindow {
    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
}
'@
        } catch { Write-Warning "Folder activation initialization failed: $($_.Exception.GetType().FullName)" }
    }
}

function Save-CoworkFolderActivation {
    param([string]$OutputPath, [ValidateSet('button-before', 'button-after', 'choice-before', 'choice-after')][string]$Phase, $Control)
    try {
        $row = [ordered]@{
            at = [DateTime]::UtcNow.ToString('o')
            phase = $Phase
            runId = $env:GITHUB_RUN_ID
            runAttempt = $env:GITHUB_RUN_ATTEMPT
            job = $env:GITHUB_JOB
            commit = $script:CoworkCheckoutCommit
            eventCommit = $env:GITHUB_SHA
        }
        try {
            $foreground = [CoworkForegroundWindow]::GetForegroundWindow()
            $foregroundProcess = [uint32]0
            [void][CoworkForegroundWindow]::GetWindowThreadProcessId($foreground, [ref]$foregroundProcess)
            $row.foregroundHandle = $foreground.ToInt64()
            $row.foregroundProcess = $foregroundProcess
        } catch { $row.foregroundReadError = $_.Exception.GetType().FullName }
        try {
            $current = $Control.Current
            $row.controlProcess = $current.ProcessId
            $row.controlType = $current.ControlType.ProgrammaticName
            $row.enabled = $current.IsEnabled
            $row.offscreen = $current.IsOffscreen
            $row.focused = $current.HasKeyboardFocus
            $row.patterns = @($Control.GetSupportedPatterns() | ForEach-Object ProgrammaticName)
        } catch { $row.controlReadError = $_.Exception.GetType().FullName }
        $row | ConvertTo-Json -Compress -Depth 3 | Add-Content -LiteralPath $OutputPath -Encoding utf8 -ErrorAction Stop
    } catch {
        # Capture must not replace the original native UI failure.
        Write-Warning "Folder activation capture failed: $($_.Exception.GetType().FullName)"
    }
}

function Set-CoworkFolderInput {
    param([scriptblock]$ReadEdit, [scriptblock]$WriteAndRead, [string]$Folder, [DateTime]$Deadline)
    do {
        try { $state = & $ReadEdit }
        catch [System.Windows.Automation.ElementNotAvailableException] { $state = $null }
        catch [ComponentModel.Win32Exception] {
            if ($_.Exception.NativeErrorCode -ne 1400) { throw }
            $state = $null
        }
        if ($state -and $state.enabled -and $null -ne $state.handle -and [IntPtr]$state.handle -ne [IntPtr]::Zero -and [DateTime]::UtcNow -lt $Deadline) {
            if ($state.class -cne 'Edit') { throw "Folder field 1152 has class $($state.class), not Edit" }
            $actual = & $WriteAndRead $state $Folder $Deadline
            if ($actual -cne $Folder) {
                throw "Folder field did not retain the requested path; observed: $(Protect-DiagnosticText $actual)"
            }
            $state.value = $actual
            return $state
        }
        if ([DateTime]::UtcNow -ge $Deadline) {
            throw "Folder field 1152 not ready; last type: $($state.type); enabled: $($state.enabled); handle: $($state.handle)"
        }
        Start-Sleep -Milliseconds 500
    } while ($true)
}

function Wait-CoworkFolderSelect {
    param([scriptblock]$ReadPicker, [DateTime]$Deadline)
    do {
        $state = & $ReadPicker
        if ($state.button -and [DateTime]::UtcNow -lt $Deadline) { return $state.button }
        if ([DateTime]::UtcNow -ge $Deadline) {
            $observed = if ($state.address) { $state.address } else { '<not observed>' }
            throw "Select Folder was not ready; last address: $observed"
        }
        Start-Sleep -Milliseconds 500
    } while ($true)
}

function Get-CoworkResponseError {
    param([string[]]$Names)
    foreach ($name in $Names) {
        if ($name.StartsWith('Claude responded: API Error:')) {
            return Protect-DiagnosticText $name
        }
    }
    return $null
}

function Save-CoworkPackageProbeEvidence {
    param([string]$Line, [Collections.IDictionary]$Report, [string]$OutputPath)
    if ($Line -notmatch 'Desktop package probe phase: (not-observed|query-packages|query-manifest|check-executable)(?:\s|$)') { return }
    $Report.desktopPackageProbePhase = $Matches[1]
    $Report.probeObservedAt = [DateTime]::UtcNow.ToString('o')
    $Report.runId = $env:GITHUB_RUN_ID
    $Report.runAttempt = $env:GITHUB_RUN_ATTEMPT
    $Report.job = $env:GITHUB_JOB
    $Report.commit = $env:GITHUB_SHA
    $Report | ConvertTo-Json | Set-Content -LiteralPath $OutputPath
}

# Re-run UG's package query after a probe timeout to separate a slow Windows PowerShell start from
# a slow Appx query, and a lasting stall from a transient one. Records only timings and counts.
function Measure-CoworkPackageQuery {
    param([int]$TimeoutSeconds = 90, [string]$Query)
    $result = [ordered]@{ timeoutSeconds = $TimeoutSeconds; startedAt = [DateTime]::UtcNow.ToString('o') }
    try { $result.appxServiceStatus = (Get-Service -Name AppXSvc -ErrorAction Stop).Status.ToString() }
    catch { $result.appxServiceStatus = 'unavailable' }
    if (-not $Query) {
        $Query = @'
$ErrorActionPreference = 'Stop'
$clock = [Diagnostics.Stopwatch]::StartNew()
$count = @(Get-AppxPackage -Name Claude).Count
"queryMs=$($clock.ElapsedMilliseconds)"
"packageCount=$count"
'@
    }
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Query))
    $output = [IO.Path]::GetTempFileName()
    try {
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $process = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe') `
            -ArgumentList @('-NoProfile', '-NonInteractive', '-EncodedCommand', $encoded) `
            -RedirectStandardOutput $output -NoNewWindow -PassThru
        $null = $process.Handle  # cache the handle so ExitCode is readable after WaitForExit
        $result.timedOut = -not $process.WaitForExit($TimeoutSeconds * 1000)
        # Read before the kill wait so a timeout reports the query time, not the cleanup time.
        $result.totalMs = $clock.ElapsedMilliseconds
        if ($result.timedOut) {
            try { $process.Kill(); $null = $process.WaitForExit(5000) } catch { $result.killFailed = $_.Exception.GetType().Name }
        } else { $result.exitCode = $process.ExitCode }
        foreach ($line in @(Get-Content -LiteralPath $output -ErrorAction SilentlyContinue)) {
            if ($line -match '^(queryMs|packageCount)=(\d+)$') { $result[$Matches[1]] = [long]$Matches[2] }
        }
    } finally { Remove-Item -LiteralPath $output -Force -ErrorAction SilentlyContinue }
    return $result
}
