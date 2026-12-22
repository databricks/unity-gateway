param(
    [Parameter(Mandatory)][ValidateSet('file', 'skill', 'mcp', 'routing')][string]$Capability,
    [Parameter(Mandatory)][string]$OutputDirectory,
    [switch]$RoutingDisabled,
    [string]$RoutingParentModel
)

$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'Use a disposable GitHub runner' }
if ($env:UG_MOCK_LLM_STATE_DIR) {
    $proxyEnvPath = Join-Path $env:UG_MOCK_LLM_STATE_DIR 'proxy-env.json'
    if (Test-Path -LiteralPath $proxyEnvPath) {
        $proxyEnv = Get-Content -LiteralPath $proxyEnvPath -Raw | ConvertFrom-Json -AsHashtable
        foreach ($entry in $proxyEnv.GetEnumerator()) {
            if ($entry.Value) { [Environment]::SetEnvironmentVariable([string]$entry.Key, [string]$entry.Value, 'Process') }
        }
    }
}
Add-Type -AssemblyName System.Windows.Forms, System.Drawing, UIAutomationClient, UIAutomationTypes
Add-Type @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
public static class CapabilityWindow {
    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")]
    public static extern void mouse_event(uint flags, uint x, uint y, uint data, UIntPtr extra);
    [DllImport("user32.dll", EntryPoint = "RealGetWindowClassW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern uint RealGetWindowClass(IntPtr window, StringBuilder name, uint length);
    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern IntPtr SendText(IntPtr window, uint message, IntPtr wParam, string text, uint flags, uint timeout, out IntPtr result);
    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern IntPtr ReadText(IntPtr window, uint message, IntPtr wParam, StringBuilder text, uint flags, uint timeout, out IntPtr result);
    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", ExactSpelling = true, SetLastError = true)]
    private static extern IntPtr ReadLength(IntPtr window, uint message, IntPtr wParam, IntPtr lParam, uint flags, uint timeout, out IntPtr result);
    private static uint Remaining(DateTime deadline) {
        double ms = (deadline.ToUniversalTime() - DateTime.UtcNow).TotalMilliseconds;
        if (ms < 1) throw new TimeoutException("Folder field deadline expired");
        return (uint)Math.Min(ms, UInt32.MaxValue);
    }
    public static string WindowClass(IntPtr window) {
        var name = new StringBuilder(256);
        if (RealGetWindowClass(window, name, (uint)name.Capacity) == 0) throw new Win32Exception(Marshal.GetLastWin32Error());
        return name.ToString();
    }
    public static string SetAndReadFolder(IntPtr window, string value, DateTime deadline) {
        IntPtr result;
        const uint abortIfHung = 2;
        if (SendText(window, 0x000C, IntPtr.Zero, value, abortIfHung, Remaining(deadline), out result) == IntPtr.Zero || result == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not set the folder field");
        if (ReadLength(window, 0x000E, IntPtr.Zero, IntPtr.Zero, abortIfHung, Remaining(deadline), out result) == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not read the folder field length");
        long length = result.ToInt64();
        if (length < 0 || length > 32767) throw new InvalidOperationException("Invalid folder field length");
        var text = new StringBuilder((int)length + 1);
        if (ReadText(window, 0x000D, (IntPtr)text.Capacity, text, abortIfHung, Remaining(deadline), out result) == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not read the folder field");
        return text.ToString();
    }
}
'@
. "$PSScriptRoot/diagnostics.ps1"
if ($Capability -eq 'file') { Initialize-CoworkFolderActivation }
. "$PSScriptRoot/prepare-task.ps1"
. "$PSScriptRoot/model-picker.ps1"
$evidence = $OutputDirectory
New-Item -ItemType Directory -Path $evidence -Force | Out-Null
$report = [ordered]@{ capability = $Capability; passed = $false; submitted = $false }
$folderDialogName = 'Add folders to this session'
$folderEvents = $null
if ($Capability -eq 'file') {
    try {
        . "$PSScriptRoot/folder-dialog-events.ps1"
        $folderEvents = [CoworkFolderDialogEvents]::new($folderDialogName)
    } catch {
        $cause = $_.Exception
        while ($cause.InnerException) { $cause = $cause.InnerException }
        $report.folderEventStartError = $cause.GetType().Name
        if ($cause -is [ComponentModel.Win32Exception]) { $report.folderEventStartErrorCode = $cause.NativeErrorCode }
    }
}
$taskPath = Join-Path $env:RUNNER_TEMP "cowork-$Capability-task.json"
$python = Join-Path $env:RUNNER_TEMP 'desktop-ug-runtime/Scripts/python.exe'
$profilePath = Join-Path $env:LOCALAPPDATA 'Claude-3p/configLibrary/5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json'
$policyBackup = Join-Path $env:RUNNER_TEMP ("cowork-desktop-profile-" + [Guid]::NewGuid().ToString('N') + '.backup')
$script:window = $null
$started = Get-Date
$timedOut = $false
$timeoutAt = $null
$taskDeadline = $null
$vmLog = Join-Path $env:LOCALAPPDATA 'Claude-3p/logs/cowork_vm_node.log'

function Get-SessionEvidence {
    $stderrPath = Join-Path $env:RUNNER_TEMP ("session-evidence-" + [Guid]::NewGuid().ToString('N') + '.stderr')
    try {
        $raw = & $python "$PSScriptRoot/session-evidence.py" --task $taskPath `
            --sessions-root (Join-Path $env:LOCALAPPDATA 'Claude-3p/local-agent-mode-sessions') 2> $stderrPath | Out-String
        $exitCode = $LASTEXITCODE
        if ($exitCode -ne 0) {
            $tail = if (Test-Path -LiteralPath $stderrPath) {
                Protect-DiagnosticText ((Get-Content -LiteralPath $stderrPath -Tail 40) -join "`n")
            } else { '' }
            $report.sessionInspector = @{ exitCode = $exitCode; stderrTail = $tail }
            throw "Could not inspect the native Desktop session (exit $exitCode):`n$tail"
        }
        return $raw | ConvertFrom-Json
    } finally { Remove-Item -LiteralPath $stderrPath -ErrorAction SilentlyContinue }
}

function Find-Control {
    param([string[]]$Names, $Root = $script:window, [string]$ControlType = '')
    foreach ($name in $Names) {
        $condition = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, $name)
        foreach ($control in $Root.FindAll([Windows.Automation.TreeScope]::Descendants, $condition)) {
            if ($control.Current.IsEnabled -and -not $control.Current.IsOffscreen -and
                (-not $ControlType -or $control.Current.ControlType.ProgrammaticName -eq $ControlType)) { return $control }
        }
    }
    return $null
}

function Get-FolderEventTick {
    try { return [CoworkFolderDialogEvents]::GetTickCount() }
    catch { $report.folderEventClockError = $_.Exception.GetType().Name; return $null }
}

function Wait-Control {
    param([string[]]$Names, [int]$Seconds = 60, $Root = $script:window, [string]$ControlType = '', [switch]$TrackFolderPicker)
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    do {
        if ($TrackFolderPicker -and $folderEvents) { $report.folderPickerWait.lastScanStartTick = Get-FolderEventTick }
        try { $control = Find-Control -Names $Names -Root $Root -ControlType $ControlType }
        finally {
            if ($TrackFolderPicker -and $folderEvents) { $report.folderPickerWait.lastScanEndTick = Get-FolderEventTick }
        }
        if ($control) { return $control }
        Start-Sleep -Milliseconds 500
    } until ([DateTime]::UtcNow -ge $deadline)
    Save-UI 'wait-failed'
    throw "Control not ready: $($Names -join ', ')"
}

function Invoke-Control {
    param($Control)
    if ($Control.Current.Name -eq 'Add folder' -and $Control.Current.ControlType.ProgrammaticName -eq 'ControlType.ListItem') {
        $point = $Control.GetClickablePoint()
        [Windows.Forms.Cursor]::Position = [Drawing.Point]::new([int]$point.X, [int]$point.Y)
        [CapabilityWindow]::mouse_event(2, 0, 0, 0, [UIntPtr]::Zero)
        [CapabilityWindow]::mouse_event(4, 0, 0, 0, [UIntPtr]::Zero)
        return
    }
    $pattern = $null
    if ($Control.TryGetCurrentPattern([Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) {
        $pattern.Invoke()
    } elseif ($Control.TryGetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
        $pattern.Select()
    } elseif ($Control.TryGetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$pattern)) {
        $pattern.Expand()
    } elseif (($Control.Current.Name -eq 'Select Folder' -and $Control.Current.ControlType.ProgrammaticName -eq 'ControlType.Pane') -or
        ($Control.Current.Name -eq 'Project or folder' -and $Control.Current.ControlType.ProgrammaticName -eq 'ControlType.Button')) {
        $point = $Control.GetClickablePoint()
        [Windows.Forms.Cursor]::Position = [Drawing.Point]::new([int]$point.X, [int]$point.Y)
        [CapabilityWindow]::mouse_event(2, 0, 0, 0, [UIntPtr]::Zero)
        [CapabilityWindow]::mouse_event(4, 0, 0, 0, [UIntPtr]::Zero)
    } else { throw "No activation pattern for $($Control.Current.Name)" }
}

function Save-UI {
    param([string]$Name, $Root = $script:window)
    if (-not $Root) { return }
    $controls = $Root.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
    $rows = @($controls | ForEach-Object {
        try {
            $valuePattern = $null
            $value = if ($_.Current.IsPassword) { '[REDACTED]' }
                elseif ($_.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern, [ref]$valuePattern)) {
                    Protect-DiagnosticText ([string]$valuePattern.Current.Value)
                } else { $null }
            Convert-CoworkUiControl -Current $_.Current -Value $value -GetClass {
                param($Handle)
                [CapabilityWindow]::WindowClass($Handle)
            }
        } catch [System.Windows.Automation.ElementNotAvailableException] { }
    })
    Protect-DiagnosticText ($rows | ConvertTo-Json -Depth 5) | Set-Content (Join-Path $evidence "$Name.json")
}

function Select-Folder {
    $folderButton = Wait-Control -Names @('Project or folder', 'Work in a folder', 'Choose a folder', 'Select a folder', 'Add folder') -ControlType 'ControlType.Button'
    $folderButtonName = $folderButton.Current.Name
    $activationPath = Join-Path $evidence 'folder-activation.jsonl'
    Save-CoworkFolderActivation -OutputPath $activationPath -Phase button-before -Control $folderButton
    try { Invoke-Control $folderButton }
    finally { Save-CoworkFolderActivation -OutputPath $activationPath -Phase button-after -Control $folderButton }
    Start-Sleep -Seconds 1
    Save-UI 'folder-menu'
    $choices = $script:window.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
    $folderChoice = $choices | Where-Object {
        $_.Current.IsEnabled -and -not $_.Current.IsOffscreen -and
        $_.Current.Name -ne $folderButtonName -and
        $_.Current.Name -match '(?i)(choose|select|add|open|work in).{0,30}folder' -and
        $_.Current.ControlType.ProgrammaticName -in @('ControlType.MenuItem', 'ControlType.Button', 'ControlType.ListItem')
    } | Select-Object -First 1
    if ($folderChoice) {
        Save-CoworkFolderActivation -OutputPath $activationPath -Phase choice-before -Control $folderChoice
        try { Invoke-Control $folderChoice }
        finally { Save-CoworkFolderActivation -OutputPath $activationPath -Phase choice-after -Control $folderChoice }
    }
    $desktop = [Windows.Automation.AutomationElement]::RootElement
    Start-Sleep -Seconds 1
    Save-UI 'folder-dialog' -Root $desktop
    $report.folderPickerWait = [ordered]@{ startedAt = [DateTime]::UtcNow.ToString('o') }
    if ($folderEvents) { $report.folderPickerWait.startTick = Get-FolderEventTick }
    try { $dialog = Wait-Control -Names @($folderDialogName) -Seconds 20 -Root $desktop -TrackFolderPicker }
    finally {
        $report.folderPickerWait.endedAt = [DateTime]::UtcNow.ToString('o')
        if ($folderEvents) { $report.folderPickerWait.endTick = Get-FolderEventTick }
    }
    if (-not [CapabilityWindow]::SetForegroundWindow([IntPtr]$dialog.Current.NativeWindowHandle)) {
        throw 'Could not activate the native folder picker'
    }
    $selectionDeadline = [DateTime]::UtcNow.AddSeconds(20)
    try {
        $field = Set-CoworkFolderInput -Folder $task.folder -Deadline $selectionDeadline -ReadEdit {
            $condition = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, '1152')
            $edit = $dialog.FindFirst([Windows.Automation.TreeScope]::Descendants, $condition)
            if ($edit) {
                $nativeHandle = $edit.Current.NativeWindowHandle
                $handle = if ($null -ne $nativeHandle) { [IntPtr]$nativeHandle } else { [IntPtr]::Zero }
                @{
                    id = $edit.Current.AutomationId
                    type = $edit.Current.ControlType.ProgrammaticName
                    enabled = $edit.Current.IsEnabled -and -not $edit.Current.IsOffscreen
                    handle = $handle
                    class = if ($handle -ne [IntPtr]::Zero) { [CapabilityWindow]::WindowClass($handle) } else { '' }
                }
            }
        } -WriteAndRead {
            param($State, $Folder, $Deadline)
            [CapabilityWindow]::SetAndReadFolder([IntPtr]$State.handle, $Folder, $Deadline)
        }
    } catch {
        $failure = $_
        try { Save-UI 'folder-input-failed' -Root $dialog }
        catch { $report.captureError = $_.Exception.Message }
        throw $failure
    }
    @{
        id = $field.id
        type = $field.type
        class = $field.class
        value = Protect-DiagnosticText $field.value
    } | ConvertTo-Json | Set-Content (Join-Path $evidence 'folder-field.json')
    Save-UI 'folder-input' -Root $dialog
    $button = Wait-CoworkFolderSelect -Deadline $selectionDeadline -ReadPicker {
        $addresses = $dialog.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
        $address = $addresses | Where-Object {
            try {
                $_.Current.ControlType.ProgrammaticName -eq 'ControlType.Pane' -and
                $_.Current.Name -like 'Address:*' -and -not $_.Current.IsOffscreen
            } catch [System.Windows.Automation.ElementNotAvailableException] { $false }
        } | Select-Object -First 1
        $addressName = try { if ($address) { $address.Current.Name } else { '' } }
            catch [System.Windows.Automation.ElementNotAvailableException] { '' }
        @{
            address = $addressName
            button = Find-Control -Names @('Select Folder', 'Select folder', 'Open') -Root $dialog
        }
    }
    if ([DateTime]::UtcNow -ge $selectionDeadline) { throw 'Folder selection deadline expired before the click' }
    Invoke-Control $button
    $permission = Wait-Control -Names @(
        'Allow Claude to change files in “CoworkProbe”?',
        'Allow Claude to access “CoworkProbe”?',
        'Allow Claude to work in “CoworkProbe”?'
    ) -Seconds 20
    Invoke-Control (Wait-Control -Names @('Allow') -Seconds 10 -Root $permission)
    $report.folderSelected = $true
    Save-UI 'folder-selected'
}

try {
    $vmCheckpoint = Get-CoworkLogCheckpoint -LogPath $vmLog
    $desktopLog = Join-Path $env:LOCALAPPDATA 'Claude-3p/logs/main.log'
    $desktopCheckpoint = Get-CoworkLogCheckpoint -LogPath $desktopLog
    if ($Capability -eq 'mcp') {
        & $python "$PSScriptRoot/desktop-policy.py" apply $profilePath $policyBackup
        if ($LASTEXITCODE -ne 0) { throw 'Could not restrict native web search for the MCP task' }
    }
    $task = New-CoworkTask -Capability $Capability -EvidenceDirectory $evidence -RoutingEnabled (-not $RoutingDisabled) -RoutingParentModel $RoutingParentModel
    $task.startedAfter = $started.ToUniversalTime().ToString('o')
    $task | ConvertTo-Json | Set-Content -LiteralPath $taskPath
    $launchStartedAt = [DateTime]::UtcNow
    $launchedProcess = Start-Process -FilePath $env:CLAUDE_DESKTOP_EXECUTABLE -ArgumentList '--force-renderer-accessibility' -PassThru
    try { $null = $launchedProcess.Handle }
    catch { $report.launchHandleError = $_.Exception.GetType().Name }
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    do {
        $process = Get-Process -Name Claude -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        if ($process) { break }
        Start-Sleep -Seconds 1
    } until ([DateTime]::UtcNow -ge $deadline)
    if (-not $process) { throw 'Claude did not open a window' }
    $script:window = [Windows.Automation.AutomationElement]::FromHandle($process.MainWindowHandle)
    Invoke-Control (Wait-Control -Names @('Cowork'))
    Save-UI 'cowork-open'
    if ($Capability -eq 'mcp') {
        $deadline = [DateTime]::UtcNow.AddSeconds(300)
        $taskDeadline = $deadline
        # PowerShell drops empty native arguments, so a missing-log checkpoint passes a sentinel.
        $prefixHash = if ($desktopCheckpoint.prefixHash) { $desktopCheckpoint.prefixHash } else { '-' }
        $connection = & $python "$PSScriptRoot/connector-readiness.py" $desktopLog $desktopCheckpoint.offset $prefixHash 300 2>&1
        $connectionText = Protect-DiagnosticText ($connection -join "`n")
        if ($LASTEXITCODE -ne 0) { throw $connectionText }
        Write-Host $connectionText
    }
    $newTask = Find-Control -Names @('New', 'New task', 'New Task')
    if ($newTask) { Invoke-Control $newTask }
    $configuration = Get-Content (Join-Path (Split-Path $evidence -Parent) 'configuration.json') -Raw | ConvertFrom-Json
    $targetModel = $configuration.targetModel
    $targetModelLabel = $configuration.targetModelLabel
    if ($Capability -eq 'routing' -and $RoutingParentModel) {
        $desktopProfile = Get-Content -LiteralPath $profilePath -Raw | ConvertFrom-Json
        $models = @($desktopProfile.inferenceModels | Where-Object { $_.name -eq $RoutingParentModel })
        if ($models.Count -ne 1) { throw "Expected routing parent $RoutingParentModel is missing from the configured profile" }
        $targetModel = $RoutingParentModel
        $targetModelLabel = $models[0].labelOverride
        if (-not $targetModelLabel) { $targetModelLabel = $targetModel }
        Assert-CoworkModelLabel -Models $desktopProfile.inferenceModels -Label $targetModelLabel
    }
    $report.initialModel = Select-CoworkModel -Root $script:window -Label $targetModelLabel
    $report.model = $targetModel
    $editor = Wait-Control -Names @('Write your prompt to Claude')
    Save-UI 'new-task'
    if ($task.capability -eq 'file') { Select-Folder }
    $editor = Wait-Control -Names @('Write your prompt to Claude')
    $valuePattern = $null
    if ($editor.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern, [ref]$valuePattern)) {
        $valuePattern.SetValue($task.prompt)
    } else {
        $editor.SetFocus()
        [Windows.Forms.Clipboard]::SetText($task.prompt)
        [Windows.Forms.SendKeys]::SendWait('^v')
    }
    $submit = Wait-Control -Names @('Start task')
    if ($Capability -eq 'mcp' -and [DateTime]::UtcNow -ge $deadline) { throw 'Cowork task deadline expired before submission' }
    Invoke-Control $submit
    $report.submitted = $true
    if ($Capability -ne 'mcp') {
        $deadline = [DateTime]::UtcNow.AddSeconds(300)
        $taskDeadline = $deadline
    }
    Wait-CoworkVmReady -Deadline $deadline -IsReady {
        Test-CoworkVmReady -LogPath $vmLog -Offset $vmCheckpoint.offset -PrefixHash $vmCheckpoint.prefixHash
    }
    $report.vmReady = $true
    # Desktop may ask before a connector tool's first use; the prompt label is not pinned.
    $toolPermissionLabels = @('Allow once', 'Allow for this task', 'Allow for this chat', 'Always allow')
    do {
        Start-Sleep -Seconds 3
        if ($task.capability -in @('mcp', 'routing')) {
            $allow = Find-Control -Names $toolPermissionLabels
            if ($allow) {
                $report.toolPermission = $allow.Current.Name
                Invoke-Control $allow
            }
        }
        $sessionEvidence = Get-SessionEvidence
        $report.session = $sessionEvidence
        if ($sessionEvidence.status -eq 'pending') { continue }
        if ($sessionEvidence.status -ne 'passed') { throw $sessionEvidence.error }
        $report.passed = $true
        break
    } until ([DateTime]::UtcNow -ge $deadline)
    if (-not $report.passed) {
        $timedOut = $true
        $timeoutAt = $deadline
    }
    Save-UI 'result-ui'
    if (-not $report.passed) { throw 'No completed native task with successful tool evidence within 300 seconds' }
} catch {
    $report.error = $_.Exception.Message
    if (-not $report.passed -and $taskDeadline -and [DateTime]::UtcNow -ge $taskDeadline) {
        $timedOut = $true
        $timeoutAt = $taskDeadline
    }
} finally {
    if ($launchStartedAt) {
        Set-CoworkLaunchEvidence -Report $report -Process $launchedProcess -StartedAt $launchStartedAt
    }
    try {
        Save-UI 'final-ui'
        if ($script:window) {
            $rect = $script:window.Current.BoundingRectangle
            $bitmap = [Drawing.Bitmap]::new([int]$rect.Width, [int]$rect.Height)
            $graphics = [Drawing.Graphics]::FromImage($bitmap)
            try {
                $graphics.CopyFromScreen([Drawing.Point]::new([int]$rect.X, [int]$rect.Y), [Drawing.Point]::Empty, $bitmap.Size)
                $bitmap.Save((Join-Path $evidence 'screen.png'), [Drawing.Imaging.ImageFormat]::Png)
            } finally { $graphics.Dispose(); $bitmap.Dispose() }
        }
    } catch { $report.captureError = $_.Exception.Message }
    if ($folderEvents) { Set-CoworkFolderEventEvidence -Observer $folderEvents -Report $report }
    $processes = @(Get-Process -Name Claude -ErrorAction SilentlyContinue)
    if (-not $report.passed) {
        $report.desktopProcessCount = $processes.Count
        $report.desktopProcessState = if ($processes.Count) { 'present' } else { 'not-found' }
        $report.desktopProcesses = @($processes | Select-Object -First 32 -Property Id, Responding, CPU, WorkingSet64 -ErrorAction SilentlyContinue)
    }
    $processes | Stop-Process -Force -ErrorAction SilentlyContinue
    foreach ($process in $processes) {
        try { [void]$process.WaitForExit(10000) } catch { }
    }
    if (Test-Path -LiteralPath $policyBackup) {
        & $python "$PSScriptRoot/desktop-policy.py" restore $profilePath $policyBackup
        if ($LASTEXITCODE -ne 0) {
            $report.policyRestoreError = 'Could not restore the Desktop profile after the MCP task'
            $report.passed = $false
        }
    }
    if (($Capability -eq 'mcp' -or $timedOut) -and $report.submitted -and -not $report.session.transcript) {
        try {
            $report.session = Get-SessionEvidence
        } catch { $report.captureError = $_.Exception.Message }
    }
    if ($report.session.transcript) {
        try {
            $text = Get-Content $report.session.transcript -Raw
            Protect-DiagnosticText $text | Set-Content (Join-Path $evidence 'session.jsonl')
        } catch { $report.captureError = $_.Exception.Message }
    }
    if ($Capability -eq 'routing') {
        $index = 0
        foreach ($transcript in $report.session.childTranscripts) {
            try {
                $text = Get-Content -LiteralPath $transcript -Raw
                Protect-DiagnosticText $text | Set-Content (Join-Path $evidence "child-$index.jsonl")
                $index++
            } catch { $report.captureError = $_.Exception.Message }
        }
    }
    if ($Capability -eq 'mcp' -or $timedOut) {
        # Desktop's own logs show whether it started each connector; MSIX may virtualize AppData.
        try {
            $logRoots = @(
                @(Get-ChildItem $env:APPDATA -Directory -Filter 'Claude*' -ErrorAction SilentlyContinue)
                @(Get-ChildItem $env:LOCALAPPDATA -Directory -Filter 'Claude*' -ErrorAction SilentlyContinue)
                @(Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Packages') -Directory -Filter 'Claude_*' -ErrorAction SilentlyContinue)
            )
            $logs = @($logRoots | ForEach-Object {
                Get-ChildItem $_.FullName -Recurse -File -Filter '*.log' -ErrorAction SilentlyContinue
            } | Where-Object { $_.FullName -match '[\\/]logs[\\/]' -and $_.LastWriteTime -ge $started })
            # UG's MCP proxy backend explains a connector that Desktop reports as closed.
            $backendRoot = Join-Path $env:USERPROFILE '.ucode/mcp-proxy'
            $backendLogs = @(Get-CoworkProxyLogs -Root $backendRoot)
            $report.mcpBackendRootExists = Test-Path -LiteralPath $backendRoot
            $report.mcpBackendLogs = @($backendLogs | Where-Object { $_.Name -eq 'backend.log' }).Count
            $report.mcpTransportLogs = @($backendLogs | Where-Object { $_.Name -in @('transport.log', 'transport.log.1') }).Count
            $logs += $backendLogs
            Save-CoworkDiagnosticLogs -Logs $logs -HomePath $env:USERPROFILE -OutputDirectory (Join-Path $evidence 'desktop-logs')
            $report.desktopLogs = $logs.Count
        } catch { $report.logCaptureError = $_.Exception.Message }
    }
    if ($timedOut -and $report.submitted) {
        $progressStderr = Join-Path $env:RUNNER_TEMP ("session-progress-" + [Guid]::NewGuid().ToString('N') + '.stderr')
        try {
            $progressArgs = @('--task', $taskPath, '--sessions-root', (Join-Path $env:LOCALAPPDATA 'Claude-3p/local-agent-mode-sessions'),
                '--progress', '--logs-dir', (Join-Path $evidence 'desktop-logs'), '--ended-at', $timeoutAt.ToString('o'))
            if ($report.session.transcript) { $progressArgs += @('--transcript', $report.session.transcript) }
            $progress = & $python "$PSScriptRoot/session-evidence.py" @progressArgs 2> $progressStderr | Out-String
            $exitCode = $LASTEXITCODE
            if ($exitCode -ne 0) {
                $tail = if (Test-Path -LiteralPath $progressStderr) {
                    Protect-DiagnosticText ((Get-Content -LiteralPath $progressStderr -Tail 40) -join "`n")
                } else { '' }
                throw "Progress inspection failed (exit $exitCode):`n$tail"
            }
            $report.progress = ($progress | ConvertFrom-Json)
        } catch { $report.progressCaptureError = Protect-DiagnosticText $_.Exception.Message }
        finally { Remove-Item -LiteralPath $progressStderr -ErrorAction SilentlyContinue }
    }
    Remove-Item $taskPath -ErrorAction SilentlyContinue
    Protect-DiagnosticText ($report | ConvertTo-Json -Depth 8) | Set-Content (Join-Path $evidence 'result.json')
}
if (-not $report.passed) { throw "$Capability task failed: $(Protect-DiagnosticText $report.error); see result.json and UI snapshots" }
