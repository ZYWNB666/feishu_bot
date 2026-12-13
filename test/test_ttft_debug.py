"""TTFT 调试群旁路。数据库和网络均隔离，测试使用虚构群 ID。"""

import json
import os
import sys
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('APP_ID', 'test')
os.environ.setdefault('APP_SECRET', 'test')
os.environ.setdefault('MYSQL_PASSWORD', 'test')
from feishu_utils import FeishuApiClient, ttft_debug as debug


CHAT = 'oc_' + 'a' * 32
BUSINESS = 'oc_' + 'b' * 32
MAID = '1' * 20
OTHER = '2' * 20


def payload(maid=MAID, *, status='firing', severity='p0', metric='TTFT'):
    labels = dict(tenant='tenant-test', model='test-model', ep='ep-test',
                  alertname=f'{metric} P50', severity=severity,
                  flashcat_phone_integration_key='private-integration-key')
    alert = dict(status=status, labels=labels, fingerprint='fp-' + maid,
                 generatorURL=f'https://example.test/alerting/grafana/{metric}-p50/view',
                 startsAt=datetime.fromtimestamp(time.time() - 90, timezone.utc).isoformat(),
                 annotations={'description': 'private-annotation <at id=all>所有人</at>'})
    return {'status': status, 'alerts': [alert], '_route_maids': {BUSINESS: maid}}


def pending(maid=MAID, *, p1=False, observed=True, **kwargs):
    data = payload(maid, **kwargs)
    data['_trend_observed'] = observed
    if p1:
        data['_trend_p1_observed'] = True
    return dict(group_id=BUSINESS, rule_uid=kwargs.get('metric', 'TTFT') + '-p50',
                fingerprint='fp-' + maid, config_id=6, payload=json.dumps(data),
                first_seen=datetime.now(timezone.utc).replace(tzinfo=None),
                status='pending', last_sent_at=None, cancel_streak=0,
                reason='P1仅后台观察，不发送通知' if p1 else '继续观察')


def phone(maid=MAID, *, delivery='ready', active=True, **kwargs):
    data = payload(maid, **kwargs)
    data.pop('_route_maids')
    now = time.time()
    source = 'TTFT-p50:fp-' + maid
    mid = 'om_' + maid
    member = dict(data=data, route_id='rid', group_id=BUSINESS, config_id=6, maid=maid,
                  source=source, source_start=now - 90, message_id=mid, first_p0=now - 45,
                  active_since=now - 45, cards={BUSINESS: dict(maid=maid, message_id=mid)})
    group = dict(delivery=delivery, id='episode-id', members={source: member} if active else {})
    state = dict(version=2, groups={'rid': group}, replies={}, ended={}, next_check=now + 135)
    return {'episode': json.dumps(state)}


class DebugTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        for target in ('requests.sessions.Session.request', 'db.pool._build_pool'):
            guard = stack.enter_context(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        stack.enter_context(patch.multiple(debug.Config, TTFT_DEBUG_ENABLED=True, TTFT_DEBUG_CHAT_ID=CHAT,
                                           TTFT_PHONE_ENABLED=True, TTFT_PHONE_DRY_RUN=False))
        self.pending = stack.enter_context(patch.object(debug, '_load_pending', return_value=[]))
        self.phones = stack.enter_context(patch.object(debug, '_load_phones', return_value=[]))
        self.client = Mock(spec=['send'])
        self.client.send.return_value = 'om_debug'
        self.notifier = debug.DebugNotifier(self.client)

    def test_disabled_or_invalid_chat_never_falls_back_to_business_group(self):
        self.pending.return_value = [pending()]
        self.phones.return_value = [phone(OTHER)]
        for enabled, chat in ((False, CHAT), (True, ''), (True, 'ou_' + 'c' * 32),
                              (True, 'oc_invalid'), (True, CHAT + ',' + BUSINESS)):
            debug.Config.TTFT_DEBUG_ENABLED, debug.Config.TTFT_DEBUG_CHAT_ID = enabled, chat
            self.notifier.scan()
        self.client.send.assert_not_called()

    def test_unnotified_observation_and_p1_each_once_with_only_debug_content(self):
        self.pending.return_value = [pending(), pending(OTHER, p1=True, severity='p1')]
        self.notifier.scan()
        self.notifier.scan()
        self.assertEqual(self.client.send.call_count, 2)
        maids = set()
        for call in self.client.send.call_args_list:
            self.assertEqual(call.args[:3], ('chat_id', CHAT, 'interactive'))
            card = json.loads(call.args[3])
            text = json.dumps(card, ensure_ascii=False)
            self.assertIn('TTFT', text)
            maids.update(m for m in (MAID, OTHER) if m in text)
            for token in ('private-annotation', 'private-integration-key', '<at ', '"tag": "action"'):
                self.assertNotIn(token, text)
            self.assertTrue(call.kwargs['uuid'])
        self.assertEqual(maids, {MAID, OTHER})

    def test_stage_and_target_are_independent_deduplication_dimensions(self):
        self.pending.return_value = [pending()]
        self.notifier.scan()
        self.pending.return_value = []
        self.phones.return_value = [phone()]
        self.notifier.scan()
        self.phones.return_value = [phone()]  # 重读数据库，依然是相同的 MAID
        self.notifier.scan()
        debug.Config.TTFT_DEBUG_CHAT_ID = another = 'oc_' + 'd' * 32
        self.notifier.scan()
        calls = self.client.send.call_args_list
        self.assertEqual([c.args[1] for c in calls], [CHAT, CHAT, another])
        self.assertEqual(len({c.kwargs['uuid'] for c in calls}), 3)
        self.assertNotEqual(calls[0].args[3], calls[1].args[3])
        self.assertTrue(all(MAID in c.args[3] for c in calls))

    def test_skip_non_observation_rows_and_sent_state(self):
        for row in (pending(metric='TPOT'), pending(severity='phone'), pending(status='resolved'),
                    dict(pending(), status='resolved'), dict(pending(), status='sent'),
                    dict(pending(), last_sent_at=datetime.now(timezone.utc)),
                    dict(pending(), cancel_streak=1),
                    dict(pending(observed=False), reason='发送失败，等待重试')):
            with self.subTest(row=row['reason']):
                self.pending.return_value = [row]
                self.notifier.scan()
                self.client.send.assert_not_called()

    def test_skip_inactive_or_attempted_phone_and_direct_calls(self):
        for row in (phone(active=False), phone(severity='phone'), phone(status='resolved'),
                    phone(metric='TPOT'), *(phone(delivery=d) for d in
                                            ('sent', 'unconfirmed', 'rejected', 'simulated'))):
            with self.subTest(episode=row['episode']):
                self.phones.return_value = [row]
                self.notifier.scan()
                self.client.send.assert_not_called()

    def test_malformed_rows_do_not_block_the_next_alert(self):
        self.pending.return_value = [{'payload': '{bad'}, pending()]
        self.phones.return_value = [{'episode': 'null'}, {'episode': 'not-json'}, phone(OTHER)]
        self.notifier.scan()
        self.assertEqual(self.client.send.call_count, 2)

    def test_loaders_fail_independently(self):
        self.pending.side_effect = RuntimeError('pending unavailable')
        self.phones.return_value = [phone()]
        self.notifier.scan()
        self.pending.side_effect = None
        self.pending.return_value = [pending(OTHER)]
        self.phones.side_effect = RuntimeError('phone unavailable')
        self.notifier.scan()
        self.assertEqual(self.client.send.call_count, 2)

    def test_send_failure_does_not_stop_the_next_maid(self):
        self.pending.return_value = [pending(), pending(OTHER)]
        self.client.send.side_effect = [TimeoutError(), 'om_debug']
        self.notifier.scan()
        self.assertEqual(self.client.send.call_count, 2)
        self.assertNotEqual(*[c.kwargs['uuid'] for c in self.client.send.call_args_list])

    def test_phone_disabled_still_shows_unsent_observation(self):
        debug.Config.TTFT_PHONE_ENABLED = False
        self.pending.return_value = [pending()]
        self.phones.return_value = [phone(OTHER)]
        self.notifier.scan()
        self.phones.assert_not_called()
        self.client.send.assert_called_once()
        self.assertIn(MAID, self.client.send.call_args.args[3])

    def test_phone_card_uses_actual_wait_and_displays_short_window(self):
        for q, minutes in ((0.5, 7), (0.95, 7), (0.99, 10), (0.8, 7)):
            rule = Mock(quantile=q, compound=False)
            with self.subTest(q=q), patch.object(debug.ttft_rules, 'catalog_rule', return_value=rule):
                text = debug._card('phone', MAID, payload(), time.time(), '测试')
                self.assertIn(f'普通升级等待 {minutes} 分钟', text)
                self.assertIn('快速升级等待 5 分钟', text)
                self.assertIn('90 秒', text)
        with patch.object(debug.ttft_rules, 'catalog_rule', return_value=Mock(compound=True, quantile=0.99)):
            text = debug._card('phone', MAID, payload(), time.time(), '测试')
            self.assertIn('快速升级等待 5 分钟', text)
            self.assertNotIn('普通升级', text)

    def test_retry_after_60_seconds_reuses_uuid_then_stops(self):
        self.phones.return_value = [phone()]
        self.client.send.side_effect = [TimeoutError(), 'om_debug']
        with patch('utils.bounded_cache.time.time', return_value=1000) as clock:
            self.notifier.scan()
            clock.return_value = 1059
            self.notifier.scan()
            self.client.send.assert_called_once()
            clock.return_value = 1060
            self.notifier.scan()
            self.assertEqual(self.client.send.call_count, 2)
            clock.return_value = 1800
            self.notifier.scan()
        first, retry = self.client.send.call_args_list
        self.assertEqual(first.kwargs['uuid'], retry.kwargs['uuid'])
        self.assertEqual(first.args[:3], ('chat_id', CHAT, 'interactive'))
        self.assertNotIn('private-integration-key', first.args[3])
        self.assertNotIn('private-annotation', first.args[3])
        self.assertNotIn('<at ', first.args[3])

    def test_phone_requires_original_card_and_is_unique_for_each_maid(self):
        row = phone()
        state = json.loads(row['episode'])
        member = next(iter(state['groups']['rid']['members'].values()))
        member['cards']['another'] = dict(maid=OTHER, message_id='om_other')
        member['cards']['duplicate'] = dict(maid=MAID, message_id='om_newer')
        member['cards']['missing'] = dict(maid='3' * 20, message_id='')
        self.phones.return_value = [{'episode': json.dumps(state)}]
        self.notifier.scan()
        self.notifier.scan()
        self.assertEqual(self.client.send.call_count, 2)
        for call in self.client.send.call_args_list:
            self.assertEqual(call.args[:3], ('chat_id', CHAT, 'interactive'))
            self.assertTrue(MAID in call.args[3] or OTHER in call.args[3])
            self.assertNotIn('3' * 20, call.args[3])

    def test_alert_log_context_survives_debug_send_and_retry(self):
        from utils.alert_trace import install_log_context, current_maid
        install_log_context()
        self.pending.return_value = [pending()]
        self.phones.return_value = [phone(OTHER)]
        self.client.send.side_effect = ['om_msg', TimeoutError()]
        with self.assertLogs(debug.logger, level='INFO') as logs:
            self.notifier.scan()
        actual = [(r.maid, r.group_id) for r in logs.records if 'stage=' in r.getMessage()]
        self.assertEqual(actual, [(MAID, CHAT), (OTHER, CHAT)])
        self.assertIsNone(current_maid())

    def test_feishu_deduplication_uuid_is_opt_in(self):
        client = FeishuApiClient('test', 'test', lark_host='https://example.test')
        response = Mock(status_code=200)
        response.json.return_value = {'code': 0, 'data': {'message_id': 'om_debug'}}
        with patch.object(client, '_authorize_tenant_access_token'), patch('requests.post', return_value=response) as post:
            self.assertEqual(client.send('chat_id', CHAT, 'interactive', '{}', uuid='debug-id'), 'om_debug')
            self.assertEqual(post.call_args.kwargs['json']['uuid'], 'debug-id')
            client.send('chat_id', BUSINESS, 'interactive', '{}')
            self.assertNotIn('uuid', post.call_args.kwargs['json'])


if __name__ == '__main__':
    unittest.main()
