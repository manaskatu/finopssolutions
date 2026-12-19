"""Route/render tests for the AI Unit Economics sub-tab (snapshot patched)."""
import unittest
from unittest import mock

import app as app_module

NO = 'Currently No Data is Available'


def _snapshot(has_data=True):
    flag = has_data
    models = [{'model_id': 'model-a', 'invocations': 10.0, 'input_tokens': 2000.0,
              'output_tokens': 500.0, 'total_tokens': 2500.0,
              'avg_latency_ms': 800.0, 'avg_ttft_ms': None}] if flag else []
    return {
        'region': 'us-east-1', 'collected_at': '2026-11-06T12:00:00',
        'ai_unit_economics': {
            'window': {'days': 30, 'start': '2026-10-07', 'end': '2026-11-06', 'region': 'us-east-1'},
            'no_data_message': NO,
            'usage': {'has_data': flag, 'models': models,
                      'totals': {'invocations': 10.0 if flag else 0.0,
                                 'input_tokens': 2000.0 if flag else 0.0,
                                 'output_tokens': 500.0 if flag else 0.0,
                                 'total_tokens': 2500.0 if flag else 0.0},
                      'avg_latency_ms': 800.0 if flag else None, 'avg_ttft_ms': None,
                      'daily': [{'date': '2026-11-01', 'invocations': 10.0, 'input_tokens': 2000.0,
                                 'output_tokens': 500.0, 'total_tokens': 2500.0}] if flag else [],
                      'daily_has_data': flag, 'latency_has_data': flag, 'ttft_has_data': False},
            'cost': {'has_data': flag, 'bedrock_model_cost': 1.0 if flag else 0.0,
                     'agentcore_cost': 0.0, 'total_cost': 1.0 if flag else 0.0,
                     'usage_types': [], 'input_cost': 0.8, 'output_cost': 0.2,
                     'by_model': [{'model_id': 'model-a', 'cost': 1.0, 'input_cost': 0.8,
                                   'output_cost': 0.2}] if flag else [],
                     'unmapped_cost': 0.0,
                     'daily': [{'date': '2026-11-01', 'cost': 1.0}] if flag else [],
                     'daily_has_data': flag, 'agentcore_has_data': False, 'region_mismatch': False},
            'gpu': {'has_data': False, 'endpoints': [], 'avg_gpu_utilization': None},
            'metrics': {
                'cost_per_inference': {'has_data': flag, 'value': 0.1 if flag else None,
                                       'numerator': 1.0, 'denominator': 10.0,
                                       'by_model': [{'model_id': 'model-a', 'value': 0.1,
                                                     'numerator': 1.0, 'denominator': 10.0}] if flag else []},
                'cost_per_token': {'has_data': flag, 'per_1k': 0.4 if flag else None,
                                   'per_1m': 400.0, 'total_tokens': 2500.0, 'numerator': 1.0,
                                   'input_per_1k': 0.4, 'output_per_1k': 0.4,
                                   'by_model': [{'model_id': 'model-a', 'per_1k': 0.4, 'per_1m': 400.0,
                                                 'input_per_1k': 0.4, 'output_per_1k': 0.4}] if flag else []},
                'cost_per_user': {'has_data': False}, 'revenue_per_user': {'has_data': False},
                'gross_margin': {'has_data': False}, 'cost_per_outcome': {'has_data': False}},
            'charts': {k: flag for k in ('daily_usage', 'token_split', 'cost_by_model',
                                         'unit_cost_by_model', 'latency_by_model', 'daily_cost')},
            'errors': [],
        },
    }


class UnitEconomicsRouteTest(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def _get(self, url, snap):
        with mock.patch.object(app_module, 'load_snapshot', return_value=snap):
            return self.client.get(url)

    def test_aws_unit_economics_with_data(self):
        r = self._get('/finopsforai?region=us-east-1&provider=aws&subtab=unit-economics', _snapshot(True))
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('How these are calculated', html)
        self.assertIn('id="ueDailyUsage"', html)
        self.assertIn('id="ueDailyCost"', html)
        self.assertLess(html.index('>AI Unit Economics</a>'), html.index('>AI/ML Cost Overview</a>'))
        self.assertIn('Cost per Incident Resolved', html)
        self.assertIn(NO, html)

    def test_aws_unit_economics_no_data(self):
        r = self._get('/finopsforai?region=us-east-1&provider=aws&subtab=unit-economics', _snapshot(False))
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn(NO, html)
        self.assertNotIn('<canvas id="ue', html)

    def test_stale_snapshot_prompts_refresh(self):
        r = self._get('/finopsforai?region=us-east-1&provider=aws&subtab=unit-economics',
                      {'region': 'us-east-1', 'collected_at': '2026-11-06T12:00:00'})
        self.assertEqual(r.status_code, 200)
        self.assertIn('Click Refresh Data to collect AI Unit Economics', r.get_data(as_text=True))

    def test_aws_default_subtab_is_unit_economics(self):
        """Bare /finopsforai on AWS lands on AI Unit Economics."""
        r = self._get('/finopsforai?region=us-east-1&provider=aws', _snapshot(True))
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('How these are calculated', html)
        self.assertIn('class="subtab active">AI Unit Economics', html)
        self.assertNotIn('class="subtab active">AI/ML Cost Overview', html)

    def test_aws_explicit_overview_still_works(self):
        """The AI/ML Cost Overview sub-tab remains reachable via subtab=overview."""
        r = self._get('/finopsforai?region=us-east-1&provider=aws&subtab=overview', _snapshot(True))
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('How these are calculated', html)
        self.assertIn('class="subtab active">AI/ML Cost Overview', html)

    def test_azure_hides_subtab_and_falls_back(self):
        for url in ('/finopsforai?region=eastus&provider=azure',
                    '/finopsforai?region=eastus&provider=azure&subtab=unit-economics'):
            r = self._get(url, None)
            self.assertEqual(r.status_code, 200)
            html = r.get_data(as_text=True)
            self.assertNotIn('AI Unit Economics', html)
            self.assertIn('class="subtab active">AI/ML Cost Overview', html)


if __name__ == '__main__':
    unittest.main()
