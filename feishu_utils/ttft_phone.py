"""TTFT P0 按实例计时，按租户、模型、端点和电话路由共享一次投递。时间为 UTC 秒。"""

import copy
import hashlib
import json
import logging
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from alerts_format.flashcat_utils import PhoneDeliveryRejected
from config.config import Config
from db.pool import db_cursor
from feishu_utils import trend_gate, ttft_delivery, ttft_rules
from utils.alert_trace import log_context

logger = logging.getLogger(__name__)
RECOVERY_SECONDS = 120
CHECK_SECONDS = ttft_rules.CHECK_SECONDS
_LEGACY = ('ag2h88wxmidq8f', 'tenant-baowjhsicyf65', 'ep-hy4-ccc3de')
_WHERE = ' WHERE rule_uid=%s AND tenant=%s AND ep=%s'
_SELECT = 'SELECT episode FROM alert_ttft_phone_episode' + _WHERE


def matches(data):
    return Config.TTFT_PHONE_ENABLED and ttft_rules.matches(data)


def _timestamp(value):
    if not isinstance(value, str) or value.startswith('0001-'):
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _scope(data):
    # 复用现有主键。一个模型范围一行，行内按真实电话路由分组，恢复时无需再查旧路由。
    labels = data['alerts'][0]['labels']
    model, tenant, ep = labels['model'], labels['tenant'], labels.get('ep') or '__all__'
    if (model, tenant, ep) == ('Hy4', *_LEGACY[1:]):
        return _LEGACY
    digest = hashlib.sha256(json.dumps([model, tenant, ep]).encode()).hexdigest()
    return ('v2:' + digest[:61], tenant, ep)


def _source(data):
    return trend_gate.rule_uid(data) + ':' + data['alerts'][0]['fingerprint']


def _member(data, route, maid, message_id, sent_at):
    return dict(data={k: v for k, v in data.items() if not k.startswith('_')},
                cards={route['group_id']: dict(maid=maid, message_id=message_id)},
                group_id=route['group_id'], config_id=route['id'], maid=maid, message_id=message_id,
                route_id=ttft_delivery.route_id(data, route), first_p0=sent_at, active_since=sent_at,
                source=_source(data), source_start=_timestamp(data['alerts'][0].get('startsAt')))


def _new_group():
    return dict(id=uuid.uuid4().hex, delivery='ready', members={})


def _member_context(member):
    """持久化的电话成员已去除 _route_maids，直接恢复原卡片的日志身份。"""
    return log_context(maid=member['maid'], group_id=member['group_id'],
                       fingerprint=member['data']['alerts'][0]['fingerprint'])


def _maids(group):
    return ','.join(sorted({card['maid'] for member in group['members'].values()
                            for card in member['cards'].values()}))


def _upgrade(old, cursor):
    """原位置承接 Hy4 的运行中计时和已拨标记，防止版本切换重拨。"""
    state = dict(version=2, groups={}, ended={}, replies={}, next_check=None)
    if not old:
        return state
    if 'data' not in old:
        state['legacy_end'] = old.get('last_end', 0)
        state['legacy_attempted'] = old.get('delivery') in ('sent', 'unconfirmed')
        return state
    cursor.execute('SELECT flashcat_channel_id,flashcat_schedule_id FROM alert_config WHERE id=%s',
                   (old['config_id'],))
    row = cursor.fetchone() or (None, None)
    route = dict(id=old['config_id'], group_id=old['group_id'],
                 flashcat_channel_id=row[0], flashcat_schedule_id=row[1])
    member = _member(old['data'], route, old['maid'], old['message_id'], old['first_p0'])
    member['active_since'] = old['active_since']
    group = _new_group()
    group['members'][member['source']] = member
    group.update(delivery=old['delivery'], evidence=old.get('evidence', '原 Hy4 告警已执行电话升级'))
    state['groups'][member['route_id']] = group
    state['next_check'] = 0
    return state


@contextmanager
def _edit(key):
    # 所有外部请求均在事务外完成。
    with db_cursor() as (conn, cursor):
        cursor.execute('INSERT INTO alert_ttft_phone_episode (rule_uid,tenant,ep,episode) '
                       'VALUES (%s,%s,%s,JSON_OBJECT()) ON DUPLICATE KEY UPDATE rule_uid=VALUES(rule_uid)', key)
        cursor.execute(_SELECT + ' FOR UPDATE', key)
        old = json.loads(cursor.fetchone()[0])
        state = copy.deepcopy(old) if old.get('version') == 2 else _upgrade(old, cursor)
        yield state, cursor
        if state != old:
            cursor.execute('UPDATE alert_ttft_phone_episode SET episode=%s' + _WHERE,
                           (json.dumps(state, ensure_ascii=False), *key))
        conn.commit()


def _schedule(state, when):
    if state['next_check'] is None or when < state['next_check']:
        state['next_check'] = when


def _queue(state, group, member, when):
    # 触发卡回复话题，其余只更新原卡。沿用已有队列，让旧版积压的合并通知也走更新。
    mid = member['message_id']
    state['replies'][mid] = dict(message_id=mid, maid=member['maid'], episode=group['id'],
                                 group_id=member['group_id'], fingerprint=member['data']['alerts'][0]['fingerprint'],
                                 delivery=group['delivery'], evidence=group['evidence'],
                                 merged=mid != group.get('trigger'), due=when,
                                 data={'alerts': [{'labels': {'alertname': member['data']['alerts'][0]['labels'].get('alertname')}}]})
    _schedule(state, when)


def record_p0(data, route, maid, message_id, sent_at, *, restoring=False):
    alert = data['alerts'][0]
    started = _timestamp(alert.get('startsAt'))
    if (not matches(data) or alert.get('status') != 'firing' or started is None
            or not message_id or not maid or not alert.get('fingerprint')):
        return
    member = _member(data, route, maid, message_id, sent_at)
    rid, source = member['route_id'], member['source']
    with _member_context(member), _edit(_scope(data)) as (state, _):
        if started <= state['ended'].get(source, state.get('legacy_end', 0)):
            return
        group = state['groups'].get(rid)
        if group and not group['members'] and started - group['ended_at'] >= RECOVERY_SECONDS:
            logger.info('event=ttft_phone.closed episode=%s', group['id'])
            group = None
        if not group:
            group = state['groups'][rid] = _new_group()
            if state.get('legacy_attempted') and started - state['legacy_end'] < RECOVERY_SECONDS:
                group.update(delivery='unconfirmed', evidence='上一轮 Hy4 已调用，请核对回执')
        prior = group['members'].get(source)
        if prior:
            if started < prior['source_start'] or (restoring and started == prior['source_start']
                                                   and route['group_id'] in prior['cards']):
                return
            if started == prior['source_start']:
                if prior['cards'].get(route['group_id'], {}).get('message_id') == message_id:
                    return
                member['cards'] = {**prior['cards'], **member['cards']}
                member.update(first_p0=min(prior['first_p0'], sent_at), active_since=prior['active_since'])
                if prior['group_id'] != route['group_id']:
                    prior['cards'] = member['cards']
                    prior['first_p0'] = member['first_p0']
                    if group['delivery'] not in ('ready', 'simulated'):
                        _queue(state, group, member, max(time.time(), group.get('reply_after', 0)))
                    logger.info('event=ttft_phone.merge maid=%s episode=%s rule_uid=%s first_p0=%s',
                                maid, group['id'], trend_gate.rule_uid(data), prior['first_p0'])
                    return
        elif group.get('first'):
            # 复发时 Grafana 指纹可能改变。只沿用同一规则在防抖期内的首次发送时间。
            prior = group['first'].get(trend_gate.rule_uid(data))
            if prior and 0 <= started - prior['ended'] < RECOVERY_SECONDS:
                member['first_p0'] = prior['first_p0']
        group['members'][source] = member
        group.pop('ended_at', None)
        if group['delivery'] not in ('ready', 'simulated'):
            _queue(state, group, member, max(time.time(), group.get('reply_after', 0)))
        _schedule(state, max(member['first_p0'] + ttft_rules.FAST_SECONDS, sent_at))
        logger.info('event=ttft_phone.%s maid=%s episode=%s rule_uid=%s first_p0=%s',
                    'merge' if len(group['members']) > 1 else 'register', maid, group['id'],
                    trend_gate.rule_uid(data), member['first_p0'])


def restore_p0(data, route, trend_state):
    sent_at = trend_state.get('last_sent_at')
    grade = trend_gate.state_payload(trend_state).get('_trend_last_notification_severity')
    if grade == 'original':
        grade = data['alerts'][0]['labels'].get('severity')
    if not sent_at or trend_state['status'] != 'sent' or grade != 'p0':
        return
    maid = (data.get('_route_maids') or {}).get(route['group_id'])
    if not maid:
        return
    with db_cursor() as (_, cursor):
        cursor.execute(_SELECT, _scope(data))
        row = cursor.fetchone()
        if row:
            state = json.loads(row[0])
            rid = ttft_delivery.route_id(data, route)
            existing = state.get('groups', {}).get(rid, {}).get('members', {}).get(_source(data), {})
            if route['group_id'] in existing.get('cards', {}):
                return
        cursor.execute('SELECT message_id FROM alert_data WHERE id=%s AND group_id=%s', (maid, route['group_id']))
        row = cursor.fetchone()
    if row and row[0]:
        record_p0(data, route, maid, row[0], sent_at.replace(tzinfo=timezone.utc).timestamp(), restoring=True)


def record_recovery(data, ended_at=None):
    alert = data['alerts'][0]
    if not alert.get('fingerprint'):
        return
    started = _timestamp(alert.get('startsAt'))
    ended = ended_at or _timestamp(alert.get('endsAt')) or time.time()
    source = _source(data)
    with _edit(_scope(data)) as (state, _):
        if ended <= state['ended'].get(source, 0):
            return
        for group in state['groups'].values():
            member = group['members'].get(source)
            if not member:
                continue
            if (started is None or started < member['source_start'] or ended < member['source_start']):
                return
        state['ended'][source] = ended
        for group in state['groups'].values():
            member = group['members'].pop(source, None)
            if not member:
                continue
            group.setdefault('first', {})[trend_gate.rule_uid(data)] = dict(first_p0=member['first_p0'], ended=ended)
            group['last_end'] = max(ended, group.get('last_end', 0))
            if not group['members']:
                group['ended_at'] = group['last_end']
            for group_id, card in member['cards'].items():
                with log_context(maid=card['maid'], group_id=group_id, fingerprint=alert['fingerprint']):
                    logger.info('event=ttft_phone.recovery maid=%s episode=%s remaining=%d',
                                card['maid'], group['id'], len(group['members']))
        if not state['replies'] and not any(g['members'] for g in state['groups'].values()):
            state['next_check'] = None


def _still_firing(member):
    alert = member['data']['alerts'][0]
    filters = [f'{k}={json.dumps(v, ensure_ascii=False)}' for k, v in alert['labels'].items()
               if k in ('model', 'tenant', 'ep')]
    alerts = trend_gate._request_json(
        Config.GRAFANA_API_URL.rstrip('/') + '/api/alertmanager/grafana/api/v2/alerts',
        params={'filter': filters},
        headers={'Authorization': 'Bearer ' + (Config.GRAFANA_API_KEY or Config.GRAFANA_RULES_READ_KEY)})
    for current in alerts:
        status = current.get('status') or {}
        if (current.get('fingerprint') == alert['fingerprint']
                and _timestamp(current.get('startsAt')) == member['source_start']
                and status.get('state') == 'active'
                and not status.get('silencedBy') and not status.get('inhibitedBy')):
            return True
    return False


def _dispatch(key, group, member, decision, now):
    rid, mid, maid = member['route_id'], member['message_id'], member['maid']
    dry = Config.TTFT_PHONE_DRY_RUN
    if not dry:
        send = ttft_delivery.sender(member, decision.evidence)
        if not send:
            logger.error('event=ttft_phone.route_unavailable maid=%s episode=%s', maid, group['id'])
            return False
    if not _still_firing(member):
        logger.info('event=ttft_phone.skip maid=%s episode=%s reason=inactive_or_suppressed', maid, group['id'])
        return False
    with _edit(key) as (state, _):
        current = state['groups'].get(rid)
        if (not current or current['id'] != group['id'] or current['delivery'] != 'ready'
                or current['members'].get(member['source']) != member or time.time() - now >= CHECK_SECONDS):
            logger.info('event=ttft_phone.skip maid=%s episode=%s reason=stale_candidate', maid, group['id'])
            return False
        maids = _maids(current)
        if dry:
            current['delivery'] = 'simulated'
            logger.info('event=ttft_phone.dry_run maid=%s episode=%s reason=%s related_maids=%s',
                        maid, group['id'], decision.reason, maids)
            return True
        # 单次调用：占位提交后绝不回到 ready。即使进程在 POST 前后退出，也只补发未确认的话题。
        current.update(delivery='unconfirmed', trigger=mid, evidence=decision.evidence, reply_after=time.time() + 60)
        for other in current['members'].values():
            for group_id, card in other['cards'].items():
                _queue(state, current, {**other, **card, 'group_id': group_id}, current['reply_after'])
    logger.info('event=ttft_phone.dispatch maid=%s episode=%s reason=%s related_maids=%s',
                maid, group['id'], decision.reason, maids)
    receipt = None
    try:
        receipt = send()
        outcome = 'sent' if receipt else 'unconfirmed'
    except PhoneDeliveryRejected:
        outcome = 'rejected'
    except Exception:
        logger.exception('event=ttft_phone.unknown_receipt maid=%s episode=%s', maid, group['id'])
        outcome = 'unconfirmed'
    with _edit(key) as (state, cursor):
        current = state['groups'][rid]
        if current['id'] == group['id']:
            current.update(delivery=outcome, reply_after=0)
        for item in state['replies'].values():
            if item['episode'] == group['id']:
                item.update(delivery=outcome, due=0)
        if isinstance(receipt, str) and receipt:
            cursor.execute('UPDATE alert_data SET incident_id=%s WHERE id=%s', (receipt, maid))
        _schedule(state, time.time())
    logger.log(logging.INFO if outcome == 'sent' else logging.ERROR,
               'event=ttft_phone.delivery maid=%s episode=%s result=%s related_maids=%s evidence=%s',
               maid, group['id'], outcome, maids, decision.evidence)
    return True


def _replies(key, client):
    with _edit(key) as (state, _):
        now = time.time()
        if not state['replies']:
            return
        active = {(g['id'], c['message_id']) for g in state['groups'].values()
                  for m in g['members'].values() for c in m['cards'].values()}
        for mid, item in list(state['replies'].items()):
            if item['merged'] and (item['episode'], mid) not in active:
                # 已恢复或已被新卡取代，不再标注。主卡话题回执仍允许独立重试。
                del state['replies'][mid]
        pending = [copy.deepcopy(r) for r in state['replies'].values() if r['due'] <= now]
        for item in pending:
            state['replies'][item['message_id']]['due'] = now + 60
        for item in state['replies'].values():
            _schedule(state, item['due'])
    for item in sorted(pending, key=lambda r: r['merged']):
        # 兼容上线前已经在等待话题回执、只有 MAID 的记录。
        with log_context(maid=item['maid'], group_id=item.get('group_id', '-'),
                         fingerprint=item.get('fingerprint', '-')):
            try:
                if item['merged']:
                    result = ttft_delivery.patch_merged_card(client, item)
                    logger.info('event=ttft_phone.merge_card maid=%s episode=%s message_id=%s result=%s',
                                item['maid'], item['episode'], item['message_id'], result)
                else:
                    reply = ttft_delivery.reply(client, item)
                    logger.info('event=ttft_phone.thread_reply maid=%s episode=%s reply=%s',
                                item['maid'], item['episode'], reply)
                with _edit(key) as (state, _):
                    state['replies'].pop(item['message_id'], None)
            except Exception:
                logger.exception('event=ttft_phone.%s maid=%s episode=%s message_id=%s',
                                 'merge_card_retry' if item['merged'] else 'thread_retry',
                                 item['maid'], item['episode'], item['message_id'])


def _process(key, client):
    with _edit(key) as (state, _):
        now = time.time()
        if state['next_check'] is None or state['next_check'] > now:
            return
        groups = copy.deepcopy(state['groups'])
        state['next_check'] = now + CHECK_SECONDS if any(g['members'] for g in groups.values()) else None
        for group in groups.values():
            if group['delivery'] == 'ready':
                for member in group['members'].values():
                    for delay in {ttft_rules.FAST_SECONDS, *(p[0] for p in ttft_rules.POLICIES.values())}:
                        deadline = member['first_p0'] + delay
                        if deadline > now:
                            _schedule(state, deadline)
        if state['replies']:
            _schedule(state, now + 60)
    for group in groups.values():
        for member in sorted(group['members'].values(), key=lambda m: m['first_p0']):
            with _member_context(member):
                try:
                    data = member['data']
                    now = time.time()
                    if group['delivery'] != 'ready':
                        if ttft_rules.confirmed_normal(data):
                            record_recovery(data, ended_at=now)
                        continue
                    decision = ttft_rules.evaluate(data, member['first_p0'], now, member['active_since'])
                    logger.info('event=ttft_phone.evaluate maid=%s episode=%s rule_uid=%s elapsed=%d reason=%s',
                                member['maid'], group['id'], trend_gate.rule_uid(data),
                                now - member['first_p0'], decision.reason)
                    if decision.recovered:
                        record_recovery(data, ended_at=now)
                    elif decision.eligible and _dispatch(key, group, member, decision, now):
                        break
                except Exception:
                    logger.exception('event=ttft_phone.recheck_failed maid=%s episode=%s', member['maid'], group['id'])
    _replies(key, client)


def run_due(feishu_client):
    if not Config.TTFT_PHONE_ENABLED:
        return
    ttft_rules.refresh_catalog()
    with db_cursor() as (_, cursor):
        cursor.execute("SELECT rule_uid,tenant,ep FROM alert_ttft_phone_episode "
                       "WHERE CAST(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(episode, '$.next_check')), 'null') "
                       "AS DECIMAL(20,3)) <= %s", (time.time(),))
        keys = cursor.fetchall()
    for key in keys:
        try:
            _process(key, feishu_client)
        except Exception:
            logger.exception('event=ttft_phone.scope_failed scope=%s', key[0])
