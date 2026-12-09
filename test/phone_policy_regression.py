"""电话告警夜间降级及 webhook label 路由回归；禁止外部访问。"""
import copy
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feishu_utils import alert_handler as handler
from alerts_format import flashcat_utils
from utils.bounded_cache import BoundedTTLCache


class PhonePolicyTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for guard in (
            patch('requests.sessions.Session.request', side_effect=AssertionError('禁止外部 HTTP')),
            patch('db.pool._build_pool', side_effect=AssertionError('禁止真实数据库')),
            patch.object(handler, '_night_phone_counts', BoundedTTLCache(maxsize=100, ttl=float('inf'))),
            patch.object(handler, '_alert_dedup_cache', BoundedTTLCache(maxsize=100, ttl=300)),
            patch.object(handler, '_alert_label_dedup_cache', BoundedTTLCache(maxsize=100, ttl=300)),
            patch.object(handler.trend_gate, 'is_enabled_for', return_value=False),
        ):
            self.stack.enter_context(guard)
        self.clock = self.stack.enter_context(patch.object(handler, 'datetime'))
        self.at(0)
        self.data = {'status': 'firing', 'alerts': [{
            'status': 'firing', 'fingerprint': 'fp',
            'generatorURL': 'https://g/alerting/grafana/rule/view',
            'labels': {'alertname': 'DatabaseDown', 'severity': 'phone'},
        }]}
        self.route = {'group_id': 'g', 'project': 'test', 'template_type': 'biz'}

    def at(self, hour, day=21):
        self.clock.now.return_value = datetime(2026, 10, day, hour, tzinfo=timezone(timedelta(hours=8)))

    def test_first_three_then_fourth_and_reset_next_day(self):
        for i in range(1, 7):
            reason = handler._night_phone_degradation_reason(self.data, 'g')
            if i <= 3:
                self.assertIn(f'第 {i} 次', reason)
            else:
                self.assertIsNone(reason)
        self.at(0, day=22)
        for i in range(1, 5):
            reason = handler._night_phone_degradation_reason(self.data, 'g')
            if i <= 3:
                self.assertIn(f'第 {i} 次', reason)
            else:
                self.assertIsNone(reason)
        self.clock.now.assert_called_with(timezone(timedelta(hours=8)))

    def test_midnight_resets_even_without_recovery_or_daytime_notifications(self):
        self.at(7)
        for _ in range(4):
            handler._night_phone_degradation_reason(self.data, 'g')
        self.clock.now.return_value = datetime(2026, 10, 21, 23, 59, 59,
                                              tzinfo=timezone(timedelta(hours=8)))
        self.assertIsNone(handler._night_phone_degradation_reason(self.data, 'g'))
        self.at(0, day=22)
        with ThreadPoolExecutor(max_workers=8) as executor:
            reasons = list(executor.map(
                lambda _: handler._night_phone_degradation_reason(self.data, 'g'), range(20)))
        self.assertEqual(sum(reason is not None for reason in reasons), 3)
        self.at(6, day=25)
        self.assertIn('第 1 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_daytime_does_not_count_and_eight_is_excluded(self):
        for hour in (8, 9, 12, 23):
            self.at(hour)
            self.assertIsNone(handler._night_phone_degradation_reason(self.data, 'g'))
        self.assertEqual(handler._night_phone_counts.get(('rule', 'g'))['count'], 0)
        self.clock.now.return_value = datetime(2026, 10, 21, 7, 59, 59, tzinfo=timezone(timedelta(hours=8)))
        self.assertIn('第 1 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_rule_and_group_are_independent(self):
        for _ in range(4):
            handler._night_phone_degradation_reason(self.data, 'g')
        self.assertIn('第 1 次', handler._night_phone_degradation_reason(self.data, 'other'))
        self.data['alerts'][0]['generatorURL'] = 'https://g/alerting/grafana/other/view'
        self.assertIn('第 1 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_aggregated_instances_share_the_rule_counter(self):
        handler._night_phone_degradation_reason(self.data, 'g')
        self.data['alerts'].append(copy.deepcopy(self.data['alerts'][0]))
        self.assertIn('第 2 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_concurrent_requests_only_downgrade_three(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            reasons = list(executor.map(lambda _: handler._night_phone_degradation_reason(self.data, 'g'), range(20)))
        self.assertEqual(sum(reason is not None for reason in reasons), 3)

    def test_delivery_downgrades_both_templates_then_calls(self):
        for template in ('biz', 'ops'):
            with self.subTest(template=template), ExitStack() as stack:
                handler._night_phone_counts.clear()
                client = Mock()
                client.send.return_value = 'message'
                stack.enter_context(patch.object(handler, 'alert_data_api', return_value=(['severity: phone'], ['phone'], 'maid', {})))
                stack.enter_context(patch.object(handler, '_get_oncall_mentioned_users', return_value=[]))
                stack.enter_context(patch.object(handler, 'update_message_id'))
                stack.enter_context(patch.object(handler, 'save_card_content'))
                stack.enter_context(patch.object(handler.Config, 'FLASHCAT_APP_KEY', 'app'))
                probe = stack.enter_context(patch.object(handler, 'probe_flashcat_api', return_value=(True, '')))
                incident = stack.enter_context(patch.object(handler, '_create_phone_incident', return_value='incident'))
                biz = stack.enter_context(patch.object(handler, 'build_biz_firing_card', return_value='{}'))
                ops = stack.enter_context(patch.object(handler, 'alert_to_feishu', return_value='message'))
                for i in range(1, 5):
                    result = handler._process_single_alert_config(self.data, dict(self.route, template_type=template), 'DatabaseDown', client)
                    self.assertTrue(result['success'])
                    call = biz.call_args if template == 'biz' else ops.call_args
                    severity = call.args[1] if template == 'biz' else call.kwargs['severity']
                    self.assertEqual(severity, 'p0' if i <= 3 else 'phone')
                    self.assertEqual(bool(call.kwargs['severity_note']), i <= 3)
                    self.assertEqual(incident.call_count, int(i == 4))
                probe.assert_called_once()
                self.assertEqual(self.data['alerts'][0]['labels']['severity'], 'phone')

    def test_resolved_never_counts_or_calls(self):
        for _ in range(4):
            handler._night_phone_degradation_reason(self.data, 'g')
        self.data['status'] = self.data['alerts'][0]['status'] = 'resolved'
        with patch.object(handler, 'alert_data_api', return_value=([], ['phone'], None, {})), \
             patch.object(handler, 'get_message_id_by_fingerprint', return_value=''), \
             patch.object(handler, 'get_all_fingerprints_by_fingerprint', return_value=[]), \
             patch.object(handler, 'get_alerttime_by_fingerprint', return_value=None), \
             patch.object(handler, '_night_phone_degradation_reason') as night, \
             patch.object(handler, '_create_phone_incident') as incident:
            handler._process_single_alert_config(self.data, self.route, 'DatabaseDown', Mock())
        night.assert_not_called()
        incident.assert_not_called()
        self.data['status'] = self.data['alerts'][0]['status'] = 'firing'
        self.assertIn('第 1 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_partial_recovery_keeps_count_until_all_instances_recover(self):
        other = copy.deepcopy(self.data['alerts'][0])
        other['fingerprint'] = 'other-fp'
        self.data['alerts'].append(other)
        for _ in range(4):
            handler._night_phone_degradation_reason(self.data, 'g')
        resolved = copy.deepcopy(self.data)
        resolved['status'] = 'resolved'
        resolved['alerts'] = [resolved['alerts'][0]]
        resolved['alerts'][0]['status'] = 'resolved'
        handler._reset_night_phone_for_resolved(resolved, 'g')
        self.data['alerts'] = [other]
        self.assertIsNone(handler._night_phone_degradation_reason(self.data, 'g'))
        resolved['alerts'][0]['fingerprint'] = 'other-fp'
        handler._reset_night_phone_for_resolved(resolved, 'g')
        self.assertIn('第 1 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_daytime_recovery_resets_the_next_night(self):
        for _ in range(4):
            handler._night_phone_degradation_reason(self.data, 'g')
        self.at(12)
        resolved = copy.deepcopy(self.data)
        resolved['status'] = resolved['alerts'][0]['status'] = 'resolved'
        handler._reset_night_phone_for_resolved(resolved, 'g')
        self.at(0, day=22)
        self.assertIn('第 1 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_duplicate_webhook_does_not_count(self):
        def send_alert(data, route, *args):
            handler._night_phone_degradation_reason(data, route['group_id'])
            return {'success': True}

        with patch.object(handler, '_find_alert_configs', return_value=[self.route]), \
             patch.object(handler, '_process_single_alert_config', side_effect=send_alert) as send:
            for _ in range(2):
                _, status = handler.process_alert_request(copy.deepcopy(self.data), Mock())
                self.assertEqual(status, 200)
        send.assert_called_once()
        self.assertIn('第 2 次', handler._night_phone_degradation_reason(self.data, 'g'))

    def test_label_overrides_default_channel_and_all_fallbacks(self):
        self.data['alerts'][0]['labels']['flashcat_phone_integration_key'] = ' custom-key '
        with patch.object(handler.Config, 'FLASHCAT_APP_KEY', 'app'), \
             patch.object(handler.Config, 'FLASHCAT_CHANNEL_ID', '123'), \
             patch.object(handler.Config, 'FLASHCAT_PHONE_INTEGRATION_KEY', 'default-key'), \
             patch.object(handler, 'create_phone_incident') as direct, \
             patch.object(handler, 'create_phone_incident_from_event', side_effect=['incident', None]) as event, \
             patch.object(handler, 'send_phone_alert', return_value=True) as legacy, \
             patch.object(handler, 'update_incident_id'), \
             patch.object(handler.threading, 'Thread') as thread:
            thread.return_value.start.side_effect = lambda: thread.call_args.kwargs['target']()
            self.assertEqual(handler._create_phone_incident(self.data, 'maid'), 'incident')
            handler._create_phone_incident(self.data, 'maid')
            direct.assert_not_called()
            self.assertEqual(event.call_args.args[2], 'custom-key')
            self.assertEqual(legacy.call_args.args[1], 'custom-key')

    def test_direct_route_assigns_flashcat_oncall_and_saves_incident(self):
        self.at(12)
        for route_schedule, expected_schedule in ((None, 42), ('73', 73)):
            with self.subTest(route_schedule=route_schedule), ExitStack() as stack:
                def mock(name, **kwargs):
                    return stack.enter_context(patch.object(handler, name, **kwargs))

                mock('alert_data_api', return_value=(['severity: phone'], ['phone'], 'maid', {}))
                mock('_get_oncall_mentioned_users', return_value=[])
                mock('probe_flashcat_api', return_value=(True, ''))
                mock('update_message_id')
                mock('save_card_content')
                save_incident = mock('update_incident_id')
                card = mock('build_biz_firing_card', return_value='{}')
                stack.enter_context(patch.multiple(handler.Config, FLASHCAT_APP_KEY='app',
                                                  FLASHCAT_CHANNEL_ID='123',
                                                  FLASHCAT_SCHEDULE_ID='42',
                                                  FLASHCAT_PHONE_INTEGRATION_KEY='default-key'))
                oncall = stack.enter_context(patch.object(flashcat_utils, 'get_oncall_person_ids',
                                                          return_value=[91, 92, 91, 0, True]))
                response = Mock(status_code=200)
                response.json.return_value = {'data': {'incident_id': 'incident'}}
                post = stack.enter_context(patch.object(flashcat_utils.requests, 'post', return_value=response))

                route = dict(self.route, flashcat_schedule_id=route_schedule)
                handler._process_single_alert_config(self.data, route, 'DatabaseDown', Mock())

                oncall.assert_called_once_with('app', expected_schedule, maid='maid')
                post.assert_called_once()
                self.assertEqual(post.call_args.args[0],
                                 f'{flashcat_utils.FLASHCAT_API_BASE}/incident/create?app_key=app')
                self.assertEqual(post.call_args.kwargs['json']['assigned_to'],
                                 {'type': 'assign', 'person_ids': [91, 92]})
                save_incident.assert_called_once_with('maid', 'incident')
                self.assertEqual(card.call_args.args[1], 'phone')

    def test_direct_create_with_no_assignees_does_not_post(self):
        with patch.object(flashcat_utils, 'get_oncall_person_ids', return_value=[]), \
             patch.object(flashcat_utils.requests, 'post') as post:
            self.assertFalse(flashcat_utils.create_phone_incident(self.data, 'app', '42', schedule_id='73'))
            with self.assertRaises(flashcat_utils.PhoneDeliveryRejected):
                flashcat_utils.create_phone_incident(self.data, 'app', '42', schedule_id='73',
                                                     report_rejection=True)
        post.assert_not_called()

    def test_routes_use_their_own_channels_and_report_delivery_failures(self):
        self.at(12)
        self.data['alerts'][0]['labels'].update(FLASHCAT_CHANNEL_ID='999',
                                               flashcat_phone_integration_key='source-key')
        with ExitStack() as stack:
            def mock(name, **kwargs):
                return stack.enter_context(patch.object(handler, name, **kwargs))
            mock('alert_data_api', return_value=(['severity: phone'], ['phone'], 'maid', {}))
            mock('_get_oncall_mentioned_users', return_value=[])
            mock('update_message_id')
            mock('save_card_content')
            mock('probe_flashcat_api', return_value=(True, ''))
            stack.enter_context(patch.object(handler.Config, 'FLASHCAT_APP_KEY', 'app'))
            lookup = mock('get_channel_grafana_integration_key', side_effect=['key-1', 'key-2', ''])
            send = mock('send_phone_alert', side_effect=[True, False])
            legacy = mock('_create_phone_incident')
            card = mock('build_biz_firing_card', return_value='{}')
            for channel, severity in [('1', 'phone'), ('2', 'p0'), ('3', 'p0')]:
                route = dict(self.route, group_id='group-' + channel, flashcat_channel_id=channel)
                handler._process_single_alert_config(self.data, route, 'DatabaseDown', Mock())
                lookup.assert_called_with('app', channel, 'maid')
                self.assertEqual(card.call_args.args[1], severity)
                if severity == 'p0':
                    self.assertIn(channel, card.call_args.kwargs['severity_note'])
            self.assertEqual([c.args[1] for c in send.call_args_list], ['key-1', 'key-2'])
            legacy.assert_not_called()

    def test_dedicated_lookup_matches_unique_enabled_grafana_across_pages(self):
        def page(n, entries):
            response = Mock(status_code=200)
            response.json.return_value = {'data': {'p': n, 'limit': 1, 'total': 2, 'items': entries}}
            return response
        plugin = {'channel_id': 1, 'status': 'enabled', 'plugin_type': 'grafana.alert',
                  'integration_key': 'key'}
        for other, expected in [(dict(plugin, channel_id=2), 'key'),
                                (dict(plugin, status='disabled'), 'key'),
                                (dict(plugin, plugin_type='other'), 'key'), (plugin, '')]:
            with patch.object(flashcat_utils.requests, 'post',
                              side_effect=[page(1, [other]), page(2, [plugin])]) as post:
                self.assertEqual(flashcat_utils.get_channel_grafana_integration_key('app', '1', 'maid'), expected)
                self.assertEqual(post.call_args.kwargs['json']['channel_id'], 1)
                self.assertEqual(post.call_args.kwargs['json']['p'], 2)

    def test_phone_webhook_validates_receipt_and_does_not_forward_routing_keys(self):
        self.data['alerts'][0]['labels']['flashcat_phone_integration_key'] = 'another-group'
        self.data['commonLabels'] = self.data['alerts'][0]['labels']
        for response, accepted in [({'request_id': 'ok', 'data': {}}, True),
                                   ({'request_id': 'bad', 'error': {'code': 'Rejected'}}, False),
                                   ({}, False)]:
            with patch.object(flashcat_utils.requests, 'post', return_value=Mock(status_code=200)) as post:
                post.return_value.json.return_value = response
                self.assertIs(flashcat_utils.send_phone_alert(self.data, 'dedicated', 'maid'), accepted)
                payload = post.call_args.kwargs['json']
                self.assertEqual(payload['alerts'][0]['labels']['severity'], 'Critical')
                self.assertNotIn('flashcat_phone_integration_key', payload['commonLabels'])
                self.assertNotIn('flashcat_phone_integration_key', payload['alerts'][0]['labels'])
        self.assertEqual(self.data['alerts'][0]['labels']['severity'], 'phone')

    def test_missing_or_empty_label_preserves_defaults(self):
        for value in (None, '', '   '):
            if value is not None:
                self.data['alerts'][0]['labels']['flashcat_phone_integration_key'] = value
            with patch.object(handler.Config, 'FLASHCAT_APP_KEY', 'app'), \
                 patch.object(handler.Config, 'FLASHCAT_CHANNEL_ID', '123'), \
                 patch.object(handler.Config, 'FLASHCAT_PHONE_INTEGRATION_KEY', 'default-key'), \
                 patch.object(handler, 'create_phone_incident', return_value=None) as direct, \
                 patch.object(handler, 'create_phone_incident_from_event', return_value='incident') as event, \
                 patch.object(handler, 'update_incident_id'):
                handler._create_phone_incident(self.data, 'maid')
                self.assertEqual(direct.call_args.args[2], '123')
                self.assertEqual(event.call_args.args[2], 'default-key')

    def test_different_webhook_labels_are_not_aggregated_or_deduped_together(self):
        other = copy.deepcopy(self.data)
        other['alerts'][0]['labels']['flashcat_phone_integration_key'] = 'other-key'
        subs = [self.data, other]
        for sub in subs:
            sub['commonLabels'] = sub['alerts'][0]['labels']
        self.assertEqual(len(handler._group_and_aggregate_by_alertname(subs)), 2)
        self.assertNotEqual(handler._make_label_dedup_key(self.data, 'g'), handler._make_label_dedup_key(other, 'g'))

    def test_channel_label_overrides_global_and_integration_label(self):
        for value in (' 5502714125895 ', 5502714125895):
            with self.subTest(value=value), ExitStack() as stack:
                self.data['alerts'][0]['labels']['FLASHCAT_CHANNEL_ID'] = value
                self.data['alerts'][0]['labels']['flashcat_phone_integration_key'] = 'custom-key'
                stack.enter_context(patch.object(handler.Config, 'FLASHCAT_APP_KEY', 'app'))
                stack.enter_context(patch.object(handler.Config, 'FLASHCAT_CHANNEL_ID', 'global-channel'))
                direct = stack.enter_context(patch.object(handler, 'create_phone_incident', return_value='incident'))
                event = stack.enter_context(patch.object(handler, 'create_phone_incident_from_event'))
                update = stack.enter_context(patch.object(handler, 'update_incident_id'))
                self.assertEqual(handler._create_phone_incident(self.data, 'maid'), 'incident')
                direct.assert_called_once_with(self.data, 'app', '5502714125895', maid='maid', schedule_id=None)
                event.assert_not_called()
                update.assert_called_once_with('maid', 'incident')

    def test_channel_label_absent_or_blank_uses_global(self):
        for value in (None, '', '   '):
            if value is not None:
                self.data['alerts'][0]['labels']['FLASHCAT_CHANNEL_ID'] = value
            with patch.object(handler.Config, 'FLASHCAT_APP_KEY', 'app'), \
                 patch.object(handler.Config, 'FLASHCAT_CHANNEL_ID', 'global-channel'), \
                 patch.object(handler, 'create_phone_incident', return_value='incident') as direct, \
                 patch.object(handler, 'update_incident_id'):
                handler._create_phone_incident(self.data, 'maid')
                self.assertEqual(direct.call_args.args[2], 'global-channel')

    def test_failed_label_channel_preserves_event_fallback(self):
        self.data['alerts'][0]['labels']['FLASHCAT_CHANNEL_ID'] = '5502714125895'
        with patch.object(handler.Config, 'FLASHCAT_APP_KEY', 'app'), \
             patch.object(handler.Config, 'FLASHCAT_PHONE_INTEGRATION_KEY', 'default-key'), \
             patch.object(handler, 'create_phone_incident', return_value=None) as direct, \
             patch.object(handler, 'create_phone_incident_from_event', return_value='incident') as event, \
             patch.object(handler, 'update_incident_id'):
            self.assertEqual(handler._create_phone_incident(self.data, 'maid'), 'incident')
            self.assertEqual(direct.call_args.args[2], '5502714125895')
            self.assertEqual(event.call_args.args[2], 'default-key')

    def test_different_channel_labels_are_not_aggregated_or_deduped_together(self):
        other = copy.deepcopy(self.data)
        self.data['alerts'][0]['labels']['FLASHCAT_CHANNEL_ID'] = '5502714125895'
        other['alerts'][0]['labels']['FLASHCAT_CHANNEL_ID'] = 'other-channel'
        for data in (self.data, other):
            data['commonLabels'] = data['alerts'][0]['labels']
        self.assertEqual(len(handler._group_and_aggregate_by_alertname([self.data, other])), 2)
        self.assertNotEqual(handler._make_label_dedup_key(self.data, 'g'), handler._make_label_dedup_key(other, 'g'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
