param([Parameter(Mandatory)][string]$IdentityOutputPath)

$ErrorActionPreference = 'Stop'
$env:GITHUB_SHA = 'different-event-revision'
. "$PSScriptRoot/diagnostics.ps1"
Initialize-CoworkFolderActivation
Save-CoworkFolderActivation -OutputPath $IdentityOutputPath -Phase button-before -Control $null
