param(
  [string]$UninstallScript = (Join-Path $PSScriptRoot '../../scripts/uninstall/windows-uninstall.ps1')
)
$ErrorActionPreference = 'Stop'
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
  (Resolve-Path $UninstallScript), [ref]$null, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }

# Load only pure helpers; never run the uninstaller or modify machine settings in this test
$helpers = @(
  'Test-AllowedPrefix', 'Test-ShouldRetainRuntime', 'Test-RuntimeFilesRemoved',
  'Test-UserProfileHasUgState', 'Test-UserProfileHasLocalUgInstall', 'Test-UserProfileHasPurgeTargets',
  'Test-PolicyFileHasUgMarker', 'Get-PublishedManagedPaths',
  'Test-PolicyFileFullyOwnedByUg', 'Test-HasProvisionedMarker', 'Test-HasDeploymentMarker',
  'Test-TrustedWindowsPrincipal', 'Test-HasWriteRights', 'Update-MachinePathValue',
  'Warn', 'Failed', 'Has-LinkInPath', 'Has-LinkInAncestors', 'Test-TrustedElevatedBinary',
  'Remove-ItemSafely', 'Remove-TreeSafely', 'Strip-Profile', 'Remove-DesktopMdmPolicy',
  'Remove-UgClaudeDesktopMcp', 'New-UserCleanupScriptBody', 'Invoke-UserContextCleanup'
)
foreach ($node in $ast.FindAll({ param($n)
  $n -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true)) {
  if ($node.Name -in $helpers) { Invoke-Expression $node.Extent.Text }
}
foreach ($node in $ast.FindAll({ param($n)
  $n -is [System.Management.Automation.Language.AssignmentStatementAst]
}, $true)) {
  if ($node.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
      $node.Left.VariablePath.UserPath -in @('script:UserSidecarFiles', 'script:UserStatePaths', 'script:UserPurgeFiles')) {
    Invoke-Expression $node.Extent.Text
  }
}

function Assert-Equal($Actual, $Expected) {
  if ($Actual -cne $Expected) { throw "Expected '$Expected', got '$Actual'" }
}
function Assert-True($Value, $Message) {
  if (-not $Value) { throw "Expected true: $Message" }
}
function Assert-False($Value, $Message) {
  if ($Value) { throw "Expected false: $Message" }
}

function New-IsolatedUserCleanupScriptBody([string]$UgPath, [switch]$Purge, [switch]$SkipUserRevert) {
  # The native known-folder API ignores an isolated APPDATA environment variable.
  $body = New-UserCleanupScriptBody @PSBoundParameters
  return $body.Replace("[Environment]::GetFolderPath('ApplicationData')", "(Join-Path `$env:USERPROFILE 'redirected-roaming')")
}

$warnings = 0
$failures = 0
$DryRun = $false

Assert-True (Test-AllowedPrefix 'C:\Program Files\UnityGateway' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'default prefix'
Assert-False (Test-AllowedPrefix 'C:\' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'drive root'
Assert-False (Test-AllowedPrefix 'relative\path' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'relative path'
Assert-False (Test-AllowedPrefix 'C:\Program Files' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'Program Files'
Assert-False (Test-AllowedPrefix 'C:\Windows' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'Windows'
Assert-False (Test-AllowedPrefix 'C:\Windows\System32' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'System32 under Windows'
Assert-False (Test-AllowedPrefix 'C:\Users\alice' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'direct user profile'
Assert-False (Test-AllowedPrefix 'C:\Users\bob\AppData\Local\UG' 'C:\Program Files' 'C:\Program Files (x86)' 'C:\Windows' 'C:\ProgramData' 'C:\Users' 'C:\Users\alice') 'nested path under Users'
Write-Output 'PASS: Test-AllowedPrefix rejects unsafe system and user-profile roots'

Assert-False (Test-ShouldRetainRuntime $true $false $false $false) 'clean uninstall removes runtime'
Assert-True (Test-ShouldRetainRuntime $false $true $false $false) 'failed Desktop policy retains runtime even on purge'
Assert-True (Test-ShouldRetainRuntime $true $false $true $false) 'retained machine state retains runtime'
Assert-True (Test-ShouldRetainRuntime $true $false $false $true) 'uncleaned user profile retains runtime in default mode'
Assert-False (Test-ShouldRetainRuntime $true $true $true $false) 'purge overrides retained machine state'
Assert-True (Test-ShouldRetainRuntime $true $true $false $true) 'uncleaned user state retains runtime even under purge'
Assert-True (Test-ShouldRetainRuntime $true $true $false $false $true $false) 'skipped other profile alone retains runtime under admin purge'
Assert-True (Test-ShouldRetainRuntime $true $true $false $false $false $true) 'retained active policy ref alone retains runtime under purge'
Write-Output 'PASS: Test-ShouldRetainRuntime covers Desktop, machine, purge, user, skipped-profile, and active-policy retention'

Assert-True (Test-TrustedWindowsPrincipal 'S-1-5-18') 'SYSTEM trusted'
Assert-True (Test-TrustedWindowsPrincipal 'S-1-5-32-544') 'Administrators trusted'
Assert-True (Test-TrustedWindowsPrincipal 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464') 'exact TrustedInstaller trusted'
Assert-False (Test-TrustedWindowsPrincipal 'S-1-5-80-123456789-123456789-123456789-123456789-123456789') 'other service SID rejected'
Assert-False (Test-TrustedWindowsPrincipal 'S-1-5-32-545') 'Users rejected'
Write-Output 'PASS: Test-TrustedWindowsPrincipal trusts only SYSTEM, Administrators and exact TrustedInstaller'

Assert-False (Test-HasWriteRights ([int][Security.AccessControl.FileSystemRights]::ReadAndExecute)) 'Users RX has no write rights'
Assert-True (Test-HasWriteRights ([int][Security.AccessControl.FileSystemRights]::WriteData)) 'WriteData detected'
Assert-True (Test-HasWriteRights 0x40000000) 'GENERIC_WRITE detected'
Assert-True (Test-HasWriteRights 0x10000000) 'GENERIC_ALL detected'
Write-Output 'PASS: Test-HasWriteRights detects generic write/all bits while allowing ReadAndExecute'

$rawPath = '%SystemRoot%\system32;%SystemRoot%;C:\Program Files\UnityGateway\bin\;c:\program files\unitygateway\npm;C:\Tools'
$updated = Update-MachinePathValue $rawPath @(
  'C:\Program Files\UnityGateway\bin',
  'C:\Program Files\UnityGateway\node',
  'C:\Program Files\UnityGateway\npm'
)
Assert-Equal $updated '%SystemRoot%\system32;%SystemRoot%;C:\Tools'
Write-Output 'PASS: Update-MachinePathValue preserves unexpanded %SystemRoot% entries'

$dir = Join-Path ([IO.Path]::GetTempPath()) "ug-uninstall-test-$([guid]::NewGuid())"
New-Item -ItemType Directory -Path $dir | Out-Null
try {
  # Unmarked project directory with tools/python must not be treated as a UG deployment prefix
  $projectDir = Join-Path $dir 'my-project'
  New-Item -ItemType Directory -Path (Join-Path $projectDir 'tools'), (Join-Path $projectDir 'python') | Out-Null
  Assert-False (Test-HasDeploymentMarker $projectDir) 'unmarked prefix rejected'
  Assert-False (Test-HasProvisionedMarker $projectDir) 'unprovisioned prefix rejected for RemoveMdmTools'
  New-Item -ItemType Directory -Path (Join-Path $projectDir 'tools\unity-gateway') | Out-Null
  Assert-False (Test-HasDeploymentMarker $projectDir) 'tools dir alone does not authorize prefix deletion'
  Assert-False (Test-HasProvisionedMarker $projectDir) 'tools dir alone does not authorize RemoveMdmTools'
  New-Item -ItemType Directory -Path (Join-Path $projectDir 'bin') | Out-Null
  Set-Content -LiteralPath (Join-Path $projectDir 'bin\ug.exe') -Value 'stub'
  Assert-True (Test-HasDeploymentMarker $projectDir) 'partial provision (bin\ug.exe + tools\unity-gateway) authorizes runtime cleanup'
  Assert-False (Test-HasProvisionedMarker $projectDir) 'partial provision without provisioned.json does not authorize RemoveMdmTools'
  Remove-Item -LiteralPath (Join-Path $projectDir 'bin\ug.exe')
  Set-Content -LiteralPath (Join-Path $projectDir 'provisioned.json') -Value '{}'
  Assert-True (Test-HasDeploymentMarker $projectDir) 'provisioned.json authorizes prefix cleanup'
  Assert-True (Test-HasProvisionedMarker $projectDir) 'provisioned.json authorizes RemoveMdmTools'
  Remove-Item -LiteralPath (Join-Path $projectDir 'provisioned.json')
  Set-Content -LiteralPath (Join-Path $projectDir 'uninstalled-mdm-tools.json') -Value '{"uninstalled":true}'
  Assert-False (Test-HasDeploymentMarker $projectDir) 'follow-up marker does not count as active deployment'
  Assert-True (Test-HasProvisionedMarker $projectDir) 'follow-up marker authorizes subsequent RemoveMdmTools'
  Assert-False (Test-RuntimeFilesRemoved $projectDir) 'surviving tools/python keeps provisioned.json for default retry'
  Remove-Item -Recurse -Force -LiteralPath (Join-Path $projectDir 'tools'), (Join-Path $projectDir 'python')
  Assert-True (Test-RuntimeFilesRemoved $projectDir) 'removed runtime allows provisioned.json removal'
  Write-Output 'PASS: Test-HasDeploymentMarker, Test-HasProvisionedMarker, and Test-RuntimeFilesRemoved enforce retry markers'

  $ugPolicy = Join-Path $dir 'ug-policy.json'
  $otherPolicy = Join-Path $dir 'other-policy.toml'
  $announcementPolicy = Join-Path $dir 'announcement.json'
  $generatedToml = Join-Path $dir 'generated.toml'
  Set-Content -LiteralPath $ugPolicy -Value '{"apiKeyHelper":"C:\\Program Files\\UnityGateway\\bin\\ug.exe"}'
  Set-Content -LiteralPath $otherPolicy -Value 'helper = "C:\\Program Files\\UnityGateway\\bin\\ugrep.exe"'
  Set-Content -LiteralPath $announcementPolicy -Value '{"companyAnnouncements":["Welcome to unity-gateway docs"]}'
  Set-Content -LiteralPath $generatedToml -Value "# Generated by Unity Gateway`r`nmodel = 'x'"
  $customPrefixPolicy = Join-Path $dir 'custom-prefix.json'
  Set-Content -LiteralPath $customPrefixPolicy -Value '{"apiKeyHelper":"D:\\CustomUG\\bin\\ug.exe"}'
  Assert-True (Test-PolicyFileHasUgMarker $ugPolicy) 'UG policy marker detected'
  Assert-True (Test-PolicyFileHasUgMarker $customPrefixPolicy 'D:\CustomUG') 'custom -Prefix ug.exe detected'
  Assert-False (Test-PolicyFileHasUgMarker $otherPolicy) 'ugrep substring does not false-match'
  Assert-False (Test-PolicyFileHasUgMarker $announcementPolicy) 'announcement mentioning unity-gateway does not false-match'
  $stateFile = Join-Path $dir 'agents-state.json'
  $escapedUgPolicy = $ugPolicy.Replace('\', '\\')
  Set-Content -LiteralPath $stateFile -Value "{`"version`":1,`"agents`":{`"claude`":{`"paths`":[`"$escapedUgPolicy`"]}}}"
  $published = Get-PublishedManagedPaths $stateFile
  Assert-True (Test-PolicyFileFullyOwnedByUg $ugPolicy $published) 'agents-state listed policy is fully owned'
  Assert-True (Test-PolicyFileFullyOwnedByUg $generatedToml @()) 'generated header policy is fully owned'
  Assert-False (Test-PolicyFileFullyOwnedByUg $otherPolicy $published) 'unlisted merged policy is not fully owned'
  Write-Output 'PASS: Test-PolicyFileHasUgMarker and Test-PolicyFileFullyOwnedByUg distinguish UG-owned policy'

  # Test-UserProfileHasUgState, Test-UserProfileHasLocalUgInstall, Test-UserProfileHasPurgeTargets, and scalar [bool] DryRun
  $sidecarOnly = Join-Path $dir 'sidecar-user'
  New-Item -ItemType Directory -Path (Join-Path $sidecarOnly '.codex') | Out-Null
  Set-Content -LiteralPath (Join-Path $sidecarOnly '.codex\ucode.config.toml') -Value 'ug = true'
  Assert-True (Test-UserProfileHasUgState $sidecarOnly) 'sidecar-only profile detected'
  Assert-False (Test-UserProfileHasLocalUgInstall $sidecarOnly) 'no local ug install'
  $localOnlyUser = Join-Path $dir 'local-ug-user'
  New-Item -ItemType Directory -Path (Join-Path $localOnlyUser '.local\bin') | Out-Null
  Set-Content -LiteralPath (Join-Path $localOnlyUser '.local\bin\ug.exe') -Value 'stub'
  Assert-False (Test-UserProfileHasUgState $localOnlyUser) 'unconfigured user has no state'
  Assert-True (Test-UserProfileHasLocalUgInstall $localOnlyUser) 'unconfigured user local ug.exe detected'
  $emptyUser = Join-Path $dir 'empty-user'
  New-Item -ItemType Directory -Path $emptyUser | Out-Null
  Assert-False (Test-UserProfileHasPurgeTargets $emptyUser) 'empty profile has no purge targets'
  $copilotOnly = Join-Path $dir 'copilot-provider-only'
  New-Item -ItemType Directory -Path (Join-Path $copilotOnly '.copilot') | Out-Null
  Set-Content -LiteralPath (Join-Path $copilotOnly '.copilot\ug-providers-1.json') -Value '{}'
  Assert-True (Test-UserProfileHasUgState $copilotOnly) 'copilot ug-providers-*.json detected as UG state'
  $DryRun = $true
  $dryTaskRes = Invoke-UserContextCleanup -Sid 'S-1-5-21-0-0-0-1001' -UserHome $sidecarOnly -UgPath '' -LogonType 'S4U'
  Assert-True ($dryTaskRes -is [bool] -and $dryTaskRes) 'Invoke-UserContextCleanup -DryRun returns scalar [bool] $true'
  $DryRun = $false
  Write-Output 'PASS: User profile state/install/purge detectors and scalar DryRun booleans verified'

  # UTF-8 without BOM stays UTF-8 without BOM
  $utf8Profile = Join-Path $dir 'profile-utf8.ps1'
  $utf8Text = "# keep`r`n# BEGIN unity-gateway`r`nfunction claude {}`r`n# END unity-gateway`r`n# tail`r`n"
  [IO.File]::WriteAllText($utf8Profile, $utf8Text, (New-Object Text.UTF8Encoding($false)))
  Strip-Profile $utf8Profile
  $rawBytes = [IO.File]::ReadAllBytes($utf8Profile)
  Assert-False ($rawBytes.Length -ge 3 -and $rawBytes[0] -eq 0xEF -and $rawBytes[1] -eq 0xBB -and $rawBytes[2] -eq 0xBF) 'no BOM added'
  Assert-Equal ([Text.Encoding]::UTF8.GetString($rawBytes)) "# keep`r`n# tail`r`n"

  # UTF-8 with BOM (written by Windows PowerShell provisioning) keeps its BOM
  $bomProfile = Join-Path $dir 'profile-bom.ps1'
  [IO.File]::WriteAllText($bomProfile, $utf8Text, (New-Object Text.UTF8Encoding($true)))
  Strip-Profile $bomProfile
  $bomBytes = [IO.File]::ReadAllBytes($bomProfile)
  Assert-True ($bomBytes.Length -ge 3 -and $bomBytes[0] -eq 0xEF -and $bomBytes[1] -eq 0xBB -and $bomBytes[2] -eq 0xBF) 'BOM preserved'
  Assert-Equal ([Text.Encoding]::UTF8.GetString($bomBytes, 3, $bomBytes.Length - 3)) "# keep`r`n# tail`r`n"

  # ANSI non-ASCII bytes (e.g. 0xE9 in cp1252) survive Strip-Profile without U+FFFD mangling on PS 5.1 & 7
  $ansiProfile = Join-Path $dir 'profile-ansi.ps1'
  try { [Text.Encoding]::RegisterProvider([Text.CodePagesEncodingProvider]::Instance) } catch {}
  $ansiEnc = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage)
  $ansiHeader = [byte[]](0x23, 0x20, 0x63, 0x61, 0x66, 0xE9, 0x0D, 0x0A)
  $ansiRest = $ansiEnc.GetBytes("# BEGIN unity-gateway`r`nfunction claude {}`r`n# END unity-gateway`r`n# tail`r`n")
  $ansiAll = New-Object byte[] ($ansiHeader.Length + $ansiRest.Length)
  [Array]::Copy($ansiHeader, 0, $ansiAll, 0, $ansiHeader.Length)
  [Array]::Copy($ansiRest, 0, $ansiAll, $ansiHeader.Length, $ansiRest.Length)
  [IO.File]::WriteAllBytes($ansiProfile, $ansiAll)
  Strip-Profile $ansiProfile
  $ansiAfter = [IO.File]::ReadAllBytes($ansiProfile)
  Assert-True ($ansiAfter.Length -gt 6 -and $ansiAfter[5] -eq 0xE9) 'ANSI 0xE9 byte preserved'

  # Malformed markers warn and leave profile untouched
  $badProfile = Join-Path $dir 'profile-bad.ps1'
  $badText = "# BEGIN unity-gateway`r`nfunction claude {}`r`n"
  [IO.File]::WriteAllText($badProfile, $badText, (New-Object Text.UTF8Encoding($false)))
  $beforeFailures = $failures
  Strip-Profile $badProfile
  Assert-True ($failures -eq ($beforeFailures + 1)) 'malformed marker increments failure'
  Assert-Equal ([IO.File]::ReadAllText($badProfile)) $badText
  Write-Output 'PASS: Strip-Profile preserves BOM, no-BOM UTF-8, and ANSI bytes and rejects malformed markers'

  # Remove-DesktopMdmPolicy returns 'Cleaned', 'Foreign', or 'Failed'
  $absentRoot = Join-Path $dir 'absent-desktop-mdm'
  $absentPlugin = Join-Path $dir 'absent-org-plugin'
  Assert-Equal (Remove-DesktopMdmPolicy $absentRoot $absentPlugin) 'Cleaned'
  $adminOnlyRoot = Join-Path $dir 'admin-only-desktop-mdm'
  New-Item -ItemType Directory -Path $adminOnlyRoot | Out-Null
  Set-Content -LiteralPath (Join-Path $adminOnlyRoot 'admin-note.txt') -Value 'keep'
  Assert-Equal (Remove-DesktopMdmPolicy $adminOnlyRoot $absentPlugin) 'Cleaned'
  $foreignPlugin = Join-Path $dir 'foreign-org-plugin'
  New-Item -ItemType Directory -Path $foreignPlugin | Out-Null
  Assert-Equal (Remove-DesktopMdmPolicy $absentRoot $foreignPlugin) 'Foreign'

  # Real Windows registry reconciliation test against a temporary HKCU subkey (never touches HKLM)
  if ($env:OS -eq 'Windows_NT') {
    $regSubKey = "Software\UnityGatewayUninstallTest-$([guid]::NewGuid().ToString('N'))"
    $hkcuBase = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::CurrentUser, [Microsoft.Win32.RegistryView]::Registry64)
    try {
      $rk = $hkcuBase.CreateSubKey($regSubKey)
      try {
        $rk.SetValue('inferenceProvider', 'databricks', [Microsoft.Win32.RegistryValueKind]::String)
        $rk.SetValue('unrelatedKey', 'keep-me', [Microsoft.Win32.RegistryValueKind]::String)
      } finally { $rk.Dispose() }

      $validOwnerRoot = Join-Path $dir 'valid-ownership'
      New-Item -ItemType Directory -Path $validOwnerRoot | Out-Null
      '{"version":1,"registry":{"inferenceProvider":["databricks",1]},"pending_registry":{}}' |
        Set-Content -LiteralPath (Join-Path $validOwnerRoot 'ownership.json') -Encoding UTF8
      Assert-Equal (Remove-DesktopMdmPolicy $validOwnerRoot $absentPlugin ([Microsoft.Win32.RegistryHive]::CurrentUser) $regSubKey) 'Cleaned'

      $checkRk = $hkcuBase.OpenSubKey($regSubKey, $true)
      try {
        Assert-True ($null -eq $checkRk.GetValue('inferenceProvider', $null)) 'owned value deleted'
        Assert-Equal ($checkRk.GetValue('unrelatedKey')) 'keep-me'
        # Externally edited value blocks cleanup and stays intact
        $checkRk.SetValue('inferenceProvider', 'edited-by-admin', [Microsoft.Win32.RegistryValueKind]::String)
      } finally { $checkRk.Dispose() }
      Assert-Equal (Remove-DesktopMdmPolicy $validOwnerRoot $absentPlugin ([Microsoft.Win32.RegistryHive]::CurrentUser) $regSubKey) 'Failed'
      $checkRk2 = $hkcuBase.OpenSubKey($regSubKey, $false)
      try {
        Assert-Equal ($checkRk2.GetValue('inferenceProvider')) 'edited-by-admin'
      } finally { $checkRk2.Dispose() }

      # Missing ownership.json when registry policy still references UG's Python interpreter returns 'Failed' (retaining Python)
      $checkRk3 = $hkcuBase.OpenSubKey($regSubKey, $true)
      try {
        $checkRk3.SetValue('inferenceCredentialHelper', 'C:\Program Files\UnityGateway\python\python.exe', [Microsoft.Win32.RegistryValueKind]::String)
      } finally { $checkRk3.Dispose() }
      Assert-Equal (Remove-DesktopMdmPolicy $absentRoot $absentPlugin ([Microsoft.Win32.RegistryHive]::CurrentUser) $regSubKey 'C:\Program Files\UnityGateway') 'Failed'
      Write-Output 'PASS: Remove-DesktopMdmPolicy deletes owned values, preserves unrelated values, blocks on external edits, and retains Python when unowned policy references it'
    } finally {
      try { $hkcuBase.DeleteSubKeyTree($regSubKey, $false) } catch {}
      $hkcuBase.Dispose()
    }
  }

  # Missing registry / pending_registry sections fail validation
  $missingSecRoot = Join-Path $dir 'missing-section-ownership'
  New-Item -ItemType Directory -Path $missingSecRoot | Out-Null
  '{"version":1}' | Set-Content -LiteralPath (Join-Path $missingSecRoot 'ownership.json') -Encoding UTF8
  $beforeFailures = $failures
  Assert-Equal (Remove-DesktopMdmPolicy $missingSecRoot $absentPlugin) 'Failed'
  Assert-True ($failures -eq ($beforeFailures + 1)) 'missing sections increment failure'

  # Non-numeric kind value in ownership.json reports failure without throwing
  $badOwnerRoot = Join-Path $dir 'bad-ownership'
  New-Item -ItemType Directory -Path $badOwnerRoot | Out-Null
  '{"version":1,"registry":{"inferenceProvider":["databricks","not-a-number"]},"pending_registry":{}}' |
    Set-Content -LiteralPath (Join-Path $badOwnerRoot 'ownership.json') -Encoding UTF8
  $beforeFailures = $failures
  Assert-Equal (Remove-DesktopMdmPolicy $badOwnerRoot $absentPlugin) 'Failed'
  Assert-True ($failures -eq ($beforeFailures + 1)) 'non-numeric kind increments failure'
  Write-Output 'PASS: Remove-DesktopMdmPolicy preserves foreign plugins and handles invalid ownership records safely'

  # Remove-TreeSafely deletes nested tree without following junctions
  $tree = Join-Path $dir 'tree'
  $sub = Join-Path $tree 'sub'
  New-Item -ItemType Directory -Path $sub | Out-Null
  Set-Content -LiteralPath (Join-Path $sub 'file.txt') -Value 'data'
  $external = Join-Path $dir 'external'
  New-Item -ItemType Directory -Path $external | Out-Null
  Set-Content -LiteralPath (Join-Path $external 'keep.txt') -Value 'keep'
  if ($env:OS -eq 'Windows_NT') {
    $linkPath = Join-Path $tree 'link'
    & cmd.exe /c mklink /J "`"$linkPath`"" "`"$external`"" | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) 'mklink /J exited 0'
    Assert-True ([bool]((Get-Item -LiteralPath $linkPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) 'junction created as ReparsePoint'
  }
  Remove-TreeSafely $tree
  Assert-False (Test-Path -LiteralPath $tree) 'tree removed'
  Assert-True (Test-Path -LiteralPath (Join-Path $external 'keep.txt')) 'external junction target untouched'
  Write-Output 'PASS: Remove-TreeSafely removes tree and verified junction without touching target'

  # Test-TrustedElevatedBinary accepts admin-only-writable binaries with Users:RX / InheritOnly CREATOR OWNER and rejects user-writable paths
  $userExe = Join-Path $dir 'fake.exe'
  Set-Content -LiteralPath $userExe -Value 'stub'
  Assert-False (Test-TrustedElevatedBinary (Join-Path $dir 'missing.exe')) 'missing binary rejected'
  if ($env:OS -eq 'Windows_NT') {
    Assert-True (Test-TrustedElevatedBinary (Join-Path $env:SystemRoot 'System32\cmd.exe')) 'system binary with Users:RX accepted'
    Assert-False (Test-TrustedElevatedBinary $userExe) 'user-writable temp binary rejected'
  }
  Write-Output 'PASS: Test-TrustedElevatedBinary accepts trusted Users:RX binaries and rejects untrusted paths'

  if ($env:OS -eq 'Windows_NT') {
    $desktopHome = Join-Path $dir 'desktop-user'
    $desktopRoaming = Join-Path $dir 'redirected-roaming'
    $desktopPath = Join-Path $desktopRoaming 'Claude\claude_desktop_config.json'
    New-Item -ItemType Directory -Path (Split-Path -Parent $desktopPath) | Out-Null
    $desktopJson = '{"mcpServers":{"owned-ug":{"command":"C:\\Tools\\UG.EXE","args":["mcp-proxy"]},"owned-ucode":{"command":"ucode.cmd","args":["mcp-proxy"]},"owned-bat":{"command":"UG.BAT","args":["mcp-proxy"]},"personal":{"command":"custom.exe","args":["serve"]},"handwritten":{"command":"python.exe","args":["mcp-proxy"]},"other-ug-command":{"command":"ug.exe","args":["auth-token"]},"case-sensitive-keys":{"Command":"ug.exe","Args":["mcp-proxy"]}},"preferences":{"theme":"dark","folders":["one"],"empty":[]}}'
    [IO.File]::WriteAllText($desktopPath, $desktopJson, (New-Object Text.UTF8Encoding($false)))
    Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome -Preview | Out-Null
    Assert-Equal ([IO.File]::ReadAllText($desktopPath)) $desktopJson
    $desktopAcl = (Get-Acl -LiteralPath $desktopPath).Sddl
    Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
    $desktop = Get-Content -LiteralPath $desktopPath -Raw | ConvertFrom-Json
    Assert-Equal @($desktop.mcpServers.PSObject.Properties).Count 4
    Assert-Equal $desktop.mcpServers.personal.command 'custom.exe'
    Assert-Equal $desktop.mcpServers.handwritten.command 'python.exe'
    Assert-Equal $desktop.mcpServers.'other-ug-command'.args[0] 'auth-token'
    Assert-Equal $desktop.preferences.theme 'dark'
    Assert-True ($desktop.preferences.folders -is [array]) 'single-element arrays remain arrays'
    Assert-Equal $desktop.preferences.folders.Count 1
    Assert-True ($desktop.preferences.empty -is [array]) 'empty arrays remain arrays'
    Assert-Equal $desktop.preferences.empty.Count 0
    Assert-Equal ((Get-Acl -LiteralPath $desktopPath).Sddl) $desktopAcl
    $desktopBytes = [IO.File]::ReadAllBytes($desktopPath)
    Assert-False ($desktopBytes.Length -ge 3 -and $desktopBytes[0] -eq 239 -and $desktopBytes[1] -eq 187 -and $desktopBytes[2] -eq 191) 'Desktop JSON has no UTF-8 BOM'
    $unchanged = [IO.File]::ReadAllText($desktopPath)
    Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
    Assert-Equal ([IO.File]::ReadAllText($desktopPath)) $unchanged
    [IO.File]::WriteAllText($desktopPath, $desktopJson, (New-Object Text.UTF8Encoding($true)))
    Assert-Equal ([IO.File]::ReadAllBytes($desktopPath)[0]) 239
    Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
    Assert-False ([IO.File]::ReadAllBytes($desktopPath)[0] -eq 239) 'accepted BOM is not written back'
    $bomDesktop = Get-Content -LiteralPath $desktopPath -Raw | ConvertFrom-Json
    Assert-Equal $bomDesktop.preferences.theme 'dark'

    [IO.File]::WriteAllText($desktopPath, $desktopJson, (New-Object Text.UTF8Encoding($false)))
    $desktopLockPath = Join-Path $desktopHome '.ucode\claude-desktop-mcp.lock'
    $heldLock = [IO.File]::Open($desktopLockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
    try {
      $heldLock.Lock(0, 1)
      Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
      Assert-Equal ([IO.File]::ReadAllText($desktopPath)) $desktopJson
    } finally { $heldLock.Dispose() }

    $desktopReplacement = '{"preferences":{"theme":"Desktop edit"}}'
    $script:desktopConcurrentWritten = $false
    function ConvertTo-Json {
      param($InputObject, [int]$Depth, $WarningAction)
      $result = Microsoft.PowerShell.Utility\ConvertTo-Json -InputObject $InputObject -Depth $Depth -WarningAction $WarningAction
      if (-not $script:desktopConcurrentWritten) {
        [IO.File]::WriteAllText($desktopPath, $desktopReplacement, (New-Object Text.UTF8Encoding($false)))
        $script:desktopConcurrentWritten = $true
      }
      return $result
    }
    try {
      Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
      Assert-Equal ([IO.File]::ReadAllText($desktopPath)) $desktopReplacement
    } finally {
      Remove-Item Function:\ConvertTo-Json
      Remove-Variable desktopConcurrentWritten -Scope Script
    }

    $desktopTarget = Join-Path $dir 'desktop-link-target.json'
    [IO.File]::WriteAllText($desktopTarget, $desktopJson, (New-Object Text.UTF8Encoding($false)))
    [IO.File]::Delete($desktopPath)
    & (Join-Path $env:SystemRoot 'System32\cmd.exe') /c mklink "`"$desktopPath`"" "`"$desktopTarget`"" | Out-Null
    Assert-Equal $LASTEXITCODE 0
    Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
    Assert-True ([IO.File]::GetAttributes($desktopPath) -band [IO.FileAttributes]::ReparsePoint) 'linked config stays linked'
    Assert-Equal ([IO.File]::ReadAllText($desktopTarget)) $desktopJson
    [IO.File]::Delete($desktopPath)

    foreach ($constant in @('NaN', 'Infinity', '-Infinity', '1e999')) {
      $nonFinite = '{"mcpServers":{"owned":{"command":"ug","args":["mcp-proxy"]}},"preferences":{"nested":[' + $constant + ']}}'
      [IO.File]::WriteAllText($desktopPath, $nonFinite, (New-Object Text.UTF8Encoding($false)))
      Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
      Assert-Equal ([IO.File]::ReadAllText($desktopPath)) $nonFinite
    }
    [IO.File]::WriteAllText($desktopPath, '{"mcpServers":{"owned":{"command":"ucode","args":["mcp-proxy"]}}}')
    Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
    $emptyDesktop = Get-Content -LiteralPath $desktopPath -Raw | ConvertFrom-Json
    Assert-True ($emptyDesktop.mcpServers -is [pscustomobject]) 'empty mcpServers stays an object'
    Assert-Equal @($emptyDesktop.mcpServers.PSObject.Properties).Count 0
    foreach ($invalid in @('{"mcpServers":', '[]', '[{"mcpServers":{}}]', '{"mcpServers":[]}', '{"mcpServers":null}')) {
      [IO.File]::WriteAllText($desktopPath, $invalid, (New-Object Text.UTF8Encoding($false)))
      Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
      Assert-Equal ([IO.File]::ReadAllText($desktopPath)) $invalid
    }
    $deepPreference = '"value"'
    foreach ($level in 1..40) { $deepPreference = '{"nested":' + $deepPreference + '}' }
    $deepDesktop = '{"mcpServers":{"owned":{"command":"ug","args":["mcp-proxy"]}},"preferences":' + $deepPreference + '}'
    [IO.File]::WriteAllText($desktopPath, $deepDesktop, (New-Object Text.UTF8Encoding($false)))
    Remove-UgClaudeDesktopMcp $desktopRoaming $desktopHome
    Assert-Equal ([IO.File]::ReadAllText($desktopPath)) $deepDesktop
    $missingDesktopHome = Join-Path $dir 'missing-desktop'
    Remove-UgClaudeDesktopMcp (Join-Path $missingDesktopHome 'redirected-roaming') $missingDesktopHome
    Assert-False (Test-Path -LiteralPath $missingDesktopHome) 'missing config creates no files'
    Write-Output 'PASS: Desktop MCP cleanup preserves user data, arrays, ACLs, and UTF-8 encoding'
  }

  $profileLoop = @($ast.FindAll({ param($node)
    $node -is [System.Management.Automation.Language.ForEachStatementAst] -and
    $node.Variable.VariablePath.UserPath -eq 'userProfile' -and
    $node.Body.Extent.Text.Contains('$useLimitedSelfCleanup')
  }, $true))[0].Extent.Text
  if ($env:OS -eq 'Windows_NT') {
    & {
      $selfHome = Join-Path $dir 'self-profile-routing'
      $selfRoaming = Join-Path $dir 'self-redirected-roaming'
      $selfConfig = Join-Path $selfRoaming 'Claude\claude_desktop_config.json'
      New-Item -ItemType Directory -Path $selfHome, (Split-Path -Parent $selfConfig) | Out-Null
      [IO.File]::WriteAllText($selfConfig, $desktopJson, (New-Object Text.UTF8Encoding($false)))
      $selected = @([pscustomobject]@{ LocalPath = $selfHome; SID = 'self-user' })
      $identity = [pscustomobject]@{ User = [pscustomobject]@{ Value = 'self-user' } }
      $PurgeAgentSettings = $true; $SkipRevert = $true; $DryRun = $false
      $useLimitedSelfCleanup = $false; $elevatedRevertOk = $true
      $retainedUserState = $false; $skippedOtherProfile = $false
      function Invoke-UserContextCleanup { throw 'The invoking profile must not run a second cleanup task' }
      function Remove-Owned {}
      function Remove-Pattern {}
      function Get-Command { return $null }
      # Isolate only the known-folder API, not the actual profile-routing or Desktop writer.
      $selfLoop = $profileLoop.Replace("[Environment]::GetFolderPath('ApplicationData')", "'" + $selfRoaming.Replace("'", "''") + "'")
      Invoke-Expression $selfLoop
      $selfResult = Get-Content -LiteralPath $selfConfig -Raw | ConvertFrom-Json
      Assert-Equal @($selfResult.mcpServers.PSObject.Properties).Count 4
      Assert-Equal $selfResult.preferences.theme 'dark'
      Assert-False $retainedUserState 'direct self-profile Desktop cleanup does not retain runtime'
    }
  }
  foreach ($callerKind in @('system', 'admin')) {
    foreach ($hasState in @($false, $true)) {
      & {
        $otherHome = Join-Path $dir ("other-profile-$callerKind-$hasState")
        New-Item -ItemType Directory -Path $otherHome | Out-Null
        if ($hasState) { New-Item -ItemType Directory -Path (Join-Path $otherHome '.ucode') | Out-Null }
        $selected = @([pscustomobject]@{ LocalPath = $otherHome; SID = 'other-user' })
        $callerSid = if ($callerKind -eq 'system') { 'S-1-5-18' } else { 'admin-user' }
        $identity = [pscustomobject]@{ User = [pscustomobject]@{ Value = $callerSid } }
        $activeInteractiveSids = @(); $ug = ''
        $PurgeAgentSettings = $true; $SkipRevert = $true
        $retainedUserState = $false; $skippedOtherProfile = $false
        $beforeWarnings = $script:warnings; $beforeFailures = $script:failures
        function Invoke-UserContextCleanup { return $false }
        Invoke-Expression $profileLoop
        Assert-True ($script:warnings -gt $beforeWarnings) 'unchecked Desktop or required cleanup reports a warning'
        $failureDelta = if ($hasState) { 1 } else { 0 }
        Assert-Equal ($script:failures - $beforeFailures) $failureDelta
        Assert-Equal ([bool]$retainedUserState) $hasState
        Assert-Equal ([bool]$skippedOtherProfile) ($hasState -and $callerKind -eq 'admin')
      }
    }
  }
  Write-Output 'PASS: profile routing preserves the self purge flow and treats Desktop-only failures as warnings'

  # Execute generated user-context cleanup script body against an isolated temp USERPROFILE and isolated PATH/APPDATA
  if ($env:OS -eq 'Windows_NT') {
  $oldProfile = $env:USERPROFILE
  $oldPath = $env:PATH
  $oldAppData = $env:APPDATA
  $oldLocalAppData = $env:LOCALAPPDATA
  try {
    $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot\System32\WindowsPowerShell\v1.0"
    $env:APPDATA = Join-Path $dir 'isolated-appdata'
    $env:LOCALAPPDATA = Join-Path $dir 'isolated-localappdata'
    New-Item -ItemType Directory -Path $env:APPDATA, $env:LOCALAPPDATA | Out-Null
    # Case 1: clean profile with no UG state and missing ug exits 0
    $cleanHome = Join-Path $dir 'user-clean'
    New-Item -ItemType Directory -Path $cleanHome | Out-Null
    $env:USERPROFILE = $cleanHome
    $cleanBodyPath = Join-Path $dir 'user-clean.ps1'
    [IO.File]::WriteAllText($cleanBodyPath, (New-IsolatedUserCleanupScriptBody -UgPath (Join-Path $dir 'missing-ug.exe')), (New-Object Text.UTF8Encoding($false)))
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $cleanBodyPath | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) 'clean user-context script exits 0'

    # Case 2: profile with .ucode and missing ug (no purge/skip) keeps .ucode and exits 1
    $failHome = Join-Path $dir 'user-fail'
    New-Item -ItemType Directory -Path (Join-Path $failHome '.ucode') | Out-Null
    Set-Content -LiteralPath (Join-Path $failHome '.ucode\state.json') -Value '{}'
    $env:USERPROFILE = $failHome
    $failBodyPath = Join-Path $dir 'user-fail.ps1'
    [IO.File]::WriteAllText($failBodyPath, (New-IsolatedUserCleanupScriptBody -UgPath (Join-Path $dir 'missing-ug.exe')), (New-Object Text.UTF8Encoding($false)))
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $failBodyPath | Out-Null
    Assert-True ($LASTEXITCODE -eq 1) 'missing ug with .ucode exits 1'
    Assert-True (Test-Path -LiteralPath (Join-Path $failHome '.ucode\state.json')) '.ucode retained on failure'

    # Case 3a: purge removes user configs and a leaf junction (.claude\skills) cleanly without touching its external target
    $purgeHome = Join-Path $dir 'user-purge'
    New-Item -ItemType Directory -Path (Join-Path $purgeHome '.ucode'), (Join-Path $purgeHome '.claude'), (Join-Path $purgeHome '.codex') | Out-Null
    Set-Content -LiteralPath (Join-Path $purgeHome '.codex\config.toml') -Value 'user'
    $purgeDesktopPath = Join-Path $purgeHome 'redirected-roaming\Claude\claude_desktop_config.json'
    New-Item -ItemType Directory -Path (Split-Path -Parent $purgeDesktopPath) | Out-Null
    [IO.File]::WriteAllText($purgeDesktopPath, $desktopJson, (New-Object Text.UTF8Encoding($false)))
    $extSkills = Join-Path $dir 'ext-skills'
    New-Item -ItemType Directory -Path $extSkills | Out-Null
    Set-Content -LiteralPath (Join-Path $extSkills 'keep.md') -Value 'keep'
    $skillsLink = Join-Path $purgeHome '.claude\skills'
    & cmd.exe /c mklink /J "`"$skillsLink`"" "`"$extSkills`"" | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) 'skills junction created'
    $env:USERPROFILE = $purgeHome
    $purgeBodyPath = Join-Path $dir 'user-purge.ps1'
    [IO.File]::WriteAllText($purgeBodyPath, (New-IsolatedUserCleanupScriptBody -UgPath (Join-Path $dir 'missing-ug.exe') -Purge -SkipUserRevert), (New-Object Text.UTF8Encoding($false)))
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $purgeBodyPath | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) 'purge user-context script with leaf junction exits 0'
    Assert-False (Test-Path -LiteralPath (Join-Path $purgeHome '.ucode')) 'purge removed .ucode'
    Assert-False (Test-Path -LiteralPath (Join-Path $purgeHome '.codex\config.toml')) 'purge removed codex config'
    $purgedDesktop = Get-Content -LiteralPath $purgeDesktopPath -Raw | ConvertFrom-Json
    Assert-Equal @($purgedDesktop.mcpServers.PSObject.Properties).Count 4
    Assert-Equal $purgedDesktop.preferences.theme 'dark'
    Assert-Equal $purgedDesktop.mcpServers.personal.command 'custom.exe'
    Assert-True (Test-Path -LiteralPath (Join-Path $extSkills 'keep.md')) 'purge did not delete through skills junction'

    $redirectedHome = Join-Path $dir 'user-redirected-desktop-only'
    $redirectedDesktop = Join-Path $redirectedHome 'redirected-roaming\Claude\claude_desktop_config.json'
    New-Item -ItemType Directory -Path (Split-Path -Parent $redirectedDesktop) | Out-Null
    [IO.File]::WriteAllText($redirectedDesktop, $desktopJson, (New-Object Text.UTF8Encoding($false)))
    Assert-False (Test-Path (Join-Path $redirectedHome '.ucode')) 'Desktop-only profile has no ug state'
    $env:USERPROFILE = $redirectedHome
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $purgeBodyPath | Out-Null
    Assert-Equal $LASTEXITCODE 0
    $redirectedResult = Get-Content -LiteralPath $redirectedDesktop -Raw | ConvertFrom-Json
    Assert-Equal @($redirectedResult.mcpServers.PSObject.Properties).Count 4
    Assert-Equal $redirectedResult.preferences.theme 'dark'
    Assert-False (Test-Path (Join-Path $redirectedHome 'AppData\Roaming\Claude\claude_desktop_config.json')) 'cleanup never assumes the default roaming path'

    $invalidHome = Join-Path $dir 'user-invalid-desktop'
    $invalidDesktopPath = Join-Path $invalidHome 'redirected-roaming\Claude\claude_desktop_config.json'
    New-Item -ItemType Directory -Path (Split-Path -Parent $invalidDesktopPath), (Join-Path $invalidHome '.codex') | Out-Null
    [IO.File]::WriteAllText($invalidDesktopPath, '{"mcpServers":')
    Set-Content -LiteralPath (Join-Path $invalidHome '.codex\config.toml') -Value 'user'
    $env:USERPROFILE = $invalidHome
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $purgeBodyPath | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) 'invalid Desktop JSON does not fail purge'
    Assert-Equal ([IO.File]::ReadAllText($invalidDesktopPath)) '{"mcpServers":'
    Assert-False (Test-Path -LiteralPath (Join-Path $invalidHome '.codex\config.toml')) 'other purge cleanup continues'

    # Case 3b: linked ancestor directory (.agents) refuses external deletion AND exits 1 so caller retains runtime
    $linkedAncHome = Join-Path $dir 'user-linked-ancestor'
    New-Item -ItemType Directory -Path $linkedAncHome | Out-Null
    $extAgents = Join-Path $dir 'ext-agents'
    New-Item -ItemType Directory -Path (Join-Path $extAgents 'skills') | Out-Null
    Set-Content -LiteralPath (Join-Path $extAgents 'skills\keep.md') -Value 'keep-ancestor'
    $agentsLink = Join-Path $linkedAncHome '.agents'
    & cmd.exe /c mklink /J "`"$agentsLink`"" "`"$extAgents`"" | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) 'agents ancestor junction created'
    $env:USERPROFILE = $linkedAncHome
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $purgeBodyPath | Out-Null
    Assert-True ($LASTEXITCODE -eq 1) 'linked ancestor skip exits 1 so caller retains runtime'
    Assert-True (Test-Path -LiteralPath (Join-Path $extAgents 'skills\keep.md')) 'purge did not delete through linked ancestor .agents'
    Write-Output 'PASS: New-UserCleanupScriptBody executes clean, fail-retention, leaf-junction purge, and linked-ancestor failure cases'
  } finally {
    $env:USERPROFILE = $oldProfile
    $env:PATH = $oldPath
    $env:APPDATA = $oldAppData
    $env:LOCALAPPDATA = $oldLocalAppData
  }
  }

  # End-to-end -DryRun main-flow checks on Windows (read-only; never mutates machine state)
  if ($env:OS -eq 'Windows_NT') {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if ([Environment]::Is64BitProcess -and $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
      $cleanPrefix = Join-Path $env:ProgramData "ug-uninstall-e2e-$([guid]::NewGuid().ToString('N'))"
      New-Item -ItemType Directory -Path $cleanPrefix | Out-Null
      try {
        $hostHasUgState = (Test-Path -LiteralPath (Join-Path $env:ProgramData 'UnityGateway')) -or
          (Test-Path -LiteralPath (Join-Path $env:ProgramW6432 'ClaudeCode\ucode-plugins')) -or
          (Test-Path -LiteralPath (Join-Path $env:ProgramW6432 'UnityGateway\claude-desktop-mdm')) -or
          (Test-Path -LiteralPath (Join-Path $env:SystemRoot 'System32\config\systemprofile\.ucode')) -or
          (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.ucode'))
        if (-not $hostHasUgState) {
          # Unmarked custom prefix on a clean host: dry-run exits 0 without deleting anything
          $outClean = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $UninstallScript -DryRun -Prefix $cleanPrefix 2>&1 | Out-String
          Assert-True ($LASTEXITCODE -eq 0) "clean dry-run exited 0: $outClean"
          Assert-True (Test-Path -LiteralPath $cleanPrefix) 'dry-run did not delete clean prefix'

          # Marked prefix with no ug binary: -SkipRevert dry-run exits 0 and preserves marker
          Set-Content -LiteralPath (Join-Path $cleanPrefix 'provisioned.json') -Value '{}'
          $outSkip = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $UninstallScript -DryRun -SkipRevert -Prefix $cleanPrefix 2>&1 | Out-String
          Assert-True ($LASTEXITCODE -eq 0) "skip-revert dry-run exited 0: $outSkip"
          Assert-True (Test-Path -LiteralPath (Join-Path $cleanPrefix 'provisioned.json')) 'skip-revert dry-run preserved marker'
        }

        # Conflicting -User and -AllUsers throws
        $threwConflict = $false
        try { & $UninstallScript -DryRun -User 'alice' -AllUsers -Prefix $cleanPrefix | Out-Null }
        catch { if ($_.Exception.Message -like '*not both*') { $threwConflict = $true } }
        Assert-True $threwConflict 'conflicting -User and -AllUsers rejected'

        # Unsafe system prefix throws
        $threwPrefix = $false
        try { & $UninstallScript -DryRun -Prefix (Join-Path $env:SystemRoot 'System32') | Out-Null }
        catch { if ($_.Exception.Message -like '*Refusing*') { $threwPrefix = $true } }
        Assert-True $threwPrefix 'unsafe System32 prefix rejected by main entry point'
        Write-Output 'PASS: windows-uninstall.ps1 main-flow dry-run and guard checks'
      } finally {
        if (Test-Path -LiteralPath $cleanPrefix) { Remove-Item -Recurse -Force -LiteralPath $cleanPrefix -ErrorAction SilentlyContinue }
      }
    }
  }
} finally {
  if (Test-Path -LiteralPath $dir) { Remove-Item -Recurse -Force -LiteralPath $dir -ErrorAction SilentlyContinue }
}
$global:LASTEXITCODE = 0
