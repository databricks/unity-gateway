param([Parameter(Mandatory)][string]$OutputDirectory, [switch]$OnboardingOnly)

$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'Run on a disposable GitHub Actions runner' }
if ($env:UG_MOCK_LLM_STATE_DIR) {
    $proxyEnvPath = Join-Path $env:UG_MOCK_LLM_STATE_DIR 'proxy-env.json'
    if (Test-Path -LiteralPath $proxyEnvPath) {
        $proxyEnv = Get-Content -LiteralPath $proxyEnvPath -Raw | ConvertFrom-Json -AsHashtable
        foreach ($entry in $proxyEnv.GetEnumerator()) {
            if ($entry.Value) { [Environment]::SetEnvironmentVariable([string]$entry.Key, [string]$entry.Value, 'Process') }
        }
    }
}
New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
Add-Type -AssemblyName System.Windows.Forms, System.Drawing, UIAutomationClient, UIAutomationTypes
function Wait-Control {
    param(
        [Windows.Automation.AutomationElement]$Root,
        [string[]]$Names,
        [int]$TimeoutSeconds = 60
    )
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        foreach ($name in $Names) {
            $condition = [Windows.Automation.PropertyCondition]::new(
                [Windows.Automation.AutomationElement]::NameProperty, $name)
            $control = $Root.FindFirst([Windows.Automation.TreeScope]::Descendants, $condition)
            if ($control -and $control.Current.IsEnabled -and -not $control.Current.IsOffscreen) {
                return $control
            }
        }
        Start-Sleep -Milliseconds 500
    } until ([DateTime]::UtcNow -ge $deadline)
    throw "Timed out after $TimeoutSeconds seconds waiting for enabled control: $($Names -join ', ')"
}

. "$PSScriptRoot/diagnostics.ps1"
. "$PSScriptRoot/model-picker.ps1"

$report = [ordered]@{}
$process = $null
$vmLog = Join-Path $env:LOCALAPPDATA 'Claude-3p/logs/cowork_vm_node.log'
$nativeLogDirectory = Join-Path $env:RUNNER_TEMP ('claude-native-' + [Guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $nativeLogDirectory | Out-Null
$prompt = 'Reply with only the digits for forty-eight thousand two hundred thirteen. Do not use tools.'

function Start-CoworkDesktop {
    param([string]$LogSuffix = '')
    $script:vmCheckpoint = Get-CoworkLogCheckpoint -LogPath $vmLog
    $script:launchStartedAt = [DateTime]::UtcNow
    $script:process = Start-Process -FilePath $env:CLAUDE_DESKTOP_EXECUTABLE -ArgumentList '--force-renderer-accessibility' -PassThru `
        -RedirectStandardOutput (Join-Path $nativeLogDirectory "native-stdout$LogSuffix.log") `
        -RedirectStandardError (Join-Path $nativeLogDirectory "native-stderr$LogSuffix.log")
    try { $null = $script:process.Handle }
    catch { $report.launchHandleError = $_.Exception.GetType().Name }
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    do {
        Start-Sleep -Seconds 1
        $script:windows = @(Get-Process -Name Claude -ErrorAction SilentlyContinue |
            Where-Object { $_.MainWindowHandle -ne 0 })
    } until ($script:windows.Count -or [DateTime]::UtcNow -ge $deadline)
    if (-not $script:windows.Count) { throw 'Claude did not open a window' }
    $script:window = [Windows.Automation.AutomationElement]::FromHandle($script:windows[0].MainWindowHandle)
}

function Invoke-CoworkTab {
    $cowork = Wait-Control -Root $window -Names 'Cowork'
    $report.coworkControlFound = $true
    $pattern = $null
    if ($cowork.TryGetCurrentPattern([Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) {
        $pattern.Invoke()
    } elseif ($cowork.TryGetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
        $pattern.Select()
    } else {
        throw 'Cowork control has no supported native activation pattern'
    }
    $report.coworkActivated = $true
}

function Submit-CoworkPrompt {
    $configuration = Get-Content (Join-Path $OutputDirectory 'configuration.json') -Raw | ConvertFrom-Json
    $report.initialModel = Select-CoworkModel -Root $window -Label $configuration.targetModelLabel
    $report.model = $configuration.targetModel
    $editor = Wait-Control -Root $window -Names 'Write your prompt to Claude'
    $valuePattern = $null
    if ($editor.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern, [ref]$valuePattern)) {
        $valuePattern.SetValue($prompt)
    } else {
        $editor.SetFocus()
        [Windows.Forms.SendKeys]::SendWait($prompt)
    }
    $submit = Wait-Control -Root $window -Names 'Start task'
    $submit.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
    $report.promptSubmitted = $true
}

# Opening Cowork starts no VM, so without this the functional task's submission cold-boots it, and
# Desktop's startup recovery then quits and discards that task. This prompt is setup-only and
# tool-free, so after a recognized native startup failure it is safe to relaunch and resubmit once.
function Invoke-CoworkVmWarmup {
    $report.vmWarmupAttempts = @()
    for ($attempt = 1; ; $attempt++) {
        Submit-CoworkPrompt
        $deadline = [DateTime]::UtcNow.AddSeconds(240)
        $state = 'timeout'
        do {
            Start-Sleep -Seconds 2
            if (Test-CoworkVmReady -LogPath $vmLog -Offset $vmCheckpoint.offset -PrefixHash $vmCheckpoint.prefixHash) { $state = 'ready' }
            elseif (Test-CoworkVmStartupFailed -LogPath $vmLog -Offset $vmCheckpoint.offset -PrefixHash $vmCheckpoint.prefixHash) { $state = 'failed' }
        } until ($state -ne 'timeout' -or [DateTime]::UtcNow -ge $deadline)
        $report.vmWarmupAttempts += @{ attempt = $attempt; state = $state; at = [DateTime]::UtcNow.ToString('o') }
        if ($state -eq 'ready') { $report.vmReady = $true; return }
        if ($state -eq 'timeout') { throw 'Cowork VM did not finish warm-up startup within 240 seconds' }
        if ($attempt -ge 2) { throw 'Cowork VM native startup failed on both warm-up launches' }
        # Recovery quits Desktop after shutting the VM down; stop it, including any self-relaunch.
        $shutdownDeadline = [DateTime]::UtcNow.AddSeconds(30)
        do {
            $text = Get-CoworkVmLogSince -LogPath $vmLog -Offset $vmCheckpoint.offset -PrefixHash $vmCheckpoint.prefixHash
            if ($null -ne $text -and $text.Contains('[VM:shutdown] Completed')) { break }
            Start-Sleep -Seconds 1
        } until ([DateTime]::UtcNow -ge $shutdownDeadline)
        Stop-CoworkDesktop
        Start-Sleep -Seconds 10
        Stop-CoworkDesktop
        Start-CoworkDesktop -LogSuffix "-$($attempt + 1)"
        Invoke-CoworkTab
    }
}

function Stop-CoworkDesktop {
    $claudeProcesses = @(Get-Process -Name Claude -ErrorAction SilentlyContinue)
    $claudeProcesses | Stop-Process -Force -ErrorAction SilentlyContinue
    foreach ($claudeProcess in $claudeProcesses) {
        try { [void]$claudeProcess.WaitForExit(10000) } catch { }
    }
}

try {
    Start-CoworkDesktop
    $welcome = Wait-Control -Root $window -Names 'Get started', 'Continue'
    $report.getStartedFound = $welcome.Current.Name -eq 'Get started'
    if ($report.getStartedFound) {
        $welcome.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
        $report.getStartedInvoked = $true
        $welcome = Wait-Control -Root $window -Names 'Continue'
    }
    $welcome.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
    $report.gatewayContinueInvoked = $true
    Invoke-CoworkTab
    if ($OnboardingOnly) {
        # The force-kill in finally must not race Desktop's onboarding-state save: the
        # composer only renders after the first-launch flow has fully completed.
        [void](Wait-Control -Root $window -Names 'Write your prompt to Claude')
        $report.onboardingCompleted = $true
        Invoke-CoworkVmWarmup
    } else {
        Submit-CoworkPrompt
        $deadline = [DateTime]::UtcNow.AddSeconds(240)
        do {
            Start-Sleep -Seconds 2
            if (-not $report.vmReady -and (Test-CoworkVmReady -LogPath $vmLog -Offset $vmCheckpoint.offset -PrefixHash $vmCheckpoint.prefixHash)) { $report.vmReady = $true }
            $paneCondition = [Windows.Automation.PropertyCondition]::new(
                [Windows.Automation.AutomationElement]::NameProperty, 'Primary pane')
            $pane = $window.FindFirst([Windows.Automation.TreeScope]::Descendants, $paneCondition)
            if (-not $pane) { continue }
            $controls = $pane.FindAll([Windows.Automation.TreeScope]::Descendants,
                [Windows.Automation.Condition]::TrueCondition)
            $responseError = Get-CoworkResponseError -Names @($controls | ForEach-Object { $_.Current.Name })
            if ($responseError) { throw $responseError }
            $responseCondition = [Windows.Automation.PropertyCondition]::new(
                [Windows.Automation.AutomationElement]::NameProperty, 'Claude responded: 48213')
            $finishedCondition = [Windows.Automation.PropertyCondition]::new(
                [Windows.Automation.AutomationElement]::NameProperty, 'Claude finished the response')
            $answer = $pane.FindFirst([Windows.Automation.TreeScope]::Descendants, $responseCondition)
            $finished = $window.FindFirst([Windows.Automation.TreeScope]::Descendants, $finishedCondition)
            if ($answer -and $finished) {
                $report.responseAsserted = $true
                $report.responseFinished = $true
                $report.expectedResponse = '48213'
            }
            if ($report.responseAsserted -and $report.vmReady) { break }
        } until ([DateTime]::UtcNow -ge $deadline)
        if (-not $report.responseAsserted) { throw 'Cowork did not show the expected response within 240 seconds' }
        if (-not $report.vmReady) { throw 'Cowork VM did not finish startup within 240 seconds' }
    }
} catch {
    $report.error = $_.Exception.Message
} finally {
    if ($launchStartedAt) {
        Set-CoworkLaunchEvidence -Report $report -Process $process -StartedAt $launchStartedAt
    }
    try {
        $report.processes = @(Get-Process -Name Claude -ErrorAction SilentlyContinue |
            Select-Object Id, MainWindowTitle, @{Name='hasWindow'; Expression={$_.MainWindowHandle -ne 0}})
        $report.windows = @($windows | ForEach-Object {
            $element = [Windows.Automation.AutomationElement]::FromHandle($_.MainWindowHandle)
            $controls = $element.FindAll([Windows.Automation.TreeScope]::Descendants,
                [Windows.Automation.Condition]::TrueCondition)
            @{
                title = $_.MainWindowTitle
                controls = @($controls | Select-Object -First 150 | ForEach-Object {
                    @{ name = $_.Current.Name; type = $_.Current.ControlType.ProgrammaticName }
                })
            }
        })
        $rect = $window.Current.BoundingRectangle
        $bounds = [Drawing.Rectangle]::new([int]$rect.X, [int]$rect.Y, [int]$rect.Width, [int]$rect.Height)
        $bitmap = [Drawing.Bitmap]::new($bounds.Width, $bounds.Height)
        $graphics = [Drawing.Graphics]::FromImage($bitmap)
        try {
            $graphics.CopyFromScreen($bounds.Location, [Drawing.Point]::Empty, $bounds.Size)
            $bitmap.Save((Join-Path $OutputDirectory 'native-launch.png'), [Drawing.Imaging.ImageFormat]::Png)
        } finally {
            $graphics.Dispose()
            $bitmap.Dispose()
        }
    } catch {
        $report.captureError = $_.Exception.Message
    }
    Stop-CoworkDesktop
    if ($process) { [void]$process.WaitForExit(10000) }
    foreach ($log in Get-ChildItem -LiteralPath $nativeLogDirectory -Filter '*.log') {
        $text = Get-Content -LiteralPath $log.FullName -Raw
        if ($text) {
            $text = Protect-DiagnosticText $text
            $text | Set-Content -LiteralPath (Join-Path $OutputDirectory $log.Name) -Encoding utf8
        }
    }
    try { Save-CoworkLogTail -LogPath $vmLog -OutputPath (Join-Path $OutputDirectory 'native-vm.log') }
    catch { $report.vmLogCaptureError = $_.Exception.Message }
    $json = $report | ConvertTo-Json -Depth 8
    $json = Protect-DiagnosticText $json
    $json | Set-Content -LiteralPath (Join-Path $OutputDirectory 'native-launch.json') -Encoding utf8
}
if ($report.error) {
    Write-Error (Protect-DiagnosticText $report.error) -ErrorAction Continue
    exit 1
}
