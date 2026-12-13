#!/usr/bin/env python3
"""
Flashcat oncall 工具模块

流程：
1. 调用 Flashcat schedule/info API 获取当前 oncall 的 person_id 列表
2. 调用 Flashcat person/infos API 获取对应的人员姓名
3. 查询本地 feishu_users 表，将姓名转换为飞书 open_id
"""

import copy
import time
import logging
import requests

from config.config import Config
from config.constants import (
    FLASHCAT_API_TIMEOUT,
    FLASHCAT_PROBE_TIMEOUT,
    MAX_RETRIES,
    RETRY_BACKOFF_BASE,
)

logger = logging.getLogger(__name__)

FLASHCAT_API_BASE = "https://api.flashcat.cloud"


class FlashcatResponseError(RuntimeError):
    """Flashcat 返回了无法确认成功的 HTTP/JSON 响应。"""


class PhoneDeliveryRejected(RuntimeError):
    """本次拨号被明确拒绝。调用方负责决定重试策略。"""


def _phone_receipt(response, report_rejection):
    if report_rejection and response.status_code in (400, 401, 403, 404, 422, 429):
        raise PhoneDeliveryRejected(f'HTTP {response.status_code}')
    result = response.json()
    if report_rejection and response.status_code == 200 and isinstance(result, dict):
        error = result.get('error')
        if isinstance(error, dict):
            code = error.get('code')
            if str(code).upper() in ('0', 'OK'):
                result = dict(result, error=None)
            elif code:
                raise PhoneDeliveryRejected(f'Flashcat {code}')
    return result


def phone_integration_key_override(data: dict) -> str:
    for alert in data.get('alerts', []):
        value = alert.get('labels', {}).get('flashcat_phone_integration_key', '')
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def phone_channel_id_override(data: dict) -> str:
    for alert in data.get('alerts', []):
        value = alert.get('labels', {}).get('FLASHCAT_CHANNEL_ID', '')
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    return ''


def phone_destination(data, default_channel, default_integration):
    integration = phone_integration_key_override(data)
    channel = phone_channel_id_override(data) or ('' if integration else default_channel)
    return channel, integration or default_integration


def _validate_flashcat_response(resp, operation: str, maid: str = None,
                                incident_id: str = None) -> dict:
    """记录并校验 Flashcat 的通用 ``{request_id, error, data}`` 响应。"""
    body = resp.text
    header_request_id = resp.headers.get("Flashcat-Request-Id", "")
    logger.info(
        "Flashcat API 完整响应: operation=%s maid=%s incident_id=%s "
        "status=%s request_id_header=%s body=%s",
        operation, maid, incident_id, resp.status_code, header_request_id, body,
    )

    # 先校验 HTTP 状态；响应正文已经在上面完整记录，即使抛异常也不会丢失。
    resp.raise_for_status()

    try:
        result = resp.json()
    except ValueError as exc:
        raise FlashcatResponseError(
            f"Flashcat {operation} 响应不是有效 JSON: {exc}"
        ) from exc

    if not isinstance(result, dict):
        raise FlashcatResponseError(
            f"Flashcat {operation} 响应格式错误: 顶层类型为 {type(result).__name__}"
        )

    request_id = result.get("request_id") or header_request_id
    if not isinstance(request_id, str) or not request_id:
        raise FlashcatResponseError(
            f"Flashcat {operation} 响应缺少有效的 request_id"
        )

    error = result.get("error")
    if error is not None:
        if not isinstance(error, dict):
            raise FlashcatResponseError(
                f"Flashcat {operation} error 字段格式错误: {error!r}"
            )
        code = str(error.get("code", ""))
        if code and code != "0" and code.upper() != "OK":
            message = error.get("message", "")
            raise FlashcatResponseError(
                f"Flashcat {operation} 业务失败: code={code} "
                f"message={message} request_id={request_id}"
            )

    return result


def probe_flashcat_api(maid: str = None) -> tuple[bool, str]:
    """Probe Flashcat reachability before attempting a phone alert."""
    try:
        response = requests.get(FLASHCAT_API_BASE, timeout=FLASHCAT_PROBE_TIMEOUT)
        if response.status_code >= 500:
            reason = f"Flashcat API \u6682\u65f6\u4e0d\u53ef\u7528\uff08HTTP {response.status_code}\uff09"
            logger.error("Flashcat API preflight failed: maid=%s status=%s", maid, response.status_code)
            return False, reason
        logger.info("Flashcat API preflight passed: maid=%s status=%s", maid, response.status_code)
        return True, ""
    except requests.RequestException as e:
        logger.error("Flashcat API preflight failed: maid=%s error=%s", maid, e)
        return False, "Flashcat API \u7f51\u7edc\u4e0d\u53ef\u8fbe\uff08DNS/\u8fde\u63a5\u5931\u8d25\uff09"
    except Exception as e:
        logger.error("Flashcat API \u7f51\u7edc\u9884\u68c0\u5f02\u5e38: maid=%s error=%s", maid, e, exc_info=True)
        return False, "Flashcat API \u7f51\u7edc\u9884\u68c0\u5f02\u5e38"


def _extract_alert_title_and_description(data: dict) -> tuple[str, str]:
    """Extract a compact title and description from an Alertmanager/Grafana payload."""
    alertname = ""
    common_labels = data.get("commonLabels", {})
    if isinstance(common_labels, dict):
        alertname = common_labels.get("alertname", "")
    if not alertname:
        alerts = data.get("alerts", [])
        if alerts:
            alertname = alerts[0].get("labels", {}).get("alertname", "告警")

    description = ""
    for alert in data.get("alerts", []):
        annotations = alert.get("annotations", {})
        description = annotations.get("description") or annotations.get("summary", "")
        if description:
            break
    if not description:
        description = f"告警 {alertname} 已触发，请立即处理"

    return alertname, description


def _flatten_alert_labels(data: dict) -> dict:
    """Build Flashcat event labels, keeping only string values and within API limits."""
    labels = {}
    for source in (data.get("commonLabels", {}),):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if key and value is not None:
                labels[str(key)[:128]] = str(value)[:2048]
    for alert in data.get("alerts", []):
        alert_labels = alert.get("labels", {})
        if not isinstance(alert_labels, dict):
            continue
        for key, value in alert_labels.items():
            if key and key not in labels and value is not None:
                labels[str(key)[:128]] = str(value)[:2048]
        break
    return dict(list(labels.items())[:49])


def _get_incident_id_by_alert_key(app_key: str, alert_key: str) -> str:
    """Look up the incident_id produced for an alert_key."""
    if not app_key or not alert_key:
        return ""

    url = f"{FLASHCAT_API_BASE}/alert/list?app_key={app_key}"
    payload = {
        "p": 1,
        "limit": 1,
        "alert_keys": [alert_key],
    }

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(url, json=payload, timeout=FLASHCAT_API_TIMEOUT)
            resp.raise_for_status()
            result = resp.json()
            items = result.get("data", {}).get("items", [])
            if items:
                incident = items[0].get("incident") or {}
                incident_id = incident.get("incident_id", "")
                if incident_id:
                    logger.info(
                        "Flashcat incident lookup succeeded: maid=%s incident_id=%s",
                        alert_key, incident_id
                    )
                    return incident_id

            if attempt < MAX_RETRIES:
                wait = attempt * RETRY_BACKOFF_BASE
                logger.info(
                    "Flashcat incident not visible yet: maid=%s attempt=%d/%d retry_in=%ds",
                    alert_key, attempt, MAX_RETRIES, wait
                )
                time.sleep(wait)
        except Exception as e:
            if attempt < MAX_RETRIES:
                wait = attempt * RETRY_BACKOFF_BASE
                logger.warning(
                    "Flashcat incident lookup failed: maid=%s attempt=%d/%d error=%s retry_in=%ds",
                    alert_key, attempt, MAX_RETRIES, e, wait
                )
                time.sleep(wait)
            else:
                logger.error(
                    "Flashcat incident lookup failed: maid=%s attempts=%d error=%s",
                    alert_key, MAX_RETRIES, e
                )

    return ""


def create_phone_incident_from_event(data: dict, app_key: str, integration_key: str, alert_key: str) -> str:
    """Create a phone alert through Flashcat Event API and return its incident_id."""
    if not app_key:
        logger.error("FLASHCAT_APP_KEY 未配置，无法查询 incident_id: maid=%s", alert_key)
        return ""
    if not integration_key:
        logger.error(
            "FLASHCAT_PHONE_INTEGRATION_KEY 未配置，无法通过 Event API 创建电话告警: maid=%s",
            alert_key
        )
        return ""
    if not alert_key:
        logger.error("maid 为空，无法稳定查询 Flashcat incident")
        return ""

    title, description = _extract_alert_title_and_description(data)
    labels = _flatten_alert_labels(data)
    labels["maid"] = alert_key

    payload = {
        "title_rule": title,
        "event_status": "Critical",
        "alert_key": alert_key,
        "description": description,
        "labels": labels,
    }
    url = f"{FLASHCAT_API_BASE}/event/push/alert?integration_key={integration_key}"

    try:
        resp = requests.post(url, json=payload, timeout=FLASHCAT_API_TIMEOUT)
        resp.raise_for_status()
        result = resp.json()
        returned_alert_key = result.get("data", {}).get("alert_key") or alert_key
        logger.info(
            "Flashcat Event API 推送成功: maid=%s request_id=%s",
            returned_alert_key, result.get("request_id", "")
        )
        return _get_incident_id_by_alert_key(app_key, returned_alert_key)
    except Exception as e:
        body = ""
        if hasattr(e, "response") and e.response is not None:
            body = e.response.text[:500]
        logger.error("Flashcat Event API 推送失败: maid=%s error=%s body=%s", alert_key, e, body)
        return ""


def get_oncall_person_ids(app_key: str, schedule_id: int, maid: str = None) -> list:
    """从 Flashcat 获取当前 oncall 的 person_id 列表

    Args:
        app_key: Flashcat API key
        schedule_id: 排班 ID

    Returns:
        list: person_id 列表，失败返回空列表
    """
    now = int(time.time())
    url = f"{FLASHCAT_API_BASE}/schedule/info?app_key={app_key}"
    payload = {
        "schedule_id": schedule_id,
        "start": now,
        "end": now + 86400,
    }
    try:
        resp = requests.post(url, json=payload, timeout=FLASHCAT_API_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        cur_oncall = data.get("data", {}).get("cur_oncall", {})
        members = cur_oncall.get("group", {}).get("members", [])
        person_ids = []
        for member in members:
            person_ids.extend(member.get("person_ids", []))

        logger.info("Flashcat oncall person_ids: maid=%s person_ids=%s", maid, person_ids)
        return person_ids
    except Exception as e:
        logger.error("获取 Flashcat oncall person_ids 失败: maid=%s error_type=%s", maid, type(e).__name__)
        return []




def get_person_names(app_key: str, person_ids: list, maid: str = None) -> list:
    """根据 person_id 列表获取姓名列表"""
    if not person_ids:
        return []
    url = f"{FLASHCAT_API_BASE}/person/infos?app_key={app_key}"
    try:
        resp = requests.post(url, json={"person_ids": person_ids}, timeout=FLASHCAT_API_TIMEOUT)
        resp.raise_for_status()
        items = resp.json().get("data", {}).get("items", [])
        names = [item["person_name"] for item in items if item.get("person_name")]
        logger.info("Flashcat oncall 人员姓名: maid=%s names=%s", maid, names)
        return names
    except Exception as e:
        logger.error("获取 Flashcat person names 失败: maid=%s error=%s", maid, e)
        return []


def get_oncall_open_ids(app_key: str, schedule_id: int, maid: str = None) -> list:
    """完整流程：从 Flashcat 获取 oncall 人员，查询本地 feishu_users 表转换为 open_id

    不依赖任何飞书 API token，直接查库。

    Args:
        app_key: Flashcat API key
        schedule_id: Flashcat 排班 ID

    Returns:
        list: 飞书 open_id 列表
    """
    from alerts_format.db_utils import get_open_ids_by_names

    person_ids = get_oncall_person_ids(app_key, schedule_id, maid=maid)
    if not person_ids:
        logger.warning("未获取到 oncall person_ids，跳过 oncall 艾特: maid=%s", maid)
        return []

    names = get_person_names(app_key, person_ids, maid=maid)
    if not names:
        logger.warning("未获取到 oncall 人员姓名，跳过 oncall 艾特: maid=%s", maid)
        return []

    name_to_id = get_open_ids_by_names(names)
    open_ids = []
    for name in names:
        oid = name_to_id.get(name, "")
        if oid:
            logger.info("oncall 用户映射成功: maid=%s name=%s open_id=%s", maid, name, oid)
            open_ids.append(oid)
        else:
            logger.warning(
                "oncall 用户未配置，已跳过: maid=%s name=%s", maid, name
            )

    logger.info("oncall 艾特 open_id 列表: maid=%s open_ids=%s", maid, open_ids)
    return open_ids


def get_channel_grafana_integration_key(app_key: str, channel_id: str, maid: str) -> str:
    """从指定空间读取启用的 Grafana 专属集成。响应包含密钥，不记录原文。"""
    try:
        channel = int(channel_id)
        page = 1
        keys = []
        while True:
            resp = requests.post(f"{FLASHCAT_API_BASE}/channel/integration/list",
                                 params={"app_key": app_key},
                                 json={"channel_id": channel, "p": page, "limit": 100},
                                 timeout=FLASHCAT_API_TIMEOUT, allow_redirects=False)
            result = resp.json()
            if resp.status_code != 200 or result.get("error"):
                raise FlashcatResponseError("专属集成查询失败")
            data = result["data"]
            if data["p"] != page or data["limit"] <= 0:
                raise FlashcatResponseError("专属集成分页无效")
            for item in data["items"]:
                if (str(item["channel_id"]) == str(channel) and item["status"] == "enabled"
                        and item["plugin_type"] == "grafana.alert"):
                    keys.append(item["integration_key"])
            if page * data["limit"] >= data["total"]:
                break
            if not data["items"]:
                raise FlashcatResponseError("专属集成列表不完整")
            page += 1
        if len(keys) == 1 and isinstance(keys[0], str) and keys[0].strip():
            return keys[0].strip()
        logger.error("Flashcat 通道未找到唯一可用的 Grafana 集成: maid=%s channel=%s count=%s",
                     maid, channel_id, len(keys))
    except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError,
            FlashcatResponseError) as exc:
        logger.error("Flashcat 通道集成读取失败: maid=%s channel=%s error_type=%s",
                     maid, channel_id, type(exc).__name__)
    return ""


def send_phone_alert(data: dict, integration_key: str, maid: str = None, *, report_rejection=False) -> bool:
    """发送电话告警到 Flashcat（Grafana 兼容接口）

    将告警数据中所有 severity 标签替换为 Critical 后 POST 到
    Flashcat 电话告警接口，以触发电话通知。

    Args:
        data: 原始告警数据（Grafana/Alertmanager webhook 格式）
        integration_key: Flashcat integration key

    Returns:
        bool: 发送成功返回 True，否则返回 False
    """
    if not integration_key:
        logger.error("FLASHCAT_PHONE_INTEGRATION_KEY 未配置，无法发送电话告警: maid=%s", maid)
        return False

    # 深拷贝，不修改原始数据
    phone_data = copy.deepcopy(data)

    # 替换各 alert 的 severity 标签为 Critical
    for alert in phone_data.get("alerts", []):
        labels = alert.get("labels", {})
        if isinstance(labels, dict):
            labels["severity"] = "Critical"
            labels.pop("flashcat_phone_integration_key", None)

    # 替换 commonLabels 中的 severity
    common_labels = phone_data.get("commonLabels", {})
    if isinstance(common_labels, dict):
        if "severity" in common_labels:
            common_labels["severity"] = "Critical"
        common_labels.pop("flashcat_phone_integration_key", None)

    url = f"{FLASHCAT_API_BASE}/event/push/alert/grafana?integration_key={integration_key}"
    try:
        resp = requests.post(url, json=phone_data, timeout=FLASHCAT_API_TIMEOUT, allow_redirects=False)
        result = _phone_receipt(resp, report_rejection)
        if (resp.status_code != 200 or not isinstance(result, dict) or result.get("error")
                or not result.get("request_id") or not isinstance(result.get("data"), dict)):
            logger.error("Flashcat 未确认接收电话事件: maid=%s status=%s", maid, resp.status_code)
            return False
        logger.info("Flashcat 已接收电话事件: maid=%s request_id=%s", maid, result["request_id"])
        return True
    except (requests.RequestException, ValueError) as exc:
        logger.error("Flashcat 电话事件请求失败: maid=%s error_type=%s", maid, type(exc).__name__)
        return False


def phone_assignees(app_key, schedule_id=None, maid=None) -> list:
    """预检时确定直接指派对象，避免登记拨号后才发现排班为空。"""
    try:
        schedule_id = int(schedule_id or Config.FLASHCAT_SCHEDULE_ID)
    except (TypeError, ValueError):
        return []
    oncall = get_oncall_person_ids(app_key, schedule_id, maid=maid) if schedule_id > 0 else []
    return list(dict.fromkeys(pid for pid in oncall if type(pid) is int and pid > 0))


def create_phone_incident(data: dict, app_key: str, channel_id: str, maid: str = None, *,
                          schedule_id=None, report_rejection=False, preflight_assignees=None) -> str:
    """创建 Flashcat incident 以触发电话告警

    通过 incident/create API 创建 Critical 故障，指派给当前 Flashcat 值班人。

    Args:
        data: 原始告警数据（Grafana/Alertmanager webhook 格式）
        app_key: Flashcat API key
        channel_id: Flashcat channel_id（字符串或整数）
        schedule_id: 路由排班 ID，未指定时使用全局默认排班
        preflight_assignees: 已经 phone_assignees 确认的本次拨号对象

    Returns:
        str: 创建成功返回 incident_id，失败返回空字符串
    """
    if not app_key:
        logger.error("FLASHCAT_APP_KEY 未配置，无法创建 incident: maid=%s", maid)
        return ""
    if not channel_id:
        logger.error("FLASHCAT_CHANNEL_ID 未配置，无法创建 incident: maid=%s", maid)
        return ""

    # 从告警数据中提取标题和描述
    alertname, description = _extract_alert_title_and_description(data)

    # 尝试将 channel_id 转为整数（Flashcat API 要求数字类型）
    try:
        channel_id_int = int(channel_id)
    except (ValueError, TypeError):
        logger.error("FLASHCAT_CHANNEL_ID 不是有效数字: maid=%s channel_id=%s", maid, channel_id)
        return ""

    person_ids = (phone_assignees(app_key, schedule_id, maid)
                  if preflight_assignees is None else preflight_assignees)
    if not person_ids:
        logger.warning("Flashcat 无可用值班人，跳过创建故障: maid=%s channel_id=%s schedule_id=%s",
                       maid, channel_id_int, schedule_id)
        if report_rejection:
            raise PhoneDeliveryRejected("no Flashcat assignees")
        return ""

    payload = {
        "incident_severity": "Critical",
        "title": alertname,
        "description": description,
        "channel_id": channel_id_int,
        "assigned_to": {"type": "assign", "person_ids": person_ids},
    }

    url = f"{FLASHCAT_API_BASE}/incident/create?app_key={app_key}"
    try:
        resp = requests.post(url, json=payload, timeout=FLASHCAT_API_TIMEOUT, allow_redirects=not report_rejection)
        result = _phone_receipt(resp, report_rejection)
        resp.raise_for_status()
        if report_rejection and (not 200 <= resp.status_code < 300 or result.get('error')):
            return ""
        incident_id = result.get("data", {}).get("incident_id", "")
        if report_rejection and (isinstance(incident_id, bool) or not isinstance(incident_id, (str, int))):
            return ""
        if incident_id:
            logger.info(
                "Flashcat incident 创建成功: maid=%s incident_id=%s title=%s",
                maid, incident_id, alertname
            )
            return str(incident_id) if report_rejection else incident_id
        else:
            logger.error(
                "Flashcat incident 创建失败: maid=%s 响应中无 incident_id body=%s",
                maid, resp.text[:200]
            )
            return ""
    except PhoneDeliveryRejected:
        raise
    except Exception as e:
        if report_rejection:
            logger.error("Flashcat incident 回执不确定: maid=%s error_type=%s", maid, type(e).__name__)
            return ""
        response = getattr(e, "response", None)
        logger.error("创建 Flashcat incident 失败: maid=%s status=%s error_type=%s",
                     maid, getattr(response, "status_code", None), type(e).__name__)
        return ""


def ack_incident(app_key: str, incident_id: str, maid: str = None) -> bool:
    """认领（ack）Flashcat incident

    Args:
        app_key: Flashcat API key
        incident_id: Flashcat incident ID

    Returns:
        bool: 认领成功返回 True，否则返回 False
    """
    if not app_key:
        logger.error("FLASHCAT_APP_KEY 未配置，无法认领 incident: maid=%s", maid)
        return False
    if not incident_id:
        logger.error("incident_id 为空，无法认领: maid=%s", maid)
        return False

    url = f"{FLASHCAT_API_BASE}/incident/ack?app_key={app_key}"
    payload = {"incident_ids": [incident_id]}
    ack_accepted = False
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(url, json=payload, timeout=FLASHCAT_API_TIMEOUT)
            result = _validate_flashcat_response(
                resp, "incident/ack", maid=maid, incident_id=incident_id
            )
            logger.info(
                "Flashcat incident ACK 响应校验通过: maid=%s incident_id=%s "
                "request_id=%s attempt=%d/%d",
                maid, incident_id, result.get("request_id", ""), attempt, MAX_RETRIES
            )
            ack_accepted = True
            break
        except Exception as e:
            if attempt < MAX_RETRIES:
                wait = attempt * RETRY_BACKOFF_BASE
                logger.warning(
                    "认领 Flashcat incident 失败: maid=%s incident_id=%s attempt=%d/%d "
                    "error=%s retry_in=%ds",
                    maid, incident_id, attempt, MAX_RETRIES, e, wait
                )
                time.sleep(wait)
            else:
                logger.error(
                    "认领 Flashcat incident 失败: maid=%s incident_id=%s attempts=%d error=%s",
                    maid, incident_id, MAX_RETRIES, e
                )
                return False

    if not ack_accepted:
        return False

    # ACK 接口通过后回查 incident/info。只有 Flashcat 已经落下认领状态，
    # 才允许上层把飞书卡片更新为“已认领”。
    info_url = f"{FLASHCAT_API_BASE}/incident/info?app_key={app_key}"
    info_payload = {"incident_id": incident_id}
    last_ack_time = 0
    last_progress = ""
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(
                info_url, json=info_payload, timeout=FLASHCAT_API_TIMEOUT
            )
            result = _validate_flashcat_response(
                resp, "incident/info", maid=maid, incident_id=incident_id
            )
            data = result.get("data")
            if not isinstance(data, dict):
                raise FlashcatResponseError(
                    "Flashcat incident/info 响应缺少有效的 data 对象"
                )
            returned_incident_id = data.get("incident_id", "")
            if returned_incident_id != incident_id:
                raise FlashcatResponseError(
                    "Flashcat incident/info 返回的 incident_id 不匹配: "
                    f"expected={incident_id} actual={returned_incident_id}"
                )

            last_ack_time = data.get("ack_time", 0)
            last_progress = data.get("progress", "")
            if (
                isinstance(last_ack_time, int)
                and last_ack_time > 0
                and last_progress in ("Processing", "Closed")
            ):
                logger.info(
                    "Flashcat incident 认领状态确认成功: maid=%s incident_id=%s "
                    "ack_time=%s progress=%s request_id=%s attempt=%d/%d",
                    maid, incident_id, last_ack_time, last_progress,
                    result.get("request_id", ""), attempt, MAX_RETRIES,
                )
                return True

            if attempt < MAX_RETRIES:
                wait = attempt * RETRY_BACKOFF_BASE
                logger.warning(
                    "Flashcat incident ACK 已受理但认领状态尚未生效: maid=%s "
                    "incident_id=%s ack_time=%s progress=%s attempt=%d/%d "
                    "retry_in=%ds",
                    maid, incident_id, last_ack_time, last_progress,
                    attempt, MAX_RETRIES, wait,
                )
                time.sleep(wait)
        except Exception as e:
            if attempt < MAX_RETRIES:
                wait = attempt * RETRY_BACKOFF_BASE
                logger.warning(
                    "查询 Flashcat incident 认领状态失败: maid=%s incident_id=%s "
                    "attempt=%d/%d error=%s retry_in=%ds",
                    maid, incident_id, attempt, MAX_RETRIES, e, wait,
                )
                time.sleep(wait)
            else:
                logger.error(
                    "查询 Flashcat incident 认领状态失败: maid=%s incident_id=%s "
                    "attempts=%d error=%s",
                    maid, incident_id, MAX_RETRIES, e,
                )
                return False

    logger.error(
        "Flashcat incident 认领状态确认失败: maid=%s incident_id=%s "
        "ack_time=%s progress=%s attempts=%d",
        maid, incident_id, last_ack_time, last_progress, MAX_RETRIES,
    )
    return False
