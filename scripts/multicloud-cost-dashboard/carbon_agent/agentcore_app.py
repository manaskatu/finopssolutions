"""'Carbon Emissions' agent - Amazon Bedrock AgentCore Runtime entrypoint.

POST /invocations {"region": "us-east-1"}

1. Collects live AWS carbon, energy, cost and optimization data (carbon_model.py).
2. Asks Amazon Nova Pro for an optimization analysis grounded on that data:
   every recommendation must cite evidence ids that exist in the data, and every
   number the model writes must appear in the data it was given. Ungrounded output
   is sent back for correction.
3. Savings and carbon figures shown per recommendation are attached by code from
   the cited evidence, never taken from the model's text.
"""
import json
import os
import re
import time
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from bedrock_agentcore.runtime import BedrockAgentCoreApp

import carbon_model

MODEL_ID = os.environ.get('BEDROCK_MODEL_ID', 'us.amazon.nova-pro-v1:0')
MODEL_REGION = os.environ.get('BEDROCK_REGION', 'us-east-1')
MAX_ATTEMPTS = 3
REGION_RE = re.compile(r'^[a-z]{2}(-[a-z]+)+-\d$')

_bedrock = boto3.client('bedrock-runtime', region_name=MODEL_REGION,
                        config=Config(retries={'max_attempts': 8, 'mode': 'adaptive'}, read_timeout=120))

SYSTEM = (
    "You are a cloud sustainability (GreenOps) and FinOps analyst. You receive LIVE data for one AWS "
    "account: reported carbon emissions from the AWS Sustainability API, a per-host energy estimate that "
    "follows the Dynatrace carbon.measurement model, gross usage cost, and AWS Compute Optimizer findings "
    "(the EVIDENCE list).\n"
    "Rules:\n"
    "1. Use only the data provided. Do not invent resources, metrics, prices, percentages or savings.\n"
    "2. Every number you write must be copied exactly from the data. Prefer no numbers over new ones; never "
    "compute new totals, percentages or projections.\n"
    "3. Each recommendation must cite one or more evidence_ids. Use EVIDENCE ids for Compute Optimizer "
    "findings, HOST:<instance_id> for a host in the energy model, and the data keys REPORTED, BY_SERVICE, "
    "BY_REGION, INTENSITY or COST for account-level observations.\n"
    "4. Only recommend actions the data supports: e.g. idle or low-utilization hosts (high wasted energy), "
    "rightsizing or Graviton targets from Compute Optimizer, regional carbon intensity, emission trend.\n"
    "5. Distinguish reported emissions (authoritative, AWS) from the estimate (model).\n"
    "5a. If a host's compute_optimizer_finding is OPTIMIZED, do not recommend rightsizing it; for low average CPU "
    "with high wasted energy recommend scheduling (stop when unused) instead. Do not recommend changes to hosts "
    "whose state is stopped other than reviewing whether they are still needed.\n"
    "6. Be concise. Respond ONLY by calling submit_analysis."
)
SCHEMA = {
    'type': 'object',
    'properties': {
        'summary': {'type': 'string', 'description': '2-3 sentence overview of the carbon and energy position'},
        'insights': {'type': 'array', 'items': {'type': 'object', 'properties': {
            'text': {'type': 'string'}, 'evidence_ids': {'type': 'array', 'items': {'type': 'string'}}},
            'required': ['text', 'evidence_ids']}},
        'recommendations': {'type': 'array', 'items': {'type': 'object', 'properties': {
            'title': {'type': 'string'},
            'category': {'type': 'string', 'enum': ['Idle resources', 'Rightsizing', 'Graviton migration',
                                                    'Scheduling', 'Region selection', 'Storage', 'Visibility']},
            'priority': {'type': 'string', 'enum': ['HIGH', 'MEDIUM', 'LOW']},
            'action': {'type': 'string', 'description': 'What to do'},
            'rationale': {'type': 'string', 'description': 'Why, citing the data'},
            'evidence_ids': {'type': 'array', 'items': {'type': 'string'}}},
            'required': ['title', 'category', 'priority', 'action', 'rationale', 'evidence_ids']}},
    },
    'required': ['summary', 'insights', 'recommendations'],
}
TOOLS = {'tools': [{'toolSpec': {'name': 'submit_analysis', 'description': 'Submit the analysis.',
                                 'inputSchema': {'json': SCHEMA}}}],
         'toolChoice': {'tool': {'name': 'submit_analysis'}}}


def build_facts(data):
    """Compact, model-facing view of the live data plus the set of citable ids."""
    rep, en, opt, cost = data['reported'], data['energy'], data['optimization'], data['cost']
    ids = {'REPORTED', 'BY_SERVICE', 'BY_REGION', 'INTENSITY', 'COST'}
    hosts = []
    findings = opt.get('ec2_findings') or {}
    for h in en.get('hosts', []):
        ids.add('HOST:' + h['instance_id'])
        row = {k: h.get(k) for k in ('instance_id', 'host', 'instance_type', 'state', 'arch', 'vcpus',
                                      'cpu_avg_pct', 'cpu_max_pct', 'energy.measurement.total',
                                      'energy.measurement.total_wasted', 'wasted_share_pct',
                                      'carbon.emissions', 'monthly_kwh', 'monthly_co2e_kg', 'note')
               if h.get(k) is not None}
        if h['instance_id'] in findings:
            row['compute_optimizer_finding'] = findings[h['instance_id']]
        hosts.append(row)
    evidence = []
    for i in opt.get('items', []):
        ids.add(i['id'])
        evidence.append({k: v for k, v in i.items() if v not in (None, '')})
    facts = {
        'REPORTED': {k: rep.get(k) for k in ('status', 'message', 'latest_month', 'latest', 'trailing_12', 'model_version')},
        'MONTHLY_LBM_KG': [[m['month'], m.get('lbm')] for m in rep.get('monthly', [])[-12:]],
        'BY_SERVICE': rep.get('by_service'), 'BY_REGION': (rep.get('by_region') or [])[:8],
        'INTENSITY': {'aws.region': en.get('region'), 'carbon.intensity_g_per_kwh': en.get('carbon.intensity'),
                      'energy.pue': carbon_model.AWS_PUE, 'cpu_idle_threshold_pct': carbon_model.CPU_IDLE_THRESHOLD_PCT},
        'COST': {'status': cost.get('status'),
                 'gross_usage_cost_usd_by_month': dict(list((cost.get('by_month') or {}).items())[-6:]),
                 'g_co2e_per_usd_by_month': {m['month']: m.get('g_co2e_per_usd') for m in rep.get('monthly', [])[-6:]
                                             if m.get('g_co2e_per_usd') is not None}},
        'ENERGY_TOTALS_7D': en.get('totals'), 'HOSTS': hosts,
        'EVIDENCE': evidence, 'OPTIMIZATION_STATUS': {'status': opt.get('status'), 'message': opt.get('message')},
        'units': {'emissions': 'kgCO2e', 'host energy': 'Wh over the measured window', 'carbon.emissions': 'gCO2e'},
    }
    return facts, ids


_NUM = re.compile(r'(?<![\w.])-?\d+(?:[.,]\d+)?')


def _numbers_in(text):
    return {n.replace(',', '') for n in _NUM.findall(text or '')}


def _allowed_numbers(facts_text):
    allowed = set()
    for n in _numbers_in(facts_text):
        allowed.add(n)
        try:
            f = float(n)
            allowed.update({str(int(f)) if f == int(f) else n, f'{f:.1f}', f'{f:.2f}', f'{f:.3f}'})
        except ValueError:
            pass
    return allowed


def validate(analysis, ids, allowed):
    problems = []
    texts = [analysis.get('summary', '')]
    for i, ins in enumerate(analysis.get('insights') or []):
        texts.append(ins.get('text', ''))
        bad = [e for e in ins.get('evidence_ids') or [] if e not in ids]
        if bad:
            problems.append(f'insights[{i}] cites unknown evidence ids {bad}')
    recs = analysis.get('recommendations') or []
    for i, r in enumerate(recs):
        texts += [r.get('title', ''), r.get('action', ''), r.get('rationale', '')]
        ev = r.get('evidence_ids') or []
        if not ev:
            problems.append(f'recommendations[{i}] cites no evidence')
        bad = [e for e in ev if e not in ids]
        if bad:
            problems.append(f'recommendations[{i}] cites unknown evidence ids {bad}; valid ids: {sorted(ids)}')
    # Instance types / ids contain digits; ignore tokens that are part of a known word
    invented = set()
    for t in texts:
        scrubbed = re.sub(r'[A-Za-z_][\w.:-]*\d[\w.:-]*', ' ', t)     # t3.micro, i-0abc, us-east-1, 2026-09
        invented |= {n for n in _numbers_in(scrubbed) if n not in allowed}
    if invented:
        problems.append(f'numbers not present in the data: {sorted(invented)[:12]}. Remove them or copy exact values.')
    return problems


def analyse(facts, ids):
    facts_text = json.dumps(facts, default=str)
    allowed = _allowed_numbers(facts_text)
    messages = [{'role': 'user', 'content': [{'text': 'LIVE DATA (JSON):\n' + facts_text}]}]
    usage_in = usage_out = 0
    analysis, problems, attempts = {}, [], 0
    for attempts in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = _bedrock.converse(modelId=MODEL_ID, system=[{'text': SYSTEM}], messages=messages,
                                     inferenceConfig={'maxTokens': 3000, 'temperature': 0.0}, toolConfig=TOOLS)
        except ClientError as e:
            if e.response['Error']['Code'] != 'ModelErrorException':
                raise
            problems = [f'model error: {e}']
            continue
        usage_in += resp.get('usage', {}).get('inputTokens', 0)
        usage_out += resp.get('usage', {}).get('outputTokens', 0)
        msg = resp['output']['message']
        tool = next((b['toolUse'] for b in msg['content'] if 'toolUse' in b), None)
        if not tool:
            problems = ['no tool call']
            continue
        analysis = tool['input']
        problems = validate(analysis, ids, allowed)
        if not problems:
            break
        messages += [msg, {'role': 'user', 'content': [{'toolResult': {
            'toolUseId': tool['toolUseId'], 'status': 'error',
            'content': [{'text': 'Grounding check FAILED. Fix and call submit_analysis again:\n- ' + '\n- '.join(problems)}]}}]}]
    return analysis, problems, attempts, usage_in, usage_out


def attach_evidence(analysis, data):
    """Savings / carbon per recommendation come from the cited evidence, not the model."""
    ev = {i['id']: i for i in data['optimization'].get('items', [])}
    hosts = {'HOST:' + h['instance_id']: h for h in data['energy'].get('hosts', [])}
    for r in analysis.get('recommendations') or []:
        cited = [ev[e] for e in r.get('evidence_ids', []) if e in ev]
        seen, usd, kwh, kg = set(), 0.0, 0.0, 0.0
        for c in cited:                      # one resource counted once (max of its options)
            if c['resource_id'] in seen:
                continue
            seen.add(c['resource_id'])
            usd += c.get('monthly_savings_usd') or 0
            kwh += c.get('monthly_kwh_avoided') or 0
            kg += c.get('monthly_co2e_kg_avoided') or 0
        r['monthly_savings_usd'] = round(usd, 2) if cited and any(c.get('monthly_savings_usd') is not None for c in cited) else None
        r['monthly_kwh_avoided'] = round(kwh, 3) if cited and any(c.get('monthly_kwh_avoided') is not None for c in cited) else None
        r['monthly_co2e_kg_avoided'] = round(kg, 3) if cited and any(c.get('monthly_co2e_kg_avoided') is not None for c in cited) else None
        r['evidence'] = [{'id': e, **({k: v for k, v in (ev.get(e) or {}).items() if k in ('resource', 'kind', 'current', 'target', 'monthly_savings_usd')}
                                      or {k: v for k, v in (hosts.get(e) or {}).items() if k in ('host', 'instance_type', 'cpu_avg_pct', 'wasted_share_pct', 'monthly_co2e_kg')})}
                         for e in r.get('evidence_ids', [])]
    return analysis


app = BedrockAgentCoreApp()


@app.entrypoint
def handler(request: dict[str, Any]) -> dict[str, Any]:
    region = str(request.get('region') or 'us-east-1')
    if not REGION_RE.match(region):
        return {'status': 'error', 'message': f'invalid region {region!r}'}
    started = time.time()
    try:
        data = carbon_model.collect(region)
    except Exception as e:
        return {'status': 'error', 'message': f'data collection failed: {type(e).__name__}: {e}'}
    agent = {'model_id': MODEL_ID, 'status': 'skipped'}
    try:
        facts, ids = build_facts(data)
        analysis, problems, attempts, tin, tout = analyse(facts, ids)
        agent.update(status='success' if analysis and not problems else ('partial' if analysis else 'error'),
                     validated=not problems, validation_problems=problems, attempts=attempts,
                     input_tokens=tin, output_tokens=tout,
                     analysis=attach_evidence(analysis, data) if analysis else None)
    except Exception as e:  # data is still returned; the analysis failure is reported
        agent.update(status='error', message=f'{type(e).__name__}: {e}'[:400])
    agent['latency_s'] = round(time.time() - started, 1)
    return {'status': 'success', 'data': data, 'agent': agent,
            'runtime': os.environ.get('AGENT_DISPLAY_NAME', 'Carbon Emissions')}


if __name__ == '__main__':
    app.run()
