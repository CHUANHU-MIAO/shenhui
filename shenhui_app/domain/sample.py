"""样品快递审批域规则（V1.3 第十一章，纯函数：不碰数据库、不碰 HTTP）。

依据（逐字行号见 docs/archive/审计-钉钉同步与样品快递.md 第二节）：

* L868-872 字段映射**可配置**，按模板编码与字段标签绑定，「改配置不改代码」——
  因此本模块只提供**默认映射**与解析函数，实际映射由同步服务从系统设置读取。
* L885-899 表 11-2 字段映射：审批单号（实例 ID，唯一键）、申请人/部门、客户名称、
  样品名称与数量（**支持多行明细**）、收件人/电话/地址、快递单号与承运商（无则留空）、
  审批状态（审批中/已通过/已拒绝/已撤销）、发起与完成时间。
* L903 字段缺失留空并标注，**不阻断落库**（``missing_labels`` 产出标注内容）。
* L909 重复事件「以**实例 ID 与更新时间**做幂等，重复事件只更新不新增」——
  ``parse_datetime`` 负责把钉钉的毫秒时间戳/ISO 串/yuan 各种形态统一成 datetime，
  供同步服务比对。
* L877-882 历史回溯只纳入「已完整走通审批全流程（审批通过、流程闭合）」的实例；
  流程未走通、已撤销或已终止的实例不纳入历史回溯（改由增量按事件落库）——
  ``is_history_eligible``。
* L1140-1143 §14 目标模型：``sample_express`` / ``sample_express_items``
  （product_name / qty / unit）。

口径说明：审批状态的**中文枚举**与钉钉实例状态的精确映射属客户待确认项
（审计 §三「审批状态中文枚举与钉钉实例状态的精确映射」），所以这里的
``DEFAULT_SOURCE_STATUS_MAP`` 是**默认值**，同步服务优先读系统设置
``dingtalk_approval_status_map``；同样，历史回溯的合格状态集合读
``dingtalk_sample_history_statuses``（默认 ``COMPLETED``）。
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation

# 本系统落库的审批状态中文枚举（表 11-2「审批状态」行）
APPROVAL_RUNNING = "审批中"
APPROVAL_APPROVED = "已通过"
APPROVAL_REFUSED = "已拒绝"
APPROVAL_CANCELLED = "已撤销"
APPROVAL_TERMINATED = "已终止"
APPROVAL_UNKNOWN = "未知"
APPROVAL_STATUSES = (
    APPROVAL_RUNNING, APPROVAL_APPROVED, APPROVAL_REFUSED,
    APPROVAL_CANCELLED, APPROVAL_TERMINATED, APPROVAL_UNKNOWN,
)

# 钉钉实例状态（原文大写）→ 本系统中文枚举。默认值可被系统设置覆盖。
DEFAULT_SOURCE_STATUS_MAP = {
    "RUNNING": APPROVAL_RUNNING,
    "COMPLETED": APPROVAL_APPROVED,      # 流程闭合 = 已通过（表 11-2 只列四种，终止单列）
    "AGREE": APPROVAL_APPROVED,
    "REFUSED": APPROVAL_REFUSED,
    "REJECTED": APPROVAL_REFUSED,
    "CANCELED": APPROVAL_CANCELLED,
    "CANCELLED": APPROVAL_CANCELLED,
    "REVOKED": APPROVAL_CANCELLED,
    "TERMINATED": APPROVAL_TERMINATED,
}

# 历史回溯合格集合：只有「审批通过、流程闭合」的实例（L877-882）。
DEFAULT_HISTORY_ELIGIBLE_SOURCES = ("COMPLETED",)

# 客户关联标记（表 11-2 客户名称行 / L904-905 人工关联）
LINK_UNMATCHED = "未关联"
LINK_MATCHED = "已关联"
LINK_STATUSES = (LINK_UNMATCHED, LINK_MATCHED)

# 明细子表默认字段映射（表 11-2「样品名称与数量」行：支持多行明细）
DEFAULT_ITEM_FIELD_MAP = {
    "样品名称": "product_name",
    "名称": "product_name",
    "数量": "qty",
    "样品数量": "qty",
    "单位": "unit",
}

# 表 11-2「是否必填 = 是」的字段 → 记录上的缺失标注文案（L903）。
# 快递单号/承运商是否必填为「否」，刻意不在清单内。
REQUIRED_FIELD_SPECS = (
    ("customer_name", "客户名称"),
    ("applicant", "申请人"),
    ("items", "样品明细"),
    ("receiver", "收件人"),
    ("receiver_phone", "收件人电话"),
    ("address", "收件地址"),
    ("approval_status", "审批状态"),
    ("source_updated_at", "更新时间"),
)

_MS_DIGITS = re.compile(r"^\d{9,14}$")


def approval_status_of(source_status, mapping=None):
    """钉钉实例状态 → 本系统中文审批状态；未知状态返回「未知」不猜。"""
    raw = str(source_status or "").strip().upper()
    if not raw:
        return ""
    table = mapping or DEFAULT_SOURCE_STATUS_MAP
    return table.get(raw, APPROVAL_UNKNOWN)


def is_history_eligible(source_status, eligible=None):
    """该实例是否可纳入**历史回溯**（L877-882）。

    只放行「已完整走通审批全流程」的来源状态（默认 ``COMPLETED``）；
    未走通（RUNNING）、已撤销、已终止一律 False，改由增量通道按事件落库。
    """
    raw = str(source_status or "").strip().upper()
    allowed = eligible or DEFAULT_HISTORY_ELIGIBLE_SOURCES
    return raw in {str(item).strip().upper() for item in allowed}


def parse_datetime(value):
    """审批时间 → datetime。

    钉钉新版接口的 ``createTime`` / ``finishTime`` / ``updateTime`` 是**毫秒**时间戳
    （字符串或数字），部分模板回传 ISO 串。解析不出来一律返回 None（留空不猜）。
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    if _MS_DIGITS.match(text):
        try:
            return datetime.fromtimestamp(int(text) / 1000)
        except (OverflowError, OSError, ValueError):
            return None
    if text.isdigit():  # 秒级时间戳（极少见，容错）
        try:
            return datetime.fromtimestamp(int(text))
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def parse_qty(value):
    """样品数量 → Decimal（只用于数量，不是金额）。

    从「2」「2 瓶」「1.5kg」里取数字；取不到返回 None，不猜成 0。
    """
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = unicodedata.normalize("NFKC", str(value)).strip()
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return Decimal(match.group(0))
    except InvalidOperation:
        return None


def _rows_from_value(value):
    """把明细组件的原始值归一成「行字典列表」；识别不了返回 []。"""
    if value is None or value == "":
        return []
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text.startswith(("[", "{")):
            return []
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return []
    if isinstance(data, dict):
        # 形如 {"rowValue": [...]} / {"value": [...]} 的包装
        for key in ("rowValue", "rows", "value", "list", "items"):
            inner = data.get(key)
            if isinstance(inner, list):
                return [row for row in inner if isinstance(row, dict)]
        return [data]
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return []


def _row_field(row, label):
    """明细行内层按 label 取值（行内可能是 {"name":..,"value":..} 形态）。"""
    if not isinstance(row, dict):
        return ""
    if label in row:
        return row.get(label)
    for comp in (row.get("form_component_values") or []):
        if not isinstance(comp, dict):
            continue
        if comp.get("name") == label or comp.get("label") == label:
            return comp.get("value")
    return ""


def parse_items(value, mapping=None):
    """明细组件值 → [{"product_name","qty","unit"}, ...]（支持多行明细）。

    表 11-2 要求「样品名称与数量支持多行明细」，明细形态由模板决定（客户待确认项），
    所以这里只做**结构解析**：能识别成行的就按行取，识别不了返回空，由调用方
    降级为「单行明细」（样品名称 + 数量）或标注字段缺失，绝不臆造。
    """
    table = mapping or DEFAULT_ITEM_FIELD_MAP
    items = []
    for row in _rows_from_value(value):
        item = {"product_name": "", "qty": None, "unit": ""}
        for label, field in table.items():
            raw = _row_field(row, label)
            if raw is None or raw == "":
                continue
            if field == "qty":
                item["qty"] = parse_qty(raw)
            elif field in item and not item[field]:
                item[field] = str(raw).strip()
        if item["product_name"] or item["qty"] is not None or item["unit"]:
            items.append(item)
    return items


def missing_labels(values):
    """按表 11-2 的必填列，算出留空字段的中文标注（L903）。

    ``values`` 是同步服务组装好的字典（键见 ``REQUIRED_FIELD_SPECS``）；
    ``items`` 为空列表同样算缺失。返回的字符串直接存 ``field_missing`` 列。
    """
    missing = []
    for key, label in REQUIRED_FIELD_SPECS:
        value = (values or {}).get(key)
        if value is None or value == "" or value == []:
            missing.append(label)
    return "、".join(missing)
