$ErrorActionPreference = 'Stop'
if (-not ('System.Windows.Automation.ElementNotAvailableException' -as [type])) {
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
    } else {
        Add-Type 'namespace System.Windows.Automation { public class ElementNotAvailableException : System.Exception {} }'
    }
}
if (-not ('System.Windows.Automation.ElementNotAvailableException' -as [type])) {
    throw 'UI Automation element exception type is unavailable'
}
$diagnosticsSource = Get-Content -LiteralPath "$PSScriptRoot/diagnostics.ps1" -Raw
$taskSource = Get-Content -LiteralPath "$PSScriptRoot/test-task.ps1" -Raw
if (($diagnosticsSource + $taskSource) -match '\[Windows\.Automation\.ElementNotAvailableException\]') {
    throw 'UI Automation exception catches must use the fully qualified type'
}
$readyIndex = $taskSource.IndexOf('Wait-CoworkVmReady -Deadline $deadline')
$approvalIndex = $taskSource.IndexOf('Invoke-Control $allow')
if ($readyIndex -lt 0 -or $approvalIndex -le $readyIndex) {
    throw 'Tool permission must follow the VM readiness wait'
}
. "$PSScriptRoot/diagnostics.ps1"
if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
    Initialize-CoworkFolderActivation
    if (-not ('CoworkForegroundWindow' -as [type])) {
        throw 'The foreground helper must be compiled before the first UI observation'
    }
    Add-Type -AssemblyName System.Windows.Forms, UIAutomationClient, UIAutomationTypes
    $activationPath = [IO.Path]::GetTempFileName()
    $form = [Windows.Forms.Form]::new()
    $button = [Windows.Forms.Button]::new()
    $button.Text = 'private-prompt-not-for-artifacts'
    $form.Controls.Add($button)
    try {
        $form.Show()
        [Windows.Forms.Application]::DoEvents()
        $control = [Windows.Automation.AutomationElement]::FromHandle($button.Handle)
        Save-CoworkFolderActivation -OutputPath $activationPath -Phase button-before -Control $control
        $records = @(Get-Content -LiteralPath $activationPath | Where-Object { $_ } | ForEach-Object { $_ | ConvertFrom-Json })
        if ($records.Count -ne 1 -or $records[0].phase -ne 'button-before' -or
            $records[0].controlProcess -ne $PID -or $records[0].controlType -ne 'ControlType.Button' -or
            $records[0].foregroundHandle -isnot [long] -or $records[0].foregroundProcess -isnot [long] -or
            $records[0].enabled -ne $true -or $records[0].offscreen -ne $false -or $records[0].focused -isnot [bool] -or
            $records[0].patterns -notcontains 'InvokePatternIdentifiers.Pattern' -or -not $records[0].at) {
            throw 'Native folder activation metadata must serialize the observed control'
        }
        $allowed = @('at', 'phase', 'runId', 'runAttempt', 'job', 'commit', 'eventCommit', 'foregroundHandle', 'foregroundProcess',
            'controlProcess', 'controlType', 'enabled', 'offscreen', 'focused', 'patterns', 'controlReadError', 'foregroundReadError')
        if (@($records | ForEach-Object { $_.PSObject.Properties.Name } | Where-Object { $_ -notin $allowed }).Count -or
            (Get-Content -LiteralPath $activationPath -Raw).Contains($button.Text)) {
            throw 'Folder activation evidence must contain only bounded metadata, never control text'
        }
        Save-CoworkFolderActivation -OutputPath $activationPath -Phase choice-before -Control $null
        $partial = Get-Content -LiteralPath $activationPath -Tail 1 | ConvertFrom-Json
        if (-not $partial.controlReadError -or $null -eq $partial.foregroundHandle) {
            throw 'Unavailable controls must retain foreground observations and an explicit read error'
        }
        $captureOutput = @(& {
            $ErrorActionPreference = 'Continue'
            Save-CoworkFolderActivation -OutputPath (Join-Path $activationPath 'missing.jsonl') -Phase button-before -Control $control
        } 2>&1 3>&1)
        if ($captureOutput.Count -ne 1 -or $captureOutput[0] -isnot [System.Management.Automation.WarningRecord] -or
            $captureOutput[0].Message -notlike 'Folder activation capture failed:*' -or
            $captureOutput[0].Message.Contains($activationPath)) {
            throw 'Artifact write failures must emit only a metadata warning, independent of caller error preferences'
        }
        $identityPath = [IO.Path]::GetTempFileName()
        try {
            $powershell = (Get-Process -Id $PID).Path
            & $powershell -NoProfile -NonInteractive -File "$PSScriptRoot/test-folder-identity.ps1" -IdentityOutputPath $identityPath
            if ($LASTEXITCODE -ne 0) { throw 'Checkout identity child check failed' }
            $identity = Get-Content -LiteralPath $identityPath | ConvertFrom-Json
            $git = (Get-Command git.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
            $expectedCommit = & $git -C $PSScriptRoot rev-parse HEAD
            if ($LASTEXITCODE -ne 0 -or $identity.commit -cne $expectedCommit -or
                $identity.eventCommit -cne 'different-event-revision' -or $identity.commit -ceq $identity.eventCommit) {
                $recorded = if ($identity.commit -match '^[0-9a-f]{40}$') { $identity.commit } else { 'unavailable' }
                $expected = if ($expectedCommit -match '^[0-9a-f]{40}$') { $expectedCommit } else { 'unavailable' }
                throw "Checkout identity mismatch: recorded=$recorded; expected=$expected; eventMatches=$($identity.eventCommit -ceq 'different-event-revision')"
            }
        } finally { Remove-Item -LiteralPath $identityPath -Force }
    } finally {
        $form.Dispose()
        Remove-Item -LiteralPath $activationPath -Force
    }

    . "$PSScriptRoot/folder-dialog-events.ps1"
    $folderDialogName = 'Add folders to this session'
    $observer = $null
    $longObserver = $null
    $eventForm = $null
    $createdForm = $null
    $eventEvidencePath = $null
    $eventFailure = $null
    try {
        $observer = [CoworkFolderDialogEvents]::new($folderDialogName)
        $eventForm = [Windows.Forms.Form]::new()
        $createdForm = [Windows.Forms.Form]::new()
        $eventEvidencePath = [IO.Path]::GetTempFileName()
        $eventForm.Text = 'private-prompt-not-for-artifacts'
        $eventForm.Show()
        $createdForm.Text = $folderDialogName
        $createdForm.Show()
        $deadline = [DateTime]::UtcNow.AddSeconds(5)
        do {
            [Windows.Forms.Application]::DoEvents()
            $observed = @($observer.Snapshot())
            if (@($observed | Where-Object { $_.Window -eq $createdForm.Handle.ToInt64() }).Count) { break }
            Start-Sleep -Milliseconds 50
        } until ([DateTime]::UtcNow -ge $deadline)
        if (@($observed | Where-Object { $_.Window -eq $createdForm.Handle.ToInt64() }).Count -eq 0) {
            throw 'Matching sentinel window was not recorded'
        }
        if (@($observed | Where-Object { $_.Window -eq $eventForm.Handle.ToInt64() }).Count) {
            throw 'Unrelated window must not be recorded'
        }
        $eventForm.Hide()
        $eventForm.Text = $folderDialogName
        $eventForm.Show()
        [Windows.Forms.Application]::DoEvents()
        $deadline = [DateTime]::UtcNow.AddSeconds(5)
        do {
            [Windows.Forms.Application]::DoEvents()
            $observed = @($observer.Snapshot())
            $changedKinds = @($observed | Where-Object { $_.Window -eq $eventForm.Handle.ToInt64() } | ForEach-Object { $_.Event })
            $createdKinds = @($observed | Where-Object { $_.Window -eq $createdForm.Handle.ToInt64() } | ForEach-Object { $_.Event })
            if (0x8000 -in $createdKinds -and 0x8002 -in $changedKinds -and 0x800C -in $changedKinds -and
                @($observed | Where-Object { $_.Visible }).Count) { break }
            Start-Sleep -Milliseconds 50
        } until ([DateTime]::UtcNow -ge $deadline)
        if (0x8000 -notin $createdKinds -or 0x8002 -notin $changedKinds -or 0x800C -notin $changedKinds -or
            @($observed | Where-Object { $_.Visible }).Count -eq 0) {
            throw "Window events timed out: created=$($createdKinds -join ','); changed=$($changedKinds -join ',')"
        }
        try { throw 'controlled picker timeout' }
        catch { $eventReport = @{ error = $_.Exception.Message } }
        finally {
            Set-CoworkFolderEventEvidence -Observer $observer -Report $eventReport
            $eventReport | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $eventEvidencePath
        }
        $captured = Get-Content -LiteralPath $eventEvidencePath -Raw | ConvertFrom-Json
        $changedKinds = @($captured.folderEvents | Where-Object { $_.Window -eq $eventForm.Handle.ToInt64() } | ForEach-Object { $_.Event })
        $createdKinds = @($captured.folderEvents | Where-Object { $_.Window -eq $createdForm.Handle.ToInt64() } | ForEach-Object { $_.Event })
        if ($captured.error -ne 'controlled picker timeout') { throw 'Failure evidence lost the original error' }
        if ($captured.folderEvents.Count -eq 0) { throw 'Failure evidence has no native window events' }
        if (@($captured.folderEvents | Where-Object { $_.Process -ne $PID }).Count) { throw 'Window event has the wrong process' }
        if (0x8000 -notin $createdKinds -or 0x8002 -notin $changedKinds -or 0x800C -notin $changedKinds) {
            throw 'Failure evidence lost a native event kind'
        }
        if ($captured.folderEvents[0].EventTick -isnot [long] -or $captured.folderEvents[0].ReceivedTick -isnot [long]) {
            throw 'Window event is missing numeric clock ticks'
        }
        if (@($captured.folderEvents | Where-Object { $_.Visible }).Count -eq 0) { throw 'No captured window was visible' }
        if ($captured.folderEventsOverflow -or $captured.folderEventStopError -or $captured.folderEventReadError -or
            $captured.folderEventListenerError -or $captured.folderEventCallbackError) { throw 'Window event collection failed or overflowed' }
        $allowedEvents = @('Event', 'EventTick', 'ReceivedTick', 'Window', 'Process', 'Visible')
        if (@($captured.folderEvents | ForEach-Object { $_.PSObject.Properties.Name } | Where-Object { $_ -notin $allowedEvents }).Count -or
            (Get-Content -LiteralPath $eventEvidencePath -Raw).Contains('private-prompt-not-for-artifacts')) {
            throw 'Window events must contain only bounded metadata'
        }
        $missingObserverReport = @{ error = 'controlled picker timeout' }
        Set-CoworkFolderEventEvidence -Observer $null -Report $missingObserverReport
        if ($missingObserverReport.error -ne 'controlled picker timeout' -or
            -not $missingObserverReport.folderEventStopError -or -not $missingObserverReport.folderEventReadError) {
            throw 'Unavailable event capture must preserve the original error'
        }
        $longTitle = $folderDialogName + ('x' * 64)
        $longObserver = [CoworkFolderDialogEvents]::new($longTitle)
        $createdForm.Hide()
        $createdForm.Text = $longTitle + '-private-prompt-not-for-artifacts'
        $createdForm.Show()
        $eventForm.Hide()
        $eventForm.Text = $longTitle
        $eventForm.Show()
        $deadline = [DateTime]::UtcNow.AddSeconds(5)
        do {
            [Windows.Forms.Application]::DoEvents()
            $observed = @($longObserver.Snapshot())
            if (@($observed | Where-Object { $_.Window -eq $eventForm.Handle.ToInt64() }).Count) { break }
            Start-Sleep -Milliseconds 50
        } until ([DateTime]::UtcNow -ge $deadline)
        if (@($observed | Where-Object { $_.Window -eq $eventForm.Handle.ToInt64() }).Count -eq 0) {
            throw 'Long matching sentinel window was not recorded'
        }
        if (@($observed | Where-Object { $_.Window -eq $createdForm.Handle.ToInt64() }).Count) {
            throw 'A longer title sharing the prefix must not match'
        }
        $createdForm.Hide()
        $createdForm.Text = $longTitle
        $createdForm.Show()
        $deadline = [DateTime]::UtcNow.AddSeconds(5)
        do {
            [Windows.Forms.Application]::DoEvents()
            $observed = @($longObserver.Snapshot())
            if (@($observed | Where-Object { $_.Window -eq $createdForm.Handle.ToInt64() }).Count) { break }
            Start-Sleep -Milliseconds 50
        } until ([DateTime]::UtcNow -ge $deadline)
        if (@($observed | Where-Object { $_.Window -eq $createdForm.Handle.ToInt64() }).Count -eq 0) {
            throw 'Long matching window title was not recorded'
        }
        for ($i = 0; $i -lt 40; $i++) {
            $createdForm.Text = $longTitle + '-suffix'
            $createdForm.Text = $longTitle
            [Windows.Forms.Application]::DoEvents()
            Start-Sleep -Milliseconds 20
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(5)
        do {
            [Windows.Forms.Application]::DoEvents()
            if ($longObserver.Overflow) { break }
            Start-Sleep -Milliseconds 50
        } until ([DateTime]::UtcNow -ge $deadline)
        if (-not $longObserver.Overflow -or $longObserver.Snapshot().Count -ne 32) {
            throw 'Window event collection must stop at 32 and report overflow'
        }
        $longObserver.Dispose()
    } catch { $eventFailure = $_ }
    finally {
        foreach ($cleanup in @(
            { if ($eventForm) { $eventForm.Dispose() } },
            { if ($createdForm) { $createdForm.Dispose() } },
            { if ($observer) { $observer.Dispose() } },
            { if ($longObserver) { $longObserver.Dispose() } },
            { if ($eventEvidencePath) { Remove-Item -LiteralPath $eventEvidencePath -Force } }
        )) {
            try { & $cleanup }
            catch {
                if (-not $eventFailure) { $eventFailure = $_ }
                else { Write-Warning "Additional event test cleanup failure: $($_.Exception.GetType().Name)" -WarningAction Continue }
            }
        }
    }
    if ($eventFailure) { throw $eventFailure }
}
$launchEvidencePath = [IO.Path]::GetTempFileName()
$launchProcess = $null
try {
    $launchStartedAt = [DateTime]::UtcNow
    $launchProcess = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList '-NoProfile', '-Command', 'exit 23' -PassThru
    $null = $launchProcess.Handle
    if (-not $launchProcess.WaitForExit(10000)) { throw 'Launch evidence child did not exit' }
    $originalFailure = 'controlled launch failure'
    try { throw $originalFailure }
    catch { $launchReport = @{ error = $_.Exception.Message } }
    finally {
        Set-CoworkLaunchEvidence -Report $launchReport -Process $launchProcess -StartedAt $launchStartedAt
        $launchReport | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $launchEvidencePath
    }
    $capturedLaunch = Get-Content -LiteralPath $launchEvidencePath -Raw | ConvertFrom-Json
    if ($capturedLaunch.error -cne $originalFailure -or -not $capturedLaunch.launch.exited -or
        $capturedLaunch.launch.exitCode -ne 23 -or $capturedLaunch.launch.processId -ne $launchProcess.Id) {
        throw 'Failure artifact must preserve the original error and native child exit'
    }
    $allowedLaunchFields = @('startedAt', 'observedAt', 'runId', 'runAttempt', 'job', 'commit', 'processReturned', 'processId', 'exited', 'exitCodeAvailable', 'exitCode', 'processIdError', 'exitStateError', 'exitCodeError')
    if (@($capturedLaunch.launch.PSObject.Properties.Name | Where-Object { $_ -notin $allowedLaunchFields }).Count) {
        throw 'Launch evidence must contain only bounded lifecycle metadata'
    }
    $missingReport = @{}
    Set-CoworkLaunchEvidence -Report $missingReport -Process $null -StartedAt $launchStartedAt
    $missingLaunch = $missingReport.launch
    if ($missingLaunch.processReturned -or $missingLaunch.Contains('exitCode')) {
        throw 'A failed spawn must not invent process identity or exit status'
    }
    $launchProcess = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList '-NoProfile', '-Command', 'Start-Sleep -Seconds 30' -PassThru
    $runningReport = @{}
    Set-CoworkLaunchEvidence -Report $runningReport -Process $launchProcess -StartedAt ([DateTime]::UtcNow)
    $runningLaunch = $runningReport.launch
    if (-not $runningLaunch.processReturned -or $runningLaunch.exited -or $runningLaunch.Contains('exitCode')) {
        throw 'A running child must remain distinct from an exited child'
    }
    $fastProcess = Start-Process -FilePath $env:ComSpec -ArgumentList '/d', '/c', 'exit 23' -PassThru
    $fastDeadline = [DateTime]::UtcNow.AddSeconds(10)
    while (Get-Process -Id $fastProcess.Id -ErrorAction SilentlyContinue) {
        if ([DateTime]::UtcNow -ge $fastDeadline) { throw 'Fast-exit child did not exit' }
        Start-Sleep -Milliseconds 25
    }
    $fastReport = @{ error = $originalFailure }
    Set-CoworkLaunchEvidence -Report $fastReport -Process $fastProcess -StartedAt $launchStartedAt
    $fastReport | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $launchEvidencePath
    $fastCapture = Get-Content -LiteralPath $launchEvidencePath -Raw | ConvertFrom-Json
    if ($fastCapture.error -cne $originalFailure -or $fastCapture.launch.processId -ne $fastProcess.Id -or
        (-not $fastCapture.launch.exited -and -not $fastCapture.launch.exitStateError)) {
        throw 'Fast-exit evidence must retain PID and an observed or explicitly unavailable exit state'
    }
    if ($fastCapture.launch.exitCodeAvailable -and $fastCapture.launch.exitCode -ne 23) {
        throw 'An available fast-exit code must match the native child exit'
    }
} finally {
    if ($launchProcess -and -not $launchProcess.HasExited) {
        $launchProcess.Kill()
        [void]$launchProcess.WaitForExit(10000)
    }
    Remove-Item -LiteralPath $launchEvidencePath -Force
}
$savedBearer = $env:DATABRICKS_BEARER
$savedOAuthToken = $env:CLAUDE_CODE_OAUTH_TOKEN
$savedClientSecret = $env:DATABRICKS_CLIENT_SECRET
try {
    $env:DATABRICKS_BEARER = 'known-fixture-token'
    $env:CLAUDE_CODE_OAUTH_TOKEN = 'known-oauth-fixture'
    $env:DATABRICKS_CLIENT_SECRET = 'known-client-secret'
    # Built at runtime so the fixture never looks like a committed token.
    $fakePat = 'dapi' + ('0' * 32) + '-2'
    $cases = @(
        @{ input = 'error: known-fixture-token'; expected = 'error: [REDACTED]' },
        @{ input = 'relay known-oauth-fixture'; expected = 'relay [REDACTED]' },
        @{ input = 'secret known-client-secret'; expected = 'secret [REDACTED]' },
        @{ input = 'token sk-ant-oat01-unrelated_token'; expected = 'token [REDACTED]' },
        @{ input = "pat $fakePat end"; expected = 'pat [REDACTED] end' },
        @{ input = 'Authorization: Bearer unrelated-token'; expected = 'Authorization: Bearer [REDACTED]' },
        @{ input = 'token=eyJhbGci.eyJzdWI.signature'; expected = 'token=[REDACTED]' },
        @{ input = 'callback ?code=synthetic-code&state=synthetic-state'; expected = 'callback ?code=[REDACTED]&state=[REDACTED]' },
        @{ input = 'Claude responded: 48213'; expected = 'Claude responded: 48213' },
        @{ input = ''; expected = '' }
    )
    foreach ($case in $cases) {
        if ((Protect-DiagnosticText $case.input) -cne $case.expected) {
            throw 'Diagnostic redaction assertion failed'
        }
    }
    $env:DATABRICKS_BEARER = 'overlap'
    $env:DATABRICKS_CLIENT_SECRET = 'overlap-long"\\secret'
    $value = Protect-DiagnosticText "prefix $($env:DATABRICKS_CLIENT_SECRET) suffix"
    $encoded = @{ value = $value } | ConvertTo-Json
    if ($value -cne 'prefix [REDACTED] suffix' -or $encoded -match 'overlap|secret') {
        throw 'UI values must redact overlapping credentials before JSON serialization'
    }
    $escaped = @{ authorization = $env:DATABRICKS_CLIENT_SECRET } | ConvertTo-Json -Compress
    if ((Protect-DiagnosticText $escaped) -match 'overlap|secret') {
        throw 'JSON-escaped credentials must be redacted from captured transcripts'
    }
    $env:DATABRICKS_BEARER = 'known-fixture-token'
    $responseError = 'Claude responded: API Error: Request rejected (429)'
    if ((Get-CoworkResponseError @('Start task', "$responseError known-fixture-token")) -cne "$responseError [REDACTED]") {
        throw 'Cowork API error must retain the provider status and redact credentials'
    }
    foreach ($name in @('Claude responded: 48213', 'You said: Claude responded: API Error: 429', 'API Error: 429')) {
        if ($null -ne (Get-CoworkResponseError @($name))) {
            throw 'Only an assistant API error may stop inference'
        }
    }
    if ($null -ne (Get-CoworkResponseError @())) {
        throw 'An empty conversation has no API error'
    }
    $vmLog = [IO.Path]::GetTempFileName()
    try {
        Set-Content -LiteralPath $vmLog -Value '[VM:start] Startup complete, total time: 1ms' -Encoding utf8
        $checkpoint = Get-CoworkLogCheckpoint -LogPath $vmLog
        $offset = $checkpoint.offset
        $prefixHash = $checkpoint.prefixHash
        if ($offset -le 0 -or -not $prefixHash) { throw 'Existing VM log checkpoint must preserve its prefix' }
        if (Test-CoworkVmReady -LogPath $vmLog -Offset $offset -PrefixHash $prefixHash) { throw 'An earlier VM startup is not current readiness' }
        Add-Content -LiteralPath $vmLog -Value '[VM:steps] download_and_sdk_prepare started' -Encoding utf8
        if (Test-CoworkVmReady -LogPath $vmLog -Offset $offset -PrefixHash $prefixHash) { throw 'An unfinished VM startup is not ready' }
        Add-Content -LiteralPath $vmLog -Value '[startVM] VM already connected' -Encoding utf8
        if (-not (Test-CoworkVmReady -LogPath $vmLog -Offset $offset -PrefixHash $prefixHash)) { throw 'A fresh VM reconnect must be ready' }
        Add-Content -LiteralPath $vmLog -Value '[VM:start] Startup complete, total time: 100ms' -Encoding utf8
        if (-not (Test-CoworkVmReady -LogPath $vmLog -Offset $offset -PrefixHash $prefixHash)) { throw 'Completed VM startup must be ready' }
        Set-Content -LiteralPath $vmLog -Value '[VM:start] Startup complete' -Encoding utf8
        if (-not (Test-CoworkVmReady -LogPath $vmLog -Offset $offset -PrefixHash $prefixHash)) { throw 'A rotated log must still show readiness' }
        Set-Content -LiteralPath $vmLog -Value ('[VM:start] Startup complete' + ('x' * 200)) -Encoding utf8
        if (-not (Test-CoworkVmReady -LogPath $vmLog -Offset $offset -PrefixHash $prefixHash)) { throw 'A longer replacement must still show readiness' }
    } finally { Remove-Item -LiteralPath $vmLog -Force }
    $failedLog = [IO.Path]::GetTempFileName()
    try {
        Set-Content -LiteralPath $failedLog -Value '[VM:start] Startup failed: Error: request timed out after 30s' -Encoding utf8
        $checkpoint = Get-CoworkLogCheckpoint -LogPath $failedLog
        if (Test-CoworkVmStartupFailed -LogPath $failedLog -Offset $checkpoint.offset -PrefixHash $checkpoint.prefixHash) {
            throw 'An earlier launch startup failure is not current'
        }
        Add-Content -LiteralPath $failedLog -Value '[VM:steps] sdk_install started' -Encoding utf8
        if (Test-CoworkVmStartupFailed -LogPath $failedLog -Offset $checkpoint.offset -PrefixHash $checkpoint.prefixHash) {
            throw 'An unfinished VM startup has not failed'
        }
        Add-Content -LiteralPath $failedLog -Value '[VM:start] Startup failed: Error: request timed out after 30s' -Encoding utf8
        if (-not (Test-CoworkVmStartupFailed -LogPath $failedLog -Offset $checkpoint.offset -PrefixHash $checkpoint.prefixHash)) {
            throw 'A current-launch startup failure must be recognized'
        }
        if (Test-CoworkVmReady -LogPath $failedLog -Offset $checkpoint.offset -PrefixHash $checkpoint.prefixHash) {
            throw 'A failed VM startup is not ready'
        }
        if (Test-CoworkVmStartupFailed -LogPath (Join-Path $failedLog 'missing') -Offset 0 -PrefixHash '') {
            throw 'A missing VM log has no startup failure'
        }
    } finally { Remove-Item -LiteralPath $failedLog -Force }
    $sourceLog = [IO.Path]::GetTempFileName()
    $savedLog = [IO.Path]::GetTempFileName()
    try {
        [IO.File]::WriteAllText($sourceLog, "startup known-fixture-token`nready`n")
        Save-CoworkLogTail -LogPath $sourceLog -OutputPath $savedLog
        $captured = [IO.File]::ReadAllText($savedLog)
        if ($captured -notmatch 'startup \[REDACTED\]' -or $captured -notmatch 'ready' -or $captured -match 'known-fixture-token') {
            throw 'VM log evidence must preserve state while redacting credentials'
        }
    } finally { Remove-Item -LiteralPath $sourceLog, $savedLog -Force }
    $proxyRoot = Join-Path ([IO.Path]::GetTempPath()) ('cowork-proxy-' + [Guid]::NewGuid().ToString())
    $proxyDir = Join-Path $proxyRoot 'session'
    New-Item -ItemType Directory -Path $proxyDir -Force | Out-Null
    try {
        foreach ($name in @('backend.log', 'transport.log', 'transport.log.1', 'unrelated.log')) {
            Set-Content -LiteralPath (Join-Path $proxyDir $name) -Value "$name known-fixture-token"
        }
        $outputRoot = Join-Path $proxyRoot 'evidence'
        $proxyFiles = @(Get-CoworkProxyLogs -Root $proxyRoot)
        Save-CoworkDiagnosticLogs -Logs $proxyFiles -HomePath $proxyRoot -OutputDirectory $outputRoot
        $savedFiles = @(Get-ChildItem -LiteralPath $outputRoot -File)
        if ($savedFiles.Count -ne 3 -or @($savedFiles | Where-Object { $_.Name.StartsWith('.') }).Count -ne 0) {
            throw 'Proxy evidence must be visible to artifact uploads'
        }
        $proxyText = Get-Content -LiteralPath $savedFiles[0].FullName -Raw
        if ($proxyText -notmatch 'log' -or $proxyText -notmatch '\[REDACTED\]' -or $proxyText -match 'known-fixture-token') {
            throw 'Proxy evidence must include redacted log content'
        }
        Remove-Item -LiteralPath $outputRoot -Recurse -Force
        $names = @((Get-CoworkProxyLogs -Root $proxyRoot | ForEach-Object Name) | Sort-Object)
        if (($names -join ',') -cne 'backend.log,transport.log,transport.log.1') {
            throw 'Proxy evidence must retain backend, current transport and one rotated log only'
        }
    } finally { Remove-Item -LiteralPath $proxyRoot -Recurse -Force }
    $raceLog = [IO.Path]::GetTempFileName()
    function Test-Path {
        param([string]$LiteralPath)
        if ($LiteralPath -eq $raceLog) {
            Remove-Item -LiteralPath $LiteralPath -Force
            return $true
        }
        Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath
    }
    try {
        if (Test-CoworkVmReady -LogPath $raceLog -Offset 0 -PrefixHash '') {
            throw 'A disappearing VM log is not ready'
        }
        [IO.File]::WriteAllText($raceLog, 'old')
        $checkpoint = Get-CoworkLogCheckpoint -LogPath $raceLog
        if ($checkpoint.offset -ne 0 -or $checkpoint.prefixHash -ne '') {
            throw 'A disappearing VM log must use an empty checkpoint'
        }
    } finally {
        Remove-Item Function:\Test-Path
        Remove-Item -LiteralPath $raceLog -Force -ErrorAction SilentlyContinue
    }
    $lockedLog = [IO.Path]::GetTempFileName()
    $exclusive = [IO.File]::Open($lockedLog, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    try {
        if (Test-CoworkVmReady -LogPath $lockedLog -Offset 0 -PrefixHash '') {
            throw 'An exclusively locked VM log is not ready'
        }
    } finally { $exclusive.Dispose(); Remove-Item -LiteralPath $lockedLog -Force }
    foreach ($events in @(
        @('ready', 'permission'),
        @('permission', 'ready')
    )) {
        $script:eventIndex = 0
        $script:readyObserved = $false
        Wait-CoworkVmReady -Deadline ([DateTime]::UtcNow.AddSeconds(5)) -IsReady {
            $event = $events[$script:eventIndex++]
            if ($event -eq 'ready') { $script:readyObserved = $true }
            return $script:readyObserved
        }
        if (-not $script:readyObserved) { throw 'Permission cannot be granted before VM readiness' }
        if ($events[0] -eq 'permission' -and $script:eventIndex -ne 2) {
            throw 'An early permission prompt must not release the readiness wait'
        }
    }
    $expiredReleased = $false
    try {
        Wait-CoworkVmReady -Deadline ([DateTime]::UtcNow.AddSeconds(-1)) -IsReady { $true }
        $expiredReleased = $true
    } catch {
        if ($_.Exception.Message -notmatch 'task deadline') { throw }
    }
    if ($expiredReleased) { throw 'VM readiness cannot release an expired task deadline' }
    $script:classReads = 0
    $controls = @(
        [pscustomobject]@{ Name = 'Project'; AutomationId = ''; NativeWindowHandle = $null; ControlType = [pscustomobject]@{ ProgrammaticName = 'ControlType.Pane' }; IsEnabled = $true; IsOffscreen = $false; HasKeyboardFocus = $false },
        [pscustomobject]@{ Name = 'Empty'; AutomationId = '1152'; NativeWindowHandle = $null; ControlType = [pscustomobject]@{ ProgrammaticName = 'ControlType.Pane' }; IsEnabled = $true; IsOffscreen = $false; HasKeyboardFocus = $false },
        [pscustomobject]@{ Name = 'Folder'; AutomationId = '1152'; NativeWindowHandle = 66102; ControlType = [pscustomobject]@{ ProgrammaticName = 'ControlType.Pane' }; IsEnabled = $true; IsOffscreen = $false; HasKeyboardFocus = $true }
    )
    $rows = @($controls | ForEach-Object {
        Convert-CoworkUiControl -Current $_ -Value '' -GetClass { param($Handle) $script:classReads++; 'Edit' }
    })
    if ($rows.Count -ne 3 -or $rows[0].ContainsKey('nativeHandle') -or $rows[1].ContainsKey('nativeHandle') -or
        $rows[2].nativeHandle -ne 66102 -or $rows[2].handleClass -cne 'Edit' -or $script:classReads -ne 1) {
        throw 'UI snapshots must tolerate null handles and classify only a real folder field'
    }
    $stale = Convert-CoworkUiControl -Current $controls[2] -Value '' -GetClass {
        param($Handle) throw [ComponentModel.Win32Exception]::new(1400)
    }
    if ($stale.nativeHandle -ne 66102 -or $stale.handleClassError -ne 1400) {
        throw 'A stale folder handle must remain visible in the UI snapshot'
    }
    $script:uiaReads = 0
    $script:uiaWrites = 0
    $uiaField = Set-CoworkFolderInput -ReadEdit {
        $script:uiaReads++
        if ($script:uiaReads -eq 1) { throw [System.Windows.Automation.ElementNotAvailableException]::new() }
        return @{ id = '1152'; type = 'ControlType.Pane'; enabled = $true; handle = 123; class = 'Edit' }
    } -WriteAndRead { param($State, $Value, $Deadline) $script:uiaWrites++; return $Value } `
        -Folder '/tmp/CoworkProbe' -Deadline ([DateTime]::UtcNow.AddSeconds(3))
    if ($script:uiaReads -ne 2 -or $script:uiaWrites -ne 1 -or $uiaField.value -ne '/tmp/CoworkProbe') {
        throw 'A stale UI Automation element must be re-observed before writing once'
    }
    $script:staleReads = 0
    $script:staleWrites = 0
    $field = Set-CoworkFolderInput -ReadEdit {
        $script:staleReads++
        if ($script:staleReads -eq 1) { throw [ComponentModel.Win32Exception]::new(1400) }
        return @{ id = '1152'; type = 'ControlType.Pane'; enabled = $true; handle = 123; class = 'Edit' }
    } -WriteAndRead { param($State, $Value, $Deadline) $script:staleWrites++; return $Value } `
        -Folder '/tmp/CoworkProbe' -Deadline ([DateTime]::UtcNow.AddSeconds(3))
    if ($script:staleReads -ne 2 -or $script:staleWrites -ne 1 -or $field.value -ne '/tmp/CoworkProbe') {
        throw 'A destroyed handle must be re-observed before writing the folder once'
    }
    try {
        Set-CoworkFolderInput -ReadEdit { throw [ComponentModel.Win32Exception]::new(5) } `
            -WriteAndRead { param($State, $Value, $Deadline) return $Value } `
            -Folder '/tmp/CoworkProbe' -Deadline ([DateTime]::UtcNow.AddSeconds(3)) | Out-Null
        throw 'Unrelated Win32 errors must not be hidden'
    } catch [ComponentModel.Win32Exception] {
        if ($_.Exception.NativeErrorCode -ne 5) { throw }
    }
    $script:failedWrites = 0
    try {
        Set-CoworkFolderInput -ReadEdit { @{ id = '1152'; type = 'ControlType.Pane'; enabled = $true; handle = 123; class = 'Edit' } } `
            -WriteAndRead { param($State, $Value, $Deadline) $script:failedWrites++; throw [ComponentModel.Win32Exception]::new(1400) } `
            -Folder '/tmp/CoworkProbe' -Deadline ([DateTime]::UtcNow.AddSeconds(3)) | Out-Null
        throw 'A failed write must not be repeated'
    } catch [ComponentModel.Win32Exception] {
        if ($_.Exception.NativeErrorCode -ne 1400) { throw }
    }
    if ($script:failedWrites -ne 1) { throw 'A stale handle during a write must fail after one write' }
    $script:pickerReads = 0
    $script:fieldWrites = 0
    $picker = {
        $script:pickerReads++
        if ($script:pickerReads -eq 1) { return @{ id = '1152'; type = 'ControlType.Pane'; enabled = $false; handle = 0; class = '' } }
        return @{ id = '1152'; type = 'ControlType.Pane'; enabled = $true; handle = 123; class = 'Edit' }
    }
    $writeAndRead = { param($State, $Value, $Deadline) $script:fieldWrites++; return $Value }
    $field = Set-CoworkFolderInput -ReadEdit $picker -WriteAndRead $writeAndRead -Folder '/tmp/CoworkProbe' `
        -Deadline ([DateTime]::UtcNow.AddSeconds(3))
    if ($script:pickerReads -ne 2 -or $script:fieldWrites -ne 1 -or $field.id -cne '1152' -or $field.value -cne '/tmp/CoworkProbe') {
        throw 'Folder field was not written exactly once after becoming ready'
    }
    $script:fieldWrites = 0
    try {
        Set-CoworkFolderInput -ReadEdit { @{ id = '1152'; type = 'ControlType.Pane'; enabled = $true; handle = 123; class = 'Edit' } } `
            -WriteAndRead { param($State, $Value, $Deadline) $script:fieldWrites++; return 'runneradmin' } `
            -Folder '/tmp/CoworkProbe' -Deadline ([DateTime]::UtcNow.AddSeconds(1)) | Out-Null
        throw 'A stale folder field must fail'
    } catch {
        if ($_.Exception.Message -notmatch 'did not retain') { throw }
    }
    if ($script:fieldWrites -ne 1) { throw 'A failed folder-field write must not be repeated' }
    $script:fieldWrites = 0
    try {
        Set-CoworkFolderInput -ReadEdit { @{ id = '1152'; type = 'ControlType.Pane'; enabled = $true; handle = 123; class = 'Button' } } `
            -WriteAndRead $writeAndRead -Folder '/tmp/CoworkProbe' -Deadline ([DateTime]::UtcNow.AddSeconds(1)) | Out-Null
        throw 'A non-Edit handle must fail'
    } catch {
        if ($_.Exception.Message -notmatch 'class Button') { throw }
    }
    if ($script:fieldWrites -ne 0) { throw 'A non-Edit handle must never receive the path' }
    $selected = $false
    try {
        Set-CoworkFolderInput -ReadEdit { @{ id = '1152'; type = 'ControlType.Pane'; enabled = $true; handle = $null; class = '' } } `
            -WriteAndRead $writeAndRead -Folder '/tmp/CoworkProbe' -Deadline ([DateTime]::UtcNow) | Out-Null
        $selected = $true
    } catch {
        if ($_.Exception.Message -notmatch '1152') { throw }
    }
    if ($selected) { throw 'An unavailable folder field must not be selected' }
    $script:buttonReads = 0
    $button = Wait-CoworkFolderSelect -Deadline ([DateTime]::UtcNow.AddSeconds(3)) -ReadPicker {
        $script:buttonReads++
        if ($script:buttonReads -eq 1) { return @{ address = 'Address: runneradmin'; button = $null } }
        return @{ address = 'Address: runneradmin'; button = 'select-folder' }
    }
    if ($button -ne 'select-folder' -or $script:buttonReads -ne 2) { throw 'Select Folder readiness failed' }
    try {
        Wait-CoworkFolderSelect -Deadline ([DateTime]::UtcNow) -ReadPicker {
            @{ address = 'Address: runneradmin'; button = $null }
        } | Out-Null
        throw 'A missing Select Folder button must fail'
    } catch {
        if ($_.Exception.Message -notmatch 'Address: runneradmin') { throw }
    }
} finally {
    $env:DATABRICKS_BEARER = $savedBearer
    $env:CLAUDE_CODE_OAUTH_TOKEN = $savedOAuthToken
    $env:DATABRICKS_CLIENT_SECRET = $savedClientSecret
}

$packageProbePath = [IO.Path]::GetTempFileName()
try {
    $packageReport = [ordered]@{ error = 'controlled configuration failure'; configured = $false }
    Save-CoworkPackageProbeEvidence -Line 'Desktop package probe phase: query-manifest' `
        -Report $packageReport -OutputPath $packageProbePath
    $capturedPackage = Get-Content -LiteralPath $packageProbePath -Raw | ConvertFrom-Json
    if ($capturedPackage.desktopPackageProbePhase -cne 'query-manifest' -or
        $capturedPackage.error -cne 'controlled configuration failure' -or $capturedPackage.configured -or
        -not $capturedPackage.probeObservedAt) {
        throw 'Package probe artifact must retain the phase and original configuration failure'
    }
    $beforeUnknown = Get-Content -LiteralPath $packageProbePath -Raw
    Save-CoworkPackageProbeEvidence -Line 'Desktop package probe phase: private-unknown-value' `
        -Report $packageReport -OutputPath $packageProbePath
    if ((Get-Content -LiteralPath $packageProbePath -Raw) -cne $beforeUnknown) {
        throw 'Unrecognized probe output must not enter the artifact'
    }
    Save-CoworkPackageProbeEvidence -Line 'Desktop package probe phase: not-observed' `
        -Report $packageReport -OutputPath $packageProbePath
    $missingMarker = Get-Content -LiteralPath $packageProbePath -Raw | ConvertFrom-Json
    if ($missingMarker.desktopPackageProbePhase -cne 'not-observed') {
        throw 'Missing native markers must remain explicit in the artifact'
    }
} finally { Remove-Item -LiteralPath $packageProbePath -Force }

if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
    # A stand-in query keeps this check fast; the real Appx query runs only after a probe timeout.
    $recheck = Measure-CoworkPackageQuery -TimeoutSeconds 60 -Query "'queryMs=7'; 'packageCount=0'"
    if ($null -eq $recheck.totalMs -or -not $recheck.appxServiceStatus) {
        $shapeValid = $false
    } elseif ($recheck.timedOut) {
        # A slow PowerShell start on the runner is the condition under study, not a test failure.
        $shapeValid = -not $recheck.Contains('exitCode')
    } else {
        $shapeValid = $recheck.exitCode -eq 0 -and $recheck.queryMs -eq 7 -and $recheck.packageCount -eq 0 -and
            $recheck.totalMs -ge $recheck.queryMs
    }
    if (-not $shapeValid) {
        throw "Package query recheck must report its timings or a timeout: $($recheck | ConvertTo-Json -Compress)"
    }
    Write-Host "Package query recheck baseline: $($recheck | ConvertTo-Json -Compress)"
    $expired = Measure-CoworkPackageQuery -TimeoutSeconds 0
    if (-not $expired.timedOut -or $expired.Contains('exitCode') -or $expired.Contains('queryMs')) {
        throw "An expired package query recheck must report a timeout: $($expired | ConvertTo-Json -Compress)"
    }
}
