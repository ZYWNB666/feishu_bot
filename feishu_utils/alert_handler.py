#!/usr/bin/env python3
"""
告警处理模块
处理来自 Alertmanager 的告警请求

优化点：
- 去重缓存改用 BoundedTTLCache（带容量上限，防内存无限增长）
- 魔法数字/字符串统一引用 config.constants
- 缓存清理与去重检查原子化（mark 操作）
"""

import hashlib
import json
import logging
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from config.config import Config
from config.constants import (
    ALERT_DEDUP_TTL,
    ALERT_LABEL_DEDUP_TTL,
    ALERT_DEDUP_CACHE_MAXSIZE,
    RESOLVED_DEDUP_TTL,
)
from utils.bounded_cache import BoundedTTLCache
from feishu_utils import ttft_phone, ttft_debug
from utils.alert_trace import traced_request, traced_route, route_maid, set_maid, contextual_target, diagnostic_json, route_context

# ── 告警去重缓存（基于 fingerprint+status 哈希）──
# 使用带容量上限的 TTL 缓存，防止长时间运行后内存无限增长
_alert_dedup_cache = BoundedTTLCache(maxsize=ALERT_DEDUP_CACHE_MAXSIZE, ttl=ALERT_DEDUP_TTL)
_alert_dedup_lock = threading.Lock()  # 保留锁用于跨缓存的原子操作（如双向清除）

# ── resolved 去重缓存（30 分钟 TTL，覆盖多个 Grafana repeat_interval 周期）──
_resolved_dedup_cache = BoundedTTLCache(maxsize=ALERT_DEDUP_CACHE_MAXSIZE, ttl=RESOLVED_DEDUP_TTL)
_resolved_dedup_lock = threading.Lock()

# ── alertname+labels 维度去重缓存 ──
# Grafana 不同评估周期的 fingerprint 可能不同（value 变化导致），
# 单靠 fingerprint 去重无法拦截"同一告警规则重复触发"的情况。
# 额外维护一个基于 alertname + group_id 的去重维度，
# TTL 与 ALERT_DEDUP_TTL 一致，确保同一告警在冷却期内不重复发送。
_alert_label_dedup_cache = BoundedTTLCache(maxsize=ALERT_DEDUP_CACHE_MAXSIZE, ttl=ALERT_LABEL_DEDUP_TTL)
_alert_label_dedup_lock = threading.Lock()

# 进程内记录持续告警的夜间次数，收到恢复后清除；北京时间跨天重置。
_night_phone_counts = BoundedTTLCache(maxsize=ALERT_DEDUP_CACHE_MAXSIZE, ttl=float('inf'))
_night_phone_lock = threading.Lock()


def _night_phone_key(data: dict, group_id: str) -> tuple:
    # 同规则的多实例可能被聚合，保持与单实例的规则标识一致。
    rule = trend_gate.rule_uid({'alerts': data.get('alerts', [])[:1]}) or extract_alertname(data)
    return rule, group_id


def _reset_night_phone_for_resolved(data: dict, group_id: str) -> None:
    """聚合告警需全部实例恢复才重置，部分恢复保留其他实例的累计次数。"""
    key = _night_phone_key(data, group_id)
    with _night_phone_lock:
        state = _night_phone_counts.get(key)
        if state is None:
            return
        active = state['active'] - set(extract_fingerprints(data))
        if active:
            _night_phone_counts.set(key, dict(state, active=active))
        else:
            _night_phone_counts.pop(key, None)


def _night_phone_degradation_reason(data: dict, group_id: str) -> str | None:
    """去重后调用；持续告警累计当日夜间次数，恢复或北京时间跨天后重新开始。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    key = _night_phone_key(data, group_id)
    with _night_phone_lock:
        state = _night_phone_counts.get(key)
        if state is None or state.get('date') != now.date():
            state = {'count': 0, 'active': set()}
        active = state['active'] | {a['fingerprint'] for a in data.get('alerts', [])
                                    if a.get('status') == 'firing' and a.get('fingerprint')}
        count = min(state['count'] + int(now.hour < 8), 4)
        _night_phone_counts.set(key, {'count': count, 'active': active, 'date': now.date()})
    if now.hour >= 8:
        return None
    logger.info('event=phone.night group_id=%s rule=%s count=%s downgraded=%s',
                group_id, key[0], count, count <= 3)
    if count <= 3:
        return f'北京时间 00:00–08:00 夜间第 {count} 次电话告警，已降级为 P0；第 4 次起电话通知'
    return None


def _make_dedup_key(data: dict) -> str:
    """用所有 firing alert 的 fingerprint 生成去重 key（仅用于 firing 批次）"""
    pairs = sorted(
        a.get('fingerprint', '')
        for a in data.get('alerts', [])
        if a.get('status') == 'firing'
    )
    raw = json.dumps(pairs, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode()).hexdigest()


def _make_label_dedup_key(data: dict, group_id: str) -> str:
    """用 alertname + group_id 生成语义级去重 key（仅用于 firing 批次）。

    fingerprint 去重只能拦截 Grafana repeat_interval 的完全相同重发，
    但不同评估周期因 value 变化导致 fingerprint 不同时，同一告警仍会重复发送。
    本 key 基于 alertname + group_id，确保同一告警规则在同一群组的冷却期内不重复。
    """
    alertname = ''
    common_labels = data.get('commonLabels', {})
    if isinstance(common_labels, dict):
        alertname = common_labels.get('alertname', '')
    if not alertname:
        alerts = data.get('alerts', [])
        if alerts:
            alertname = alerts[0].get('labels', {}).get('alertname', '')
    identity = {'alertname': alertname, 'group_id': group_id}
    if ttft_phone.matches(data):
        labels = data['alerts'][0]['labels']
        identity['ttft_scope'] = [labels.get(k) for k in ('tenant', 'model', 'ep')]
    phone_key = _phone_integration_key_override(data)
    if phone_key:
        identity['phone_integration_key'] = phone_key
    channel_id = _phone_channel_id_override(data)
    if channel_id:
        identity['phone_channel_id'] = channel_id
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode()).hexdigest()


def _is_all_resolved(data: dict) -> bool:
    """判断是否为纯 resolved 批次。

    关键：必须同时满足两个条件：
    1. 原始顶层 status='resolved'（Grafana 主动发送的恢复通知）
    2. 所有 alert 的 status 都是 resolved

    当 Grafana 未开启恢复通知时，顶层 status='firing'，即使批次中混有 resolved
    实例（或拆分后产生的 resolved 子批次），也不应触发恢复通知路径。
    """
    original_status = data.get('_original_status', data.get('status', ''))
    alerts = data.get('alerts', [])
    return (original_status == 'resolved'
            and bool(alerts)
            and all(a.get('status') == 'resolved' for a in alerts))


def _clear_dedup_for_resolved(data: dict) -> None:
    """resolved 批次到来时，清除对应 fingerprint 组合的 firing 去重缓存
    防止 firing→resolved→firing 在 5 分钟内第二次 firing 被拦截"""
    # 用 resolved 批次的 fingerprint 重建一个假设的 firing key——即如果这些指纹全部 firing 时的 key
    pairs = sorted(a.get('fingerprint', '') for a in data.get('alerts', []))
    raw = json.dumps(pairs, ensure_ascii=False, sort_keys=True)
    key = hashlib.md5(raw.encode()).hexdigest()
    _alert_dedup_cache.pop(key, None)


def _make_resolved_dedup_key(data: dict) -> str:
    """用所有 resolved alert 的 fingerprint 生成 resolved 去重 key"""
    pairs = sorted(
        a.get('fingerprint', '')
        for a in data.get('alerts', [])
        if a.get('status') == 'resolved'
    )
    raw = json.dumps(pairs, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode()).hexdigest()


def _clear_resolved_dedup_for_firing(data: dict) -> None:
    """firing 批次到来时，清除对应 fingerprint 的 resolved 去重缓存
    防止 resolved→firing→resolved 在 30 分钟内第二次 resolved 被拦截"""
    pairs = sorted(
        a.get('fingerprint', '')
        for a in data.get('alerts', [])
        if a.get('status') == 'firing'
    )
    raw = json.dumps(pairs, ensure_ascii=False, sort_keys=True)
    key = hashlib.md5(raw.encode()).hexdigest()
    _resolved_dedup_cache.pop(key, None)


def _is_duplicate(key: str, cache: BoundedTTLCache = None,
                  lock: threading.Lock = None,
                  ttl: int = ALERT_DEDUP_TTL) -> bool:
    """通用去重检查，支持自定义缓存、锁和 TTL。

    使用 BoundedTTLCache.mark() 原子化"检查并标记"操作，避免 check-then-set 竞态。
    注意：BoundedTTLCache 在构造时已绑定 TTL，此处的 ttl 参数仅用于兼容旧签名，
    实际以缓存自身的 TTL 为准。

    Args:
        key: 去重 key
        cache: 缓存实例，默认使用 _alert_dedup_cache
        lock: 线程锁（保留用于跨缓存原子操作），默认使用 _alert_dedup_lock
        ttl: 兼容旧签名的 TTL 参数（实际以 cache 自身 TTL 为准）
    """
    if cache is None:
        cache = _alert_dedup_cache
    if lock is None:
        lock = _alert_dedup_lock
    # mark 内部已加锁，此处 lock 仅用于语义保留与跨缓存场景
    return cache.mark(key)


def _evict_dedup(key: str, cache: BoundedTTLCache = None, lock: threading.Lock = None) -> None:
    """撤销去重缓存中的 key，用于处理失败后允许 Grafana 重试。

    _is_duplicate() 在处理前就写入缓存，若处理失败（无匹配配置、发送异常等），
    缓存残留会阻止 Grafana 的后续重试投递，导致恢复告警永久丢失。
    本函数在各失败返回路径调用，撤销对应的缓存条目。
    """
    if cache is None:
        cache = _alert_dedup_cache
    if lock is None:
        lock = _alert_dedup_lock
    if not key:
        return
    cache.pop(key, None)
from alerts_format.flashcat_utils import (
    get_oncall_open_ids,
    phone_integration_key_override as _phone_integration_key_override,
    phone_channel_id_override as _phone_channel_id_override,
    phone_destination,
    send_phone_alert,
    get_channel_grafana_integration_key,
    create_phone_incident,
    create_phone_incident_from_event,
    probe_flashcat_api,
)
from alerts_format.alert_json_format import (
    extract_all_labels,
    extract_alertids,
    extract_alertname,
    extract_alert_raw,
    extract_fingerprints,
    alert_data_api,
)
from alerts_format.db_utils import (
    get_alert_config_by_labels,
    get_alert_config_by_alertid
)
from alerts_format.savedb import (
    update_message_id,
    update_incident_id,
    save_card_content,
    get_card_content,
    get_message_id_by_fingerprint,
    get_alerttime_by_fingerprint,
    get_all_fingerprints_by_fingerprint,
    get_maid_by_fingerprints,
)
from feishu_utils.event_handler import alert_to_feishu
from feishu_utils.alert_card_biz import build_biz_firing_card
from feishu_utils.resolved_card import build_resolved_card, card_update_lock, mention_names
from feishu_utils import trend_gate

logger = logging.getLogger(__name__)


def _split_by_alert(data: dict) -> list:
    """
    将批量 payload 拆分为单条 alert 的子 payload 列表，用于独立路由。

    当 Grafana 将多个不同 tenant 的告警打包到同一批次时，commonLabels 中不含 tenant，
    导致 extract_all_labels 只能取第一条 alert 的 tenant 进行路由，造成路由错误。
    拆分后每条 alert 独立路由，避免被错误投递到其他群组。

    关键：记录原始批次的顶层 status。Grafana 未开启恢复通知时，顶层 status='firing'，
    批次中可能混有 resolved 实例。拆分后这些 resolved 子批次不应触发恢复通知。
    """
    alerts = data.get('alerts', [])
    if len(alerts) <= 1:
        return [data]
    # 记录原始顶层状态（Grafana webhook 顶层 status：firing / resolved）
    original_status = data.get('status', '')
    sub_payloads = []
    for alert in alerts:
        sub = dict(data)
        sub.pop('_route_maids', None)
        sub['alerts'] = [alert]
        # 保留原始顶层状态，供 _is_all_resolved 判断使用
        sub['_original_status'] = original_status
        # 用该 alert 自身的 labels 覆盖 commonLabels，保证路由时拿到正确的 tenant 等标签
        sub['commonLabels'] = {k: v for k, v in alert.get('labels', {}).items()}
        sub_payloads.append(sub)
    return sub_payloads


def _group_and_aggregate_by_alertname(sub_payloads: list) -> list:
    """将拆分后的子 payload 按 alertname 聚合，同 alertname 的 firing 子 payload 合并为一个批次。

    解决问题：Grafana 将同一告警规则下多个 pod 的实例打包到同一批次，
    拆分后每个 pod 独立路由导致发送多条卡片。聚合后同 alertname 的 firing
    实例合并为一张卡片发送。

    仅聚合 firing 子批次；resolved 子批次（原始顶层 status=resolved）保持独立。
    """
    firing_groups: dict = {}   # 聚合键 -> [sub_payload, ...]
    resolved_payloads: list = []

    for sub in sub_payloads:
        original_status = sub.get('_original_status', '')
        alert_status = sub.get('alerts', [{}])[0].get('status', '')

        # 只有原始顶层 status=resolved 的 resolved 子批次才走恢复通知路径，保持独立
        if original_status == 'resolved' and alert_status == 'resolved':
            resolved_payloads.append(sub)
            continue

        # firing 子批次（含原始顶层 firing 中的 resolved 实例）按 alertname + tenant 聚合
        # 仅 alertname 相同但 tenant 不同时不能合并，否则路由匹配会只取第一条 alert
        # 的 tenant，导致另一个 tenant 的告警被路由到错误的群组。
        alertname = sub.get('commonLabels', {}).get('alertname', '')
        tenant = sub.get('commonLabels', {}).get('tenant', '')
        if not alertname:
            # 无 alertname 无法聚合，保持独立
            firing_groups.setdefault(f'__no_name_{id(sub)}', []).append(sub)
        else:
            # 不同电话 webhook 配置必须独立发送，避免聚合后使用首条实例的配置。
            phone_key = _phone_integration_key_override(sub)
            group_key = (alertname, tenant, phone_key, _phone_channel_id_override(sub))
            firing_groups.setdefault(group_key, []).append(sub)

    aggregated = []
    for name, group in firing_groups.items():
        if len(group) == 1:
            aggregated.append(group[0])
        else:
            # 合并同 alertname 的子 payload
            merged = dict(group[0])
            merged.pop('_route_maids', None)
            merged['alerts'] = []
            for sub in group:
                merged['alerts'].extend(sub.get('alerts', []))
            # 合并 commonLabels：取所有子批次的交集（相同 key 且相同 value 才保留），
            # 避免首个子批次的特有标签（如不同 model）被误当作公共标签
            sub_label_dicts = [sub.get('commonLabels', {}) for sub in group]
            merged_common = {}
            if sub_label_dicts:
                first = sub_label_dicts[0]
                for k, v in first.items():
                    if all(d.get(k) == v for d in sub_label_dicts[1:]):
                        merged_common[k] = v
            merged['commonLabels'] = merged_common
            # 标记为已聚合，防止递归调用 process_alert_request 时再次拆分
            merged['_aggregated'] = True
            aggregated.append(merged)

    return aggregated + resolved_payloads


@traced_request
def process_alert_request(data, feishu_client):
    """在退出请求上下文前记录最终状态，方便用 MAID 查到 HTTP 处理结果。"""
    result, status = _process_alert_request(data, feishu_client)
    logger.info('event=alert.request.complete http_status=%s', status)
    return result, status


def _process_alert_request(data, feishu_client):
    """
    处理告警请求
    
    Args:
        data: 告警请求数据
        feishu_client: 飞书客户端实例
    
    Returns:
        tuple: (response_dict, status_code)
    """
    try:
        active_dedup_key = None
        active_dedup_cache = None
        active_dedup_lock = None

        # 参数验证
        if not data:
            logger.error("请求体不能为空")
            return {"code": 400, "msg": "请求体不能为空"}, 400

        # 若批次中含多条 alert，拆分为单条子 payload 分别路由，再按 alertname 聚合
        # 已聚合的批次（_aggregated=True）跳过拆分，直接走单批次处理流程
        sub_payloads = _split_by_alert(data) if not data.get('_aggregated') else [data]
        if len(sub_payloads) > 1:
            # 趋势试点必须逐实例判断；其他规则继续按原逻辑聚合。
            trend_subs, normal_subs = [], []
            for sub in sub_payloads:
                try:
                    _find_alert_configs(sub)
                except Exception:
                    # 预先关联日志失败不终止整批；子请求按原有路径报告路由错误。
                    normal_subs.append(sub)
                    continue
                (trend_subs if trend_gate.is_enabled_for(sub) or ttft_phone.matches(sub) else normal_subs).append(sub)
            sub_payloads = trend_subs + _group_and_aggregate_by_alertname(normal_subs)
            all_responses = []
            all_failed = 0
            all_total = 0
            for sub in sub_payloads:
                resp, child_status = _process_alert_request(sub, feishu_client)
                summary = resp.get('summary', {})
                child_total = summary.get('total') or len(resp.get('data', [])) or 1
                if 'failed' in summary:
                    child_failed = summary['failed']
                elif child_status >= 400 or resp.get('code', 0) >= 400:
                    child_failed = child_total
                else:
                    child_failed = sum(
                        1 for item in resp.get('data', [])
                        if item.get('success') is False
                    )
                all_total += child_total
                all_failed += child_failed
                if 'data' in resp:
                    all_responses.extend(resp['data'])
            success_count = all_total - all_failed
            logger.info('event=alert.batch.complete alerts=%s batches=%s routes=%s failed=%s',
                        len(data.get('alerts', [])), len(sub_payloads), all_total, all_failed)
            all_routes_failed = all_total > 0 and all_failed == all_total
            return {
                "code": 500 if all_routes_failed else 0,
                "msg": (
                    "所有路由发送失败"
                    if all_routes_failed
                    else "success" if all_failed == 0
                    else f"部分成功 ({success_count}/{all_total})"
                ),
                "data": all_responses,
                "summary": {"total": all_total, "success": success_count, "failed": all_failed}
            }, 500 if all_routes_failed else 200

        # 恢复一到即暂停电话，包括重复 webhook 和原 P0 卡更新失败的情况。
        if ttft_phone.matches(data) and data['alerts'][0].get('status') == 'resolved':
            ttft_phone.record_recovery(data)

        # 先确定目标群和 MAID，使筛选、去重和查询日志也能按 MAID 检索。
        configs = _find_alert_configs(data)
        logger.info('event=alert.received status=%s alerts=%s routes=%s',
                    data.get('status'), len(data.get('alerts', [])), len(configs))
        for alert in data.get('alerts', []):
            logger.info('event=alert.detail 告警详情=%s', diagnostic_json({
                key: alert.get(key) for key in (
                    'status', 'fingerprint', 'labels', 'annotations', 'values', 'valueString',
                    'startsAt', 'endsAt', 'generatorURL')
            }))
        logger.debug('event=alert.payload 接收内容=%s', diagnostic_json({
            k: v for k, v in data.items() if not k.startswith('_')
        }))
        if trend_gate.is_enabled_for(data):
            return _process_trend_request(data, feishu_client, configs=configs)

        # 去重逻辑（第一层：fingerprint 级别）：
        # - firing 批次：5 分钟内相同 fingerprint 组合只处理一次（防 Grafana repeat_interval 重复投递）
        # - resolved 批次：30 分钟内相同 fingerprint 组合只处理一次（防 Grafana repeat_interval 重复投递恢复通知）
        # - 双向清除：resolved 到来时清 firing 缓存（防 firing→resolved→firing 漏发），
        #   firing 到来时清 resolved 缓存（防 resolved→firing→resolved 漏发恢复通知）
        if _is_all_resolved(data):
            _clear_dedup_for_resolved(data)
            resolved_key = _make_resolved_dedup_key(data)
            if _is_duplicate(resolved_key, cache=_resolved_dedup_cache,
                             lock=_resolved_dedup_lock, ttl=RESOLVED_DEDUP_TTL):
                logger.info("恢复告警重复，已跳过 (resolved_dedup_key=%s)", resolved_key)
                return {"code": 0, "msg": "duplicate, skipped"}, 200
            active_dedup_key = resolved_key
            active_dedup_cache = _resolved_dedup_cache
            active_dedup_lock = _resolved_dedup_lock
        else:
            # firing 到来时清除对应 fingerprint 的 resolved 缓存
            _clear_resolved_dedup_for_firing(data)
            dedup_key = _make_dedup_key(data)
            if _is_duplicate(dedup_key):
                logger.info("告警重复，已跳过 (dedup_key=%s)", dedup_key)
                return {"code": 0, "msg": "duplicate, skipped"}, 200
            active_dedup_key = dedup_key
            active_dedup_cache = _alert_dedup_cache
            active_dedup_lock = _alert_dedup_lock

        # 未找到任何配置，返回404
        if not configs:
            logger.error("未找到任何匹配的告警配置")
            _evict_dedup(active_dedup_key, cache=active_dedup_cache, lock=active_dedup_lock)
            return {
                "error": "未找到匹配的告警配置",
                "alertids": extract_alertids(data),
                "labels": extract_all_labels(data)
            }, 404
        
        # 提取 alertname 作为标题
        alertname = extract_alertname(data)

        # resolved 批次到来时，清除对应的语义去重缓存
        # 防止 firing→resolved→firing 中第二轮 firing 被语义去重拦截
        if _is_all_resolved(data):
            for config_row in configs:
                gid = config_row.get('group_id', '')
                label_key = _make_label_dedup_key(data, gid)
                _evict_dedup(label_key, cache=_alert_label_dedup_cache,
                             lock=_alert_label_dedup_lock)

        # 去重逻辑（第二层：alertname+group_id 语义级别，仅 firing）
        # fingerprint 去重只能拦截完全相同的重发，但 Grafana 不同评估周期
        # 因 value 变化导致 fingerprint 不同时，同一告警仍会重复发送。
        # 此处基于 alertname+group_id 做语义去重，确保同一告警规则在同一群组
        # 的冷却期内不重复发送。
        label_keys_to_evict = []
        label_dedup_skipped = set()  # 被语义去重跳过的 config 索引集合
        if not _is_all_resolved(data):
            for idx, config_row in enumerate(configs):
                gid = config_row.get('group_id', '')
                label_key = _make_label_dedup_key(data, gid)
                if _is_duplicate(label_key, cache=_alert_label_dedup_cache,
                                 lock=_alert_label_dedup_lock, ttl=ALERT_LABEL_DEDUP_TTL):
                    logger.info("告警语义重复 (alertname='%s', group_id='%s')，跳过该路由",
                                alertname, gid)
                    label_dedup_skipped.add(idx)
                else:
                    label_keys_to_evict.append(label_key)
            if len(label_dedup_skipped) == len(configs):
                # 所有路由都命中语义去重，跳过整个批次
                _evict_dedup(active_dedup_key, cache=active_dedup_cache, lock=active_dedup_lock)
                return {"code": 0, "msg": "duplicate (alertname), skipped"}, 200
        
        # 处理每个匹配的配置
        responses = []
        failed_count = 0
        
        # 有效路由数 = 总路由数 - 被语义去重跳过的路由数
        effective_total = len(configs) - len(label_dedup_skipped)
        logger.info("开始处理告警，共匹配 %d 个路由（%d 个被语义去重跳过）",
                    len(configs), len(label_dedup_skipped))
        
        for idx, config_row in enumerate(configs):
            if idx in label_dedup_skipped:
                continue
            try:
                logger.info("处理路由 [%d/%d]: group_id=%s", 
                           idx + 1, len(configs), config_row.get('group_id'))
                
                # 处理单个配置的告警
                response = _process_single_alert_config(
                    data, 
                    config_row, 
                    alertname, 
                    feishu_client
                )
                
                if response:
                    responses.append(response)
                else:
                    # 记录失败但继续处理其他路由
                    failed_count += 1
                    logger.error("路由 [%d/%d] 发送失败: group_id=%s", 
                               idx + 1, len(configs), config_row.get('group_id'))
                    responses.append({
                        'alert_id': config_row.get('alert_id'),
                        'group_id': config_row.get('group_id'),
                        'success': False,
                        'error': '发送失败'
                    })
                    
            except Exception as e:
                # 记录异常但继续处理其他路由
                failed_count += 1
                logger.error("路由 [%d/%d] 处理异常: %s", idx + 1, len(configs), str(e), exc_info=True)
                responses.append({
                    'alert_id': config_row.get('alert_id'),
                    'group_id': config_row.get('group_id'),
                    'success': False,
                    'error': str(e)
                })
        
        # 统计结果
        success_count = effective_total - failed_count
        logger.info("告警处理完成: 成功 %d/%d, 失败 %d/%d", 
                   success_count, effective_total, failed_count, effective_total)
        
        # 如果所有路由都失败，撤销所有去重缓存以允许 Grafana 重试
        if effective_total > 0 and failed_count == effective_total:
            logger.error("所有路由发送失败，撤销去重缓存以允许 Grafana 重试 (key=%s)", active_dedup_key)
            _evict_dedup(active_dedup_key, cache=active_dedup_cache, lock=active_dedup_lock)
            for lk in label_keys_to_evict:
                _evict_dedup(lk, cache=_alert_label_dedup_cache, lock=_alert_label_dedup_lock)
            return {
                "code": 500, 
                "msg": "所有路由发送失败", 
                "data": responses
            }, 500
        
        # 如果部分成功，返回200但包含失败信息
        return {
            "code": 0, 
            "msg": "success" if failed_count == 0 else f"部分成功 ({success_count}/{effective_total})",
            "data": responses,
            "summary": {
                "total": effective_total,
                "success": success_count,
                "failed": failed_count
            }
        }, 200
        
    except Exception as e:
        logger.error("处理告警请求失败: %s", e, exc_info=True)
        _evict_dedup(active_dedup_key, cache=active_dedup_cache, lock=active_dedup_lock)
        return {"code": 500, "msg": str(e)}, 500


def _find_alert_configs(data):
    """查找路由并提前分配 MAID；日志只打印必要字段，不输出整行配置。"""
    labels = extract_all_labels(data)
    configs = get_alert_config_by_labels(labels) if labels else []
    matched_by = 'labels' if configs else 'alertid'
    fallback_alertids = []
    if not configs:
        configs = []
        fallback_alertids = extract_alertids(data)
        for alertid in fallback_alertids:
            row = get_alert_config_by_alertid(alertid)
            if row:
                configs.append(row)
    for row in configs:
        group_id = row.get('group_id', '')
        if group_id not in data.get('_route_maids', {}):
            previous = None
            if trend_gate.rule_uid(data) and trend_gate.trends_enabled():
                try:
                    state = trend_gate.get_state(trend_gate.state_key(data, group_id))
                    if state and (state['status'] in ('pending', 'sent') or _is_all_resolved(data)):
                        previous = trend_gate.state_maid(state, group_id)
                except Exception:
                    logger.exception('读取告警的趋势 MAID 失败: group_id=%s', group_id)
            if not previous and _is_all_resolved(data):
                previous = get_maid_by_fingerprints(extract_fingerprints(data), group_id=group_id)
            if previous:
                data.setdefault('_route_maids', {})[group_id] = previous
        route_maid(data, group_id)
    if not configs:
        route_maid(data, 'unrouted')
    logger.info('event=route.match alertname=%s config_ids=%s groups=%s',
                extract_alertname(data), [r.get('id') for r in configs],
                [r.get('group_id') for r in configs])
    logger.info('event=route.lookup 标签=%s alertid回退候选=%s 匹配方式=%s 匹配路由数=%s',
                diagnostic_json(labels), diagnostic_json(fallback_alertids),
                matched_by if configs else 'none', len(configs))
    for row in configs:
        with route_context(data, row.get('group_id', '')):
            logger.info('event=route.detail 命中路由=%s', diagnostic_json({
                k: row.get(k) for k in ('id', 'alert_id', 'group_id', 'project', 'label_rules',
                                       'rank', 'oncall_sync', 'template_type', 'trend_policy')
            }))
    if not configs:
        logger.warning('event=route.unmatched 标签未匹配群路由，alertid回退也无结果；本次不会发送通知')
    return configs


@traced_route
def _process_normal_trend_route(data, config_row, alertname, feishu_client):
    """趋势入口的普通路由保留同群同名冷却；失败撤销标记，恢复清除冷却。"""
    group_id = config_row.get('group_id', '')
    label_key = _make_label_dedup_key(data, group_id)
    resolved = _is_all_resolved(data)
    if resolved:
        _evict_dedup(label_key, cache=_alert_label_dedup_cache, lock=_alert_label_dedup_lock)
    elif _is_duplicate(label_key, cache=_alert_label_dedup_cache,
                       lock=_alert_label_dedup_lock, ttl=ALERT_LABEL_DEDUP_TTL):
        logger.info("趋势入口普通路由语义重复，跳过: alertname=%s group_id=%s", alertname, group_id)
        return {'group_id': group_id, 'success': True, 'skipped': True,
                'reason': '同群同名告警冷却中'}
    response = None
    try:
        response = _process_single_alert_config(data, config_row, alertname, feishu_client)
        return response
    finally:
        if not resolved and (not response or not response.get('success')):
            _evict_dedup(label_key, cache=_alert_label_dedup_cache, lock=_alert_label_dedup_lock)


def _process_trend_request(data, feishu_client, configs=None):
    """试点规则的逐路由决策；观察中的告警不进入旧的内存去重缓存。"""
    configs = _find_alert_configs(data) if configs is None else configs
    if not configs:
        return {"error": "未找到匹配的告警配置"}, 404

    alertname = extract_alertname(data)
    responses = []
    failed = 0
    for config_row in configs:
        key = trend_gate.state_key(data, config_row['group_id'])
        try:
            policy = trend_gate.policy_for_route(config_row, data)
            if (policy
                    or trend_gate.legacy_route_enabled(config_row, data)):
                with trend_gate.lock_for(key):
                    response = _process_trend_config(data, config_row, alertname, feishu_client, key, policy)
            else:
                response = _process_normal_trend_route(data, config_row, alertname, feishu_client)
        except Exception:
            logger.exception("趋势告警路由处理失败: %s", key)
            response = None
        if response:
            responses.append(response)
            if not response.get('success'):
                failed += 1
        else:
            responses.append({'group_id': key[1], 'success': False, 'error': '发送失败'})
            failed += 1

    total = len(responses)
    return {
        'code': 500 if failed == total else 0,
        'msg': '所有路由发送失败' if failed == total else 'success',
        'data': responses,
        'summary': {'total': total, 'success': total - failed, 'failed': failed},
    }, 500 if failed == total else 200


@traced_route
def _process_trend_config(data, config_row, alertname, feishu_client, key, policy=None):
    if policy and not _is_all_resolved(data) and not trend_gate.can_evaluate(policy, key[0]):
        return _process_normal_trend_route(data, config_row, alertname, feishu_client)
    try:
        state = trend_gate.get_state(key)
    except Exception:
        logger.exception("趋势状态读取失败，按原流程发送: %s", key)
        return _process_normal_trend_route(data, config_row, alertname, feishu_client)

    if state and state['status'] in ('pending', 'sent'):
        previous_maid = trend_gate.state_maid(state, key[1])
        if previous_maid:
            data.setdefault('_route_maids', {})[key[1]] = previous_maid
            set_maid(previous_maid)
    logger.info('event=trend.state.loaded rule_uid=%s state=%s',
                key[0], state['status'] if state else 'new')

    if _is_all_resolved(data):
        if state and (not state.get('last_sent_at')
                      or trend_gate.state_payload(state).get('_trend_last_notification_severity') == 'p1'):
            trend_gate.mark_resolved(key, '观察期内恢复，未发送 firing')
            return {'group_id': key[1], 'success': True, 'skipped': True,
                    'reason': '观察期内恢复'}
        response = _process_single_alert_config(data, config_row, alertname, feishu_client)
        if response and response.get('success'):
            try:
                trend_gate.mark_resolved(key, '已处理恢复通知')
            except Exception:
                logger.exception("恢复通知已发送，但状态更新失败: %s", key)
        return response

    first_seen = (state['first_seen'].replace(tzinfo=timezone.utc).timestamp()
                  if state and state['status'] in ('pending', 'sent') else time.time())
    try:
        decision = trend_gate.decide(data, first_seen, policy)
    except Exception:
        logger.exception("指标趋势查询失败，进入通知兜底判断: rule_uid=%s", key[0])
        decision = trend_gate.Decision('send', None, '指标查询失败，按原流程发送')
    trend_gate.log_decision(key, decision)

    if trend_gate.suppress_p1_notification(decision, state):
        try:
            reason = trend_gate.observe_without_notification(
                key, config_row['id'], data, first_seen, decision, state)
            ttft_debug.wake()
            return {'group_id': key[1], 'success': True, 'skipped': True, 'reason': reason}
        except Exception:
            logger.exception('P1观察状态保存失败，等待重试: %s', key)
            return {'group_id': key[1], 'success': False, 'error': 'P1观察状态保存失败'}

    if state and state['status'] == 'sent':
        prior = state.get('last_value')
        worsened = trend_gate.should_repeat_notification(decision, state)
        if not worsened:
            reason = ('5 分钟内重复投递' if trend_gate.duplicate_sent(state)
                      else '同一轮告警已通知，未明显恶化')
            logger.info('event=trend.notify.skip rule_uid=%s value=%s last_sent_value=%s reason=%s',
                        key[0], decision.value, prior, reason)
            return {'group_id': key[1], 'success': True, 'skipped': True, 'reason': reason}

    if decision.action == 'cancel':
        try:
            if not state or state['status'] != 'pending':
                trend_gate.save_pending(key, config_row['id'], data, first_seen, decision.reason)
            trend_gate.mark_resolved(key, decision.reason)
        except Exception:
            logger.exception("恢复状态写入失败，按原流程发送: %s", key)
            return _process_normal_trend_route(data, config_row, alertname, feishu_client)
        return {'group_id': key[1], 'success': True, 'skipped': True,
                'reason': decision.reason}

    try:
        data = trend_gate.observation_payload(data, decision, state)
        trend_gate.save_pending(key, config_row['id'], data, first_seen, decision.reason)
    except Exception:
        logger.exception("趋势状态写入失败，按原流程发送: %s", key)
        return _process_normal_trend_route(data, config_row, alertname, feishu_client)

    if decision.action == 'observe':
        ttft_debug.wake()
        return {'group_id': key[1], 'success': True, 'skipped': True,
                'reason': decision.reason}

    send_data = trend_gate.with_decision_note(data, decision, state)
    response = _process_single_alert_config(
        send_data, config_row, alertname, feishu_client,
        mention_oncall=trend_gate.oncall_mention_policy(
            decision, state.get('last_value') if state else None),
    )
    try:
        if response and response.get('message_id'):
            trend_gate.mark_sent_decision(key, decision)
        else:
            trend_gate.schedule_next(key, '发送失败，等待重试')
    except Exception:
        logger.exception("告警发送后状态更新失败: %s", key)
    return response


@traced_route
def _process_single_alert_config(data, config_row, alertname, feishu_client, *, mention_oncall=None):
    """
    处理单个告警配置

    Args:
        data: 告警数据
        config_row: 配置行
        alertname: 告警名称
        feishu_client: 飞书客户端实例

    Returns:
        dict: 处理结果
    """
    if _is_all_resolved(data):
        _reset_night_phone_for_resolved(data, config_row.get('group_id', ''))

    # 解包 4-tuple（新签名）
    formatted = alert_data_api(
        data,
        config_row.get('project'),
        config_row.get('alertmanager_url'),
        group_id=config_row.get('group_id'),
    )
    maid = formatted[2]
    # TTFT 发送、恶化换卡和恢复与电话线程的卡片标注共用一把锁，不持有数据库事务。
    with card_update_lock(maid) if maid and ttft_phone.matches(data) else nullcontext():
        return _deliver_alert_card(data, config_row, alertname, feishu_client, formatted, mention_oncall)


def _deliver_alert_card(data, config_row, alertname, feishu_client, formatted, mention_oncall):
    alerts, severities, maid, grafana_urls = formatted
    if maid:
        data.setdefault('_route_maids', {})[config_row.get('group_id', '')] = maid
        set_maid(maid)
    # 判断是否为 resolved 告警（原始顶层 status=resolved 且所有 alert 都是 resolved）
    is_resolved = _is_all_resolved(data)
    logger.info(
        "alert lifecycle started: maid=%s alertname=%s group_id=%s project=%s status=%s",
        maid, alertname, config_row.get('group_id'), config_row.get('project'),
        "resolved" if is_resolved else "firing"
    )
    if is_resolved and not maid:
        logger.warning(
            "resolved 告警未关联到原 MAID: maid=%s group_id=%s fingerprints=%s",
            maid, config_row.get('group_id'), extract_fingerprints(data)
        )

    # 判断是否符合 @ 条件（恢复通知不艾特任何人，只在 firing 时艾特）
    rank = config_row.get('rank', '')
    is_phone_alert = any(s == 'phone' for s in severities)
    severity_matches = any(
        severity in [str(r) for r in rank.split(',')]
        for severity in severities
    )
    if is_resolved:
        # 恢复通知不艾特任何人
        mentioned_user_list = []
    elif is_phone_alert:
        # 电话告警：强制获取 oncall 值班人进行艾特（仅 firing 艾特，resolved 不艾特）
        mentioned_user_list = _get_oncall_mentioned_users(config_row, maid=maid)
        logger.info(
            "检测到 phone 级别告警: maid=%s oncall_users=%d",
            maid, len(mentioned_user_list)
        )
    elif mention_oncall is False:
        # 趋势试点中，持续轻微越线可以通知群，但无需打扰值班人。
        mentioned_user_list = []
    elif mention_oncall is True and config_row.get('oncall_sync'):
        mentioned_user_list = _get_oncall_mentioned_users(config_row, maid=maid)
    elif severity_matches or mention_oncall is True:
        if config_row.get('oncall_sync'):
            mentioned_user_list = _get_oncall_mentioned_users(config_row, maid=maid)
        else:
            mentioned_user_list = json.loads(config_row['users']) if config_row.get('users') else []
        logger.info(
            "符合@条件: maid=%s configured_rank=%s severities=%s mentioned_users=%d",
            maid, rank, severities, len(mentioned_user_list)
        )
    else:
        mentioned_user_list = []

    logger.info('event=alert.mention resolved=%s phone=%s trend_urgent=%s oncall_sync=%s mentioned_users=%s',
                is_resolved, is_phone_alert, mention_oncall,
                bool(config_row.get('oncall_sync')), len(mentioned_user_list))

    # 确定告警级别
    alert_severity = _determine_alert_severity(severities, maid=maid)
    notification_severity = data.get('_trend_notification_severity')
    if not is_resolved and not is_phone_alert and notification_severity in ('p0', 'p1'):
        original_severity = alert_severity
        alert_severity = notification_severity
        # 只覆盖展示；原 severity matcher 留在数据库用于正确静默 Grafana 规则。
        alerts = [f'severity: {alert_severity}' if line.startswith('severity: ') else line
                  for line in alerts]
        logger.info('event=alert.grade original=%s notification=%s', original_severity, alert_severity)

    # Probe Flashcat before attempting any phone alert. A failed preflight
    # becomes an explicit P0 fallback and skips all phone API calls.
    phone_degradation_reason = None
    incident_id = None
    if is_phone_alert and not is_resolved:
        phone_degradation_reason = _night_phone_degradation_reason(data, config_row.get('group_id', ''))
        if not phone_degradation_reason and not Config.FLASHCAT_APP_KEY:
            phone_degradation_reason = "Flashcat APP_KEY is not configured; \u7535\u8bdd\u544a\u8b66\u5df2\u964d\u7ea7\u4e3a P0"
        elif not phone_degradation_reason:
            flashcat_available, probe_reason = probe_flashcat_api(maid=maid)
            if not flashcat_available:
                phone_degradation_reason = (
                    f"\u7535\u8bdd\u544a\u8b66\u56e0\u4e3a {probe_reason}\uff0c\u5df2\u964d\u7ea7\u4e3a P0"
                )
        if not phone_degradation_reason:
            route_channel = config_row.get('flashcat_channel_id')
            if route_channel:
                logger.info("event=phone.route maid=%s channel_id=%s", maid, route_channel)
                key = get_channel_grafana_integration_key(Config.FLASHCAT_APP_KEY, route_channel, maid)
                if not key:
                    phone_degradation_reason = f"无法确定通道 {route_channel} 的专属 Grafana 集成，电话告警已降级为 P0"
                elif not send_phone_alert(data, key, maid=maid):
                    phone_degradation_reason = f"通道 {route_channel} 的电话事件未确认接收，已降级为 P0"
            else:
                incident_id = _create_phone_incident(data, maid, schedule_id=config_row.get('flashcat_schedule_id'))
        if phone_degradation_reason:
            alert_severity = "p0"
            alerts = ['severity: p0' if line.startswith('severity: ') else line for line in alerts]
            logger.info(
                "Phone alert downgraded to P0: maid=%s reason=%s",
                maid, phone_degradation_reason
            )

    # 判断模板类型（默认 ops）
    template_type = config_row.get('template_type', 'ops')
    group_id = config_row['group_id']

    # ---------- resolved 告警：原地更新原告警卡片 ----------
    if is_resolved:
        fingerprints = extract_fingerprints(data)
        thread_message_id = ''
        for fp in fingerprints:
            mid = get_message_id_by_fingerprint(fp, group_id=group_id)
            if mid:
                thread_message_id = mid
                break

        # 部分恢复检测：Grafana 按实例维度发送 resolved 通知，每批只含部分实例。
        # 通过当前批次所有 fingerprint 反查所有关联 firing 记录中的全部 fingerprint，
        # 若汇总后的原始 fingerprint 集合未全部包含在当前 resolved 批次中，
        # 说明仍有实例在 firing，应跳过恢复通知，避免在告警未完全恢复时发送误导性的"已恢复"卡片。
        if fingerprints:
            all_original_fps = get_all_fingerprints_by_fingerprint(fingerprints, group_id=group_id)
            resolved_set = set(fingerprints)
            if all_original_fps and not resolved_set.issuperset(all_original_fps):
                remaining = [fp for fp in all_original_fps if fp not in resolved_set]
                logger.info(
                    "⏸ 部分恢复检测：原始 %d 个实例，当前 resolved %d 个，"
                    "仍有 %d 个实例未恢复，跳过恢复通知 maid=%s group_id=%s",
                    len(all_original_fps), len(fingerprints), len(remaining), maid, group_id
                )
                return {
                    'alert_id': config_row.get('alert_id'),
                    'group_id': group_id,
                    'success': True,
                    'skipped': True,
                    'reason': f'部分恢复，仍有 {len(remaining)} 个实例未恢复',
                }

        if not thread_message_id:
            # 找不到源消息，无法更新卡片，跳过不发送
            logger.warning(
                "⚠️ 未找到源消息，跳过恢复告警通知: maid=%s group_id=%s fingerprints=%s",
                maid, group_id, fingerprints
            )
            return {
                'alert_id': config_row.get('alert_id'),
                'group_id': group_id,
                'success': True,
                'skipped': True,
                'reason': '未找到源消息，无法更新卡片',
            }

        try:
            original = get_card_content(maid)
            if not original:
                message = feishu_client.get_message(thread_message_id)
                original = ((message or {}).get('body') or {}).get('content')
            original = json.loads(original) if isinstance(original, str) else original
            if not isinstance(original, dict):
                raise ValueError('无法读取原告警卡片，保留原消息等待重试')
            raw_alerts = extract_alert_raw(data)
            for alert in raw_alerts:
                db_start = get_alerttime_by_fingerprint(alert.get('fingerprint', ''), group_id=group_id)
                if db_start:
                    alert['startsAt'] = db_start
            try:
                names = mention_names(original)
            except Exception as exc:
                logger.warning('读取通知人员姓名失败，保留普通用户 ID: %s', exc)
                names = {}
            content = build_resolved_card(original, raw_alerts, names)
            feishu_client.patch_message(thread_message_id, content)
            save_card_content(maid, content)
            logger.info(
                "✅ 已更新原告警卡片为恢复状态: maid=%s message_id=%s",
                maid, thread_message_id
            )
            return {'alert_id': config_row.get('alert_id'), 'group_id': group_id, 'success': True}
        except Exception as e:
            # 更新失败保留失败状态供重试，不发送新消息或话题回复
            logger.error(
                "❌ 原告警卡片恢复更新失败: maid=%s message_id=%s error=%s",
                maid, thread_message_id, e
            )
            return {
                'alert_id': config_row.get('alert_id'),
                'group_id': group_id,
                'success': False,
                'error': f'恢复卡片更新失败: {e}',
            }

    # ---------- firing 告警（含混合状态）----------
    # firing 告警永远发新消息，不回复旧话题。
    # 原因：混合状态时若复用旧 message_id，会导致"恢复后再触发"的新告警
    # 被错误地回复到上一轮已结束的话题中。
    if template_type == 'biz':
        raw_alerts = extract_alert_raw(data)
        common_labels = data.get('commonLabels', {})
        content = build_biz_firing_card(
            alertname, alert_severity, raw_alerts, grafana_urls, maid, common_labels, mentioned_user_list, incident_id,
            severity_note=phone_degradation_reason,
        )
        if not content:
            logger.info("biz firing 卡片无 firing 实例，跳过发送: maid=%s group_id=%s", maid, group_id)
            return {'alert_id': config_row.get('alert_id'), 'group_id': group_id, 'success': True}
        try:
            message_id = feishu_client.send("chat_id", group_id, "interactive", content)
        except Exception as e:
            logger.error("biz 卡片发送失败: maid=%s error=%s", maid, e)
            message_id = ''
    else:
        # ops 模板走原有 alert_to_feishu
        string_alert_info = _build_alert_message(alerts, maid=maid)
        message_id = alert_to_feishu(
            feishu_client,
            string_alert_info,
            mentioned_user_list,
            group_id,
            alertname=alertname,
            severity=alert_severity,
            maid=maid,
            incident_id=incident_id,
            severity_note=phone_degradation_reason,
        )
        # ops 模板卡片在 alert_to_feishu 内部构建，无 content 变量
        content = None

    if message_id:
        sent_at = time.time()
        logger.info(
            "alert message sent: maid=%s message_id=%s group_id=%s severity=%s incident_id=%s",
            maid, message_id, group_id, alert_severity, incident_id
        )
        # ops 已在 alert_to_feishu 内写入消息 ID 和卡片快照。
        if maid and content:
            update_message_id(maid, message_id, content)
        if alert_severity == 'p0' and not is_phone_alert and ttft_phone.matches(data):
            try:
                ttft_phone.record_p0(data, config_row, maid, message_id, sent_at)
                ttft_debug.wake()
            except Exception:
                # 飞书已确认送达，不能因为登记电话观察失败而重发 P0 卡片。
                logger.exception('event=ttft_phone.arm_failed maid=%s message_id=%s', maid, message_id)
        return {
            'alert_id': config_row.get('alert_id'),
            'group_id': group_id,
            'message_id': message_id,
            'success': True,
        }
    else:
        logger.error("alert message send failed: maid=%s group_id=%s", maid, group_id)
        return None


def _get_oncall_mentioned_users(config_row: dict, maid: str = None) -> list:
    """从 Flashcat 获取当前 oncall 人员的飞书 open_id 列表

    当 alert_config.oncall_sync=1 时调用此函数替换静态 users 列表。

    优先使用 config_row 中的 flashcat_schedule_id，否则回退到全局配置
    FLASHCAT_SCHEDULE_ID。

    Args:
        config_row: alert_config 数据库行

    Returns:
        list: 飞书 open_id 列表；配置缺失或 API 调用失败时返回空列表
    """
    app_key = Config.FLASHCAT_APP_KEY
    schedule_id_str = config_row.get('flashcat_schedule_id') or Config.FLASHCAT_SCHEDULE_ID

    if not app_key:
        logger.warning("oncall_sync 已启用但 FLASHCAT_APP_KEY 未配置，跳过 oncall 艾特: maid=%s", maid)
        return []
    if not schedule_id_str:
        logger.warning(
            "oncall_sync 已启用但未配置 schedule_id，跳过 oncall 艾特: maid=%s",
            maid
        )
        return []

    try:
        schedule_id = int(schedule_id_str)
    except (ValueError, TypeError):
        logger.error(
            "flashcat_schedule_id 不是有效整数，跳过 oncall 艾特: maid=%s schedule_id=%s",
            maid, schedule_id_str
        )
        return []

    return get_oncall_open_ids(app_key, schedule_id, maid=maid)


def _create_phone_incident(data: dict, maid: str, *, schedule_id=None) -> str:
    """创建 Flashcat incident 以触发电话告警，并将 incident_id 入库

    通过 incident/create 创建 Critical 故障并分派给当前值班人，
    创建成功后将 incident_id 写入 alert_data 表。

    Args:
        data: 原始告警数据
        maid: 告警记录 ID，用于将 incident_id 写入 DB

    Returns:
        str: 创建成功返回 incident_id，失败返回 None
    """
    app_key = Config.FLASHCAT_APP_KEY
    # 显式 channel label 最优先；仅指定 webhook key 时绕过全局 channel。
    channel_id, integration_key = phone_destination(
        data, Config.FLASHCAT_CHANNEL_ID, Config.FLASHCAT_PHONE_INTEGRATION_KEY)

    if not app_key:
        logger.error("Flashcat incident creation skipped because app key is missing: maid=%s", maid)
        return None

    incident_id = None
    if channel_id:
        incident_id = create_phone_incident(data, app_key, channel_id, maid=maid, schedule_id=schedule_id)
        if not incident_id:
            logger.error("Flashcat incident/create failed, trying Event API fallback: maid=%s", maid)
    else:
        logger.info("Using phone Event API: maid=%s", maid)
    if incident_id:
        logger.info("Flashcat incident created: maid=%s incident_id=%s", maid, incident_id)
        # 将 incident_id 入库，供后续认领按钮使用
        if maid:
            update_incident_id(maid, incident_id)
        return incident_id
    else:
        incident_id = create_phone_incident_from_event(data, app_key, integration_key, maid)
        if incident_id:
            logger.info("Flashcat Event API created incident: maid=%s incident_id=%s", maid, incident_id)
            if maid:
                update_incident_id(maid, incident_id)
            return incident_id

        logger.error("📞 Flashcat Event API 未拿到 incident_id，回退到旧接口: maid=%s", maid)
        # 回退到兼容接口，由 Flashcat 根据故障分派策略处理。
        if integration_key:
            def _do_send_fallback():
                if not send_phone_alert(data, integration_key, maid=maid):
                    logger.error("Flashcat 回退接口未确认接收电话事件: maid=%s", maid)
            t = threading.Thread(target=contextual_target(_do_send_fallback), daemon=True)
            t.start()
        return None


def _build_ops_resolved_content(string_alert_info: str, alertname: str, mentioned_user_list: list = None) -> str:
    """将 ops 格式告警信息包装成绿色恢复卡片 JSON"""
    import json as _json
    from feishu_utils.event_handler import _get_current_time
    elements = []
    if mentioned_user_list:
        mention_content = " ".join(f'<at id="{uid}"></at>' for uid in mentioned_user_list)
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**📢 通知：** {mention_content}"}})
        elements.append({"tag": "hr"})
    elements += [
        {"tag": "div", "text": {"tag": "lark_md", "content": string_alert_info}},
        {"tag": "hr"},
        {"tag": "note", "elements": [{"tag": "plain_text", "content": f"⏰ 发送时间: {_get_current_time()}"}]},
    ]
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"✅ {alertname} 已恢复"},
            "template": "green",
        },
        "elements": elements,
    }
    return _json.dumps(card, ensure_ascii=False)


def _build_alert_message(alerts, maid=None):
    """
    构建告警消息
    
    Args:
        alerts: 告警列表
    
    Returns:
        str: 格式化的告警消息
    """
    string_alert_info = ""
    
    if alerts is not None:
        # 只过滤None值，保留空字符串作为空行分隔
        alert_lines = [
            alert for alert in alerts 
            if alert is not None and isinstance(alert, str)
        ]
        string_alert_info = "\n".join(alert_lines)
    
    if not string_alert_info.strip():
        string_alert_info = "No alert information available."
        logger.warning("No alert information available: maid=%s", maid)
    
    return string_alert_info


def _determine_alert_severity(severities, maid=None):
    """
    确定告警级别（去重并取最高级别）
    
    Args:
        severities: 告警级别列表
    
    Returns:
        str: 最终告警级别
    """
    # 数字级别映射（1=最低，5=最高）
    numeric_severity_map = {
        "5": "critical",
        "4": "critical", 
        "3": "warning",
        "2": "info",
        "1": "info"
    }
    
    severity_priority = {
        "critical": 4, 
        "warning": 3, 
        "info": 2, 
        "success": 1,
        "resolved": 0,
        # P 级别：p0 最高，p3 最低
        "p0": 5,
        "p1": 4,
        "p2": 3,
        "p3": 2,
        # 电话告警，与 p0 同优先级
        "phone": 5,
    }
    
    alert_severity = "warning"  # 默认级别
    
    if severities:
        # 去重
        unique_severities = list(set(severities))
        logger.info("告警级别列表（去重后）: maid=%s severities=%s", maid, unique_severities)
        
        # 从severities中选择优先级最高的级别
        max_priority = 0
        for sev in unique_severities:
            sev_str = str(sev)
            
            # 如果是数字，转换为对应的级别名称
            if sev_str.isdigit():
                sev_lower = numeric_severity_map.get(sev_str, "warning")
                logger.info(
                    "数字告警级别映射: maid=%s source=%s target=%s",
                    maid, sev_str, sev_lower
                )
            else:
                sev_lower = sev_str.lower()
            
            priority = severity_priority.get(sev_lower, 0)
            if priority > max_priority:
                max_priority = priority
                alert_severity = sev_lower
        
        logger.info(
            "最终告警级别: maid=%s severity=%s priority=%d",
            maid, alert_severity, max_priority
        )
    
    return alert_severity
