"""Remediation engine for the AWS Remediation tab.

Flow:
  1. Parse the recommendations already listed on the Recommendations tab
     (templates/recommendations_tab.html) so remediation always matches them.
  2. Send each recommendation to the FinOps Remediation Agent running on
     Amazon Bedrock AgentCore Runtime, which uses Amazon Nova Pro to write an
     AWS CLI runbook and validates every command against botocore models.
  3. Cache results per region (data/remediation_<region>.json) keyed by a hash
     of each recommendation's content, so unchanged recommendations are not
     regenerated.

Nothing here executes generated commands; they are displayed for an operator.
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import quote

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

import storage

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RECOMMENDATIONS_TEMPLATE = os.path.join(BASE_DIR, 'templates', 'recommendations_tab.html')
AGENT_CONFIG_FILE = os.path.join(BASE_DIR, 'remediation_agent_config.json')
DEFAULT_DATA_DIR = os.path.join(BASE_DIR, 'data')

REGION_RE = re.compile(r'^[a-z]{2}(-[a-z]+)+-\d$')
MAX_WORKERS = 3          # Nova Pro on-demand quotas throttle higher fan-out
THROTTLE_RETRIES = 3
FORCE_COOLDOWN_SECONDS = 10 * 60   # the endpoint is unauthenticated; bound paid model calls
LOCK_STALE_SECONDS = 15 * 60
_file_lock = threading.Lock()


# --------------------------------------------------------------------------
# 1. Recommendations (single source of truth = the Recommendations tab)
# --------------------------------------------------------------------------
class _RecommendationParser(HTMLParser):
    """Extracts the rows of every findings table on the Recommendations tab."""

    def __init__(self):
        super().__init__()
        self.section = ''
        self.headers = []
        self.rows = []
        self._in_header_div = False
        self._in_h3 = False
        self._in_th = False
        self._in_td = False
        self._in_row = False
        self._cell = []
        self._cells = []

    def handle_starttag(self, tag, attrs):
        cls = dict(attrs).get('class', '') or ''
        if tag == 'div' and 'findings-header' in cls:
            self._in_header_div = True
        elif tag == 'h3' and self._in_header_div:
            self._in_h3 = True
            self.section = ''
        elif tag == 'table':
            self.headers = []
        elif tag == 'tr':
            self._in_row = True
            self._cells = []
        elif tag == 'th':
            self._in_th, self._cell = True, []
        elif tag == 'td':
            self._in_td, self._cell = True, []

    def handle_endtag(self, tag):
        if tag == 'h3':
            self._in_h3 = False
            self._in_header_div = False
        elif tag == 'th':
            self._in_th = False
            self.headers.append(''.join(self._cell).strip())
        elif tag == 'td':
            self._in_td = False
            self._cells.append(' '.join(''.join(self._cell).split()))
        elif tag == 'tr' and self._in_row:
            self._in_row = False
            if self._cells and self.headers:
                self.rows.append((self.section, list(self.headers), list(self._cells)))

    def handle_data(self, data):
        if self._in_h3:
            self.section += data
        elif self._in_th or self._in_td:
            self._cell.append(data)


def rec_key(section, category, recommendation):
    """Stable content key, independent of row order."""
    raw = f'{section}|{category}|{recommendation}'.encode()
    return hashlib.sha1(raw).hexdigest()[:12]


def parse_recommendations(path=RECOMMENDATIONS_TEMPLATE):
    """Return the recommendations listed on the Recommendations tab."""
    with open(path, encoding='utf-8') as f:
        parser = _RecommendationParser()
        parser.feed(f.read())
    recs = []
    for n, (section, headers, cells) in enumerate(parser.rows, start=1):
        if len(cells) < 6:
            continue
        priority, category, recommendation, resource, benefit, effort = cells[:6]
        savings = None
        if 'savings' in headers[4].lower():
            m = re.search(r'\$([\d,]+(?:\.\d+)?)\s*/\s*mo', benefit)
            savings = float(m.group(1).replace(',', '')) if m else None
        recs.append({
            'id': f'R{n:02d}',
            'key': rec_key(section.strip(), category, recommendation),
            'section': section.strip(),
            'priority': priority,
            'category': category,
            'recommendation': recommendation,
            'resource': resource,
            'benefit': benefit,
            'benefit_label': headers[4],
            'savings_monthly': savings,
            'effort': effort,
        })
    return recs


# --------------------------------------------------------------------------
# 2. AgentCore invocation
# --------------------------------------------------------------------------
def load_agent_config():
    env_arn = os.environ.get('REMEDIATION_AGENT_ARN')
    if env_arn:
        return {'agentRuntimeArn': env_arn, 'modelId': os.environ.get('REMEDIATION_MODEL_ID', '')}
    with open(AGENT_CONFIG_FILE) as f:
        return json.load(f)


def invoke_agent(agent_arn, rec, region, timeout=(10, 240)):
    """Invoke the AgentCore Runtime with a SigV4-signed request.

    Signed directly with botocore so the dashboard does not depend on a newer
    boto3 than the one the other tabs are pinned to.
    """
    arn_region = agent_arn.split(':')[3]
    url = (f'https://bedrock-agentcore.{arn_region}.amazonaws.com/runtimes/'
           f'{quote(agent_arn, safe="")}/invocations?qualifier=DEFAULT')
    body = json.dumps({
        'recommendation': {k: rec[k] for k in
                           ('id', 'category', 'recommendation', 'resource',
                            'benefit', 'effort', 'priority')},
        'region': region,
    })
    request = AWSRequest(method='POST', url=url, data=body, headers={
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'X-Amzn-Bedrock-AgentCore-Runtime-Session-Id': str(uuid.uuid4()),
    })
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    SigV4Auth(creds, 'bedrock-agentcore', arn_region).add_auth(request)
    resp = requests.post(url, data=body, headers=dict(request.headers), timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(f'AgentCore HTTP {resp.status_code}: {resp.text[:300]}')
    return resp.json()


# --------------------------------------------------------------------------
# 3. Cache / status files
# --------------------------------------------------------------------------
def _check_region(region):
    if not REGION_RE.match(region or ''):
        raise ValueError(f'invalid region: {region!r}')
    return region


def _paths(region, data_dir):
    """Logical object names for a region (files locally, S3 keys / lock ids serverless)."""
    _check_region(region)
    return {
        'dir': data_dir,
        'cache': f'remediation_{region}.json',
        'status': f'remediation_status_{region}.json',
        'lock': f'remediation_{region}.lock',
    }


def _read_json(paths, key, default):
    return storage.read_json(paths['dir'], paths[key], default)


def _write_json(paths, key, obj):
    storage.write_json(paths['dir'], paths[key], obj)


def _acquire_lock(paths):
    return storage.acquire_lock(paths['dir'], paths['lock'], LOCK_STALE_SECONDS)


def _release_lock(paths):
    storage.release_lock(paths['dir'], paths['lock'])


# --------------------------------------------------------------------------
# 4. Generation
# --------------------------------------------------------------------------
def _generate(region, data_dir, force, only_keys):
    paths = _paths(region, data_dir)
    try:
        cfg = load_agent_config()
        recs = parse_recommendations()
        cache = _read_json(paths, 'cache', {'items': {}})
        items = cache.setdefault('items', {})
        todo = [r for r in recs
                if (not only_keys or r['key'] in only_keys)
                and (force or items.get(r['key'], {}).get('status') != 'success')]
        status = {'state': 'running', 'total': len(todo), 'completed': 0, 'failed': 0,
                  'started_at': time.time(), 'updated_at': time.time(), 'message': ''}
        _write_json(paths, 'status', status)

        def work(rec):
            started = time.time()
            err = ''
            for attempt in range(THROTTLE_RETRIES + 1):
                try:
                    out = invoke_agent(cfg['agentRuntimeArn'], rec, region)
                    if out.get('status') != 'success':
                        raise RuntimeError(out.get('message', 'agent returned an error'))
                    return rec, {**out, 'generated_at': time.time()}, None
                except Exception as exc:  # recorded per item; other items continue
                    err = f'{type(exc).__name__}: {exc} ({time.time() - started:.0f}s)'
                    if 'Throttl' not in str(exc) or attempt == THROTTLE_RETRIES:
                        break
                    time.sleep(15 * (attempt + 1))  # back off, then retry the same item
            return rec, None, err

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            for rec, result, err in pool.map(work, todo):
                with _file_lock:
                    if result:
                        items[rec['key']] = result
                    else:
                        items[rec['key']] = {'status': 'error', 'message': err,
                                             'generated_at': time.time()}
                        status['failed'] += 1
                    status['completed'] += 1
                    status['updated_at'] = time.time()
                    cache.update({'region': region, 'agent_arn': cfg['agentRuntimeArn'],
                                  'model_id': cfg.get('modelId', ''), 'updated_at': time.time()})
                    _write_json(paths, 'cache', cache)
                    _write_json(paths, 'status', status)
        status.update(state='done', updated_at=time.time())
        _write_json(paths, 'status', status)
    except Exception as exc:
        _write_json(paths, 'status', {'state': 'error', 'message': f'{type(exc).__name__}: {exc}',
                                      'updated_at': time.time()})
    finally:
        _release_lock(paths)


def start_generation(region, data_dir=DEFAULT_DATA_DIR, force=False, only_keys=None):
    """Start background generation. Returns (started, reason)."""
    paths = _paths(region, data_dir)
    last = _read_json(paths, 'status', {})
    if force and last.get('state') == 'done' and time.time() - last.get('updated_at', 0) < FORCE_COOLDOWN_SECONDS:
        return False, f'regenerated recently; try again in {FORCE_COOLDOWN_SECONDS // 60} minutes'
    if not _acquire_lock(paths):
        return False, 'generation already running'
    # Visible to every worker immediately, before the thread has done any work.
    _write_json(paths, 'status', {'state': 'running', 'total': 0, 'completed': 0, 'failed': 0,
                                  'started_at': time.time(), 'updated_at': time.time(),
                                  'message': 'starting'})
    if storage.is_s3():
        # Serverless: a thread cannot outlive the HTTP response in Lambda, so the
        # same _generate() runs in an asynchronous invocation of this function.
        try:
            import boto3
            boto3.client('lambda').invoke(
                FunctionName=os.environ['AWS_LAMBDA_FUNCTION_NAME'], InvocationType='Event',
                Payload=json.dumps({'task': 'remediation_generate', 'region': region, 'force': bool(force),
                                    'keys': sorted(only_keys or [])}).encode())
        except Exception as exc:
            _write_json(paths, 'status', {'state': 'error', 'message': f'{type(exc).__name__}: {exc}',
                                          'updated_at': time.time()})
            _release_lock(paths)
            return False, f'could not start background generation: {exc}'
        return True, 'started'
    threading.Thread(target=_generate, args=(region, data_dir, force, set(only_keys or [])),
                     daemon=True).start()
    return True, 'started'


def run_generation_task(event, data_dir=DEFAULT_DATA_DIR):
    """Entry point for the asynchronous Lambda invocation started above."""
    _generate(event['region'], data_dir, bool(event.get('force')), set(event.get('keys') or []))


# --------------------------------------------------------------------------
# 5. View model for the tab
# --------------------------------------------------------------------------
def build_view(region, data_dir=DEFAULT_DATA_DIR):
    paths = _paths(region, data_dir)
    recs = parse_recommendations()
    cache = _read_json(paths, 'cache', {'items': {}})
    status = _read_json(paths, 'status', {'state': 'idle'})
    items = cache.get('items', {})
    if status.get('state') == 'running' and not storage.lock_exists(paths['dir'], paths['lock']):
        status['state'] = 'error'
        status['message'] = 'generation worker stopped unexpectedly'
    ok = [i for i in items.values() if i.get('status') == 'success']
    current = [items.get(r['key']) for r in recs]
    runbooks = [i for i in current if i and i.get('status') == 'success']
    risk_counts = {'LOW': 0, 'MEDIUM': 0, 'HIGH': 0}
    destructive = 0
    for i in runbooks:
        rb = i.get('runbook', {})
        risk_counts[rb.get('risk', 'MEDIUM')] = risk_counts.get(rb.get('risk', 'MEDIUM'), 0) + 1
        destructive += sum(1 for s in rb.get('steps', []) if s.get('destructive'))
    return {
        'region': region,
        'status': status,
        'agent': {'arn': cache.get('agent_arn', ''), 'model_id': cache.get('model_id', ''),
                  'updated_at': cache.get('updated_at')},
        'recommendations': recs,
        'results': {r['key']: items[r['key']] for r in recs if r['key'] in items},
        'summary': {
            'recommendations': len(recs),
            'generated': len(runbooks),
            'failed': sum(1 for i in current if i and i.get('status') == 'error'),
            'validated': sum(1 for i in runbooks if i.get('validated')),
            'quick_wins': sum(1 for r in recs if r['effort'].upper() == 'LOW'),
            'itemized_savings_monthly': round(
                sum(r['savings_monthly'] or 0 for r in recs), 2),
            'itemized_savings_count': sum(1 for r in recs if r['savings_monthly'] is not None),
            'risk_counts': risk_counts,
            'destructive_steps': destructive,
            'cached_unused': max(0, len(ok) - len(runbooks)),
        },
    }
