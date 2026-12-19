"""Deploy the 'Carbon Emissions' agent to Amazon Bedrock AgentCore Runtime.

Idempotent: creates the IAM role and runtime on the first run and updates them
later. Direct code deployment (Python 3.12, arm64 wheels). Writes
../carbon_agent_config.json for the dashboard.

Usage:  python deploy_agent.py

Optional environment variables (defaults in brackets): DASHBOARD_REGION [us-east-1],
DASHBOARD_BUILD_BUCKET [security-dashboard-build-<account>], BEDROCK_MODEL_ID [us.amazon.nova-pro-v1:0],
BEDROCK_FOUNDATION_MODEL [derived from BEDROCK_MODEL_ID], CARBON_RUNTIME_NAME, CARBON_ROLE_NAME.
"""
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get('DASHBOARD_REGION', 'us-east-1')
RUNTIME_NAME = os.environ.get('CARBON_RUNTIME_NAME', 'carbon_emissions')        # runtime names allow [a-zA-Z0-9_] only
DISPLAY_NAME = 'Carbon Emissions'
ROLE_NAME = os.environ.get('CARBON_ROLE_NAME', 'carbon-emissions-runtime-role')
MODEL_ID = os.environ.get('BEDROCK_MODEL_ID', 'us.amazon.nova-pro-v1:0')
# foundation model id = inference profile id without its geography prefix (us./eu./apac.)
NOVA_PRO_FOUNDATION_MODEL = os.environ.get('BEDROCK_FOUNDATION_MODEL') or (
    MODEL_ID.split('.', 1)[-1] if MODEL_ID.split('.')[0] in ('us', 'eu', 'apac', 'global') else MODEL_ID)
CODE_PREFIX = 'carbon-agent/code.zip'
SOURCES = ('agentcore_app.py', 'carbon_model.py')

HERE = Path(__file__).resolve().parent
BUILD_DIR = HERE / '_build'
CONFIG_PATH = HERE.parent / 'carbon_agent_config.json'

ACCOUNT = boto3.client('sts', region_name=REGION).get_caller_identity()['Account']
BUCKET = os.environ.get('DASHBOARD_BUILD_BUCKET') or f'security-dashboard-build-{ACCOUNT}'
iam = boto3.client('iam')
s3 = boto3.client('s3', region_name=REGION)
control = boto3.client('bedrock-agentcore-control', region_name=REGION)


def build_package() -> Path:
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    pkg = BUILD_DIR / 'pkg'
    pkg.mkdir(parents=True)
    subprocess.run(['uv', 'pip', 'install', '--python-platform', 'aarch64-manylinux2014',
                    '--python-version', '3.12', '--only-binary=:all:', '--target', str(pkg),
                    '-r', str(HERE / 'requirements.txt')], check=True)
    for name in SOURCES:
        shutil.copy2(HERE / name, pkg / name)
    zip_path = BUILD_DIR / 'code.zip'
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(pkg.rglob('*')):
            if f.is_file() and '__pycache__' not in f.parts:
                zf.write(f, f.relative_to(pkg).as_posix())
    print(f'Packaged {zip_path.stat().st_size / 1e6:.1f} MB')
    return zip_path


def ensure_role() -> str:
    trust = {'Version': '2012-10-17', 'Statement': [{
        'Effect': 'Allow', 'Principal': {'Service': 'bedrock-agentcore.amazonaws.com'}, 'Action': 'sts:AssumeRole',
        'Condition': {'StringEquals': {'aws:SourceAccount': ACCOUNT},
                      'ArnLike': {'aws:SourceArn': f'arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:*'}}}]}
    policy = {'Version': '2012-10-17', 'Statement': [
        {'Sid': 'Logs', 'Effect': 'Allow',
         'Action': ['logs:CreateLogGroup', 'logs:CreateLogStream', 'logs:PutLogEvents',
                    'logs:DescribeLogStreams', 'logs:DescribeLogGroups'],
         'Resource': f'arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/bedrock-agentcore/runtimes/*'},
        {'Sid': 'Tracing', 'Effect': 'Allow',
         'Action': ['xray:PutTraceSegments', 'xray:PutTelemetryRecords', 'xray:GetSamplingRules',
                    'xray:GetSamplingTargets'], 'Resource': '*'},
        {'Sid': 'Metrics', 'Effect': 'Allow', 'Action': 'cloudwatch:PutMetricData', 'Resource': '*',
         'Condition': {'StringEquals': {'cloudwatch:namespace': 'bedrock-agentcore'}}},
        {'Sid': 'NovaProOnly', 'Effect': 'Allow', 'Action': ['bedrock:InvokeModel'],
         'Resource': [f'arn:aws:bedrock:*::foundation-model/{NOVA_PRO_FOUNDATION_MODEL}',
                      f'arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/{MODEL_ID}']},
        {'Sid': 'LiveCarbonDataReadOnly', 'Effect': 'Allow',
         'Action': ['sustainability:GetEstimatedCarbonEmissions',
                    'sustainability:GetEstimatedCarbonEmissionsDimensionValues',
                    'ce:GetCostAndUsage', 'ec2:DescribeInstances', 'ec2:DescribeInstanceTypes',
                    'cloudwatch:GetMetricData', 'compute-optimizer:GetEnrollmentStatus',
                    'compute-optimizer:GetEC2InstanceRecommendations',
                    'compute-optimizer:GetIdleRecommendations'],
         'Resource': '*'},
        {'Sid': 'ReadCodeArtifact', 'Effect': 'Allow', 'Action': 's3:GetObject',
         'Resource': f'arn:aws:s3:::{BUCKET}/{CODE_PREFIX}'},
    ]}
    try:
        role = iam.create_role(RoleName=ROLE_NAME, AssumeRolePolicyDocument=json.dumps(trust),
                               Description='Runtime role for the Carbon Emissions agent (read-only AWS data + Nova Pro)')
        print(f'Created role {ROLE_NAME}')
    except ClientError as e:
        if e.response['Error']['Code'] != 'EntityAlreadyExists':
            raise
        iam.update_assume_role_policy(RoleName=ROLE_NAME, PolicyDocument=json.dumps(trust))
        role = iam.get_role(RoleName=ROLE_NAME)
    iam.put_role_policy(RoleName=ROLE_NAME, PolicyName='runtime-exec', PolicyDocument=json.dumps(policy))
    return role['Role']['Arn']


def find_runtime():
    for page in control.get_paginator('list_agent_runtimes').paginate():
        for rt in page['agentRuntimes']:
            if rt['agentRuntimeName'] == RUNTIME_NAME:
                return rt['agentRuntimeId']
    return None


def upsert_runtime(role_arn: str) -> dict:
    params = dict(
        agentRuntimeArtifact={'codeConfiguration': {
            'code': {'s3': {'bucket': BUCKET, 'prefix': CODE_PREFIX}},
            'runtime': 'PYTHON_3_12', 'entryPoint': ['agentcore_app.py']}},
        roleArn=role_arn, networkConfiguration={'networkMode': 'PUBLIC'},
        protocolConfiguration={'serverProtocol': 'HTTP'},
        environmentVariables={'BEDROCK_MODEL_ID': MODEL_ID, 'BEDROCK_REGION': REGION,
                              'AGENT_DISPLAY_NAME': DISPLAY_NAME},
        description='Carbon Emissions: live AWS carbon and energy data with Amazon Nova Pro optimization analysis')
    runtime_id = find_runtime()
    for attempt in range(8):  # IAM role propagation
        try:
            if runtime_id:
                control.update_agent_runtime(agentRuntimeId=runtime_id, **params)
                print(f'Updating runtime {runtime_id}')
            else:
                runtime_id = control.create_agent_runtime(agentRuntimeName=RUNTIME_NAME, **params)['agentRuntimeId']
                print(f'Creating runtime {runtime_id}')
            break
        except ClientError as e:
            if attempt == 7 or 'role' not in str(e).lower():
                raise
            print('  waiting for role propagation...')
            time.sleep(8)
    for _ in range(60):
        rt = control.get_agent_runtime(agentRuntimeId=runtime_id)
        print(f"  status: {rt['status']}")
        if rt['status'] in ('READY', 'CREATE_FAILED', 'UPDATE_FAILED'):
            break
        time.sleep(10)
    if rt['status'] != 'READY':
        sys.exit(f"Runtime not READY: {rt['status']} {rt.get('failureReason', '')}")
    return rt


def main():
    zip_path = build_package()
    s3.upload_file(str(zip_path), BUCKET, CODE_PREFIX)
    print(f's3://{BUCKET}/{CODE_PREFIX} uploaded')
    rt = upsert_runtime(ensure_role())
    CONFIG_PATH.write_text(json.dumps({'agentRuntimeArn': rt['agentRuntimeArn'], 'agentRuntimeName': RUNTIME_NAME,
                                       'displayName': DISPLAY_NAME, 'region': REGION, 'modelId': MODEL_ID},
                                      indent=2) + '\n')
    shutil.rmtree(BUILD_DIR, ignore_errors=True)
    print(f"READY: {rt['agentRuntimeArn']}\nWrote {CONFIG_PATH}")


if __name__ == '__main__':
    main()
