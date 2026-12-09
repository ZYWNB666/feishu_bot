"""Hy4 电话升级回归。用临时数据库跑完整状态转换，HTTP 全部模拟。"""
import copy
import json
import os
import sqlite3
import sys
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault('APP_ID', 'test')
os.environ.setdefault('APP_SECRET', 'test')
os.environ.setdefault('MYSQL_PASSWORD', 'test')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feishu_utils import alert_handler, ttft_phone as phone


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


class LocalCursor(sqlite3.Cursor):
    def execute(self, sql, params=()):
        sql = sql.replace(' ON DUPLICATE KEY UPDATE rule_uid=VALUES(rule_uid)', ' ON CONFLICT DO NOTHING')
        return super().execute(sql.replace(' FOR UPDATE', '').replace('%s', '?'), params)


class PhoneEpisodeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.db = sqlite3.connect(':memory:')
        self.stack.callback(self.db.close)
        self.db.executescript("""
            CREATE TABLE alert_ttft_phone_episode (rule_uid, tenant, ep, episode, PRIMARY KEY(rule_uid,tenant,ep));
            CREATE TABLE alert_config (id INTEGER PRIMARY KEY, group_id, flashcat_channel_id);
            INSERT INTO alert_config VALUES (6, 'group', '42');
            CREATE TABLE alert_data (id PRIMARY KEY, group_id, message_id, card_content, incident_id);
            INSERT INTO alert_data VALUES ('maid', 'group', 'mid', NULL, NULL);
        """)

        @contextmanager
        def db_cursor():
            with self.db:
                cursor = self.db.cursor(LocalCursor)
                try:
                    yield self.db, cursor
                finally:
                    cursor.close()

        def mock(owner, name, **kwargs):
            return self.stack.enter_context(patch.object(owner, name, **kwargs))
        mock(phone, 'db_cursor', new=db_cursor)
        self.t0 = datetime(2026, 12, 4, 1, 20, 47, tzinfo=timezone.utc).timestamp()
        self.clock = mock(phone.time, 'time', return_value=self.t0)
        mock(phone.Config, 'HY4_TTFT_PHONE_ENABLED', new=True)
        mock(phone.Config, 'FLASHCAT_APP_KEY', new='test')
        self.route = {'id': 6, 'group_id': 'group', 'template_type': 'biz', 'rank': 'p0'}
        self.data = {'status': 'firing', 'alerts': [{
            'status': 'firing', 'fingerprint': 'fp', 'startsAt': iso(self.t0 - 60),
            'generatorURL': f'https://grafana.test/alerting/grafana/{phone.RULE_UID}/view',
            'labels': {**phone.LABELS, 'alertname': 'Hy4 TTFT P99', 'severity': 'p0'},
        }]}
        self.card = {'header': {'title': {'content': '🔔 Hy4  [P0]'}},
                     'elements': [{'tag': 'action', 'actions': [{'url': 'https://grafana.test'}]}]}
        self.client = MagicMock()
        self.client.get_message.side_effect = lambda _: {'body': {'content': json.dumps(self.card)}}
        self.client.patch_message.side_effect = lambda _, text: self.card.update(json.loads(text))
        self.counts = {}  # 数据时刻 -> (总请求，超过 100 秒的请求)
        self.vm = mock(phone.trend_gate, '_vm_query', side_effect=self.histogram)
        self.am = mock(phone.trend_gate, '_request_json', side_effect=lambda *a, **kw: [{
            **self.data['alerts'][0], 'status': {'state': 'active'}}])
        mock(phone.flashcat, 'probe_flashcat_api', return_value=(True, ''))
        self.integration = mock(phone.flashcat, 'get_channel_grafana_integration_key', return_value='dedicated')
        self.send = mock(phone.flashcat, 'send_phone_alert', return_value=True)
        self.incident = mock(phone.flashcat, 'create_phone_incident', return_value='incident')
        self.stack.enter_context(patch('requests.sessions.Session.request', side_effect=AssertionError('禁止外部 HTTP')))
        self.stack.enter_context(patch('db.pool._build_pool', side_effect=AssertionError('禁止外部数据库')))

    def histogram(self, query, *, start, end, step):
        self.assertEqual(start, end)
        self.assertIn('magik_model_ttft_ms_bucket', query)
        self.assertIn('[120s]', query)
        total, slow = self.counts.get(start, (20_000, 140))
        return [{'metric': {**phone.LABELS, 'le': bucket}, 'values': [[start, count]]}
                for bucket, count in (('+Inf', total), ('100000.0', total - slow))]

    def state(self):
        row = self.db.execute('SELECT episode FROM alert_ttft_phone_episode').fetchone()
        return json.loads(row[0]) if row else {}

    def p0(self, seconds=0, message='mid', route=None):
        self.clock.return_value = self.t0 + seconds
        phone.record_p0(self.data, route or self.route, 'maid', message, self.clock.return_value)

    def recover(self, seconds):
        self.clock.return_value = self.t0 + seconds
        resolved = copy.deepcopy(self.data)
        resolved['status'] = resolved['alerts'][0]['status'] = 'resolved'
        resolved['alerts'][0]['endsAt'] = iso(self.clock.return_value)
        phone.record_recovery(resolved)
        return resolved

    def tick(self, seconds):
        self.clock.return_value = self.t0 + seconds
        phone.run_due(self.client)

    def test_five_minutes_from_first_card_and_one_call_across_routes_and_workers(self):
        self.p0()
        self.p0(245, route={'group_id': 'another-group', 'id': 9})
        self.p0(285)
        self.tick(299)
        self.vm.assert_not_called()
        self.tick(300)
        self.tick(300)
        self.tick(360)
        self.assertEqual(self.state()['first_p0'], self.t0)
        self.integration.assert_called_once_with('test', '42', 'maid')
        self.send.assert_called_once()
        self.incident.assert_not_called()
        self.assertEqual(self.state()['delivery'], 'sent')
        self.assertTrue(self.card['header']['title']['content'].endswith('[Phone]'))
        self.assertEqual(self.card['elements'][1]['tag'], 'action')
        self.client.patch_message.assert_called_once()

    def test_morning_replay_waits_for_two_severe_snapshots_after_grace(self):
        # 09:25:17 / 09:25:47 和 09:33:47 / 09:34:17 的历史值；快照留有 30s 采集延迟。
        self.p0()
        self.counts.update({self.t0 + 270: (17371, 109), self.t0 + 300: (17539, 43),
                            self.t0 + 780: (17455, 140), self.t0 + 810: (16780, 199)})
        self.tick(330)
        self.send.assert_not_called()
        self.tick(840)
        self.send.assert_called_once()

    def test_relapse_preserves_first_p0_but_requires_two_new_samples(self):
        self.p0()
        resolved = self.recover(240)
        self.p0(250)  # 旧 firing 的延迟重投
        self.tick(299)
        self.vm.assert_not_called()
        self.data['alerts'][0].update(startsAt=iso(self.t0 + 290), fingerprint='new-fp')
        self.p0(300, 'refired')
        phone.record_recovery(resolved)  # 上一轮延迟的 resolved
        for second in (300, 330):
            self.tick(second)
            self.send.assert_not_called()
        self.tick(360)
        self.assertEqual(self.state()['first_p0'], self.t0)
        self.send.assert_called_once()
        self.recover(400)
        self.data['alerts'][0]['startsAt'] = iso(self.t0 + 430)
        self.p0(450, 'third-card')
        self.tick(500)
        self.send.assert_called_once()

    def test_full_recovery_rearms_at_exactly_two_minutes_even_if_worker_was_offline(self):
        self.p0()
        self.tick(300)
        self.recover(360)
        self.data['alerts'][0]['startsAt'] = iso(self.t0 + 480)
        self.p0(480, 'new-episode')
        self.tick(779)
        self.send.assert_called_once()
        self.tick(780)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.state()['first_p0'], self.t0 + 480)

    def test_resolved_tombstone_prevents_reopening_from_a_stale_worker(self):
        self.recover(10)
        self.p0(30)
        self.assertNotIn('first_p0', self.state())
        self.data['alerts'][0]['startsAt'] = iso(self.t0 + 40)
        self.p0(50)
        self.recover(80)
        self.tick(200)
        self.p0(201)
        self.assertEqual(self.state()['last_end'], self.t0 + 80)
        self.assertIsNone(self.state()['next_check'])
        self.send.assert_not_called()

    def test_delayed_relapse_uses_actual_recovery_interval(self):
        self.p0()
        self.recover(240)
        self.tick(450)
        # 在恢复后的第 119 秒复发，但新的 P0 在第 220 秒才送达。
        self.data['alerts'][0]['startsAt'] = iso(self.t0 + 359)
        self.p0(460, 'late-card')
        self.assertEqual(self.state()['first_p0'], self.t0)
        self.tick(520)
        self.send.assert_called_once()

    def test_recovery_arriving_during_lookup_cancels_dispatch(self):
        self.p0()
        with patch.object(phone, '_still_firing', side_effect=lambda state: bool(self.recover(300))):
            self.tick(300)
        self.send.assert_not_called()

    def test_webhook_pauses_phone_before_attempting_recovery_card(self):
        self.p0()
        resolved = copy.deepcopy(self.data)
        resolved['status'] = resolved['alerts'][0]['status'] = 'resolved'
        resolved['alerts'][0]['endsAt'] = iso(self.t0 + 298)
        self.clock.return_value = self.t0 + 299
        with patch.object(alert_handler, '_find_alert_configs', return_value=[self.route]), \
             patch.object(phone.trend_gate, 'is_enabled_for', return_value=True), \
             patch.object(alert_handler, '_process_trend_request', return_value=({'code': 500}, 500)):
            _, status = alert_handler.process_alert_request(resolved, self.client)
        self.assertEqual(status, 500)
        self.tick(301)
        self.assertIn('recovering_at', self.state())
        self.send.assert_not_called()

    def test_current_grafana_instance_must_be_active_and_unsilenced(self):
        self.p0()
        self.am.side_effect = None
        for i, change in enumerate(({'status': {'state': 'suppressed'}}, {'fingerprint': 'other'},
                                    {'startsAt': iso(self.t0 - 999)},
                                    {'status': {'state': 'active', 'silencedBy': ['s']}})):
            self.am.return_value = [{**self.data['alerts'][0], 'status': {'state': 'active'}, **change}]
            self.tick(300 + i * 30)
        self.send.assert_not_called()

    def test_both_snapshots_need_all_three_thresholds_and_valid_exact_buckets(self):
        for counts in ((299, 160), (500, 99), (20_000, 139)):
            with self.subTest(counts=counts):
                self.counts = {self.t0 - 60: counts}
                self.assertIsNone(phone._impact(self.t0, self.t0 - 300))
        self.vm.side_effect = lambda q, **kw: [
            {'metric': {**phone.LABELS, 'le': '+Inf'}, 'values': [[kw['start'], 20_000]]}]
        with self.assertRaisesRegex(ValueError, '100 秒桶'):
            phone._impact(self.t0, self.t0 - 300)
        self.vm.side_effect = None
        self.vm.return_value = []
        with self.assertRaises(ValueError):
            phone._impact(self.t0, self.t0 - 300)

    def test_ambiguous_receipt_and_card_patch_failure_never_redial(self):
        self.p0()
        self.send.side_effect = TimeoutError()
        self.tick(300)
        self.assertEqual(self.state()['delivery'], 'unconfirmed')
        self.client.patch_message.side_effect = RuntimeError('Feishu unavailable')
        self.tick(301)
        self.client.patch_message.side_effect = None
        self.tick(331)
        self.send.assert_called_once()
        self.assertEqual(self.client.patch_message.call_count, 2)
        self.assertIn('结果待核对', self.client.patch_message.call_args.args[1])

    def test_restart_between_dispatch_and_receipt_does_not_resubmit(self):
        self.p0()
        self.send.side_effect = SystemExit('simulated process stop')
        with self.assertRaises(SystemExit):
            self.tick(300)
        self.tick(361)
        self.assertEqual(self.state()['delivery'], 'unconfirmed')
        self.send.assert_called_once()
        self.assertIn('结果待核对', self.client.patch_message.call_args.args[1])

    def test_upgrade_or_interrupted_registration_restores_only_a_delivered_p0(self):
        self.data['_route_maids'] = {'group': 'maid'}
        state = {'status': 'sent', 'payload': self.data,
                 'last_sent_at': datetime.fromtimestamp(self.t0, timezone.utc).replace(tzinfo=None)}
        phone.restore_p0(self.data, self.route, state)
        self.assertFalse(self.state())
        self.data['_trend_last_notification_severity'] = 'p0'
        self.db.execute("UPDATE alert_data SET message_id=NULL")
        phone.restore_p0(self.data, self.route, state)
        self.assertFalse(self.state())
        self.db.execute("UPDATE alert_data SET message_id='mid'")
        phone.restore_p0(self.data, self.route, state)
        self.assertEqual(self.state()['first_p0'], self.t0)
        self.tick(300)
        self.send.assert_called_once()
        self.recover(350)
        phone.restore_p0(self.data, self.route, state)
        self.assertIsNone(self.state()['next_check'])

    def test_missing_dedicated_integration_keeps_p0_and_retries_same_channel(self):
        self.p0()
        self.integration.return_value = ''
        self.tick(300)
        self.assertEqual(self.state()['delivery'], 'ready')
        self.incident.assert_not_called()
        self.send.assert_not_called()
        self.integration.return_value = 'dedicated'
        self.tick(330)
        self.send.assert_called_once()

    def test_rejection_retries_with_fresh_impact_and_direct_channel_receipt(self):
        self.db.execute('UPDATE alert_config SET flashcat_channel_id=NULL')
        self.data['alerts'][0]['labels']['FLASHCAT_CHANNEL_ID'] = '17'
        self.incident.side_effect = [phone.flashcat.PhoneDeliveryRejected('HTTP 429'), 'incident']
        self.p0()
        self.tick(300)
        self.assertEqual(self.state()['delivery'], 'ready')
        self.counts[self.t0 + 300] = (20000, 10)
        self.tick(330)
        self.incident.assert_called_once()
        self.tick(390)
        self.assertEqual(self.incident.call_args.args[2], '17')
        self.assertEqual(self.state()['delivery'], 'sent')
        self.assertEqual(self.db.execute('SELECT incident_id FROM alert_data').fetchone()[0], 'incident')
        self.send.assert_not_called()

    def test_only_successful_scoped_p0_arms_through_delivery_path(self):
        self.assertTrue(phone.matches(self.data))
        for key in phone.LABELS:
            other = copy.deepcopy(self.data)
            other['alerts'][0]['labels'][key] = 'other'
            self.assertFalse(phone.matches(other))
        other = copy.deepcopy(self.data)
        other['alerts'][0]['generatorURL'] = 'https://grafana.test/alerting/grafana/other/view'
        self.assertFalse(phone.matches(other))
        with ExitStack() as stack:
            formatted = stack.enter_context(patch.object(alert_handler, 'alert_data_api'))
            stack.enter_context(patch.object(alert_handler, 'build_biz_firing_card', return_value='card'))
            stack.enter_context(patch.object(alert_handler, 'update_message_id'))
            stack.enter_context(patch.object(alert_handler, 'save_card_content'))
            for severity, mid in [('p1', 'some-card'), ('p0', ''), ('p0', 'mid')]:
                formatted.return_value = ([], [severity], 'maid', {})
                self.client.send.return_value = mid
                alert_handler._process_single_alert_config(self.data, self.route, 'TTFT', self.client)
                self.assertEqual(bool(self.state()), severity == 'p0' and bool(mid))


class FlashcatReceiptTests(unittest.TestCase):
    def test_known_rejection_and_unknown_delivery_are_distinct_for_both_transports(self):
        data = {'alerts': [{'labels': {'alertname': 'TTFT'}}]}
        for call in (lambda: phone.flashcat.create_phone_incident(data, 'app', '42', schedule_id='73',
                                                                  report_rejection=True),
                     lambda: phone.flashcat.send_phone_alert(data, 'integration', report_rejection=True)):
            response = MagicMock(status_code=429)
            with patch.object(phone.flashcat, 'get_oncall_person_ids', return_value=[91]), \
                 patch.object(phone.flashcat.requests, 'post', return_value=response):
                with self.assertRaises(phone.flashcat.PhoneDeliveryRejected):
                    call()
                response.status_code = 200
                response.json.return_value = {'error': {'code': 'Denied'}}
                with self.assertRaises(phone.flashcat.PhoneDeliveryRejected):
                    call()
                response.json.side_effect = ValueError('partial receipt')
                self.assertFalse(call())
                response.json.side_effect = None
                response.json.return_value = {'request_id': 'r', 'error': {'code': 0}, 'data': {'incident_id': 123}}
                self.assertIn(call(), ('123', True))


if __name__ == '__main__':
    unittest.main()
