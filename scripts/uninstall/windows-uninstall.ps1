<#
.SYNOPSIS
Uninstall Unity Gateway as administrator or SYSTEM in 64-bit PowerShell.
.PARAMETER PurgeAgentSettings
Delete the listed agent settings. In Claude Desktop claude_desktop_config.json, remove
only ug's entries and keep the user's own servers and settings. Quit Claude Desktop
before purging and reopen it afterward. Desktop's roaming AppData is resolved in the
selected user's context; dry run cannot inspect other profiles without their cleanup task.
#>
[CmdletBinding()]
param(
  [switch]$DryRun,
  [switch]$PurgeAgentSettings,
  [switch]$SkipRevert,
  [switch]$RemoveMdmTools,
  [string[]]$User,
  [switch]$AllUsers,
  [string]$Prefix = $(if ($env:ProgramW6432) { Join-Path $env:ProgramW6432 'UnityGateway' } else { 'C:\Program Files\UnityGateway' })
)

$ErrorActionPreference = 'Stop'

function Test-AllowedPrefix(
  [string]$CandidatePrefix,
  [string]$ProgramFilesDir = $(if ($env:ProgramW6432) { $env:ProgramW6432 } else { 'C:\Program Files' }),
  [string]$ProgramFilesX86Dir = ${env:ProgramFiles(x86)},
  [string]$SystemRootDir = $env:SystemRoot,
  [string]$ProgramDataDir = $env:ProgramData,
  [string]$UsersRootDir = $(if ($env:SystemDrive) { Join-Path $env:SystemDrive 'Users' } else { 'C:\Users' }),
  [string]$UserProfileDir = $env:USERPROFILE
) {
  if (-not $CandidatePrefix -or -not [IO.Path]::IsPathRooted($CandidatePrefix)) { return $false }
  $full = [IO.Path]::GetFullPath($CandidatePrefix).TrimEnd('\')
  $root = [IO.Path]::GetPathRoot($full).TrimEnd('\')
  if ($full.Equals($root, [StringComparison]::OrdinalIgnoreCase)) { return $false }
  if ($SystemRootDir) {
    $sysFull = [IO.Path]::GetFullPath($SystemRootDir).TrimEnd('\')
    if ($full.Equals($sysFull, [StringComparison]::OrdinalIgnoreCase) -or
        $full.StartsWith($sysFull + '\', [StringComparison]::OrdinalIgnoreCase)) { return $false }
  }
  $protected = @($ProgramFilesDir, $env:ProgramFiles, $ProgramFilesX86Dir, $ProgramDataDir, $UsersRootDir, $UserProfileDir) |
    Where-Object { $_ } | ForEach-Object { [IO.Path]::GetFullPath($_).TrimEnd('\') }
  foreach ($p in $protected) {
    if ($full.Equals($p, [StringComparison]::OrdinalIgnoreCase)) { return $false }
  }
  if ($UsersRootDir) {
    $usersFull = [IO.Path]::GetFullPath($UsersRootDir).TrimEnd('\')
    if ($full.StartsWith($usersFull + '\', [StringComparison]::OrdinalIgnoreCase)) { return $false }
  }
  return $true
}

function Test-ShouldRetainRuntime(
  [bool]$DesktopPolicyCleaned,
  [bool]$Purge,
  [bool]$RetainedMachineState,
  [bool]$RetainedUserState,
  [bool]$SkippedOtherProfile = $false,
  [bool]$RetainedActivePolicyRef = $false
) {
  if (-not $DesktopPolicyCleaned) { return $true }
  if ($SkippedOtherProfile -or $RetainedUserState -or $RetainedActivePolicyRef) { return $true }
  if (-not $Purge -and $RetainedMachineState) { return $true }
  return $false
}

function Test-RuntimeFilesRemoved([string]$CandidatePrefix) {
  $binDir = Join-Path $CandidatePrefix 'bin'
  foreach ($p in @(
    (Join-Path $binDir 'ug.exe'),
    (Join-Path $binDir 'ucode.exe'),
    (Join-Path $CandidatePrefix 'tools'),
    (Join-Path $CandidatePrefix 'python')
  )) {
    if (Test-Path -LiteralPath $p) { return $false }
  }
  return $true
}

function Update-MachinePathValue([string]$RawPath, [string[]]$RemoveDirs) {
  if (-not $RawPath) { return '' }
  $normalized = @($RemoveDirs | Where-Object { $_ } | ForEach-Object { $_.TrimEnd('\').ToLowerInvariant() })
  $kept = @($RawPath -split ';' | Where-Object {
    $entry = $_.TrimEnd('\').ToLowerInvariant()
    $normalized -notcontains $entry
  })
  return ($kept -join ';')
}

function Warn($Message) { $script:warnings++; Write-Warning $Message }
function Failed($Message) { $script:failures++; Warn $Message }

function Has-LinkInPath($Path) {
  $part = $Path
  while ($part) {
    if (Test-Path -LiteralPath $part) {
      try {
        $item = Get-Item -LiteralPath $part -Force -ErrorAction Stop
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { return $true }
      } catch { return $true }
    }
    $parent = Split-Path -Parent $part
    if ($parent -eq $part) { break }
    $part = $parent
  }
  return $false
}

$script:UserSidecarFiles = @(
  '.claude\ucode-settings.json', '.claude.json.ug.lock', '.codex\ucode.config.toml',
  '.copilot\ucode.env', '.copilot\ucode-mcp-config.json', '.gemini\ucode.env'
)
$script:UserStatePaths = @('.ucode') + $script:UserSidecarFiles
$script:UserPurgeFiles = @(
  '.claude\settings.json', '.claude\settings.local.json', '.claude\skills', '.claude.json',
  'AppData\Local\Claude-3p', '.codex\config.toml', '.codex\skills', '.copilot\mcp-config.json',
  '.genie\config.toml',
  '.gemini\config\skills.json', '.gemini\config\mcp_config.json', '.cursor\mcp.json', '.agents\skills'
)

function Has-LinkInAncestors($Path) {
  $parent = Split-Path -Parent $Path
  if (-not $parent -or $parent -eq $Path) { return $false }
  return (Has-LinkInPath $parent)
}

function Test-UserProfileHasUgState([string]$ProfilePath) {
  if (-not $ProfilePath -or -not (Test-Path -LiteralPath $ProfilePath)) { return $false }
  foreach ($name in $script:UserStatePaths) {
    if (Test-Path -LiteralPath (Join-Path $ProfilePath $name)) { return $true }
  }
  $copilotDir = Join-Path $ProfilePath '.copilot'
  if ((Test-Path -LiteralPath $copilotDir) -and @(Get-ChildItem -LiteralPath $copilotDir -Filter 'ug-providers-*.json' -Force -ErrorAction SilentlyContinue).Count) {
    return $true
  }
  return $false
}

function Test-UserProfileHasLocalUgInstall([string]$ProfilePath) {
  if (-not $ProfilePath -or -not (Test-Path -LiteralPath $ProfilePath)) { return $false }
  foreach ($rel in @(
    '.local\bin\ug.exe', '.local\bin\ucode.exe',
    'AppData\Roaming\uv\tools\unity-gateway', 'AppData\Roaming\uv\tools\ucode',
    'AppData\Local\uv\tools\unity-gateway', 'AppData\Local\uv\tools\ucode'
  )) {
    if (Test-Path -LiteralPath (Join-Path $ProfilePath $rel)) { return $true }
  }
  return $false
}

function Test-UserProfileHasPurgeTargets([string]$ProfilePath) {
  if (-not $ProfilePath -or -not (Test-Path -LiteralPath $ProfilePath)) { return $false }
  foreach ($name in $script:UserPurgeFiles) {
    if (Test-Path -LiteralPath (Join-Path $ProfilePath $name)) { return $true }
  }
  foreach ($extDir in @('.vscode\extensions', '.vscode-insiders\extensions')) {
    $p = Join-Path $ProfilePath $extDir
    if ((Test-Path -LiteralPath $p) -and @(Get-ChildItem -LiteralPath $p -Filter 'databricks.unity-gateway-*' -Force -ErrorAction SilentlyContinue).Count) {
      return $true
    }
  }
  return $false
}

function Test-PolicyFileHasUgMarker([string]$Path, [string]$PrefixPath = '') {
  if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return $false }
  # Treat linked or unreadable policy files conservatively as potentially referencing UG so purge does not strip dependencies.
  if ((Has-LinkInPath $Path) -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $true }
  $pattern = 'ucode-plugins|ug-model-catalog|UnityGateway\\+bin\\+ug(\.exe)?([^a-zA-Z0-9_-]|$)|(^|[^a-zA-Z0-9_-])ug(\.exe)?\s+(auth-token|mcp-proxy|claude|codex|copilot|gemini|opencode|kilo|pi)|^# Generated by Unity Gateway'
  if ($PrefixPath) {
    $escapedBin = ([regex]::Escape((Join-Path $PrefixPath 'bin\ug')) -replace '\\\\', '\\+')
    $pattern += "|${escapedBin}(\.exe)?([^a-zA-Z0-9_-]|`$)"
  }
  try {
    return [bool](Select-String -LiteralPath $Path -Pattern $pattern -Quiet -ErrorAction Stop)
  } catch { return $true }
}

function Get-PublishedManagedPaths([string]$AgentsStatePath) {
  $paths = @()
  if (-not $AgentsStatePath -or -not (Test-Path -LiteralPath $AgentsStatePath -PathType Leaf) -or (Has-LinkInPath $AgentsStatePath)) {
    return $paths
  }
  try {
    $doc = Get-Content -Raw -LiteralPath $AgentsStatePath -ErrorAction Stop | ConvertFrom-Json
    if ($doc -and $doc.agents) {
      foreach ($agentProp in $doc.agents.PSObject.Properties) {
        if ($agentProp.Value -and $agentProp.Value.paths) {
          foreach ($p in @($agentProp.Value.paths)) {
            if ($p -is [string] -and $p) { $paths += [IO.Path]::GetFullPath($p) }
          }
        }
      }
    }
  } catch {}
  return $paths
}

# Return true only if UG owns the whole shared policy file (generated header or recorded in agents-state.json).
function Test-PolicyFileFullyOwnedByUg([string]$Path, [string[]]$PublishedPaths) {
  if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf) -or (Has-LinkInPath $Path)) { return $false }
  try {
    $firstLine = Get-Content -LiteralPath $Path -TotalCount 1 -ErrorAction Stop
    if ($firstLine -and $firstLine.StartsWith('# Generated by Unity Gateway')) { return $true }
  } catch {}
  if ($PublishedPaths -and $PublishedPaths.Count) {
    $full = [IO.Path]::GetFullPath($Path)
    foreach ($owned in $PublishedPaths) {
      if ($full.Equals($owned, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
  }
  return $false
}

function Test-HasProvisionedMarker([string]$CandidatePrefix) {
  if (-not $CandidatePrefix) { return $false }
  return ((Test-Path -LiteralPath (Join-Path $CandidatePrefix 'provisioned.json')) -or
          (Test-Path -LiteralPath (Join-Path $CandidatePrefix 'uninstalled-mdm-tools.json')))
}

function Test-HasDeploymentMarker([string]$CandidatePrefix) {
  if (-not $CandidatePrefix -or -not (Test-Path -LiteralPath $CandidatePrefix)) { return $false }
  if (Test-Path -LiteralPath (Join-Path $CandidatePrefix 'provisioned.json')) { return $true }
  # Also recognize a partial/interrupted provisioning where both bin\ug.exe and tools\unity-gateway exist.
  return ((Test-Path -LiteralPath (Join-Path $CandidatePrefix 'bin\ug.exe')) -and
          (Test-Path -LiteralPath (Join-Path $CandidatePrefix 'tools\unity-gateway')))
}

function Test-TrustedWindowsPrincipal([string]$Sid) {
  $trustedSids = @(
    'S-1-5-18',
    'S-1-5-32-544',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
  )
  return ($trustedSids -contains $Sid)
}

function Test-HasWriteRights([int]$Rights) {
  $writeMask = [int](
    [Security.AccessControl.FileSystemRights]::WriteData -bor
    [Security.AccessControl.FileSystemRights]::AppendData -bor
    [Security.AccessControl.FileSystemRights]::WriteAttributes -bor
    [Security.AccessControl.FileSystemRights]::WriteExtendedAttributes -bor
    [Security.AccessControl.FileSystemRights]::Delete -bor
    [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor
    [Security.AccessControl.FileSystemRights]::ChangePermissions -bor
    [Security.AccessControl.FileSystemRights]::TakeOwnership -bor
    0x40000000 -bor  # GENERIC_WRITE
    0x10000000       # GENERIC_ALL
  )
  return [bool]($Rights -band $writeMask)
}

function Test-TrustedElevatedBinary([string]$Path) {
  if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
  if (Has-LinkInPath $Path) { return $false }
  $full = [IO.Path]::GetFullPath($Path)
  $driveRoot = [IO.Path]::GetPathRoot($full).TrimEnd('\')
  $target = $full
  while ($target -and -not $target.TrimEnd('\').Equals($driveRoot, [StringComparison]::OrdinalIgnoreCase)) {
    try {
      $acl = Get-Acl -LiteralPath $target
      $ownerSid = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
      if (-not (Test-TrustedWindowsPrincipal $ownerSid)) { return $false }
      foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        if ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) { continue }
        if (-not (Test-HasWriteRights ([int]$rule.FileSystemRights))) { continue }
        try { $sid = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value }
        catch { return $false }
        if (-not (Test-TrustedWindowsPrincipal $sid)) { return $false }
      }
    } catch { return $false }
    $parent = Split-Path -Parent $target
    if ($parent -eq $target) { break }
    $target = $parent
  }
  return $true
}

function Remove-ItemSafely($Path, [switch]$IsDir) {
  try {
    if ($IsDir) { [IO.Directory]::Delete($Path, $false) }
    else { [IO.File]::Delete($Path) }
    return
  } catch {}
  try {
    $attrs = [IO.File]::GetAttributes($Path)
    if (-not ($attrs -band [IO.FileAttributes]::ReparsePoint) -and ($attrs -band [IO.FileAttributes]::ReadOnly)) {
      [IO.File]::SetAttributes($Path, ($attrs -band (-bnot [IO.FileAttributes]::ReadOnly)))
      if ($IsDir) { [IO.Directory]::Delete($Path, $false) }
      else { [IO.File]::Delete($Path) }
      return
    }
  } catch {}
  Failed "Could not remove $Path."
}

function Remove-TreeSafely($Root) {
  $stack = New-Object 'System.Collections.Generic.Stack[string]'
  $dirs = New-Object 'System.Collections.Generic.Stack[string]'
  $stack.Push($Root)
  while ($stack.Count -gt 0) {
    $current = $stack.Pop()
    try { $attrs = [IO.File]::GetAttributes($current) }
    catch { Failed "Could not inspect ${current}: $_"; continue }
    $isDir = [bool]($attrs -band [IO.FileAttributes]::Directory)
    if ($attrs -band [IO.FileAttributes]::ReparsePoint) {
      Remove-ItemSafely $current -IsDir:$isDir
      continue
    }
    if (-not $isDir) {
      Remove-ItemSafely $current
      continue
    }
    $dirs.Push($current)
    try {
      foreach ($entry in [IO.Directory]::GetFileSystemEntries($current)) { $stack.Push($entry) }
    } catch { Failed "Could not enumerate ${current}: $_" }
  }
  while ($dirs.Count -gt 0) {
    $dir = $dirs.Pop()
    if (Test-Path -LiteralPath $dir) { Remove-ItemSafely $dir -IsDir }
  }
}

function Remove-Owned($Path) {
  if (-not (Test-Path -LiteralPath $Path)) { return }
  # Check ancestors only so Remove-TreeSafely can safely delete leaf junctions (e.g. .claude\skills) without traversing targets.
  if (Has-LinkInAncestors $Path) { Failed "Leaving path with linked ancestor $Path"; return }
  if ($DryRun) { Write-Output "[dry run] Remove $Path"; return }
  Remove-TreeSafely $Path
}

function Remove-Pattern($Directory, $Pattern) {
  if (-not (Test-Path -LiteralPath $Directory)) { return }
  if (Has-LinkInPath $Directory) { Failed "Leaving linked directory $Directory"; return }
  try { $items = @(Get-ChildItem -LiteralPath $Directory -Filter $Pattern -Force -ErrorAction Stop) }
  catch { Failed "Could not enumerate ${Directory}: $_"; return }
  foreach ($item in $items) { Remove-Owned $item.FullName }
}

function Remove-EmptyDirectory($Path) {
  if (-not (Test-Path -LiteralPath $Path) -or (Has-LinkInPath $Path)) { return }
  try { $items = @(Get-ChildItem -LiteralPath $Path -Force -ErrorAction Stop) }
  catch { Failed "Could not inspect ${Path}: $_"; return }
  if (-not $items.Count) { Remove-Owned $Path }
}

function Strip-Profile($Path) {
  if (-not (Test-Path -LiteralPath $Path)) { return }
  if (Has-LinkInPath $Path) { Failed "Leaving linked profile $Path"; return }
  try { $bytes = [IO.File]::ReadAllBytes($Path) }
  catch { Failed "Could not read ${Path}: $_"; return }
  $encoding = $null
  $offset = 0
  if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
    $encoding = New-Object Text.UTF8Encoding($true)
    $offset = 3
  } elseif ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) {
    $encoding = New-Object Text.UnicodeEncoding($false, $true)
    $offset = 2
  } elseif ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFE -and $bytes[1] -eq 0xFF) {
    $encoding = New-Object Text.UnicodeEncoding($true, $true)
    $offset = 2
  } else {
    $strictUtf8 = New-Object Text.UTF8Encoding($false, $true)
    try {
      $text = $strictUtf8.GetString($bytes)
      $encoding = New-Object Text.UTF8Encoding($false)
    } catch {
      try { [Text.Encoding]::RegisterProvider([Text.CodePagesEncodingProvider]::Instance) } catch {}
      $encoding = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage)
      $text = $encoding.GetString($bytes)
    }
  }
  if ($offset -gt 0) { $text = $encoding.GetString($bytes, $offset, $bytes.Length - $offset) }
  $begin = [regex]::Matches($text, '(?m)^# BEGIN unity-gateway[^\r\n]*\r?$').Count
  $end = [regex]::Matches($text, '(?m)^# END unity-gateway\r?$').Count
  $pattern = '(?ms)^# BEGIN unity-gateway[^\r\n]*\r?\n.*?^# END unity-gateway\r?\n?'
  $blockCount = [regex]::Matches($text, $pattern).Count
  if ($begin -ne $end -or $begin -ne $blockCount) { Failed "Malformed markers in $Path; left unchanged."; return }
  if ($blockCount) {
    if ($DryRun) { Write-Output "[dry run] Strip unity-gateway block from $Path" }
    else {
      try { [IO.File]::WriteAllText($Path, [regex]::Replace($text, $pattern, ''), $encoding) }
      catch { Failed "Could not update ${Path}: $_" }
    }
  }
}

# Returns 'Cleaned' (owned or absent; caller may remove helpers), 'Foreign' (leave Desktop files untouched without blocking ug uninstall), or 'Failed' (error; retain runtime).
function Remove-DesktopMdmPolicy(
  $DesktopMdmRoot,
  $OrgPluginPath,
  [Microsoft.Win32.RegistryHive]$RegistryHive = [Microsoft.Win32.RegistryHive]::LocalMachine,
  [string]$PolicySubKey = 'SOFTWARE\Policies\Claude',
  [string]$PrefixPath = ''
) {
  $ownershipPath = Join-Path $DesktopMdmRoot 'ownership.json'
  if (-not (Test-Path -LiteralPath $ownershipPath)) {
    # Check if Desktop registry policy still invokes an interpreter/helper inside our prefix even without ownership.json.
    $refBase = [Microsoft.Win32.RegistryKey]::OpenBaseKey($RegistryHive, [Microsoft.Win32.RegistryView]::Registry64)
    try {
      $refKey = $refBase.OpenSubKey($PolicySubKey, $false)
      if ($refKey) {
        try {
          foreach ($helperValName in @('inferenceCredentialHelper', 'otlpHeadersHelper')) {
            $hv = $refKey.GetValue($helperValName, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
            if ($hv -is [string] -and $hv) {
              $refsPrefix = ($hv -match 'UnityGateway\\(python|tools|bin|claude-desktop-mdm)') -or
                ($PrefixPath -and $hv.IndexOf($PrefixPath, [StringComparison]::OrdinalIgnoreCase) -ge 0)
              if ($refsPrefix) {
                Failed "Desktop policy $PolicySubKey\$helperValName references Unity Gateway runtime ($hv) without ownership.json; retaining runtime."
                return 'Failed'
              }
            }
          }
        } finally { $refKey.Dispose() }
      }
    } catch {
      Failed "Could not inspect Desktop policy registry at ${PolicySubKey}: $_"
      return 'Failed'
    } finally { $refBase.Dispose() }
    # Only treat as a foreign UG Desktop install if actual UG Desktop artifacts exist without ownership.json,
    # not when unrelated admin files sit in claude-desktop-mdm after an earlier clean uninstall.
    $hasUnownedDesktopArtifacts = ($OrgPluginPath -and (Test-Path -LiteralPath $OrgPluginPath)) -or
      (Test-Path -LiteralPath (Join-Path $DesktopMdmRoot 'runtime.py')) -or
      (Test-Path -LiteralPath (Join-Path $DesktopMdmRoot 'otel-headers.cmd'))
    if ($hasUnownedDesktopArtifacts) {
      Warn "Existing Desktop runtime/plugin has no UG ownership record at $ownershipPath; leaving foreign Desktop files intact."
      return 'Foreign'
    }
    return 'Cleaned'
  }
  if (Has-LinkInPath $ownershipPath) { Failed "Leaving linked Desktop ownership record $ownershipPath"; return 'Failed' }
  $policyNames = @(
    'inferenceProvider', 'inferenceGatewayBaseUrl', 'inferenceGatewayAuthScheme',
    'inferenceCredentialKind', 'inferenceCredentialHelper', 'inferenceCredentialHelperArgs',
    'inferenceCredentialHelperTtlSec', 'inferenceCredentialHelperTimeoutSec',
    'inferenceCredentialHelperSilentRefreshEnabled', 'modelDiscoveryEnabled', 'toolSearchEnabled',
    'inferenceModels', 'inferenceCustomHeaders', 'claudeAiImport', 'managedMcpServers',
    'otlpEndpoint', 'otlpProtocol', 'otlpHeadersHelper', 'otlpTracesEnabled'
  )
  try { $state = Get-Content -Raw -LiteralPath $ownershipPath | ConvertFrom-Json }
  catch { Failed "Invalid Desktop ownership record ${ownershipPath}: $_"; return 'Failed' }
  if ($state.version -ne 1) { Failed "Unsupported Desktop ownership record version in $ownershipPath"; return 'Failed' }
  $recorded = @{}
  foreach ($field in @('registry', 'pending_registry')) {
    $propObj = $state.PSObject.Properties[$field]
    if (-not $propObj -or -not ($propObj.Value -is [PSCustomObject])) {
      Failed "Missing or invalid '$field' section in $ownershipPath"
      return 'Failed'
    }
    $section = $propObj.Value
    foreach ($prop in $section.PSObject.Properties) {
      if ($policyNames -notcontains $prop.Name) { Failed "Unexpected Desktop policy key $($prop.Name) in $ownershipPath"; return 'Failed' }
      $val = @($prop.Value)
      $kindIsString = ($val.Count -eq 2) -and ($val[1] -is [int] -or $val[1] -is [long] -or $val[1] -is [double]) -and ($val[1] -eq 1)
      if ($val.Count -ne 2 -or -not ($val[0] -is [string]) -or -not $kindIsString) {
        Failed "Invalid Desktop policy value for $($prop.Name) in $ownershipPath"; return 'Failed'
      }
      if (-not $recorded.ContainsKey($prop.Name)) { $recorded[$prop.Name] = @() }
      $recorded[$prop.Name] += $val[0]
    }
  }
  $baseKey = [Microsoft.Win32.RegistryKey]::OpenBaseKey($RegistryHive, [Microsoft.Win32.RegistryView]::Registry64)
  try {
    $policyKey = $baseKey.OpenSubKey($PolicySubKey, (-not $DryRun))
    if (-not $policyKey) { return 'Cleaned' }
    try {
      $toDelete = @()
      $allOk = $true
      foreach ($name in $recorded.Keys) {
        $current = $policyKey.GetValue($name, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        if ($null -eq $current) { continue }
        $kind = $policyKey.GetValueKind($name)
        if ($kind -eq [Microsoft.Win32.RegistryValueKind]::String -and ($recorded[$name] -ccontains [string]$current)) {
          $toDelete += $name
        } else {
          Warn "Desktop policy $PolicySubKey\$name changed outside UG; leaving it and Desktop MDM ownership record intact."
          $allOk = $false
        }
      }
      if (-not $allOk) { return 'Failed' }
      foreach ($name in $toDelete) {
        if ($DryRun) { Write-Host "[dry run] Delete $PolicySubKey\$name" }
        else { $policyKey.DeleteValue($name, $false) }
      }
      return 'Cleaned'
    } finally { $policyKey.Dispose() }
  } catch {
    Failed "Could not clean Desktop policy registry values: $_"
    return 'Failed'
  } finally { $baseKey.Dispose() }
}

function Remove-UgClaudeDesktopMcp {
  param([string]$AppDataPath, [string]$UserHome, [switch]$Preview)
  if (-not $AppDataPath) { Write-Warning 'Cannot resolve roaming AppData for Desktop cleanup.' -WarningAction Continue; return }
  $path = Join-Path $AppDataPath 'Claude\claude_desktop_config.json'
  if (-not (Test-Path -LiteralPath $path)) { return }
  $temporary = $null
  $lock = $null
  try {
    if (-not $Preview) {
      $lockPath = Join-Path $UserHome '.ucode\claude-desktop-mcp.lock'
      [IO.Directory]::CreateDirectory((Split-Path -Parent $lockPath)) | Out-Null
      $lock = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
      $clock = [Diagnostics.Stopwatch]::StartNew()
      while ($true) {
        try { $lock.Lock(0, 1); break }
        catch [IO.IOException] {
          if ($clock.Elapsed.TotalSeconds -ge 5) { throw 'Timed out waiting for ug Desktop MCP lock' }
          Start-Sleep -Milliseconds 50
        }
      }
    }
    $ancestor = $path
    while ($ancestor) {
      if ([IO.File]::GetAttributes($ancestor) -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked configuration path' }
      $parent = Split-Path -Parent $ancestor
      if ($parent -eq $ancestor) { break }
      $ancestor = $parent
    }
    $original = [IO.File]::ReadAllBytes($path)
    $source = (New-Object System.Text.UTF8Encoding($false, $true)).GetString($original)
    if ($source.Length -gt 0 -and $source[0] -eq [char]0xfeff) { $source = $source.Substring(1) }
    if (-not $source.TrimStart().StartsWith('{')) { throw 'The configuration must be a JSON object' }
    $config = ConvertFrom-Json -InputObject $source -ErrorAction Stop
    if ($config -isnot [pscustomobject]) { throw 'The configuration must be a JSON object' }
    $values = New-Object System.Collections.Stack
    $values.Push($config)
    while ($values.Count) {
      $value = $values.Pop()
      if (($value -is [double] -or $value -is [single]) -and ([double]::IsNaN($value) -or [double]::IsInfinity($value))) { throw 'Non-finite JSON value' }
      if ($value -is [pscustomobject]) {
        foreach ($property in $value.PSObject.Properties) { $values.Push($property.Value) }
      } elseif ($value -is [array]) {
        foreach ($item in $value) { $values.Push($item) }
      }
    }
    if ($config.PSObject.Properties.Name -cnotcontains 'mcpServers') { return }
    $servers = $config.mcpServers
    if ($servers -isnot [pscustomobject]) { throw 'mcpServers must be a JSON object' }
    $owned = @()
    foreach ($property in @($servers.PSObject.Properties)) {
      $entry = $property.Value
      if ($entry -is [pscustomobject] -and $entry.PSObject.Properties.Name -ccontains 'command' -and
          $entry.PSObject.Properties.Name -ccontains 'args' -and $entry.command -is [string] -and
          $entry.args -is [array] -and $entry.args.Count -gt 0 -and $entry.args[0] -ceq 'mcp-proxy' -and
          [IO.Path]::GetFileName($entry.command) -match '^(ug|ucode)(\.(exe|cmd|bat))?$') {
        $owned += $property.Name
      }
    }
    if (-not $owned.Count) { return }
    Write-Output 'Quit Claude Desktop before editing its MCP configuration; reopen it after the change.'
    if ($Preview) { Write-Output "[dry run] Would remove ug MCP entries from ${path}: $($owned -join ', ')"; return }
    foreach ($name in $owned) { $servers.PSObject.Properties.Remove($name) }
    $json = ConvertTo-Json -InputObject $config -Depth 32 -WarningAction Stop
    # PowerShell 5.1 silently stringifies deeper values; never truncate unrelated settings.
    if ($json -cne (ConvertTo-Json -InputObject $config -Depth 100 -WarningAction Stop)) { throw 'Configuration exceeds supported JSON depth' }
    $temporary = Join-Path (Split-Path -Parent $path) ([IO.Path]::GetRandomFileName())
    [IO.File]::WriteAllText($temporary, $json, (New-Object System.Text.UTF8Encoding $false))
    if (([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) -or
        [Convert]::ToBase64String([IO.File]::ReadAllBytes($path)) -cne [Convert]::ToBase64String($original)) {
      throw 'Configuration changed during cleanup; quit Claude Desktop and retry'
    }
    [IO.File]::Replace($temporary, $path, $null)
  } catch {
    Write-Warning "Could not clean Claude Desktop configuration at ${path}: $_" -WarningAction Continue
  } finally {
    if ($temporary -and [IO.File]::Exists($temporary)) {
      try { [IO.File]::Delete($temporary) }
      catch { Write-Warning "Could not remove temporary Desktop configuration ${temporary}: $_" -WarningAction Continue }
    }
    if ($lock) { $lock.Dispose() }
  }
}

function New-UserCleanupScriptBody(
  [string]$UgPath,
  [switch]$Purge,
  [switch]$SkipUserRevert,
  [switch]$UserUvOnly
) {
  if ($UserUvOnly) {
    return @"
`$ErrorActionPreference = 'Continue'
`$uv = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (`$uv) {
  `$env:UV_TOOL_DIR = `$null; `$env:UV_TOOL_BIN_DIR = `$null; `$env:UV_PYTHON_INSTALL_DIR = `$null
  `$installed = @(& `$uv.Source tool list 2>`$null)
  foreach (`$pkg in @('unity-gateway', 'ucode')) {
    if (`$installed | Where-Object { `$_ -match "^`$([regex]::Escape(`$pkg))\s" }) {
      & `$uv.Source tool uninstall `$pkg 2>`$null | Out-Null
      if (`$LASTEXITCODE -ne 0) { exit 1 }
    }
  }
}
exit 0
"@
  }
  $escapedUg = if ($UgPath) { $UgPath.Replace("'", "''") } else { '' }
  $purgeFlag = if ($Purge) { '$true' } else { '$false' }
  $skipFlag = if ($SkipUserRevert) { '$true' } else { '$false' }
  $sidecarLiteral = ($script:UserSidecarFiles | ForEach-Object { "'$_'" }) -join ', '
  $stateLiteral = ($script:UserStatePaths | ForEach-Object { "'$_'" }) -join ', '
  $purgeLiteral = ($script:UserPurgeFiles | ForEach-Object { "'$_'" }) -join ', '
  $desktopMcpCleanup = ${function:Remove-UgClaudeDesktopMcp}.ToString()
  return @"
`$ErrorActionPreference = 'Continue'
`$deleteFailures = 0
function Remove-UgClaudeDesktopMcp {
$desktopMcpCleanup
}
function Remove-UserPathSafely([string]`$Target) {
  if (-not (Test-Path -LiteralPath `$Target)) { return }
  # Never delete through a linked ancestor directory (e.g. a symlinked .claude folder); count skip as failure.
  `$anc = Split-Path -Parent `$Target
  while (`$anc) {
    if (Test-Path -LiteralPath `$anc) {
      try {
        if ([IO.File]::GetAttributes(`$anc) -band [IO.FileAttributes]::ReparsePoint) { `$script:deleteFailures++; return }
      } catch { `$script:deleteFailures++; return }
    }
    `$p = Split-Path -Parent `$anc
    if (`$p -eq `$anc) { break }
    `$anc = `$p
  }
  `$stack = New-Object 'System.Collections.Generic.Stack[string]'
  `$dirs = New-Object 'System.Collections.Generic.Stack[string]'
  `$stack.Push(`$Target)
  while (`$stack.Count -gt 0) {
    `$cur = `$stack.Pop()
    try { `$a = [IO.File]::GetAttributes(`$cur) } catch { `$script:deleteFailures++; continue }
    `$isDir = [bool](`$a -band [IO.FileAttributes]::Directory)
    if (`$a -band [IO.FileAttributes]::ReparsePoint) {
      try { if (`$isDir) { [IO.Directory]::Delete(`$cur, `$false) } else { [IO.File]::Delete(`$cur) } } catch { `$script:deleteFailures++ }
      continue
    }
    if (-not `$isDir) {
      try { [IO.File]::Delete(`$cur) } catch {
        try {
          if (`$a -band [IO.FileAttributes]::ReadOnly) { [IO.File]::SetAttributes(`$cur, (`$a -band (-bnot [IO.FileAttributes]::ReadOnly))) }
          [IO.File]::Delete(`$cur)
        } catch { `$script:deleteFailures++ }
      }
      continue
    }
    `$dirs.Push(`$cur)
    try { foreach (`$e in [IO.Directory]::GetFileSystemEntries(`$cur)) { `$stack.Push(`$e) } } catch { `$script:deleteFailures++ }
  }
  while (`$dirs.Count -gt 0) {
    `$d = `$dirs.Pop()
    if (Test-Path -LiteralPath `$d) { try { [IO.Directory]::Delete(`$d, `$false) } catch { `$script:deleteFailures++ } }
  }
  if (Test-Path -LiteralPath `$Target) { `$script:deleteFailures++ }
}
`$ug = '$escapedUg'
`$purge = $purgeFlag
`$skip = $skipFlag
`$userHasState = `$false
foreach (`$p in @($stateLiteral)) {
  if (Test-Path -LiteralPath (Join-Path `$env:USERPROFILE `$p)) { `$userHasState = `$true; break }
}
`$revertOk = `$false
if (-not `$skip) {
  if (-not `$ug -or -not (Test-Path -LiteralPath `$ug)) {
    `$cmd = Get-Command ug.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (`$cmd) { `$ug = `$cmd.Source }
  }
  if (`$ug -and (Test-Path -LiteralPath `$ug)) {
    `$prevSkip = `$env:UG_SKIP_OS_SETTINGS
    try {
      `$env:UG_SKIP_OS_SETTINGS = '1'
      `$null | & `$ug revert
      if (`$LASTEXITCODE -eq 0 -or -not `$userHasState) { `$revertOk = `$true }
    } finally { `$env:UG_SKIP_OS_SETTINGS = `$prevSkip }
  } elseif (-not `$userHasState) {
    `$revertOk = `$true
  }
}
if (`$purge) { Remove-UgClaudeDesktopMcp ([Environment]::GetFolderPath('ApplicationData')) `$env:USERPROFILE }
if (`$revertOk -or `$purge) {
  Remove-UserPathSafely (Join-Path `$env:USERPROFILE '.ucode')
  foreach (`$name in @($sidecarLiteral)) {
    Remove-UserPathSafely (Join-Path `$env:USERPROFILE `$name)
  }
  `$copilotDir = Join-Path `$env:USERPROFILE '.copilot'
  if (Test-Path -LiteralPath `$copilotDir) {
    foreach (`$f in @(Get-ChildItem -LiteralPath `$copilotDir -Filter 'ug-providers-*.json' -Force -ErrorAction SilentlyContinue)) {
      Remove-UserPathSafely `$f.FullName
    }
  }
}
if (`$purge) {
  `$code = Get-Command code.cmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if (`$code) { & `$code.Source --uninstall-extension databricks.unity-gateway 2>`$null | Out-Null }
  foreach (`$name in @($purgeLiteral)) {
    Remove-UserPathSafely (Join-Path `$env:USERPROFILE `$name)
  }
  foreach (`$extDir in @('.vscode\extensions', '.vscode-insiders\extensions')) {
    `$extPath = Join-Path `$env:USERPROFILE `$extDir
    if (Test-Path -LiteralPath `$extPath) {
      foreach (`$e in @(Get-ChildItem -LiteralPath `$extPath -Filter 'databricks.unity-gateway-*' -Force -ErrorAction SilentlyContinue)) {
        Remove-UserPathSafely `$e.FullName
      }
    }
  }
}
if (`$revertOk -or `$purge) {
  `$uv = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if (`$uv) {
    `$env:UV_TOOL_DIR = `$null; `$env:UV_TOOL_BIN_DIR = `$null; `$env:UV_PYTHON_INSTALL_DIR = `$null
    `$installed = @(& `$uv.Source tool list 2>`$null)
    foreach (`$pkg in @('unity-gateway', 'ucode')) {
      if (`$installed | Where-Object { `$_ -match "^`$([regex]::Escape(`$pkg))\s" }) {
        & `$uv.Source tool uninstall `$pkg 2>`$null | Out-Null
        if (`$LASTEXITCODE -ne 0) { `$script:deleteFailures++ }
      }
    }
  }
}
if (`$deleteFailures -gt 0) { exit 1 }
if (`$revertOk -or `$purge -or `$skip) { exit 0 }
exit 1
"@
}

function Invoke-UserContextCleanup(
  [string]$Sid,
  [string]$UserHome,
  [string]$UgPath,
  [ValidateSet('Interactive', 'S4U')][string]$LogonType = 'Interactive',
  [switch]$Purge,
  [switch]$SkipUserRevert,
  [switch]$UserUvOnly
) {
  if ($Purge -and -not $UserUvOnly) { Write-Host 'Quit Claude Desktop before editing its MCP configuration; reopen it after the change.' }
  if ($DryRun) {
    Write-Host "[dry run] Run per-user revert and cleanup under limited user token ($LogonType) for $UserHome ($Sid)"
    if ($Purge -and -not $UserUvOnly) {
      Write-Host 'Quit Claude Desktop before editing. Desktop MCP preview is unavailable without running in the selected user context to resolve roaming AppData; no Desktop file was inspected.'
    }
    return $true
  }
  $taskName = "UnityGateway-UserCleanup-$([guid]::NewGuid().ToString('N'))"
  $scriptPath = Join-Path $env:SystemRoot "Temp\$taskName.ps1"
  $body = New-UserCleanupScriptBody -UgPath $UgPath -Purge:$Purge -SkipUserRevert:$SkipUserRevert -UserUvOnly:$UserUvOnly
  try {
    [IO.File]::WriteAllText($scriptPath, $body, (New-Object Text.UTF8Encoding($false)))
    $icaclsExe = Join-Path $env:SystemRoot 'System32\icacls.exe'
    $powershellExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $oldAction = $ErrorActionPreference
    try {
      $ErrorActionPreference = 'Continue'
      & $icaclsExe $scriptPath /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' '*S-1-5-32-545:RX' 2>$null | Out-Null
      if ($LASTEXITCODE -ne 0) {
        Warn "Could not secure temporary cleanup script $scriptPath (icacls exited $LASTEXITCODE); aborting user-context cleanup."
        return $false
      }
    } finally { $ErrorActionPreference = $oldAction }
    $action = New-ScheduledTaskAction -Execute $powershellExe -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$scriptPath`""
    $principal = New-ScheduledTaskPrincipal -UserId $Sid -LogonType $LogonType -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 3)
    Register-ScheduledTask -TaskName $taskName -Action $action -Principal $principal -Settings $settings -Force | Out-Null
    $startedAt = (Get-Date).AddSeconds(-2)
    $startDeadline = (Get-Date).AddSeconds(15)
    Start-ScheduledTask -TaskName $taskName
    $deadline = (Get-Date).AddSeconds(190)
    do {
      Start-Sleep -Milliseconds 500
      $state = (Get-ScheduledTask -TaskName $taskName).State
      $info = Get-ScheduledTaskInfo -TaskName $taskName
      $hasCompleted = ($info.LastRunTime -ge $startedAt) -and ($info.LastTaskResult -ne 267011) -and ($info.LastTaskResult -ne 267009)
      if ($state -eq 'Ready' -and $info.LastTaskResult -eq 267011 -and $info.LastRunTime -lt $startedAt -and (Get-Date) -ge $startDeadline) {
        Warn "Per-user cleanup task ($LogonType) for $UserHome did not start within 15s (lastResult=267011)."
        return $false
      }
    } while (($state -in 'Running', 'Queued' -or -not $hasCompleted) -and (Get-Date) -lt $deadline)
    if ($state -in 'Running', 'Queued' -or -not $hasCompleted) {
      Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
      Warn "Timed out waiting for per-user cleanup in $UserHome (state=$state, lastResult=$($info.LastTaskResult))."
      return $false
    }
    $result = $info.LastTaskResult
    if ($result -ne 0) {
      Warn "Per-user cleanup task for $UserHome exited with code $result."
      return $false
    }
    return $true
  } catch {
    Warn "Could not run per-user cleanup under user context ($LogonType) for ${UserHome}: $_"
    return $false
  } finally {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $scriptPath) { Remove-Item -LiteralPath $scriptPath -Force -ErrorAction SilentlyContinue }
  }
}

function Invoke-UserUvUninstall($UvPath) {
  $oldTool = $env:UV_TOOL_DIR; $oldBin = $env:UV_TOOL_BIN_DIR; $oldPython = $env:UV_PYTHON_INSTALL_DIR; $oldAction = $ErrorActionPreference
  try {
    $ErrorActionPreference = 'Continue'
    $env:UV_TOOL_DIR = $null; $env:UV_TOOL_BIN_DIR = $null; $env:UV_PYTHON_INSTALL_DIR = $null
    $installed = @(& $UvPath tool list 2>$null)
    foreach ($package in @('unity-gateway', 'ucode')) {
      if ($installed | Where-Object { $_ -match "^$([regex]::Escape($package))\s" }) {
        if ($DryRun) { Write-Output "[dry run] Uninstall $package from current user uv tools" }
        else {
          & $UvPath tool uninstall $package
          if ($LASTEXITCODE -ne 0) { Failed "User uv could not uninstall $package." }
        }
      }
    }
  } finally {
    $env:UV_TOOL_DIR = $oldTool; $env:UV_TOOL_BIN_DIR = $oldBin; $env:UV_PYTHON_INSTALL_DIR = $oldPython
    $ErrorActionPreference = $oldAction
  }
}

if (-not [Environment]::Is64BitProcess) { throw 'Run this script in 64-bit PowerShell.' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -and
    $identity.User.Value -ne 'S-1-5-18') { throw 'Run this script as administrator or SYSTEM.' }
if ($AllUsers -and $User) { throw 'Use -User or -AllUsers, not both.' }
if (-not (Test-AllowedPrefix $Prefix)) { throw "Refusing to use invalid or shared system directory as Prefix: $Prefix" }
$Prefix = [IO.Path]::GetFullPath($Prefix).TrimEnd('\')
$programFiles = if ($env:ProgramW6432) { $env:ProgramW6432 } else { 'C:\Program Files' }
$bin = Join-Path $Prefix 'bin'
$node = Join-Path $Prefix 'node'
$npm = Join-Path $Prefix 'npm'
# Windows Desktop MDM always uses Program Files\UnityGateway\claude-desktop-mdm regardless of -Prefix.
$desktopMdmRoot = Join-Path $programFiles 'UnityGateway\claude-desktop-mdm'
$desktopOrgPlugin = Join-Path $programFiles 'Claude\org-plugins\ug'
$warnings = 0
$failures = 0

$hasPrefixMarker = Test-HasDeploymentMarker $Prefix
$hasProvisionedMarker = Test-HasProvisionedMarker $Prefix

$profileRecords = @(Get-CimInstance Win32_UserProfile | Where-Object {
  -not $_.Special -and $_.LocalPath -and (Test-Path -LiteralPath $_.LocalPath) -and
  (Split-Path -Leaf $_.LocalPath) -notin @('Public', 'Default', 'Default User', 'All Users')
})
$activeInteractiveSids = @()
if ($identity.User.Value -eq 'S-1-5-18') {
  foreach ($process in @(Get-CimInstance Win32_Process -Filter "Name = 'explorer.exe'")) {
    try {
      $owner = Invoke-CimMethod -InputObject $process -MethodName GetOwner
      if ($owner.User) { $activeInteractiveSids += (New-Object Security.Principal.NTAccount($owner.Domain, $owner.User)).Translate([Security.Principal.SecurityIdentifier]).Value }
    } catch { Warn "Could not resolve an interactive user: $_" }
  }
  $activeInteractiveSids = @($activeInteractiveSids | Select-Object -Unique)
}
$requestedSids = @()
if ($User) {
  foreach ($name in $User) {
    try { $requestedSids += (New-Object Security.Principal.NTAccount($name)).Translate([Security.Principal.SecurityIdentifier]).Value }
    catch { Failed "Cannot resolve user $name." }
  }
} elseif (-not $AllUsers) {
  if ($identity.User.Value -ne 'S-1-5-18') { $requestedSids += $identity.User.Value }
  else { $AllUsers = $true }
}
$selected = @($profileRecords | Where-Object {
  if ($AllUsers) { $true }
  else { $_.SID -in $requestedSids }
})
foreach ($sid in @($requestedSids | Select-Object -Unique)) {
  if (-not ($selected | Where-Object { $_.SID -eq $sid })) { Failed "No local profile found for $sid." }
}
if (-not $selected.Count) { Warn 'No target users found; specify -User or -AllUsers to clean profiles.' }

$ugProgramData = Join-Path $env:ProgramData 'UnityGateway'
$publishedManagedPaths = Get-PublishedManagedPaths (Join-Path $ugProgramData 'agents-state.json')
$claudePlugins = Join-Path $programFiles 'ClaudeCode\ucode-plugins'
$systemUcode = Join-Path $env:SystemRoot 'System32\config\systemprofile\.ucode'
$sharedManagedFiles = @(
  (Join-Path $programFiles 'ClaudeCode\managed-settings.json'),
  (Join-Path $env:ProgramData 'OpenAI\Codex\requirements.toml'),
  (Join-Path $env:ProgramData 'OpenAI\Codex\config.toml'),
  (Join-Path $env:ProgramData 'OpenAI\Codex\managed_config.toml'),
  (Join-Path $env:ProgramData 'kilo\kilo.json')
)
$hasMachineState = $hasPrefixMarker
foreach ($checkPath in @(
  (Join-Path $ugProgramData 'managed-settings.json'),
  (Join-Path $ugProgramData 'agents-state.json'),
  $claudePlugins,
  (Join-Path $desktopMdmRoot 'ownership.json'),
  (Join-Path $desktopMdmRoot 'runtime.py'),
  (Join-Path $desktopMdmRoot 'otel-headers.cmd'),
  $systemUcode
)) {
  if (Test-Path -LiteralPath $checkPath) { $hasMachineState = $true; break }
}
if (-not $hasMachineState) {
  foreach ($sharedPath in $sharedManagedFiles) {
    if (Test-PolicyFileHasUgMarker $sharedPath $Prefix) { $hasMachineState = $true; break }
  }
}
$hasElevatedUserState = $false
foreach ($userProfile in $selected) {
  if ($userProfile.SID -ne $identity.User.Value) { continue }
  foreach ($name in $script:UserStatePaths) {
    if (Test-Path -LiteralPath (Join-Path $userProfile.LocalPath $name)) { $hasElevatedUserState = $true; break }
  }
}

$fallback = $false
$useLimitedSelfCleanup = $false
$ug = Join-Path $bin 'ug.exe'
if (-not (Test-TrustedElevatedBinary $ug)) {
  $ug = $null
  if ($identity.User.Value -ne 'S-1-5-18') {
    $cmd = Get-Command ug.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) {
      if (Test-TrustedElevatedBinary $cmd.Source) { $ug = $cmd.Source }
      else {
        # User-owned local uv install: delegate user revert and uv uninstall to a Limited-token task as the invoking user.
        $useLimitedSelfCleanup = $true
      }
    }
  }
}
if ($SkipRevert) { Warn 'Revert skipped; shared agent settings may still reference ug.' }
elseif ($DryRun) {
  if ($ug) {
    Write-Output "[dry run] Run ug revert elevated ($ug)"
  } elseif ($useLimitedSelfCleanup -and -not $hasMachineState) {
    Write-Output '[dry run] Delegate user-owned local ug revert and uv uninstall to a Limited-token user task.'
  } elseif (-not $hasMachineState -and -not $hasElevatedUserState) {
    Write-Output '[dry run] No trusted ug or remaining UG state found; already uninstalled.'
  } else {
    Write-Output '[dry run] Trusted ug not found; ownership-aware fallback preserves shared managed settings and retains recovery state.'
    $fallback = $true
  }
} elseif (-not $ug) {
  if ($useLimitedSelfCleanup -and -not $hasMachineState) {
    Write-Output 'Using Limited-token user task for local user-owned ug installation.'
  } elseif (-not $hasMachineState -and -not $hasElevatedUserState) {
    Write-Output 'Unity Gateway is not installed and no remaining UG state was found.'
  } else {
    if ($PurgeAgentSettings) { Warn 'Trusted ug not found; continuing with -PurgeAgentSettings.' }
    else { Failed 'Trusted ug not found; using ownership-aware fallback.' }
    $fallback = $true
  }
} else {
  # Restrict PATH to trusted directories when running ug revert elevated so user-writable CLIs cannot be resolved elevated.
  $previous = $env:UG_SKIP_OS_SETTINGS
  $previousPath = $env:PATH
  try {
    $env:UG_SKIP_OS_SETTINGS = $null
    $env:PATH = "$bin;$env:SystemRoot\System32;$env:SystemRoot"
    $null | & $ug revert
    if ($LASTEXITCODE -ne 0) {
      if ($PurgeAgentSettings) { Warn "ug revert failed ($LASTEXITCODE); continuing with -PurgeAgentSettings." }
      else { Failed "ug revert failed ($LASTEXITCODE); using ownership-aware fallback." }
      $fallback = $true
    } else {
      $residualPolicy = Test-Path -LiteralPath (Join-Path $ugProgramData 'agents-state.json')
      if (-not $residualPolicy) {
        foreach ($sharedPath in $sharedManagedFiles) {
          if (Test-PolicyFileHasUgMarker $sharedPath $Prefix) { $residualPolicy = $true; break }
        }
      }
      if ($residualPolicy) {
        if ($PurgeAgentSettings) { Warn "ug revert exited 0 but UG policy references or $ugProgramData\agents-state.json still remain; running purge sweep." }
        else { Failed "ug revert exited 0 but UG policy references or $ugProgramData\agents-state.json still remain; retaining recovery state and runtime." }
        $fallback = $true
      }
    }
  } catch {
    if ($PurgeAgentSettings) { Warn "ug revert failed: $_; continuing with -PurgeAgentSettings." }
    else { Failed "ug revert failed: $_; using ownership-aware fallback." }
    $fallback = $true
  } finally {
    $env:UG_SKIP_OS_SETTINGS = $previous
    $env:PATH = $previousPath
  }
}
$elevatedRevertOk = (-not $SkipRevert) -and (-not $fallback)

# GitHub Copilot's device managed settings, where `ug configure` points copilotInferenceUrl at the user's
# background service. Every Copilot client on the device sends its built-in model turns there, so the key must
# go before the service does. Only a URL ug wrote for the user's seat relay (on the user's port) is removed.
function Remove-UgCopilotInferenceUrl([string]$ProfilePath) {
  if (-not $ProfilePath -or -not $ProgramFilesDir) { return }
  $copilotManagedSettings = Join-Path $ProgramFilesDir 'GitHubCopilot\managed-settings.json'
  $config = Join-Path $ProfilePath '.ucode\background-service.json'
  # An earlier ug named it login-service.json.
  if (-not (Test-Path -LiteralPath $config)) { $config = Join-Path $ProfilePath '.ucode\login-service.json' }
  if (-not (Test-Path -LiteralPath $copilotManagedSettings -PathType Leaf)) { return }
  if (-not (Test-Path -LiteralPath $config -PathType Leaf)) { return }
  try {
    $settings = Get-Content -LiteralPath $copilotManagedSettings -Raw | ConvertFrom-Json
    $service = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
    $port = [int]$service.port
    $expected = @()
    if ($service.listeners.'copilot-seat-relay') { $expected += "http://127.0.0.1:$port/copilot-seat-relay" }
    foreach ($name in @('copilot-seat-relay', 'copilot-app-relay')) {
      $relayArgs = $service.listeners.$name.args
      foreach ($key in @('legacy_secret', 'secret')) {
        if ($relayArgs -and $relayArgs.$key) { $expected += "http://127.0.0.1:$port/$($relayArgs.$key)" }
      }
    }
  } catch { return }
  if (-not $expected -or $expected -notcontains $settings.copilotInferenceUrl) { return }
  if ($DryRun) { Write-Output "[dry run] Remove ug's copilotInferenceUrl from $copilotManagedSettings"; return }
  try {
    $settings.PSObject.Properties.Remove('copilotInferenceUrl')
    if (@($settings.PSObject.Properties).Count -eq 0) { Remove-Item -LiteralPath $copilotManagedSettings -Force }
    else { $settings | ConvertTo-Json -Depth 32 | Set-Content -LiteralPath $copilotManagedSettings -Encoding UTF8 }
  } catch { Failed "Could not update ${copilotManagedSettings}: $_" }
}
foreach ($userProfile in $selected) { Remove-UgCopilotInferenceUrl $userProfile.LocalPath }

foreach ($task in @('com.databricks.ug-background', 'com.databricks.ug-login', 'com.databricks.ug-codex-otel')) {
  if ($DryRun) { Write-Output "[dry run] End and delete scheduled task $task"; continue }
  $schtasksExe = Join-Path $env:SystemRoot 'System32\schtasks.exe'
  $previousAction = $ErrorActionPreference
  try {
    $ErrorActionPreference = 'Continue'
    & $schtasksExe /Query /TN $task 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
      & $schtasksExe /End /TN $task 2>$null | Out-Null
      & $schtasksExe /Delete /TN $task /F 2>$null | Out-Null
      if ($LASTEXITCODE -ne 0) { Failed "Could not delete scheduled task $task." }
    }
  } catch { Failed "Could not inspect or delete scheduled task ${task}: $_" }
  finally { $ErrorActionPreference = $previousAction }
}

# Never perform elevated path-based deletion inside another user's writable profile tree.
# Under SYSTEM, delegate logged-on users to a one-shot Limited-token scheduled task running as that user.
$retainedUserState = $false
$skippedOtherProfile = $false
foreach ($userProfile in $selected) {
  $userHome = $userProfile.LocalPath
  $isElevatedUser = ($userProfile.SID -eq $identity.User.Value)
  if (-not $isElevatedUser) {
    $otherHasState = (Test-UserProfileHasUgState $userHome) -or (Test-UserProfileHasLocalUgInstall $userHome)
    $otherHasPurgeTargets = $PurgeAgentSettings -and (Test-UserProfileHasPurgeTargets $userHome)
    # A redirected Desktop config can only be checked in that user's context.
    $desktopOnly = $PurgeAgentSettings -and -not $otherHasState -and -not $otherHasPurgeTargets
    if (-not $otherHasState -and -not $otherHasPurgeTargets -and -not $desktopOnly) { continue }
    if ($identity.User.Value -eq 'S-1-5-18') {
      $logonType = if ($activeInteractiveSids -contains $userProfile.SID) { 'Interactive' } else { 'S4U' }
      Write-Output "Running user-context cleanup ($logonType) for profile $userHome"
      $ok = Invoke-UserContextCleanup -Sid $userProfile.SID -UserHome $userHome -UgPath $ug -LogonType $logonType -Purge:$PurgeAgentSettings -SkipUserRevert:$SkipRevert
      if (-not $ok) {
        if ($desktopOnly) {
          Warn "ug's Claude Desktop entries for profile $userHome could not be checked; run cleanup in that user's session."
        } else {
          if ($logonType -eq 'S4U') {
            Failed "Per-user S4U cleanup did not complete for offline profile $userHome (offline Entra ID / domain-restricted accounts may block S4U; re-run while signed in or run 'ug revert' in that user's session)."
          } else {
            Failed "Per-user cleanup did not complete for $userHome."
          }
          $retainedUserState = $true
        }
      } elseif ($SkipRevert -and -not $PurgeAgentSettings -and (Test-UserProfileHasUgState $userHome)) {
        $retainedUserState = $true
      }
      continue
    }
    if ($desktopOnly) {
      Warn "ug's Claude Desktop entries for profile $userHome could not be checked; run cleanup in that user's session."
    } elseif ($otherHasState -or $otherHasPurgeTargets) {
      Failed "Cannot clean other user profile $userHome from a non-SYSTEM administrator session; run under SYSTEM or under that user's own session."
      $retainedUserState = $true
      $skippedOtherProfile = $true
    }
    continue
  }
  Write-Output "Cleaning profile $userHome"
  if ($useLimitedSelfCleanup) {
    $selfOk = Invoke-UserContextCleanup -Sid $userProfile.SID -UserHome $userHome -UgPath '' -LogonType 'Interactive' -Purge:$PurgeAgentSettings -SkipUserRevert:$SkipRevert
    if (-not $selfOk) {
      Failed "Per-user cleanup for local installation in $userHome did not complete."
      $retainedUserState = $true
    }
    continue
  }
  $elevatedHasAnyState = $false
  foreach ($name in $script:UserStatePaths) {
    if (Test-Path -LiteralPath (Join-Path $userHome $name)) { $elevatedHasAnyState = $true; break }
  }
  if ($PurgeAgentSettings) { Remove-UgClaudeDesktopMcp ([Environment]::GetFolderPath('ApplicationData')) $userHome -Preview:$DryRun }
  if ($elevatedRevertOk -or $PurgeAgentSettings) {
    Remove-Owned (Join-Path $userHome '.ucode')
    foreach ($name in $script:UserSidecarFiles) {
      Remove-Owned (Join-Path $userHome $name)
    }
    Remove-Pattern (Join-Path $userHome '.copilot') 'ug-providers-*.json'
  } elseif ($elevatedHasAnyState) {
    Warn "Keeping UG state in $userHome because ug revert did not succeed."
    $retainedUserState = $true
  }
  if ($PurgeAgentSettings) {
    $code = Get-Command code.cmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($code -and (Test-TrustedElevatedBinary $code.Source)) {
      if ($DryRun) { Write-Output '[dry run] Uninstall VS Code extension for current user' }
      else { & $code.Source --uninstall-extension databricks.unity-gateway; if ($LASTEXITCODE -ne 0) { Warn 'VS Code extension uninstall failed.' } }
    } elseif ($code) { Warn "Skipping user-writable code CLI at $($code.Source); extension directories are swept directly." }
    foreach ($name in $script:UserPurgeFiles) {
      Remove-Owned (Join-Path $userHome $name)
    }
    foreach ($name in @('.vscode\extensions', '.vscode-insiders\extensions')) {
      Remove-Pattern (Join-Path $userHome $name) 'databricks.unity-gateway-*'
    }
  }
}

# Remove owned Desktop MDM HKLM policy before deleting only known UG helper files and ownership record.
$desktopStatus = Remove-DesktopMdmPolicy $desktopMdmRoot $desktopOrgPlugin ([Microsoft.Win32.RegistryHive]::LocalMachine) 'SOFTWARE\Policies\Claude' $Prefix
$desktopPolicyCleaned = ($desktopStatus -ne 'Failed')
if ($desktopStatus -eq 'Cleaned') {
  Remove-Owned $desktopOrgPlugin
  foreach ($fileName in @('runtime.py', 'otel-headers.cmd')) {
    Remove-Owned (Join-Path $desktopMdmRoot $fileName)
  }
  $helpersGone = $DryRun -or (
    -not (Test-Path -LiteralPath $desktopOrgPlugin) -and
    -not (Test-Path -LiteralPath (Join-Path $desktopMdmRoot 'runtime.py')) -and
    -not (Test-Path -LiteralPath (Join-Path $desktopMdmRoot 'otel-headers.cmd'))
  )
  if ($helpersGone) {
    Remove-Owned (Join-Path $desktopMdmRoot 'ownership.json')
    Remove-EmptyDirectory $desktopMdmRoot
  } else {
    $desktopPolicyCleaned = $false
    Failed "Keeping $desktopMdmRoot\ownership.json because Desktop helper/plugin removal was incomplete."
  }
} elseif ($desktopStatus -eq 'Foreign') {
  Warn "Preserving foreign Claude Desktop plugin/runtime; continuing Unity Gateway uninstall."
} else {
  Warn "Keeping Desktop org plugin and $desktopMdmRoot until Desktop policy ownership is resolved."
}

$retainedMachineState = $false
$retainedActivePolicyRef = $false
$keptClaudePolicy = $false
if ($PurgeAgentSettings -and -not $elevatedRevertOk) {
  # Inspect and purge only fully UG-owned shared policy files BEFORE removing plugin/ownership dependencies.
  foreach ($path in $sharedManagedFiles) {
    if (-not (Test-Path -LiteralPath $path)) { continue }
    if (Test-PolicyFileFullyOwnedByUg $path $publishedManagedPaths) {
      Remove-Owned $path
      if ((-not $DryRun) -and (Test-Path -LiteralPath $path)) {
        $retainedActivePolicyRef = $true
        if ($path -like '*ClaudeCode*') { $keptClaudePolicy = $true }
      }
    } elseif (Test-PolicyFileHasUgMarker $path $Prefix) {
      Failed "Leaving shared policy file $path (contains UG references alongside non-UG admin policy); retaining ug runtime so agents keep working until UG fields are removed."
      $retainedActivePolicyRef = $true
      if ($path -like '*ClaudeCode*') { $keptClaudePolicy = $true }
    } else {
      Warn "Leaving shared policy file $path (no Unity Gateway markers found)."
    }
  }
} elseif (-not $elevatedRevertOk) {
  foreach ($path in $sharedManagedFiles) {
    if (Test-Path -LiteralPath $path) {
      Warn "Leaving shared policy file $path (revert did not run or failed; remove manually or re-run with -PurgeAgentSettings)."
      $retainedMachineState = $true
    }
  }
}

if ($elevatedRevertOk -or ($PurgeAgentSettings -and -not $retainedActivePolicyRef)) {
  Remove-Owned $systemUcode
  if (-not $keptClaudePolicy) {
    Remove-Owned $claudePlugins
  } else {
    Warn "Keeping $claudePlugins because a preserved Claude policy may still reference it."
  }
  foreach ($fileName in @('managed-settings.json', 'agents-state.json')) {
    Remove-Owned (Join-Path $ugProgramData $fileName)
  }
  Remove-EmptyDirectory $ugProgramData
} else {
  foreach ($dep in @($systemUcode, $claudePlugins, (Join-Path $ugProgramData 'managed-settings.json'), (Join-Path $ugProgramData 'agents-state.json'))) {
    if (Test-Path -LiteralPath $dep) {
      Warn "Keeping $dep because machine policy cleanup did not complete."
      $retainedMachineState = $true
    }
  }
}

foreach ($path in @((Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\profile.ps1'),
    (Join-Path $programFiles 'PowerShell\7\profile.ps1'))) { Strip-Profile $path }

# Always check unselected local profiles (even under purge) so removing ug does not strand another user's configs.
$selectedSids = @($selected | ForEach-Object { $_.SID })
foreach ($rec in $profileRecords) {
  if ($selectedSids -contains $rec.SID) { continue }
  if (Test-UserProfileHasUgState $rec.LocalPath) {
    Warn "Unselected user profile $($rec.LocalPath) still has UG state; keeping ug runtime (re-run with -AllUsers to clean all profiles)."
    $retainedUserState = $true
  }
}

# Keep the ug runtime if Desktop policy, active policy refs, uncleaned user state, or recovery state depends on it.
$retainRuntime = Test-ShouldRetainRuntime $desktopPolicyCleaned ([bool]$PurgeAgentSettings) $retainedMachineState $retainedUserState $skippedOtherProfile $retainedActivePolicyRef
$removeFullPrefix = $false
if ($retainRuntime) {
  if ($SkipRevert -and $desktopPolicyCleaned -and -not $skippedOtherProfile -and -not $retainedActivePolicyRef) {
    Warn "Keeping ug runtime in $Prefix because revert was skipped and policy or recovery state was retained; retry ug revert or re-run with -PurgeAgentSettings."
  } else {
    Failed "Keeping ug runtime in $Prefix because Desktop policy, shared policy, or user UG state was retained; resolve the warnings above and retry."
  }
} else {
  if (-not $useLimitedSelfCleanup) {
    foreach ($userProfile in $selected) {
      if ($userProfile.SID -ne $identity.User.Value) { continue }
      $userUv = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
      if ($userUv -and (Test-TrustedElevatedBinary $userUv.Source)) { Invoke-UserUvUninstall $userUv.Source }
      elseif ($userUv) {
        $okUv = Invoke-UserContextCleanup -Sid $userProfile.SID -UserHome $userProfile.LocalPath -UgPath '' -LogonType 'Interactive' -UserUvOnly
        if (-not $okUv) { Failed "Could not uninstall user-owned uv tools via Limited-token task; run 'uv tool uninstall unity-gateway' unelevated if needed." }
      }
    }
  }

  if (Test-Path -LiteralPath $Prefix) {
    if (-not $hasPrefixMarker -and -not ($RemoveMdmTools -and $hasProvisionedMarker)) {
      if ($RemoveMdmTools) {
        Failed "Refusing -RemoveMdmTools on ${Prefix}: no Unity Gateway deployment marker found."
      } elseif (-not $hasProvisionedMarker) {
        Warn "Leaving ${Prefix} untouched: no Unity Gateway deployment marker found."
      }
    } else {
      foreach ($path in @((Join-Path $bin 'ug.exe'), (Join-Path $bin 'ucode.exe'), (Join-Path $Prefix 'tools'),
          (Join-Path $Prefix 'python'), (Join-Path $Prefix 'windows-provision.ps1'))) { Remove-Owned $path }
      Remove-Pattern $Prefix '.tmp-*'

      # Keep provisioned.json if any runtime executable/dir failed to delete (e.g. locked file) so a default retry still recognizes the prefix.
      $runtimeRemoved = $DryRun -or (Test-RuntimeFilesRemoved $Prefix)
      if ($runtimeRemoved) {
        Remove-Owned (Join-Path $Prefix 'provisioned.json')
      } else {
        Failed "Keeping $Prefix\provisioned.json because runtime removal was incomplete; close running ug processes and retry."
      }

      if ($RemoveMdmTools) {
        if ($hasProvisionedMarker) {
          if ($runtimeRemoved) {
            # Remove companion trees BEFORE removing retry markers so a locked tool (e.g. node.exe)
            # preserves uninstalled-mdm-tools.json and its Machine PATH entry for a subsequent retry.
            foreach ($dir in @($bin, $node, $npm)) { Remove-Owned $dir }
            $companionsRemoved = $DryRun -or (
              -not (Test-Path -LiteralPath $bin) -and
              -not (Test-Path -LiteralPath $node) -and
              -not (Test-Path -LiteralPath $npm)
            )
            if ($companionsRemoved) {
              Remove-Owned (Join-Path $Prefix 'uninstalled-mdm-tools.json')
              Remove-EmptyDirectory $Prefix
              $removeFullPrefix = $DryRun -or (-not (Test-Path -LiteralPath $Prefix))
            } else {
              $markerPath = Join-Path $Prefix 'uninstalled-mdm-tools.json'
              if (-not (Test-Path -LiteralPath $markerPath)) {
                if ($DryRun) { Write-Output "[dry run] Record $markerPath for follow-up -RemoveMdmTools" }
                else {
                  try { [IO.File]::WriteAllText($markerPath, "{`"uninstalled`":true}`r`n", (New-Object Text.UTF8Encoding($false))) }
                  catch { Failed "Could not write ${markerPath}: $_" }
                }
              }
              Failed "Keeping $markerPath because companion tool removal in $Prefix was incomplete; close running tools and retry -RemoveMdmTools."
            }
          }
        } else {
          Failed "Refusing -RemoveMdmTools on ${Prefix}: provisioned.json marker not found."
        }
      } elseif ($runtimeRemoved -and (Test-Path -LiteralPath $Prefix)) {
        foreach ($dir in @($bin, $node, $npm)) { Remove-EmptyDirectory $dir }
        try { $remaining = @(Get-ChildItem -LiteralPath $Prefix -Force -ErrorAction Stop) }
        catch { Failed "Could not inspect ${Prefix}: $_"; $remaining = @('unknown') }
        if (-not $remaining.Count) { Remove-Owned $Prefix }
        else {
          # Keep an ownership marker when MDM companion tools stay so a later -RemoveMdmTools run succeeds,
          # while provisioned.json stays deleted for Intune uninstall detection.
          if ($hasProvisionedMarker -and -not (Test-Path -LiteralPath (Join-Path $Prefix 'uninstalled-mdm-tools.json'))) {
            $markerPath = Join-Path $Prefix 'uninstalled-mdm-tools.json'
            if ($DryRun) { Write-Output "[dry run] Record $markerPath for follow-up -RemoveMdmTools" }
            else {
              try { [IO.File]::WriteAllText($markerPath, "{`"uninstalled`":true}`r`n", (New-Object Text.UTF8Encoding($false))) }
              catch { Failed "Could not write ${markerPath}: $_" }
            }
          }
          Write-Output "Keeping remaining files in $Prefix (empty directories are removed after cleanup)."
        }
        if ($DryRun) { Write-Output '[dry run] Remove the prefix and its Machine PATH entries if empty after cleanup.' }
      }
    }
  }

  $removedPathDirs = @()
  if ($hasPrefixMarker -or $hasProvisionedMarker) {
    $removedPathDirs = @($bin, $node, $npm | Where-Object {
      $removeFullPrefix -or -not (Test-Path -LiteralPath $_) -or (
        $DryRun -and -not (Has-LinkInPath $_) -and
        -not @(Get-ChildItem -LiteralPath $_ -Force -ErrorAction SilentlyContinue | Where-Object {
          $_.Name -notin @('ug.exe', 'ucode.exe')
        }).Count
      )
    })
  }
  if ($removedPathDirs.Count) {
    try {
      $envKey = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey(
        'SYSTEM\CurrentControlSet\Control\Session Manager\Environment', (-not $DryRun))
      if ($envKey) {
        try {
          if ($envKey.GetValueNames() -contains 'Path') {
            $machinePath = $envKey.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
            $kind = $envKey.GetValueKind('Path')
            $updated = Update-MachinePathValue $machinePath $removedPathDirs
            if ($updated -ne $machinePath) {
              if ($DryRun) { Write-Output "[dry run] Remove $($removedPathDirs -join ', ') from Machine PATH" }
              else { $envKey.SetValue('Path', $updated, $kind) }
            }
          }
        } finally { $envKey.Dispose() }
      }
    } catch { Failed "Could not update Machine PATH: $_" }
  }
}

Write-Output "Unity Gateway uninstall $(if ($DryRun) { 'previewed' } else { 'finished' }). Warnings: $warnings; failures: $failures."
if ($failures) { exit 1 }
