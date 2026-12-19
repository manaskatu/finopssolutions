"""Live data for the 'Resource Optimization' tab (AWS and Azure).

One snapshot key, ``resource_optimization``, holds seven sections, one per row of
the "services at a glance" table:

  1. Aggregated savings recommendations   AWS Cost Optimization Hub | Azure Advisor (Cost)
  2. Rightsizing and idle-resource        AWS Compute Optimizer     | Azure Advisor (Azure Monitor metrics)
  3. Bulk export to a data lake           AWS Data Exports          | Azure Resource Graph (advisorresources)
  4. Commitment recommendations           AWS Cost Explorer         | Azure Cost Management
  5. Detailed billing and cost data       AWS Data Exports / CUR    | Azure Cost Management exports
  6. Best-practice checks                 AWS Trusted Advisor       | Azure Advisor score + workbook
  7. Utilization metrics                  CloudWatch (+ agent)      | Azure Monitor (+ agent)

Rules:
  * Every value comes from a live API response. Nothing is estimated or filled in.
  * Each section reports its own status: ``ok`` (data), ``empty`` (API reachable, no
    findings), ``unavailable`` (API refused, e.g. not enrolled / support plan; the real
    message is kept) or ``error``. One failing API never affects another section.
  * Collection functions never raise.
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.exceptions import ClientError

MAX_ITEMS = 100            # rows kept per section in the snapshot
MAX_PAGES = 5
LOW_CPU_MAX_PCT = 20.0     # stated rule for the "low utilization" signal
UTIL_DAYS = 14

AZURE_MGMT = 'https://management.azure.com'
ADVISOR_API = '2023-01-01'
ARG_API = '2022-10-01'
CONSUMPTION_API = '2023-05-01'
BENEFIT_API = '2022-10-01'
EXPORTS_API = '2023-03-01'
COMPUTE_API = '2023-09-01'
METRICS_API = '2023-10-01'
WORKBOOKS_API = '2022-04-01'

_AWS_CFG = Config(retries={'max_attempts': 5, 'mode': 'standard'},
                  connect_timeout=10, read_timeout=45)

NEEDS = (
    ('aggregated', 'Aggregated savings recommendations'),
    ('rightsizing', 'Rightsizing and idle-resource analysis'),
    ('datalake', 'Bulk export to a data lake'),
    ('commitments', 'Commitment recommendations'),
    ('billing', 'Detailed billing and cost data'),
    ('bestpractice', 'Best-practice checks'),
    ('utilization', 'Utilization metrics (memory, etc.)'),
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _col(key, label, kind='text'):
    return {'key': key, 'label': label, 'kind': kind}


def _section(sid, service, api, scope, columns, currency='USD'):
    need = dict(NEEDS)[sid]
    return {'id': sid, 'need': need, 'service': service, 'api': api, 'scope': scope,
            'status': 'empty', 'message': '', 'metrics': [], 'columns': columns,
            'items': [], 'total_items': 0, 'monthly_savings': None, 'currency': currency}


def _finish(sec, items, savings=None, empty_message='', note=''):
    sec['total_items'] = len(items)
    sec['items'] = items[:MAX_ITEMS]
    sec['status'] = 'ok' if items else 'empty'
    sec['message'] = note if items else (empty_message or note)
    if savings is not None:
        sec['monthly_savings'] = round(float(savings), 2)
    return sec


def _fail(sec, exc, hint=''):
    """Record a failed API call, keeping the real message."""
    if isinstance(exc, ClientError):
        code = exc.response.get('Error', {}).get('Code', 'Error')
        msg = exc.response.get('Error', {}).get('Message', str(exc))
        denied = code in ('AccessDeniedException', 'AccessDenied', 'UnauthorizedOperation',
                          'SubscriptionRequiredException', 'OptInRequiredException')
        text = f'{code}: {msg}'
    elif isinstance(exc, _HttpError):
        denied = exc.status in (401, 402, 403)
        text = str(exc)
    else:
        denied = False
        text = f'{type(exc).__name__}: {exc}'
    sec['status'] = 'unavailable' if denied else 'error'
    sec['message'] = text.rstrip('. ') + ('. ' + hint if hint and denied else '')
    sec['items'], sec['total_items'] = [], 0
    return sec


def _f(v):
    try:
        return None if v in (None, '') else float(v)
    except (TypeError, ValueError):
        return None


def _tail(arn):
    return (arn or '').rsplit('/', 1)[-1].rsplit(':', 1)[-1]


class _HttpError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f'HTTP {status} {code}: {message}'.strip())
        self.status = status


def _money(d):
    """{'value': x, 'currency': 'USD'} -> float (CompOpt style)."""
    if isinstance(d, dict):
        return _f(d.get('value'))
    return _f(d)


# --------------------------------------------------------------------------
# AWS
# --------------------------------------------------------------------------
def _signed(service, region, method, url, headers=None, body=''):
    """SigV4-signed request for AWS APIs newer than the boto3 pinned for this app."""
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    req = AWSRequest(method=method, url=url, data=body, headers=headers or {})
    SigV4Auth(creds, service, region).add_auth(req)
    return requests.request(method, url, data=body or None, headers=dict(req.headers), timeout=45)


def _aws_aggregated(region):
    sec = _section('aggregated', 'AWS Cost Optimization Hub',
                   'cost-optimization-hub:ListRecommendations', f'Region {region}', [
                       _col('resource', 'Resource'), _col('type', 'Resource type'),
                       _col('action', 'Action'), _col('recommended', 'Recommended'),
                       _col('savings', 'Savings/mo', 'money'), _col('pct', 'Savings %', 'pct'),
                       _col('effort', 'Effort'), _col('restart', 'Restart needed')])
    try:
        c = boto3.client('cost-optimization-hub', region_name='us-east-1', config=_AWS_CFG)
        items, token = [], None
        for _ in range(MAX_PAGES):
            kw = {'maxResults': 100, 'filter': {'regions': [region]}}
            if token:
                kw['nextToken'] = token
            r = c.list_recommendations(**kw)
            for i in r.get('items', []):
                items.append({
                    'resource': i.get('resourceId') or _tail(i.get('resourceArn')),
                    'type': i.get('currentResourceType', ''),
                    'action': i.get('actionType', ''),
                    'recommended': i.get('recommendedResourceType', ''),
                    'savings': _f(i.get('estimatedMonthlySavings')),
                    'pct': _f(i.get('estimatedSavingsPercentage')),
                    'effort': i.get('implementationEffort', ''),
                    'restart': 'Yes' if i.get('restartNeeded') else 'No',
                })
            token = r.get('nextToken')
            if not token:
                break
        deduped = None
        try:
            s = c.list_recommendation_summaries(groupBy='ResourceType', filter={'regions': [region]})
            deduped = _f(s.get('estimatedTotalDedupedSavings'))
        except ClientError:
            pass
        items.sort(key=lambda x: x['savings'] or 0, reverse=True)
        total = deduped if deduped is not None else sum(x['savings'] or 0 for x in items)
        _finish(sec, items, total, 'Cost Optimization Hub returned no recommendations for this region.',
                'Total is the de-duplicated estimate reported by Cost Optimization Hub.')
    except Exception as e:
        _fail(sec, e, 'Enroll in Cost Optimization Hub (Billing and Cost Management > Cost Management '
                      'preferences) to receive recommendations.')
    return sec


def _co_rec_savings(opt):
    so = (opt or {}).get('savingsOpportunity') or {}
    return _money(so.get('estimatedMonthlySavings')) or _money((opt or {}).get('estimatedMonthlySavings'))


def _co_util(metrics, name, stat):
    for m in metrics or []:
        if m.get('name') == name and str(m.get('statistic', '')).upper() == stat:
            return _f(m.get('value'))
    return None


def _aws_rightsizing(region):
    sec = _section('rightsizing', 'AWS Compute Optimizer',
                   'compute-optimizer:Get*Recommendations, GetIdleRecommendations', f'Region {region}', [
                       _col('kind', 'Analysis'), _col('type', 'Resource type'), _col('resource', 'Resource'),
                       _col('finding', 'Finding'), _col('current', 'Current'),
                       _col('recommended', 'Recommended'), _col('cpu_max', 'CPU max %', 'pct'),
                       _col('savings', 'Savings/mo', 'money')])
    try:
        co = boto3.client('compute-optimizer', region_name=region, config=_AWS_CFG)
        status = co.get_enrollment_status().get('status')
        if status != 'Active':
            sec['status'], sec['message'] = 'unavailable', f'Compute Optimizer enrollment status: {status}.'
            return sec
        items, warnings = [], []

        def row(kind, rtype, resource, finding, current, recommended, cpu, savings, key=None):
            # 'key' (resource id) is not displayed; it lets the same resource found by two analyses be counted once.
            return {'kind': kind, 'type': rtype, 'resource': resource, 'finding': finding,
                    'current': current, 'recommended': recommended, 'cpu_max': cpu, 'savings': savings,
                    'key': key or resource}

        def fetch(label, fn):
            try:
                fn()
            except Exception as e:
                warnings.append(f'{label}: {str(e)[:160]}')

        def ec2():
            for r in co.get_ec2_instance_recommendations(maxResults=100).get('instanceRecommendations', []):
                o = (r.get('recommendationOptions') or [{}])[0]
                items.append(row('Rightsizing', 'EC2 instance', r.get('instanceName') or _tail(r.get('instanceArn')),
                                 r.get('finding', ''), r.get('currentInstanceType', ''), o.get('instanceType', ''),
                                 _co_util(r.get('utilizationMetrics'), 'CPU', 'MAXIMUM'), _co_rec_savings(o),
                                 key=_tail(r.get('instanceArn'))))

        def ebs():
            for r in co.get_ebs_volume_recommendations(maxResults=100).get('volumeRecommendations', []):
                cur, o = r.get('currentConfiguration') or {}, (r.get('volumeRecommendationOptions') or [{}])[0]
                rec = o.get('configuration') or {}
                items.append(row('Rightsizing', 'EBS volume', _tail(r.get('volumeArn')), r.get('finding', ''),
                                 f"{cur.get('volumeType', '')} {cur.get('volumeSize', '')} GB",
                                 f"{rec.get('volumeType', '')} {rec.get('volumeSize', '')} GB" if rec else '',
                                 None, _co_rec_savings(o)))

        def lam():
            for r in co.get_lambda_function_recommendations(maxResults=100).get('lambdaFunctionRecommendations', []):
                o = (r.get('memorySizeRecommendationOptions') or [{}])[0]
                arn = (r.get('functionArn') or '').split(':')   # arn:aws:lambda:region:acct:function:NAME[:VERSION]
                items.append(row('Rightsizing', 'Lambda function', arn[6] if len(arn) > 6 else _tail(r.get('functionArn')),
                                 r.get('finding', ''),
                                 f"{r.get('currentMemorySize', '')} MB",
                                 f"{o.get('memorySize')} MB" if o.get('memorySize') else '', None, _co_rec_savings(o)))

        def asg():
            for r in co.get_auto_scaling_group_recommendations(maxResults=100).get('autoScalingGroupRecommendations', []):
                o = (r.get('recommendationOptions') or [{}])[0]
                items.append(row('Rightsizing', 'Auto Scaling group', r.get('autoScalingGroupName', ''),
                                 r.get('finding', ''), (r.get('currentConfiguration') or {}).get('instanceType', ''),
                                 (o.get('configuration') or {}).get('instanceType', ''), None, _co_rec_savings(o)))

        def ecs():
            for r in co.get_ecs_service_recommendations(maxResults=100).get('ecsServiceRecommendations', []):
                cur = r.get('currentServiceConfiguration') or {}
                o = (r.get('serviceRecommendationOptions') or [{}])[0]
                items.append(row('Rightsizing', 'ECS service', _tail(r.get('serviceArn')), r.get('finding', ''),
                                 f"{cur.get('cpu', '')} CPU / {cur.get('memory', '')} MB",
                                 f"{o.get('cpu', '')} CPU / {o.get('memory', '')} MB" if o.get('cpu') else '',
                                 None, _co_rec_savings(o)))

        def rds():
            for r in co.get_rds_database_recommendations(maxResults=100).get('rdsDBRecommendations', []):
                o = (r.get('instanceRecommendationOptions') or [{}])[0]
                items.append(row('Rightsizing', 'RDS database', _tail(r.get('resourceArn')), r.get('instanceFinding', ''),
                                 r.get('currentDBInstanceClass', ''), o.get('dbInstanceClass', ''), None,
                                 _co_rec_savings(o)))

        def idle():
            # GetIdleRecommendations is newer than the boto3 pinned for this app: signed JSON call.
            token = None
            for _ in range(MAX_PAGES):
                body = {'maxResults': 100}
                if token:
                    body['nextToken'] = token
                resp = _signed('compute-optimizer', region, 'POST', f'https://compute-optimizer.{region}.amazonaws.com/', {
                    'Content-Type': 'application/x-amz-json-1.0',
                    'X-Amz-Target': 'ComputeOptimizerService.GetIdleRecommendations'}, json.dumps(body))
                if resp.status_code != 200:
                    raise _HttpError(resp.status_code, 'GetIdleRecommendations', resp.text[:200])
                data = resp.json()
                for r in data.get('idleRecommendations', []):
                    items.append(row('Idle resource', r.get('resourceType', ''), r.get('resourceId') or _tail(r.get('resourceArn')),
                                     r.get('finding', ''), r.get('findingDescription', ''), 'Stop or delete if unused',
                                     _co_util(r.get('utilizationMetrics'), 'CPU', 'MAXIMUM'),
                                     _money((r.get('savingsOpportunity') or {}).get('estimatedMonthlySavings'))))
                token = data.get('nextToken')
                if not token:
                    break

        with ThreadPoolExecutor(max_workers=7) as pool:
            for label, fn in (('EC2', ec2), ('EBS', ebs), ('Lambda', lam), ('ASG', asg), ('ECS', ecs),
                              ('RDS', rds), ('Idle', idle)):
                pool.submit(fetch, label, fn)
        items.sort(key=lambda x: (x['savings'] or 0), reverse=True)
        best = {}
        for x in items:  # an idle volume can also be a rightsizing hit: count its savings once
            best[x['key']] = max(best.get(x['key'], 0), x['savings'] or 0)
        idle_n = sum(1 for x in items if x['kind'] == 'Idle resource')
        sec['metrics'] = [{'label': 'Rightsizing findings', 'value': len(items) - idle_n},
                          {'label': 'Idle resources', 'value': idle_n}]
        note = ('Partial results, failed: ' + ', '.join(warnings)) if warnings else ''
        _finish(sec, items, sum(best.values()),
                'Compute Optimizer is active but returned no recommendations for this region.', note)
        if warnings and not items:
            sec['status'], sec['message'] = 'error', note
    except Exception as e:
        _fail(sec, e)
    return sec


def _aws_exports():
    """Data Exports + legacy CUR, shared by the data-lake and billing sections."""
    out = {'exports': [], 'legacy': [], 'tables': [], 'error': None, 'legacy_error': None}
    try:
        bcm = boto3.client('bcm-data-exports', region_name='us-east-1', config=_AWS_CFG)
        out['tables'] = [t['TableName'] for t in bcm.list_tables().get('Tables', [])]
        token = None
        for _ in range(MAX_PAGES):
            r = bcm.list_exports(**({'NextToken': token} if token else {}))
            for e in r.get('Exports', []):
                d = bcm.get_export(ExportArn=e['ExportArn'])
                exp, st = d.get('Export', {}), d.get('ExportStatus') or e.get('ExportStatus') or {}
                s3 = ((exp.get('DestinationConfigurations') or {}).get('S3Destination')) or {}
                cfg = s3.get('S3OutputConfigurations') or {}
                last = st.get('LastRefreshedAt')
                out['exports'].append({
                    'name': exp.get('Name', ''),
                    'tables': list(((exp.get('DataQuery') or {}).get('TableConfigurations') or {}).keys()),
                    'format': ' / '.join(dict.fromkeys(x for x in (cfg.get('Format'), cfg.get('Compression')) if x)),
                    'cadence': (exp.get('RefreshCadence') or {}).get('Frequency', ''),
                    'destination': f"s3://{s3.get('S3Bucket', '')}/{s3.get('S3Prefix', '')}",
                    'status': st.get('StatusCode', ''),
                    'last': last.strftime('%Y-%m-%d %H:%M') if hasattr(last, 'strftime') else (last or ''),
                })
            token = r.get('NextToken')
            if not token:
                break
    except Exception as e:
        out['error'] = e
    try:
        for rd in boto3.client('cur', region_name='us-east-1', config=_AWS_CFG).describe_report_definitions().get('ReportDefinitions', []):
            out['legacy'].append({
                'name': rd.get('ReportName', ''), 'tables': ['Legacy CUR'],
                'format': ' / '.join(dict.fromkeys(x for x in (rd.get('Format'), rd.get('Compression')) if x)),
                'cadence': rd.get('TimeUnit', ''),
                'destination': f"s3://{rd.get('S3Bucket', '')}/{rd.get('S3Prefix', '')}",
                'status': 'Configured', 'last': ''})
    except Exception as e:
        out['legacy_error'] = e
    return out


_EXPORT_COLS = [_col('name', 'Export'), _col('table', 'Table'), _col('format', 'Format'),
                _col('cadence', 'Refresh'), _col('destination', 'Destination'),
                _col('status', 'Status'), _col('last', 'Last refreshed')]


def _export_rows(exports):
    return [{**e, 'table': ', '.join(e['tables'])} for e in exports]


def _aws_datalake(ex):
    sec = _section('datalake', 'AWS Data Exports (cost optimization recommendations table)',
                   'bcm-data-exports:ListExports, GetExport', 'Account-wide', list(_EXPORT_COLS))
    if ex['error']:
        return _fail(sec, ex['error'])
    rows = _export_rows([e for e in ex['exports'] if 'COST_OPTIMIZATION_RECOMMENDATIONS' in e['tables']])
    sec['metrics'] = [{'label': 'Exports in account', 'value': len(ex['exports'])}]
    return _finish(sec, rows, None,
                   'No Data Export is configured for the COST_OPTIMIZATION_RECOMMENDATIONS table '
                   f"({len(ex['exports'])} export(s) of any type exist). Available tables: {', '.join(ex['tables'])}.")


def _aws_billing(ex):
    sec = _section('billing', 'AWS Data Exports (CUR 2.0 / FOCUS)',
                   'bcm-data-exports:ListExports; cur:DescribeReportDefinitions', 'Account-wide', list(_EXPORT_COLS))
    if ex['error']:
        return _fail(sec, ex['error'])
    wanted = [e for e in ex['exports'] if any(t.startswith(('COST_AND_USAGE_REPORT', 'FOCUS')) for t in e['tables'])]
    rows = _export_rows(wanted + ex['legacy'])
    sec['metrics'] = [{'label': 'CUR 2.0 / FOCUS exports', 'value': len(wanted)},
                      {'label': 'Legacy CUR reports', 'value': len(ex['legacy'])}]
    note = f"Legacy CUR lookup failed: {ex['legacy_error']}" if ex['legacy_error'] else ''
    return _finish(sec, rows, None, 'No CUR 2.0 or FOCUS Data Export and no legacy CUR report definition '
                                    'is configured in this account.', note)


_RI_SERVICES = ('Amazon Elastic Compute Cloud - Compute', 'Amazon Relational Database Service',
                'Amazon ElastiCache', 'Amazon Redshift', 'Amazon OpenSearch Service')
_SP_NAMES = {'COMPUTE_SP': 'Compute Savings Plan', 'EC2_INSTANCE_SP': 'EC2 Instance Savings Plan',
             'SAGEMAKER_SP': 'SageMaker Savings Plan'}
_SP_QUERIES = (('COMPUTE_SP', 'ONE_YEAR'), ('COMPUTE_SP', 'THREE_YEARS'),
               ('EC2_INSTANCE_SP', 'ONE_YEAR'), ('SAGEMAKER_SP', 'ONE_YEAR'))


def _aws_commitments():
    sec = _section('commitments', 'AWS Cost Explorer (RI and Savings Plans recommendations)',
                   'ce:GetReservationPurchaseRecommendation, GetSavingsPlansPurchaseRecommendation',
                   'Account-wide, 30-day lookback, No Upfront', [
                       _col('kind', 'Commitment'), _col('what', 'What to buy'), _col('term', 'Term'),
                       _col('commit', 'Commitment', 'text'), _col('savings', 'Est. savings/mo', 'money'),
                       _col('pct', 'Savings %', 'pct'), _col('util', 'Avg utilization %', 'pct'),
                       _col('breakeven', 'Break-even (months)', 'num')])
    try:
        ce = boto3.client('ce', region_name='us-east-1', config=_AWS_CFG)
        items, errors = [], []

        def sp(sp_type, term):
            r = ce.get_savings_plans_purchase_recommendation(
                SavingsPlansType=sp_type, TermInYears=term, PaymentOption='NO_UPFRONT',
                LookbackPeriodInDays='THIRTY_DAYS').get('SavingsPlansPurchaseRecommendation') or {}
            for d in r.get('SavingsPlansPurchaseRecommendationDetails', []):
                hourly = _f(d.get('HourlyCommitmentToPurchase'))
                items.append({'kind': 'Savings Plan', 'what': _SP_NAMES.get(sp_type, sp_type),
                              'term': {'ONE_YEAR': '1 Year', 'THREE_YEARS': '3 Years'}.get(term, term),
                              'commit': f'${hourly:.4f}/hour' if hourly is not None else '',
                              'savings': _f(d.get('EstimatedMonthlySavingsAmount')),
                              'pct': _f(d.get('EstimatedSavingsPercentage')),
                              'util': _f(d.get('EstimatedAverageUtilization')), 'breakeven': None})

        def ri(service):
            r = ce.get_reservation_purchase_recommendation(
                Service=service, LookbackPeriodInDays='THIRTY_DAYS', TermInYears='ONE_YEAR',
                PaymentOption='NO_UPFRONT')
            for rec in r.get('Recommendations', []):
                for d in rec.get('RecommendationDetails', []):
                    inst = next(iter((d.get('InstanceDetails') or {}).values()), {}) or {}
                    what = ' '.join(str(inst[k]) for k in ('InstanceType', 'NodeType', 'Family', 'DatabaseEngine', 'Region')
                                    if inst.get(k))
                    items.append({'kind': 'Reserved Instance', 'what': f'{service.replace("Amazon ", "")}: {what}'.strip(': '),
                                  'term': '1 Year',
                                  'commit': f"{d.get('RecommendedNumberOfInstancesToPurchase', '')} instance(s)",
                                  'savings': _f(d.get('EstimatedMonthlySavingsAmount')),
                                  'pct': _f(d.get('EstimatedMonthlySavingsPercentage')),
                                  'util': _f(d.get('AverageUtilization')),
                                  'breakeven': _f(d.get('EstimatedBreakEvenInMonths'))})

        def guarded(label, fn, *a):
            try:
                fn(*a)
            except Exception as e:
                errors.append((label, e))

        with ThreadPoolExecutor(max_workers=5) as pool:
            for t in _SP_QUERIES:
                pool.submit(guarded, f'SP {t[0]} {t[1]}', sp, *t)
            for s in _RI_SERVICES:
                pool.submit(guarded, f'RI {s}', ri, s)
        items.sort(key=lambda x: x['savings'] or 0, reverse=True)
        queried = len(_SP_QUERIES) + len(_RI_SERVICES)
        sec['metrics'] = [{'label': 'Recommendation queries', 'value': f'{queried - len(errors)}/{queried} succeeded'}]
        if errors and len(errors) == queried:
            return _fail(sec, errors[0][1])
        note = ('Failed: ' + '; '.join(f'{l} ({type(e).__name__})' for l, e in errors)) if errors else ''
        _finish(sec, items, sum(x['savings'] or 0 for x in items),
                'Cost Explorer returned no Savings Plan or Reserved Instance purchase recommendations '
                '(none are generated when there is no eligible steady usage).', note)
    except Exception as e:
        _fail(sec, e)
    return sec


def _aws_bestpractice():
    sec = _section('bestpractice', 'AWS Trusted Advisor', 'trustedadvisor:ListRecommendations (cost_optimizing)',
                   'Account-wide', [_col('name', 'Check'), _col('status', 'Status'), _col('services', 'Services'),
                                    _col('errors', 'Resources flagged', 'num'),
                                    _col('savings', 'Est. savings/mo', 'money'), _col('updated', 'Last updated')])
    try:
        items, token = [], None
        for _ in range(MAX_PAGES):
            url = 'https://trustedadvisor.us-east-1.api.aws/v1/recommendations?pillar=cost_optimizing&maxResults=100'
            if token:
                url += f'&nextToken={requests.utils.quote(token, safe="")}'
            resp = _signed('trustedadvisor', 'us-east-1', 'GET', url)
            if resp.status_code != 200:
                try:
                    msg = resp.json().get('message', resp.text)
                except ValueError:
                    msg = resp.text
                raise _HttpError(resp.status_code, 'TrustedAdvisor', str(msg).strip()[:200])
            data = resp.json()
            for r in data.get('recommendationSummaries', []):
                agg = r.get('resourcesAggregates') or {}
                co = ((r.get('pillarSpecificAggregates') or {}).get('costOptimizing')) or {}
                items.append({'name': r.get('name', ''), 'status': r.get('status', ''),
                              'services': ', '.join(r.get('awsServices') or []),
                              'errors': (agg.get('errorCount') or 0) + (agg.get('warningCount') or 0),
                              'savings': _f(co.get('estimatedMonthlySavings')),
                              'updated': str(r.get('lastUpdatedAt', ''))[:19]})
            token = data.get('nextToken')
            if not token:
                break
        items.sort(key=lambda x: x['savings'] or 0, reverse=True)
        _finish(sec, items, sum(x['savings'] or 0 for x in items),
                'Trusted Advisor returned no cost optimization recommendations.')
    except Exception as e:
        _fail(sec, e, 'Full Trusted Advisor checks require a Business, Enterprise On-Ramp or Enterprise Support plan.')
    return sec


def _aws_utilization(region):
    sec = _section('utilization', 'Amazon CloudWatch (+ CloudWatch agent for memory)',
                   'cloudwatch:GetMetricData (AWS/EC2, CWAgent)', f'Region {region}, last {UTIL_DAYS} days', [
                       _col('name', 'Instance'), _col('type', 'Type'), _col('state', 'State'),
                       _col('cpu_avg', 'CPU avg %', 'pct'), _col('cpu_max', 'CPU max %', 'pct'),
                       _col('mem_avg', 'Memory avg %', 'pct'), _col('signal', 'Signal')])
    try:
        ec2 = boto3.client('ec2', region_name=region, config=_AWS_CFG)
        cw = boto3.client('cloudwatch', region_name=region, config=_AWS_CFG)
        instances = []
        for page in ec2.get_paginator('describe_instances').paginate():
            for res in page['Reservations']:
                for i in res['Instances']:
                    name = next((t['Value'] for t in i.get('Tags', []) if t['Key'] == 'Name'), '')
                    instances.append({'id': i['InstanceId'], 'name': name or i['InstanceId'],
                                      'type': i['InstanceType'], 'state': i['State']['Name']})
        running = [i for i in instances if i['state'] == 'running']
        end = datetime.utcnow()
        start = end - timedelta(days=UTIL_DAYS)
        mem_dims = {}
        for metric in ('mem_used_percent', 'Memory % Committed Bytes In Use'):
            for page in cw.get_paginator('list_metrics').paginate(Namespace='CWAgent', MetricName=metric):
                for m in page['Metrics']:
                    iid = next((d['Value'] for d in m['Dimensions'] if d['Name'] == 'InstanceId'), None)
                    if iid:
                        mem_dims.setdefault(iid, (metric, m['Dimensions']))
        queries, owner = [], {}
        for n, inst in enumerate(running):
            dims = [{'Name': 'InstanceId', 'Value': inst['id']}]
            for stat, tag in (('Average', 'a'), ('Maximum', 'x')):
                qid = f'cpu{tag}{n}'
                owner[qid] = (inst['id'], f'cpu_{"avg" if tag == "a" else "max"}')
                queries.append({'Id': qid, 'MetricStat': {'Metric': {'Namespace': 'AWS/EC2', 'MetricName': 'CPUUtilization',
                                'Dimensions': dims}, 'Period': 3600, 'Stat': stat}, 'ReturnData': True})
            if inst['id'] in mem_dims:
                metric, mdims = mem_dims[inst['id']]
                qid = f'mem{n}'
                owner[qid] = (inst['id'], 'mem_avg')
                queries.append({'Id': qid, 'MetricStat': {'Metric': {'Namespace': 'CWAgent', 'MetricName': metric,
                                'Dimensions': mdims}, 'Period': 3600, 'Stat': 'Average'}, 'ReturnData': True})
        values = {}
        for k in range(0, len(queries), 400):
            token = None
            while True:
                kw = {'MetricDataQueries': queries[k:k + 400], 'StartTime': start, 'EndTime': end}
                if token:
                    kw['NextToken'] = token
                r = cw.get_metric_data(**kw)
                for res in r['MetricDataResults']:
                    values.setdefault(res['Id'], []).extend(res['Values'])
                token = r.get('NextToken')
                if not token:
                    break
        items, with_mem = [], 0
        for inst in instances:
            row = {'name': inst['name'], 'type': inst['type'], 'state': inst['state'],
                   'cpu_avg': None, 'cpu_max': None, 'mem_avg': None, 'signal': ''}
            for qid, (iid, field) in owner.items():
                vals = values.get(qid) or []
                if iid == inst['id'] and vals:
                    row[field] = round((max(vals) if field == 'cpu_max' else sum(vals) / len(vals)), 2)
            if row['mem_avg'] is not None:
                with_mem += 1
            if row['cpu_max'] is not None and row['cpu_max'] < LOW_CPU_MAX_PCT:
                row['signal'] = f'Low CPU (max < {LOW_CPU_MAX_PCT:.0f}%)'
            elif inst['state'] != 'running':
                row['signal'] = 'Not running'
            items.append(row)
        sec['metrics'] = [{'label': 'Instances', 'value': len(instances)}, {'label': 'Running', 'value': len(running)},
                          {'label': 'With memory data (CWAgent)', 'value': with_mem}]
        note = ''
        if running and not with_mem:
            note = 'No CloudWatch agent memory metrics (CWAgent namespace) were found; install the CloudWatch agent to see memory utilization.'
        _finish(sec, items, None, f'No EC2 instances found in {region}.', note)
    except Exception as e:
        _fail(sec, e)
    return sec


def collect_aws(region):
    """Collect all seven sections for AWS. Never raises."""
    started = time.time()
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            f_exports = pool.submit(_aws_exports)
            f = {
                'aggregated': pool.submit(_aws_aggregated, region),
                'rightsizing': pool.submit(_aws_rightsizing, region),
                'commitments': pool.submit(_aws_commitments),
                'bestpractice': pool.submit(_aws_bestpractice),
                'utilization': pool.submit(_aws_utilization, region),
            }
            ex = f_exports.result()
            f['datalake'] = pool.submit(_aws_datalake, ex)
            f['billing'] = pool.submit(_aws_billing, ex)
            sections = [f[sid].result() for sid, _ in NEEDS]
    except Exception as e:  # defensive: orchestration itself failed
        sections = []
        for sid, need in NEEDS:
            s = _section(sid, 'AWS', '', '', [])
            _fail(s, e)
            sections.append(s)
    return {'provider': 'aws', 'region': region, 'collected_at': datetime.utcnow().isoformat() + 'Z',
            'duration_s': round(time.time() - started, 1), 'sections': sections}


# --------------------------------------------------------------------------
# Azure
# --------------------------------------------------------------------------
class _Azure:
    """Thin authenticated client over the collector's token + retry helpers."""

    def __init__(self, sub, headers, request):
        self.sub, self._headers, self._request = sub, headers, request

    def call(self, method, url, **kw):
        resp = self._request(method, url, headers=self._headers(), **kw)
        if resp.status_code >= 400:
            try:
                err = resp.json().get('error', {})
                raise _HttpError(resp.status_code, err.get('code', ''), str(err.get('message', resp.text))[:240])
            except ValueError:
                raise _HttpError(resp.status_code, '', resp.text[:240])
        return resp.json() if resp.content else {}

    def pages(self, url, **kw):
        out = []
        for _ in range(MAX_PAGES):
            data = self.call('GET', url, **kw)
            out.extend(data.get('value') or [])
            url = data.get('nextLink')
            if not url:
                break
        return out

    def sub_url(self, provider_path, api, extra=''):
        return f'{AZURE_MGMT}/subscriptions/{self.sub}/providers/{provider_path}?api-version={api}{extra}'


def _adv_item(props, rid=''):
    ext = props.get('extendedProperties') or {}
    short = props.get('shortDescription') or {}
    return {'resource': props.get('impactedValue', ''), 'type': props.get('impactedField', ''),
            'problem': short.get('problem', ''), 'solution': short.get('solution', ''),
            'impact': props.get('impact', ''), 'savings': _f(ext.get('savingsAmount')),
            'annual': _f(ext.get('annualSavingsAmount')), 'currency': ext.get('savingsCurrency') or '',
            'updated': str(props.get('lastUpdated', ''))[:19], 'ext': ext}


def _azure_advisor_cost(az):
    return [_adv_item(v.get('properties') or {}) for v in az.pages(
        az.sub_url('Microsoft.Advisor/recommendations', ADVISOR_API, "&$filter=Category eq 'Cost'"))
        if ((v.get('properties') or {}).get('category') or '').lower() == 'cost']


def _az_currency(items):
    cur = {i['currency'] for i in items if i.get('currency')}
    return cur.pop() if len(cur) == 1 else ''


def _azure_aggregated(az, advisor):
    sec = _section('aggregated', 'Azure Advisor (Cost)', 'Microsoft.Advisor/recommendations (Category = Cost)',
                   'Subscription-wide', [
                       _col('resource', 'Resource'), _col('type', 'Type'), _col('problem', 'Problem'),
                       _col('solution', 'Recommended action'), _col('impact', 'Impact'),
                       _col('savings', 'Savings/mo', 'money'), _col('annual', 'Savings/yr', 'money')])
    if isinstance(advisor, Exception):
        return _fail(sec, advisor)
    items = sorted(advisor, key=lambda x: x['savings'] or 0, reverse=True)
    sec['currency'] = _az_currency(items)
    return _finish(sec, items, sum(x['savings'] or 0 for x in items),
                   'Azure Advisor returned no Cost recommendations for this subscription.')


_METRIC_KEYS = ('maxcpup95', 'maxmemoryp95', 'maxtotalnetworkp95', 'cputhreshold', 'memorythreshold')
_SKU_KEYS = ('currentsku', 'targetsku', 'recommendedsku')


def _ext_get(ext, *names):
    low = {k.lower(): v for k, v in ext.items()}
    for n in names:
        if n.lower() in low:
            return low[n.lower()]
    return None


def _azure_rightsizing(az, advisor):
    sec = _section('rightsizing', 'Azure Advisor (using Azure Monitor metrics)',
                   'Microsoft.Advisor/recommendations (utilization-based)', 'Subscription-wide', [
                       _col('resource', 'Resource'), _col('solution', 'Recommended action'),
                       _col('current', 'Current SKU'), _col('target', 'Target SKU'),
                       _col('cpu', 'CPU P95 %', 'pct'), _col('mem', 'Memory P95 %', 'pct'),
                       _col('net', 'Network P95', 'num'), _col('savings', 'Savings/mo', 'money')])
    if isinstance(advisor, Exception):
        return _fail(sec, advisor)
    items = []
    for a in advisor:
        ext = a['ext']
        low = {k.lower() for k in ext}
        if not (low & set(_METRIC_KEYS) or low & set(_SKU_KEYS)):
            continue  # not a metrics-based rightsizing / shutdown recommendation
        items.append({'resource': a['resource'], 'solution': a['solution'],
                      'current': _ext_get(ext, 'currentSku') or '', 'target': _ext_get(ext, 'targetSku', 'recommendedSku') or '',
                      'cpu': _f(_ext_get(ext, 'MaxCpuP95')), 'mem': _f(_ext_get(ext, 'MaxMemoryP95')),
                      'net': _f(_ext_get(ext, 'MaxTotalNetworkP95')), 'savings': a['savings'], 'currency': a['currency']})
    items.sort(key=lambda x: x['savings'] or 0, reverse=True)
    sec['currency'] = _az_currency(items)
    return _finish(sec, items, sum(x['savings'] or 0 for x in items),
                   f'Azure Advisor returned {len(advisor)} cost recommendation(s), none based on Azure Monitor '
                   'utilization metrics (no rightsizing or shutdown findings).')


def _azure_datalake(az):
    sec = _section('datalake', 'Azure Resource Graph (advisorresources)',
                   'Microsoft.ResourceGraph/resources: advisorresources', 'Subscription-wide', [
                       _col('resource', 'Resource'), _col('type', 'Type'), _col('problem', 'Problem'),
                       _col('impact', 'Impact'), _col('savings', 'Savings/mo', 'money'), _col('updated', 'Last updated')])
    query = ("advisorresources | where type =~ 'microsoft.advisor/recommendations' "
             "| where tostring(properties.category) =~ 'Cost' "
             "| project impactedValue=tostring(properties.impactedValue), impactedField=tostring(properties.impactedField), "
             "problem=tostring(properties.shortDescription.problem), impact=tostring(properties.impact), "
             "savings=tostring(properties.extendedProperties.savingsAmount), "
             "currency=tostring(properties.extendedProperties.savingsCurrency), "
             "updated=tostring(properties.lastUpdated)")
    try:
        items, skip, total = [], None, 0
        for _ in range(MAX_PAGES):
            body = {'subscriptions': [az.sub], 'query': query, 'options': {'$top': 1000, 'resultFormat': 'objectArray'}}
            if skip:
                body['options']['$skipToken'] = skip
            data = az.call('POST', f'{AZURE_MGMT}/providers/Microsoft.ResourceGraph/resources?api-version={ARG_API}', json=body)
            total = data.get('totalRecords', total)
            for r in data.get('data') or []:
                items.append({'resource': r.get('impactedValue', ''), 'type': r.get('impactedField', ''),
                              'problem': r.get('problem', ''), 'impact': r.get('impact', ''),
                              'savings': _f(r.get('savings')), 'currency': r.get('currency', ''),
                              'updated': str(r.get('updated', ''))[:19]})
            skip = data.get('$skipToken')
            if not skip:
                break
        items.sort(key=lambda x: x['savings'] or 0, reverse=True)
        sec['currency'] = _az_currency(items)
        sec['metrics'] = [{'label': 'Records in Resource Graph', 'value': total}]
        _finish(sec, items, sum(x['savings'] or 0 for x in items),
                'Resource Graph (advisorresources) holds no Cost recommendations for this subscription.')
    except Exception as e:
        _fail(sec, e)
    return sec


def _azure_commitments(az):
    sec = _section('commitments', 'Azure Cost Management (reservation and savings plan recommendations)',
                   'Microsoft.Consumption/reservationRecommendations; Microsoft.CostManagement/benefitRecommendations',
                   'Subscription scope', [
                       _col('kind', 'Commitment'), _col('what', 'What to buy'), _col('term', 'Term'),
                       _col('commit', 'Quantity / commitment'), _col('without', 'Cost without commitment', 'money'),
                       _col('with', 'Cost with commitment', 'money'), _col('savings', 'Net savings', 'money'),
                       _col('lookback', 'Look-back')])
    items, errors = [], []
    try:
        for v in az.pages(az.sub_url('Microsoft.Consumption/reservationRecommendations', CONSUMPTION_API)):
            p = v.get('properties') or {}
            sku = p.get('skuName') or p.get('normalizedSize') or p.get('instanceFlexibilityGroup') or ''
            items.append({'kind': 'Reservation', 'what': f"{p.get('resourceType', '')} {sku}".strip(),
                          'term': p.get('term', ''), 'commit': f"{p.get('recommendedQuantity', '')} unit(s)",
                          'without': _f(p.get('costWithNoReservedInstances')),
                          'with': _f(p.get('totalCostWithReservedInstances')), 'savings': _f(p.get('netSavings')),
                          'lookback': p.get('lookBackPeriod', '')})
    except Exception as e:
        errors.append(('Reservations', e))
    try:
        for v in az.pages(az.sub_url('Microsoft.CostManagement/benefitRecommendations', BENEFIT_API)):
            p = v.get('properties') or {}
            d = p.get('recommendationDetails') or {}
            amt = _f(d.get('commitmentAmount'))
            items.append({'kind': 'Savings plan', 'what': p.get('armSkuName') or p.get('commitmentGranularity') or 'Compute',
                          'term': p.get('term', ''), 'commit': f'{amt}/hour' if amt is not None else '',
                          'without': _f(p.get('costWithoutBenefit')),
                          'with': _f(d.get('benefitCost')) if d.get('benefitCost') is not None else None,
                          'savings': _f(d.get('savingsAmount')), 'lookback': p.get('lookBackPeriod', '')})
    except Exception as e:
        errors.append(('Savings plans', e))
    sec['currency'] = ''
    if errors and len(errors) == 2:
        return _fail(sec, errors[0][1])
    note = ('Failed: ' + '; '.join(f'{l} ({e})' for l, e in errors)) if errors else ''
    return _finish(sec, items, None, 'Azure returned no reservation or savings plan purchase recommendations '
                                     'for this subscription.', note)


def _azure_billing(az):
    sec = _section('billing', 'Azure Cost Management exports (cost details / FOCUS)',
                   'Microsoft.CostManagement/exports', 'Subscription scope', [
                       _col('name', 'Export'), _col('type', 'Dataset'), _col('timeframe', 'Timeframe'),
                       _col('recurrence', 'Recurrence'), _col('status', 'Schedule'),
                       _col('destination', 'Destination'), _col('lastrun', 'Last run')])
    try:
        items = []
        for v in az.pages(az.sub_url('Microsoft.CostManagement/exports', EXPORTS_API, '&$expand=runHistory')):
            p = v.get('properties') or {}
            sched, dfn = p.get('schedule') or {}, p.get('definition') or {}
            dest = (p.get('deliveryInfo') or {}).get('destination') or {}
            runs = ((p.get('runHistory') or {}).get('value')) or []
            last = (runs[-1].get('properties') or {}) if runs else {}
            items.append({'name': v.get('name', ''), 'type': dfn.get('type', ''), 'timeframe': dfn.get('timeframe', ''),
                          'recurrence': sched.get('recurrence', 'One-time'), 'status': sched.get('status', ''),
                          'destination': f"{_tail(dest.get('resourceId', ''))}/{dest.get('container', '')}/{dest.get('rootFolderPath', '')}",
                          'lastrun': f"{last.get('status', '')} {str(last.get('processingEndTime', ''))[:19]}".strip()})
        _finish(sec, items, None, 'No Cost Management exports (cost details or FOCUS) are configured for this subscription.')
    except Exception as e:
        _fail(sec, e)
    return sec


def _azure_bestpractice(az):
    sec = _section('bestpractice', 'Azure Advisor score and Cost Optimization workbook',
                   'Microsoft.Advisor/advisorScore; Microsoft.Insights/workbooks', 'Subscription-wide', [
                       _col('item', 'Item'), _col('score', 'Score %', 'pct'), _col('potential', 'Potential score increase', 'pct'),
                       _col('impacted', 'Impacted resources', 'num'), _col('date', 'As of')])
    items, notes = [], []
    try:
        for v in az.pages(az.sub_url('Microsoft.Advisor/advisorScore', ADVISOR_API)):
            s = (v.get('properties') or {}).get('lastRefreshedScore') or {}
            items.append({'item': f"Advisor score: {v.get('name', '')}", 'score': _f(s.get('score')),
                          'potential': _f(s.get('potentialScoreIncrease')),
                          'impacted': _f(s.get('impactedResourceCount')), 'date': str(s.get('date', ''))[:10]})
    except Exception as e:
        return _fail(sec, e)
    try:
        for v in az.pages(az.sub_url('Microsoft.Insights/workbooks', WORKBOOKS_API, '&category=workbook')):
            name = (v.get('properties') or {}).get('displayName', '')
            if 'cost' in name.lower():
                items.append({'item': f'Workbook: {name}', 'score': None, 'potential': None, 'impacted': None,
                              'date': str((v.get('properties') or {}).get('timeModified', ''))[:10]})
    except Exception as e:
        notes.append(f'Workbook lookup failed: {e}')
    notes.append('The Cost Optimization workbook itself is a portal visual (Advisor > Workbooks); '
                 'only saved workbooks in this subscription are listed.')
    return _finish(sec, items, None, 'Advisor returned no score yet and no saved cost workbook was found. ' + ' '.join(notes),
                   ' '.join(notes))


def _azure_utilization(az, region):
    sec = _section('utilization', 'Azure Monitor (+ Azure Monitor Agent for guest memory)',
                   'Microsoft.Compute/virtualMachines; Microsoft.Insights/metrics', f'Region {region}, last {UTIL_DAYS} days', [
                       _col('name', 'VM'), _col('size', 'Size'), _col('power', 'Power state'),
                       _col('cpu_avg', 'CPU avg %', 'pct'), _col('cpu_max', 'CPU max %', 'pct'),
                       _col('mem_gb', 'Available memory avg (GB)', 'num'), _col('ama', 'Monitor Agent'),
                       _col('signal', 'Signal')])
    try:
        want = (region or '').replace(' ', '').lower()
        vms = [v for v in az.pages(az.sub_url('Microsoft.Compute/virtualMachines', COMPUTE_API))
               if (v.get('location') or '').replace(' ', '').lower() == want]
        power = {}
        for v in az.pages(az.sub_url('Microsoft.Compute/virtualMachines', COMPUTE_API, '&statusOnly=true')):
            st = [s.get('code', '') for s in ((v.get('properties') or {}).get('instanceView') or {}).get('statuses', [])]
            power[(v.get('id') or '').lower()] = next((s.split('/', 1)[1] for s in st if s.startswith('PowerState/')), '')
        end = datetime.utcnow()
        span = f"{(end - timedelta(days=UTIL_DAYS)).strftime('%Y-%m-%dT%H:%M:%SZ')}/{end.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        items, with_ama = [], 0
        for v in vms[:50]:
            vid = v['id']
            row = {'name': v.get('name', ''), 'size': ((v.get('properties') or {}).get('hardwareProfile') or {}).get('vmSize', ''),
                   'power': power.get(vid.lower(), ''), 'cpu_avg': None, 'cpu_max': None, 'mem_gb': None,
                   'ama': 'Unknown', 'signal': ''}
            try:
                m = az.call('GET', f'{AZURE_MGMT}{vid}/providers/microsoft.insights/metrics?api-version={METRICS_API}'
                                   f'&metricnames=Percentage CPU,Available Memory Bytes&timespan={span}&interval=PT1H'
                                   '&aggregation=Average,Maximum')
                for met in m.get('value') or []:
                    pts = [p for ts in met.get('timeseries') or [] for p in ts.get('data') or []]
                    avgs = [p['average'] for p in pts if p.get('average') is not None]
                    maxs = [p['maximum'] for p in pts if p.get('maximum') is not None]
                    nm = (met.get('name') or {}).get('value')
                    if nm == 'Percentage CPU' and avgs:
                        row['cpu_avg'], row['cpu_max'] = round(sum(avgs) / len(avgs), 2), round(max(maxs), 2)
                    elif nm == 'Available Memory Bytes' and avgs:
                        row['mem_gb'] = round(sum(avgs) / len(avgs) / 1024 ** 3, 2)
            except Exception as e:
                row['signal'] = f'Metrics unavailable: {e}'[:120]
            try:
                exts = az.pages(f'{AZURE_MGMT}{vid}/extensions?api-version={COMPUTE_API}')
                def is_ama(ext):
                    kind = ((ext.get('properties') or {}).get('type') or '').lower()
                    return 'azuremonitor' in kind and 'agent' in kind or 'azuremonitoragent' in (ext.get('name') or '').lower()
                has = any(is_ama(e) for e in exts)
                row['ama'] = 'Installed' if has else 'Not installed'
                with_ama += 1 if has else 0
            except Exception:
                pass
            if row['cpu_max'] is not None and row['cpu_max'] < LOW_CPU_MAX_PCT:
                row['signal'] = f'Low CPU (max < {LOW_CPU_MAX_PCT:.0f}%)'
            items.append(row)
        sec['metrics'] = [{'label': 'VMs in region', 'value': len(vms)}, {'label': 'With Azure Monitor Agent', 'value': with_ama}]
        _finish(sec, items, None, f'No virtual machines found in {region} for this subscription, so there are no VM '
                                  'utilization metrics to read.',
                'Guest-level memory (Azure Monitor Agent) lands in Log Analytics and is not queried here; '
                'the memory column is the host-reported Available Memory Bytes platform metric.')
    except Exception as e:
        _fail(sec, e)
    return sec


def collect_azure(sub, headers, request, region):
    """Collect all seven sections for Azure. Never raises."""
    started = time.time()
    az = _Azure(sub, headers, request)
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            f_adv = pool.submit(_azure_advisor_cost, az)
            f = {'datalake': pool.submit(_azure_datalake, az),
                 'commitments': pool.submit(_azure_commitments, az),
                 'billing': pool.submit(_azure_billing, az),
                 'bestpractice': pool.submit(_azure_bestpractice, az),
                 'utilization': pool.submit(_azure_utilization, az, region)}
            try:
                advisor = f_adv.result()
            except Exception as e:
                advisor = e
            f['aggregated'] = pool.submit(_azure_aggregated, az, advisor)
            f['rightsizing'] = pool.submit(_azure_rightsizing, az, advisor)
            sections = [f[sid].result() for sid, _ in NEEDS]
    except Exception as e:
        sections = []
        for sid, need in NEEDS:
            s = _section(sid, 'Azure', '', '', [])
            _fail(s, e)
            sections.append(s)
    return {'provider': 'azure', 'region': region, 'collected_at': datetime.utcnow().isoformat() + 'Z',
            'duration_s': round(time.time() - started, 1), 'sections': sections}
