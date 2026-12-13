"""只读观察 TTFT 两个等待阶段，独立发送调试卡片，不参与业务状态转换。"""

import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from config.config import Config
from db.pool import db_cursor
from feishu_utils import trend_gate, ttft_rules
from utils.alert_trace import log_context
from utils.bounded_cache import BoundedTTLCache

logger = logging.getLogger(__name__)
_changed = threading.Event()
_CST = timezone(timedelta(hours=8))


def wake():
    if Config.TTFT_DEBUG_ENABLED:
        _changed.set()


def _enabled():
    return Config.TTFT_DEBUG_ENABLED and re.fullmatch(r'oc_[a-f0-9]{32}', Config.TTFT_DEBUG_CHAT_ID)


def _load_pending():
    with db_cursor(dictionary=True) as (_, cursor):
        cursor.execute("SELECT rule_uid,group_id,fingerprint,status,payload,last_sent_at,first_seen,reason,cancel_streak "
                       "FROM alert_trend_state WHERE status='pending' AND last_sent_at IS NULL AND cancel_streak=0")
        return cursor.fetchall()


def _load_phones():
    with db_cursor(dictionary=True) as (_, cursor):
        cursor.execute("SELECT episode FROM alert_ttft_phone_episode "
                       "WHERE JSON_EXTRACT(episode, '$.version')=2 "
                       "AND JSON_TYPE(JSON_EXTRACT(episode, '$.next_check')) IN ('INTEGER','DOUBLE','DECIMAL')")
        return cursor.fetchall()


def _observing(row):
    if (row['status'] != 'pending' or row.get('last_sent_at') or row.get('cancel_streak')
            or '发送失败' in (row.get('reason') or '')):
        return
    data = trend_gate.state_payload(row)
    if not data.get('_trend_observed'):
        return
    maid = (data.get('_route_maids') or {}).get(row['group_id'])
    started = row['first_seen'].replace(tzinfo=timezone.utc).timestamp()
    yield maid, data, started, row.get('reason') or '等待趋势复查'


def _waiting(row):
    episode = row['episode']
    if isinstance(episode, str):
        episode = json.loads(episode)
    for group in episode['groups'].values():
        if group['delivery'] != 'ready':
            continue
        for member in group['members'].values():
            if not member.get('message_id'):
                continue
            for card in (member.get('cards') or {'primary': member}).values():
                if card.get('message_id'):
                    yield card['maid'], member['data'], member['first_p0'], '电话尚未触发，仍需复核实时指标和静默状态。'


def _card(stage, maid, data, started, reason):
    alert = data['alerts'][0]
    labels = alert['labels']
    uid = trend_gate.rule_uid(data)
    observing = stage == 'observation'
    title = '观察中，尚未发业务群' if observing else 'P0 已发业务群，等待电话升级'
    if not observing and Config.TTFT_PHONE_DRY_RUN:
        title += '（模拟模式）'
    begin = datetime.fromtimestamp(started, _CST).strftime('%m-%d %H:%M:%S')
    fields = [labels.get('alertname') or uid, f"模型 {labels['model']}    租户 {labels['tenant']}",
              "端点 " + (labels.get('ep') or '模型聚合'), f"{'开始观察' if observing else '首张 P0'} {begin}（北京时间）"]
    value = (alert.get('values') or {}).get('A')
    if isinstance(value, (int, float)):
        fields.append(f'Grafana 上报值 A = {value:.5g}')
    if not observing:
        rule = ttft_rules.catalog_rule(uid)
        if rule:
            seconds = ttft_rules.POLICIES.get(rule.quantile, ttft_rules.DEFAULT_POLICY)[0]
            wait = '' if rule.compound else f'普通升级等待 {seconds // 60} 分钟，'
            fields.append(f'{wait}快速升级等待 {ttft_rules.FAST_SECONDS // 60} 分钟')
            fields.append(f'拨号前复核原规则和最近 {ttft_rules.RECENT_SECONDS} 秒窗口，连续两次超标才升级。')
    fields.extend([reason[:230], f'规则 {uid}', f'MAID {maid}'])
    return json.dumps({
        'header': {'template': 'blue' if observing else 'orange',
                   'title': {'tag': 'plain_text', 'content': '【TTFT 调试】' + title}},
        'elements': [{'tag': 'div', 'text': {'tag': 'plain_text', 'content': '\n'.join(fields)}}],
    }, ensure_ascii=False)


class DebugNotifier:
    def __init__(self, client):
        self.client = client
        self.sent = BoundedTTLCache(maxsize=10000, ttl=float('inf'))
        self.retry = BoundedTTLCache(maxsize=10000, ttl=60)
        self._first_scan = True

    def _notify(self, stage, maid, data, started, reason):
        chat = Config.TTFT_DEBUG_CHAT_ID
        token = str(uuid.uuid5(uuid.NAMESPACE_URL, f'feishu/ttft-debug/{chat}/{stage}/{maid}'))
        if token in self.sent or token in self.retry:
            return
        with log_context(maid=maid, group_id=chat, fingerprint=data['alerts'][0].get('fingerprint', '-')):
            try:
                content = _card(stage, maid, data, started, reason)
                mid = self.client.send('chat_id', chat, 'interactive', content, uuid=token)
                if not mid:
                    raise ValueError('missing message_id')
                self.sent.set(token, True)
                logger.info('event=ttft_debug.sent stage=%s rule_uid=%s message_id=%s',
                            stage, trend_gate.rule_uid(data), mid)
            except Exception as exc:
                self.retry.set(token, True)
                logger.warning('event=ttft_debug.retry stage=%s error=%s code=%s',
                               stage, type(exc).__name__, getattr(exc, 'code', '-'))

    def scan(self):
        if not _enabled():
            return
        counts = {}
        for stage, load, candidates in (('observation', _load_pending, _observing),
                                         ('phone', _load_phones, _waiting)):
            if stage == 'phone' and not Config.TTFT_PHONE_ENABLED:
                continue
            try:
                rows = load()
            except Exception:
                logger.exception('event=ttft_debug.read_failed stage=%s', stage)
                continue
            counts[stage] = 0
            for row in rows:
                try:
                    for maid, data, started, reason in candidates(row):
                        if not maid or not ttft_rules.matches(data) or data['alerts'][0].get('status') != 'firing':
                            continue
                        counts[stage] += 1
                        self._notify(stage, maid, data, started, reason)
                except Exception:
                    logger.exception('event=ttft_debug.invalid_record stage=%s', stage)
        if self._first_scan:
            logger.info('event=ttft_debug.initial_scan observation=%s phone=%s',
                        counts.get('observation', '-'), counts.get('phone', '-'))
            self._first_scan = False


def start(client):
    if not _enabled():
        if Config.TTFT_DEBUG_ENABLED:
            logger.error('event=ttft_debug.disabled reason=invalid_chat_id')
        return

    def loop():
        chat = Config.TTFT_DEBUG_CHAT_ID
        notifier = DebugNotifier(client)
        logger.info('event=ttft_debug.started chat_id=%s', chat)
        try:
            info = client.get_json(f'/open-apis/im/v1/chats/{chat}/members/is_in_chat')
            logger.info('event=ttft_debug.membership is_in_chat=%s', info['data']['is_in_chat'])
        except Exception as exc:
            # 读群权限和发消息权限可能不同。
            logger.warning('event=ttft_debug.membership_unknown error=%s code=%s',
                           type(exc).__name__, getattr(exc, 'code', '-'))
        while True:
            _changed.clear()
            try:
                notifier.scan()
            except Exception:
                logger.exception('event=ttft_debug.scan_failed')
            _changed.wait(15)
            time.sleep(0.2)  # 合并同批路由请求

    threading.Thread(target=loop, name='ttft-debug', daemon=True).start()
