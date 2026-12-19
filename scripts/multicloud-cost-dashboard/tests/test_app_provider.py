"""Unit tests for the provider dimension wired into app.py (FEAT-002).

Uses the Flask test client and stdlib unittest. The Azure collector is mocked
via unittest.mock so no network or AWS calls are made. Snapshot files are
written into a per-test temp directory so the repo's data/ is never touched.
"""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import app as app_module


class ProviderHelpersTest(unittest.TestCase):
    """Pure-helper behaviour that needs a request/app context."""

    def setUp(self):
        self.ctx = app_module.app.test_request_context('/')
        self.ctx.push()

    def tearDown(self):
        self.ctx.pop()

    def test_get_current_provider_defaults_to_aws(self):
        with app_module.app.test_request_context('/'):
            self.assertEqual(app_module.get_current_provider(), 'aws')

    def test_get_current_provider_coerces_unknown(self):
        with app_module.app.test_request_context('/?provider=foo'):
            self.assertEqual(app_module.get_current_provider(), 'aws')

    def test_get_current_provider_accepts_known(self):
        with app_module.app.test_request_context('/?provider=azure'):
            self.assertEqual(app_module.get_current_provider(), 'azure')

    def test_get_current_region_aws_default(self):
        with app_module.app.test_request_context('/?provider=aws'):
            self.assertEqual(app_module.get_current_region(), 'us-east-1')

    def test_get_current_region_azure_default(self):
        with app_module.app.test_request_context('/?provider=azure'):
            self.assertEqual(app_module.get_current_region(), 'eastus')

    def test_get_current_region_explicit(self):
        with app_module.app.test_request_context('/?provider=azure&region=westus'):
            self.assertEqual(app_module.get_current_region(), 'westus')


class SnapshotFileNamingTest(unittest.TestCase):

    def test_azure_filename(self):
        path = app_module.snapshot_file_for('azure', 'eastus')
        self.assertTrue(path.endswith('cost_snapshot_azure_eastus.json'), path)

    def test_aws_filename_unchanged(self):
        path = app_module.snapshot_file_for('aws', 'us-east-1')
        self.assertTrue(path.endswith('cost_snapshot_us-east-1.json'), path)
        self.assertNotIn('azure', os.path.basename(path))

    def test_get_snapshot_file_default_provider_is_aws(self):
        path = app_module.get_snapshot_file('us-east-1')
        self.assertTrue(path.endswith('cost_snapshot_us-east-1.json'), path)


class RouteTest(unittest.TestCase):

    def setUp(self):
        app_module.app.config['TESTING'] = True
        self.client = app_module.app.test_client()
        # Redirect snapshot storage to a temp dir.
        self.tmpdir = tempfile.mkdtemp()
        self._orig_data_dir = app_module.DATA_DIR
        app_module.DATA_DIR = self.tmpdir
        # Reset the lazy Azure collector so each test controls it.
        app_module._azure_collector = None

    def tearDown(self):
        app_module.DATA_DIR = self._orig_data_dir
        app_module._azure_collector = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_health_unchanged(self):
        resp = self.client.get('/health')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"status": "healthy"})

    def test_aws_path_does_not_import_azure(self):
        # Fail loudly if the AWS request triggers the lazy Azure import.
        with mock.patch.object(app_module, '_get_azure_collector',
                               side_effect=AssertionError('azure imported on AWS path')):
            resp_default = self.client.get('/')
            resp_aws = self.client.get('/?provider=aws')
        self.assertEqual(resp_default.status_code, 200)
        self.assertEqual(resp_aws.status_code, 200)
        self.assertIsNone(app_module._azure_collector)

    def test_aws_option_block_byte_identical(self):
        # The rendered AWS region <option> block must match the pre-change
        # template exactly.
        resp = self.client.get('/')
        html = resp.get_data(as_text=True)
        expected = (
            '<option value="us-east-1" selected>US East (N. Virginia)</option>\n'
            '<option value="us-east-2" >US East (Ohio)</option>\n'
            '<option value="us-west-1" >US West (N. California)</option>\n'
            '<option value="us-west-2" >US West (Oregon)</option>\n'
            '<option value="eu-west-1" >Europe (Ireland)</option>\n'
            '<option value="eu-west-2" >Europe (London)</option>\n'
            '<option value="eu-central-1" >Europe (Frankfurt)</option>\n'
            '<option value="ap-southeast-1" >Asia Pacific (Singapore)</option>\n'
            '<option value="ap-southeast-2" >Asia Pacific (Sydney)</option>\n'
            '<option value="ap-northeast-1" >Asia Pacific (Tokyo)</option>\n'
            '<option value="ca-central-1" >Canada (Central)</option>\n'
            '<option value="sa-east-1" >South America (Sao Paulo)</option>'
        )
        self.assertIn(expected, html)

    def test_azure_page_renders_200(self):
        fake = mock.Mock()
        fake.collect_all.return_value = _azure_snapshot()
        # Pre-seed a snapshot so the page has data to render.
        with open(app_module.snapshot_file_for('azure', 'eastus'), 'w') as f:
            json.dump(_azure_snapshot(), f)
        with mock.patch.object(app_module, '_get_azure_collector', return_value=fake):
            resp = self.client.get('/?provider=azure&region=eastus')
        self.assertEqual(resp.status_code, 200)

    def test_refresh_azure_writes_azure_snapshot(self):
        fake = mock.Mock()
        fake.collect_all.return_value = _azure_snapshot()
        with mock.patch.object(app_module, '_get_azure_collector', return_value=fake):
            resp = self.client.post('/api/refresh',
                                    json={"provider": "azure", "region": "eastus"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload['provider'], 'azure')
        self.assertTrue(os.path.exists(app_module.snapshot_file_for('azure', 'eastus')))
        fake.collect_all.assert_called_once_with('eastus')

    def test_refresh_aws_writes_aws_snapshot(self):
        fake_collector = mock.Mock()
        fake_collector.collect_all.return_value = _aws_snapshot('us-west-2')
        with mock.patch.object(app_module, 'collector', fake_collector):
            resp = self.client.post('/api/refresh', json={"region": "us-west-2"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload['provider'], 'aws')
        aws_path = app_module.snapshot_file_for('aws', 'us-west-2')
        self.assertTrue(aws_path.endswith('cost_snapshot_us-west-2.json'))
        self.assertTrue(os.path.exists(aws_path))

    def test_refresh_unknown_provider_coerced_to_aws(self):
        fake_collector = mock.Mock()
        fake_collector.collect_all.return_value = _aws_snapshot('us-east-1')
        with mock.patch.object(app_module, 'collector', fake_collector):
            resp = self.client.post('/api/refresh', json={"provider": "foo"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['provider'], 'aws')

    def test_refresh_error_shape_unchanged(self):
        fake_collector = mock.Mock()
        fake_collector.collect_all.side_effect = RuntimeError("boom")
        with mock.patch.object(app_module, 'collector', fake_collector):
            resp = self.client.post('/api/refresh', json={"region": "us-east-1"})
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json(), {"status": "error", "message": "boom"})

    def test_api_snapshot_azure(self):
        snap = _azure_snapshot()
        with open(app_module.snapshot_file_for('azure', 'eastus'), 'w') as f:
            json.dump(snap, f)
        resp = self.client.get('/api/snapshot?provider=azure&region=eastus')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['provider'], 'azure')

    # ------------------------------------------------------------------ #
    # FEAT-002: azure data-driven tab/subtab rendering
    # ------------------------------------------------------------------ #
    def _seed_azure(self, snap):
        """Write an azure snapshot and patch the collector to return it."""
        with open(app_module.snapshot_file_for('azure', 'eastus'), 'w') as f:
            json.dump(snap, f)
        fake = mock.Mock()
        fake.collect_all.return_value = snap
        return mock.patch.object(app_module, '_get_azure_collector', return_value=fake)

    # The 6 azure views: (url, substring that proves real data rendered).
    _AZURE_VIEWS = [
        ('/recommendations?provider=azure&region=eastus', 'Idle VM detected'),
        ('/remediation?provider=azure&region=eastus', 'Resize or deallocate the VM'),
        ('/container-cost-optimization?provider=azure&region=eastus', 'Azure Kubernetes Service'),
        ('/finopsforai?provider=azure&region=eastus&subtab=llm-analyzer', 'Azure OpenAI'),
        ('/finopsforai?provider=azure&region=eastus&subtab=guardrails', 'my-openai'),
        ('/finopsforai?provider=azure&region=eastus&subtab=token-optimization', 'my-openai'),
    ]

    def test_azure_tabs_render_real_data(self):
        snap = _azure_snapshot_with_data()
        for url, needle in self._AZURE_VIEWS:
            with self._seed_azure(snap):
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            html = resp.get_data(as_text=True)
            self.assertIn(needle, html, url)
            self.assertNotIn('There is not enough data', html, url)

    def test_azure_tabs_render_empty_state(self):
        snap = _azure_snapshot()  # all new keys has_data False
        for url, _ in self._AZURE_VIEWS:
            with self._seed_azure(snap):
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            html = resp.get_data(as_text=True)
            self.assertIn('There is not enough data', html, url)

    def test_overview_aws_shows_credits(self):
        snap = _aws_snapshot('us-east-1')
        with open(app_module.snapshot_file_for('aws', 'us-east-1'), 'w') as f:
            json.dump(snap, f)
        fake = mock.Mock()
        fake.collect_all.return_value = snap
        with mock.patch.object(app_module, 'collector', fake):
            resp = self.client.get('/?provider=aws&region=us-east-1')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('Cost Covered by Credits', html)
        self.assertIn('110.25', html)
        # The gross service table populated.
        self.assertIn('AWSDevOpsAgent', html)

    def test_overview_azure_no_credits(self):
        snap = _azure_snapshot()  # no credits field
        with open(app_module.snapshot_file_for('azure', 'eastus'), 'w') as f:
            json.dump(snap, f)
        fake = mock.Mock()
        fake.collect_all.return_value = snap
        with mock.patch.object(app_module, '_get_azure_collector', return_value=fake):
            resp = self.client.get('/?provider=azure&region=eastus')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn('Cost Covered by Credits', html)

    # ------------------------------------------------------------------ #
    # FEAT-004: Architecture / FinOps Agent removal + Tech Debt tab
    # ------------------------------------------------------------------ #
    def test_removed_tabs_return_404_both_providers(self):
        for provider in ('aws', 'azure'):
            for path in ('/architecture', '/finopsagent'):
                resp = self.client.get('{0}?provider={1}'.format(path, provider))
                self.assertEqual(resp.status_code, 404,
                                 '{0} ({1})'.format(path, provider))

    def test_nav_has_tech_debt_after_container_and_no_removed_tabs(self):
        # AWS nav
        resp = self.client.get('/?provider=aws')
        html = resp.get_data(as_text=True)
        self.assertNotIn('>Architecture<', html)
        self.assertNotIn('>FinOps Agent<', html)
        self.assertIn('Tech Debt and Licensing', html)
        # The Tech Debt link appears after the Container Cost Optimization link.
        self.assertLess(html.index('Container Cost Optimization'),
                        html.index('Tech Debt and Licensing'))
        # Azure nav: lazily imports azure collector; patch it out (no snapshot).
        fake = mock.Mock()
        fake.collect_all.return_value = _azure_snapshot()
        with mock.patch.object(app_module, '_get_azure_collector', return_value=fake):
            resp_az = self.client.get('/?provider=azure&region=eastus')
        html_az = resp_az.get_data(as_text=True)
        self.assertNotIn('>Architecture<', html_az)
        self.assertNotIn('>FinOps Agent<', html_az)
        self.assertIn('Tech Debt and Licensing', html_az)
        self.assertLess(html_az.index('Container Cost Optimization'),
                        html_az.index('Tech Debt and Licensing'))

    def test_tech_debt_empty_renders_exact_empty_state_aws(self):
        snap = _aws_snapshot('us-east-1')
        snap['tech_debt'] = _empty_tech_debt('aws')
        with open(app_module.snapshot_file_for('aws', 'us-east-1'), 'w') as f:
            json.dump(snap, f)
        resp = self.client.get('/tech-debt-licensing?provider=aws&region=us-east-1')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('There are not enough data to report',
                      resp.get_data(as_text=True))

    def test_tech_debt_empty_renders_exact_empty_state_azure(self):
        snap = _azure_snapshot()
        snap['tech_debt'] = _empty_tech_debt('azure')
        with open(app_module.snapshot_file_for('azure', 'eastus'), 'w') as f:
            json.dump(snap, f)
        fake = mock.Mock()
        fake.collect_all.return_value = snap
        with mock.patch.object(app_module, '_get_azure_collector', return_value=fake):
            resp = self.client.get('/tech-debt-licensing?provider=azure&region=eastus')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('There are not enough data to report',
                      resp.get_data(as_text=True))

    def test_tech_debt_populated_renders_values_aws(self):
        snap = _aws_snapshot('us-east-1')
        snap['tech_debt'] = _populated_tech_debt_aws()
        with open(app_module.snapshot_file_for('aws', 'us-east-1'), 'w') as f:
            json.dump(snap, f)
        resp = self.client.get('/tech-debt-licensing?provider=aws&region=us-east-1')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # Real values render: the EC2 debt resource id and licensing purchase mix.
        self.assertIn('i-0abc', html)
        self.assertIn('On Demand', html)
        # Detailed per-resource Storage table (volume id + Encrypted column).
        self.assertIn('vol-0def', html)
        self.assertIn('>Encrypted<', html)
        # Detailed per-resource Network table (security-group id row).
        self.assertIn('sg-0open', html)
        # Storage/Network no longer use the bare aggregate Issue/Detail header.
        self.assertNotIn('<thead><tr><th>Issue</th><th>Detail</th></tr></thead>',
                         html)
        # At least one chart canvas is emitted.
        self.assertIn('tdCategoryBar', html)
        # Not every category is empty, so the all-empty string is not the whole tab.
        # (empty categories like database still show it, but populated ones do not).

    def test_tech_debt_populated_renders_values_azure(self):
        snap = _azure_snapshot()
        snap['tech_debt'] = _populated_tech_debt_azure()
        with open(app_module.snapshot_file_for('azure', 'eastus'), 'w') as f:
            json.dump(snap, f)
        fake = mock.Mock()
        fake.collect_all.return_value = snap
        with mock.patch.object(app_module, '_get_azure_collector', return_value=fake):
            resp = self.client.get('/tech-debt-licensing?provider=azure&region=eastus')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('Azure Kubernetes Service', html)
        self.assertIn('tdCategoryBar', html)

    def test_tech_debt_aws_path_does_not_import_azure(self):
        snap = _aws_snapshot('us-east-1')
        snap['tech_debt'] = _populated_tech_debt_aws()
        with open(app_module.snapshot_file_for('aws', 'us-east-1'), 'w') as f:
            json.dump(snap, f)
        with mock.patch.object(app_module, '_get_azure_collector',
                               side_effect=AssertionError('azure imported on AWS path')):
            resp = self.client.get('/tech-debt-licensing?provider=aws&region=us-east-1')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(app_module._azure_collector)

    def test_aws_tabs_unchanged_and_no_azure_import(self):
        # provider=aws (and omitted) must render the AWS static content and must
        # never trigger the lazy azure collector import.
        aws_urls = [
            '/recommendations', '/remediation', '/container-cost-optimization',
            '/finopsforai?subtab=llm-analyzer',
            '/finopsforai?subtab=guardrails',
            '/finopsforai?subtab=token-optimization',
        ]
        with mock.patch.object(app_module, '_get_azure_collector',
                               side_effect=AssertionError('azure imported on AWS path')):
            for url in aws_urls:
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, url)
                self.assertNotIn('There is not enough data',
                                 resp.get_data(as_text=True), url)
        self.assertIsNone(app_module._azure_collector)


def _aws_snapshot(region):
    return {
        "collected_at": "2024-01-01T00:00:00",
        "region": region,
        "current_month": {
            "total": 110.25,
            "credits_applied": -110.25,
            "net": 0.0,
            "start": "2026-10-01",
            "end": "2026-10-15",
        },
        "last_month": {"total": 95.00, "start": "2026-09-01", "end": "2026-10-01"},
        "cost_by_service": [
            {"service": "AWSDevOpsAgent", "cost": 91.17},
            {"service": "Amazon EC2", "cost": 12.08},
            {"service": "Amazon S3", "cost": 7.00},
        ],
        "daily_costs": [
            {"date": "2026-10-01", "cost": 7.35},
            {"date": "2026-10-02", "cost": 7.35},
        ],
        "forecast": {"total": 110.0, "note": "run-rate projection"},
        "optimization": {"recommendations": []},
        "tech_debt": _empty_tech_debt('aws'),
    }


_TD_CATEGORIES = ('compute', 'storage', 'database', 'containers',
                  'network', 'security', 'identity', 'compliance')


def _empty_tech_debt(provider):
    """All-empty, fully-formed tech_debt key (every category has_data False)."""
    return {
        "provider": provider,
        "categories": {
            cat: {"has_data": False, "summary": [], "items": [],
                  "chart": {"labels": [], "values": []}}
            for cat in _TD_CATEGORIES
        },
        "licensing": {"has_data": False, "purchase_mix": [],
                      "license_configs": [], "note": ""},
    }


def _populated_tech_debt_aws():
    """AWS tech_debt with several populated categories + licensing."""
    td = _empty_tech_debt('aws')
    td['categories']['compute'] = {
        "has_data": True,
        "summary": [{"label": "EC2 instances", "value": 2},
                    {"label": "Previous-gen instances", "value": 1}],
        "items": [{"resource_id": "i-0abc", "type": "EC2 instance",
                   "detail": "t2.micro \u00b7 running \u00b7 us-east-1a",
                   "state": "running",
                   "issue": "Previous-generation instance family"}],
        "chart": {"labels": ["Current-gen EC2", "Previous-gen EC2"],
                  "values": [1, 1]},
    }
    td['categories']['storage'] = {
        "has_data": True,
        "summary": [{"label": "EBS volumes", "value": 1},
                    {"label": "Unencrypted", "value": 1}],
        "items": [{"resource_id": "vol-0def", "type": "EBS volume",
                   "size": "30 GiB", "volume_type": "gp3",
                   "encrypted": "No", "state": "in-use",
                   "attachment": "i-0abc", "issue": "Unencrypted"}],
        "chart": {"labels": ["Unencrypted", "Legacy gp2", "Unattached",
                             "Stale snapshots"],
                  "values": [1, 0, 0, 0]},
    }
    td['categories']['network'] = {
        "has_data": True,
        "summary": [{"label": "Elastic IPs", "value": 1}],
        "items": [{"resource_id": "sg-0open", "type": "Security group",
                   "detail": "open ports: 22",
                   "issue": "Open to the internet (0.0.0.0/0)"}],
        "chart": {"labels": ["Attached EIPs", "Unattached EIPs",
                             "Custom VPCs", "Default VPCs"],
                  "values": [1, 0, 1, 0]},
    }
    td['categories']['identity'] = {
        "has_data": True,
        "summary": [{"label": "IAM users", "value": 1}],
        "items": [{"resource_id": "alice", "mfa": "No",
                   "stale_keys": 1, "attached_policies": 2}],
        "chart": {"labels": ["With MFA", "Without MFA"], "values": [0, 1]},
    }
    td['licensing'] = {
        "has_data": True,
        "purchase_mix": [{"type": "On Demand", "cost": 91.17},
                         {"type": "Standard Reserved Instances", "cost": 10.0}],
        "license_configs": [],
        "note": ("License Manager not accessible; showing purchase-type mix "
                 "from Cost Explorer only."),
    }
    return td


def _populated_tech_debt_azure():
    """Azure tech_debt with cost-derived categories + licensing; inventory empty."""
    td = _empty_tech_debt('azure')
    td['categories']['compute'] = {
        "has_data": True,
        "summary": [{"label": "Total spend", "value": 42.5},
                    {"label": "Services", "value": 1}],
        "items": [{"service": "Virtual Machines", "cost": 42.5}],
        "chart": {"labels": ["Virtual Machines"], "values": [42.5]},
    }
    td['categories']['containers'] = {
        "has_data": True,
        "summary": [{"label": "Total spend", "value": 55.25},
                    {"label": "Services", "value": 1}],
        "items": [{"service": "Azure Kubernetes Service", "cost": 55.25}],
        "chart": {"labels": ["Azure Kubernetes Service"], "values": [55.25]},
    }
    for inv in ('security', 'identity', 'compliance'):
        td['categories'][inv]['note'] = (
            "Requires a resource-inventory (Reader) role; a "
            "Cost-Management-Reader service principal cannot read this category.")
    td['licensing'] = {
        "has_data": True,
        "purchase_mix": [{"type": "Windows Server", "cost": 12.0}],
        "license_configs": [],
        "note": ("License configurations require a resource Reader role; "
                 "showing license/Hybrid-Benefit purchase mix from Cost "
                 "Management meters only."),
    }
    return td


def _azure_snapshot():
    return {
        "collected_at": "2024-01-01T00:00:00",
        "region": "eastus",
        "provider": "azure",
        "current_month": {"total": 0, "start": "2024-01-01", "end": "2024-01-15"},
        "last_month": {"total": 0, "start": "2023-12-01", "end": "2023-12-31"},
        "cost_by_service": [],
        "daily_costs": [],
        "forecast": {"total": 0},
        "anomalies": {"count": 0, "items": []},
        "optimization": {"count": 0, "recommendations": []},
        "budgets": {"count": 0, "items": []},
        "savings_plans": {"coverage_pct": 0, "on_demand_cost": 0, "spend_covered": 0},
        "tags_coverage": {"active_tags": 0},
        "untagged_resources": {
            "summary": {
                "total_resources": 0,
                "fully_untagged": 0,
                "missing_required_tags": 0,
            },
            "by_service": {},
            "by_missing_tag": {"Name": 0, "Environment": 0, "Owner": 0,
                               "Project": 0, "CostCenter": 0},
            "resources": [],
        },
        "ai_ml_costs": {
            "total_current_month": 0,
            "total_last_month": 0,
            "services": [],
            "monthly_trend": [],
            "forecast": {"total": 0},
            "sagemaker": {"endpoints": [], "training_jobs": [],
                          "notebook_instances": [], "models_count": 0},
            "bedrock": {"available": False},
        },
        # FEAT-002: additive azure-only keys (empty / has_data False variant).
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
        # FEAT-004: additive tech_debt key (all-empty variant).
        "tech_debt": _empty_tech_debt('azure'),
    }


def _azure_snapshot_with_data():
    """Azure snapshot whose 5 additive keys all carry real, renderable data."""
    snap = _azure_snapshot()
    snap["azure_recommendations"] = {
        "has_data": True,
        "count": 1,
        "items": [{
            "problem": "Idle VM detected",
            "solution": "Resize or deallocate the VM",
            "impacted_resource": "vm-prod-01",
            "impacted_type": "Microsoft.Compute/virtualMachines",
            "impact": "High",
            "annual_savings": 120.0,
            "monthly_savings": 10.0,
            "resource_id": "/subscriptions/x/vm-prod-01",
        }],
    }
    snap["azure_remediation"] = {
        "has_data": True,
        "count": 1,
        "items": [{
            "action": "Resize or deallocate the VM",
            "resource": "vm-prod-01",
            "impact": "High",
            "portal_link": "https://portal.azure.com/#@/resource/subscriptions/x/vm-prod-01",
        }],
    }
    snap["azure_ai_services"] = {
        "has_data": True,
        "services": [{
            "service": "Azure OpenAI",
            "current_month": 42.50,
            "last_month": 30.00,
            "change_pct": 41.7,
        }],
        "accounts": [{
            "name": "my-openai",
            "kind": "OpenAI",
            "location": "eastus",
            "resource_id": "/subscriptions/x/my-openai",
        }],
        "total_current_month": 42.50,
        "total_last_month": 30.00,
    }
    snap["azure_ai_tokens"] = {
        "has_data": True,
        "accounts": [{"name": "my-openai", "resource_id": "/subscriptions/x/my-openai"}],
        "metrics": [{
            "account": "my-openai",
            "processed_prompt_tokens": 12345.0,
            "generated_tokens": 6789.0,
        }],
    }
    snap["azure_container_cost"] = {
        "has_data": True,
        "services": [{"service": "Azure Kubernetes Service", "cost": 55.25}],
        "clusters": [{"name": "aks-prod", "location": "eastus"}],
        "total_cost": 55.25,
    }
    return snap


if __name__ == '__main__':
    unittest.main()
