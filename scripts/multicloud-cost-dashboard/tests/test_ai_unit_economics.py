"""Unit tests for the AI Unit Economics collector (mocked CloudWatch / CE)."""
import unittest
from datetime import datetime, timezone
from unittest import mock

import collector

NOW = datetime(2026, 11, 6, 12, 0, 0)
NO = collector.UE_NO_DATA


def _dp(day, **stats):
    d = {'Timestamp': datetime(2026, 11, day, tzinfo=timezone.utc)}
    d.update(stats)
    return d


def _ce_row(day, groups):
    return {'TimePeriod': {'Start': day},
            'Groups': [{'Keys': [k], 'Metrics': {'UnblendedCost': {'Amount': str(v)}}}
                       for k, v in groups.items()]}


class _Env:
    """Builds a patched boto3.client with a CloudWatch and CE fixture."""

    def __init__(self, models, points, ce_rows, agentcore=0.0, ce_error=None,
                 cw_error=None, endpoints=None, gpu_points=None):
        self.cw = mock.Mock()
        self.ce = mock.Mock()
        self.sm = mock.Mock()
        pager = mock.Mock()
        pager.paginate.return_value = [{'Metrics': [
            {'Dimensions': [{'Name': 'ModelId', 'Value': m}]} for m in models]
            + [{'Dimensions': [{'Name': 'ModelId', 'Value': 'dup'},
                               {'Name': 'Other', 'Value': 'x'}]}]}]
        self.cw.get_paginator.return_value = pager

        def stats(**kw):
            if cw_error:
                raise cw_error
            if kw['Namespace'] == collector.UE_SAGEMAKER_NAMESPACE:
                return {'Datapoints': gpu_points or []}
            model = kw['Dimensions'][0]['Value']
            return {'Datapoints': points.get((model, kw['MetricName']), [])}
        self.cw.get_metric_statistics.side_effect = stats

        def ce_call(**kw):
            if ce_error:
                raise ce_error
            svc = kw['Filter']['And'][2]['Dimensions']['Values'][0]
            if svc == collector.UE_AGENTCORE_SERVICE:
                return {'ResultsByTime': [{'Total': {'UnblendedCost': {'Amount': str(agentcore)}}}]}
            return {'ResultsByTime': ce_rows}
        self.ce.get_cost_and_usage.side_effect = ce_call

        sm_pager = mock.Mock()
        sm_pager.paginate.return_value = [{'Endpoints': [{'EndpointName': e} for e in (endpoints or [])]}]
        self.sm.get_paginator.return_value = sm_pager
        self.sm.describe_endpoint.return_value = {'ProductionVariants': [{'VariantName': 'v1'}]}

    def factory(self, name, **kwargs):
        return {'cloudwatch': self.cw, 'sagemaker': self.sm}.get(name, mock.Mock())

    def run(self, region='us-east-1'):
        c = collector.CostCollector()
        c.region = region
        c.ce = self.ce
        with mock.patch.object(collector.boto3, 'client', side_effect=self.factory):
            return c._get_ai_unit_economics(NOW)


MODELS = ['us.amazon.nova-pro-v1:0', 'us.amazon.nova-lite-v1:0']


def _points():
    return {
        (MODELS[0], 'Invocations'): [_dp(1, Sum=60.0), _dp(2, Sum=40.0)],
        (MODELS[0], 'InputTokenCount'): [_dp(1, Sum=60000.0), _dp(2, Sum=40000.0)],
        (MODELS[0], 'OutputTokenCount'): [_dp(1, Sum=3000.0), _dp(2, Sum=2000.0)],
        (MODELS[0], 'InvocationLatency'): [_dp(1, Average=1000.0, SampleCount=60.0),
                                           _dp(2, Average=2000.0, SampleCount=40.0)],
        (MODELS[1], 'Invocations'): [_dp(2, Sum=100.0)],
        (MODELS[1], 'InputTokenCount'): [_dp(2, Sum=50000.0)],
        (MODELS[1], 'OutputTokenCount'): [_dp(2, Sum=5000.0)],
        (MODELS[1], 'InvocationLatency'): [_dp(2, Average=500.0, SampleCount=100.0)],
    }


# Two billing periods (month boundary) for the same usage types.
CE_ROWS = [
    _ce_row('2026-10-31', {'USE1-NovaPro-input-tokens': 0.10, 'USE1-NovaPro-output-tokens': 0.05,
                           'USE1-NovaLite-input-tokens': 0.02, 'USE1-Mystery-thing': 0.03}),
    _ce_row('2026-11-01', {'USE1-NovaPro-input-tokens': 0.20, 'USE1-NovaPro-output-tokens': 0.15,
                           'USE1-NovaLite-output-tokens': 0.05}),
]
TOTAL_COST = 0.10 + 0.05 + 0.02 + 0.03 + 0.20 + 0.15 + 0.05


class TestRatios(unittest.TestCase):
    def setUp(self):
        self.env = _Env(MODELS, _points(), CE_ROWS, agentcore=0.5)
        self.ue = self.env.run()

    def test_usage_totals_and_latency_weighting(self):
        u = self.ue['usage']
        self.assertEqual(u['totals']['invocations'], 200.0)
        self.assertEqual(u['totals']['input_tokens'], 150000.0)
        self.assertEqual(u['totals']['output_tokens'], 10000.0)
        # (1000*60 + 2000*40 + 500*100) / 200 = 950
        self.assertAlmostEqual(u['avg_latency_ms'], 950.0)
        self.assertFalse(u['ttft_has_data'])
        self.assertIsNone(u['avg_ttft_ms'])
        self.assertEqual(len(u['models']), 2)  # 'dup' multi-dimension series ignored

    def test_cost_aggregated_across_periods(self):
        c = self.ue['cost']
        self.assertAlmostEqual(c['bedrock_model_cost'], TOTAL_COST)
        self.assertAlmostEqual(c['agentcore_cost'], 0.5)
        self.assertAlmostEqual(c['total_cost'], TOTAL_COST + 0.5)
        self.assertAlmostEqual(c['unmapped_cost'], 0.03)

    def test_cpi_and_cost_per_token(self):
        m = self.ue['metrics']
        self.assertAlmostEqual(m['cost_per_inference']['value'], TOTAL_COST / 200.0)
        cpt = m['cost_per_token']
        self.assertAlmostEqual(cpt['per_1k'], TOTAL_COST / 160000.0 * 1000)
        self.assertAlmostEqual(cpt['per_1m'], TOTAL_COST / 160000.0 * 1000000)
        self.assertAlmostEqual(cpt['input_per_1k'], 0.32 / 150000.0 * 1000)
        self.assertAlmostEqual(cpt['output_per_1k'], 0.25 / 10000.0 * 1000)

    def test_per_model_mapping(self):
        bm = {b['model_id']: b for b in self.ue['cost']['by_model']}
        self.assertAlmostEqual(bm[MODELS[0]]['cost'], 0.50)
        self.assertAlmostEqual(bm[MODELS[1]]['cost'], 0.07)
        cpi = {r['model_id']: r['value'] for r in self.ue['metrics']['cost_per_inference']['by_model']}
        self.assertAlmostEqual(cpi[MODELS[0]], 0.50 / 100.0)
        self.assertAlmostEqual(cpi[MODELS[1]], 0.07 / 100.0)

    def test_business_metrics_always_no_data(self):
        for k in ('cost_per_user', 'revenue_per_user', 'gross_margin', 'cost_per_outcome'):
            self.assertFalse(self.ue['metrics'][k]['has_data'])
        self.assertEqual(self.ue['no_data_message'], NO)

    def test_gpu_no_endpoints_is_no_data(self):
        self.assertFalse(self.ue['gpu']['has_data'])

    def test_charts_flags(self):
        ch = self.ue['charts']
        self.assertTrue(ch['daily_usage'] and ch['token_split'] and ch['cost_by_model'])
        self.assertTrue(ch['latency_by_model'] and ch['daily_cost'])

    def test_ce_filter_uses_region_and_usage_record_type(self):
        for call in self.env.ce.get_cost_and_usage.call_args_list:
            flt = call.kwargs['Filter']['And']
            self.assertEqual(flt[0]['Dimensions'], {'Key': 'RECORD_TYPE', 'Values': ['Usage']})
            self.assertEqual(flt[1]['Dimensions'], {'Key': 'REGION', 'Values': ['us-east-1']})


class TestNoData(unittest.TestCase):
    def test_zero_invocations_no_division_error(self):
        pts = _points()
        for m in MODELS:
            pts[(m, 'Invocations')] = [_dp(1, Sum=0.0)]
            pts[(m, 'InputTokenCount')] = [_dp(1, Sum=0.0)]
            pts[(m, 'OutputTokenCount')] = [_dp(1, Sum=0.0)]
        ue = _Env(MODELS, pts, CE_ROWS).run()
        self.assertFalse(ue['metrics']['cost_per_inference']['has_data'])
        self.assertFalse(ue['metrics']['cost_per_token']['has_data'])
        self.assertIsNone(ue['metrics']['cost_per_inference']['value'])

    def test_zero_cost_with_invocations_is_region_mismatch(self):
        ue = _Env(MODELS, _points(), []).run()
        self.assertTrue(ue['cost']['region_mismatch'])
        self.assertFalse(ue['metrics']['cost_per_inference']['has_data'])
        self.assertFalse(ue['metrics']['cost_per_token']['has_data'])
        self.assertTrue(ue['usage']['has_data'])

    def test_missing_cloudwatch_data(self):
        ue = _Env([], {}, CE_ROWS).run()
        self.assertFalse(ue['usage']['has_data'])
        self.assertFalse(ue['metrics']['cost_per_inference']['has_data'])
        self.assertFalse(any(ue['charts'][k] for k in ('daily_usage', 'token_split', 'latency_by_model')))

    def test_ce_error_never_throws(self):
        ue = _Env(MODELS, _points(), [], ce_error=RuntimeError('boom')).run()
        self.assertFalse(ue['cost']['has_data'])
        self.assertTrue(any('bedrock_cost' in e for e in ue['errors']))
        self.assertFalse(ue['metrics']['cost_per_inference']['has_data'])

    def test_cloudwatch_error_never_throws(self):
        ue = _Env(MODELS, _points(), CE_ROWS, cw_error=RuntimeError('denied')).run()
        self.assertFalse(ue['usage']['has_data'])
        self.assertTrue(ue['errors'])
        self.assertFalse(ue['metrics']['cost_per_inference']['has_data'])

    def test_safe_ratio(self):
        r = collector.CostCollector._ue_safe_ratio
        self.assertIsNone(r(1.0, 0))
        self.assertIsNone(r(None, 5))
        self.assertIsNone(r(5, None))
        self.assertEqual(r(1.0, 4), 0.25)


class TestGpu(unittest.TestCase):
    def test_real_gpu_average(self):
        gp = [_dp(1, Average=40.0, SampleCount=10.0), _dp(2, Average=60.0, SampleCount=30.0)]
        ue = _Env(MODELS, _points(), CE_ROWS, endpoints=['ep1'], gpu_points=gp).run()
        self.assertTrue(ue['gpu']['has_data'])
        self.assertAlmostEqual(ue['gpu']['avg_gpu_utilization'], 55.0)

    def test_endpoint_without_datapoints_is_no_data(self):
        ue = _Env(MODELS, _points(), CE_ROWS, endpoints=['ep1'], gpu_points=[]).run()
        self.assertFalse(ue['gpu']['has_data'])


if __name__ == '__main__':
    unittest.main()
