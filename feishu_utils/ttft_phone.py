"""Hy4 正式版 TTFT P99 从已送达的飞书 P0 升级到电话。所有时间戳均为 UTC 秒。"""

import json
import logging
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial

from alerts_format import flashcat_utils as flashcat
from config.config import Config
from db.pool import db_cursor
from feishu_utils import latency_impact, trend_gate

logger = logging.getLogger(__name__)

RULE_UID = 'ag2h88wxmidq8f'
LABELS = {'model': 'Hy4', 'tenant': 'tenant-baowjhsicyf65', 'ep': 'ep-hy4-ccc3de'}
KEY = (RULE_UID, LABELS['tenant'], LABELS['ep'])
GRACE_SECONDS = 300
RECOVERY_SECONDS = 120
CHECK_SECONDS = 30
WINDOW_SECONDS = 120
MIN_REQUESTS = 300
MIN_SLOW = 100
MIN_RATIO = 0.007
SLOW_BUCKET_MS = 100_000

_where = 'WHERE rule_uid=%s AND tenant=%s AND ep=%s'
_select = 'SELECT episode FROM alert_ttft_phone_episode ' + _where


def matches(data):
    if not Config.HY4_TTFT_PHONE_ENABLED or trend_gate.rule_uid(data) != RULE_UID:
        return False
    labels = data['alerts'][0].get('labels') or {}
    return all(labels.get(k) == v for k, v in LABELS.items())


def _timestamp(value):
    if not value or not isinstance(value, str) or value.startswith('0001-'):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


@contextmanager
def _edit():
    """行锁覆盖读改写。首次并发投递也通过同一个唯一键串行化。"""
    with db_cursor() as (conn, cursor):
        cursor.execute('INSERT INTO alert_ttft_phone_episode (rule_uid,tenant,ep,episode) '
                       'VALUES (%s,%s,%s,JSON_OBJECT()) ON DUPLICATE KEY UPDATE rule_uid=VALUES(rule_uid)', KEY)
        cursor.execute(_select + ' FOR UPDATE', KEY)
        stored = json.loads(cursor.fetchone()[0])
        state = dict(stored)
        yield state, cursor
        if state != stored:
            cursor.execute('UPDATE alert_ttft_phone_episode SET episode=%s ' + _where,
                           (json.dumps(state, ensure_ascii=False), *KEY))
        conn.commit()


def record_p0(data, route, maid, message_id, sent_at, *, restoring=False):
    alert = data['alerts'][0]
    started = _timestamp(alert.get('startsAt'))
    if alert.get('status') != 'firing' or started is None or not alert.get('fingerprint'):
        return
    now = sent_at
    with _edit() as (state, _):
        if started <= state.get('last_end', 0) or started < state.get('source_start', 0):
            return  # 重投的旧 firing 不能重新开启已恢复的电话观察。
        recovering = state.get('recovering_at')
        if restoring and 'first_p0' in state and recovering is None:
            return  # 查旧发送记录期间可能已收到更新的 P0。
        gap = 0
        if recovering is not None:
            # Grafana 的分组投递会延迟。优先使用两次状态转换的源时间判断是否真的连续恢复。
            gap = (started - state['source_end'] if state.get('source_end') is not None
                   else now - recovering)
        if 'first_p0' not in state or gap >= RECOVERY_SECONDS:
            last_end = state.get('last_end', 0)
            state.clear()
            state.update(first_p0=now, active_since=now, last_end=last_end, delivery='ready',
                         next_check=now + GRACE_SECONDS)
        elif state['group_id'] != route['group_id']:
            return  # 本轮由首张 P0 所在群的路由负责拨号。
        elif recovering is not None:
            state.pop('recovering_at')
            state.pop('source_end', None)
            state['active_since'] = now
            state['next_check'] = max(state['first_p0'] + GRACE_SECONDS, now)
        if state.get('message_id') != message_id and state['delivery'] == 'sent':
            state['next_check'] = now  # 同轮新卡只同步已升级标记。
        state.update(source_start=started, group_id=route['group_id'], config_id=route['id'],
                     maid=maid, message_id=message_id,
                     data={k: v for k, v in data.items() if not k.startswith('_')})
    logger.info('event=ttft_phone.p0 first_p0=%s message_id=%s', state['first_p0'], message_id)


def restore_p0(data, route, trend_state):
    """升级版本或发卡后写状态中断时，从已确认发送的 P0 恢复计时。"""
    sent_at = trend_state.get('last_sent_at')
    if (not sent_at or trend_state['status'] != 'sent'
            or trend_gate.state_payload(trend_state).get('_trend_last_notification_severity') != 'p0'):
        return
    maid = (data.get('_route_maids') or {}).get(route['group_id'])
    if not maid:
        return
    with db_cursor() as (_, cursor):
        cursor.execute('SELECT a.message_id, p.episode FROM alert_data a LEFT JOIN alert_ttft_phone_episode p '
                       'ON p.rule_uid=%s AND p.tenant=%s AND p.ep=%s WHERE a.id=%s AND a.group_id=%s',
                       (*KEY, maid, route['group_id']))
        row = cursor.fetchone()
    if not row or not row[0]:
        return
    state = json.loads(row[1]) if row[1] else {}
    if 'first_p0' in state and 'recovering_at' not in state:
        return
    started = _timestamp(data['alerts'][0].get('startsAt'))
    if started is not None and started > state.get('last_end', 0):
        # 旧数据仅能证明最近一次成功发送的时间，不能从 Grafana startsAt 推算首卡。
        record_p0(data, route, maid, row[0], sent_at.replace(tzinfo=timezone.utc).timestamp(), restoring=True)


def record_recovery(data, ended_at=None):
    """恢复先暂停。保留结束时间，防止延迟 webhook 或旧 worker 撤销暂停。"""
    now = time.time()
    alert = data['alerts'][0]
    source_end = _timestamp(alert.get('endsAt')) if ended_at is None else None
    ended = ended_at or source_end
    with _edit() as (state, _):
        if ended is None:
            if (_timestamp(alert.get('startsAt')) or 0) < state.get('source_start', 0):
                return
            ended = now
        if ended < state.get('source_start', 0) or ended <= state.get('last_end', 0):
            return
        state['last_end'] = ended
        if 'first_p0' in state and 'recovering_at' not in state:
            state.update(recovering_at=now, source_end=source_end, next_check=None)
            state.pop('data', None)
            logger.info('event=ttft_phone.recovery maid=%s end=%s', state['maid'], ended)


def _impact(now, active_since):
    """读取相隔 30 秒的两个完整快照。重启后也不会拼接过期或复发前的命中。"""
    if now - CHECK_SECONDS - latency_impact.SNAPSHOT_LAG_SECONDS < active_since:
        return None
    selector = ','.join(f'{k}={json.dumps(v)}' for k, v in LABELS.items())
    spec = latency_impact.HistogramSpec(
        0.99, 'magik_model_ttft_ms_bucket', selector, (*LABELS, 'le'), 1000)
    for evaluation in (now - CHECK_SECONDS, now):
        window = latency_impact.read_windows(
            spec, LABELS, evaluation, 1, trend_gate._vm_query, windows=(WINDOW_SECONDS,)
        )[WINDOW_SECONDS]
        if SLOW_BUCKET_MS not in window.counts:
            raise ValueError('TTFT 直方图缺少精确的 100 秒桶')
        slow = window.total - window.counts[SLOW_BUCKET_MS]
        severe = window.total >= MIN_REQUESTS and slow >= MIN_SLOW and slow >= window.total * MIN_RATIO
        logger.info('event=ttft_phone.sample snapshot=%.3f total=%.0f slow=%.0f eligible=%s',
                    evaluation - latency_impact.SNAPSHOT_LAG_SECONDS, window.total, slow, severe)
        if not severe:
            return None
    return f'最近 2 分钟首响超过 100 秒约 {slow:.0f}/{window.total:.0f} 次（{slow / window.total:.2%}），连续两次达到电话线'


def _still_firing(state):
    """通知分组可能延迟 resolved。拨号前仅接受同一实例当前活跃且未被静默的记录。"""
    alert = state['data']['alerts'][0]
    filters = [f'{k}="{v}"' for k, v in LABELS.items()]
    alerts = trend_gate._request_json(
        Config.GRAFANA_API_URL.rstrip('/') + '/api/alertmanager/grafana/api/v2/alerts',
        params={'filter': filters},
        headers={'Authorization': 'Bearer ' + (Config.GRAFANA_API_KEY or Config.GRAFANA_RULES_READ_KEY)})
    for current in alerts:
        status = current.get('status') or {}
        if (current.get('fingerprint') == alert['fingerprint']
                and _timestamp(current.get('startsAt')) == state['source_start']
                and status.get('state') == 'active'
                and not status.get('silencedBy') and not status.get('inhibitedBy')):
            return True
    return False


def _sender(state, evidence):
    """路由查找和网络预检都在占用拨号名额前完成。每次升级只选一个发送接口。"""
    with db_cursor() as (_, cursor):
        cursor.execute('SELECT flashcat_channel_id FROM alert_config WHERE id=%s AND group_id=%s',
                       (state['config_id'], state['group_id']))
        route = cursor.fetchone()
    if not route or not Config.FLASHCAT_APP_KEY:
        return None
    maid = state['maid']
    if not flashcat.probe_flashcat_api(maid)[0]:
        return None
    data = dict(state['data'])
    alert = dict(data['alerts'][0])
    annotations = dict(alert.get('annotations') or {})
    annotations['description'] = (annotations.get('description', '') + '\nTTFT P0 升级电话：' + evidence).strip()
    alert['annotations'] = annotations
    data['alerts'] = [alert]
    if route[0]:
        integration = flashcat.get_channel_grafana_integration_key(Config.FLASHCAT_APP_KEY, route[0], maid)
    else:
        channel, integration = flashcat.phone_destination(
            data, Config.FLASHCAT_CHANNEL_ID, Config.FLASHCAT_PHONE_INTEGRATION_KEY)
        if channel:
            return partial(flashcat.create_phone_incident, data, Config.FLASHCAT_APP_KEY, channel,
                           maid=maid, report_rejection=True)
    if integration:
        return partial(flashcat.send_phone_alert, data, integration, maid=maid, report_rejection=True)
    return None


def _sync_card(feishu_client, state, cursor):
    """与恢复登记共用行锁，卡片重试只做 PATCH。"""
    message_id = state['message_id']
    message = feishu_client.get_message(message_id)
    content = (message or {}).get('body', {}).get('content')
    card = json.loads(content) if isinstance(content, str) else content
    if not card:
        raise ValueError('飞书原卡片不可读')
    title = card['header']['title']['content']
    if title.startswith('✅ 已恢复'):
        return
    accepted = state['delivery'] == 'sent'
    note = ('📞 电话升级已由 Flashcat 接收' if accepted else '📞 电话升级结果待核对，请检查 Flashcat 回执')
    note += '。' + state['evidence']
    if accepted:
        card['header']['title']['content'] = title.removesuffix('[P0]').removesuffix('[Phone]').rstrip() + '  [Phone]'
    element = {'tag': 'div', 'text': {'tag': 'lark_md', 'content': note}}
    elements = [e for e in card['elements']
                if not e.get('text', {}).get('content', '').startswith(('📞 电话升级已由', '📞 电话升级结果待核对'))]
    changed = card['elements'] != [element, *elements] or card['header']['title']['content'] != title
    card['elements'] = [element, *elements]
    content = json.dumps(card, ensure_ascii=False)
    if changed:
        feishu_client.patch_message(message_id, content)
    cursor.execute('UPDATE alert_data SET card_content=%s WHERE id=%s AND message_id=%s',
                   (content, state['maid'], message_id))


def run_due(feishu_client):
    if not Config.HY4_TTFT_PHONE_ENABLED:
        return
    now = time.time()
    with db_cursor() as (_, cursor):
        cursor.execute(_select, KEY)
        row = cursor.fetchone()
    if not row or (json.loads(row[0]).get('next_check') or float('inf')) > now:
        return
    with _edit() as (state, cursor):
        if (state.get('next_check') or float('inf')) > now:
            return
        state['next_check'] = now + CHECK_SECONDS
        if state['delivery'] != 'ready':
            try:
                _sync_card(feishu_client, state, cursor)
                state['next_check'] = None
            except Exception:
                logger.exception('event=ttft_phone.card_retry message_id=%s', state['message_id'])
            return
        candidate = dict(state)

    evidence = _impact(now, candidate['active_since'])
    if not evidence:
        return
    send = _sender(candidate, evidence)
    if not send:
        logger.error('event=ttft_phone.route_unavailable maid=%s', candidate['maid'])
        return
    if not _still_firing(candidate):
        return
    with _edit() as (state, _):
        if (time.time() - now >= CHECK_SECONDS or 'recovering_at' in state or state.get('delivery') != 'ready'
                or any(state.get(k) != candidate[k] for k in ('first_p0', 'active_since', 'message_id', 'next_check'))):
            return
        # 先持久化再 POST。请求超时或进程退出时不能断言对端未拨号。
        state.update(delivery='unconfirmed', evidence=evidence, next_check=time.time() + 60)
    try:
        receipt = send()
        outcome = 'sent' if receipt else 'unconfirmed'
    except flashcat.PhoneDeliveryRejected as exc:
        logger.warning('event=ttft_phone.rejected maid=%s reason=%s', candidate['maid'], exc)
        receipt, outcome = None, 'ready'
    except Exception:
        logger.exception('event=ttft_phone.unknown_receipt maid=%s', candidate['maid'])
        receipt, outcome = None, 'unconfirmed'
    with _edit() as (state, cursor):
        if state.get('first_p0') != candidate['first_p0']:
            return
        state['delivery'] = outcome
        if isinstance(receipt, str) and receipt:
            cursor.execute('UPDATE alert_data SET incident_id=%s WHERE id=%s', (receipt, candidate['maid']))
        if 'recovering_at' not in state:
            state['next_check'] = time.time() + (CHECK_SECONDS if outcome == 'ready' else 0)
    logger.log(logging.INFO if outcome == 'sent' else logging.ERROR,
               'event=ttft_phone.delivery maid=%s result=%s evidence=%s', candidate['maid'], outcome, evidence)
