param(
  [string]$ProvisionScript = (Join-Path $PSScriptRoot '../../scripts/mdm/windows-provision.ps1')
)
$ErrorActionPreference = 'Stop'
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
  (Resolve-Path $ProvisionScript), [ref]$null, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }

# Load only helpers; never run the installer or modify machine settings in this test
$helpers = @('Assert-Sha256', 'Get-Sha256Sum', 'Update-PathEntry', 'Set-SharedReadAccess', 'Remove-AgentProfileBlock', 'Get-OverrideArgs')
foreach ($node in $ast.FindAll({ param($n)
  $n -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true)) {
  if ($node.Name -in $helpers) { Invoke-Expression $node.Extent.Text }
}
function Assert-Equal($Actual, $Expected) {
  if ($Actual -cne $Expected) { throw "Expected '$Expected', got '$Actual'" }
}
function Assert-Throws($Action, $Message) {
  $caught = $false
  try { & $Action | Out-Null }
  catch {
    if ($_.Exception.Message -notlike "*$Message*") { throw }
    $caught = $true
  }
  if (-not $caught) { throw "Expected an error containing '$Message'" }
}

# The override target is a parameter pair that defaults from the environment, validated early
# and passed to ug configure through Get-OverrideArgs.
$paramNames = $ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath }
Assert-Equal ($paramNames -contains 'Principal') $true
Assert-Equal ($paramNames -contains 'Group') $true
$defaults = @{
  Principal = '$env:UG_PRINCIPAL'
  Group = '$env:UG_GROUPS'
}
foreach ($name in 'Principal', 'Group') {
  $param = $ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq $name }
  Assert-Equal $param.DefaultValue.Extent.Text $defaults[$name]
}
$provisionText = Get-Content -Raw -LiteralPath $ProvisionScript
# Validated before installing anything, and the same helper feeds the ug.exe call site.
Assert-Equal ($provisionText.Contains('$null = Get-OverrideArgs $Principal $Group')) $true
Assert-Equal ($provisionText.Contains('$override = Get-OverrideArgs $Principal $Group')) $true
# Get-OverrideArgs must be defined before its first call, and nothing in the script body may clobber $Principal/$Group.
Assert-Equal ($provisionText.IndexOf('function Get-OverrideArgs') -lt $provisionText.IndexOf('$null = Get-OverrideArgs')) $true
$clobbers = $ast.FindAll({ param($n)
  $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
  $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
  $n.Left.VariablePath.UserPath -in @('Principal', 'Group')
}, $false)
Assert-Equal $clobbers.Count 0
Assert-Equal ((Get-OverrideArgs '' '') -join '|') ''
Assert-Equal ((Get-OverrideArgs 'alice@example.com' '') -join '|') '--principal|alice@example.com'
Assert-Equal ((Get-OverrideArgs '  alice@example.com  ' '') -join '|') '--principal|alice@example.com'
Assert-Equal ((Get-OverrideArgs '' 'ml team, engineering') -join '|') '--group|ml team,engineering'
Assert-Throws { Get-OverrideArgs 'a@example.com' 'eng' } 'not both'
Assert-Throws { Get-OverrideArgs '  ' '' } 'not only whitespace'
Assert-Throws { Get-OverrideArgs '' '  ' } 'not only whitespace'
Assert-Throws { Get-OverrideArgs '' 'eng,' } 'non-empty group names'
Assert-Throws { Get-OverrideArgs '' 'eng,,ml' } 'non-empty group names'
Assert-Throws { Get-OverrideArgs '' ' , ' } 'non-empty group names'
Write-Output 'PASS: Principal and Group default from the environment and Get-OverrideArgs validates and forwards them'

Assert-Equal ($provisionText.Contains('$UgVersion = $UgVersion.Trim()')) $true
Assert-Equal ($provisionText.Contains('if ($UgVersion -and $UgRef) { throw ''Set either UgVersion or UgRef, not both.'' }')) $true
Assert-Equal ($provisionText.Contains('if ($UgVersion -and $UgVersion -notmatch ''^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$'') {')) $true
Assert-Equal ($provisionText.Contains('throw "UgVersion ''$UgVersion'' is not a release or pre-release version (e.g. 0.2.3, 0.2.3rc1)."')) $true
Assert-Equal ($provisionText.Contains('$ugPackage = ''unity-gateway''')) $true
Assert-Equal ($provisionText.Contains('if ($UgRef) { $ugPackage = "git+$UgRepo@$UgRef" }')) $true
Assert-Equal ($provisionText.Contains('elseif ($UgVersion) { $ugPackage = "unity-gateway==$UgVersion" }')) $true
Assert-Equal ($provisionText.Contains('--force --reinstall')) $true
# Install defaults to the latest PyPI release; -UgVersion pins it and -UgRef is the
# explicit git override; the two are mutually exclusive and provisioning records the
# resolved version without failing over a parse problem.
$ugParams = $ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -in 'UgVersion', 'UgRef' }
Assert-Equal ($ugParams.Count) 2
Assert-Equal ($provisionText.Contains('$installedVersion = $null')) $true
$dir = Join-Path ([IO.Path]::GetTempPath()) "ug-mdm-test-$([guid]::NewGuid())"
$oldSkip = $env:UG_SKIP_OS_SETTINGS
New-Item -ItemType Directory -Path $dir | Out-Null
try {
  $file = Join-Path $dir 'artifact'
  Set-Content -LiteralPath $file -Value 'test artifact'
  $hash = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash
  Assert-Sha256 $file $hash
  Assert-Throws { Assert-Sha256 $file ('0' * 64) } 'Checksum mismatch'
  Assert-Throws { Assert-Sha256 $file '' } 'missing SHA256'
  $sums = Join-Path $dir 'sums'
  Set-Content -LiteralPath $sums -Value @('', "$hash  other.zip", "$hash *artifact.zip")
  Assert-Equal (Get-Sha256Sum $sums 'artifact.zip') $hash
  Assert-Throws { Get-Sha256Sum $sums 'absent.zip' } 'No checksum'
  Write-Output 'PASS: checksum match, mismatch, missing hash and sums lookup'

  $path = '%SystemRoot%\System32;C:\Tools'
  $updated = Update-PathEntry $path 'C:\Program Files\UnityGateway\bin'
  Assert-Equal $updated ($path + ';C:\Program Files\UnityGateway\bin')
  Assert-Equal (Update-PathEntry $updated 'c:\program files\UnityGateway\bin') $updated
  Assert-Equal (Update-PathEntry '' 'C:\Tools') 'C:\Tools'
  Assert-Equal (Update-PathEntry $updated 'C:\Program Files\UnityGateway\bin' -Remove) $path
  $legacyNpm = 'C:\Program Files\UnityGateway\npm'
  $legacyNode = 'C:\Program Files\UnityGateway\node'
  $pathWithLegacy = "$path;$legacyNpm;$legacyNode;C:\Other\npm"
  $withoutNpm = Update-PathEntry $pathWithLegacy $legacyNpm -Remove
  Assert-Equal (Update-PathEntry $withoutNpm $legacyNode -Remove) "$path;C:\Other\npm"
  Assert-Equal (Update-PathEntry $withoutNpm $legacyNpm -Remove) $withoutNpm
  $legacyPathLoops = @($ast.EndBlock.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.ForEachStatementAst] -and
    ($_.Condition.Extent.Text -replace '\s', '') -eq '$NpmDir,$NodeDir'
  })
  Assert-Equal $legacyPathLoops.Count 2
  $processCalls = @($legacyPathLoops[0].Body.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.CommandAst] -and
    $n.GetCommandName() -eq 'Update-PathEntry' -and
    @($n.CommandElements | Where-Object {
      $_ -is [System.Management.Automation.Language.CommandParameterAst] -and $_.ParameterName -eq 'Remove'
    }).Count -eq 1
  }, $true))
  $machineCalls = @($legacyPathLoops[1].Body.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.CommandAst] -and
    $n.GetCommandName() -eq 'Set-MachinePath' -and
    @($n.CommandElements | Where-Object {
      $_ -is [System.Management.Automation.Language.CommandParameterAst] -and $_.ParameterName -eq 'Remove'
    }).Count -eq 1
  }, $true))
  Assert-Equal $processCalls.Count 1
  Assert-Equal $machineCalls.Count 1
  $processAssignments = @($legacyPathLoops[0].Body.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq 'env:Path'
  }, $true))
  Assert-Equal $processAssignments.Count 1
  $configureCalls = @($ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.CommandAst] -and
    $n.Extent.Text -match 'ug\.exe' -and
    @($n.CommandElements | Where-Object { $_.Extent.Text -eq 'configure' }).Count -eq 1
  }, $true))
  Assert-Equal $configureCalls.Count 1
  $configureTry = @($ast.EndBlock.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.TryStatementAst] -and
    $_.Body.Extent.StartOffset -le $configureCalls[0].Extent.StartOffset -and
    $_.Body.Extent.EndOffset -ge $configureCalls[0].Extent.EndOffset
  })
  Assert-Equal $configureTry.Count 1
  $configureFailures = @($configureTry[0].Body.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.IfStatementAst] -and
    $n.Extent.Text -match '\$LASTEXITCODE\s+-ne\s+0' -and
    @($n.FindAll({ param($throw)
      $throw -is [System.Management.Automation.Language.ThrowStatementAst] -and
      $throw.Extent.Text -match 'ug configure failed'
    }, $true)).Count -eq 1
  }, $true))
  Assert-Equal $configureFailures.Count 1
  Assert-Equal ($legacyPathLoops[0].Extent.EndOffset -lt $configureTry[0].Extent.StartOffset) $true
  Assert-Equal ($configureTry[0].Extent.EndOffset -lt $legacyPathLoops[1].Extent.StartOffset) $true
  Write-Output 'PASS: PATH cleanup surrounds configure and preserves machine PATH on failure'

  # Legacy alias blocks are removed from existing profiles; unrelated and unmarked content stays
  $legacy = "function unrelated { 'keep me' }`r`n# BEGIN unity-gateway`r`nfunction claude { 'old' }`r`n# END unity-gateway`r`n"
  $profile = Join-Path $dir 'profile.ps1'
  Set-Content -LiteralPath $profile -Value $legacy -Encoding UTF8
  Remove-AgentProfileBlock $profile
  Assert-Equal ((Get-Content -Raw -LiteralPath $profile).TrimEnd()) "function unrelated { 'keep me' }"
  $clean = "function unrelated { 'keep me' }`r`n"
  Set-Content -LiteralPath $profile -Value $clean -NoNewline -Encoding UTF8
  $before = (Get-Item -LiteralPath $profile).LastWriteTimeUtc
  Remove-AgentProfileBlock $profile
  Assert-Equal (Get-Content -Raw -LiteralPath $profile) $clean
  Assert-Equal (Get-Item -LiteralPath $profile).LastWriteTimeUtc $before
  Remove-AgentProfileBlock (Join-Path $dir 'missing.ps1')
  Assert-Equal (Test-Path -LiteralPath (Join-Path $dir 'missing.ps1')) $false
  Write-Output 'PASS: legacy profile blocks are removed and other profiles are left untouched'

  $commandNames = @($ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.CommandAst]
  }, $true) | ForEach-Object { $_.GetCommandName() })
  foreach ($gone in 'npm', 'npm.cmd', 'node', 'node.exe', 'Set-ExecutionPolicy', 'Get-AgentAliases', 'claude.cmd', 'codex.cmd') {
    Assert-Equal ($commandNames -contains $gone) $false
  }
  Write-Output 'PASS: provisioning has no legacy npm, alias or execution-policy commands'

  if ($env:OS -eq 'Windows_NT') {
    $shared = Join-Path $dir 'shared'
    $nested = Join-Path $shared 'site-packages\ucode'
    New-Item -ItemType Directory -Path $nested -Force | Out-Null
    $resource = Join-Path $nested 'managed_replace.sh'
    Set-Content -LiteralPath $resource -Value 'test package resource'
    $owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $users = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545')
    $rootAcl = New-Object Security.AccessControl.DirectorySecurity
    $rootAcl.SetAccessRuleProtection($true, $false)
    $rootAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
      $owner, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
    Set-Acl -LiteralPath $shared -AclObject $rootAcl
    $privateAcl = Get-Acl -LiteralPath $resource
    $privateAcl.SetAccessRuleProtection($true, $false)
    $privateAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($owner, 'FullControl', 'Allow')))
    Set-Acl -LiteralPath $resource -AclObject $privateAcl
    Assert-Equal @((Get-Acl -LiteralPath $resource).GetAccessRules($true, $true,
      [Security.Principal.SecurityIdentifier]) | Where-Object IdentityReference -eq $users).Count 0

    Set-SharedReadAccess $shared | Out-Null
    $readExecute = [Security.AccessControl.FileSystemRights]::ReadAndExecute
    $write = [Security.AccessControl.FileSystemRights]'Write,Delete,ChangePermissions,TakeOwnership,DeleteSubdirectoriesAndFiles'
    foreach ($path in $shared, $nested, $resource) {
      $rules = @((Get-Acl -LiteralPath $path).GetAccessRules($true, $true,
        [Security.Principal.SecurityIdentifier]) | Where-Object {
          $_.IdentityReference -eq $users -and $_.AccessControlType -eq 'Allow'
        })
      Assert-Equal ([bool]($rules | Where-Object { ($_.FileSystemRights -band $readExecute) -eq $readExecute })) $true
      Assert-Equal ([bool]($rules | Where-Object { $_.FileSystemRights -band $write })) $false
    }
    $ownerRules = (Get-Acl -LiteralPath $resource).GetAccessRules($true, $true,
      [Security.Principal.SecurityIdentifier]) | Where-Object IdentityReference -eq $owner
    Assert-Equal ([bool]($ownerRules | Where-Object {
      ($_.FileSystemRights -band [Security.AccessControl.FileSystemRights]::FullControl) -eq
        [Security.AccessControl.FileSystemRights]::FullControl
    })) $true
    $failed = $false
    try { Set-SharedReadAccess (Join-Path $dir 'missing') *> $null }
    catch { $failed = $true }
    Assert-Equal $failed $true
    Write-Output 'PASS: shared runtime ACL repair grants Users RX, preserves owner access and fails on errors'
  }
} finally {
  $env:UG_SKIP_OS_SETTINGS = $oldSkip
  Remove-Item -Recurse -Force -LiteralPath $dir
}
