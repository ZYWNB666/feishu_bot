"""按 Grafana 实际业务规则复查 TTFT。调度、静默校验和投递由 ttft_phone 负责。"""

import json
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

import requests

from config.config import Config
from feishu_utils import latency_impact, trend_gate

logger = logging.getLogger(__name__)

CHECK_SECONDS = 30
FAST_SECONDS = 180
# 分位数 -> 首张 P0 后等待时间、5 分钟最低请求量。显式业务流量条件优先。
POLICIES = {0.50: (300, 30), 0.90: (300, 50), 0.95: (300, 100), 0.99: (480, 300)}
_TITLE = re.compile(r'ttft|首响|首字延迟|time[_ -]to[_ -]first[_ -]token', re.I)
_BUCKET = re.compile(r'(?<![\w:])magik_model_ttft_ms_bucket\b')
_QUANTILE = re.compile(r'histogram_quantile\s*\(\s*(0?\.\d+)\s*,')
_ERRORS = (requests.RequestException, KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError)
_RULES = '/api/v1/provisioning/alert-rules'
# 调度线程以整份替换方式更新缓存。Webhook 路径只读，不等待任何 HTTP 请求。
_catalog = {}
_catalog_until = 0.
_catalog_retry = 0.
_live = {}
_live_until = 0.
_requested = set()


@dataclass(frozen=True)
class Decision:
    eligible: bool
    reason: str
    evidence: str = ''
    recovered: bool = False


@dataclass(frozen=True)
class Rule:
    datasource: str
    expression: str
    threshold: float
    quantile: float
    compound: bool
    traffic_guard: bool


def _grafana(path, params=None, *, proxy=False):
    token = ((Config.GRAFANA_API_KEY if proxy else Config.GRAFANA_RULES_READ_KEY)
             or Config.GRAFANA_API_KEY or Config.GRAFANA_RULES_READ_KEY)
    return trend_gate._request_json(Config.GRAFANA_API_URL.rstrip('/') + path, params=params,
                                    headers={'Authorization': f'Bearer {token}'})


def _parse(item):
    if item.get('isPaused') or (item.get('labels') or {}).get('severity') == 'phone':
        return None
    queries = {d['refId']: d for d in item['data']}
    condition = queries[item['condition']]['model']
    if condition.get('type') != 'threshold':
        return None
    source = queries[condition['expression']]
    expr = source['model'].get('expr') or ''
    evaluator = condition['conditions'][0]['evaluator']
    if evaluator['type'] != 'gt' or not _BUCKET.search(expr):
        return None
    threshold = float(evaluator['params'][0])
    quantile = _QUANTILE.search(expr)
    datasource = source.get('datasourceUid')
    if not quantile or not datasource or not math.isfinite(threshold) or threshold < 0:
        return None
    # 新会话洪峰 AND TTFT 返回新会话数。不能把这个值当成秒数与 0 做倍数比较。
    compound = threshold == 0 and 'magik_model_response_total' in expr and 'new_session' in expr
    if not compound and threshold <= 0:
        return None
    guarded = compound or 'magik_model_ttft_ms_count' in expr or 'magik_model_prompt_tokens_total' in expr
    return Rule(datasource, expr, threshold, float(quantile[1]), compound, guarded)


def refresh_catalog():
    """定时发现没有 TTFT 标题的复合规则。读取失败不清空旧索引，过期条目不可用于拨号。"""
    global _catalog, _catalog_until, _catalog_retry
    if (time.monotonic() < max(_catalog_until, _catalog_retry)
            or not (Config.GRAFANA_RULES_READ_KEY or Config.GRAFANA_API_KEY)):
        return
    try:
        items = _grafana(_RULES)
        if not isinstance(items, list):
            raise ValueError('invalid catalog')
        catalog = {}
        for item in items:
            try:
                rule = _parse(item)
                if rule:
                    catalog[item['uid']] = rule
            except _ERRORS:
                continue
        if catalog != _catalog:
            logger.info('event=ttft_phone.catalog rules=%d datasources=%d dry_run=%s',
                        len(catalog), len({r.datasource for r in catalog.values()}), Config.TTFT_PHONE_DRY_RUN)
        _catalog = catalog
        _catalog_until = time.monotonic() + 60
    except _ERRORS as exc:
        _catalog_retry = time.monotonic() + CHECK_SECONDS
        logger.warning('event=ttft_phone.catalog_failed error=%s', type(exc).__name__)


def catalog_rule(uid):
    """仅读当前缓存供调试展示，不额外请求 Grafana。"""
    return _catalog.get(uid) if time.monotonic() < _catalog_until else None


def matches(data):
    uid = trend_gate.rule_uid(data)
    if not uid:
        return False
    labels = data['alerts'][0].get('labels') or {}
    return bool(labels.get('tenant') and labels.get('model') and labels.get('severity') != 'phone'
                and (uid in _catalog or _TITLE.search(labels.get('alertname') or '') or _TITLE.search(uid)))


def _runtime(uid):
    """同一轮多个 MAID 共用 Grafana 实例快照，只保留业务 TTFT 部分。"""
    global _live, _live_until, _requested
    if time.monotonic() >= _live_until or uid not in _requested:
        uids = set(_catalog) | {uid}
        _live = {}
        _requested = uids
        _live_until = time.monotonic() + 10
        body = _grafana('/api/prometheus/grafana/api/v1/rules', {'rule_uid': sorted(uids)})
        if body.get('status') != 'success':
            raise ValueError('Grafana runtime unavailable')
        _live = {r['uid']: (r, float(group['interval'])) for group in body['data']['groups']
                 for r in group['rules'] if r.get('uid') in uids}
    return _live[uid]


def _dimensions(labels):
    return {k: labels[k] for k in ('tenant', 'model', 'ep') if labels.get(k)}


def _timestamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timestamp missing timezone')
    return dt.timestamp()


def _instance(data, now):
    rule, interval = _runtime(trend_gate.rule_uid(data))
    alert = data['alerts'][0]
    evaluated = _timestamp(rule['lastEvaluation'])
    # now 取自发起查询前。请求在评估周期边界返回时，lastEvaluation 可能领先几秒。
    if (rule.get('health') != 'ok' or rule.get('lastError') or rule.get('isPaused')
            or not -5 <= now - evaluated <= 2 * interval or evaluated < _timestamp(alert['startsAt'])):
        return 'stale_or_unhealthy'
    dimensions = _dimensions(alert['labels'])
    instances = [a for a in rule['alerts'] if _dimensions(a.get('labels') or {}) == dimensions]
    if len(instances) != 1:
        return 'missing_or_ambiguous'
    state = instances[0]['state'].lower()
    if state in ('alerting', 'firing') and rule['state'] == 'firing':
        return 'active'
    return state


def confirmed_normal(data):
    """丢失 resolved 时的保守对账。Recovering 和 Normal (NoData) 都不能解除电话锁。"""
    try:
        return _instance(data, time.time()) == 'normal'
    except _ERRORS:
        return False


def _samples(rule, expr, times, dimensions=None):
    """执行原规则的数据源，不把其他租户的数据源悄悄替换成默认 VM。"""
    start, end = times
    if rule.datasource == Config.TTFT_VM_DATASOURCE_UID and Config.VM_QUERY_URL:
        series = trend_gate._vm_query(expr, start=start, end=end, step=CHECK_SECONDS)
    else:
        uid = quote(rule.datasource, safe='')
        body = _grafana(f'/api/datasources/proxy/uid/{uid}/api/v1/query_range',
                        {'query': expr, 'start': start, 'end': end, 'step': CHECK_SECONDS}, proxy=True)
        series = body['data']['result']
    if dimensions:
        series = [s for s in series if _dimensions(s['metric']) == dimensions]
    if len(series) != 1 or len(series[0]['values']) != 2:
        raise ValueError('absent or ambiguous samples')
    values = []
    for expected, (ts, value) in zip(times, series[0]['values']):
        value = float(value)
        if not (abs(float(ts) - expected) <= 1 and math.isfinite(value) and value >= 0):
            raise ValueError('invalid sample')
        values.append(value)
    return values


def _increase(source, window):
    # 输出采样时间可能是当前时间，即使输入已停采。因此另行校验原始 counter。
    return (f'(increase({source}[{window}]) and (timestamp({source}) >= time() - 30) '
            f'and (resets({source}[{window}]) == 0))')


def _slow_counts(rule, selector, times):
    # 逐序列配对后再求和。缺少精确 100 秒桶时不会把其全部流量误作慢请求。
    prefix = 'magik_model_ttft_ms_bucket{' + selector + ',le'
    total = _increase(prefix + '="+Inf"}', '2m')
    fast = _increase(prefix + '=~"100000([.]0+)?"}', '2m')
    return _samples(rule, f'sum({total} - ignoring(le) {fast})', times)


def evaluate(data, first_p0, now, active_since=None):
    """两个相隔 30 秒的快照必须都仍超过该业务阈值，并由同一升级条件确认。"""
    if not matches(data):
        return Decision(False, 'not_ttft')
    uid = trend_gate.rule_uid(data)
    age = now - first_p0
    end = int(now) - latency_impact.SNAPSHOT_LAG_SECONDS
    times = (end - CHECK_SECONDS, end)
    if age < FAST_SECONDS or times[0] < (active_since or first_p0):
        return Decision(False, 'waiting')
    try:
        state = _instance(data, now)
        if state != 'active':
            return Decision(False, state, recovered=state == 'normal')
        rule = _catalog.get(uid) if time.monotonic() < _catalog_until else None
        if not rule:
            item = _grafana(_RULES + '/' + quote(uid, safe=''))
            rule = _parse(item) if item.get('uid') == uid else None
        if not rule:
            return Decision(False, 'unsupported_or_paused')
        dimensions = _dimensions(data['alerts'][0]['labels'])
        values = _samples(rule, rule.expression, times, dimensions)
        if min(values) <= rule.threshold:
            return Decision(False, 'metric_below_threshold')
        selector = ','.join(f'{k}={json.dumps(v, ensure_ascii=False)}' for k, v in dimensions.items())
        traffic = _increase('magik_model_ttft_ms_count{' + selector + '}', '5m')
        # 请求计数器与桶可能分开采集。原始延迟桶停止采集时，长窗口仍可能返回旧数据。
        total = 'magik_model_ttft_ms_bucket{' + selector + ',le="+Inf"}'
        requests_5m = min(_samples(rule, f'sum({traffic}) and (min(timestamp({total})) >= time() - 30)', times))
        if requests_5m <= 0:
            return Decision(False, 'no_traffic')
        timeout, minimum = POLICIES.get(rule.quantile, (300, 50))
        volume_ok = rule.traffic_guard or requests_5m >= minimum
        unit = '秒' if re.search(r'/\s*1000\b', rule.expression) else '毫秒'
        evidence = (f'P0 已持续 {int(age)} 秒，连续两次复查达标。'
                    + ('新会话洪峰且首响劣化' if rule.compound else
                       f'TTFT P{rule.quantile * 100:g} 当前 {values[-1]:.2f} {unit}，规则阈值 {rule.threshold:g} {unit}'))
        if rule.compound or (age >= timeout and volume_ok):
            return Decision(True, 'persistent', evidence)
        if volume_ok and min(values) >= 2 * rule.threshold:
            return Decision(True, 'relative', evidence + '，持续达到阈值 2 倍')
        slow = _slow_counts(rule, selector, times)
        if min(slow) >= 100:
            return Decision(True, 'absolute', evidence + f'，最近两分钟首响超过 100 秒约 {slow[-1]:.0f} 次')
        return Decision(False, 'waiting' if volume_ok else 'low_traffic')
    except _ERRORS as exc:
        logger.warning('event=ttft_phone.evaluation_failed rule_uid=%s error=%s', uid, type(exc).__name__)
        return Decision(False, 'unavailable')
