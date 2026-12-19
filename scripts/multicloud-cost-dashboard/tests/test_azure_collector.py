"""Unit tests for azure_collector.AzureCostCollector (stdlib unittest + mock).

Uses probe-captured fixtures from design.md:
 - MTD total: single 'global' row ~0.4785 USD (HTTP 200)
 - budgets: {"value": []} (HTTP 200)
 - Advisor cost recs: {"value": []} (HTTP 200)

requests and boto3 are patched; no network or AWS calls are made.
"""
import json
import unittest
from unittest import mock

import azure_collector
from azure_collector import AzureCostCollector, normalize


FAKE_SECRET = json.dumps({
    "AZURE_CLIENT_ID": "client-id",
    "AZURE_TENANT_ID": "tenant-id",
    "AZURE_CLIENT_SECRET": "shhh",
    "AZURE_SUBSCRIPTION_ID": "sub-id-from-secret",
})


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP {0}".format(self.status_code))


def make_sm_client(secret_string=FAKE_SECRET, raises=None):
    client = mock.Mock()
    if raises is not None:
        client.get_secret_value.side_effect = raises
    else:
        client.get_secret_value.return_value = {"SecretString": secret_string}
    return client


# Probe-captured Cost Management responses --------------------------------- #

def mtd_total_response(amount=0.478495023655914):
    return {
        "properties": {
            "columns": [
                {"name": "Cost", "type": "Number"},
                {"name": "Currency", "type": "String"},
            ],
            "rows": [[amount, "USD"]],
        }
    }


def cost_by_service_response(location="global", amount=0.478495023655914):
    return {
        "properties": {
            "columns": [
                {"name": "Cost", "type": "Number"},
                {"name": "ServiceName", "type": "String"},
                {"name": "ResourceLocation", "type": "String"},
            ],
            "rows": [[amount, "Virtual Machines", location]],
        }
    }


EMPTY_VALUE = {"value": []}
TOKEN_RESPONSE = {"access_token": "fake-token", "expires_in": 3600}


# FEAT-001 fixtures -------------------------------------------------------- #

def advisor_response(category="Cost"):
    """One Advisor recommendation with the given properties.category."""
    return {
        "value": [{
            "properties": {
                "category": category,
                "impact": "Medium",
                "impactedField": "Microsoft.Compute/virtualMachines",
                "impactedValue": "vm-prod-01",
                "shortDescription": {
                    "problem": "Right-size or shutdown underutilized VM",
                    "solution": "Resize vm-prod-01 to a smaller SKU",
                },
                "extendedProperties": {
                    "annualSavingsAmount": "120.0",
                    "savingsAmount": "10.0",
                },
                "resourceMetadata": {
                    "resourceId": "/subscriptions/s/resourceGroups/rg/providers/"
                                  "Microsoft.Compute/virtualMachines/vm-prod-01",
                },
            },
        }]
    }


def service_rows_response(rows):
    """ServiceName-grouped Cost Management response from (cost, service) pairs."""
    return {
        "properties": {
            "columns": [
                {"name": "Cost", "type": "Number"},
                {"name": "ServiceName", "type": "String"},
            ],
            "rows": [[cost, name] for cost, name in rows],
        }
    }


def cognitive_accounts_response(accounts):
    return {"value": [
        {"name": n, "kind": k, "location": loc, "id": rid}
        for (n, k, loc, rid) in accounts
    ]}


def token_metrics_response(processed=1000.0, generated=250.0):
    return {
        "value": [
            {
                "name": {"value": "ProcessedPromptTokens"},
                "timeseries": [{"data": [{"total": processed}]}],
            },
            {
                "name": {"value": "GeneratedTokens"},
                "timeseries": [{"data": [{"total": generated}]}],
            },
        ]
    }


def managed_clusters_response(clusters):
    return {"value": [
        {"name": n, "location": loc} for (n, loc) in clusters
    ]}


class BaseCollectorTest(unittest.TestCase):
    def setUp(self):
        # boto3.client -> fake secrets manager returning FAKE_SECRET
        self.boto_patch = mock.patch.object(
            azure_collector.boto3, 'client', return_value=make_sm_client())
        self.boto_patch.start()
        self.addCleanup(self.boto_patch.stop)

    def _route(self, post_map, get_map):
        """Return (post_fn, get_fn) that route by URL substring to fixtures."""
        def fake_post(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            for frag, resp in post_map.items():
                if frag in url:
                    return resp() if callable(resp) else FakeResponse(resp)
            return FakeResponse({"properties": {"columns": [], "rows": []}})

        def fake_get(url, **kwargs):
            for frag, resp in get_map.items():
                if frag in url:
                    return resp() if callable(resp) else FakeResponse(resp)
            return FakeResponse({"value": []})

        return fake_post, fake_get

    def _patch_http(self, post_fn, get_fn):
        """Context managers patching post, get, AND request (retry helper).

        The FEAT-001 fetchers go through ``requests.request`` via
        ``_request_with_retry``; dispatch it to the same post/get routers so a
        single fixture set drives every path.
        """
        def fake_request(method, url, **kwargs):
            if (method or '').upper() == 'POST':
                return post_fn(url, **kwargs)
            return get_fn(url, **kwargs)

        return (
            mock.patch.object(azure_collector.requests, 'post', side_effect=post_fn),
            mock.patch.object(azure_collector.requests, 'get', side_effect=get_fn),
            mock.patch.object(azure_collector.requests, 'request',
                              side_effect=fake_request),
        )

    def _collect(self, post_fn, get_fn, region='eastus'):
        p_post, p_get, p_req = self._patch_http(post_fn, get_fn)
        with p_post, p_get, p_req:
            return AzureCostCollector().collect_all(region)


class TestImportsAndShape(BaseCollectorTest):
    def test_no_azure_sdk_imported(self):
        import sys
        azure_mods = [m for m in sys.modules if m.startswith(('azure.', 'azure_mgmt'))
                      or m in ('azure', 'msal')]
        self.assertEqual(azure_mods, [], "no azure-* SDK should be imported")

    def test_collect_all_has_all_aws_keys_plus_provider(self):
        post_map = {'/query': lambda: FakeResponse(cost_by_service_response())}
        get_map = {}
        post_fn, get_fn = self._route(post_map, get_map)
        with mock.patch.object(azure_collector.requests, 'post', side_effect=post_fn), \
             mock.patch.object(azure_collector.requests, 'get', side_effect=get_fn):
            snap = AzureCostCollector().collect_all('eastus')

        expected = {
            'collected_at', 'region', 'current_month', 'last_month', 'cost_by_service',
            'daily_costs', 'forecast', 'anomalies', 'optimization', 'budgets',
            'savings_plans', 'tags_coverage', 'untagged_resources', 'ai_ml_costs',
        }
        self.assertTrue(expected.issubset(snap.keys()))
        self.assertEqual(snap['provider'], 'azure')


class TestRegionAttribution(BaseCollectorTest):
    def _run(self, region, location):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            grouping = body.get('dataset', {}).get('grouping', [])
            names = [g.get('name') for g in grouping]
            if 'ResourceLocation' in names:
                return FakeResponse(cost_by_service_response(location=location))
            return FakeResponse(mtd_total_response())

        with mock.patch.object(azure_collector.requests, 'post', side_effect=post_fn), \
             mock.patch.object(azure_collector.requests, 'get',
                               side_effect=lambda url, **k: FakeResponse(EMPTY_VALUE)):
            return AzureCostCollector().collect_all(region)

    def test_global_attributed_to_default_eastus(self):
        snap = self._run('eastus', 'global')
        self.assertTrue(len(snap['cost_by_service']) > 0)
        self.assertGreater(snap['current_month']['total'], 0)
        self.assertIn('global', snap['azure_locations_seen'])

    def test_east_us_display_name_matches_eastus(self):
        snap = self._run('eastus', 'East US')
        self.assertTrue(len(snap['cost_by_service']) > 0)
        self.assertGreater(snap['current_month']['total'], 0)

    def test_westus_on_global_only_is_empty(self):
        snap = self._run('westus', 'global')
        self.assertEqual(snap['cost_by_service'], [])
        self.assertEqual(snap['current_month']['total'], 0)

    def test_normalize_helper(self):
        self.assertEqual(normalize('East US'), 'eastus')
        self.assertEqual(normalize('eastus'), 'eastus')
        self.assertEqual(normalize('global'), 'global')


class TestEmptyFixtures(BaseCollectorTest):
    def test_empty_budgets_and_advisor(self):
        post_map = {'/query': lambda: FakeResponse(cost_by_service_response())}
        get_map = {'budgets': EMPTY_VALUE, 'recommendations': EMPTY_VALUE}
        post_fn, get_fn = self._route(post_map, get_map)
        with mock.patch.object(azure_collector.requests, 'post', side_effect=post_fn), \
             mock.patch.object(azure_collector.requests, 'get', side_effect=get_fn):
            snap = AzureCostCollector().collect_all('eastus')

        self.assertEqual(snap['budgets'], {"count": 0, "items": []})
        self.assertEqual(snap['optimization'], {"count": 0, "recommendations": []})


class TestNeverThrow(BaseCollectorTest):
    def test_secrets_manager_failure_does_not_raise(self):
        # Override boto3.client to a SM client that raises on get_secret_value.
        self.boto_patch.stop()
        failing = make_sm_client(raises=RuntimeError("AccessDenied"))
        with mock.patch.object(azure_collector.boto3, 'client', return_value=failing):
            snap = AzureCostCollector().collect_all('eastus')
        # restart base patch so addCleanup.stop() has a running patch
        self.boto_patch.start()

        self.assertEqual(snap['provider'], 'azure')
        self.assertEqual(snap['current_month']['total'], 0)
        self.assertIn('error', snap['current_month'])
        self.assertEqual(snap['savings_plans'],
                         {"coverage_pct": 0, "on_demand_cost": 0, "spend_covered": 0})
        # All 14 AWS keys still present
        for key in ('cost_by_service', 'daily_costs', 'forecast', 'anomalies',
                    'optimization', 'budgets', 'tags_coverage', 'untagged_resources',
                    'ai_ml_costs'):
            self.assertIn(key, snap)


class TestStaticShapes(BaseCollectorTest):
    def test_savings_plans_full_zeroed_shape(self):
        post_map = {'/query': lambda: FakeResponse(cost_by_service_response())}
        post_fn, get_fn = self._route(post_map, {})
        with mock.patch.object(azure_collector.requests, 'post', side_effect=post_fn), \
             mock.patch.object(azure_collector.requests, 'get', side_effect=get_fn):
            snap = AzureCostCollector().collect_all('eastus')
        self.assertEqual(snap['savings_plans'],
                         {"coverage_pct": 0, "on_demand_cost": 0, "spend_covered": 0})

    def test_untagged_resources_satisfies_template_keys(self):
        post_map = {'/query': lambda: FakeResponse(cost_by_service_response())}
        post_fn, get_fn = self._route(post_map, {})
        with mock.patch.object(azure_collector.requests, 'post', side_effect=post_fn), \
             mock.patch.object(azure_collector.requests, 'get', side_effect=get_fn):
            snap = AzureCostCollector().collect_all('eastus')

        ut = snap['untagged_resources']
        summary = ut['summary']
        self.assertEqual(summary['total_resources'], 0)
        self.assertEqual(summary['fully_untagged'], 0)
        self.assertEqual(summary['missing_required_tags'], 0)
        self.assertEqual(summary['by_service'], {})
        for tag in ('Name', 'Environment', 'Owner', 'Project', 'CostCenter'):
            self.assertEqual(summary['by_missing_tag'][tag], 0)
        self.assertEqual(ut['resources'], [])


class TestAzureRecommendations(BaseCollectorTest):
    def test_cost_rec_has_data_and_remediation(self):
        post_map = {'/query': lambda: FakeResponse(cost_by_service_response())}
        get_map = {'Microsoft.Advisor/recommendations': advisor_response("Cost")}
        post_fn, get_fn = self._route(post_map, get_map)
        snap = self._collect(post_fn, get_fn)

        recs = snap['azure_recommendations']
        self.assertTrue(recs['has_data'])
        self.assertEqual(recs['count'], 1)
        item = recs['items'][0]
        self.assertEqual(item['impacted_resource'], 'vm-prod-01')
        self.assertEqual(item['annual_savings'], 120.0)
        self.assertEqual(item['monthly_savings'], 10.0)

        rem = snap['azure_remediation']
        self.assertTrue(rem['has_data'])
        self.assertEqual(rem['count'], 1)
        self.assertTrue(rem['items'][0]['portal_link'].startswith(
            'https://portal.azure.com/#@/resource'))

    def test_non_cost_rec_is_empty(self):
        """HighAvailability-only recs (the verified live case) -> no data."""
        post_map = {'/query': lambda: FakeResponse(cost_by_service_response())}
        get_map = {'Microsoft.Advisor/recommendations':
                   advisor_response("HighAvailability")}
        post_fn, get_fn = self._route(post_map, get_map)
        snap = self._collect(post_fn, get_fn)

        self.assertFalse(snap['azure_recommendations']['has_data'])
        self.assertEqual(snap['azure_recommendations']['count'], 0)
        self.assertFalse(snap['azure_remediation']['has_data'])
        self.assertEqual(snap['azure_remediation']['items'], [])


class TestAzureAIServices(BaseCollectorTest):
    def test_ai_services_has_data(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            grouping = body.get('dataset', {}).get('grouping', [])
            names = [g.get('name') for g in grouping]
            if names == ['ServiceName']:
                return FakeResponse(service_rows_response([(5.0, 'Cognitive Services')]))
            return FakeResponse(cost_by_service_response())

        def get_fn(url, **kwargs):
            if 'Microsoft.CognitiveServices/accounts' in url:
                return FakeResponse(cognitive_accounts_response(
                    [('acc1', 'OpenAI', 'eastus',
                      '/subscriptions/s/providers/Microsoft.CognitiveServices/'
                      'accounts/acc1')]))
            return FakeResponse(EMPTY_VALUE)

        snap = self._collect(post_fn, get_fn)

        ai = snap['azure_ai_services']
        self.assertTrue(ai['has_data'])
        self.assertTrue(any(s['service'] == 'Cognitive Services' for s in ai['services']))
        self.assertEqual(len(ai['accounts']), 1)

    def test_ai_services_empty(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            grouping = body.get('dataset', {}).get('grouping', [])
            names = [g.get('name') for g in grouping]
            if names == ['ServiceName']:
                return FakeResponse(service_rows_response([(5.0, 'Virtual Machines')]))
            return FakeResponse(cost_by_service_response())

        snap = self._collect(post_fn, lambda url, **k: FakeResponse(EMPTY_VALUE))

        ai = snap['azure_ai_services']
        self.assertFalse(ai['has_data'])
        self.assertEqual(ai['services'], [])
        self.assertEqual(ai['accounts'], [])


class TestAzureAITokens(BaseCollectorTest):
    def test_tokens_has_data(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            grouping = body.get('dataset', {}).get('grouping', [])
            names = [g.get('name') for g in grouping]
            if names == ['ServiceName']:
                return FakeResponse(service_rows_response([(5.0, 'Cognitive Services')]))
            return FakeResponse(cost_by_service_response())

        def get_fn(url, **kwargs):
            if 'Microsoft.Insights/metrics' in url:
                return FakeResponse(token_metrics_response())
            if 'Microsoft.CognitiveServices/accounts' in url:
                return FakeResponse(cognitive_accounts_response(
                    [('acc1', 'OpenAI', 'eastus',
                      '/subscriptions/s/providers/Microsoft.CognitiveServices/'
                      'accounts/acc1')]))
            return FakeResponse(EMPTY_VALUE)

        snap = self._collect(post_fn, get_fn)

        tok = snap['azure_ai_tokens']
        self.assertTrue(tok['has_data'])
        self.assertEqual(len(tok['metrics']), 1)
        self.assertEqual(tok['metrics'][0]['processed_prompt_tokens'], 1000.0)
        self.assertEqual(tok['metrics'][0]['generated_tokens'], 250.0)

    def test_tokens_empty_without_accounts(self):
        post_map = {'/query': lambda: FakeResponse(cost_by_service_response())}
        post_fn, get_fn = self._route(post_map, {})
        snap = self._collect(post_fn, get_fn)

        tok = snap['azure_ai_tokens']
        self.assertFalse(tok['has_data'])
        self.assertEqual(tok['accounts'], [])
        self.assertEqual(tok['metrics'], [])


class TestAzureContainerCost(BaseCollectorTest):
    def test_container_has_data(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            grouping = body.get('dataset', {}).get('grouping', [])
            names = [g.get('name') for g in grouping]
            if names == ['ServiceName']:
                return FakeResponse(service_rows_response(
                    [(7.0, 'Azure Kubernetes Service')]))
            return FakeResponse(cost_by_service_response())

        def get_fn(url, **kwargs):
            if 'Microsoft.ContainerService/managedClusters' in url:
                return FakeResponse(managed_clusters_response([('aks-prod', 'eastus')]))
            return FakeResponse(EMPTY_VALUE)

        snap = self._collect(post_fn, get_fn)

        cc = snap['azure_container_cost']
        self.assertTrue(cc['has_data'])
        self.assertTrue(any(s['service'] == 'Azure Kubernetes Service'
                            for s in cc['services']))
        self.assertEqual(len(cc['clusters']), 1)
        self.assertEqual(cc['total_cost'], 7.0)

    def test_container_empty(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            grouping = body.get('dataset', {}).get('grouping', [])
            names = [g.get('name') for g in grouping]
            if names == ['ServiceName']:
                return FakeResponse(service_rows_response([(5.0, 'Virtual Machines')]))
            return FakeResponse(cost_by_service_response())

        snap = self._collect(post_fn, lambda url, **k: FakeResponse(EMPTY_VALUE))

        cc = snap['azure_container_cost']
        self.assertFalse(cc['has_data'])
        self.assertEqual(cc['services'], [])
        self.assertEqual(cc['clusters'], [])


def tech_debt_rows_response(rows):
    """ServiceName+MeterCategory grouped Cost Management response.

    rows: iterable of (cost, service_name, meter_category).
    """
    return {
        "properties": {
            "columns": [
                {"name": "Cost", "type": "Number"},
                {"name": "ServiceName", "type": "String"},
                {"name": "MeterCategory", "type": "String"},
            ],
            "rows": [[cost, svc, meter] for cost, svc, meter in rows],
        }
    }


class TestAzureTechDebt(BaseCollectorTest):
    """FEAT-004: Azure tech_debt key (cost-derived categories + licensing)."""

    def _td_query_response(self):
        return tech_debt_rows_response([
            (42.50, 'Virtual Machines', 'Virtual Machines'),
            (55.25, 'Azure Kubernetes Service', 'Azure Kubernetes Service'),
            (7.00, 'Storage', 'Storage'),
            (3.00, 'Azure SQL Database', 'SQL Database'),
            (2.00, 'Virtual Network', 'Virtual Network'),
            (12.00, 'Virtual Machines', 'Windows Server'),
        ])

    def test_cost_reachable_categories_populate(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            grouping = body.get('dataset', {}).get('grouping', [])
            names = [g.get('name') for g in grouping]
            if names == ['ServiceName', 'MeterCategory']:
                return FakeResponse(self._td_query_response())
            return FakeResponse(cost_by_service_response())

        snap = self._collect(post_fn, lambda url, **k: FakeResponse(EMPTY_VALUE))
        td = snap['tech_debt']
        self.assertEqual(td['provider'], 'azure')
        cats = td['categories']
        # Cost-mapped categories populate.
        self.assertTrue(cats['compute']['has_data'])
        self.assertTrue(cats['containers']['has_data'])
        self.assertTrue(cats['storage']['has_data'])
        self.assertTrue(cats['database']['has_data'])
        self.assertTrue(cats['network']['has_data'])
        # AKS lands in containers, not compute.
        services = {it['service'] for it in cats['containers']['items']}
        self.assertIn('Azure Kubernetes Service', services)
        self.assertNotIn('Azure Kubernetes Service',
                         {it['service'] for it in cats['compute']['items']})

    def test_inventory_categories_have_no_data(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            names = [g.get('name') for g in
                     body.get('dataset', {}).get('grouping', [])]
            if names == ['ServiceName', 'MeterCategory']:
                return FakeResponse(self._td_query_response())
            return FakeResponse(cost_by_service_response())

        snap = self._collect(post_fn, lambda url, **k: FakeResponse(EMPTY_VALUE))
        cats = snap['tech_debt']['categories']
        for inv in ('security', 'identity', 'compliance'):
            self.assertFalse(cats[inv]['has_data'])
            self.assertEqual(cats[inv]['items'], [])
            self.assertIn('note', cats[inv])

    def test_licensing_populates_from_meter_mix(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            names = [g.get('name') for g in
                     body.get('dataset', {}).get('grouping', [])]
            if names == ['ServiceName', 'MeterCategory']:
                return FakeResponse(self._td_query_response())
            return FakeResponse(cost_by_service_response())

        snap = self._collect(post_fn, lambda url, **k: FakeResponse(EMPTY_VALUE))
        lic = snap['tech_debt']['licensing']
        self.assertTrue(lic['has_data'])
        self.assertTrue(any(p['type'] == 'Windows Server'
                            for p in lic['purchase_mix']))
        self.assertEqual(lic['license_configs'], [])

    def test_every_category_fully_formed_shape(self):
        def post_fn(url, **kwargs):
            if 'oauth2' in url:
                return FakeResponse(TOKEN_RESPONSE)
            body = kwargs.get('json') or {}
            names = [g.get('name') for g in
                     body.get('dataset', {}).get('grouping', [])]
            if names == ['ServiceName', 'MeterCategory']:
                return FakeResponse(self._td_query_response())
            return FakeResponse(cost_by_service_response())

        snap = self._collect(post_fn, lambda url, **k: FakeResponse(EMPTY_VALUE))
        for cat in snap['tech_debt']['categories'].values():
            self.assertIn('has_data', cat)
            self.assertIn('summary', cat)
            self.assertIn('items', cat)
            self.assertIn('labels', cat['chart'])
            self.assertIn('values', cat['chart'])

    def test_never_throw_on_429(self):
        c = AzureCostCollector()
        c._token = 'fake-token'
        from datetime import datetime, timedelta
        c._token_expiry = datetime.utcnow() + timedelta(hours=1)

        def fake_request(method, url, **kwargs):
            return FakeResponse(EMPTY_VALUE, status=429)

        with mock.patch.object(azure_collector.requests, 'request',
                               side_effect=fake_request), \
             mock.patch.object(azure_collector.time, 'sleep', lambda s: None):
            td = c._get_azure_tech_debt('sub')  # must not raise

        self.assertEqual(td['provider'], 'azure')
        for cat in td['categories'].values():
            self.assertFalse(cat['has_data'])
        self.assertFalse(td['licensing']['has_data'])

    def test_never_throw_on_denied(self):
        c = AzureCostCollector()
        c._token = 'fake-token'
        from datetime import datetime, timedelta
        c._token_expiry = datetime.utcnow() + timedelta(hours=1)

        def fake_request(method, url, **kwargs):
            return FakeResponse({"error": "denied"}, status=403)

        with mock.patch.object(azure_collector.requests, 'request',
                               side_effect=fake_request):
            td = c._get_azure_tech_debt('sub')

        self.assertEqual(td['provider'], 'azure')
        for cat in td['categories'].values():
            self.assertFalse(cat['has_data'])

    def test_all_error_snapshot_has_tech_debt(self):
        self.boto_patch.stop()
        failing = make_sm_client(raises=RuntimeError('AccessDenied'))
        with mock.patch.object(azure_collector.boto3, 'client', return_value=failing):
            snap = AzureCostCollector().collect_all('eastus')
        self.boto_patch.start()

        self.assertIn('tech_debt', snap)
        td = snap['tech_debt']
        self.assertEqual(td['provider'], 'azure')
        self.assertEqual(set(td['categories'].keys()),
                         set(azure_collector.TECH_DEBT_CATEGORIES))
        for cat in td['categories'].values():
            self.assertFalse(cat['has_data'])
        self.assertFalse(td['licensing']['has_data'])


class TestRequestWithRetry(BaseCollectorTest):
    def _collector_with_token(self):
        c = AzureCostCollector()
        c._token = 'fake-token'
        from datetime import datetime, timedelta
        c._token_expiry = datetime.utcnow() + timedelta(hours=1)
        return c

    def test_429_then_200_resolves_to_has_data(self):
        c = self._collector_with_token()
        responses = [FakeResponse(EMPTY_VALUE, status=429),
                     FakeResponse(advisor_response("Cost"), status=200)]

        def fake_request(method, url, **kwargs):
            return responses.pop(0)

        with mock.patch.object(azure_collector.requests, 'request',
                               side_effect=fake_request), \
             mock.patch.object(azure_collector.time, 'sleep', lambda s: None):
            recs = c._get_azure_recommendations('sub')

        self.assertTrue(recs['has_data'])
        self.assertEqual(recs['count'], 1)

    def test_three_429s_degrade_to_no_data(self):
        c = self._collector_with_token()

        def fake_request(method, url, **kwargs):
            return FakeResponse(EMPTY_VALUE, status=429)

        with mock.patch.object(azure_collector.requests, 'request',
                               side_effect=fake_request), \
             mock.patch.object(azure_collector.time, 'sleep', lambda s: None):
            recs = c._get_azure_recommendations('sub')

        self.assertFalse(recs['has_data'])
        self.assertEqual(recs['count'], 0)


class TestNewKeysOnFailureSnapshot(BaseCollectorTest):
    def test_secrets_manager_failure_snapshot_has_new_keys(self):
        self.boto_patch.stop()
        failing = make_sm_client(raises=RuntimeError("AccessDenied"))
        with mock.patch.object(azure_collector.boto3, 'client', return_value=failing):
            snap = AzureCostCollector().collect_all('eastus')
        self.boto_patch.start()

        for key in ('azure_recommendations', 'azure_remediation',
                    'azure_ai_services', 'azure_ai_tokens', 'azure_container_cost'):
            self.assertIn(key, snap)
            self.assertIn('has_data', snap[key])
            self.assertFalse(snap[key]['has_data'])


if __name__ == '__main__':
    unittest.main()
