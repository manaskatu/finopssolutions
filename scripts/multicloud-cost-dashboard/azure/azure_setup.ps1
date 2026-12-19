<#
.SYNOPSIS
    Create (or re-create) the Azure service principal the Multi-Cloud FinOps
    Cost Optimization Dashboard uses to pull live Azure Cost Management /
    Advisor data, scoped read-only to one subscription. Windows/PowerShell
    equivalent of azure_setup.sh.

.DESCRIPTION
    Runs `az ad sp create-for-rbac` with the built-in "Cost Management Reader"
    role at subscription scope and writes the resulting credentials to a JSON
    file whose keys are consumed directly by `iac/deploy.py --azure-creds-file`
    (keys: tenant, appId, password, subscriptionId).

    Nothing is hardcoded: the subscription id is required, the SP display name
    is parameterized, and no tenant/subscription literal lives in this file.

.PARAMETER SubscriptionId
    Azure subscription id to scope the role assignment to. Required.

.PARAMETER SpName
    Display name for the Azure AD application / service principal.
    Default: finops-cost-reader.

.PARAMETER Out
    Output path for the credentials JSON. Default: azure-sp.json.

.EXAMPLE
    ./azure_setup.ps1 -SubscriptionId <SUBSCRIPTION_ID>

.NOTES
    Prerequisites:
      - Azure CLI (`az`) installed and logged in (`az login`).
      - Privilege to register an Azure AD application and assign a role at the
        subscription scope (the unavoidable Azure-side approval).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$SubscriptionId,

    [string]$SpName = 'finops-cost-reader',

    [string]$Out = 'azure-sp.json'
)

$ErrorActionPreference = 'Stop'
$RoleName = 'Cost Management Reader'

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    Write-Error "The Azure CLI ('az') is not installed or not on PATH."
    exit 1
}

Write-Host 'Selecting subscription ...'
az account set --subscription $SubscriptionId
if ($LASTEXITCODE -ne 0) { Write-Error 'az account set failed.'; exit 1 }

Write-Host "Creating service principal '$SpName' with role '$RoleName' ..."
$spRaw = az ad sp create-for-rbac `
    --name $SpName `
    --role $RoleName `
    --scopes "/subscriptions/$SubscriptionId" `
    -o json
if ($LASTEXITCODE -ne 0) { Write-Error 'az ad sp create-for-rbac failed.'; exit 1 }

$sp = $spRaw | ConvertFrom-Json

# Transform the az output into the exact shape deploy.py --azure-creds-file
# reads: tenant, appId, password, subscriptionId.
$creds = [ordered]@{
    tenant         = $sp.tenant
    appId          = $sp.appId
    password       = $sp.password
    subscriptionId = $SubscriptionId
}

$creds | ConvertTo-Json | Set-Content -Path $Out -Encoding utf8

Write-Host ''
Write-Host "Wrote Azure credentials to: $Out"
Write-Host '  (keys: tenant, appId, password, subscriptionId - do NOT commit this file)'
Write-Host ''
Write-Host 'Deploy the dashboard with Azure enabled using:'
Write-Host ''
Write-Host '  python iac/deploy.py `'
Write-Host '      --region <AWS_REGION> `'
Write-Host '      --vpc-id <VPC_ID> `'
Write-Host '      --subnet-id <PUBLIC_SUBNET_ID> `'
Write-Host '      --domain <HOST_NAME> `'
Write-Host "      --azure-creds-file $Out"
Write-Host ''
