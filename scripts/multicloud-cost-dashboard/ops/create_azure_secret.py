"""Create/update the Azure service-principal secret read by azure_collector.py.

Values come from environment variables so nothing is written to disk or git:
  $env:AZURE_CLIENT_ID, AZURE_TENANT_ID, AZURE_CLIENT_SECRET, AZURE_SUBSCRIPTION_ID
  python ops/create_azure_secret.py [--name cloud-cost/azure-sp] [--region us-east-1]
Skip this script if you do not need Azure data (the Azure provider view will show 'not configured').
"""
import argparse
import json
import os
import sys

import boto3
from botocore.exceptions import ClientError

KEYS = ['AZURE_CLIENT_ID', 'AZURE_TENANT_ID', 'AZURE_CLIENT_SECRET', 'AZURE_SUBSCRIPTION_ID']
ap = argparse.ArgumentParser()
ap.add_argument('--name', default='cloud-cost/azure-sp')
ap.add_argument('--region', default='us-east-1')
a = ap.parse_args()
missing = [k for k in KEYS if not os.environ.get(k)]
if missing:
    sys.exit('Missing environment variables: ' + ', '.join(missing))
body = json.dumps({k: os.environ[k] for k in KEYS})
sm = boto3.client('secretsmanager', region_name=a.region)
try:
    sm.create_secret(Name=a.name, SecretString=body)
    print('Created secret', a.name)
except ClientError as exc:
    if exc.response['Error']['Code'] != 'ResourceExistsException':
        raise
    sm.put_secret_value(SecretId=a.name, SecretString=body)
    print('Updated secret', a.name)
