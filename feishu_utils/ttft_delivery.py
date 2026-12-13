"""TTFT 电话投递和原卡片话题回执。电话调用名额由外层 MySQL 事务管理。"""

import hashlib
import json
import logging
import threading
import uuid
from functools import partial

from alerts_format import flashcat_utils as flashcat
from config.config import Config
from db.pool import db_cursor

logger = logging.getLogger(__name__)


def _numeric_id(value):
    digits = str(value).strip()
    return digits.lstrip('0') if digits.isascii() and digits.isdigit() else ''


def _destination(data, route):
    """与普通电话路由一致，专属空间优先。只有直接指派受路由排班影响。"""
    dedicated = route.get('flashcat_channel_id')
    if dedicated:
        return 'dedicated', _numeric_id(dedicated), ''
    channel, key = flashcat.phone_destination(
        data, Config.FLASHCAT_CHANNEL_ID, Config.FLASHCAT_PHONE_INTEGRATION_KEY)
    if channel:
        schedule = route.get('flashcat_schedule_id') or Config.FLASHCAT_SCHEDULE_ID
        return 'direct', _numeric_id(channel), _numeric_id(schedule)
    return 'integration', (key or '').strip(), ''


def route_id(data, route):
    """按实际电话路由合并，不计飞书群或 MAID。只保存摘要，避免暴露集成密钥。"""
    return hashlib.sha256(json.dumps(_destination(data, route)).encode()).hexdigest()


def sender(state, evidence):
    """先复核配置、可达性和接收方。调用方须在持久化占位成功后再执行返回的函数。"""
    maid, data = state['maid'], state['data']
    with db_cursor() as (_, cursor):
        cursor.execute('SELECT flashcat_channel_id, flashcat_schedule_id FROM alert_config '
                       'WHERE id=%s AND group_id=%s', (state['config_id'], state['group_id']))
        row = cursor.fetchone()
    if not row:
        return None
    route = {'flashcat_channel_id': row[0], 'flashcat_schedule_id': row[1]}
    if route_id(data, route) != state['route_id']:
        logger.warning('event=ttft_phone.route_changed maid=%s', maid)
        return None
    mode, target, schedule = _destination(data, route)
    app_key = Config.FLASHCAT_APP_KEY
    if not target or not app_key or not flashcat.probe_flashcat_api(maid)[0]:
        return None

    # 只发送已复核的告警实例，去掉内部标记与路由密钥。
    payload = {k: v for k, v in data.items() if not k.startswith('_')}
    alert = dict(data['alerts'][0])
    payload['alerts'] = [alert]
    for obj, key in ((alert, 'labels'), (payload, 'commonLabels'), (payload, 'groupLabels')):
        if obj.get(key):
            obj[key] = {k: v for k, v in obj[key].items()
                        if k not in ('flashcat_phone_integration_key', 'FLASHCAT_CHANNEL_ID')}
    annotations = dict(alert.get('annotations') or {})
    description = annotations.get('description') or annotations.get('summary') or ''
    annotations['description'] = f'{description}\nTTFT P0 电话升级，{evidence}'.strip()
    alert['annotations'] = annotations

    if mode == 'direct':
        assignees = flashcat.phone_assignees(app_key, schedule, maid) if schedule else []
        if not assignees:
            logger.warning('event=ttft_phone.no_assignees maid=%s', maid)
            return None
        post = partial(flashcat.create_phone_incident, payload, app_key, target, maid=maid,
                       preflight_assignees=assignees, report_rejection=True)
    else:
        if mode == 'dedicated':
            target = flashcat.get_channel_grafana_integration_key(app_key, target, maid)
            if not target:
                return None
        post = partial(flashcat.send_phone_alert, payload, target, maid=maid, report_rejection=True)

    attempted = threading.Lock()

    def send_once():
        if not attempted.acquire(blocking=False):
            raise RuntimeError('本次 TTFT 电话请求已经执行')
        # 两个接口都禁用重定向，不做请求重试或接口回退。
        return post()

    return send_once


_RESULTS = {
    'sent': ('red', '📞 告警已升级', 'Flashcat 已接收电话告警。'),
    'rejected': ('orange', '⚠️ 电话升级被拒绝', 'Flashcat 已拒绝电话请求，请人工核对。'),
    'unconfirmed': ('orange', '⚠️ 电话升级未确认', '请人工核对 Flashcat 投递结果。'),
}


def reply(feishu_client, state, *, merged=False):
    """话题重试只调用飞书，始终使用原 P0 消息 ID 和相同的去重 UUID。"""
    message_id = state['message_id']
    color, title, result = _RESULTS[state['delivery']]
    lines = ['本条告警已合并至同一故障。'] if merged else []
    if not merged:
        alerts = (state.get('data') or {}).get('alerts') or []
        if alerts:
            labels = alerts[0].get('labels') or {}
            name = labels.get('alertname')
            if name:
                lines.append(name)
            scope = ' · '.join(labels[k] for k in ('model', 'ep') if labels.get(k))
            if scope:
                lines.append(scope)
        lines.append(state['evidence'])
    lines.extend([result, '本轮故障恢复前不再重复拨号。', f"MAID {state['maid']}"])
    card = {
        'header': {'template': color, 'title': {'tag': 'plain_text', 'content': title}},
        'elements': [{'tag': 'div', 'text': {'tag': 'plain_text', 'content': '\n'.join(lines)}}],
    }
    reply_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f'feishu/ttft-phone/{message_id}'))
    receipt = feishu_client.reply_message(message_id, 'interactive', json.dumps(card, ensure_ascii=False),
                                          reply_in_thread=True, uuid=reply_uuid)
    reply_id = ((receipt or {}).get('data') or {}).get('message_id')
    if not isinstance(reply_id, str) or not reply_id:
        raise ValueError('飞书升级话题回执缺少消息 ID')
    return reply_id
