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
        self.recent = [5, 6]
        self.recent_traffic = [300, 300]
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
        if query == self.query['model']['expr'] or query == getattr(self, 'original', None):
            values, labels = self.values, self.dimensions
        elif 'histogram_quantile' in query:
            self.assertIn('[90s]', query)
            values, labels = self.recent, self.dimensions
        else:
            self.assertIn('resets(', query)
            self.assertIn('timestamp(', query)
            self.assertIn('tenant="t"', query)
            if '[90s]' in query:
                self.assertIn('magik_model_ttft_ms_count', query)
                self.assertIn('le="+Inf"', query)
                self.assertIn('min(timestamp(magik_model_ttft_ms_bucket', query)
                self.assertIn('max(resets(magik_model_ttft_ms_bucket', query)
                values = self.recent_traffic
            elif 'ignoring(le)' in query:
                self.assertIn('100000', query)
                self.assertIn('[2m]', query)
                values = self.slow
            else:
                self.assertIn('magik_model_ttft_ms_count', query)
                self.assertIn('[5m]', query)
                values = self.traffic
            labels = {}
        return [{'metric': labels, 'values': list(zip((start, end), values))}]

    def evaluate(self, age=420, **kwargs):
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

    def test_single_window_critical_p99_card_guard_keeps_phone_volume_check(self):
        self.item['annotations'] = {'ttft_policy': 'critical'}
        self.query['model']['expr'] = histogram('0.99') + (
            ' and on(tenant,model,ep) (sum by(tenant,model,ep) '
            '(increase(magik_model_ttft_ms_count{tenant="t",model="m",ep="e"}[5m])) >= 100)')
        rule = rules._parse(self.item)
        self.assertFalse(rule.traffic_guard)
        self.assertEqual(rule.recent_minimum, 100)
        self.assertIn('[90s]', rules.recent_expression(rule.expression))

    def test_fast_paths_are_independent(self):
        self.values = [8, 9]
        self.recent = [8, 8]
        self.assertFalse(self.evaluate(299).eligible)
        self.vm.assert_not_called()
        self.assertEqual(self.evaluate(300).reason, 'relative')
        self.recent = [8, 7.99]
        self.assertFalse(self.evaluate(300).eligible)
        self.values = [7, 9]
        self.slow = [100, 99]
        self.assertFalse(self.evaluate(300).eligible)
        self.slow = [100, 100]
        self.assertEqual(self.evaluate(300).reason, 'absolute')
        self.assertFalse(self.evaluate(active_since=self.now - 59).eligible)

    def test_normal_wait_and_recent_volume_for_every_quantile_including_default(self):
        for quantile in ('0.50', '0.90', '0.95', '0.80'):
            with self.subTest(q=quantile):
                self.query['model']['expr'] = histogram(quantile)
                self.recent_traffic = [20, 20]
                self.assertFalse(self.evaluate(419).eligible)
                self.assertTrue(self.evaluate(420).eligible)
                self.recent_traffic = [19, 20]
                self.assertEqual(self.evaluate(420).reason, 'insufficient_recent_traffic')

    def test_p99_sample_floor_and_independent_timer(self):
        self.query['model']['expr'] = histogram('0.99')
        self.assertFalse(self.evaluate(599).eligible)
        self.traffic = [299, 300]
        self.assertFalse(self.evaluate(600).eligible)
        self.traffic = [300, 300]
        self.recent_traffic = [100, 99]
        self.assertFalse(self.evaluate(600).eligible)
        self.recent_traffic = [100, 100]
        self.assertTrue(self.evaluate(600).eligible)

    def test_recovery_in_either_recent_snapshot_pauses_all_paths_without_rearming(self):
        self.values = [8, 9]
        self.slow = [102, 105]
        for age in (300, 420):
            for pair in ([4, 8], [9, 3.8], [1, 2], [8], [9, 'NaN'], [], [8, 'Inf']):
                with self.subTest(age=age, pair=pair):
                    self.recent = pair
                    decision = self.evaluate(age)
                    self.assertFalse(decision.eligible)
                    self.assertFalse(decision.recovered)
        self.recent = [8, 9]
        self.recent_traffic = []
        self.assertFalse(self.evaluate(300).eligible)
        self.recent_traffic = [50, 51]
        self.assertTrue(self.evaluate(300).eligible)

    def test_kimi_p95_rolling_window_lag_after_short_window_recovers(self):
        self.query['model']['expr'] = histogram('0.95')
        self.evaluator['params'] = [25]
        self.values = [108.6, 110.7]
        self.recent = [13.6, 17.1]
        self.recent_traffic = [988, 951]
        decision = self.evaluate(600)
        self.assertEqual(decision.reason, 'recent_below_threshold')
        self.assertFalse(decision.recovered)
        self.assertFalse(decision.eligible)

    def test_recent_samples_must_match_dimension_and_both_evaluation_times(self):
        for stale, wrong_ep in ((True, False), (False, True)):
            def samples(query, start, end, step):
                result = self.samples(query, start, end, step)
                if 'histogram_quantile' in query and '[90s]' in query:
                    if stale:
                        result[0]['values'][1] = (end - 30, 6)
                    if wrong_ep:
                        result[0]['metric'] = dict(self.dimensions, ep='another')
                return result
            self.vm.side_effect = samples
            self.assertEqual(self.evaluate().reason, 'unavailable')

    def test_recent_expression_changes_only_ttft_rate_windows(self):
        for window in ('1m', '5m', '10m', '90s'):
            h = histogram('0.99').replace('[5m]', f'[{window}]')
            guard = ' and on(tenant,model,ep) (sum by(tenant,model,ep)(increase(magik_model_ttft_ms_count[5m])) >= 100)'
            expr = f'({h}) and on(tenant,model,ep) (({h}) <= 120)'
            self.assertEqual(rules.recent_expression(expr + guard), expr.replace(f'[{window}]', '[90s]') + guard)
        with self.assertRaises(ValueError):
            rules.recent_expression(histogram().replace('rate(', 'irate('))
        with self.assertRaises(ValueError):
            rules.recent_expression(histogram() + ' + magik_model_ttft_ms_bucket')

    def test_one_minute_alert_branch_leaves_phone_policy_and_queries_unchanged(self):
        guard = (' and on (tenant, model, ep) (sum by (tenant, model, ep) '
                 '(increase(magik_model_ttft_ms_count{tenant="t",model="m",ep="e"}[5m])) >= 100)')
        self.item['annotations'] = {'ttft_policy': 'critical'}
        for q, minimum, age in [('0.95', 100, 420), ('0.99', 300, 600)]:
            self.original = histogram(q) + guard
            self.query['model']['expr'] = self.original
            previous = rules._parse(self.item)
            short = self.original.replace('[5m]', '[1m]')
            self.query['model']['expr'] = (f'max without (ttft_window) (({self.original}) or '
                                           f'label_replace(({short}), "ttft_window", "1m", "", ""))')
            self.assertEqual(rules._parse(self.item), previous)
            self.vm.reset_mock()
            self.values, self.recent = [3, 4], [12, 13]
            self.assertEqual(self.evaluate(age).reason, 'metric_below_threshold')
            self.assertEqual(self.vm.call_args.args[0], self.original)
            self.values, self.recent = [5, 6], [4, 6]
            self.assertEqual(self.evaluate(age).reason, 'recent_below_threshold')
            self.recent = [5, 6]
            self.traffic = [minimum-1, minimum]
            self.assertEqual(self.evaluate(age).reason, 'low_traffic')
            self.traffic = [minimum, minimum]
            self.assertTrue(self.evaluate(age).eligible)
            self.assertFalse(any('ttft_window' in c.args[0] for c in self.vm.call_args_list))

    def test_dual_window_never_substitutes_short_peak_for_business_condition(self):
        self.original = histogram('0.95')
        guard = (' and on (tenant, model, ep) (sum by (tenant, model, ep) '
                 '(increase(magik_model_ttft_ms_count{tenant="t",model="m",ep="e"}[90s])) >= 100)')
        short = histogram('0.95').replace('[5m]', '[90s]') + guard
        self.query['model']['expr'] = (f'max without (ttft_window) (({self.original}) or '
                                       f'label_replace(({short}), "ttft_window", "90s", "", ""))')
        rule = rules._parse(self.item)
        self.assertEqual(rule.expression, self.original)
        self.assertFalse(rule.traffic_guard)
        self.values = [3, 4]
        self.recent = [12, 13]
        self.assertEqual(self.evaluate().reason, 'metric_below_threshold')
        self.assertEqual(self.vm.call_args.args[0], self.original)
        self.values = [5, 6]
        self.traffic = [99, 100]
        self.assertFalse(self.evaluate().eligible)
        self.traffic = [100, 100]
        self.recent_traffic = [99, 100]
        self.assertFalse(self.evaluate().eligible)
        self.recent_traffic = [100, 100]
        self.assertTrue(self.evaluate().eligible)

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
        recent = self.fetch.call_args_list[-2].kwargs['params']['query']
        self.assertIn('magik_model_prompt_tokens_total[5m]', recent)
        self.assertIn('[90s]', recent)
        self.assertNotIn('ep=', recent)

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
        self.assertFalse(self.evaluate(299).eligible)
        self.recent = [10001, 10002]
        self.assertIn('洪峰', self.evaluate(300).evidence)
        recent = self.vm.call_args_list[-2].args[0]
        self.assertIn('{new_session="true"}[5m]', recent)
        self.assertIn('[90s]', recent)
        self.assertIn('> 30', recent)
        self.recent = []
        self.assertFalse(self.evaluate(300).eligible)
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
