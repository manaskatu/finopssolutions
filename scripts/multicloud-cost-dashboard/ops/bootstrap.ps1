<#
 Step 1 - prepare the TARGET account. Run once, with target-account credentials.
 Usage:  .\ops\bootstrap.ps1 [-Region us-east-1] [-BuildBucket <name>]
 The account ID is read from your credentials; nothing is hard-coded.
#>
param([string]$Region = 'us-east-1', [string]$BuildBucket = '')
$ErrorActionPreference = 'Stop'
if ($Region -ne 'us-east-1') { throw 'The serverless stack requires us-east-1 (CloudFront certificate + WAF).' }

$acct = aws sts get-caller-identity --query Account --output text
if (-not $acct) { throw 'No AWS credentials. Set AWS_PROFILE or run aws configure sso first.' }
Write-Host "Target account: $acct"

$bucket = if ($BuildBucket) { $BuildBucket } else { "security-dashboard-build-$acct" }
aws s3api head-bucket --bucket $bucket 2>$null
if ($LASTEXITCODE -ne 0) {
  Write-Host "Creating build bucket $bucket"
  aws s3api create-bucket --bucket $bucket --region $Region | Out-Null
  aws s3api put-public-access-block --bucket $bucket --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-encryption --bucket $bucket --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
} else { Write-Host "Build bucket $bucket already exists" }
if ($BuildBucket) { Write-Host "Pass the same name to deploy_all.ps1 (-BuildBucket $bucket)." }

Write-Host 'Opting in to Compute Optimizer'
aws compute-optimizer update-enrollment-status --status Active --region $Region | Out-Null

Write-Host 'Checking Cost Explorer access'
$s = (Get-Date -Day 1).ToString('yyyy-MM-dd'); $e = (Get-Date).AddDays(1).ToString('yyyy-MM-dd')
aws ce get-cost-and-usage --time-period "Start=$s,End=$e" --granularity MONTHLY --metrics UnblendedCost --region us-east-1 2>&1 | Select-Object -First 3
Write-Host 'If Cost Explorer reports it is not enabled, enable it in the console (Billing > Cost Explorer) and wait up to 24 hours.'
Write-Host "MANUAL: enable Amazon Nova Pro model access in Bedrock ($Region)."
