"""Dashboard side of the 'Carbon and energy optimization' tab (AWS only).

On Refresh Data the AWS collector calls ``collect(region)``, which invokes the
'Carbon Emissions' agent on Amazon Bedrock AgentCore Runtime. The agent pulls the
live carbon / energy / cost / optimization data and returns it together with an
Amazon Nova Pro analysis. The result is stored in the snapshot under
``carbon_energy``. Never raises.
"""
import json
import os
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, 'carbon_agent_config.json')
TIMEOUT = (10, 150)


def _config():
    arn = os.environ.get('CARBON_AGENT_ARN')
    if arn:
        return {'agentRuntimeArn': arn, 'displayName': 'Carbon Emissions', 'modelId': ''}
    with open(CONFIG_FILE) as f:
        return json.load(f)


def _invoke(arn, payload):
    region = arn.split(':')[3]
    url = (f'https://bedrock-agentcore.{region}.amazonaws.com/runtimes/'
           f'{quote(arn, safe="")}/invocations?qualifier=DEFAULT')
    body = json.dumps(payload)
    req = AWSRequest(method='POST', url=url, data=body, headers={
        'Content-Type': 'application/json', 'Accept': 'application/json',
        'X-Amzn-Bedrock-AgentCore-Runtime-Session-Id': str(uuid.uuid4())})
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), 'bedrock-agentcore', region).add_auth(req)
    resp = requests.post(url, data=body, headers=dict(req.headers), timeout=TIMEOUT)
    if resp.status_code != 200:
        raise RuntimeError(f'AgentCore HTTP {resp.status_code}: {resp.text[:300]}')
    return resp.json()


def collect(region):
    started = time.time()
    base = {'provider': 'aws', 'region': region,
            'requested_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    try:
        cfg = _config()
        base.update(agent_arn=cfg['agentRuntimeArn'], agent_name=cfg.get('displayName', 'Carbon Emissions'),
                    model_id=cfg.get('modelId', ''))
        out = _invoke(cfg['agentRuntimeArn'], {'region': region})
        if out.get('status') != 'success':
            raise RuntimeError(out.get('message', 'agent returned an error'))
        base.update(status='ok', data=out.get('data') or {}, agent=out.get('agent') or {},
                    agent_name=out.get('runtime') or base['agent_name'])
    except Exception as e:
        base.update(status='error', message=f'{type(e).__name__}: {e}'[:400])
    base['duration_s'] = round(time.time() - started, 1)
    return base
