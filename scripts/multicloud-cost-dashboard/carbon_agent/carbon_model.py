"""Live AWS carbon + energy data for the 'Carbon Emissions' AgentCore agent.

Two layers, both computed from live API responses:

1. Reported emissions (authoritative): AWS Sustainability API
   (sustainability:GetEstimatedCarbonEmissions) - the same data as the Customer
   Carbon Footprint Tool: location-based (LBM) and market-based (MBM) totals and
   Scope 1 / 2 / 3, by month, service and region. AWS publishes it with a lag.

2. Per-instance energy estimate following the Dynatrace ``carbon.measurement``
   business-event model (docs.dynatrace.com semantic dictionary, business
   analytics). Inputs are live (EC2 inventory, instance-type specs, CloudWatch
   hourly CPU). Coefficients are the published Cloud Carbon Footprint (CCF)
   methodology values, quoted below with their source - the estimate is labelled
   as an estimate everywhere it is shown.

Cost savings come only from live AWS Compute Optimizer recommendations.
"""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config

CFG = Config(retries={'max_attempts': 6, 'mode': 'adaptive'}, connect_timeout=10, read_timeout=60)

# ---- Published coefficients (Cloud Carbon Footprint) -----------------------
# packages/aws/src/domain/AwsFootprintEstimationConstants.ts
CCF_SOURCE = 'Cloud Carbon Footprint (cloud-carbon-footprint/cloud-carbon-footprint, AWS constants)'
MIN_WATTS_PER_VCPU = {'x86_64': 0.74, 'arm64': 0.47}     # MIN_WATTS_AVG / AWS_GRAVITON_*
MAX_WATTS_PER_VCPU = {'x86_64': 3.5, 'arm64': 1.69}      # MAX_WATTS_AVG / AWS_GRAVITON_*
MEMORY_KWH_PER_GB_HOUR = 0.000392                         # MEMORY_COEFFICIENT
AWS_PUE = 1.135                                           # PUE_AVG
# cloud-carbon-footprint/cloud-carbon-coefficients data/grid-emissions-factors-aws.csv
# (metric ton CO2e per kWh; sources EPA, EEA, EMA Singapore, carbonfootprint.com)
GRID_SOURCE = 'Cloud Carbon Footprint grid emissions factors (data/grid-emissions-factors-aws.csv)'
GRID_T_PER_KWH = {
    'us-east-1': 0.000415755, 'us-east-2': 0.000440187, 'us-west-1': 0.000350861,
    'us-west-2': 0.000350861, 'af-south-1': 0.000928, 'ap-east-1': 0.00081,
    'ap-south-1': 0.000708, 'ap-northeast-3': 0.000506, 'ap-northeast-2': 0.0005,
    'ap-southeast-1': 0.0004085, 'ap-southeast-2': 0.00079, 'ap-northeast-1': 0.000506,
    'ca-central-1': 0.00013, 'eu-central-1': 0.000338, 'eu-west-1': 0.000316,
    'eu-west-2': 0.000228, 'eu-south-1': 0.000233, 'eu-west-3': 0.000052,
    'eu-north-1': 0.000008, 'me-south-1': 0.000732, 'sa-east-1': 0.000074,
}
CPU_IDLE_THRESHOLD_PCT = 5.0      # energy.cpu_idle_threshold: hours below it count as wasted
WINDOW_DAYS = 7
HOURS_PER_MONTH = 730.0
EMISSION_TYPES = ['TOTAL_LBM_CARBON_EMISSIONS', 'TOTAL_MBM_CARBON_EMISSIONS',
                  'TOTAL_SCOPE_1_CARBON_EMISSIONS', 'TOTAL_SCOPE_2_LBM_CARBON_EMISSIONS',
                  'TOTAL_SCOPE_2_MBM_CARBON_EMISSIONS', 'TOTAL_SCOPE_3_LBM_CARBON_EMISSIONS',
                  'TOTAL_SCOPE_3_MBM_CARBON_EMISSIONS']
KG_PER_MT = 1000.0


def _err(e):
    code = getattr(e, 'response', {}).get('Error', {}).get('Code') if hasattr(e, 'response') else None
    return f'{code or type(e).__name__}: {e}'[:300]


def _iso(d):
    return d.strftime('%Y-%m-%dT00:00:00Z')


def _month_start(d, back=0):
    y, m = d.year, d.month - back
    while m <= 0:
        y, m = y - 1, m + 12
    return datetime(y, m, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. Reported emissions (AWS Sustainability API)
# ---------------------------------------------------------------------------
def _carbon_pages(client, **kw):
    out, token = [], None
    for _ in range(50):
        if token:
            kw['NextToken'] = token
        r = client.get_estimated_carbon_emissions(**kw)
        out.extend(r.get('Results', []))
        token = r.get('NextToken')
        if not token:
            break
    return out


def reported_emissions(region):
    """Monthly totals + scopes (24 months), and service / region split (12 months)."""
    sec = {'status': 'ok', 'message': '', 'unit': 'kgCO2e', 'source': 'AWS Sustainability API (GetEstimatedCarbonEmissions)'}
    try:
        c = boto3.client('sustainability', region_name='us-east-1', config=CFG)
        now = datetime.now(timezone.utc)
        start24, end = _month_start(now, 24), _month_start(now, 0)
        monthly = []
        for r in _carbon_pages(c, TimePeriod={'Start': start24, 'End': end}, Granularity='MONTHLY',
                               EmissionsTypes=EMISSION_TYPES):
            ev = r.get('EmissionsValues', {})
            row = {'month': str(r['TimePeriod']['Start'])[:7], 'model_version': r.get('ModelVersion', '')}
            for t in EMISSION_TYPES:
                v = ev.get(t)
                row[t.lower().replace('total_', '').replace('_carbon_emissions', '')] = \
                    round(v['Value'] * KG_PER_MT, 3) if v else None
            monthly.append(row)
        monthly.sort(key=lambda x: x['month'])
        if not monthly:
            sec.update(status='empty', message='The Sustainability API returned no emissions for this account.')
            return sec
        latest = monthly[-1]
        last12 = monthly[-12:]
        prev12 = monthly[-24:-12]
        start12 = datetime.strptime(last12[0]['month'] + '-01', '%Y-%m-%d').replace(tzinfo=timezone.utc)

        def split(dim):
            rows = _carbon_pages(c, TimePeriod={'Start': start12, 'End': end}, Granularity='MONTHLY',
                                 GroupBy=[dim], EmissionsTypes=['TOTAL_LBM_CARBON_EMISSIONS', 'TOTAL_MBM_CARBON_EMISSIONS'])
            agg = {}
            for r in rows:
                k = r.get('DimensionsValues', {}).get(dim, 'Unknown')
                a = agg.setdefault(k, {'name': k, 'lbm': 0.0, 'mbm': 0.0})
                ev = r.get('EmissionsValues', {})
                a['lbm'] += (ev.get('TOTAL_LBM_CARBON_EMISSIONS') or {}).get('Value', 0) * KG_PER_MT
                a['mbm'] += (ev.get('TOTAL_MBM_CARBON_EMISSIONS') or {}).get('Value', 0) * KG_PER_MT
            items = [dict(v, lbm=round(v['lbm'], 3), mbm=round(v['mbm'], 3)) for v in agg.values() if v['lbm'] or v['mbm']]
            return sorted(items, key=lambda x: -x['lbm'])

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_svc, f_reg = pool.submit(split, 'SERVICE'), pool.submit(split, 'REGION')
            by_service, by_region = f_svc.result(), f_reg.result()

        def total(rows, key):
            vals = [r[key] for r in rows if r.get(key) is not None]
            return round(sum(vals), 3) if vals else None

        sec.update(
            monthly=monthly, latest_month=latest['month'], latest=latest,
            trailing_12={'from': last12[0]['month'], 'to': last12[-1]['month'],
                         'lbm': total(last12, 'lbm'), 'mbm': total(last12, 'mbm'),
                         'scope_1': total(last12, 'scope_1'), 'scope_2_lbm': total(last12, 'scope_2_lbm'),
                         'scope_2_mbm': total(last12, 'scope_2_mbm'), 'scope_3_lbm': total(last12, 'scope_3_lbm'),
                         'scope_3_mbm': total(last12, 'scope_3_mbm')},
            previous_12={'from': prev12[0]['month'], 'to': prev12[-1]['month'], 'lbm': total(prev12, 'lbm'),
                         'mbm': total(prev12, 'mbm')} if len(prev12) == 12 else None,
            by_service=by_service, by_region=by_region,
            selected_region=next((r for r in by_region if r['name'] == region), None),
            model_version=latest.get('model_version', ''))
    except Exception as e:
        sec.update(status='error', message=_err(e))
    return sec


# ---------------------------------------------------------------------------
# 2. Cost context (Cost Explorer) for carbon per dollar
# ---------------------------------------------------------------------------
def monthly_cost(months):
    """Gross usage cost (RECORD_TYPE=Usage, before credits) for the given YYYY-MM months."""
    if not months:
        return {'status': 'empty', 'by_month': {}}
    try:
        ce = boto3.client('ce', region_name='us-east-1', config=CFG)
        start = months[0] + '-01'
        last = datetime.strptime(months[-1] + '-01', '%Y-%m-%d')
        end = _month_start(last.replace(tzinfo=timezone.utc), -1).strftime('%Y-%m-%d')
        r = ce.get_cost_and_usage(TimePeriod={'Start': start, 'End': end}, Granularity='MONTHLY',
                                  Metrics=['UnblendedCost'],
                                  Filter={'Dimensions': {'Key': 'RECORD_TYPE', 'Values': ['Usage']}})
        by_month = {x['TimePeriod']['Start'][:7]: round(float(x['Total']['UnblendedCost']['Amount']), 2)
                    for x in r.get('ResultsByTime', [])}
        return {'status': 'ok', 'by_month': by_month, 'source': 'Cost Explorer GetCostAndUsage (gross usage cost)'}
    except Exception as e:
        return {'status': 'error', 'message': _err(e), 'by_month': {}}


# ---------------------------------------------------------------------------
# 3. Per-instance energy (Dynatrace carbon.measurement model)
# ---------------------------------------------------------------------------
def _type_specs(ec2, types):
    specs = {}
    types = sorted({t for t in types if t})
    for i in range(0, len(types), 100):
        for page in ec2.get_paginator('describe_instance_types').paginate(InstanceTypes=types[i:i + 100]):
            for t in page['InstanceTypes']:
                archs = (t.get('ProcessorInfo') or {}).get('SupportedArchitectures') or []
                specs[t['InstanceType']] = {
                    'vcpus': (t.get('VCpuInfo') or {}).get('DefaultVCpus') or 0,
                    'memory_gb': round(((t.get('MemoryInfo') or {}).get('SizeInMiB') or 0) / 1024, 2),
                    'arch': 'arm64' if 'arm64' in archs else 'x86_64',
                    'manufacturer': (t.get('ProcessorInfo') or {}).get('Manufacturer', ''),
                    'gpus': sum(g.get('Count', 0) for g in ((t.get('GpuInfo') or {}).get('Gpus') or [])),
                }
    return specs


def _energy(spec, cpu_hours, grid_g_per_kwh):
    """Dynatrace carbon.measurement fields for one host over the measured hours."""
    vcpu, mem = spec['vcpus'], spec['memory_gb']
    lo, hi = MIN_WATTS_PER_VCPU[spec['arch']], MAX_WATTS_PER_VCPU[spec['arch']]
    cpu_wh = wasted_wh = 0.0
    for util in cpu_hours:                       # one value per hour, percent
        wh = vcpu * (lo + (hi - lo) * max(0.0, min(util, 100.0)) / 100.0)
        cpu_wh += wh
        if util < CPU_IDLE_THRESHOLD_PCT:
            wasted_wh += wh
    hours = len(cpu_hours)
    mem_wh = mem * MEMORY_KWH_PER_GB_HOUR * 1000.0 * hours
    machine = cpu_wh + mem_wh
    total = machine * AWS_PUE
    return {
        'energy.measurement.cpu': round(cpu_wh, 2),
        'energy.measurement.memory': round(mem_wh, 2),
        'energy.measurement.machine': round(machine, 2),
        'energy.measurement.infrastructure_overhead': round(total - machine, 2),
        'energy.measurement.total': round(total, 2),
        'energy.measurement.cpu_wasted': round(wasted_wh, 2),
        'energy.measurement.total_wasted': round(wasted_wh * AWS_PUE, 2),
        'carbon.emissions': round(total / 1000.0 * grid_g_per_kwh, 2) if grid_g_per_kwh else None,
        'measured_hours': hours,
    }


def instance_energy(region):
    sec = {'status': 'ok', 'message': '', 'region': region, 'window_days': WINDOW_DAYS,
           'model': 'Dynatrace carbon.measurement (per host)',
           'coefficients': {'source': CCF_SOURCE, 'min_watts_per_vcpu': MIN_WATTS_PER_VCPU,
                            'max_watts_per_vcpu': MAX_WATTS_PER_VCPU,
                            'memory_kwh_per_gb_hour': MEMORY_KWH_PER_GB_HOUR,
                            'energy.pue': AWS_PUE, 'energy.pue.origin': 'aws',
                            'energy.cpu_idle_threshold': CPU_IDLE_THRESHOLD_PCT,
                            'grid_source': GRID_SOURCE},
           'hosts': [], 'specs': {}}
    try:
        grid = GRID_T_PER_KWH.get(region)
        g_per_kwh = round(grid * 1e6, 1) if grid else None
        sec['carbon.intensity'] = g_per_kwh
        sec['carbon.intensity.origin'] = 'geographical' if grid else 'unavailable'
        ec2 = boto3.client('ec2', region_name=region, config=CFG)
        cw = boto3.client('cloudwatch', region_name=region, config=CFG)
        insts = []
        for page in ec2.get_paginator('describe_instances').paginate():
            for res in page['Reservations']:
                for i in res['Instances']:
                    if i['State']['Name'] == 'terminated':
                        continue
                    insts.append({'id': i['InstanceId'], 'type': i['InstanceType'], 'state': i['State']['Name'],
                                  'name': next((t['Value'] for t in i.get('Tags', []) if t['Key'] == 'Name'), '')})
        specs = _type_specs(ec2, [i['type'] for i in insts])
        sec['specs'] = specs
        end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=WINDOW_DAYS)
        queries = [{'Id': f'c{n}', 'MetricStat': {'Metric': {'Namespace': 'AWS/EC2', 'MetricName': 'CPUUtilization',
                    'Dimensions': [{'Name': 'InstanceId', 'Value': i['id']}]}, 'Period': 3600, 'Stat': 'Average'},
                    'ReturnData': True} for n, i in enumerate(insts)]
        values = {}
        for k in range(0, len(queries), 500):
            token = None
            while True:
                kw = {'MetricDataQueries': queries[k:k + 500], 'StartTime': start, 'EndTime': end}
                if token:
                    kw['NextToken'] = token
                r = cw.get_metric_data(**kw)
                for m in r['MetricDataResults']:
                    values.setdefault(m['Id'], []).extend(m['Values'])
                token = r.get('NextToken')
                if not token:
                    break
        for n, i in enumerate(insts):
            spec = specs.get(i['type'])
            cpu = values.get(f'c{n}', [])
            host = {'host': i['name'] or i['id'], 'instance_id': i['id'], 'instance_type': i['type'],
                    'state': i['state'], 'aws.region': region, 'arch': spec['arch'] if spec else '',
                    'vcpus': spec['vcpus'] if spec else None, 'memory_gb': spec['memory_gb'] if spec else None,
                    'cpu_avg_pct': round(sum(cpu) / len(cpu), 2) if cpu else None,
                    'cpu_max_pct': round(max(cpu), 2) if cpu else None,
                    'energy.measurement.missing_metrics': ['io', 'network'] + (['gpu'] if spec and spec['gpus'] else [])}
            if spec and cpu:
                e = _energy(spec, cpu, g_per_kwh)
                host.update(e)
                # Monthly run-rate only for instances running now; a stopped instance uses no compute energy.
                running = i['state'] == 'running'
                scale = HOURS_PER_MONTH / e['measured_hours']
                host['monthly_kwh'] = round(e['energy.measurement.total'] * scale / 1000.0, 3) if running else 0.0
                host['monthly_co2e_kg'] = (round(e['carbon.emissions'] * scale / 1000.0, 3)
                                           if e['carbon.emissions'] is not None else None) if running else 0.0
                if not running:
                    host['note'] = f"Stopped now; energy shown is for the {e['measured_hours']} hour(s) it ran in the window."
                host['wasted_share_pct'] = round(100.0 * e['energy.measurement.cpu_wasted'] / e['energy.measurement.cpu'], 1) if e['energy.measurement.cpu'] else 0.0
            else:
                host['note'] = 'No CPU data in the window (instance not running), so no compute energy was used.' if not cpu else 'Instance type specs unavailable.'
            sec['hosts'].append(host)
        measured = [h for h in sec['hosts'] if h.get('energy.measurement.total') is not None]
        sec['totals'] = {
            'hosts': len(sec['hosts']), 'measured_hosts': len(measured),
            'energy_wh': round(sum(h['energy.measurement.total'] for h in measured), 2),
            'wasted_wh': round(sum(h['energy.measurement.total_wasted'] for h in measured), 2),
            'co2e_g': round(sum(h['carbon.emissions'] or 0 for h in measured), 2),
            'monthly_kwh': round(sum(h['monthly_kwh'] for h in measured), 3),
            'monthly_co2e_kg': round(sum(h['monthly_co2e_kg'] or 0 for h in measured), 3),
        }
        if not sec['hosts']:
            sec.update(status='empty', message=f'No EC2 instances in {region}.')
    except Exception as e:
        sec.update(status='error', message=_err(e))
    return sec


# ---------------------------------------------------------------------------
# 4. Optimization evidence (Compute Optimizer) with energy/carbon deltas
# ---------------------------------------------------------------------------
def _money(d):
    if isinstance(d, dict):
        try:
            return float(d.get('value'))
        except (TypeError, ValueError):
            return None
    return None


def optimization_evidence(region, energy):
    """Live Compute Optimizer findings joined to the energy model."""
    sec = {'status': 'ok', 'message': '', 'items': [], 'warnings': []}
    try:
        co = boto3.client('compute-optimizer', region_name=region, config=CFG)
        if co.get_enrollment_status().get('status') != 'Active':
            sec.update(status='unavailable', message='Compute Optimizer is not active for this account.')
            return sec
        hosts = {h['instance_id']: h for h in energy.get('hosts', [])}
        specs = dict(energy.get('specs', {}))
        ec2 = boto3.client('ec2', region_name=region, config=CFG)
        g_per_kwh = energy.get('carbon.intensity')

        def monthly_for(itype, cpu_avg):
            """Monthly kWh / kgCO2e for an instance type at a constant average CPU."""
            sp = specs.get(itype)
            if not sp or cpu_avg is None:
                return None, None
            e = _energy(sp, [cpu_avg] * int(HOURS_PER_MONTH), g_per_kwh)
            return round(e['energy.measurement.total'] / 1000.0, 3), \
                (round(e['carbon.emissions'] / 1000.0, 3) if e['carbon.emissions'] is not None else None)

        try:
            recs = co.get_ec2_instance_recommendations(maxResults=100).get('instanceRecommendations', [])
        except Exception as e:
            recs = []
            sec['warnings'].append('EC2 recommendations: ' + _err(e))
        wanted = {o.get('instanceType') for r in recs for o in r.get('recommendationOptions') or []}
        missing = [t for t in wanted if t and t not in specs]
        if missing:
            specs.update(_type_specs(ec2, missing))
        sec['ec2_findings'] = {r.get('instanceArn', '').rsplit('/', 1)[-1]: r.get('finding', '') for r in recs}
        for r in recs:
            iid = r.get('instanceArn', '').rsplit('/', 1)[-1]
            h = hosts.get(iid, {})
            cur = r.get('currentInstanceType', '')
            opts = r.get('recommendationOptions') or []
            cpu_avg = h.get('cpu_avg_pct')
            cur_kwh, cur_kg = monthly_for(cur, cpu_avg)
            for kind, opt in (('rightsizing', opts[0] if opts else None),
                              ('graviton', next((o for o in opts if specs.get(o.get('instanceType'), {}).get('arch') == 'arm64'
                                                 and specs.get(cur, {}).get('arch') != 'arm64'), None))):
                if not opt or opt.get('instanceType') == cur:
                    continue
                tgt = opt['instanceType']
                # keep the same CPU work: scale utilisation by the vCPU ratio (capped at 100 %)
                ratio = (specs.get(cur, {}).get('vcpus') or 0) / (specs.get(tgt, {}).get('vcpus') or 1)
                tgt_kwh, tgt_kg = monthly_for(tgt, min(100.0, cpu_avg * ratio) if cpu_avg is not None else None)
                sav = (opt.get('savingsOpportunity') or {}).get('estimatedMonthlySavings')
                sec['items'].append({
                    'id': f'{kind}:{iid}:{tgt}', 'kind': kind, 'resource': h.get('host') or iid, 'resource_id': iid,
                    'finding': r.get('finding', ''), 'current': cur, 'target': tgt,
                    'monthly_savings_usd': _money(sav),
                    'monthly_kwh_avoided': round(cur_kwh - tgt_kwh, 3) if cur_kwh is not None and tgt_kwh is not None else None,
                    'monthly_co2e_kg_avoided': round(cur_kg - tgt_kg, 3) if cur_kg is not None and tgt_kg is not None else None,
                    'source': 'Compute Optimizer GetEC2InstanceRecommendations'})
        try:
            idle_recs = co.get_idle_recommendations(maxResults=100).get('idleRecommendations', [])
        except Exception as e:
            idle_recs = []
            sec['warnings'].append('Idle recommendations: ' + _err(e))
        for r in idle_recs:
            rid = r.get('resourceId') or r.get('resourceArn', '').rsplit('/', 1)[-1]
            h = hosts.get(rid, {})
            sav = (r.get('savingsOpportunity') or {}).get('estimatedMonthlySavings')
            sec['items'].append({
                'id': f'idle:{rid}', 'kind': 'idle', 'resource': h.get('host') or rid, 'resource_id': rid,
                'resource_type': r.get('resourceType', ''), 'finding': r.get('finding', ''),
                'description': r.get('findingDescription', ''), 'monthly_savings_usd': _money(sav),
                'monthly_kwh_avoided': h.get('monthly_kwh'), 'monthly_co2e_kg_avoided': h.get('monthly_co2e_kg'),
                'source': 'Compute Optimizer GetIdleRecommendations'})
        if not sec['items']:
            sec.update(status='empty', message='Compute Optimizer returned no rightsizing, Graviton or idle findings '
                                               'with a different target for this region.')
    except Exception as e:
        sec.update(status='error', message=_err(e))
    return sec


def collect(region):
    started = time.time()
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_rep, f_en = pool.submit(reported_emissions, region), pool.submit(instance_energy, region)
        reported, energy = f_rep.result(), f_en.result()
    months = [m['month'] for m in reported.get('monthly', [])[-12:]]
    cost = monthly_cost(months)
    if reported.get('monthly') and cost.get('by_month'):
        for m in reported['monthly']:
            usd = cost['by_month'].get(m['month'])
            m['usage_cost_usd'] = usd
            m['g_co2e_per_usd'] = round(m['lbm'] * 1000.0 / usd, 2) if usd and m.get('lbm') is not None else None
    opt = optimization_evidence(region, energy) if energy.get('status') == 'ok' else \
        {'status': 'skipped', 'message': 'Energy model unavailable', 'items': [], 'warnings': []}
    return {'region': region, 'collected_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'reported': reported, 'cost': cost, 'energy': {k: v for k, v in energy.items() if k != 'specs'},
            'optimization': opt, 'collect_s': round(time.time() - started, 1)}
