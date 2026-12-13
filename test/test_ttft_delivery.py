"""TTFT 升级路由与话题回执。拦截数据库及所有外部 HTTP。"""

import json
import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('APP_ID', 'test')
os.environ.setdefault('APP_SECRET', 'test')
os.environ.setdefault('MYSQL_PASSWORD', 'test')
from feishu_utils import FeishuApiClient, ttft_delivery as delivery


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('requests.sessions.Session.request', side_effect=AssertionError('external HTTP')))
        stack.enter_context(patch('db.pool._build_pool', side_effect=AssertionError('external DB')))
        stack.enter_context(patch.multiple(delivery.Config, FLASHCAT_CHANNEL_ID='12', FLASHCAT_SCHEDULE_ID='9',
                                           FLASHCAT_PHONE_INTEGRATION_KEY='default', FLASHCAT_APP_KEY='app'))
        self.cursor = Mock()
        db = stack.enter_context(patch.object(delivery, 'db_cursor'))
        db.return_value.__enter__.return_value = (None, self.cursor)
        self.probe = stack.enter_context(patch.object(delivery.flashcat, 'probe_flashcat_api',
                                                     return_value=(True, '')))
        self.oncall = stack.enter_context(patch.object(delivery.flashcat, 'get_oncall_person_ids',
                                                      return_value=[1, 1, 2, True, None]))
        self.lookup = stack.enter_context(patch.object(delivery.flashcat, 'get_channel_grafana_integration_key',
                                                      return_value='dedicated'))
        self.post = stack.enter_context(patch('requests.post', return_value=Mock(status_code=200)))
        self.post.return_value.json.return_value = {'request_id': 'request', 'data': {'incident_id': 42}}
        self.labels = {'alertname': 'TTFT P50', 'severity': 'p0'}
        self.data = {'alerts': [{'labels': self.labels}], 'groupLabels': self.labels, '_internal': True}
        self.state = {'data': self.data, 'message_id': 'original', 'maid': 'maid', 'config_id': 3,
                      'group_id': 'group', 'delivery': 'sent', 'evidence': '持续异常 5 分钟'}

    def prepare(self, channel=None, schedule=None):
        self.cursor.fetchone.return_value = (channel, schedule)
        route = {'flashcat_channel_id': channel, 'flashcat_schedule_id': schedule}
        self.state['route_id'] = delivery.route_id(self.data, route)
        return delivery.sender(self.state, self.state['evidence'])

    def test_destination_identity_depends_on_actual_recipients(self):
        identity = delivery.route_id(self.data, {})
        self.labels.update(FLASHCAT_CHANNEL_ID=12)
        self.assertEqual(identity, delivery.route_id(self.data, {'group_id': 'other', 'flashcat_schedule_id': '09'}))
        self.assertNotEqual(identity, delivery.route_id(self.data, {'flashcat_schedule_id': '10'}))
        dedicated = delivery.route_id(self.data, {'flashcat_channel_id': '012'})
        self.assertNotEqual(identity, dedicated)
        self.assertEqual(dedicated, delivery.route_id(self.data, {'flashcat_channel_id': 12,
                                                                 'flashcat_schedule_id': '10'}))

    def test_preflight_does_not_post_until_reserved(self):
        self.labels.update(FLASHCAT_CHANNEL_ID='22', flashcat_phone_integration_key='other')
        send = self.prepare(schedule='13')
        self.oncall.assert_called_once_with('app', 13, maid='maid')
        self.post.assert_not_called()
        self.assertEqual(send(), '42')
        self.oncall.assert_called_once()
        self.post.assert_called_once()
        kwargs = self.post.call_args.kwargs
        self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual(kwargs['json']['channel_id'], 22)
        self.assertEqual(kwargs['json']['assigned_to']['person_ids'], [1, 2])
        self.assertIn(self.state['evidence'], kwargs['json']['description'])

    def test_no_slot_if_route_changed_unreachable_or_no_oncall(self):
        self.oncall.return_value = []
        self.assertIsNone(self.prepare())
        self.cursor.fetchone.return_value = ('18', None)
        self.assertIsNone(delivery.sender(self.state, 'evidence'))
        self.probe.return_value = False, 'failed'
        self.assertIsNone(self.prepare(channel='18'))
        self.probe.return_value = True, ''
        self.lookup.return_value = ''
        self.assertIsNone(self.prepare(channel='18'))
        self.post.assert_not_called()

    def test_route_channel_or_label_integration_and_no_internal_keys(self):
        self.labels['flashcat_phone_integration_key'] = 'override'
        for channel, key in ((None, 'override'), ('15', 'dedicated')):
            self.assertTrue(self.prepare(channel)())
            self.assertTrue(self.post.call_args.args[0].endswith('integration_key=' + key))
            self.assertFalse(self.post.call_args.kwargs['allow_redirects'])
            body = self.post.call_args.kwargs['json']
            self.assertNotIn('override', json.dumps(body))
            self.assertNotIn('_internal', body)
            self.assertEqual(body['alerts'][0]['labels']['severity'], 'Critical')
        self.assertEqual(self.labels['severity'], 'p0')
        self.assertEqual(self.labels['flashcat_phone_integration_key'], 'override')
        self.lookup.assert_called_once_with('app', '15', 'maid')
        self.oncall.assert_not_called()

    def test_rejection_or_timeout_never_posts_twice_or_retries_another_channel(self):
        for channel in (None, '16'):
            for timeout in (False, True):
                self.post.reset_mock()
                self.post.return_value.status_code = 429
                self.post.side_effect = requests.Timeout() if timeout else None
                send = self.prepare(channel)
                if timeout:
                    self.assertFalse(send())
                else:
                    with self.assertRaises(delivery.flashcat.PhoneDeliveryRejected):
                        send()
                with self.assertRaisesRegex(RuntimeError, '已经执行'):
                    send()
                self.post.assert_called_once()

    def test_thread_retries_use_same_uuid_and_do_not_fall_back_to_sending(self):
        client = FeishuApiClient('app', 'test')
        self.post.return_value.json.return_value = {'code': 0, 'data': {'message_id': 'reply'}}
        with patch.object(client, '_authorize_tenant_access_token'):
            self.post.side_effect = requests.Timeout()
            with self.assertRaises(requests.Timeout):
                delivery.reply(client, self.state)
            first = self.post.call_args.kwargs
            self.post.side_effect = None
            self.assertEqual(delivery.reply(client, self.state), 'reply')
            self.assertEqual(first, self.post.call_args.kwargs)
            self.assertTrue(first['url'].endswith('/original/reply'))
            self.assertTrue(first['json']['reply_in_thread'])
            self.assertIn('已接收', first['json']['content'])
            self.assertIn(self.state['evidence'], first['json']['content'])
            state = dict(self.state, message_id='another', delivery='unconfirmed')
            delivery.reply(client, state)
            body = self.post.call_args.kwargs['json']
            self.assertNotEqual(first['json']['uuid'], body['uuid'])
            self.assertIn('未确认', body['content'])
            self.assertNotIn('合并', body['content'])
            with self.assertRaisesRegex(ValueError, '合并'):
                delivery.reply(client, dict(state, merged=True))
            self.assertEqual(self.post.call_count, 3)
            delivery.reply(client, dict(self.state, delivery='rejected'))
            self.assertIn('拒绝', self.post.call_args.kwargs['json']['content'])
        self.probe.assert_not_called()


if __name__ == '__main__':
    unittest.main()
