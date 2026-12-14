"""单条 Grafana 告警的趋势判断与持久化观察状态。"""

import json
import logging
import math
import re
import statistics
import threading
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from mysql.connector import Error as MySQLError

from config.config import Config
from config.constants import (
    TREND_CHECK_SECONDS, TREND_SENT_CHECK_SECONDS, TREND_DEDUP_SECONDS, TREND_HARD_RATIO,
    TREND_MIN_REQUESTS, TREND_OBSERVE_SECONDS, TREND_RISE_RATIO,
    ALERT_CONFIG_CACHE_TTL, TREND_REQUEST_METRIC, TREND_HARD_FLOOR,
    TREND_SLOW_WINDOW_SECONDS, TREND_CONFIRM_CYCLES,
)
from db.pool import db_cursor
from alerts_format.savedb import get_maid_by_fingerprints
from utils.alert_trace import route_maid
from feishu_utils import latency_impact

logger = logging.getLogger(__name__)
HIGHER_RISE_WINDOW_SECONDS = 90
TTFT_OBSERVE_LIMIT_SECONDS = 60
_rule_cache = {}
_rule_cache_lock = threading.Lock()
_state_locks = [threading.Lock() for _ in range(128)]
_uid_pattern = re.compile(r"/alerting/grafana/([^/]+)/")
_policy_cache_lock = threading.Lock()
_policy_cache = {}
_policy_cache_expire_at = 0.0
_legacy_warning_emitted = False
_legacy_override_warning_emitted = False


class RuleDeletedError(ValueError):
    """单条规则 404 且完整规则列表确认不存在；不表示业务指标恢复。"""


@dataclass(frozen=True)
class TrendPolicy:
    rule_uids: tuple[str, ...] = ()
    match_labels: tuple[tuple[str, str], ...] = ()
    match_all: bool = False
    observe_seconds: int = TREND_OBSERVE_SECONDS
    rise_ratio: float = TREND_RISE_RATIO
    hard_ratio: float = TREND_HARD_RATIO
    hard_floor: float | None = TREND_HARD_FLOOR
    min_requests: int = TREND_MIN_REQUESTS
    request_metric: str = TREND_REQUEST_METRIC
    slow_window_seconds: int = TREND_SLOW_WINDOW_SECONDS
    confirm_cycles: int = TREND_CONFIRM_CYCLES


def get_policy(config_row):
    """解析单条路由策略；非法策略不阻断普通告警发送。"""
    raw = config_row.get('trend_policy')
    if raw is None:
        return None
    try:
        raw = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(raw, dict):
            raise ValueError('策略必须为 JSON 对象')
        if raw.get('enabled', True) is not True:
            raise ValueError('策略未启用')
        uids = raw.get('rule_uids', [])
        if (not isinstance(uids, list)
                or any(not isinstance(uid, str) or not uid.strip() for uid in uids)):
            raise ValueError('rule_uids 必须为字符串列表')
        labels = raw.get('match_labels', {})
        if (not isinstance(labels, dict) or any(
                not isinstance(k, str) or not k or not isinstance(v, str)
                for k, v in labels.items())):
            raise ValueError('match_labels 必须为标签名到正则字符串的对象')
        for pattern in labels.values():
            re.compile(pattern)
        match_all = raw.get('match_all', False)
        if type(match_all) is not bool:
            raise ValueError('match_all 必须为布尔值')
        if not uids and not labels and not match_all:
            raise ValueError('须配置 rule_uids、match_labels 或 match_all=true')
        values = {name: raw[name] for name in TrendPolicy.__dataclass_fields__ if name in raw}
        values['rule_uids'] = tuple(dict.fromkeys(uids))
        values['match_labels'] = tuple(labels.items())
        if (labels or match_all) and 'request_metric' not in raw:
            values['request_metric'] = 'auto'
        policy = TrendPolicy(**values)
        for name, minimum in (('observe_seconds', 1), ('min_requests', 0),
                              ('slow_window_seconds', 60), ('confirm_cycles', 1)):
            value = getattr(policy, name)
            if type(value) is not int or value < minimum:
                raise ValueError(f'{name} 必须为 >= {minimum} 的整数')
        for name in ('rise_ratio', 'hard_ratio', 'hard_floor'):
            value = getattr(policy, name)
            if name == 'hard_floor' and value is None:
                continue
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or value < 0 or (name == 'hard_ratio' and value == 0)):
                raise ValueError(f'{name} 必须为有效的非负数（hard_ratio 须大于 0）')
        if (not isinstance(policy.request_metric, str)
                or not re.fullmatch(r'[a-zA-Z_:][a-zA-Z0-9_:]*', policy.request_metric)):
            raise ValueError('request_metric 必须为合法的 counter 指标名')
        return policy
    except (ValueError, TypeError, OverflowError, re.error) as error:
        logger.warning('趋势策略无效，沿用普通路由: config_id=%s reason=%s', config_row.get('id'), error)
        return None


def invalidate_policy_cache():
    global _policy_cache, _policy_cache_expire_at
    with _policy_cache_lock:
        _policy_cache = {}
        _policy_cache_expire_at = 0.0


def _warn_legacy_override(policies):
    global _legacy_override_warning_emitted
    if (Config.TREND_GATE_ENABLED and (Config.TREND_GATE_MODE != 'legacy' or policies)
            and not _legacy_override_warning_emitted):
        logger.warning(
            '旧 TREND_GATE_ENABLED/TREND_RULE_UID 不再决定启用范围；'
            '当前按新模式或路由策略匹配，请确认旧试点仍被选中: mode=%s legacy_uid=%s',
            Config.TREND_GATE_MODE, Config.TREND_RULE_UID)
        _legacy_override_warning_emitted = True


def enabled_policies():
    """缓存所有启用策略；空结果和迁移缺失也缓存，避免高频重复查询。"""
    global _policy_cache, _policy_cache_expire_at, _legacy_warning_emitted
    now = time.monotonic()
    with _policy_cache_lock:
        if now < _policy_cache_expire_at:
            _warn_legacy_override(_policy_cache)
            return dict(_policy_cache)
        policies = {}
        try:
            with db_cursor(dictionary=True) as (_, cursor):
                cursor.execute('SELECT id, group_id, trend_policy FROM alert_config WHERE trend_policy IS NOT NULL')
                rows = cursor.fetchall()
            for row in rows:
                policy = get_policy(row)
                if policy:
                    policies[row['id']] = policy
        except Exception:
            # 包括未执行迁移导致的未知列；只在首次回退时提示。
            rows = []
        if not policies and Config.TREND_GATE_MODE == 'legacy' and not _legacy_warning_emitted:
            logger.warning('趋势策略未配置或无法读取，回退旧环境变量试点（仅提示一次）')
            _legacy_warning_emitted = True
        _policy_cache = policies
        _policy_cache_expire_at = now + ALERT_CONFIG_CACHE_TTL
        _warn_legacy_override(policies)
        return dict(policies)


@lru_cache(maxsize=8)
def _global_policy(mode, label_json):
    """环境配置只解析一次；非法筛选不扩大范围、不影响普通告警。"""
    if mode == 'legacy':
        return None
    if mode == 'all':
        return get_policy({'trend_policy': {'match_all': True}})
    if mode == 'labels':
        try:
            labels = json.loads(label_json)
        except (ValueError, TypeError):
            logger.warning('TREND_LABEL_MATCHERS 不是有效 JSON，沿用普通通知')
            return None
        return get_policy({'trend_policy': {'match_labels': labels}})
    logger.warning('TREND_GATE_MODE 无效，沿用普通通知: mode=%s', mode)
    return None


def global_policy():
    return _global_policy(Config.TREND_GATE_MODE, Config.TREND_LABEL_MATCHERS)


def policy_matches(policy, data):
    alerts = data.get('alerts') or []
    if not policy or len(alerts) != 1:
        return False
    labels = alerts[0].get('labels') or {}
    # 明确退出与电话级别始终优先，避免扩大筛选后延迟紧急通知。
    if (labels.get('severity') == 'phone'
            or str(labels.get('trend_gate', '')).lower() in ('false', 'off', '0')):
        return False
    if policy.rule_uids and rule_uid(data) not in policy.rule_uids:
        return False
    if not (policy.rule_uids or policy.match_labels or policy.match_all):
        return False
    return all(key in labels and re.fullmatch(pattern, str(labels[key])) is not None
               for key, pattern in policy.match_labels)


def policy_for_route(config_row, data):
    # 显式路由配置覆盖全局；关闭/无效/未匹配均不回退全局。
    policy = (get_policy(config_row) if config_row.get('trend_policy') is not None
              else global_policy())
    matched = policy_matches(policy, data)
    logger.info('event=trend.route.select rule_uid=%s config_id=%s source=%s matched=%s configured_observe_seconds=%s',
                rule_uid(data), config_row.get('id'),
                'route' if config_row.get('trend_policy') is not None else Config.TREND_GATE_MODE,
                matched, policy.observe_seconds if policy else None)
    return policy if matched else None


def can_evaluate(policy, uid):
    """自动模式在批次拆分前检查，未适配规则保留原有聚合与去重。"""
    if policy.request_metric != 'auto':
        return True
    try:
        rule = _load_rule(uid)
        _auto_request_metric(rule.expression, rule.direction)
        return True
    except Exception as error:
        logger.info('自动趋势判断不可用，按原流程发送: rule_uid=%s reason=%s', uid, error)
        return False


def trends_enabled():
    return (bool(enabled_policies()) or global_policy() is not None
            or (Config.TREND_GATE_MODE == 'legacy' and Config.TREND_GATE_ENABLED))


def legacy_route_enabled(config_row, data):
    """仅 NULL/未迁移路由允许旧试点回退；非法或显式关闭策略直接放行。"""
    return (Config.TREND_GATE_MODE == 'legacy'
            and config_row.get('trend_policy') is None and not enabled_policies()
            and Config.TREND_GATE_ENABLED and rule_uid(data) == Config.TREND_RULE_UID)


@dataclass(frozen=True)
class Decision:
    action: str  # send / observe / cancel
    value: float | None
    reason: str
    urgent: bool | None = None  # None 表示查询不足，沿用路由原有 @ 策略
    direction: str = 'higher_worse'
    short_recovered: bool = False  # 已确认近期观测恢复，优先于重复恶化的 @ 升级。
    notification_severity: str | None = None  # 仅经验证的 TTFT/TPOT 决策覆盖卡片等级。


def is_escalation(value, prior, direction='higher_worse'):
    if value is None or prior is None:
        return False
    if direction == 'lower_worse':
        return value <= prior * 0.75
    return value >= prior * 1.25


def is_alleviated(value, prior, direction='higher_worse'):
    return prior is not None and not is_escalation(value, prior, direction)


def oncall_mention_policy(decision, previous_value=None):
    """只在趋势明确恶化时升级 @；查询失败时沿用原有告警策略。"""
    if decision.action != 'send':
        return None
    if decision.notification_severity in ('p0', 'p1'):
        return decision.notification_severity == 'p0'
    if decision.urgent is None:
        return None
    if decision.short_recovered:
        return False
    if is_escalation(decision.value, previous_value, decision.direction):
        return True
    return decision.urgent


def grade_upgrade(decision, state):
    """升级不依赖长窗口继续上涨；仅已成功发送的等级参与比较。"""
    if not Config.TREND_IMPACT_ENABLED or not state or decision.action != 'send':
        return False
    payload = state.get('payload') or {}
    payload = json.loads(payload) if isinstance(payload, str) else payload
    previous = payload.get('_trend_last_notification_severity')
    # 旧状态没有等级证据：首次确认 P0 允许补发一次，之后持久化消除重复。
    if decision.notification_severity == 'p0':
        return previous != 'p0'
    # 查询失去证据不能作为 P1 升级为 P0 的依据。
    return False


def should_repeat_notification(decision, state):
    """首次升级即时发送；已分级延迟告警的同级恶化须经过持久化冷却。"""
    if decision.action != 'send':
        return False
    if suppress_p1_notification(decision, state):
        return False
    if grade_upgrade(decision, state):
        return True
    if (decision.reason == '指标样本不足，按原流程发送'
            or not is_escalation(decision.value, state.get('last_value'), decision.direction)):
        return False
    return not (decision.notification_severity in ('p0', 'p1') and duplicate_sent(state))


def mark_sent_decision(key, decision):
    if Config.TREND_IMPACT_ENABLED:
        mark_sent(key, decision.value, decision.reason,
                  notification_severity=decision.notification_severity or 'original')
    else:
        mark_sent(key, decision.value, decision.reason)


def rule_uid(data):
    alerts = data.get('alerts') or []
    if len(alerts) != 1:
        return ''
    url = alerts[0].get('generatorURL') or ''
    match = _uid_pattern.search(url)
    return match.group(1) if match else ''


def is_enabled_for(data):
    alerts = data.get('alerts') or []
    uid = rule_uid(data)
    if not uid or not alerts[0].get('fingerprint'):
        logger.info('event=trend.select rule_uid=%s mode=%s enabled=False reason=缺少单实例规则UID或fingerprint，沿用普通路由',
                    uid, Config.TREND_GATE_MODE)
        return False
    policies = enabled_policies()
    default = global_policy()
    if policies or default or Config.TREND_GATE_MODE != 'legacy':
        candidates = [*policies.values(), default]
        matched = [policy for policy in candidates if policy_matches(policy, data)]
        enabled = any(can_evaluate(policy, uid) for policy in matched)
        reason = ('匹配趋势启用范围，规则支持判断' if enabled
                  else '已匹配范围，但指标或规则无法进行趋势判断' if matched
                  else '未匹配趋势启用范围，沿用普通路由')
    else:
        enabled = Config.TREND_GATE_ENABLED and uid == Config.TREND_RULE_UID
        reason = '旧试点规则匹配' if enabled else '旧试点关闭或规则UID不匹配，沿用普通路由'
    labels = alerts[0].get('labels') or {}
    if labels.get('severity') == 'phone' and (policies or default or Config.TREND_GATE_MODE != 'legacy'):
        reason = '电话级别告警跳过趋势门控，沿用普通路由'
    elif str(labels.get('trend_gate', '')).lower() in ('false', 'off', '0') and (policies or default or Config.TREND_GATE_MODE != 'legacy'):
        reason = '告警标签显式关闭趋势判断，沿用普通路由'
    status = data.get('_original_status', data.get('status'))
    eligible_status = alerts[0].get('status') == 'firing' or (
        status == 'resolved' and alerts[0].get('status') == 'resolved'
    )
    if enabled and not eligible_status:
        reason = '当前状态不进入趋势处理，沿用普通路由'
    enabled = enabled and eligible_status
    logger.info('event=trend.select rule_uid=%s mode=%s enabled=%s reason=%s',
                uid, Config.TREND_GATE_MODE, enabled, reason)
    return enabled


def state_key(data, group_id):
    alert = data['alerts'][0]
    fingerprint = alert.get('fingerprint')
    if not fingerprint:
        raise ValueError('趋势告警缺少 fingerprint')
    return rule_uid(data), group_id, fingerprint


def lock_for(key):
    """当前单副本部署内，串行化同一实例的 firing、resolved 和定时复查。"""
    return _state_locks[hash(key) % len(_state_locks)]


def _request_json(url, params=None, auth=None, headers=None):
    response = requests.get(url, params=params, auth=auth, headers=headers, timeout=3)
    response.raise_for_status()
    body = response.json()
    if isinstance(body, dict) and body.get('status') == 'error':
        raise ValueError(body.get('error') or '指标查询失败')
    return body


def normal_rule_evaluations(uids):
    """按 UID 返回最近一次确认整条规则正常的 UTC 评估时间，供旧 sent 记录对账。"""
    if not uids:
        return {}
    url = f"{Config.GRAFANA_API_URL.rstrip('/')}/api/prometheus/grafana/api/v1/rules"
    read_key = Config.GRAFANA_RULES_READ_KEY or Config.GRAFANA_API_KEY
    try:
        body = _request_json(url, params={'rule_uid': sorted(uids)},
                             headers={'Authorization': f'Bearer {read_key}'})
        if body['status'] != 'success':
            return {}
        now = datetime.now(timezone.utc)
        normal = {}
        for group in body['data']['groups']:
            for rule in group['rules']:
                uid = rule['uid']
                if uid not in uids:
                    continue
                if (rule.get('state') != 'inactive' or rule.get('health') != 'ok'
                        or rule.get('isPaused') or rule.get('lastError')
                        or not rule.get('alerts')
                        or any(alert.get('state') != 'Normal' for alert in rule['alerts'])):
                    continue
                evaluated = datetime.fromisoformat(rule['lastEvaluation'].replace('Z', '+00:00'))
                if 0 <= (now - evaluated).total_seconds() <= 2 * group['interval']:
                    normal[uid] = evaluated.astimezone(timezone.utc)
        return normal
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as error:
        logger.warning('Grafana规则状态对账失败，继续原有复查: %s', error)
        return {}


@dataclass(frozen=True)
class TrendRule:
    expression: str
    threshold: float
    recovery_threshold: float
    direction: str
    critical_ttft: bool = False


def _load_rule(uid):
    now = time.monotonic()
    with _rule_cache_lock:
        cached = _rule_cache.get(uid)
        if cached and cached[0] > now:
            return cached[1]

    url = f"{Config.GRAFANA_API_URL.rstrip('/')}/api/v1/provisioning/alert-rules/{quote(uid, safe='')}"
    read_key = Config.GRAFANA_RULES_READ_KEY or Config.GRAFANA_API_KEY
    headers = {'Authorization': f'Bearer {read_key}'}
    try:
        body = _request_json(url, headers=headers)
    except requests.HTTPError as error:
        if error.response is None or error.response.status_code != 404:
            raise
        rules = _request_json(f"{Config.GRAFANA_API_URL.rstrip('/')}/api/v1/provisioning/alert-rules",
                              headers=headers)
        # 空列表也可能是组织/权限配置变化，不能据此批量关闭全部告警。
        if (not isinstance(rules, list) or not rules
                or any(not isinstance(rule, dict) or not isinstance(rule.get('uid'), str)
                       or not rule['uid'] for rule in rules)):
            raise ValueError('Grafana 规则列表不完整，无法确认规则删除') from error
        if any(rule['uid'] == uid for rule in rules):
            raise
        raise RuleDeletedError(f'Grafana 规则已删除: {uid}') from error
    condition = next(x for x in body['data'] if x['refId'] == body['condition'])
    model = condition['model']
    if model.get('type') != 'threshold':
        raise ValueError('试点规则的条件不是 threshold')
    evaluator = model['conditions'][0]['evaluator']
    directions = {'gt': 'higher_worse', 'lt': 'lower_worse'}
    if evaluator['type'] not in directions:
        raise ValueError('趋势规则只支持 gt/lt 阈值比较')
    direction = directions[evaluator['type']]
    threshold = float(evaluator['params'][0])
    recovery = model['conditions'][0].get('unloadEvaluator') or {}
    recovery_threshold = float((recovery.get('params') or [threshold])[0])
    source = next(x for x in body['data'] if x['refId'] == model['expression'])
    expression = source['model']['expr']
    result = TrendRule(expression, threshold, recovery_threshold, direction,
                       critical_ttft=latency_impact.critical_ttft_policy(body))
    with _rule_cache_lock:
        # TTFT 与电话目录使用相同的刷新周期，避免规则变更后仍按旧表达式静默数分钟。
        ttl = 60 if 'magik_model_ttft_ms_bucket' in expression else 300
        _rule_cache[uid] = (now + ttl, result)
    return result


def _vm_url(suffix):
    url = Config.VM_QUERY_URL.rstrip('/')
    if url.endswith('/query_range'):
        return url if suffix == 'query_range' else url[:-len('query_range')] + suffix
    if url.endswith('/query'):
        return url if suffix == 'query' else url[:-len('query')] + suffix
    raise ValueError('VM_QUERY_URL 应以 /api/v1/query 或 /api/v1/query_range 结尾')


def _vm_query(query, *, start=None, end=None, step=None):
    auth = (Config.VM_USER, Config.VM_PASSWORD) if Config.VM_USER else None
    if start is None:
        body = _request_json(_vm_url('query'), params={'query': query}, auth=auth)
    else:
        params = {'query': query, 'start': start, 'end': end, 'step': step}
        if start == end:
            # VM 默认查询延迟会把“当前时刻的单点区间”裁为空，不能误判为采集缺失。
            # 显式单点评估按请求时刻取数；源样本新鲜度、完整性和最小样本量仍由调用方检查。
            params['latency_offset'] = '1ms'
        body = _request_json(
            _vm_url('query_range'),
            params=params,
            auth=auth,
        )
    return body['data']['result']


def _matching_points(result, labels):
    dimensions = {key: labels[key] for key in ('tenant', 'model', 'ep') if labels.get(key)}
    if not dimensions:
        raise ValueError('告警缺少可匹配的指标维度')
    matches = [
        series for series in result
        if all(series.get('metric', {}).get(key) == value for key, value in dimensions.items())
    ]
    if len(matches) != 1:
        raise ValueError(f'匹配到 {len(matches)} 条指标序列，预期恰好 1 条')
    points = []
    for timestamp, value in matches[0].get('values', []):
        number = float(value)
        if math.isfinite(number):
            points.append((float(timestamp), number))
    return points


def _request_count(labels, request_metric=TREND_REQUEST_METRIC):
    selector = ','.join(
        f'{key}={json.dumps(str(labels[key]), ensure_ascii=False)}'
        for key in ('tenant', 'model', 'ep') if labels.get(key)
    )
    if not selector:
        raise ValueError('缺少请求量查询维度')
    expression = f'sum(increase({request_metric}{{{selector}}}[1m]))'
    result = _vm_query(expression)
    if len(result) != 1:
        raise ValueError('请求量查询无唯一结果')
    count = float(result[0]['value'][1])
    if not math.isfinite(count):
        raise ValueError('请求量不是有效数字')
    return count


def _auto_request_metric(expression, direction):
    """仅识别已适配的推理指标；不根据告警标题猜测计数器。"""
    expression = re.sub(r'"(?:\\.|[^"\\])*"', '""', expression)
    expression = re.sub(r'#[^\n]*', '', expression)
    counters = {
        'magik_model_tpot_ms_bucket': 'magik_model_tpot_ms_count',
        'magik_model_ttft_ms_bucket': 'magik_model_ttft_ms_count',
        'magik_model_response_total': 'magik_model_response_total',
    }
    matches = [counter for metric, counter in counters.items()
               if re.search(r'(?<![\w:])' + metric + r'(?![\w:])', expression)]
    if len(matches) != 1:
        raise ValueError('规则不属于可自动识别的 TPOT、TTFT、成功率指标')
    expected_direction = ('lower_worse' if matches[0] == 'magik_model_response_total'
                          else 'higher_worse')
    if direction != expected_direction or (direction == 'lower_worse' and '/' not in expression):
        raise ValueError('指标表达式或比较方向不适合自动趋势判断')
    return matches[0]


def state_payload(state):
    payload = (state or {}).get('payload') or {}
    return json.loads(payload) if isinstance(payload, str) else payload


def p1_observed(state):
    if not state or state.get('status') == 'resolved':
        return False
    payload = state_payload(state)
    return (payload.get('_trend_p1_observed') is True
            or payload.get('_trend_last_notification_severity') == 'p1')


def suppress_p1_notification(decision, state=None):
    """P1 只观察；已确认P1后失去证据也不能触发紧急补发。"""
    return (decision.action != 'cancel'
            and (decision.notification_severity == 'p1'
                 or (decision.notification_severity is None and decision.urgent is None
                     and p1_observed(state))))


def observation_payload(data, decision, state=None):
    updated = dict(data)
    if state and state.get('status') != 'resolved':
        previous = state_payload(state)
        for name in ('_trend_observed', '_trend_p1_observed'):
            if previous.get(name) is True:
                updated[name] = True
        if p1_observed(state):
            updated['_trend_p1_observed'] = True
    else:
        updated.pop('_trend_observed', None)
        updated.pop('_trend_p1_observed', None)
    if decision.action == 'observe' or decision.notification_severity == 'p1':
        updated['_trend_observed'] = True
    if decision.notification_severity == 'p1':
        updated['_trend_p1_observed'] = True
    return updated


def observe_without_notification(key, config_id, data, first_seen, decision, state=None):
    reason = ('P1仅后台观察，不发送通知' if decision.notification_severity == 'p1'
              else '已判定P1，当前证据不足，继续观察，不升级P0')
    save_pending(key, config_id, observation_payload(data, decision, state), first_seen,
                 reason + '；' + decision.reason,
                 keep_sent=bool(state and state['status'] == 'sent'))
    logger.info('event=trend.notify.suppress rule_uid=%s severity=%s value=%s reason=%s',
                key[0], decision.notification_severity or 'unknown', decision.value, reason)
    return reason


def with_decision_note(data, decision, state=None):
    """发送观察后的卡片时标出当前复查值，避免只展示首次 Webhook 的旧数值。"""
    updated = dict(data)
    updated.pop('_trend_notification_severity', None)
    if decision.notification_severity in ('p0', 'p1'):
        updated['_trend_notification_severity'] = decision.notification_severity
    notes = []
    if decision.notification_severity == 'p0':
        # 兼容升级前已进入观察、尚无新payload标记的pending记录。
        legacy_observed = (state and state.get('status') == 'pending'
                           and '观察' in (state.get('reason') or ''))
        observed = (data.get('_trend_observed') is True or p1_observed(state)
                    or legacy_observed
                    or (state and state.get('status') != 'resolved'
                        and state_payload(state).get('_trend_observed') is True))
        notes.append('路由判定：观察后升级为 P0' if observed else '路由判定：直接判定为 P0')
    if decision.value is not None:
        notes.append(f"路由复查指标值: {decision.value:.6g}（{decision.reason}）")
    if not notes:
        return updated
    alert = dict(data['alerts'][0])
    annotations = dict(alert.get('annotations') or {})
    annotations['description'] = '\n'.join([annotations.get('description') or '', *notes]).strip()
    alert['annotations'] = annotations
    updated['alerts'] = [alert]
    return updated


def _latency_decision(decision, expression, labels, threshold, recovery, policy, now):
    """明确持续/严重影响立即 P0；弱持续证据、短时波动和恢复过渡判为P1后台观察。"""
    spec = latency_impact.parse_histogram(expression, labels)
    minimum = max(policy.min_requests, math.ceil(1 / spec.allowed_ratio))
    windows = latency_impact.read_windows(spec, labels, now, minimum, _vm_query)
    level, evidence = latency_impact.impact_level(spec, windows, threshold, recovery, policy.hard_ratio,
                                                min_samples=minimum)
    # 桶区间跨越严重阈值仅说明精度不足。有效快照未证明严重/持续影响、
    # 原规则复查值也未达到硬上限时，可凭成功响应证据保持P1，不能据此宣布恢复。
    mild_value = (decision.value is not None and math.isfinite(decision.value)
                  and decision.value < threshold * policy.hard_ratio)
    evidence['hard_boundary_uncertain'] = level is None and mild_value
    if evidence['hard_boundary_uncertain']:
        level = 'p1'
    if level == 'p1':
        limit = latency_impact.MAX_ERROR_RATIO
        if not math.isfinite(limit) or not 0 <= limit <= 1:
            raise ValueError('TREND_IMPACT_MAX_ERROR_RATIO 必须为0至1的有限数值')
        total, errors = latency_impact.response_health(spec, labels, now, minimum, _vm_query)
        evidence.update(response_total=total, response_errors=errors,
                        response_error_ratio=errors / total, response_error_ratio_limit=limit)
        if errors > total * limit + latency_impact.EPSILON:
            level = None
    logger.info('event=trend.impact level=%s short_seconds=%s long_seconds=%s snapshot_time=%.3f '
                'snapshot_lag_seconds=%s metric=%s '
                'threshold=%s recovery_threshold=%s min_samples=%s evidence=%s',
                level or 'uncertain', latency_impact.SHORT_SECONDS,
                latency_impact.LONG_SECONDS, now - latency_impact.SNAPSHOT_LAG_SECONDS,
                latency_impact.SNAPSHOT_LAG_SECONDS, spec.metric, threshold, recovery, minimum,
                json.dumps(evidence, sort_keys=True))
    if level == 'p0':
        reason = (f"短窗口严重超标（超过{policy.hard_ratio:g}倍阈值的观测占比"
                  f"{evidence['hard_slow_low']:.2%}）" if evidence['severe'] else
                  f"短长窗口慢观测占比同时超标（{latency_impact.SHORT_SECONDS}秒≥{evidence['short_slow_low']:.2%}，"
                  f"{latency_impact.LONG_SECONDS}秒≥{evidence['long_slow_low']:.2%}，"
                  f"此前{evidence['prior_seconds']}秒≥{evidence['prior_slow_low']:.2%}，"
                  f"样本量缓冲后均超过P0影响边界{evidence['urgent_ratio']:.2%}）")
        return replace(decision, action='send', urgent=True, short_recovered=False,
                       notification_severity='p0', reason=reason)
    if level == 'p1':
        if not evidence['recovered']:
            # P1 不能误当恢复；原长窗口 cancel 也不能取消尚未确认恢复的事件。
            if evidence['hard_boundary_uncertain']:
                note = '严重阈值位于桶区间内，复查值未达到硬上限，尚无明确严重或持续扩大影响'
            elif evidence['borderline']:
                note = (f"慢观测占比越过规则边界{spec.allowed_ratio:.2%}，"
                        f"但样本量缓冲后尚未确认当前及此前窗口均超过P0影响边界{evidence['urgent_ratio']:.2%}")
            elif evidence['below_trigger']:
                note = '短长窗口已满足触发阈值，尚未确认满足恢复阈值'
            elif evidence['uncertain_nonsevere']:
                note = ('触发阈值位于桶区间内，未确认持续影响；'
                        f"严重尾部比例上界{evidence['hard_slow_high']:.2%}未超过规则边界{spec.allowed_ratio:.2%}")
            else:
                note = (f"短窗口慢观测占比{evidence['short_slow_low']:.2%}～{evidence['short_slow_high']:.2%}，"
                        f"长窗口≤{evidence['long_slow_high']:.2%}，无明确持续影响")
            reason = '当前告警尚未解除' if decision.action == 'cancel' else decision.reason
            return replace(decision, action='send' if decision.action == 'cancel' else decision.action,
                           urgent=False, short_recovered=False, notification_severity='p1',
                           reason=reason + '；' + note +
                           f"，响应错误率{evidence['response_error_ratio']:.3%}，仅后台观察，不通知并继续监测")
        return replace(decision, urgent=False, short_recovered=True,
                       notification_severity='p1', reason=decision.reason +
                       f"；短窗口慢观测占比≤{evidence['recovery_slow_high']:.2%}，仅后台观察，不通知")
    # 严重尾部仍不确定或响应错误率超限，保留原来的观察/紧急兜底。
    fallback_reason = ('严重尾部影响未确认缓解，保留紧急通知'
                       if 'response_error_ratio' not in evidence else
                       f"响应错误率{evidence['response_error_ratio']:.3%}超过P1容忍上限"
                       f"{evidence['response_error_ratio_limit']:.3%}，保留紧急通知")
    if decision.action == 'send':
        return replace(decision, urgent=True, notification_severity='p0',
                       reason=decision.reason + '；' + fallback_reason)
    # 长窗口已恢复但短窗口仍不确定，不能据长窗口取消一个新故障。
    if decision.action == 'cancel':
        return replace(decision, action='send', urgent=True, notification_severity='p0',
                       reason=fallback_reason)
    return decision


def _short_window_recovered(expression, labels, recovery_threshold, policy, now):
    """仅对可识别的延迟 histogram 确认恢复；不推断未完成请求的状态。"""
    spec = latency_impact.parse_histogram(expression, labels, allow_max=True)
    dimensions = {key: labels[key] for key in ('tenant', 'model', 'ep') if labels.get(key)}
    raw_threshold = recovery_threshold * spec.divisor
    if not math.isfinite(raw_threshold) or raw_threshold <= 0:
        raise ValueError('短窗口恢复阈值无效')
    metric = spec.source
    grouping = ','.join(spec.groups)
    # 过滤原始样本超过 45 秒未更新的桶，避免把旧观测当成实时恢复。
    query = (f'sum by({grouping})(increase({metric}[{HIGHER_RISE_WINDOW_SECONDS}s])) '
             f'and (min by({grouping})(timestamp({metric})) >= {now - 45})')
    results = _vm_query(query, start=now, end=now, step=15)
    buckets = {}
    for series in results:
        if not all(series.get('metric', {}).get(key) == value for key, value in dimensions.items()):
            continue
        values = series.get('values') or []
        if len(values) != 1:
            raise ValueError('短窗口桶没有唯一取值')
        timestamp, value = values[0]
        boundary = float(series['metric']['le'])
        count = float(value)
        if (boundary in buckets or math.isnan(boundary) or boundary <= 0
                or not math.isfinite(count) or count < 0 or abs(float(timestamp) - now) > 5):
            raise ValueError('短窗口桶数据无效或匹配不唯一')
        buckets[boundary] = count
    total = buckets.get(math.inf)
    eligible = [boundary for boundary in buckets if boundary <= raw_threshold]
    if total is None or total <= 0 or total < policy.min_requests or not eligible:
        raise ValueError('短窗口观测不足或缺少阈值桶')
    ordered = sorted(buckets)
    if any(buckets[b] + 1e-6 < buckets[a] for a, b in zip(ordered, ordered[1:])):
        raise ValueError('短窗口累计桶计数不一致')
    # 无精确边界时选更低的桶；只在全部观测均落入这个桶时确认恢复。
    boundary = max(eligible)
    slow_count = total - buckets[boundary]
    recovered = slow_count <= 1e-6
    logger.info('event=trend.short_window window_seconds=%s metric=%s raw_recovery_threshold=%s '
                'bucket_boundary=%s observations=%s slow_observations=%s recovered=%s',
                HIGHER_RISE_WINDOW_SECONDS, spec.metric, raw_threshold, boundary,
                total, slow_count, recovered)
    return recovered


def classify(points, threshold, recovery_threshold, request_count, first_seen, now=None,
             policy=None, direction='higher_worse'):
    """根据真实时间序列判断；数据不足直接发送，避免误抑制。"""
    now = time.time() if now is None else now
    policy = policy or TrendPolicy()
    if direction not in ('higher_worse', 'lower_worse'):
        raise ValueError('未知的趋势判断方向')
    window_seconds = HIGHER_RISE_WINDOW_SECONDS if direction == 'higher_worse' else 60
    recent = [v for t, v in points if now - window_seconds <= t <= now + 5]
    previous = [v for t, v in points if now - 2 * window_seconds <= t < now - window_seconds]
    slow = [v for t, v in points if now - policy.slow_window_seconds <= t <= now + 5]
    slow_incomplete = (direction == 'lower_worse' and (
        not points or points[0][0] > now - policy.slow_window_seconds + 15 or len(slow) < 2))
    if (request_count < policy.min_requests or len(recent) < 2
            or len(previous) < 2 or not points or now - points[-1][0] > 45 or slow_incomplete):
        return Decision('send', points[-1][1] if points else None, '指标样本不足，按原流程发送', direction=direction)

    latest = points[-1][1]
    current_median = statistics.median(recent)
    previous_median = statistics.median(previous)
    if direction == 'lower_worse':
        if policy.hard_floor is not None and latest <= policy.hard_floor:
            return Decision('send', latest, '跌破绝对下限', urgent=True, direction=direction)
        if latest >= recovery_threshold:
            return Decision('cancel', latest, '指标已回升至恢复阈值', direction=direction)
        if statistics.median(slow) <= threshold and current_median <= threshold:
            return Decision('send', latest, '快慢窗口同时越线', urgent=True, direction=direction)
        # 观察到期优先于快窗口继续观察，保证单窗口越线不会无限延迟。
        if now - first_seen >= policy.observe_seconds:
            if latest <= threshold:
                return Decision('send', latest, '达到最长观察时间且仍越线', urgent=False, direction=direction)
            return Decision('cancel', latest, '观察期末已高于触发阈值', direction=direction)
        return Decision('observe', latest, '快慢窗口未同时越线，继续观察', direction=direction)

    if latest >= threshold * policy.hard_ratio:
        return Decision('send', latest, '达到硬上限', urgent=True)
    if latest < recovery_threshold:
        return Decision('cancel', latest, '指标已回落至恢复阈值以下')
    if (current_median >= threshold
            and current_median - previous_median >= threshold * 0.05
            and current_median >= previous_median * (1 + policy.rise_ratio)):
        return Decision('send', latest, '最近90秒明显恶化', urgent=True)
    if now - first_seen >= policy.observe_seconds:
        if latest >= threshold:
            return Decision('send', latest, '达到最长观察时间且仍越线', urgent=False)
        return Decision('cancel', latest, '观察期末已低于触发阈值')
    return Decision('observe', latest, '轻微越线，继续观察')


def _critical_ttft(points, threshold, recovery, count, policy, now):
    """严重档已由 Grafana 连续评估。仅复核新鲜度和有效流量，不再套用 P1 影响占比。"""
    if (not points or not -5 <= now - points[-1][0] <= 45
            or count < max(1, policy.min_requests)):
        return Decision('observe', None, '严重档复查缺少新鲜指标或有效流量，等待复查')
    value = points[-1][1]
    if value > threshold:
        return Decision('send', value, 'TTFT 严重档持续越线且请求量有效，立即通知',
                        urgent=True, notification_severity='p0')
    if value < recovery:
        return Decision('cancel', value, 'TTFT 严重档已回落至恢复阈值以下')
    return Decision('observe', value, 'TTFT 严重档未超过触发阈值，等待复查')


def decide(data, first_seen, policy=None):
    """查询规则和指标。任何查询/解析失败交由调用方按原流程发送。"""
    uid = rule_uid(data)
    policy = policy or TrendPolicy()
    if not (Config.GRAFANA_RULES_READ_KEY or Config.GRAFANA_API_KEY) or not Config.VM_QUERY_URL:
        raise ValueError('缺少 Grafana 或 VictoriaMetrics 查询配置')
    rule = _load_rule(uid)
    expression, direction = rule.expression, rule.direction
    threshold, recovery_threshold = rule.threshold, rule.recovery_threshold
    request_metric = (_auto_request_metric(expression, direction) if policy.request_metric == 'auto'
                      else policy.request_metric)
    labels = data['alerts'][0].get('labels') or {}
    critical = False
    if direction == 'higher_worse' and 'magik_model_ttft_ms_bucket' in expression:
        if policy.observe_seconds > TTFT_OBSERVE_LIMIT_SECONDS:
            policy = replace(policy, observe_seconds=TTFT_OBSERVE_LIMIT_SECONDS)
        # 保留原双窗口逻辑。单窗口须由规则显式指定严重档，普通 P0 仍做影响分级。
        if labels.get('severity') == 'p0':
            dual = latency_impact.original_ttft_expression(expression) != expression
            if dual or rule.critical_ttft:
                spec = latency_impact.parse_histogram(expression, labels)
                critical = dual or (spec.metric == 'magik_model_ttft_ms_bucket'
                                    and spec.quantile in (0.95, 0.99) and spec.divisor == 1000
                                    and threshold > 0)
    now = time.time()
    started = time.monotonic()
    logger.info('event=trend.query.start rule_uid=%s counter=%s window_seconds=%s step_seconds=15',
                uid, request_metric, max(180, policy.slow_window_seconds + 60))
    points = _matching_points(
        _vm_query(expression, start=now - max(180, policy.slow_window_seconds + 60), end=now, step=15), labels
    )
    count = _request_count(labels, request_metric)
    decision = (_critical_ttft(points, threshold, recovery_threshold, count, policy, now)
                if critical else classify(points, threshold, recovery_threshold, count, first_seen,
                                          now=now, policy=policy, direction=direction))
    if critical:
        logger.info('event=trend.ttft_critical rule_uid=%s action=%s value=%s threshold=%s requests=%s',
                    uid, decision.action, decision.value, threshold, count)
    elif Config.TREND_IMPACT_ENABLED and direction == 'higher_worse':
        # 原序列/计数不足不进入降级路径；失败由调用方立即走原通知规则。
        if decision.reason != '指标样本不足，按原流程发送':
            try:
                decision = _latency_decision(decision, expression, labels, threshold,
                                             recovery_threshold, policy, now)
            except Exception as error:
                logger.warning('event=trend.impact status=fallback rule_uid=%s snapshot_time=%.3f '
                               'snapshot_lag_seconds=%s reason=%s', uid,
                               now - latency_impact.SNAPSHOT_LAG_SECONDS,
                               latency_impact.SNAPSHOT_LAG_SECONDS, error)
                raise
    elif direction == 'higher_worse' and decision.action == 'send' and decision.urgent is not None:
        try:
            if _short_window_recovered(expression, labels, recovery_threshold, policy, now):
                decision = replace(decision, urgent=False, short_recovered=True,
                                   reason=decision.reason + '；最近90秒无新增慢请求，仅群通知')
        except Exception as error:
            logger.warning('event=trend.short_window status=fallback reason=%s，保留原有艾特判断', error)
    window_seconds = HIGHER_RISE_WINDOW_SECONDS if direction == 'higher_worse' else 60
    recent = [v for t, v in points if now - window_seconds <= t <= now + 5]
    previous = [v for t, v in points if now - 2 * window_seconds <= t < now - window_seconds]
    logger.info(
        'event=trend.evaluate rule_uid=%s action=%s reason=%s direction=%s value=%s '
        'threshold=%s recovery_threshold=%s hard_ratio=%s hard_floor=%s '
        'recent_median=%s previous_median=%s rise_window_seconds=%s rise_ratio=%s samples=%s counter_count=%s '
        'min_requests=%s elapsed_seconds=%.1f observe_seconds=%s remaining_seconds=%.1f '
        'urgent=%s query_ms=%.1f',
        uid, decision.action, decision.reason, direction, decision.value, threshold, recovery_threshold,
        policy.hard_ratio, policy.hard_floor, statistics.median(recent) if recent else None,
        statistics.median(previous) if previous else None, window_seconds, policy.rise_ratio, len(points), count,
        policy.min_requests, max(0, now-first_seen), policy.observe_seconds,
        max(0, policy.observe_seconds-(now-first_seen)), decision.urgent,
        (time.monotonic()-started)*1000)
    return decision


def get_state(key):
    with db_cursor(dictionary=True) as (conn, cursor):
        cursor.execute(
            'SELECT *, TIMESTAMPDIFF(SECOND, last_sent_at, UTC_TIMESTAMP()) AS seconds_since_sent '
            'FROM alert_trend_state WHERE rule_uid=%s AND group_id=%s AND fingerprint=%s',
            key,
        )
        return cursor.fetchone()


def state_maid(state, group_id):
    """恢复持久化关联 ID；旧版已通知状态从原告警记录取回 MAID。"""
    if not state:
        return None
    payload = state.get('payload') or {}
    try:
        payload = json.loads(payload) if isinstance(payload, str) else payload
        maid = payload.get('_route_maids', {}).get(group_id)
        if maid:
            return maid
        if state.get('last_sent_at'):
            fingerprints = [a['fingerprint'] for a in payload.get('alerts', []) if a.get('fingerprint')]
            maid = get_maid_by_fingerprints(fingerprints, group_id=group_id)
            if maid:
                return maid
        if payload.get('alerts'):
            return route_maid(payload, group_id)
    except (ValueError, TypeError, AttributeError):
        logger.warning('event=trend.trace.invalid_payload group_id=%s', group_id)
    return None


def log_decision(key, decision):
    """保留每次路由决策，供试点复盘和后续模型评估。日志写入失败不影响发送。"""
    logger.info('event=trend.decision rule_uid=%s action=%s reason=%s value=%s urgent=%s severity=%s',
                key[0], decision.action, decision.reason, decision.value, decision.urgent,
                decision.notification_severity or 'original')
    try:
        with db_cursor() as (conn, cursor):
            cursor.execute(
                'INSERT INTO alert_trend_decision_log '
                '(rule_uid, group_id, fingerprint, action, metric_value, reason) '
                'VALUES (%s,%s,%s,%s,%s,%s)',
                (*key, decision.action, decision.value, decision.reason),
            )
            conn.commit()
    except Exception:
        logger.exception('趋势决策日志写入失败: %s', key)


def _execute_state(cursor, sql, params):
    """旧表没有 cancel_streak 时，去掉清零字段后执行原 SQL。"""
    try:
        cursor.execute(sql, params)
    except MySQLError as error:
        if error.errno != 1054 or 'cancel_streak=0, ' not in sql:
            raise
        cursor.execute(sql.replace('cancel_streak=0, ', ''), params)


def save_pending(key, config_id, data, first_seen, reason, *, keep_sent=False):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    delay = TREND_SENT_CHECK_SECONDS if keep_sent else TREND_CHECK_SECONDS
    with db_cursor() as (conn, cursor):
        _execute_state(cursor,
            '''INSERT INTO alert_trend_state
               (rule_uid, group_id, fingerprint, config_id, payload, status, first_seen, next_check, reason)
               VALUES (%s,%s,%s,%s,%s,'pending',%s,%s,%s)
               ON DUPLICATE KEY UPDATE cancel_streak=0, config_id=VALUES(config_id),
                 payload=IF(status!='resolved' AND JSON_EXTRACT(payload, '$._trend_last_notification_severity') IS NOT NULL,
                   JSON_SET(VALUES(payload), '$._trend_last_notification_severity',
                     JSON_EXTRACT(payload, '$._trend_last_notification_severity')), VALUES(payload)),
                 first_seen=VALUES(first_seen), next_check=VALUES(next_check), reason=VALUES(reason),
                 last_sent_at=IF(status='resolved', NULL, last_sent_at),
                 `last_value`=IF(status='resolved', NULL, `last_value`),
                 status=IF(status='sent' AND %s, 'sent', 'pending') ''',
            (*key, config_id, json.dumps(data, ensure_ascii=False),
             datetime.fromtimestamp(first_seen, timezone.utc).replace(tzinfo=None),
             now + timedelta(seconds=delay), reason, keep_sent),
        )
        conn.commit()
    logger.info('event=trend.state.%s rule_uid=%s next_check_seconds=%s reason=%s',
                'monitoring' if keep_sent else 'pending', key[0], delay, reason)


def mark_sent(key, value, reason, *, notification_severity=None):
    if notification_severity not in (None, 'p0', 'p1', 'original'):
        raise ValueError('通知等级无效')
    with db_cursor() as (conn, cursor):
        grade_sql = ("payload=JSON_SET(payload, '$._trend_last_notification_severity', %s), "
                     if notification_severity else '')
        _execute_state(cursor,
            "UPDATE alert_trend_state SET cancel_streak=0, status='sent', last_sent_at=UTC_TIMESTAMP(6), "
            "`last_value`=%s, next_check=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL %s SECOND), "
            + grade_sql + "reason=%s WHERE rule_uid=%s AND group_id=%s AND fingerprint=%s",
            (value, TREND_SENT_CHECK_SECONDS,
             *((notification_severity,) if notification_severity else ()), reason, *key),
        )
        conn.commit()
    logger.info('event=trend.state.sent rule_uid=%s value=%s reason=%s', key[0], value, reason)


def mark_resolved(key, reason):
    with db_cursor() as (conn, cursor):
        _execute_state(cursor,
            "UPDATE alert_trend_state SET cancel_streak=0, status='resolved', reason=%s "
            "WHERE rule_uid=%s AND group_id=%s AND fingerprint=%s",
            (reason, *key),
        )
        conn.commit()
    logger.info('event=trend.state.resolved rule_uid=%s reason=%s', key[0], reason)


def restore_sent(key, reason):
    """升级发送失败后指标不再恶化，保留此前已发送的事件状态。"""
    with db_cursor() as (conn, cursor):
        _execute_state(cursor,
            "UPDATE alert_trend_state SET cancel_streak=0, status='sent', "
            "next_check=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL %s SECOND), reason=%s "
            "WHERE rule_uid=%s AND group_id=%s AND fingerprint=%s AND status='pending'",
            (TREND_SENT_CHECK_SECONDS, reason, *key),
        )
        conn.commit()
    logger.info('event=trend.state.restore_sent rule_uid=%s reason=%s', key[0], reason)


def schedule_next(key, reason, delay=TREND_CHECK_SECONDS, *, cancel_streak=0):
    with db_cursor() as (conn, cursor):
        sql = (
            "UPDATE alert_trend_state SET cancel_streak=0, next_check=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL %s SECOND), reason=%s "
            "WHERE rule_uid=%s AND group_id=%s AND fingerprint=%s AND status IN ('pending','sent')"
        )
        params = (delay, reason, *key)
        if cancel_streak:
            sql = sql.replace('cancel_streak=0', 'cancel_streak=%s')
            params = (cancel_streak, *params)
        _execute_state(cursor, sql, params)
        conn.commit()
    logger.info('event=trend.recheck.schedule rule_uid=%s next_check_seconds=%s cancel_streak=%s reason=%s',
                key[0], delay, cancel_streak, reason)


def due_active(limit=50):
    with db_cursor(dictionary=True) as (conn, cursor):
        cursor.execute(
            "SELECT * FROM alert_trend_state WHERE status IN ('pending','sent') "
            "AND next_check<=UTC_TIMESTAMP(6) "
            "ORDER BY next_check LIMIT %s", (limit,),
        )
        return cursor.fetchall()


def duplicate_sent(state):
    if state['status'] != 'sent':
        return False
    seconds = state.get('seconds_since_sent')
    if seconds is not None:
        return 0 <= seconds < TREND_DEDUP_SECONDS
    sent_at = state.get('last_sent_at')
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return bool(sent_at and (now - sent_at).total_seconds() < TREND_DEDUP_SECONDS)
