"""TTFT 电话条件回放。明确隔离外部 HTTP，所有时间均用 UTC 秒。"""
import os
import sys
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('APP_ID', 'test')
os.environ.setdefault('APP_SECRET', 'test')
os.environ.setdefault('MYSQL_PASSWORD', 'test')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feishu_utils import ttft_rules as rules


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def histogram(q='0.50'):
    return ('histogram_quantile(' + q + ',sum by (model,le,tenant,ep)'
            '(rate(magik_model_ttft_ms_bucket{tenant="t",model="m",ep="e"}[5m]))) /1000 >= 0')


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('requests.sessions.Session.request', side_effect=AssertionError('禁止访问网络')))
        self.now = 1797138779
        self.dimensions = {'tenant': 't', 'model': 'm', 'ep': 'e'}
        self.alert = {'labels': dict(self.dimensions, severity='p0', alertname='TTFT P50'),
                      'startsAt': iso(self.now - 600), 'fingerprint': 'fp',
                      'generatorURL': 'https://example.com/alerting/grafana/r/view'}
        self.data = {'alerts': [self.alert]}
        self.query = {'refId': 'A', 'datasourceUid': 'vm', 'model': {'expr': histogram()}}
        self.evaluator = {'type': 'gt', 'params': [4]}
        self.item = {'uid': 'r', 'condition': 'B', 'labels': {'severity': 'p0'}, 'data': [self.query, {
            'refId': 'B', 'model': {'type': 'threshold', 'expression': 'A',
                                     'conditions': [{'evaluator': self.evaluator}]}}]}
        self.instance = {'state': 'Alerting', 'labels': self.dimensions}
        self.live = {'uid': 'r', 'health': 'ok', 'alerts': [self.instance], 'state': 'firing',
                     'lastEvaluation': iso(self.now - 10)}
        self.values = [5, 6]
        self.traffic = [1000, 1000]
        self.slow = [0, 0]
        p = self.stack.enter_context
        p(patch.object(rules, '_catalog', {}))
        p(patch.object(rules, '_catalog_until', 0))
        p(patch.object(rules, '_catalog_retry', 0))
        p(patch.object(rules, '_live', {}))
        p(patch.object(rules, '_live_until', 0))
        p(patch.object(rules.time, 'time', return_value=self.now))
        p(patch.object(rules.Config, 'GRAFANA_API_KEY', 'test'))
        p(patch.object(rules.Config, 'VM_QUERY_URL', 'https://vm.example.com/api/v1/query_range'))
        p(patch.object(rules.Config, 'TTFT_VM_DATASOURCE_UID', 'vm', create=True))
        self.vm = p(patch.object(rules.trend_gate, '_vm_query', side_effect=self.samples))
        self.fetch = p(patch.object(rules.trend_gate, '_request_json', side_effect=self.fetch_json))

    def fetch_json(self, url, params, headers):
        if url.endswith('/api/v1/rules'):
            self.assertIn('r', params['rule_uid'])
            return {'status': 'success', 'data': {'groups': [{'interval': 30, 'rules': [self.live]}]}}
        if url.endswith('/alert-rules'):
            return [self.item, {'uid': 'unsupported'}]
        if url.endswith('/alert-rules/r'):
            return self.item
        self.assertIn('/api/datasources/proxy/uid/local/api/v1/query_range', url)
        return {'status': 'success', 'data': {'result': self.samples(**params)}}

    def samples(self, query, start, end, step):
        self.assertEqual((self.now - 60, self.now - 30, 30), (start, end, step))
        if query == self.query['model']['expr']:
            values, labels = self.values, self.dimensions
        else:
            self.assertIn('resets(', query)
            self.assertIn('timestamp(', query)
            self.assertIn('tenant="t"', query)
            if 'ignoring(le)' in query:
                self.assertIn('100000', query)
                self.assertIn('[2m]', query)
                values = self.slow
            else:
                self.assertIn('magik_model_ttft_ms_count', query)
                self.assertIn('[5m]', query)
                values = self.traffic
            labels = {}
        return [{'metric': labels, 'values': list(zip((start, end), values))}]

    def evaluate(self, age=300, **kwargs):
        return rules.evaluate(self.data, self.now - age, self.now, **kwargs)

    def test_kimi_keep_firing_replay_below_recovery_and_crossing(self):
        guard = (' and on(tenant,model,ep) (sum by(tenant,model,ep) '
                 '(increase(magik_model_ttft_ms_count{tenant="t",model="m",ep="e"}[5m])) >= 100)')
        self.query['model']['expr'] += guard
        for pair in ([4.75, 3.44], [3.44, 2.79], [4.001, 4]):
            self.values = pair
            self.assertEqual(self.evaluate().reason, 'metric_below_threshold')
        self.values = [5, 6]
        decision = self.evaluate()
        self.assertTrue(decision.eligible)
        self.assertEqual(decision.reason, 'persistent')
        self.assertIn('阈值 4 秒', decision.evidence)
        self.assertEqual(self.vm.call_args_list[0].args[0], self.query['model']['expr'])
        self.assertFalse(any('100000' in c.args[0] for c in self.vm.call_args_list))

    def test_fast_paths_are_independent(self):
        self.values = [8, 9]
        self.assertFalse(self.evaluate(179).eligible)
        self.assertEqual(self.evaluate(180).reason, 'relative')
        self.values = [7, 9]
        self.slow = [100, 99]
        self.assertFalse(self.evaluate(180).eligible)
        self.slow = [100, 100]
        self.assertEqual(self.evaluate(180).reason, 'absolute')
        self.assertFalse(self.evaluate(active_since=self.now - 59).eligible)

    def test_p99_sample_floor_and_independent_timer(self):
        self.query['model']['expr'] = histogram('0.99')
        self.assertFalse(self.evaluate(479).eligible)
        self.traffic = [299, 300]
        self.assertFalse(self.evaluate(480).eligible)
        self.traffic = [300, 300]
        self.assertTrue(self.evaluate(480).eligible)

    def test_model_aggregate_with_tpm_keeps_native_datasource_and_scope(self):
        self.query['datasourceUid'] = 'local'
        self.query['model']['expr'] = histogram().replace(',ep="e"', '').replace(',ep)', ')').split(' >=')[0]
        self.query['model']['expr'] += ' * (sum by(tenant,model)(rate(magik_model_prompt_tokens_total[5m])) > bool 5)'
        self.dimensions.pop('ep')
        self.alert['labels'].pop('ep')
        self.traffic = [8, 10]
        self.assertTrue(self.evaluate().eligible)
        self.vm.assert_not_called()
        self.assertNotIn('ep=', self.fetch.call_args.kwargs['params']['query'])
        self.assertIn('magik_model_prompt_tokens_total', self.fetch.call_args_list[-2].kwargs['params']['query'])

    def test_catalog_discovery_and_compound_does_not_treat_counts_as_latency(self):
        self.alert['labels']['alertname'] = '流量洪峰'
        self.assertFalse(rules.matches(self.data))
        self.fetch.assert_not_called()
        self.query['model']['expr'] = ('(sum by(tenant,model,ep)(increase(magik_model_response_total'
                                       '{new_session="true"}[5m]))>10000) and on() ('
                                       + histogram('0.99').split(' >=')[0] + ' > 30)')
        self.evaluator['params'] = [0]
        self.values = [10001, 10002]
        rules.refresh_catalog()
        rules.refresh_catalog()
        self.fetch.assert_called_once()
        self.assertTrue(rules.matches(self.data))
        self.assertIn('洪峰', self.evaluate(180).evidence)
        self.alert['labels']['severity'] = 'phone'
        self.assertFalse(rules.matches(self.data))

    def test_no_data_recovering_errors_or_stale_are_not_normal_or_firing(self):
        for state in ['Normal (NoData)', 'Recovering', 'Pending', 'Error']:
            self.instance['state'] = state
            self.assertFalse(self.evaluate().eligible)
            self.assertFalse(rules.confirmed_normal(self.data))
        self.instance['state'] = 'Normal'
        self.live['state'] = 'inactive'
        self.assertTrue(self.evaluate().recovered)
        self.assertTrue(rules.confirmed_normal(self.data))
        self.live['lastEvaluation'] = iso(self.now - 61)
        self.assertFalse(rules.confirmed_normal(self.data))
        self.live['lastEvaluation'] = iso(self.now)
        self.instance['labels'] = dict(self.dimensions, ep='other')
        self.assertFalse(rules.confirmed_normal(self.data))
        self.vm.assert_not_called()
        self.fetch.assert_called_once()

    def test_grafana_evaluation_during_request_is_accepted_but_clock_drift_is_not(self):
        self.live['lastEvaluation'] = iso(self.now + 2)
        self.assertTrue(self.evaluate().eligible)
        self.live['lastEvaluation'] = iso(self.now + 10)
        self.assertFalse(self.evaluate().eligible)
        self.live['lastEvaluation'] = iso(self.now - 61)
        self.assertFalse(self.evaluate().eligible)

    def test_fail_closed_on_no_data_invalid_values_and_missing_timepoints(self):
        for bad in [[], [8], [8, 'NaN'], [9, 'Inf']]:
            self.values = bad
            self.assertFalse(self.evaluate().eligible)
        self.vm.side_effect = rules.requests.Timeout()
        self.assertFalse(self.evaluate().eligible)
        self.vm.side_effect = None
        self.vm.return_value = [{'metric': self.dimensions, 'values': [[1, 8], [2, 9]]}]
        self.assertFalse(self.evaluate().eligible)

    def test_skip_non_business_metrics_even_when_title_matches(self):
        self.query['model']['expr'] = histogram().replace('ttft', 'tpot')
        self.assertFalse(self.evaluate().eligible)
        self.vm.assert_not_called()

    def test_expired_catalog_failure_does_not_reuse_old_threshold(self):
        rules.refresh_catalog()
        rules._catalog_until = 0
        self.fetch.side_effect = rules.requests.Timeout()
        rules.refresh_catalog()
        rules.refresh_catalog()
        self.assertEqual(self.fetch.call_count, 2)
        self.fetch.side_effect = self.fetch_json
        self.evaluator['params'] = [8]
        self.assertFalse(self.evaluate().eligible)


if __name__ == '__main__':
    unittest.main()
