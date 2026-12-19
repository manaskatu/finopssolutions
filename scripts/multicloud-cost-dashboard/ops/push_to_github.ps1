<#
 Initialise git and push this repository to GitHub.
 Usage:  .\ops\push_to_github.ps1 -RemoteUrl https://github.com/<org>/<repo>.git [-Branch main]
 The repository must already exist (empty) on GitHub. Authenticate with a PAT, SSH key or `gh auth login`.
#>
param(
  [Parameter(Mandatory)][string]$RemoteUrl,
  [string]$Branch = 'main'
)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

# Safety scan: block the push if secrets or key files are present.
$bad = Get-ChildItem -Recurse -File -Force | Where-Object {
  $_.FullName -notmatch '\\\.git\\' -and ($_.Extension -in '.pem', '.key', '.ppk', '.pfx') }
if ($bad) { $bad | % FullName; throw 'Key files found. Remove them before pushing.' }
$hit = Get-ChildItem -Recurse -File -Include *.py,*.json,*.yaml,*.md,*.ps1 | Where-Object { $_.FullName -notmatch '\\\.git\\' -and $_.Name -ne 'push_to_github.ps1' } |
  Select-String -Pattern 'AKIA[0-9A-Z]{16}','-----BEGIN (RSA |EC )?PRIVATE KEY-----','aws_secret_access_key\s*=' 
if ($hit) { $hit | Select-Object -First 10 | % { "$($_.Path):$($_.LineNumber)" }; throw 'Possible secret found.' }

if (-not (Test-Path .git)) { git init -b $Branch }
git add -A
git status --short
git commit -m 'Initial import: Multi-Cloud Cost Optimization dashboard' 2>&1 | Write-Host
if (git remote | Select-String -SimpleMatch origin) { git remote set-url origin $RemoteUrl } else { git remote add origin $RemoteUrl }
git push -u origin $Branch
