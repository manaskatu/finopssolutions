"""
Azure Cost Data Collector
==========================

Collects Azure cost data from the Azure REST APIs (OAuth2 client-credentials +
Cost Management / Consumption / Advisor) and returns a snapshot with the EXACT
same top-level key set as the AWS ``CostCollector.collect_all`` so the existing
Jinja2 tab partials render unchanged for tabs that map cleanly, plus an additive
``provider: 'azure'`` key.

Dependencies are stdlib + ``requests`` + ``boto3`` ONLY. No ``azure-mgmt-*`` /
``azure-identity`` SDK is used.

Credentials
-----------
The Azure service-principal credentials are read at runtime from AWS Secrets
Manager (secret name ``cloud-cost/azure-sp`` in ``us-east-1``) via boto3 and are
never hardcoded, logged, or persisted to the snapshot. The Azure subscription id
ALWAYS comes from that secret -- the illustrative ``a303f0b6-...`` subscription id
that appears in design docs is never embedded here.

Never-throw contract
---------------------
Every per-section helper is wrapped so it cannot raise: on any failure (missing
permission, HTTP 429 throttling, non-200, malformed JSON) the section degrades to
its zero/empty structure carrying an ``'error'`` string. ``collect_all`` always
returns a valid snapshot, even when Secrets Manager or the token endpoint fails.

Region attribution (the single correctness point)
--------------------------------------------------
Azure cost is subscription-scoped, so "region" is a filter applied client-side in
this collector, not a query scope. ``normalize(s)`` lowercases and strips spaces.
A grouped row is attributed to the selected region when
``normalize(row.ResourceLocation) == normalize(region)``.

Rows whose normalized location matches no LOV region code -- notably the value
``'global'``, which is the only location present on the live subscription -- are
attributed to the Azure DEFAULT region ``'eastus'``. For any other explicitly
chosen region only exact normalized matches count, so ``westus`` on a global-only
subscription is legitimately empty rather than falsely populated. The raw location
strings seen are recorded under the non-UI ``azure_locations_seen`` diagnostic key.

Throttling
----------
Cost Management throttles aggressively (HTTP 429). The collector fetches ONE OAuth
token per ``collect_all`` and reuses it, issues the minimum number of queries, and
treats a 429 (or any non-200 / malformed JSON) as a per-section empty/zero result
with an ``'error'`` string -- it does NOT retry in a tight loop.
"""

import boto3
import calendar
import json
import os
import time
from datetime import datetime, timedelta

import requests


SECRET_ID = os.environ.get('DASHBOARD_AZURE_SECRET_NAME', 'cloud-cost/azure-sp')
SECRET_REGION = os.environ.get('AWS_DEFAULT_REGION', 'us-east-1')

AZURE_MGMT_BASE = 'https://management.azure.com'
AZURE_LOGIN_BASE = 'https://login.microsoftonline.com'
AZURE_MGMT_SCOPE = 'https://management.azure.com/.default'

COST_MGMT_API_VERSION = '2023-03-01'
BUDGETS_API_VERSION = '2023-05-01'
ADVISOR_API_VERSION = '2023-01-01'

# Azure default region: non-regional ('global') cost is attributed here.
DEFAULT_AZURE_REGION = 'eastus'

# Known Azure LOV region codes (normalized). Used only to decide whether a
# ResourceLocation value maps to "some region" or is non-regional (e.g. global).
KNOWN_REGION_CODES = {
    'eastus', 'eastus2', 'westus', 'westus2', 'westus3', 'centralus',
    'northcentralus', 'southcentralus', 'westcentralus',
    'northeurope', 'westeurope', 'uksouth', 'ukwest',
    'francecentral', 'germanywestcentral', 'switzerlandnorth',
    'eastasia', 'southeastasia', 'japaneast', 'japanwest',
    'australiaeast', 'australiasoutheast', 'centralindia', 'southindia',
    'canadacentral', 'canadaeast', 'brazilsouth',
}

# Tag keys probed for cost-allocation coverage (Governance/Optimization KPI).
TAG_KEYS = ['environment', 'owner', 'costcenter', 'project']

# Azure AI service name fragments used to filter FinOpsForAI costs.
AI_SERVICE_FRAGMENTS = ('azure openai', 'cognitive services', 'openai', 'azure ai')

# API versions for the FEAT-001 additive fetchers.
COGNITIVE_SERVICES_API_VERSION = '2023-05-01'
INSIGHTS_METRICS_API_VERSION = '2023-10-01'
CONTAINER_SERVICE_API_VERSION = '2023-10-01'

# Service-name fragments used to filter container-related Azure costs.
CONTAINER_SERVICE_FRAGMENTS = (
    'azure kubernetes service', 'container instances',
    'container registry', 'container',
)

# ---------------------------------------------------------------------------- #
# Tech Debt & Licensing (FEAT-003)
# ---------------------------------------------------------------------------- #
# The eight tech-debt categories (same set/order as the AWS side). A Cost-
# Management-Reader service principal can only see COST, not resource inventory,
# so for Azure we derive has_data from cost signals where a category maps to a
# recognizable set of service names, and honestly return has_data False for the
# categories that need resource inventory (which a cost-reader role cannot read).
TECH_DEBT_CATEGORIES = (
    'compute', 'storage', 'database', 'containers',
    'network', 'security', 'identity', 'compliance',
)

# Categories a Cost-Management-Reader SP CAN populate (from cost-by-service):
#   compute, storage, database, containers, network  -> mapped from service spend
#   licensing                                         -> Hybrid Benefit / license
#                                                        cost from MeterCategory mix
# Categories that need an additional Reader role (resource inventory) and are
# therefore reported as has_data False (never fabricated):
#   security, identity, compliance
COST_READER_REACHABLE_CATEGORIES = (
    'compute', 'storage', 'database', 'containers', 'network',
)
INVENTORY_ONLY_CATEGORIES = ('security', 'identity', 'compliance')

# Lower-cased ServiceName fragments that attribute a cost row to a category.
# Longest/most-specific lists are matched; containers is checked before compute
# so AKS/ACI spend lands in containers rather than compute.
TECH_DEBT_SERVICE_MAP = {
    'containers': (
        'azure kubernetes service', 'container instances',
        'container registry', 'container apps', 'container',
    ),
    'compute': (
        'virtual machines', 'virtual machine scale sets', 'azure app service',
        'app service', 'functions', 'batch', 'cloud services', 'compute',
    ),
    'storage': (
        'storage', 'blob', 'azure files', 'managed disks', 'disks', 'backup',
    ),
    'database': (
        'sql database', 'azure database', 'cosmos db', 'azure cosmos db',
        'sql managed instance', 'mariadb', 'mysql', 'postgresql', 'redis cache',
        'azure cache for redis', 'sql',
    ),
    'network': (
        'virtual network', 'load balancer', 'application gateway', 'vpn gateway',
        'bandwidth', 'content delivery network', 'cdn', 'dns', 'traffic manager',
        'expressroute', 'firewall', 'network',
    ),
}

# Lower-cased MeterCategory / ServiceName fragments that signal a licensing /
# Hybrid-Benefit purchase mix (reachable by a cost-reader SP).
LICENSE_METER_FRAGMENTS = (
    'windows', 'sql server', 'red hat', 'suse', 'license', 'software',
    'reservation', 'savings plan',
)

# Number of attempts and base backoff (seconds) for throttled/failed requests.
RETRY_MAX_ATTEMPTS = 3
RETRY_BACKOFF_BASE = 1

HTTP_TIMEOUT = 30


def normalize(s):
    """Lowercase and strip all spaces (used on both region and ResourceLocation)."""
    return (s or '').replace(' ', '').lower()


class AzureCostCollector:
    def __init__(self):
        self.region = DEFAULT_AZURE_REGION
        self._token = None
        self._token_expiry = None

    # ------------------------------------------------------------------ #
    # Credentials + auth
    # ------------------------------------------------------------------ #
    def _load_sp(self):
        """Read the Azure SP creds from Secrets Manager by NAME (never ARN).

        Returns (client_id, tenant_id, client_secret, subscription_id).
        The subscription id always comes from here. The secret is never logged
        or persisted.
        """
        sm = boto3.client('secretsmanager', region_name=SECRET_REGION)
        raw = sm.get_secret_value(SecretId=SECRET_ID)['SecretString']
        s = json.loads(raw)
        return (
            s['AZURE_CLIENT_ID'],
            s['AZURE_TENANT_ID'],
            s['AZURE_CLIENT_SECRET'],
            s['AZURE_SUBSCRIPTION_ID'],
        )

    def _get_token(self, tenant, client_id, client_secret):
        """Fetch (and in-process cache) an OAuth2 bearer token.

        Cached for ``expires_in`` minus a 60s skew and reused across all section
        calls within one ``collect_all``.
        """
        now = datetime.utcnow()
        if self._token and self._token_expiry and now < self._token_expiry:
            return self._token

        url = '{0}/{1}/oauth2/v2.0/token'.format(AZURE_LOGIN_BASE, tenant)
        resp = requests.post(
            url,
            data={
                'grant_type': 'client_credentials',
                'client_id': client_id,
                'client_secret': client_secret,
                'scope': AZURE_MGMT_SCOPE,
            },
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        token = payload['access_token']
        expires_in = int(payload.get('expires_in', 3600))
        self._token = token
        self._token_expiry = now + timedelta(seconds=max(expires_in - 60, 0))
        return token

    # ------------------------------------------------------------------ #
    # HTTP helpers
    # ------------------------------------------------------------------ #
    def _headers(self):
        return {
            'Authorization': 'Bearer {0}'.format(self._token),
            'Content-Type': 'application/json',
        }

    def _cost_query(self, sub, body):
        """POST a Cost Management query; return parsed JSON or raise on non-200."""
        url = ('{0}/subscriptions/{1}/providers/Microsoft.CostManagement/query'
               '?api-version={2}').format(AZURE_MGMT_BASE, sub, COST_MGMT_API_VERSION)
        # Azure Cost Management throttles bursts (HTTP 429 + Retry-After). Retry a
        # couple of times with a short wait instead of dropping the section.
        # The total wait per collection is capped (_THROTTLE_BUDGET_S) so a refresh
        # still finishes inside the CloudFront 60 s origin timeout.
        for attempt in range(2):
            resp = requests.post(url, headers=self._headers(), json=body, timeout=HTTP_TIMEOUT)
            if resp.status_code == 429 and attempt < 1:
                waits = []
                for k, v in resp.headers.items():
                    if 'retry-after' in k.lower():
                        try:
                            waits.append(float(v))
                        except ValueError:
                            pass
                wait = min(max(waits or [5.0]) + 1.0, 20.0)
                left = self._THROTTLE_BUDGET_S - getattr(self, '_throttle_spent', 0.0)
                if wait > left:
                    break
                self._throttle_spent = getattr(self, '_throttle_spent', 0.0) + wait
                time.sleep(wait)
                continue
            break
        resp.raise_for_status()
        return resp.json()

    _THROTTLE_BUDGET_S = 10.0

    def _cost_forecast(self, sub, body):
        url = ('{0}/subscriptions/{1}/providers/Microsoft.CostManagement/forecast'
               '?api-version={2}').format(AZURE_MGMT_BASE, sub, COST_MGMT_API_VERSION)
        resp = requests.post(url, headers=self._headers(), json=body, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def _request_with_retry(self, method, url, **kwargs):
        """Issue an HTTP request with retry/backoff for throttling (HTTP 429).

        Used only by the FEAT-001 additive fetchers; existing helpers keep their
        single-shot behaviour. Up to ``RETRY_MAX_ATTEMPTS`` attempts: on a 429
        response or a raised requests exception, sleep an incremental backoff
        (1s, 2s, 4s) and retry. The final Response is returned so callers (which
        are themselves wrapped so they never throw) can inspect it. The last
        attempt's exception is re-raised if every attempt raised.
        """
        last_exc = None
        for attempt in range(RETRY_MAX_ATTEMPTS):
            try:
                resp = requests.request(method, url, timeout=HTTP_TIMEOUT, **kwargs)
                if getattr(resp, 'status_code', None) == 429 and attempt < RETRY_MAX_ATTEMPTS - 1:
                    time.sleep(RETRY_BACKOFF_BASE * (2 ** attempt))
                    continue
                return resp
            except Exception as e:  # requests raised (connection/timeout/etc.)
                last_exc = e
                if attempt < RETRY_MAX_ATTEMPTS - 1:
                    time.sleep(RETRY_BACKOFF_BASE * (2 ** attempt))
                    continue
                raise
        # Unreachable in practice, but keeps callers safe.
        if last_exc is not None:
            raise last_exc
        return resp

    # ------------------------------------------------------------------ #
    # Query bodies
    # ------------------------------------------------------------------ #
    @staticmethod
    def _mtd_total_body():
        return {
            "type": "ActualCost",
            "timeframe": "MonthToDate",
            "dataset": {
                "granularity": "None",
                "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
            },
        }

    @staticmethod
    def _custom_total_body(from_iso, to_iso):
        return {
            "type": "ActualCost",
            "timeframe": "Custom",
            "timePeriod": {"from": from_iso, "to": to_iso},
            "dataset": {
                "granularity": "None",
                "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
            },
        }

    # ------------------------------------------------------------------ #
    # Response parsing helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _column_index(columns, name):
        """Case-insensitive lookup of a column index by name; -1 if absent."""
        target = (name or '').lower()
        for i, col in enumerate(columns or []):
            if (col.get('name') or '').lower() == target:
                return i
        return -1

    @staticmethod
    def _to_float(val):
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _props(self, payload):
        return (payload or {}).get('properties', {}) or {}

    # ------------------------------------------------------------------ #
    # Date helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _month_bounds(now):
        """Return (cur_start, today) and (prev_first, prev_last) as date tuples."""
        cur_start = now.replace(day=1)
        prev_last = cur_start - timedelta(days=1)
        prev_first = prev_last.replace(day=1)
        return cur_start, now, prev_first, prev_last

    # ------------------------------------------------------------------ #
    # Region attribution
    # ------------------------------------------------------------------ #
    def _attributed(self, location, region):
        """Decide whether a row's ResourceLocation is attributed to the region."""
        n_loc = normalize(location)
        n_region = normalize(region)
        if n_loc == n_region:
            return True
        # Non-regional values (e.g. 'global', or anything not a known region
        # code) are attributed to the default region only.
        if n_loc not in KNOWN_REGION_CODES and n_region == DEFAULT_AZURE_REGION:
            return True
        return False

    # ------------------------------------------------------------------ #
    # Public entry point
    # ------------------------------------------------------------------ #
    def collect_all(self, region='eastus'):
        """Collect all Azure cost data; never raises."""
        self.region = region
        self._throttle_spent = 0.0
        now = datetime.utcnow()
        cur_start, today, prev_first, prev_last = self._month_bounds(now)

        data = self._empty_snapshot(region, now, cur_start, today, prev_first, prev_last)

        # Load creds + token ONCE. On failure, return the all-error snapshot.
        try:
            client_id, tenant, client_secret, sub = self._load_sp()
            self._get_token(tenant, client_id, client_secret)
        except Exception as e:
            err = str(e)
            # savings_plans has no live Azure surface, so it stays the clean
            # zeroed AWS success shape (no 'error' key) per the FEAT contract.
            for section in ('current_month', 'last_month', 'forecast', 'anomalies',
                            'optimization', 'budgets', 'tags_coverage',
                            'ai_ml_costs'):
                if isinstance(data[section], dict):
                    data[section]['error'] = err
            return data

        # Cost-by-service grouped by ServiceName + ResourceLocation feeds both the
        # overview KPI and region attribution; fetch once and reuse.
        cbs = self._get_cost_by_service(sub, region, data)
        data['cost_by_service'] = cbs
        cbs_total = round(sum(item['cost'] for item in cbs), 2)

        mtd_total = self._get_mtd_total(sub)
        last_total = self._get_last_month_total(sub, prev_first, prev_last)

        data['current_month'] = {
            "total": cbs_total,
            "start": cur_start.strftime('%Y-%m-%d'),
            "end": today.strftime('%Y-%m-%d'),
        }
        data['last_month'] = {
            "total": last_total,
            "start": prev_first.strftime('%Y-%m-%d'),
            "end": prev_last.strftime('%Y-%m-%d'),
        }
        data['daily_costs'] = self._get_daily_costs(sub, region)
        data['forecast'] = self._get_forecast(sub, mtd_total, now)
        data['budgets'] = self._get_budgets(sub)
        data['optimization'] = self._get_optimization(sub)
        data['tags_coverage'] = self._get_tags_coverage(sub)
        data['ai_ml_costs'] = self._get_ai_ml_costs(sub, now, prev_first, prev_last)

        # FEAT-001 additive sections (5 new keys).
        recs = self._get_azure_recommendations(sub)
        data['azure_recommendations'] = recs
        data['azure_remediation'] = self._derive_azure_remediation(recs)
        ai = self._get_azure_ai_services(sub, now, prev_first, prev_last)
        data['azure_ai_services'] = ai
        data['azure_ai_tokens'] = self._get_azure_ai_tokens(sub, ai.get('accounts', []))
        data['azure_container_cost'] = self._get_azure_container_cost(sub)

        # FEAT-003 additive key: Tech Debt & Licensing (cost-derived; never throws).
        data['tech_debt'] = self._get_azure_tech_debt(sub)

        # ADDITIVE: Governance tab card sections (never-throw).
        try:
            data['governance_details'] = self._get_azure_governance_details(sub, now, data)
        except Exception as e:
            data['governance_details'] = {"errors": ['orchestrator: %s' % e]}

        # ADDITIVE: live data for the Resource Optimization tab (never-throw).
        try:
            from resource_optimization import collect_azure
            data['resource_optimization'] = collect_azure(
                sub, self._headers, self._request_with_retry, region)
        except Exception as e:
            data['resource_optimization'] = {"provider": "azure", "region": region,
                                             "error": str(e), "sections": []}

        return data

    def _empty_snapshot(self, region, now, cur_start, today, prev_first, prev_last):
        """Build a fully-formed zeroed snapshot (all 14 AWS keys + additive)."""
        return {
            "collected_at": now.isoformat() + "Z",
            "region": region,
            "provider": "azure",
            "current_month": {
                "total": 0,
                "start": cur_start.strftime('%Y-%m-%d'),
                "end": today.strftime('%Y-%m-%d'),
            },
            "last_month": {
                "total": 0,
                "start": prev_first.strftime('%Y-%m-%d'),
                "end": prev_last.strftime('%Y-%m-%d'),
            },
            "cost_by_service": [],
            "daily_costs": [],
            "forecast": {"total": 0},
            "anomalies": self._empty_anomalies(),
            "optimization": {"count": 0, "recommendations": []},
            "budgets": {"count": 0, "items": []},
            "savings_plans": {"coverage_pct": 0, "on_demand_cost": 0, "spend_covered": 0},
            "tags_coverage": {"active_tags": 0},
            "untagged_resources": self._zeroed_untagged(),
            "ai_ml_costs": self._empty_ai_ml(),
            "azure_locations_seen": [],
            # FEAT-001 additive keys (fully-formed empties so the Secrets-Manager
            # / token-failure path still yields a snapshot templates can read).
            "azure_recommendations": {"has_data": False, "count": 0, "items": []},
            "azure_remediation": {"has_data": False, "count": 0, "items": []},
            "azure_ai_services": {
                "has_data": False, "services": [], "accounts": [],
                "total_current_month": 0, "total_last_month": 0,
            },
            "azure_ai_tokens": {"has_data": False, "accounts": [], "metrics": []},
            "azure_container_cost": {
                "has_data": False, "services": [], "clusters": [], "total_cost": 0,
            },
            # FEAT-003 additive key: same shape as the AWS 'tech_debt' key
            # (provider:'azure', 8 categories + licensing). Fully-formed zeroed
            # so the Secrets-Manager / token-failure path still yields a snapshot
            # the template can read.
            "tech_debt": self._empty_tech_debt(),
        }

    @staticmethod
    def _empty_tech_debt():
        """Fully-formed zeroed tech_debt (provider azure, all has_data False)."""
        return {
            "provider": "azure",
            "categories": {
                cat: AzureCostCollector._empty_td_category()
                for cat in TECH_DEBT_CATEGORIES
            },
            "licensing": {
                "has_data": False,
                "purchase_mix": [],
                "license_configs": [],
                "note": "",
            },
        }

    @staticmethod
    def _empty_td_category(note=""):
        """Zeroed category: always has has_data/summary/items/chart(labels+values)."""
        cat = {
            "has_data": False,
            "summary": [],
            "items": [],
            "chart": {"labels": [], "values": []},
        }
        if note:
            cat["note"] = note
        return cat

    # ------------------------------------------------------------------ #
    # Static empty structures
    # ------------------------------------------------------------------ #
    @staticmethod
    def _empty_anomalies():
        return {"count": 0, "items": []}

    @staticmethod
    def _zeroed_untagged():
        """Fully-formed zeroed structure satisfying every key tagging_tab.html reads."""
        return {
            "summary": {
                "total_resources": 0,
                "fully_untagged": 0,
                "missing_required_tags": 0,
                "by_service": {},
                "by_missing_tag": {
                    "Name": 0,
                    "Environment": 0,
                    "Owner": 0,
                    "Project": 0,
                    "CostCenter": 0,
                },
            },
            "resources": [],
        }

    @staticmethod
    def _empty_ai_ml():
        return {
            "services": [],
            "monthly_trend": [],
            "sagemaker": {
                "endpoints": [],
                "training_jobs": [],
                "notebook_instances": [],
                "models_count": 0,
            },
            "bedrock": {"available": False},
            "forecast": {"total": 0},
            "total_current_month": 0,
            "total_last_month": 0,
        }

    # ------------------------------------------------------------------ #
    # Per-section collectors (never throw)
    # ------------------------------------------------------------------ #
    def _get_mtd_total(self, sub):
        """MTD total (ungrouped). Returns a float, or None on failure."""
        try:
            payload = self._cost_query(sub, self._mtd_total_body())
            rows = self._props(payload).get('rows') or []
            cols = self._props(payload).get('columns') or []
            idx = self._column_index(cols, 'Cost')
            if idx < 0 or not rows:
                return 0.0
            total = 0.0
            for row in rows:
                v = self._to_float(row[idx]) if idx < len(row) else None
                if v is not None:
                    total += v
            return total
        except Exception:
            return None

    def _get_last_month_total(self, sub, prev_first, prev_last):
        try:
            body = self._custom_total_body(
                prev_first.strftime('%Y-%m-%dT00:00:00Z'),
                prev_last.strftime('%Y-%m-%dT23:59:59Z'),
            )
            payload = self._cost_query(sub, body)
            rows = self._props(payload).get('rows') or []
            cols = self._props(payload).get('columns') or []
            idx = self._column_index(cols, 'Cost')
            if idx < 0 or not rows:
                return 0
            total = 0.0
            for row in rows:
                v = self._to_float(row[idx]) if idx < len(row) else None
                if v is not None:
                    total += v
            return round(total, 2)
        except Exception:
            return 0

    def _get_cost_by_service(self, sub, region, data):
        """MTD grouped by ServiceName + ResourceLocation, region-attributed."""
        try:
            body = {
                "type": "ActualCost",
                "timeframe": "MonthToDate",
                "dataset": {
                    "granularity": "None",
                    "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                    "grouping": [
                        {"type": "Dimension", "name": "ServiceName"},
                        {"type": "Dimension", "name": "ResourceLocation"},
                    ],
                },
            }
            payload = self._cost_query(sub, body)
            props = self._props(payload)
            cols = props.get('columns') or []
            rows = props.get('rows') or []
            cost_idx = self._column_index(cols, 'Cost')
            svc_idx = self._column_index(cols, 'ServiceName')
            loc_idx = self._column_index(cols, 'ResourceLocation')

            locations_seen = []
            by_service = {}
            for row in rows:
                location = row[loc_idx] if 0 <= loc_idx < len(row) else ''
                if location not in locations_seen:
                    locations_seen.append(location)
                if not self._attributed(location, region):
                    continue
                service = row[svc_idx] if 0 <= svc_idx < len(row) else 'Unknown'
                cost = self._to_float(row[cost_idx]) if 0 <= cost_idx < len(row) else None
                if cost is None:
                    continue
                by_service[service] = by_service.get(service, 0.0) + cost

            data['azure_locations_seen'] = locations_seen

            services = [
                {"service": svc, "cost": round(amt, 2)}
                for svc, amt in by_service.items()
                if round(amt, 2) != 0
            ]
            services.sort(key=lambda x: x['cost'], reverse=True)
            return services
        except Exception:
            return []

    def _get_daily_costs(self, sub, region):
        try:
            body = {
                "type": "ActualCost",
                "timeframe": "MonthToDate",
                "dataset": {
                    "granularity": "Daily",
                    "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                },
            }
            payload = self._cost_query(sub, body)
            props = self._props(payload)
            cols = props.get('columns') or []
            rows = props.get('rows') or []
            cost_idx = self._column_index(cols, 'Cost')
            date_idx = self._column_index(cols, 'UsageDate')
            if date_idx < 0:
                date_idx = self._column_index(cols, 'BillingMonth')

            days = []
            for row in rows:
                raw_date = row[date_idx] if 0 <= date_idx < len(row) else ''
                cost = self._to_float(row[cost_idx]) if 0 <= cost_idx < len(row) else None
                if cost is None:
                    continue
                days.append({"date": self._fmt_azure_date(raw_date), "cost": round(cost, 2)})
            days.sort(key=lambda x: x['date'])
            return days
        except Exception:
            return []

    @staticmethod
    def _fmt_azure_date(raw):
        """Azure returns usage dates as ints like 20240115; normalize to YYYY-MM-DD."""
        s = str(raw)
        digits = s.split('.')[0]
        if len(digits) == 8 and digits.isdigit():
            return '{0}-{1}-{2}'.format(digits[0:4], digits[4:6], digits[6:8])
        return s

    def _get_forecast(self, sub, mtd_total, now):
        """Azure forecast with run-rate fallback. Shape always {total, note?, error?}."""
        try:
            body = {
                "type": "ActualCost",
                "timeframe": "MonthToDate",
                "dataset": {
                    "granularity": "None",
                    "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                },
                "includeActualCost": True,
                "includeFreshPartialCost": False,
            }
            payload = self._cost_forecast(sub, body)
            props = self._props(payload)
            cols = props.get('columns') or []
            rows = props.get('rows') or []
            idx = self._column_index(cols, 'CostUSD')
            if idx < 0:
                idx = self._column_index(cols, 'Cost')
            if idx >= 0 and rows:
                azure_total = 0.0
                for row in rows:
                    v = self._to_float(row[idx]) if idx < len(row) else None
                    if v is not None:
                        azure_total += v
                if azure_total > 0:
                    return {"total": round(azure_total, 2)}
        except Exception:
            pass

        # Run-rate fallback.
        return self._run_rate_forecast(mtd_total, now)

    @staticmethod
    def _run_rate_forecast(mtd_total, now):
        try:
            if mtd_total is None:
                return {"total": 0, "error": "MTD total unavailable"}
            days_elapsed = now.day
            days_in_month = calendar.monthrange(now.year, now.month)[1]
            if days_elapsed <= 0:
                return {"total": 0, "error": "run-rate not computable"}
            run_rate = mtd_total / days_elapsed * days_in_month
            return {"total": round(run_rate, 2), "note": "run-rate projection"}
        except Exception as e:
            return {"total": 0, "error": str(e)}

    def _get_budgets(self, sub):
        try:
            url = ('{0}/subscriptions/{1}/providers/Microsoft.Consumption/budgets'
                   '?api-version={2}').format(AZURE_MGMT_BASE, sub, BUDGETS_API_VERSION)
            resp = requests.get(url, headers=self._headers(), timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            value = (resp.json() or {}).get('value') or []
            items = []
            for b in value:
                props = b.get('properties', {}) or {}
                limit = self._to_float(props.get('amount')) or 0
                current_spend = props.get('currentSpend', {}) or {}
                actual = self._to_float(current_spend.get('amount')) or 0
                pct = round(actual / limit * 100, 1) if limit else 0
                items.append({
                    "name": b.get('name', ''),
                    "type": props.get('timeGrain', ''),
                    "limit": limit,
                    "actual": actual,
                    "pct_used": pct,
                })
            return {"count": len(items), "items": items}
        except Exception as e:
            return {"count": 0, "items": [], "error": str(e)}

    def _get_optimization(self, sub):
        try:
            url = ('{0}/subscriptions/{1}/providers/Microsoft.Advisor/recommendations'
                   "?api-version={2}&$filter=Category eq 'Cost'").format(
                       AZURE_MGMT_BASE, sub, ADVISOR_API_VERSION)
            resp = requests.get(url, headers=self._headers(), timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            value = (resp.json() or {}).get('value') or []
            recommendations = []
            for rec in value:
                props = rec.get('properties', {}) or {}
                short = props.get('shortDescription', {}) or {}
                ext = props.get('extendedProperties', {}) or {}
                savings = self._to_float(ext.get('savingsAmount'))
                recommendations.append({
                    "resource_id": props.get('impactedValue', ''),
                    "resource_type": props.get('impactedField', ''),
                    "current": short.get('problem', ''),
                    "recommended": short.get('solution', ''),
                    "finding": props.get('category', ''),
                    "monthly_savings": savings if savings is not None else 0,
                })
            return {"count": len(recommendations), "recommendations": recommendations}
        except Exception as e:
            return {"count": 0, "recommendations": [], "error": str(e)}

    def _get_tags_coverage(self, sub):
        """One MTD query grouped by TagKey; active_tags = keys with non-zero cost."""
        try:
            active = 0
            for key in TAG_KEYS:
                body = {
                    "type": "ActualCost",
                    "timeframe": "MonthToDate",
                    "dataset": {
                        "granularity": "None",
                        "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                        "grouping": [{"type": "TagKey", "name": key}],
                    },
                }
                payload = self._cost_query(sub, body)
                props = self._props(payload)
                cols = props.get('columns') or []
                rows = props.get('rows') or []
                cost_idx = self._column_index(cols, 'Cost')
                has_cost = False
                for row in rows:
                    v = self._to_float(row[cost_idx]) if 0 <= cost_idx < len(row) else None
                    if v and v != 0:
                        has_cost = True
                        break
                if has_cost:
                    active += 1
            return {"active_tags": active}
        except Exception:
            return {"active_tags": 0}

    def _get_azure_governance_details(self, sub, now, base):
        """Detail for each Governance card (same shape as the AWS snapshot key).
        Every sub-section is isolated so one denied API only empties that section."""
        errors = []
        out = {"errors": errors, "tags": [], "chargeback": [], "savings_plans": {},
               "forecast": {}, "cur": {"reports": [], "exports": []}}
        mgmt = AZURE_MGMT_BASE

        # Tag names defined on the subscription
        tag_keys = []
        try:
            resp = requests.get('{0}/subscriptions/{1}/tagNames?api-version=2021-04-01'.format(mgmt, sub),
                                headers=self._headers(), timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            for t in (resp.json() or {}).get('value') or []:
                name = t.get('tagName')
                if not name or name.lower().startswith('hidden-') or name.lower().startswith('ms-resource'):
                    continue
                tag_keys.append(name)
                out["tags"].append({"key": name, "type": "UserDefined", "status": "Defined",
                                    "last_updated": '',
                                    "resources": (t.get('count') or {}).get('value')})
        except Exception as exc:
            errors.append('tags: %s' % exc)

        # Chargeback / showback: MTD cost per tag value
        try:
            for key in tag_keys[:6]:
                body = {"type": "ActualCost", "timeframe": "MonthToDate",
                        "dataset": {"granularity": "None",
                                    "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                                    "grouping": [{"type": "TagKey", "name": key}]}}
                props = self._props(self._cost_query(sub, body))
                cols = props.get('columns') or []
                ci = self._column_index(cols, 'Cost')
                vi = self._column_index(cols, 'TagValue')
                tagged = untagged = 0.0
                values = {}
                for row in props.get('rows') or []:
                    amt = self._to_float(row[ci]) if ci >= 0 else None
                    if amt is None:
                        continue
                    val = row[vi] if 0 <= vi < len(row) else None
                    if val:
                        tagged += amt
                        values[val] = values.get(val, 0.0) + amt
                    else:
                        untagged += amt
                total = tagged + untagged
                out["chargeback"].append({
                    "tag_key": key, "tagged_cost": tagged, "untagged_cost": untagged,
                    "allocated_pct": (tagged / total * 100) if total > 0 else None,
                    "values": [{"value": v, "cost": c,
                                "share": (c / total * 100) if total > 0 else None}
                               for v, c in sorted(values.items(), key=lambda x: -x[1])[:10]]})
        except Exception as exc:
            errors.append('chargeback: %s' % exc)

        # Forecast detail
        fc = {"history": [], "lower": None, "upper": None}
        try:
            start = (now.replace(day=1) - timedelta(days=170)).replace(day=1)
            body = {"type": "ActualCost", "timeframe": "Custom",
                    "timePeriod": {"from": start.strftime('%Y-%m-%dT00:00:00Z'),
                                   "to": now.strftime('%Y-%m-%dT23:59:59Z')},
                    "dataset": {"granularity": "Monthly",
                                "aggregation": {"total": {"name": "Cost", "function": "Sum"}}}}
            props = self._props(self._cost_query(sub, body))
            cols = props.get('columns') or []
            ci = self._column_index(cols, 'Cost')
            mi = self._column_index(cols, 'BillingMonth')
            for row in props.get('rows') or []:
                amt = self._to_float(row[ci]) if ci >= 0 else None
                month = str(row[mi])[:7] if 0 <= mi < len(row) else ''
                if amt is not None and month:
                    fc["history"].append({"month": month, "cost": amt,
                                          "partial": month == now.strftime('%Y-%m')})
            fc["history"].sort(key=lambda r: r["month"])
        except Exception as exc:
            errors.append('forecast_history: %s' % exc)
        # Subscription-wide figures so every number in this section is on one basis.
        cur_m = now.strftime('%Y-%m')
        prev_m = (now.replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
        hist = {h['month']: h['cost'] for h in fc["history"]}
        mtd = hist.get(cur_m)
        rem = None
        try:
            if mtd is not None:
                rem = (self._get_forecast(sub, mtd, now) or {}).get('total')
        except Exception as exc:
            errors.append('forecast: %s' % exc)
        fc.update(mtd=mtd, remaining=rem,
                  projected=(mtd + rem) if (mtd is not None and rem is not None) else None,
                  last_month=hist.get(prev_m),
                  scope='Subscription-wide')
        out["forecast"] = fc

        # Cost Management exports (Azure equivalent of Cost & Usage Reports)
        try:
            resp = requests.get(
                '{0}/subscriptions/{1}/providers/Microsoft.CostManagement/exports?api-version={2}'.format(
                    mgmt, sub, COST_MGMT_API_VERSION),
                headers=self._headers(), timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            for e in (resp.json() or {}).get('value') or []:
                p = e.get('properties') or {}
                sched = p.get('schedule') or {}
                dest = ((p.get('deliveryInfo') or {}).get('destination') or {})
                out["cur"]["exports"].append({
                    "name": e.get('name'), "status": sched.get('status'),
                    "recurrence": sched.get('recurrence'),
                    "format": p.get('format'),
                    "type": (p.get('definition') or {}).get('type'),
                    "container": dest.get('container'),
                    "last_run": str(((p.get('runHistory') or {}).get('value') or [{}])[0]
                                    .get('properties', {}).get('executionTime', ''))[:19]})
        except Exception as exc:
            errors.append('exports: %s' % exc)
        return out

    def _get_ai_ml_costs(self, sub, now, prev_first, prev_last):
        result = self._empty_ai_ml()
        try:
            current = self._ai_service_costs(sub, "MonthToDate", None, None)
            last = self._ai_service_costs(
                sub, "Custom",
                prev_first.strftime('%Y-%m-%dT00:00:00Z'),
                prev_last.strftime('%Y-%m-%dT23:59:59Z'),
            )

            services = []
            all_names = set(current.keys()) | set(last.keys())
            for name in all_names:
                cur = round(current.get(name, 0), 2)
                lst = round(last.get(name, 0), 2)
                change_pct = round(((cur - lst) / lst) * 100, 1) if lst > 0 else 0
                services.append({
                    "service": name,
                    "current_month": cur,
                    "last_month": lst,
                    "change_pct": change_pct,
                })
            services.sort(key=lambda x: x['current_month'], reverse=True)

            result['services'] = services
            result['total_current_month'] = round(sum(s['current_month'] for s in services), 2)
            result['total_last_month'] = round(sum(s['last_month'] for s in services), 2)
            result['monthly_trend'] = self._ai_monthly_trend(sub)
            result['forecast'] = self._run_rate_forecast(result['total_current_month'], now)
        except Exception as e:
            result['error'] = str(e)
        return result

    def _ai_service_costs(self, sub, timeframe, from_iso, to_iso):
        """Return {service_name: cost} for Azure AI services in the window."""
        body = {
            "type": "ActualCost",
            "timeframe": timeframe,
            "dataset": {
                "granularity": "None",
                "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                "grouping": [{"type": "Dimension", "name": "ServiceName"}],
            },
        }
        if timeframe == "Custom":
            body["timePeriod"] = {"from": from_iso, "to": to_iso}
        payload = self._cost_query(sub, body)
        props = self._props(payload)
        cols = props.get('columns') or []
        rows = props.get('rows') or []
        cost_idx = self._column_index(cols, 'Cost')
        svc_idx = self._column_index(cols, 'ServiceName')
        out = {}
        for row in rows:
            name = row[svc_idx] if 0 <= svc_idx < len(row) else ''
            if not self._is_ai_service(name):
                continue
            cost = self._to_float(row[cost_idx]) if 0 <= cost_idx < len(row) else None
            if cost is None:
                continue
            out[name] = out.get(name, 0.0) + cost
        return out

    @staticmethod
    def _is_ai_service(name):
        low = (name or '').lower()
        return any(frag in low for frag in AI_SERVICE_FRAGMENTS)

    def _ai_monthly_trend(self, sub):
        """6-month monthly trend for Azure AI services."""
        try:
            body = {
                "type": "ActualCost",
                "timeframe": "MonthToDate",
                "dataset": {
                    "granularity": "Monthly",
                    "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                    "grouping": [{"type": "Dimension", "name": "ServiceName"}],
                },
            }
            payload = self._cost_query(sub, body)
            props = self._props(payload)
            cols = props.get('columns') or []
            rows = props.get('rows') or []
            cost_idx = self._column_index(cols, 'Cost')
            svc_idx = self._column_index(cols, 'ServiceName')
            month_idx = self._column_index(cols, 'BillingMonth')
            if month_idx < 0:
                month_idx = self._column_index(cols, 'UsageDate')

            by_month = {}
            for row in rows:
                name = row[svc_idx] if 0 <= svc_idx < len(row) else ''
                if not self._is_ai_service(name):
                    continue
                raw_month = row[month_idx] if 0 <= month_idx < len(row) else ''
                cost = self._to_float(row[cost_idx]) if 0 <= cost_idx < len(row) else None
                if cost is None:
                    continue
                month_key = self._fmt_azure_date(raw_month)[:7]
                by_month[month_key] = by_month.get(month_key, 0.0) + cost

            months = [{"month": m, "cost": round(c, 2)} for m, c in by_month.items()]
            months.sort(key=lambda x: x['month'])
            return months[-6:]
        except Exception:
            return []

    # ------------------------------------------------------------------ #
    # FEAT-001 additive fetchers (never throw; use _request_with_retry)
    # ------------------------------------------------------------------ #
    def _service_cost_query(self, sub, timeframe, from_iso=None, to_iso=None):
        """ServiceName-grouped Cost Management query via _request_with_retry.

        Returns {service_name: cost} for the given timeframe. 'Custom' uses the
        same ISO formatting as _custom_total_body / _get_ai_ml_costs. Any
        non-200 / malformed response degrades to an empty dict.
        """
        body = {
            "type": "ActualCost",
            "timeframe": timeframe,
            "dataset": {
                "granularity": "None",
                "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                "grouping": [{"type": "Dimension", "name": "ServiceName"}],
            },
        }
        if timeframe == "Custom":
            body["timePeriod"] = {"from": from_iso, "to": to_iso}
        url = ('{0}/subscriptions/{1}/providers/Microsoft.CostManagement/query'
               '?api-version={2}').format(AZURE_MGMT_BASE, sub, COST_MGMT_API_VERSION)
        resp = self._request_with_retry('POST', url, headers=self._headers(), json=body)
        if getattr(resp, 'status_code', 200) >= 400:
            return {}
        props = self._props(resp.json())
        cols = props.get('columns') or []
        rows = props.get('rows') or []
        cost_idx = self._column_index(cols, 'Cost')
        svc_idx = self._column_index(cols, 'ServiceName')
        out = {}
        for row in rows:
            name = row[svc_idx] if 0 <= svc_idx < len(row) else ''
            cost = self._to_float(row[cost_idx]) if 0 <= cost_idx < len(row) else None
            if cost is None:
                continue
            out[name] = out.get(name, 0.0) + cost
        return out

    def _get_azure_recommendations(self, sub):
        """Azure Advisor cost recommendations (client-side Cost filter)."""
        try:
            url = ('{0}/subscriptions/{1}/providers/Microsoft.Advisor/recommendations'
                   '?api-version={2}').format(AZURE_MGMT_BASE, sub, ADVISOR_API_VERSION)
            resp = self._request_with_retry('GET', url, headers=self._headers())
            if getattr(resp, 'status_code', 200) >= 400:
                return {"has_data": False, "count": 0, "items": [],
                        "error": "HTTP {0}".format(resp.status_code)}
            value = (resp.json() or {}).get('value') or []
            items = []
            for rec in value:
                props = rec.get('properties', {}) or {}
                if (props.get('category') or '').lower() != 'cost':
                    continue
                short = props.get('shortDescription', {}) or {}
                ext = props.get('extendedProperties', {}) or {}
                meta = props.get('resourceMetadata', {}) or {}
                items.append({
                    "problem": short.get('problem', ''),
                    "solution": short.get('solution', ''),
                    "impacted_resource": props.get('impactedValue', ''),
                    "impacted_type": props.get('impactedField', ''),
                    "impact": props.get('impact', ''),
                    "annual_savings": self._to_float(ext.get('annualSavingsAmount')),
                    "monthly_savings": self._to_float(ext.get('savingsAmount')),
                    "resource_id": meta.get('resourceId', '') or '',
                })
            return {"has_data": bool(items), "count": len(items), "items": items}
        except Exception as e:
            return {"has_data": False, "count": 0, "items": [], "error": str(e)}

    def _derive_azure_remediation(self, recs):
        """Pure in-process transform of cost recs into remediation guidance."""
        try:
            items = []
            for rec in recs.get('items', []) or []:
                resource_id = rec.get('resource_id', '') or ''
                portal_link = ('https://portal.azure.com/#@/resource' + resource_id
                               if resource_id else '')
                items.append({
                    "action": rec.get('solution', ''),
                    "resource": rec.get('impacted_resource', ''),
                    "impact": rec.get('impact', ''),
                    "portal_link": portal_link,
                })
            return {
                "has_data": recs.get('has_data', False),
                "count": recs.get('count', 0),
                "items": items,
            }
        except Exception as e:
            return {"has_data": False, "count": 0, "items": [], "error": str(e)}

    def _get_azure_ai_services(self, sub, now, prev_first, prev_last):
        """Azure AI service spend (MTD + previous month) plus Cognitive accounts."""
        try:
            current = self._service_cost_query(sub, "MonthToDate")
            last = self._service_cost_query(
                sub, "Custom",
                prev_first.strftime('%Y-%m-%dT00:00:00Z'),
                prev_last.strftime('%Y-%m-%dT23:59:59Z'),
            )

            services = []
            all_names = set(current.keys()) | set(last.keys())
            for name in all_names:
                if not self._is_ai_service(name):
                    continue
                cur = round(current.get(name, 0), 2)
                lst = round(last.get(name, 0), 2)
                change_pct = round(((cur - lst) / lst) * 100, 1) if lst > 0 else 0
                services.append({
                    "service": name,
                    "current_month": cur,
                    "last_month": lst,
                    "change_pct": change_pct,
                })
            services.sort(key=lambda x: x['current_month'], reverse=True)

            accounts = []
            try:
                url = ('{0}/subscriptions/{1}/providers/Microsoft.CognitiveServices'
                       '/accounts?api-version={2}').format(
                           AZURE_MGMT_BASE, sub, COGNITIVE_SERVICES_API_VERSION)
                resp = self._request_with_retry('GET', url, headers=self._headers())
                if getattr(resp, 'status_code', 200) < 400:
                    for acc in (resp.json() or {}).get('value') or []:
                        accounts.append({
                            "name": acc.get('name', ''),
                            "kind": acc.get('kind', ''),
                            "location": acc.get('location', ''),
                            "resource_id": acc.get('id', '') or '',
                        })
            except Exception:
                accounts = accounts

            return {
                "has_data": bool(services or accounts),
                "services": services,
                "accounts": accounts,
                "total_current_month": round(sum(s['current_month'] for s in services), 2),
                "total_last_month": round(sum(s['last_month'] for s in services), 2),
            }
        except Exception as e:
            return {"has_data": False, "services": [], "accounts": [],
                    "total_current_month": 0, "total_last_month": 0, "error": str(e)}

    def _get_azure_ai_tokens(self, sub, accounts):
        """Per-account processed/generated token totals from Azure Monitor metrics."""
        try:
            if not accounts:
                return {"has_data": False, "accounts": [], "metrics": []}
            metrics = []
            any_tokens = False
            for acc in accounts:
                resource_id = acc.get('resource_id', '') or ''
                processed = None
                generated = None
                if resource_id:
                    try:
                        url = ('{0}{1}/providers/Microsoft.Insights/metrics'
                               '?api-version={2}&metricnames=ProcessedPromptTokens,'
                               'GeneratedTokens&aggregation=Total').format(
                                   AZURE_MGMT_BASE, resource_id,
                                   INSIGHTS_METRICS_API_VERSION)
                        resp = self._request_with_retry('GET', url, headers=self._headers())
                        if getattr(resp, 'status_code', 200) < 400:
                            processed, generated = self._parse_token_metrics(resp.json())
                    except Exception:
                        processed, generated = None, None
                if processed is not None or generated is not None:
                    any_tokens = True
                metrics.append({
                    "account": acc.get('name', ''),
                    "processed_prompt_tokens": processed,
                    "generated_tokens": generated,
                })
            return {"has_data": any_tokens, "accounts": accounts, "metrics": metrics}
        except Exception as e:
            return {"has_data": False, "accounts": accounts or [], "metrics": [],
                    "error": str(e)}

    def _parse_token_metrics(self, payload):
        """Sum Total timeseries values per metric; return (processed, generated)."""
        processed = None
        generated = None
        value = (payload or {}).get('value') or []
        for metric in value:
            name = ((metric.get('name') or {}).get('value') or '').lower()
            total = None
            for series in metric.get('timeseries') or []:
                for point in series.get('data') or []:
                    v = self._to_float(point.get('total'))
                    if v is not None:
                        total = (total or 0.0) + v
            if 'processedprompttokens' in name:
                processed = total
            elif 'generatedtokens' in name:
                generated = total
        return processed, generated

    def _get_azure_container_cost(self, sub):
        """Container-related Azure spend (Cost Management) plus AKS clusters."""
        try:
            current = self._service_cost_query(sub, "MonthToDate")
            services = []
            for name, cost in current.items():
                low = (name or '').lower()
                if any(frag in low for frag in CONTAINER_SERVICE_FRAGMENTS):
                    services.append({"service": name, "cost": round(cost, 2)})
            services.sort(key=lambda x: x['cost'], reverse=True)
            total_cost = round(sum(s['cost'] for s in services), 2)

            clusters = []
            try:
                url = ('{0}/subscriptions/{1}/providers/Microsoft.ContainerService'
                       '/managedClusters?api-version={2}').format(
                           AZURE_MGMT_BASE, sub, CONTAINER_SERVICE_API_VERSION)
                resp = self._request_with_retry('GET', url, headers=self._headers())
                if getattr(resp, 'status_code', 200) < 400:
                    for c in (resp.json() or {}).get('value') or []:
                        clusters.append({
                            "name": c.get('name', ''),
                            "location": c.get('location', ''),
                        })
            except Exception:
                clusters = clusters

            return {
                "has_data": bool(services or clusters),
                "services": services,
                "clusters": clusters,
                "total_cost": total_cost,
            }
        except Exception as e:
            return {"has_data": False, "services": [], "clusters": [],
                    "total_cost": 0, "error": str(e)}

    # ------------------------------------------------------------------ #
    # FEAT-003: Tech Debt & Licensing (cost-derived; never throws)
    # ------------------------------------------------------------------ #
    #
    # Reachability with a Cost-Management-Reader service principal:
    #   * cost-derivable (has_data from live Cost Management rows):
    #       compute, storage, database, containers, network  (service-spend map)
    #       licensing                                         (MeterCategory mix)
    #   * inventory-only (NOT readable by a cost-reader SP -> always has_data
    #     False, never fabricated): security, identity, compliance
    #
    # Unlike the AWS side (which reports inventory counts from read-only
    # describe* calls), Azure values are COST signals: a cost-reader SP cannot
    # enumerate resources, so each reachable category's "value" is the dollar
    # spend mapped to that category, not a resource count.
    def _get_azure_tech_debt(self, sub):
        """Azure tech-debt snapshot mirroring the AWS tech_debt key shape."""
        result = self._empty_tech_debt()
        try:
            # One ServiceName+MeterCategory grouped Cost Management query drives
            # every cost-derived category and the licensing mix. On any failure
            # (429/non-200/denied/malformed) this degrades to an empty dict and
            # the zeroed categories/licensing stay as-is (all has_data False).
            service_costs = self._td_service_meter_costs(sub)

            result['categories'] = self._td_cost_categories(service_costs)
            result['licensing'] = self._td_licensing(service_costs)
        except Exception as e:
            # Never-throw contract: carry an error string but keep the shape.
            result['error'] = str(e)
        return result

    def _td_service_meter_costs(self, sub):
        """MTD cost grouped by ServiceName + MeterCategory.

        Returns a list of {'service','meter','cost'} rows (cost > 0). Any
        non-200 / malformed / throttled response degrades to an empty list so
        the caller leaves every category honestly empty (has_data False).
        """
        try:
            body = {
                "type": "ActualCost",
                "timeframe": "MonthToDate",
                "dataset": {
                    "granularity": "None",
                    "aggregation": {"total": {"name": "Cost", "function": "Sum"}},
                    "grouping": [
                        {"type": "Dimension", "name": "ServiceName"},
                        {"type": "Dimension", "name": "MeterCategory"},
                    ],
                },
            }
            url = ('{0}/subscriptions/{1}/providers/Microsoft.CostManagement/query'
                   '?api-version={2}').format(
                       AZURE_MGMT_BASE, sub, COST_MGMT_API_VERSION)
            resp = self._request_with_retry('POST', url, headers=self._headers(),
                                            json=body)
            if getattr(resp, 'status_code', 200) >= 400:
                return []
            props = self._props(resp.json())
            cols = props.get('columns') or []
            rows = props.get('rows') or []
            cost_idx = self._column_index(cols, 'Cost')
            svc_idx = self._column_index(cols, 'ServiceName')
            meter_idx = self._column_index(cols, 'MeterCategory')
            out = []
            for row in rows:
                cost = self._to_float(row[cost_idx]) if 0 <= cost_idx < len(row) else None
                if cost is None or round(cost, 2) == 0:
                    continue
                svc = row[svc_idx] if 0 <= svc_idx < len(row) else ''
                meter = row[meter_idx] if 0 <= meter_idx < len(row) else ''
                out.append({"service": svc or '', "meter": meter or '',
                            "cost": cost})
            return out
        except Exception:
            return []

    @staticmethod
    def _td_match_category(service_name):
        """Return the tech-debt category for a service name, or None.

        Containers is checked before compute so AKS/ACI spend lands in
        containers; the first category whose fragment list matches wins.
        """
        low = (service_name or '').lower()
        for cat in ('containers', 'compute', 'storage', 'database', 'network'):
            for frag in TECH_DEBT_SERVICE_MAP[cat]:
                if frag in low:
                    return cat
        return None

    def _td_cost_categories(self, service_costs):
        """Build the 8-category dict from cost-by-service rows.

        Cost-reachable categories get has_data True when any service spend maps
        to them; inventory-only categories (security/identity/compliance) stay
        has_data False with an explanatory note.
        """
        # Aggregate mapped spend per reachable category: {cat: {service: cost}}.
        mapped = {cat: {} for cat in COST_READER_REACHABLE_CATEGORIES}
        for row in service_costs:
            cat = self._td_match_category(row.get('service'))
            if cat is None:
                continue
            svc = row.get('service') or 'Unknown'
            mapped[cat][svc] = mapped[cat].get(svc, 0.0) + (row.get('cost') or 0.0)

        categories = {}
        for cat in TECH_DEBT_CATEGORIES:
            if cat in INVENTORY_ONLY_CATEGORIES:
                categories[cat] = self._empty_td_category(
                    note=("Requires a resource-inventory (Reader) role; a "
                          "Cost-Management-Reader service principal cannot read "
                          "this category."))
                continue
            categories[cat] = self._td_build_cost_category(mapped.get(cat, {}))
        return categories

    @staticmethod
    def _td_build_cost_category(service_to_cost):
        """Assemble one cost-derived category from {service: cost}."""
        if not service_to_cost:
            cat = AzureCostCollector._empty_td_category()
            return cat
        items = [
            {"service": svc, "cost": round(cost, 2)}
            for svc, cost in service_to_cost.items()
            if round(cost, 2) != 0
        ]
        items.sort(key=lambda x: x['cost'], reverse=True)
        if not items:
            return AzureCostCollector._empty_td_category()
        total = round(sum(i['cost'] for i in items), 2)
        return {
            "has_data": True,
            "summary": [
                {"label": "Total spend", "value": total},
                {"label": "Services", "value": len(items)},
            ],
            "items": items,
            "chart": {
                "labels": [i['service'] for i in items],
                "values": [i['cost'] for i in items],
            },
        }

    def _td_licensing(self, service_costs):
        """Licensing / Hybrid-Benefit purchase mix from MeterCategory spend.

        purchase_mix aggregates license-related MeterCategory spend (Windows /
        SQL Server / reservations / savings plans, etc.). has_data True only
        when at least one license-related row carries cost. A cost-reader SP
        cannot enumerate License Configurations, so license_configs is always
        empty and the note explains why.
        """
        note = ("License configurations require a resource Reader role; showing "
                "license/Hybrid-Benefit purchase mix from Cost Management meters "
                "only.")
        try:
            by_meter = {}
            for row in service_costs:
                meter = row.get('meter') or ''
                low = meter.lower()
                if not any(frag in low for frag in LICENSE_METER_FRAGMENTS):
                    continue
                by_meter[meter] = by_meter.get(meter, 0.0) + (row.get('cost') or 0.0)

            purchase_mix = [
                {"type": meter, "cost": round(cost, 2)}
                for meter, cost in by_meter.items()
                if round(cost, 2) > 0
            ]
            purchase_mix.sort(key=lambda x: x['cost'], reverse=True)

            return {
                "has_data": bool(purchase_mix),
                "purchase_mix": purchase_mix,
                "license_configs": [],
                "note": note,
            }
        except Exception as e:
            return {"has_data": False, "purchase_mix": [], "license_configs": [],
                    "note": note, "error": str(e)}
