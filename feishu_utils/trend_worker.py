"""持久化趋势告警的周期复查。当前部署为单副本，进程重启后从数据库恢复待观察记录。"""

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from config.constants import (
    TREND_CHECK_SECONDS, TREND_SENT_CHECK_SECONDS,
    TREND_LOG_RETENTION_DAYS, TREND_LOG_CLEANUP_SECONDS,
)
from db.pool import db_cursor
from feishu_utils import trend_gate, trend_digest, ttft_phone, ttft_debug
from utils.alert_trace import route_context, set_maid

logger = logging.getLogger(__name__)
_last_log_cleanup_at = None


def cleanup_decision_logs():
    """复用复查线程每小时清理一次；失败也限频，避免每轮重试拖慢告警。"""
    global _last_log_cleanup_at
    now = time.monotonic()
    if _last_log_cleanup_at is not None and now - _last_log_cleanup_at < TREND_LOG_CLEANUP_SECONDS:
        return
    _last_log_cleanup_at = now
    if TREND_LOG_RETENTION_DAYS < 1:
        logger.error('趋势日志保留天数无效，跳过清理: days=%s', TREND_LOG_RETENTION_DAYS)
        return
    try:
        with db_cursor() as (conn, cursor):
            cursor.execute(
                'DELETE FROM alert_trend_decision_log '
                'WHERE created_at < UTC_TIMESTAMP() - INTERVAL %s DAY',
                (TREND_LOG_RETENTION_DAYS,),
            )
            conn.commit()
            logger.info('趋势决策日志清理完成: retention_days=%s rows=%s',
                        TREND_LOG_RETENTION_DAYS, cursor.rowcount)
    except Exception:
        logger.exception('趋势决策日志清理失败')


def run_pending_once(feishu_client):
    if not trend_gate.trends_enabled():
        return
    rows = trend_gate.due_active()
    # 留出普通 resolved webhook 和恢复卡片更新的时间，再核对长期已通知的记录。
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=trend_gate.TREND_DEDUP_SECONDS)
    old_sent = {row['rule_uid'] for row in rows if row.get('status') == 'sent'
                and row.get('last_sent_at')
                and row['last_sent_at'].replace(tzinfo=timezone.utc) < cutoff}
    normal = trend_gate.normal_rule_evaluations(old_sent)
    for row in rows:
        key = (row['rule_uid'], row['group_id'], row['fingerprint'])
        payload = row.get('payload') or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                # 仅建立错误日志上下文；实际处理仍读取原值并报错、安排重试。
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if not payload:
            payload = {'alerts': [{'fingerprint': key[2]}]}
        with route_context(payload, key[1]):
            try:
                with trend_gate.lock_for(key):
                    normal_at = normal.get(key[0])
                    if normal_at:
                        normal_at = min(normal_at, cutoff)
                    _process_pending_row(key, feishu_client, normal_at)
            except Exception:
                logger.exception("待观察告警复查失败: %s", key)
                try:
                    trend_gate.schedule_next(key, '复查异常，等待重试')
                except Exception:
                    logger.exception("更新待观察告警重试时间失败: %s", key)
    # 无新策略时不产生额外群消息，保持旧试点的发送行为。
    if trend_gate.enabled_policies() or trend_gate.global_policy():
        trend_digest.update_digests(feishu_client)
        cleanup_decision_logs()


def _process_pending_row(key, feishu_client, normal_at=None):
    # 与 HTTP 线程共用实例锁，避免恢复通知和待观察发送交错。
    current = trend_gate.get_state(key)
    if not current or current['status'] not in ('pending', 'sent'):
        return
    data = json.loads(current['payload']) if isinstance(current['payload'], str) else current['payload']
    maid = trend_gate.state_maid(current, key[1])
    if maid:
        data.setdefault('_route_maids', {})[key[1]] = maid
        # 外层负责异常与重试日志，也要沿用旧卡片的 MAID。
        set_maid(maid)
    with route_context(data, key[1]):
        logger.info('event=trend.recheck rule_uid=%s state=%s cancel_streak=%s',
                    key[0], current['status'], current.get('cancel_streak', 0))
        # 在实例锁内重新比较时间，旧评估不能关闭并发 webhook 刚发送的新一轮。
        if (normal_at and current['status'] == 'sent' and current.get('last_sent_at')
                and normal_at > current['last_sent_at'].replace(tzinfo=timezone.utc)):
            reason = 'Grafana规则及实例已恢复正常，停止已通知记录的后台复查'
            if ttft_phone.matches(data):
                ttft_phone.record_recovery(data, ended_at=normal_at.timestamp())
            trend_gate.mark_resolved(key, reason)
            trend_gate.log_decision(key, trend_gate.Decision('cancel', None, reason))
            return
        _process_pending_state(key, feishu_client, current, data)


def _process_pending_state(key, feishu_client, current, data):
    from feishu_utils.alert_handler import _process_single_alert_config
    from alerts_format.alert_json_format import extract_alertname

    with db_cursor(dictionary=True) as (conn, cursor):
        cursor.execute('SELECT * FROM alert_config WHERE id=%s', (current['config_id'],))
        config_row = cursor.fetchone()
    if config_row and ttft_phone.matches(data):
        try:
            ttft_phone.restore_p0(data, config_row, current)
        except Exception:
            logger.exception('event=ttft_phone.restore_failed rule_uid=%s', key[0])
    policy = trend_gate.policy_for_route(config_row, data) if config_row else None
    try:
        if (config_row and (config_row.get('trend_policy') is not None
                            or trend_gate.Config.TREND_GATE_MODE != 'legacy')
                and policy is None):
            decision = trend_gate.Decision('send', None, '路由趋势策略未启用，按原流程发送')
        else:
            decision = trend_gate.decide(
                data, current['first_seen'].replace(tzinfo=timezone.utc).timestamp(), policy
            )
    except trend_gate.RuleDeletedError:
        reason = 'Grafana规则已删除，停止后台复查（非指标恢复）'
        # 仅后台关闭旧观察记录；不发恢复卡片，不修改原告警/静默记录。
        trend_gate.mark_resolved(key, reason)
        trend_gate.log_decision(key, trend_gate.Decision('cancel', None, reason))
        logger.warning('event=trend.rule.deleted rule_uid=%s previous_state=%s action=stop_recheck',
                       key[0], current['status'])
        return
    except Exception:
        logger.exception("待观察告警指标查询失败，进入通知兜底判断: %s", key)
        decision = trend_gate.Decision('send', None, '指标查询失败，按原流程发送')
    trend_gate.log_decision(key, decision)

    if trend_gate.suppress_p1_notification(decision, current) and config_row:
        trend_gate.observe_without_notification(
            key, config_row['id'], data,
            current['first_seen'].replace(tzinfo=timezone.utc).timestamp(), decision, current)
        return

    if current['status'] == 'sent':
        prior = current.get('last_value')
        worsened = trend_gate.should_repeat_notification(decision, current)
        if not worsened:
            reason = ('重复通知冷却中' if trend_gate.duplicate_sent(current)
                      else '同一轮告警已通知，未明显恶化')
            logger.info('event=trend.notify.skip rule_uid=%s value=%s last_sent_value=%s '
                        'severity=%s cooldown_seconds=%s reason=%s',
                        key[0], decision.value, prior, decision.notification_severity or 'original',
                        trend_gate.TREND_DEDUP_SECONDS, reason)
            trend_gate.schedule_next(key, '已通知，持续监测恶化', TREND_SENT_CHECK_SECONDS)
            return
        if not config_row:
            trend_gate.mark_resolved(key, '原路由配置已删除')
            return
        send_data = trend_gate.with_decision_note(data, decision, current)
        response = _process_single_alert_config(
            send_data, config_row, extract_alertname(data), feishu_client,
            mention_oncall=trend_gate.oncall_mention_policy(decision, prior),
        )
        if response and response.get('message_id'):
            trend_gate.mark_sent_decision(key, decision)
        else:
            trend_gate.schedule_next(key, '升级发送失败，等待重试', TREND_SENT_CHECK_SECONDS)
        return

    prior = current.get('last_value')
    if (current.get('last_sent_at')
            and not trend_gate.grade_upgrade(decision, current)
            and trend_gate.is_alleviated(decision.value, prior, decision.direction)):
        trend_gate.restore_sent(key, '升级已缓解，保留原通知')
        return

    if decision.action == 'cancel':
        # NULL 策略仍执行旧试点的立即取消行为；新策略才启用连续确认。
        streak = current.get('cancel_streak', 0) + 1
        if policy is None or streak >= policy.confirm_cycles:
            trend_gate.mark_resolved(key, decision.reason)
        else:
            trend_gate.schedule_next(
                key, f'恢复待确认({streak}/{policy.confirm_cycles})', cancel_streak=streak)
        return
    if decision.action == 'observe':
        trend_gate.schedule_next(key, decision.reason)
        return

    if not config_row:
        trend_gate.mark_resolved(key, '原路由配置已删除')
        return
    send_data = trend_gate.with_decision_note(data, decision, current)
    response = _process_single_alert_config(
        send_data, config_row, extract_alertname(data), feishu_client,
        mention_oncall=trend_gate.oncall_mention_policy(decision, prior),
    )
    if response and response.get('message_id'):
        trend_gate.mark_sent_decision(key, decision)
    else:
        trend_gate.schedule_next(key, '发送失败，等待重试')


def start_trend_worker(feishu_client):
    ttft_debug.start(feishu_client)
    # 避免批量趋势查询拖延电话确认，跨线程/进程互斥由电话事件的数据库行锁负责。
    def phones():
        while True:
            try:
                ttft_phone.run_due(feishu_client)
            except Exception:
                logger.exception('event=ttft_phone.recheck_failed')
            time.sleep(5)

    def loop():
        while True:
            try:
                run_pending_once(feishu_client)
            except Exception:
                logger.exception("趋势告警复查循环失败")
            time.sleep(TREND_CHECK_SECONDS)

    threading.Thread(target=phones, name='ttft-phone-worker', daemon=True).start()
    thread = threading.Thread(target=loop, name='trend-alert-worker', daemon=True)
    thread.start()
    logger.info("趋势告警复查线程已启动，间隔 %s 秒", TREND_CHECK_SECONDS)
