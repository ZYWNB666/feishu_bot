"""TTFT 电话升级回归。用临时数据库跑完整状态转换，HTTP 全部模拟。"""
import copy
import json
import logging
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
from alerts_format import flashcat_utils as flashcat, savedb
from feishu_utils import alert_handler, resolved_card, ttft_phone as phone
from feishu_utils.alert_card_biz import build_biz_firing_card
from feishu_utils.resolved_card import build_resolved_card
from utils import alert_trace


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
        self.db.create_function('JSON_UNQUOTE', 1, lambda x: x)
        self.db.executescript("""
            CREATE TABLE alert_ttft_phone_episode (rule_uid, tenant, ep, episode, PRIMARY KEY(rule_uid,tenant,ep));
            CREATE TABLE alert_config (id INTEGER PRIMARY KEY, group_id, flashcat_channel_id, flashcat_schedule_id);
            INSERT INTO alert_config VALUES (6, 'group', '42', NULL);
            CREATE TABLE alert_data (id PRIMARY KEY, group_id, message_id, card_content, incident_id);
            INSERT INTO alert_data VALUES ('maid', 'group', 'mid', NULL, NULL);
            CREATE TABLE feishu_users (open_id, name);
            INSERT INTO feishu_users VALUES ('ou_user', '值班同事');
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
        mock(phone.ttft_delivery, 'db_cursor', new=db_cursor)
        mock(resolved_card, 'db_cursor', new=db_cursor)
        mock(savedb, 'db_cursor', new=db_cursor)
        mock(phone.ttft_rules, 'refresh_catalog')
        mock(phone.ttft_rules, 'confirmed_normal', return_value=False)
        self.t0 = datetime(2026, 12, 4, 1, 20, 47, tzinfo=timezone.utc).timestamp()
        self.clock = mock(phone.time, 'time', return_value=self.t0)
        mock(phone.Config, 'TTFT_PHONE_ENABLED', new=True)
        mock(phone.Config, 'TTFT_PHONE_DRY_RUN', new=False)
        mock(phone.Config, 'FLASHCAT_APP_KEY', new='test')
        self.route = {'id': 6, 'group_id': 'group', 'template_type': 'biz', 'rank': 'p0', 'flashcat_channel_id': '42'}
        self.data = {'status': 'firing', 'alerts': [{
            'status': 'firing', 'fingerprint': 'fp', 'startsAt': iso(self.t0 - 60),
            'generatorURL': f'https://grafana.test/alerting/grafana/{phone._LEGACY[0]}/view',
            'labels': {'tenant': phone._LEGACY[1], 'model': 'Hy4', 'ep': phone._LEGACY[2], 'alertname': 'Hy4 TTFT P99', 'severity': 'p0'},
        }]}
        self.client = MagicMock()
        self.client.reply_message.return_value = {'code': 0, 'data': {'message_id': 'reply'}}
        self.evaluate = mock(phone.ttft_rules, 'evaluate', side_effect=self.evaluate_stub)
        self.am = mock(phone.trend_gate, '_request_json', side_effect=lambda *a, **kw: [{
            **self.data['alerts'][0], 'status': {'state': 'active'}}])
        mock(flashcat, 'probe_flashcat_api', return_value=(True, ''))
        self.integration = mock(flashcat, 'get_channel_grafana_integration_key', return_value='dedicated')
        self.send = mock(flashcat, 'send_phone_alert', return_value=True)
        self.incident = mock(flashcat, 'create_phone_incident', return_value='incident')
        self.stack.enter_context(patch('requests.sessions.Session.request', side_effect=AssertionError('禁止外部 HTTP')))
        self.stack.enter_context(patch('db.pool._build_pool', side_effect=AssertionError('禁止外部数据库')))

    def evaluate_stub(self, data, first, now, active):
        return phone.ttft_rules.Decision(now >= max(first + 300, active + 60), 'test', 'evidence')

    def state(self):
        row = self.db.execute('SELECT episode FROM alert_ttft_phone_episode').fetchone()
        return json.loads(row[0]) if row else {}

    def group(self):
        return next(iter(self.state()['groups'].values()))

    def save_card(self, maid, group, message):
        with alert_trace.log_context(maid=maid, group_id=group, fingerprint=self.data['alerts'][0]['fingerprint']):
            card = build_biz_firing_card('TTFT P99', 'p0', self.data['alerts'],
                                         {'generatorURL': 'https://grafana.test'}, maid, {}, ['ou_user'])
        self.db.execute('INSERT OR REPLACE INTO alert_data(id,group_id,message_id,card_content) VALUES (?,?,?,?)',
                        (maid, group, message, card))
        return card

    def p0(self, seconds=0, message='mid', route=None, maid='maid'):
        self.clock.return_value = self.t0 + seconds
        route = route or self.route
        self.save_card(maid, route['group_id'], message)
        phone.record_p0(self.data, route, maid, message, self.clock.return_value)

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

    def test_persisted_members_restore_log_context_for_dispatch_replies_and_recovery(self):
        self.addCleanup(logging.setLogRecordFactory, logging.getLogRecordFactory())
        alert_trace.install_log_context()
        logger = logging.getLogger('ttft-test')

        def probe(*args):
            logger.info('preflight')
            return 'dedicated'

        def post(*args, **kwargs):
            logger.info('post')
            return True

        def thread(mid, *args, **kwargs):
            logger.info('thread %s', mid)
            return {'code': 0, 'data': {'message_id': 'reply'}}

        self.integration.side_effect = probe
        self.send.side_effect = post
        self.client.reply_message.side_effect = thread
        self.client.patch_message.side_effect = lambda mid, content: logger.info('patch %s', mid)
        with self.assertLogs(level='INFO') as logs:
            self.p0()
            self.p0(0, 'mid2', dict(self.route, group_id='group2'), 'other')
            self.tick(300)
            self.recover(350)
        self.assertTrue(all(r.maid in ('maid', 'other') for r in logs.records))
        self.assertTrue(all(r.fingerprint == 'fp' for r in logs.records))
        self.assertTrue(all(r.group_id == ('group' if r.maid == 'maid' else 'group2') for r in logs.records))
        for event, expected in [('preflight', 'maid'), ('post', 'maid'), ('thread mid', 'maid'),
                                ('patch mid2', 'other')]:
            self.assertEqual([r.maid for r in logs.records if r.getMessage() == event], [expected])
        for event in ('dispatch', 'delivery'):
            record, = (r for r in logs.records if f'event=ttft_phone.{event} ' in r.getMessage())
            self.assertIn('related_maids=maid,other', record.getMessage())
        for event, expected in [('thread_reply', {'maid'}), ('merge_card', {'other'}), ('recovery', {'maid', 'other'})]:
            self.assertEqual({r.maid for r in logs.records if f'event=ttft_phone.{event} ' in r.getMessage()},
                             expected)
        self.assertIsNone(alert_trace.current_maid())

    def test_failed_recheck_and_thread_retry_keep_card_maid(self):
        self.addCleanup(logging.setLogRecordFactory, logging.getLogRecordFactory())
        alert_trace.install_log_context()
        self.p0()
        self.evaluate.side_effect = TimeoutError()
        with self.assertLogs(level='ERROR') as logs:
            self.tick(300)
        self.assertEqual([r.maid for r in logs.records], ['maid'])
        self.evaluate.side_effect = self.evaluate_stub
        self.client.reply_message.side_effect = TimeoutError()
        with self.assertLogs(level='ERROR') as logs:
            self.tick(331)
        self.assertEqual([r.maid for r in logs.records], ['maid'])
        self.assertIsNone(alert_trace.current_maid())

    def test_independent_timers_one_call_one_thread_and_merged_card_updates(self):
        self.p0()
        self.p0(90, 'second-group-card', route=dict(self.route, group_id='group2'), maid='other')
        self.p0(180)
        original = copy.deepcopy(self.data)
        self.data['alerts'][0].update(generatorURL='https://grafana.test/alerting/grafana/p50/view',
                                      fingerprint='p50', startsAt=iso(self.t0 + 220))
        self.p0(245, 'p50-card', maid='p50')
        self.tick(299)
        self.send.assert_not_called()
        self.assertEqual(sorted(m['first_p0'] for m in self.group()['members'].values()), [self.t0, self.t0 + 245])
        self.data = original
        self.tick(330)
        self.tick(330)
        self.tick(650)
        self.send.assert_called_once()
        self.assertEqual(self.group()['delivery'], 'sent')
        self.assertEqual([c.args[0] for c in self.client.reply_message.call_args_list], ['mid'])
        self.assertCountEqual([c.args[0] for c in self.client.patch_message.call_args_list],
                              ['p50-card', 'second-group-card'])
        self.p0(660, 'worse')
        self.tick(665)
        self.assertEqual(self.client.reply_message.call_count, 1)
        self.assertEqual(self.client.patch_message.call_count, 3)
        self.assertEqual(self.client.patch_message.call_args.args[0], 'worse')
        self.assertFalse(self.state()['replies'])
        self.client.send.assert_not_called()
        self.recover(680)
        self.tick(850)
        self.assertEqual(len(self.group()['members']), 1)
        self.send.assert_called_once()

    def test_only_the_actual_trigger_gets_a_thread_even_if_it_arrived_later(self):
        self.p0()
        self.data['alerts'][0].update(generatorURL='https://grafana.test/alerting/grafana/p95/view',
                                      fingerprint='p95', startsAt=iso(self.t0 + 10))
        self.p0(20, 'trigger-mid', maid='trigger-maid')
        self.evaluate.side_effect = lambda data, *_: phone.ttft_rules.Decision(
            data['alerts'][0]['fingerprint'] == 'p95', 'test', 'evidence')
        self.tick(320)
        self.send.assert_called_once()
        self.client.reply_message.assert_called_once()
        self.assertEqual(self.client.reply_message.call_args.args[0], 'trigger-mid')
        self.client.patch_message.assert_called_once()
        self.assertEqual(self.client.patch_message.call_args.args[0], 'mid')

    def test_late_merge_updates_original_card_without_renotifying_and_survives_recovery(self):
        self.p0()
        self.tick(300)
        self.p0(310, 'mid2', dict(self.route, group_id='group2'), 'other')
        self.tick(315)
        self.client.patch_message.assert_called_once()
        mid, content = self.client.patch_message.call_args.args
        self.assertEqual(mid, 'mid2')
        self.assertEqual(self.db.execute("SELECT card_content FROM alert_data WHERE id='other'").fetchone()[0],
                         content)
        for word in ('已合并', 'Flashcat 已接收', '本轮不重复拨号', '值班同事', 'TTFT P99',
                     'show_custom_silence', 'https://grafana.test', 'other'):
            self.assertIn(word, content)
        self.assertNotIn('<at ', content)
        card = json.loads(content)
        self.assertTrue(card['config']['update_multi'])
        self.assertEqual(card['header']['template'], 'red')
        merged = dict(maid='other', message_id='mid2', delivery='sent')
        self.assertEqual(phone.ttft_delivery.patch_merged_card(self.client, merged), 'unchanged')
        recovered = build_resolved_card(card, self.recover(340)['alerts'], {})
        self.assertEqual(recovered.count('已合并'), 1)
        self.db.execute("UPDATE alert_data SET card_content=? WHERE id='other'", (recovered,))
        self.assertEqual(phone.ttft_delivery.patch_merged_card(self.client, merged), 'resolved')
        self.client.patch_message.assert_called_once()
        self.client.reply_message.assert_called_once()
        self.send.assert_called_once()

    def test_old_merged_queue_retries_only_patch_without_group_metadata(self):
        self.p0()
        self.tick(300)
        self.p0(305, 'worse')
        with phone._edit(phone._scope(self.data)) as (state, _):
            item = state['replies']['worse']
            del item['group_id'], item['fingerprint']
        self.client.patch_message.side_effect = TimeoutError()
        with self.assertLogs(level='ERROR') as logs:
            self.tick(310)
        self.assertIn('event=ttft_phone.merge_card_retry maid=maid', logs.output[0])
        self.assertIn('worse', self.state()['replies'])
        self.client.patch_message.side_effect = None
        self.tick(371)
        self.assertFalse(self.state()['replies'])
        self.assertEqual([c.args[0] for c in self.client.patch_message.call_args_list], ['worse', 'worse'])
        self.client.reply_message.assert_called_once()
        self.client.send.assert_not_called()
        self.send.assert_called_once()

    def test_merged_retry_cannot_overwrite_new_message_or_recovery(self):
        self.p0()
        self.tick(300)
        self.p0(310, 'worse')
        self.client.patch_message.side_effect = TimeoutError()
        with self.assertLogs(level='ERROR'):
            self.tick(315)
        original = self.save_card('maid', 'group', 'new-mid')
        self.tick(380)
        self.assertEqual(self.db.execute("SELECT card_content FROM alert_data WHERE id='maid'").fetchone()[0],
                         original)
        self.assertFalse(self.state()['replies'])
        self.p0(390, 'new-mid')
        self.recover(391)
        self.tick(395)
        self.assertFalse(self.state()['replies'])
        self.client.patch_message.assert_called_once()
        self.client.reply_message.assert_called_once()
        self.send.assert_called_once()

    def test_ops_card_uses_real_outcome_without_claiming_a_call_was_received(self):
        item = dict(maid='maid', message_id='mid')
        card = {'header': {'title': {'content': 'TTFT [P0]'}}, 'elements': [
            {'tag': 'div', 'text': {'tag': 'lark_md', 'content': '指标详情'}}, {'tag': 'hr'},
            {'tag': 'note', 'elements': [{'tag': 'plain_text', 'content': '发送时间'}]},
            {'tag': 'action', 'actions': [{'tag': 'button', 'value': 'silence'}]}]}
        self.client.get_message.return_value = {'body': {'content': json.dumps(card)}}
        for outcome, word in [('unconfirmed', '未确认'), ('rejected', '已拒绝')]:
            phone.ttft_delivery.patch_merged_card(self.client, dict(item, delivery=outcome))
            mid, content = self.client.patch_message.call_args.args
            self.assertEqual(mid, 'mid')
            self.assertEqual(content.count('已合并'), 1)
            self.assertIn(word, content)
            self.assertIn('silence', content)
            self.assertNotIn('已接收', content)
        self.client.get_message.assert_called_once_with('mid')
        self.client.reply_message.assert_not_called()
        self.send.assert_not_called()

    def test_unique_phone_routes_do_not_suppress_one_another(self):
        self.db.execute("INSERT INTO alert_config VALUES (7, 'another', '77', NULL)")
        self.p0()
        self.p0(5, 'mid2', dict(id=7, group_id='another', flashcat_channel_id='77'), 'other')
        self.tick(310)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(len(self.state()['groups']), 2)
        self.assertEqual(self.client.reply_message.call_count, 2)
        self.client.patch_message.assert_not_called()
        self.recover(360)
        self.assertTrue(all(not g['members'] for g in self.state()['groups'].values()))

    def test_dry_run_has_no_external_notifications(self):
        self.p0()
        with patch.object(phone.Config, 'TTFT_PHONE_DRY_RUN', True):
            self.tick(300)
            self.tick(360)
        self.integration.assert_not_called()
        self.send.assert_not_called()
        self.client.reply_message.assert_not_called()
        self.client.patch_message.assert_not_called()

    def test_upgrade_does_not_redial_legacy_hy4(self):
        prior = dict(first_p0=self.t0, active_since=self.t0, source_start=self.t0-60,
                     group_id='group', config_id=6, maid='maid', message_id='mid', delivery='sent',
                     next_check=None, data=self.data)
        self.db.execute('INSERT INTO alert_ttft_phone_episode VALUES (?,?,?,?)',
                        (*phone._LEGACY, json.dumps(prior)))
        self.p0(400, 'worse')
        self.tick(401)
        self.send.assert_not_called()
        self.assertEqual(self.group()['delivery'], 'sent')

    def test_relapse_preserves_first_p0_but_requires_two_new_samples(self):
        self.p0()
        resolved = self.recover(240)
        self.p0(250)  # 旧 firing 的延迟重投
        self.tick(299)
        self.send.assert_not_called()
        self.data['alerts'][0].update(startsAt=iso(self.t0 + 290), fingerprint='new-fp')
        self.p0(300, 'refired')
        phone.record_recovery(resolved)  # 上一轮延迟的 resolved
        for second in (300, 330):
            self.tick(second)
            self.send.assert_not_called()
        self.tick(360)
        self.assertEqual(next(iter(self.group()['members'].values()))['first_p0'], self.t0)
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
        self.assertEqual(next(iter(self.group()['members'].values()))['first_p0'], self.t0 + 480)

    def test_resolved_tombstone_prevents_reopening_from_a_stale_worker(self):
        self.recover(10)
        self.p0(30)
        self.assertNotIn('first_p0', self.state())
        self.data['alerts'][0]['startsAt'] = iso(self.t0 + 40)
        self.p0(50)
        self.recover(80)
        self.tick(200)
        self.p0(201)
        self.assertIn(self.t0 + 80, self.state()['ended'].values())
        self.assertIsNone(self.state()['next_check'])
        self.send.assert_not_called()

    def test_delayed_relapse_uses_actual_recovery_interval(self):
        self.p0()
        self.recover(240)
        self.tick(450)
        # 在恢复后的第 119 秒复发，但新的 P0 在第 220 秒才送达。
        self.data['alerts'][0]['startsAt'] = iso(self.t0 + 359)
        self.p0(460, 'late-card')
        self.assertEqual(next(iter(self.group()['members'].values()))['first_p0'], self.t0)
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
        self.assertIn('ended_at', self.group())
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

    def test_ambiguous_receipt_and_thread_reply_failure_never_redial(self):
        self.p0()
        self.send.side_effect = TimeoutError()
        self.client.reply_message.side_effect = RuntimeError('Feishu unavailable')
        self.tick(300)
        self.assertEqual(self.group()['delivery'], 'unconfirmed')
        self.client.reply_message.side_effect = None
        self.tick(331)
        self.tick(362)
        self.send.assert_called_once()
        self.assertEqual(self.client.reply_message.call_count, 2)
        self.assertIn('未确认', self.client.reply_message.call_args.args[2])
        self.assertEqual(len({c.kwargs['uuid'] for c in self.client.reply_message.call_args_list}), 1)

    def test_rejection_is_final(self):
        self.p0()
        self.send.side_effect = flashcat.PhoneDeliveryRejected('HTTP 429')
        self.tick(300)
        self.tick(360)
        self.send.assert_called_once()
        self.assertEqual(self.group()['delivery'], 'rejected')
        self.incident.assert_not_called()

    def test_restart_between_dispatch_and_receipt_does_not_resubmit(self):
        self.p0()
        self.send.side_effect = SystemExit('simulated process stop')
        with self.assertRaises(SystemExit):
            self.tick(300)
        self.tick(361)
        self.assertEqual(self.group()['delivery'], 'unconfirmed')
        self.send.assert_called_once()
        self.assertIn('未确认', self.client.reply_message.call_args.args[2])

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
        self.assertEqual(next(iter(self.group()['members'].values()))['first_p0'], self.t0)
        self.tick(300)
        self.send.assert_called_once()
        self.recover(350)
        phone.restore_p0(self.data, self.route, state)
        self.assertIsNone(self.state()['next_check'])

    def test_missing_dedicated_integration_keeps_p0_and_retries_same_channel(self):
        self.p0()
        self.integration.return_value = ''
        self.tick(300)
        self.assertEqual(self.group()['delivery'], 'ready')
        self.incident.assert_not_called()
        self.send.assert_not_called()
        self.integration.return_value = 'dedicated'
        self.tick(330)
        self.send.assert_called_once()

    def test_only_delivered_p0_enters_queue(self):
        self.assertTrue(phone.matches(self.data))
        other = copy.deepcopy(self.data)
        other['alerts'][0]['labels']['severity'] = 'phone'
        self.assertFalse(phone.matches(other))
        with ExitStack() as stack:
            formatted = stack.enter_context(patch.object(alert_handler, 'alert_data_api'))
            stack.enter_context(patch.object(alert_handler, 'build_biz_firing_card', return_value='card'))
            for severity, mid in [('p1', 'some-card'), ('p0', ''), ('p0', 'mid')]:
                formatted.return_value = ([], [severity], 'maid', {})
                self.client.send.return_value = mid
                alert_handler._process_single_alert_config(self.data, self.route, 'TTFT', self.client)
                self.assertEqual(bool(self.state()), severity == 'p0' and bool(mid))
                expected = mid or 'some-card'
                self.assertEqual(self.db.execute("SELECT message_id,card_content FROM alert_data WHERE id='maid'").fetchone(),
                                 (expected, 'card'))


class FlashcatReceiptTests(unittest.TestCase):
    def test_known_rejection_and_unknown_delivery_are_distinct_for_both_transports(self):
        data = {'alerts': [{'labels': {'alertname': 'TTFT'}}]}
        for call in (lambda: flashcat.create_phone_incident(data, 'app', '42', schedule_id='73',
                                                                  report_rejection=True),
                     lambda: flashcat.send_phone_alert(data, 'integration', report_rejection=True)):
            response = MagicMock(status_code=429)
            with patch.object(flashcat, 'get_oncall_person_ids', return_value=[91]), \
                 patch.object(flashcat.requests, 'post', return_value=response):
                with self.assertRaises(flashcat.PhoneDeliveryRejected):
                    call()
                response.status_code = 200
                response.json.return_value = {'error': {'code': 'Denied'}}
                with self.assertRaises(flashcat.PhoneDeliveryRejected):
                    call()
                response.json.side_effect = ValueError('partial receipt')
                self.assertFalse(call())
                response.json.side_effect = None
                response.json.return_value = {'request_id': 'r', 'error': {'code': 0}, 'data': {'incident_id': 123}}
                self.assertIn(call(), ('123', True))


if __name__ == '__main__':
    unittest.main()
