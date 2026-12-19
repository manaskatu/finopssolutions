<#
 Steps 2-3 - deploy the two AgentCore agents, then the serverless stack.
 Run from anywhere with target-account credentials. Nothing is hard-coded to an account:
 pass parameters directly or through a JSON file (see ops/deploy.params.example.json).

 Usage:
   .\ops\deploy_all.ps1 -Domain finops.example.org -HostedZoneId Z0123456789ABC -AllowedEmailDomains example.com
   .\ops\deploy_all.ps1 -ConfigFile .\ops\deploy.params.local.json
#>
param(
  [string]$ConfigFile = '',
  [string]$Domain = '',
  [string]$HostedZoneId = '',
  [string]$AllowedEmailDomains = '',
  [string]$StackName = '',
  [string]$Region = '',
  [string]$BuildBucket = '',
  [string]$ModelId = '',
  [string]$AzureSecretName = '',
  [string]$CarbonRuntimeName = '',
  [string]$CarbonRoleName = '',
  [string]$RemediationRuntimeName = '',
  [string]$RemediationRoleName = '',
  [string]$DefaultRegion = '',
  [string]$LogRetentionDays = '',
  [string]$RateLimitPer5Min = '',
  [switch]$SkipAgents
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

# Values from the JSON file fill any parameter not given on the command line.
$cfg = @{}
if ($ConfigFile) { (Get-Content $ConfigFile -Raw | ConvertFrom-Json).PSObject.Properties | % { $cfg[$_.Name] = "$($_.Value)" } }
function Pick($cur, $name, $default = '') { if ($cur) { $cur } elseif ($cfg.ContainsKey($name) -and $cfg[$name]) { $cfg[$name] } else { $default } }
$Domain = Pick $Domain 'Domain'; $HostedZoneId = Pick $HostedZoneId 'HostedZoneId'
if (-not $Domain -or -not $HostedZoneId) { throw 'Domain and HostedZoneId are required (parameters or -ConfigFile).' }
$AllowedEmailDomains = Pick $AllowedEmailDomains 'AllowedEmailDomains'
$StackName = Pick $StackName 'StackName' 'cost-dashboard-sls'
$Region = Pick $Region 'Region' 'us-east-1'
$BuildBucket = Pick $BuildBucket 'BuildBucket'
$ModelId = Pick $ModelId 'ModelId' 'us.amazon.nova-pro-v1:0'
$AzureSecretName = Pick $AzureSecretName 'AzureSecretName' 'cloud-cost/azure-sp'
$CarbonRuntimeName = Pick $CarbonRuntimeName 'CarbonRuntimeName' 'carbon_emissions'
$CarbonRoleName = Pick $CarbonRoleName 'CarbonRoleName' 'carbon-emissions-runtime-role'
$RemediationRuntimeName = Pick $RemediationRuntimeName 'RemediationRuntimeName' 'finops_remediation_agent'
$RemediationRoleName = Pick $RemediationRoleName 'RemediationRoleName' 'finops-remediation-runtime-role'
$DefaultRegion = Pick $DefaultRegion 'DefaultRegion' 'us-east-1'
$LogRetentionDays = Pick $LogRetentionDays 'LogRetentionDays' '30'
$RateLimitPer5Min = Pick $RateLimitPer5Min 'RateLimitPer5Min' '1000'

Set-Location $root
# These environment variables are read by the agent deploy scripts and by serverless/deploy.py.
$env:DASHBOARD_REGION = $Region
$env:AWS_DEFAULT_REGION = $Region
$env:BEDROCK_MODEL_ID = $ModelId
$env:CARBON_RUNTIME_NAME = $CarbonRuntimeName;           $env:CARBON_ROLE_NAME = $CarbonRoleName
$env:REMEDIATION_RUNTIME_NAME = $RemediationRuntimeName; $env:REMEDIATION_ROLE_NAME = $RemediationRoleName
if ($BuildBucket) { $env:DASHBOARD_BUILD_BUCKET = $BuildBucket }

python ops/preflight.py
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed' }

if (-not $SkipAgents) {
  Push-Location carbon_agent;      python deploy_agent.py; if ($LASTEXITCODE) { throw 'carbon agent failed' }; Pop-Location
  Push-Location remediation_agent; python deploy_agent.py; if ($LASTEXITCODE) { throw 'remediation agent failed' }; Pop-Location
}
foreach ($f in 'carbon_agent_config.json', 'remediation_agent_config.json') {
  if ((Get-Content $f -Raw) -match 'REPLACED_BY') { throw "$f still has a placeholder ARN. Deploy the agents first." }
}

$args2 = @('serverless/deploy.py', '--domain', $Domain, '--hosted-zone-id', $HostedZoneId, '--stack-name', $StackName,
  '--region', $Region, '--allowed-email-domains', $AllowedEmailDomains, '--azure-secret-name', $AzureSecretName,
  '--carbon-runtime-name', $CarbonRuntimeName, '--remediation-runtime-name', $RemediationRuntimeName,
  '--default-region', $DefaultRegion, '--log-retention-days', $LogRetentionDays, '--rate-limit', $RateLimitPer5Min)
if ($BuildBucket) { $args2 += @('--build-bucket', $BuildBucket) }
python @args2
if ($LASTEXITCODE -ne 0) { throw 'Stack deploy failed' }
Write-Host "Done. Open https://$Domain/ and sign up."
