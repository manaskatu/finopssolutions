"""Unit tests for collector.CostCollector overview methods (stdlib unittest + mock).

Patches collector.boto3.client so the 'ce' client is a Mock whose
get_cost_and_usage / get_cost_forecast return fixture dicts routed by the call's
Granularity / GroupBy. No network or AWS calls are made. No production cost
constants are used; fixtures live only in this module.
"""
import unittest
from datetime import datetime
from unittest import mock

import collector


def _money(amount):
    return {'UnblendedCost': {'Amount': str(amount), 'Unit': 'USD'}}


def _record_type_response(usage, credit):
    """MONTHLY response grouped by RECORD_TYPE (current-month call)."""
    return {
        'ResultsByTime': [{
            'Groups': [
                {'Keys': ['Usage'], 'Metrics': _money(usage)},
                {'Keys': ['Credit'], 'Metrics': _money(credit)},
            ],
        }],
    }


def _service_response(pairs):
    """MONTHLY response grouped by SERVICE from (name, amount) pairs."""
    return {
        'ResultsByTime': [{
            'Groups': [
                {'Keys': [name], 'Metrics': _money(amount)}
                for name, amount in pairs
            ],
        }],
    }


def _total_response(amount):
    """MONTHLY response with a single Total (last-month call)."""
    return {'ResultsByTime': [{'Total': {'UnblendedCost': {'Amount': str(amount)}}}]}


def _daily_response(amounts):
    """DAILY response: one bucket per amount with ascending dates."""
    results = []
    for i, amount in enumerate(amounts, start=1):
        date = '2026-10-{0:02d}'.format(i)
        results.append({
            'TimePeriod': {'Start': date, 'End': date},
            'Total': {'UnblendedCost': {'Amount': str(amount)}},
        })
    return {'ResultsByTime': results}


class CollectorFixture(unittest.TestCase):
    """Builds a CostCollector with a mocked CE client and a routing get_cost_and_usage."""

    def setUp(self):
        self.now = datetime(2026, 10, 15)
        self.ce = mock.Mock()
        self.calls = []  # capture kwargs for assertions

        self.service_pairs = [
            ('AWSDevOpsAgent', 91.17),
        ] + [('Service{0}'.format(i), 1.00 + i) for i in range(1, 15)] + [
            ('ZeroCostSvc', 0.0),  # excluded by >0.001 threshold
        ]
        self.daily_amounts = [7.35] * 14

        def route(**kwargs):
            self.calls.append(kwargs)
            gran = kwargs.get('Granularity')
            groupby = kwargs.get('GroupBy')
            keys = [g['Key'] for g in groupby] if groupby else []
            if gran == 'DAILY':
                return _daily_response(self.daily_amounts)
            if keys == ['RECORD_TYPE']:
                return _record_type_response(110.2513, -110.2513)
            if keys == ['SERVICE']:
                return _service_response(self.service_pairs)
            # last-month total call (MONTHLY, no groupby)
            return _total_response(95.00)

        self.ce.get_cost_and_usage.side_effect = route
        self.ce.get_cost_forecast.return_value = {'Total': {'Amount': '40.00'}}

        self.c = collector.CostCollector()
        self.c.region = 'us-east-1'
        self.c.ce = self.ce

    def _assert_no_region_filter(self):
        for kwargs in self.calls:
            flt = kwargs.get('Filter')
            if flt and 'Dimensions' in flt:
                self.assertNotEqual(
                    flt['Dimensions'].get('Key'), 'REGION',
                    "overview call must not use the REGION filter")


class TestCurrentMonthGrossAndCredits(CollectorFixture):
    def test_gross_total_and_credits(self):
        r = self.c._get_current_month_cost(self.now)
        self.assertEqual(r['total'], 110.25)
        self.assertEqual(r['credits_applied'], -110.25)
        self.assertEqual(r['net'], 0.0)
        self.assertIn('start', r)
        self.assertIn('end', r)
        self._assert_no_region_filter()

    def test_error_shape_preserved(self):
        self.ce.get_cost_and_usage.side_effect = RuntimeError('boom')
        r = self.c._get_current_month_cost(self.now)
        self.assertEqual(r['total'], 0)
        self.assertIn('error', r)


class TestLastMonthGross(CollectorFixture):
    def test_total_from_usage_filter(self):
        r = self.c._get_last_month_cost(self.now)
        self.assertEqual(r['total'], 95.00)
        self.assertIn('start', r)
        self.assertIn('end', r)
        # last-month call uses the usage filter, never region.
        self._assert_no_region_filter()
        self.assertTrue(any(
            (k.get('Filter') or {}).get('Dimensions', {}).get('Key') == 'RECORD_TYPE'
            for k in self.calls))


class TestCostByServiceGross(CollectorFixture):
    def test_counts_active_and_sorted(self):
        r = self.c._get_cost_by_service(self.now)
        # 15 nonzero services (AWSDevOpsAgent + 14 others); zero-cost excluded.
        self.assertEqual(len(r), 15)
        self.assertEqual(r[0]['service'], 'AWSDevOpsAgent')
        costs = [s['cost'] for s in r]
        self.assertEqual(costs, sorted(costs, reverse=True))
        self.assertFalse(any(s['service'] == 'ZeroCostSvc' for s in r))
        self._assert_no_region_filter()

    def test_active_count_16(self):
        # 16 active services like the live account (one lead + 15 others >0.001).
        self.service_pairs = [('AWSDevOpsAgent', 91.17)] + [
            ('Service{0}'.format(i), 1.00 + i) for i in range(1, 16)
        ]
        r = self.c._get_cost_by_service(self.now)
        self.assertEqual(len(r), 16)


class TestDailyCostsGross(CollectorFixture):
    def test_fourteen_nonzero_ascending(self):
        r = self.c._get_daily_costs(self.now)
        self.assertEqual(len(r), 14)
        for d in r:
            self.assertGreater(d['cost'], 0)
        dates = [d['date'] for d in r]
        self.assertEqual(dates, sorted(dates))
        self._assert_no_region_filter()


class TestForecast(CollectorFixture):
    def test_ce_path_used_when_positive(self):
        r = self.c._get_forecast(self.now)
        self.assertEqual(r['total'], 40.00)
        self.assertNotIn('note', r)

    def test_runrate_fallback_when_ce_raises(self):
        self.ce.get_cost_forecast.side_effect = RuntimeError('cannot forecast')
        r = self.c._get_forecast(self.now)
        self.assertGreater(r['total'], 0)
        self.assertEqual(r['note'], 'run-rate projection')

    def test_runrate_fallback_when_ce_zero(self):
        self.ce.get_cost_forecast.side_effect = None
        self.ce.get_cost_forecast.return_value = {'Total': {'Amount': '0'}}
        r = self.c._get_forecast(self.now)
        self.assertGreater(r['total'], 0)
        self.assertEqual(r['note'], 'run-rate projection')


class TestCollectAllSnapshotKeys(unittest.TestCase):
    def test_snapshot_shape(self):
        now = datetime(2026, 10, 15)

        ce = mock.Mock()

        def route(**kwargs):
            gran = kwargs.get('Granularity')
            groupby = kwargs.get('GroupBy')
            keys = [g['Key'] for g in groupby] if groupby else []
            if gran == 'DAILY':
                return _daily_response([7.35] * 14)
            if keys == ['RECORD_TYPE']:
                return _record_type_response(110.2513, -110.2513)
            if keys == ['SERVICE']:
                return _service_response([('AWSDevOpsAgent', 91.17),
                                          ('Amazon EC2', 12.0)])
            return _total_response(95.0)

        ce.get_cost_and_usage.side_effect = route
        ce.get_cost_forecast.return_value = {'Total': {'Amount': '40.00'}}

        # Other collector clients are irrelevant here; patch boto3.client to
        # route 'ce' to our mock and everything else to a generic mock.
        def client_factory(name, **kwargs):
            if name == 'ce':
                return ce
            m = mock.Mock()
            if name == 'sts':
                m.get_caller_identity.return_value = {'Account': '000000000000'}
            # make paginators / list calls return empty so other methods no-op
            m.get_paginator.return_value.paginate.return_value = []
            return m

        with mock.patch.object(collector.boto3, 'client', side_effect=client_factory):
            data = collector.CostCollector().collect_all('us-east-1')

        cm = data['current_month']
        for key in ('total', 'credits_applied', 'net', 'start', 'end'):
            self.assertIn(key, cm)
        self.assertEqual(cm['total'], 110.25)
        self.assertEqual(cm['credits_applied'], -110.25)
        # Snapshot key set unchanged in name.
        for key in ('collected_at', 'region', 'current_month', 'last_month',
                    'cost_by_service', 'daily_costs', 'forecast', 'anomalies',
                    'optimization', 'budgets', 'savings_plans', 'tags_coverage',
                    'untagged_resources', 'ai_ml_costs'):
            self.assertIn(key, data)


class TestOptimizationRecommendations(unittest.TestCase):
    """Compute Optimizer merge: EC2/EBS empty, Lambda+ASG+ECS present, per-type isolation."""

    LAMBDA_SAVINGS = 12.34

    def _build(self):
        co = mock.Mock()
        # Mirror the live account: EC2 and EBS empty.
        co.get_ec2_instance_recommendations.return_value = {'instanceRecommendations': []}
        co.get_ebs_volume_recommendations.return_value = {'volumeRecommendations': []}
        # One Lambda recommendation with recommended memory + savings.
        co.get_lambda_function_recommendations.return_value = {
            'lambdaFunctionRecommendations': [{
                'functionArn': 'arn:aws:lambda:us-east-1:000000000000:function:my-fn',
                'finding': 'NotOptimized',
                'currentMemorySize': 512,
                'memorySizeRecommendationOptions': [{
                    'memorySize': 256,
                    'estimatedMonthlySavings': {'value': self.LAMBDA_SAVINGS},
                }],
            }],
        }
        co.get_auto_scaling_group_recommendations.return_value = {
            'autoScalingGroupRecommendations': [{
                'autoScalingGroupName': 'web-asg',
                'finding': 'Overprovisioned',
                'currentConfiguration': {'instanceType': 'm5.xlarge'},
                'recommendationOptions': [{
                    'configuration': {'instanceType': 'm5.large'},
                    'estimatedMonthlySavings': {'value': 5.0},
                }],
            }],
        }
        co.get_ecs_service_recommendations.return_value = {
            'ecsServiceRecommendations': [{
                'serviceArn': 'arn:aws:ecs:us-east-1:000000000000:service/cluster/svc-a',
                'finding': 'Overprovisioned',
                'currentServiceConfiguration': {'memory': 1024, 'cpu': 512},
                'recommendationOptions': [{
                    'estimatedMonthlySavings': {'value': 3.0},
                }],
            }],
        }
        c = collector.CostCollector()
        c.region = 'us-east-1'
        c.co = co
        return c, co

    def test_lambda_recommendation_included(self):
        c, _ = self._build()
        out = c._get_optimization_recommendations()
        self.assertGreaterEqual(out['count'], 1)
        lambdas = [r for r in out['recommendations'] if r['resource_type'] == 'Lambda']
        self.assertEqual(len(lambdas), 1)
        self.assertEqual(lambdas[0]['resource_id'], 'my-fn')
        self.assertEqual(lambdas[0]['current'], '512 MB memory')
        self.assertEqual(lambdas[0]['recommended'], '256 MB memory')
        self.assertEqual(lambdas[0]['monthly_savings'], self.LAMBDA_SAVINGS)
        total_savings = sum(r['monthly_savings'] for r in out['recommendations'])
        self.assertGreaterEqual(total_savings, 1)

    def test_asg_and_ecs_included(self):
        c, _ = self._build()
        out = c._get_optimization_recommendations()
        types = {r['resource_type'] for r in out['recommendations']}
        self.assertIn('AutoScalingGroup', types)
        self.assertIn('ECS', types)
        asg = next(r for r in out['recommendations'] if r['resource_type'] == 'AutoScalingGroup')
        self.assertEqual(asg['resource_id'], 'web-asg')
        self.assertEqual(asg['current'], 'm5.xlarge')
        self.assertEqual(asg['recommended'], 'm5.large')
        ecs = next(r for r in out['recommendations'] if r['resource_type'] == 'ECS')
        self.assertEqual(ecs['resource_id'], 'svc-a')

    def test_per_type_isolation(self):
        # One failing type must not zero the others.
        c, co = self._build()
        co.get_ec2_instance_recommendations.side_effect = RuntimeError('AccessDenied')
        out = c._get_optimization_recommendations()
        lambdas = [r for r in out['recommendations'] if r['resource_type'] == 'Lambda']
        self.assertEqual(len(lambdas), 1)
        self.assertGreaterEqual(out['count'], 1)

    def test_never_throws_shape(self):
        c = collector.CostCollector()
        c.region = 'us-east-1'
        c.co = mock.Mock()
        c.co.get_ec2_instance_recommendations.side_effect = RuntimeError('boom')
        c.co.get_ebs_volume_recommendations.side_effect = RuntimeError('boom')
        c.co.get_lambda_function_recommendations.side_effect = RuntimeError('boom')
        c.co.get_auto_scaling_group_recommendations.side_effect = RuntimeError('boom')
        c.co.get_ecs_service_recommendations.side_effect = RuntimeError('boom')
        out = c._get_optimization_recommendations()
        self.assertEqual(out['count'], 0)
        self.assertEqual(out['recommendations'], [])


def _paginator(pages):
    """Return a mock whose get_paginator(...).paginate(...) yields `pages`."""
    pag = mock.Mock()
    pag.paginate.return_value = pages
    return pag


class TestTechDebt(unittest.TestCase):
    """FEAT-004: tech_debt orchestrator + per-category never-throw behaviour.

    Each helper builds its own boto3 client inside self.region, so we patch
    collector.boto3.client with a factory that routes by service name to a
    purpose-built mock. The CE client (licensing purchase mix) is injected via
    c.ce. No network or AWS calls are made.
    """

    def setUp(self):
        self.now = datetime(2026, 10, 15)

    # -- client builders ------------------------------------------------ #
    def _ec2_populated(self):
        ec2 = mock.Mock()
        pagers = {
            'describe_instances': _paginator([{
                'Reservations': [{'Instances': [
                    {'InstanceId': 'i-cur', 'InstanceType': 't3.micro'},
                    {'InstanceId': 'i-old', 'InstanceType': 't2.micro'},
                ]}],
            }]),
            'describe_volumes': _paginator([{
                'Volumes': [
                    {'Encrypted': False, 'VolumeType': 'gp2', 'State': 'available'},
                    {'Encrypted': True, 'VolumeType': 'gp3', 'State': 'in-use'},
                ],
            }]),
            'describe_snapshots': _paginator([{'Snapshots': []}]),
            'describe_security_groups': _paginator([{
                'SecurityGroups': [{
                    'GroupId': 'sg-open',
                    'IpPermissions': [{'IpRanges': [{'CidrIp': '0.0.0.0/0'}]}],
                }],
            }]),
        }
        ec2.get_paginator.side_effect = lambda name: pagers[name]
        ec2.describe_addresses.return_value = {
            'Addresses': [{'PublicIp': '1.2.3.4'}]}  # no AssociationId -> unattached
        ec2.describe_vpcs.return_value = {'Vpcs': [{'IsDefault': True}]}
        return ec2

    def _lambda_populated(self):
        lam = mock.Mock()
        lam.get_paginator.return_value = _paginator([{
            'Functions': [
                {'FunctionName': 'fn-ok', 'Runtime': 'python3.12'},
                {'FunctionName': 'fn-old', 'Runtime': 'python2.7'},
            ],
        }])
        return lam

    def _rds_populated(self):
        rds = mock.Mock()
        rds.get_paginator.return_value = _paginator([{
            'DBInstances': [
                {'DBInstanceIdentifier': 'db1', 'Engine': 'mysql',
                 'EngineVersion': '5.7.44'},
            ],
        }])
        return rds

    def _iam_populated(self):
        iam = mock.Mock()
        iam.get_paginator.return_value = _paginator([{
            'Users': [{'UserName': 'alice'}],
        }])
        iam.list_mfa_devices.return_value = {'MFADevices': []}
        iam.list_access_keys.return_value = {'AccessKeyMetadata': []}
        iam.list_attached_user_policies.return_value = {'AttachedPolicies': []}
        return iam

    def _config_populated(self):
        cfg = mock.Mock()
        cfg.get_paginator.return_value = _paginator([{
            'ConfigRules': [{'ConfigRuleName': 'r1'}],
        }])
        cfg.describe_compliance_by_config_rule.return_value = {
            'ComplianceByConfigRules': [
                {'ConfigRuleName': 'r1',
                 'Compliance': {'ComplianceType': 'NON_COMPLIANT'}},
            ],
        }
        return cfg

    def _eks_populated(self):
        eks = mock.Mock()
        eks.get_paginator.return_value = _paginator([{'clusters': ['c1']}])
        eks.describe_cluster.return_value = {'cluster': {'version': '1.25'}}
        return eks

    def _ecs_empty(self):
        ecs = mock.Mock()
        ecs.get_paginator.return_value = _paginator([{'clusterArns': []}])
        return ecs

    def _ce_mock(self):
        ce = mock.Mock()
        ce.get_cost_and_usage.return_value = {
            'ResultsByTime': [{
                'Groups': [
                    {'Keys': ['On Demand'],
                     'Metrics': {'UnblendedCost': {'Amount': '91.17'}}},
                    {'Keys': ['Standard Reserved Instances'],
                     'Metrics': {'UnblendedCost': {'Amount': '10.0'}}},
                ],
            }],
        }
        return ce

    def _build_populated(self):
        ec2 = self._ec2_populated()
        lam = self._lambda_populated()
        rds = self._rds_populated()
        iam = self._iam_populated()
        cfg = self._config_populated()
        eks = self._eks_populated()
        ecs = self._ecs_empty()
        sh = mock.Mock()
        sh.get_findings.return_value = {'Findings': []}
        lm = mock.Mock()
        lm.list_license_configurations.return_value = {'LicenseConfigurations': []}

        clients = {'ec2': ec2, 'lambda': lam, 'rds': rds, 'iam': iam,
                   'config': cfg, 'eks': eks, 'ecs': ecs, 'securityhub': sh,
                   'license-manager': lm}

        def factory(name, **kwargs):
            return clients.get(name, mock.Mock())

        c = collector.CostCollector()
        c.region = 'us-east-1'
        c.ce = self._ce_mock()
        return c, factory

    # -- tests ---------------------------------------------------------- #
    def test_populated_categories_flip_has_data(self):
        c, factory = self._build_populated()
        with mock.patch.object(collector.boto3, 'client', side_effect=factory):
            td = c._get_tech_debt(self.now)

        self.assertEqual(td['provider'], 'aws')
        cats = td['categories']
        self.assertTrue(cats['compute']['has_data'])
        self.assertTrue(cats['storage']['has_data'])
        self.assertTrue(cats['database']['has_data'])
        self.assertTrue(cats['containers']['has_data'])
        self.assertTrue(cats['network']['has_data'])
        self.assertTrue(cats['security']['has_data'])
        self.assertTrue(cats['identity']['has_data'])
        self.assertTrue(cats['compliance']['has_data'])
        # Every category always carries the four keys + chart labels/values.
        for cat in cats.values():
            self.assertIn('has_data', cat)
            self.assertIn('summary', cat)
            self.assertIn('items', cat)
            self.assertIn('labels', cat['chart'])
            self.assertIn('values', cat['chart'])

    def test_detection_signals(self):
        c, factory = self._build_populated()
        with mock.patch.object(collector.boto3, 'client', side_effect=factory):
            td = c._get_tech_debt(self.now)
        cats = td['categories']
        # Previous-gen EC2 (t2) + deprecated Lambda runtime (python2.7) detected.
        issues = {it.get('issue') for it in cats['compute']['items']}
        self.assertIn('Previous-generation instance family', issues)
        self.assertIn('Deprecated / unsupported runtime', issues)
        # Unencrypted EBS surfaced in storage (count 1).
        storage_issues = {it['issue'] for it in cats['storage']['items']}
        self.assertTrue(any('Unencrypted' in i for i in storage_issues))
        # Open SG in security.
        self.assertTrue(any(it.get('issue', '').startswith('Ingress open')
                            for it in cats['security']['items']))
        # IAM user with no MFA.
        self.assertEqual(cats['identity']['items'][0]['mfa'], 'No')
        # Config non-compliant rule.
        self.assertTrue(any(it['issue'] == 'Non-compliant'
                            for it in cats['compliance']['items']))

    def test_per_resource_itemization(self):
        """Strict tech-debt view: Compute/Storage/Network list ONLY flagged
        (debt) resources per-resource; clean resources are excluded."""
        c, factory = self._build_populated()
        with mock.patch.object(collector.boto3, 'client', side_effect=factory):
            td = c._get_tech_debt(self.now)
        cats = td['categories']

        # Compute: strict view keeps ONLY the flagged resources (previous-gen
        # EC2 + deprecated runtime); the clean ones (i-cur, fn-ok) are dropped.
        compute_items = cats['compute']['items']
        ids = {it['resource_id'] for it in compute_items}
        self.assertNotIn('i-cur', ids)   # clean -> excluded
        self.assertNotIn('fn-ok', ids)   # clean -> excluded
        self.assertIn('i-old', ids)      # previous-gen -> debt
        self.assertIn('fn-old', ids)     # deprecated runtime -> debt
        for it in compute_items:
            self.assertNotIn(
                it['issue'].strip().lower(),
                collector.CostCollector._TD_CLEAN_ISSUES,
            )

        # Storage: one row per FLAGGED volume with per-volume fields; the clean
        # (encrypted, no-issue) volume is excluded.
        storage_items = cats['storage']['items']
        self.assertTrue(len(storage_items) >= 1)
        for it in storage_items:
            self.assertIn('encrypted', it)
            self.assertIn('volume_type', it)
            self.assertIn('attachment', it)
        unenc = [it for it in storage_items if it['encrypted'] == 'No']
        self.assertEqual(len(unenc), 1)
        self.assertIn('Unencrypted', unenc[0]['issue'])

    def test_clean_category_flips_to_empty(self):
        """An all-clean category reports has_data False with no items, so the
        tab renders the honest empty-state instead of a clean roster."""
        cats = {
            "compute": {
                "has_data": True,
                "summary": [{"label": "EC2 instances", "value": 2}],
                "items": [
                    {"resource_id": "i-cur", "type": "EC2 instance",
                     "issue": "Current-gen, no action"},
                    {"resource_id": "fn-ok", "type": "Lambda function",
                     "issue": "Supported runtime"},
                ],
                "chart": {"labels": [], "values": []},
            },
        }
        collector.CostCollector._filter_td_to_debt_only(cats)
        self.assertEqual(cats["compute"]["items"], [])
        self.assertFalse(cats["compute"]["has_data"])
        # Summary is preserved (KPI cards still show the full inventory count).
        self.assertTrue(cats["compute"]["summary"])

    def test_licensing_falls_back_to_ce_when_lm_denied(self):
        c, factory = self._build_populated()
        # Make License Manager deny; CE purchase mix must still populate.
        denied_clients = {}

        def factory_lm_denied(name, **kwargs):
            client = factory(name)
            if name == 'license-manager':
                client.list_license_configurations.side_effect = \
                    RuntimeError('AccessDenied')
            return client

        with mock.patch.object(collector.boto3, 'client',
                               side_effect=factory_lm_denied):
            lic = c._get_td_licensing(self.now)

        self.assertTrue(lic['has_data'])
        self.assertTrue(any(p['type'] == 'On Demand' for p in lic['purchase_mix']))
        self.assertEqual(lic['license_configs'], [])
        self.assertIn('Cost Explorer', lic['note'])

    def test_all_denied_returns_empty_never_throws(self):
        c = collector.CostCollector()
        c.region = 'us-east-1'
        c.ce = mock.Mock()
        c.ce.get_cost_and_usage.side_effect = RuntimeError('denied')

        def factory(name, **kwargs):
            m = mock.Mock()
            m.get_paginator.side_effect = RuntimeError('AccessDenied')
            m.describe_addresses.side_effect = RuntimeError('AccessDenied')
            m.describe_vpcs.side_effect = RuntimeError('AccessDenied')
            m.list_license_configurations.side_effect = RuntimeError('AccessDenied')
            return m

        with mock.patch.object(collector.boto3, 'client', side_effect=factory):
            td = c._get_tech_debt(self.now)  # must not raise

        self.assertEqual(td['provider'], 'aws')
        for cat in td['categories'].values():
            self.assertFalse(cat['has_data'])
            self.assertEqual(cat['items'], [])
        self.assertFalse(td['licensing']['has_data'])

    def test_empty_inventory_is_not_has_data(self):
        # Zero instances/volumes/users/clusters/rules -> has_data False, no throw.
        def factory(name, **kwargs):
            m = mock.Mock()
            empty = {
                'describe_instances': [{'Reservations': []}],
                'list_functions': [{'Functions': []}],
                'describe_volumes': [{'Volumes': []}],
                'describe_snapshots': [{'Snapshots': []}],
                'describe_db_instances': [{'DBInstances': []}],
                'list_clusters': [{'clusters': [], 'clusterArns': []}],
                'describe_security_groups': [{'SecurityGroups': []}],
                'list_users': [{'Users': []}],
                'describe_config_rules': [{'ConfigRules': []}],
            }
            m.get_paginator.side_effect = lambda n: _paginator(empty.get(n, [{}]))
            m.describe_addresses.return_value = {'Addresses': []}
            m.describe_vpcs.return_value = {'Vpcs': []}
            m.get_findings.return_value = {'Findings': []}
            m.list_license_configurations.return_value = {'LicenseConfigurations': []}
            return m

        c = collector.CostCollector()
        c.region = 'us-east-1'
        c.ce = mock.Mock()
        c.ce.get_cost_and_usage.return_value = {'ResultsByTime': []}
        with mock.patch.object(collector.boto3, 'client', side_effect=factory):
            td = c._get_tech_debt(self.now)

        cats = td['categories']
        self.assertFalse(cats['compute']['has_data'])
        self.assertFalse(cats['storage']['has_data'])
        self.assertFalse(cats['database']['has_data'])
        self.assertFalse(cats['containers']['has_data'])
        self.assertFalse(cats['identity']['has_data'])
        self.assertFalse(cats['compliance']['has_data'])
        self.assertFalse(td['licensing']['has_data'])

    def test_collect_all_keeps_14_keys_and_adds_tech_debt(self):
        now = datetime(2026, 10, 15)

        ce = mock.Mock()

        def route(**kwargs):
            gran = kwargs.get('Granularity')
            groupby = kwargs.get('GroupBy')
            keys = [g['Key'] for g in groupby] if groupby else []
            if gran == 'DAILY':
                return _daily_response([7.35] * 14)
            if keys == ['RECORD_TYPE']:
                return _record_type_response(110.2513, -110.2513)
            if keys == ['SERVICE']:
                return _service_response([('AWSDevOpsAgent', 91.17)])
            if keys == ['PURCHASE_TYPE']:
                return {'ResultsByTime': [{'Groups': [
                    {'Keys': ['On Demand'],
                     'Metrics': {'UnblendedCost': {'Amount': '91.17'}}},
                ]}]}
            return _total_response(95.0)

        ce.get_cost_and_usage.side_effect = route
        ce.get_cost_forecast.return_value = {'Total': {'Amount': '40.00'}}

        def client_factory(name, **kwargs):
            if name == 'ce':
                return ce
            m = mock.Mock()
            if name == 'sts':
                m.get_caller_identity.return_value = {'Account': '000000000000'}
            m.get_paginator.return_value.paginate.return_value = []
            m.describe_addresses.return_value = {'Addresses': []}
            m.describe_vpcs.return_value = {'Vpcs': []}
            m.get_findings.return_value = {'Findings': []}
            m.list_license_configurations.return_value = {'LicenseConfigurations': []}
            return m

        with mock.patch.object(collector.boto3, 'client', side_effect=client_factory):
            data = collector.CostCollector().collect_all('us-east-1')

        for key in ('collected_at', 'region', 'current_month', 'last_month',
                    'cost_by_service', 'daily_costs', 'forecast', 'anomalies',
                    'optimization', 'budgets', 'savings_plans', 'tags_coverage',
                    'untagged_resources', 'ai_ml_costs'):
            self.assertIn(key, data)
        self.assertIn('tech_debt', data)
        self.assertEqual(data['tech_debt']['provider'], 'aws')
        # Licensing purchase mix came through the PURCHASE_TYPE CE call.
        self.assertTrue(data['tech_debt']['licensing']['has_data'])


class TestAnomalies(unittest.TestCase):
    """Anomalies use the 90-day lookback window and keep the never-throw contract."""

    def _build(self):
        ce = mock.Mock()
        c = collector.CostCollector()
        c.region = 'us-east-1'
        c.ce = ce
        return c, ce

    def test_queries_90_day_window(self):
        c, ce = self._build()
        captured = {}

        def route(**kwargs):
            captured.update(kwargs)
            anomalies = []
            for i in range(5):
                anomalies.append({
                    'AnomalyId': 'a{0}'.format(i),
                    'AnomalyStartDate': '2026-10-01',
                    'AnomalyEndDate': '2026-10-02',
                    'AnomalyScore': {'CurrentScore': 1.0},
                    'Impact': {'TotalImpact': 2.5},
                    'RootCauses': [{'Service': 'Amazon EC2'}],
                    'Feedback': 'NO_FEEDBACK',
                })
            return {'Anomalies': anomalies}

        ce.get_anomalies.side_effect = route
        out = c._get_anomalies()
        self.assertEqual(out['count'], 5)
        interval = captured['DateInterval']
        start = datetime.strptime(interval['StartDate'], '%Y-%m-%d')
        end = datetime.strptime(interval['EndDate'], '%Y-%m-%d')
        self.assertEqual((end - start).days, 90)
        self.assertEqual(collector.ANOMALY_LOOKBACK_DAYS, 90)

    def test_never_throws(self):
        c, ce = self._build()
        ce.get_anomalies.side_effect = RuntimeError('boom')
        out = c._get_anomalies()
        self.assertEqual(out['count'], 0)
        self.assertEqual(out['items'], [])
        self.assertIn('error', out)


if __name__ == '__main__':
    unittest.main()
