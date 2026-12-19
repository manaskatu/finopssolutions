# Multi-Cloud Cost Optimization Dashboard

Serverless Flask dashboard (CloudFront + WAF + Lambda function URL + Cognito + S3 + DynamoDB) with two Amazon Bedrock AgentCore agents (Carbon, Remediation) and optional Azure cost data.

## Layout

| Path | Purpose |
|---|---|
| `app.py`, `collector.py`, `azure_collector.py`, `resource_optimization.py`, `remediation_engine.py`, `carbon_engine.py`, `storage.py`, `auth.py`, `lambda_handler.py` | Application code |
| `templates/`, `static/` | HTML tabs, CSS, login JS |
| `carbon_agent/`, `remediation_agent/` | AgentCore agents and `deploy_agent.py` for each |
| `serverless/template.yaml` | CloudFormation stack `cost-dashboard-sls` |
| `serverless/deploy.py`, `serverless/requirements-lambda.txt` | Builds the arm64 Lambda zip and deploys the stack |
| `azure/` | Azure cost-reader service principal setup (PowerShell, bash, Bicep) |
| `ops/` | Bootstrap, preflight, deploy, smoke test, destroy, GitHub push scripts |
| `tests/` | Unit tests (`python -m unittest discover -s tests`) |

## Quick start (target account, Windows PowerShell)

```powershell
$env:AWS_PROFILE = '<profile>'
pip install boto3 uv
python ops/preflight.py
.\ops\bootstrap.ps1
# optional Azure: set the 4 AZURE_* env vars, then
python ops/create_azure_secret.py
.\ops\deploy_all.ps1 -Domain <domain> -HostedZoneId <zone-id> -AllowedEmailDomains <company.com>
python ops/smoke_test.py https://<domain>
```

Full instructions: see the Word runbook delivered with this package.

## Rules

* Never commit `.pem`, credentials, or Azure secrets (`.gitignore` blocks them).
* `carbon_agent_config.json` and `remediation_agent_config.json` hold placeholders. `deploy_agent.py` overwrites them with the target account ARNs. Do not commit the generated ARNs.

## Parameters

No account ID, domain, bucket, ARN or secret name is hard-coded. See `ops/deploy.params.example.json` for every parameter and its default; pass them to `ops/deploy_all.ps1` directly or with `-ConfigFile`. Per-script overrides are environment variables (`DASHBOARD_REGION`, `DASHBOARD_BUILD_BUCKET`, `BEDROCK_MODEL_ID`, `CARBON_RUNTIME_NAME`, `REMEDIATION_RUNTIME_NAME` ...).
