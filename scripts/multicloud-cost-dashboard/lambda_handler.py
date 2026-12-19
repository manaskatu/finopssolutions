"""AWS Lambda entry point for the serverless deployment.

* HTTP requests (Lambda function URL behind CloudFront, payload format 2.0) are
  handed to the unchanged Flask app through apig-wsgi.
* {"task": "remediation_generate", ...} events are the asynchronous background
  jobs started by remediation_engine.start_generation() in S3 mode.
"""
from apig_wsgi import make_lambda_handler

import app as dashboard

_http = make_lambda_handler(dashboard.app, binary_support=True)


def handler(event, context):
    if isinstance(event, dict) and event.get('task') == 'remediation_generate':
        import remediation_engine
        remediation_engine.run_generation_task(event, dashboard.DATA_DIR)
        return {'status': 'done', 'region': event.get('region')}
    if isinstance(event, dict) and event.get('task') == 'refresh_check':
        return _refresh_check(event)
    return _http(event, context)


def _refresh_check(event):
    """Operator task (direct IAM invoke only): run the same collection as the
    Refresh Data button for one provider/region, save the snapshot, and return
    a per-section summary (populated flag and any error text; no cost data)."""
    provider = event.get('provider', 'aws')
    region = event.get('region') or dashboard.DEFAULT_REGION_BY_PROVIDER.get(provider, dashboard.DEFAULT_REGION)
    data = dashboard.collect_for(provider, region)
    if event.get('save', True):
        dashboard.save_snapshot(data, region, provider)
    sections = {}
    for key, val in data.items():
        errs = []
        if isinstance(val, dict):
            if val.get('error'):
                errs.append(str(val['error'])[:200])
            for e in (val.get('errors') or []):
                errs.append(str(e)[:200])
            for sub in val.values():
                if isinstance(sub, dict) and sub.get('error'):
                    errs.append(str(sub['error'])[:200])
        populated = bool(val) if not isinstance(val, (int, float, str)) else True
        sections[key] = {'populated': populated, 'errors': errs[:5]}
    return {'status': 'success', 'provider': provider, 'region': region,
            'collected_at': data.get('collected_at'), 'sections': sections}
