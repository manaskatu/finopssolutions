<#
 Tear down the dashboard in the TARGET account (use with care).
 Retained by design: data S3 bucket, login-history DynamoDB table. Cognito pool has DeletionProtection.
#>
param([string]$StackName = 'cost-dashboard-sls', [string]$Region = 'us-east-1')
$ErrorActionPreference = 'Stop'
$acct = aws sts get-caller-identity --query Account --output text
Write-Host "About to delete stack $StackName in account $acct"
if ((Read-Host 'Type the account id to confirm') -ne $acct) { throw 'Cancelled' }
$pool = aws cloudformation describe-stack-resources --stack-name $StackName --region $Region --query "StackResources[?ResourceType=='AWS::Cognito::UserPool'].PhysicalResourceId" --output text
if ($pool) { aws cognito-idp update-user-pool --user-pool-id $pool --deletion-protection INACTIVE --region $Region }
aws cloudformation delete-stack --stack-name $StackName --region $Region
aws cloudformation wait stack-delete-complete --stack-name $StackName --region $Region
Write-Host 'Stack deleted. Remove the retained bucket/table, AgentCore runtimes and secret manually if no longer needed.'
