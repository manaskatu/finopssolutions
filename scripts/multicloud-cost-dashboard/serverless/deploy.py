"""Build and deploy the serverless dashboard (CloudFront + WAF + Lambda + Cognito).

Usage (from the repository root):
  python serverless/deploy.py --domain finops.example.org --hosted-zone-id Z0123456789ABC --allowed-email-domains example.com
  (the Route 53 hosted zone must be in the same account; --prod-domain / --include-prod-alias are optional)

Idempotent. Re-run after any code change: only the Lambda code is updated.
"""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
APP = HERE.parent
BUILD = HERE / '_build'
APP_FILES = ['app.py', 'collector.py', 'azure_collector.py', 'resource_optimization.py', 'remediation_engine.py',
             'carbon_engine.py', 'storage.py', 'auth.py', 'lambda_handler.py',
             'remediation_agent_config.json', 'carbon_agent_config.json']
APP_DIRS = ['templates', 'static']


def build():
    if BUILD.exists():
        shutil.rmtree(BUILD)
    pkg = BUILD / 'pkg'
    pkg.mkdir(parents=True)
    subprocess.run(['uv', 'pip', 'install', '--python-platform', 'aarch64-manylinux2014', '--python-version', '3.12',
                    '--only-binary=:all:', '--target', str(pkg), '-r', str(HERE / 'requirements-lambda.txt')],
                   check=True, stdout=subprocess.DEVNULL)
    for f in APP_FILES:
        shutil.copy2(APP / f, pkg / f)
    for d in APP_DIRS:
        shutil.copytree(APP / d, pkg / d)
    zpath = BUILD / 'web.zip'
    with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in sorted(pkg.rglob('*')):
            if f.is_file() and '__pycache__' not in f.parts:
                info = zipfile.ZipInfo(f.relative_to(pkg).as_posix(), date_time=(2026, 1, 1, 0, 0, 0))
                info.external_attr = 0o644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, f.read_bytes())       # fixed timestamps -> stable hash
    digest = hashlib.sha256(zpath.read_bytes()).hexdigest()[:16]
    print(f'Package {zpath.stat().st_size / 1e6:.1f} MB, sha {digest}')
    return zpath, digest


def read_agent_arn(name):
    """Runtime ARN written by the agent deploy script; '' while it is still the placeholder."""
    try:
        arn = json.loads((APP / name).read_text(encoding='utf-8')).get('agentRuntimeArn', '')
    except (OSError, ValueError):
        return ''
    return arn if arn.startswith('arn:') else ''


def ensure_bucket(bucket, region):
    s3 = boto3.client('s3', region_name=region)
    try:
        s3.head_bucket(Bucket=bucket)
        return
    except ClientError as e:
        if e.response['Error']['Code'] not in ('404', 'NoSuchBucket', '403'):
            raise
        if e.response['Error']['Code'] == '403':
            sys.exit(f'Bucket {bucket} exists but is not accessible (name taken by another account?). Use --build-bucket.')
    kw = {} if region == 'us-east-1' else {'CreateBucketConfiguration': {'LocationConstraint': region}}
    s3.create_bucket(Bucket=bucket, **kw)
    s3.put_public_access_block(Bucket=bucket, PublicAccessBlockConfiguration={
        'BlockPublicAcls': True, 'IgnorePublicAcls': True, 'BlockPublicPolicy': True, 'RestrictPublicBuckets': True})
    s3.put_bucket_encryption(Bucket=bucket, ServerSideEncryptionConfiguration={
        'Rules': [{'ApplyServerSideEncryptionByDefault': {'SSEAlgorithm': 'AES256'}}]})
    print(f'Created build bucket {bucket}')


def stack_exists(cfn, name):
    try:
        st = cfn.describe_stacks(StackName=name)['Stacks'][0]['StackStatus']
        return st not in ('REVIEW_IN_PROGRESS',)
    except ClientError:
        return False


def main():
    env = os.environ.get
    ap = argparse.ArgumentParser(description='Build and deploy the dashboard stack. Every value can be overridden.')
    ap.add_argument('--domain', required=True, help='Dashboard host name (a sub-domain of the hosted zone)')
    ap.add_argument('--hosted-zone-id', required=True, help='Route 53 public hosted zone ID in this account')
    ap.add_argument('--prod-domain', default='')
    ap.add_argument('--include-prod-alias', action='store_true')
    ap.add_argument('--stack-name', default=env('DASHBOARD_STACK_NAME', 'cost-dashboard-sls'))
    ap.add_argument('--region', default=env('DASHBOARD_REGION', 'us-east-1'))
    ap.add_argument('--build-bucket', default=env('DASHBOARD_BUILD_BUCKET', ''),
                    help='S3 bucket for code zips (default security-dashboard-build-<account>; created if missing)')
    ap.add_argument('--allowed-email-domains', default=None, help='comma list of allowed sign-up email domains; empty/omitted = anyone (resets on every deploy, so always pass it)')
    ap.add_argument('--azure-secret-name', default=env('DASHBOARD_AZURE_SECRET_NAME', 'cloud-cost/azure-sp'))
    ap.add_argument('--carbon-runtime-name', default=env('CARBON_RUNTIME_NAME', 'carbon_emissions'))
    ap.add_argument('--remediation-runtime-name', default=env('REMEDIATION_RUNTIME_NAME', 'finops_remediation_agent'))
    ap.add_argument('--default-region', default=env('DASHBOARD_DEFAULT_REGION', 'us-east-1'),
                    help='AWS region shown first in the dashboard')
    ap.add_argument('--log-retention-days', default='30')
    ap.add_argument('--rate-limit', default='1000', help='WAF requests per IP per 5 minutes')
    args = ap.parse_args()

    account = boto3.client('sts').get_caller_identity()['Account']
    print(f'Target account {account}, region {args.region}')
    bucket = args.build_bucket or f'security-dashboard-build-{account}'
    ensure_bucket(bucket, args.region)
    carbon_arn = read_agent_arn('carbon_agent_config.json')
    remediation_arn = read_agent_arn('remediation_agent_config.json')
    for label, arn in (('carbon', carbon_arn), ('remediation', remediation_arn)):
        if not arn:
            print(f'WARNING: {label} agent ARN not set (run the agent deploy_agent.py first); that tab will show an error.')
        elif f':{account}:' not in arn:
            sys.exit(f'The {label} agent ARN belongs to another account: {arn}. Run its deploy_agent.py in this account.')
    zpath, digest = build()
    key = f'serverless/web-{digest}.zip'
    boto3.client('s3', region_name=args.region).upload_file(str(zpath), bucket, key)
    print(f'Uploaded s3://{bucket}/{key}')

    cfn = boto3.client('cloudformation', region_name=args.region)
    exists = stack_exists(cfn, args.stack_name)
    params = [f'DomainName={args.domain}', f'ProductionDomainName={args.prod_domain}',
              f'IncludeProductionAlias={"true" if args.include_prod_alias else "false"}',
              f'HostedZoneId={args.hosted_zone_id}', f'CodeBucket={bucket}', f'CodeKey={key}',
              f'AzureSecretName={args.azure_secret_name}',
              f'CarbonAgentRuntimeName={args.carbon_runtime_name}',
              f'RemediationAgentRuntimeName={args.remediation_runtime_name}',
              f'CarbonAgentArn={carbon_arn}', f'RemediationAgentArn={remediation_arn}',
              f'DefaultRegion={args.default_region}', f'LogRetentionDays={args.log_retention_days}',
              f'RateLimitPer5Min={args.rate_limit}']
    if not exists:
        params.append(f'OriginSecret={secrets.token_urlsafe(48)}')   # generated once; kept on updates
    if args.allowed_email_domains is not None:
        params.append(f'AllowedEmailDomains={args.allowed_email_domains}')
    cmd = ['aws', 'cloudformation', 'deploy', '--template-file', str(HERE / 'template.yaml'),
           '--stack-name', args.stack_name, '--capabilities', 'CAPABILITY_IAM', '--region', args.region,
           '--no-fail-on-empty-changeset', '--parameter-overrides', *params]
    print('Deploying stack', args.stack_name, '(first deployment: 10-15 minutes for CloudFront + certificate)')
    r = subprocess.run(cmd)
    if r.returncode != 0:
        sys.exit('CloudFormation deploy failed; see the stack events.')
    outs = {o['OutputKey']: o['OutputValue'] for o in cfn.describe_stacks(StackName=args.stack_name)['Stacks'][0]['Outputs']}
    if exists:  # code-only changes do not need a stack update when the key is unchanged
        boto3.client('lambda', region_name=args.region).update_function_code(
            FunctionName=outs['FunctionName'], S3Bucket=bucket, S3Key=key)
    (HERE / 'outputs.json').write_text(json.dumps(outs, indent=2) + '\n')
    shutil.rmtree(BUILD, ignore_errors=True)
    print(json.dumps(outs, indent=2))


if __name__ == '__main__':
    main()
