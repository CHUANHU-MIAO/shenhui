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


# ------------------------------------------------------------------ 客户自动匹配（P2-02）
#
# 分层：本段全是**纯函数**（只读入参、不碰库 / HTTP / Flask 上下文）。
# 归一（name_key / tax_no_key）与查库由 service 层做完再把结果传进来，
# 保证「决策规则」可脱离数据库单测，且口径与主数据唯一实现一致。
#
# 读取钉钉表单里的客户标识字段：不同审批模板的 label / key 写法不一，
# 这里给出内置兼容别名表；同步服务的 label→字段映射可由系统设置覆盖（配置优先），
# 覆盖结果会并入提取值，故自定义 label 也能参与匹配。

#: 钉钉表单客户字段兼容别名：规范字段 → 可能的 label / key（大小写敏感，按序取先命中）。
CUSTOMER_IDENTIFIER_ALIASES = {
    "customer_name": (
        "客户名称", "客户名", "客户单位", "客户单位名称", "客户公司", "客户",
        "customerName", "customer_name", "customer", "clientName",
    ),
    "customer_tax_no": (
        "统一社会信用代码", "统一社会信用代码/税号", "统一社会信用代码（税号）",
        "纳税人识别号", "税号", "客户税号", "客户统一社会信用代码",
        "taxNo", "tax_no", "creditCode", "credit_code",
    ),
    "customer_no": (
        "客户编号", "客户编码", "客户代码", "客户ID", "客户Id",
        "customerNo", "customer_no", "clientNo", "client_no",
    ),
}

# 自动匹配依据（写审计，便于追溯：税号 / 名称 / 编号）。
MATCH_BASIS_TAX_NO = "税号精确匹配"
MATCH_BASIS_CUSTOMER_NO = "客户编号精确匹配"
MATCH_BASIS_NAME = "标准化名称匹配"
MATCH_BASIS_NONE = ""


def empty_customer_identifiers():
    """返回一份空的客户标识字典（三个字段均为空串）。"""
    return {"customer_name": "", "customer_tax_no": "", "customer_no": ""}


def _clean_identifier(value):
    """标识值清洗：只接受标量，复合组件（明细/附件）等一律忽略。"""
    if value is None or isinstance(value, (list, dict, tuple, set)):
        return ""
    return str(value).strip()


def _field_of_label(label):
    """label / key → 规范字段名（命中别名表），未命中返回空串。"""
    text = str(label or "").strip()
    for field, aliases in CUSTOMER_IDENTIFIER_ALIASES.items():
        if text in aliases:
            return field
    return ""


def extract_customer_identifiers(raw_form, aliases=None):
    """从钉钉审批表单提取客户标识（纯函数，不碰库）。

    ``raw_form`` 支持三种形态：

    1. ``{"form_component_values": [{"name"/"label": label, "value": v}, ...]}``
       ——钉钉审批详情的标准结构；
    2. 顶层直接放 label / 英文 key，如 ``{"客户名称": "...", "taxNo": "..."}``；
    3. JSON 字符串（``sample_mails.raw_form`` 存的就是 ``json.dumps(detail)``）。
       截断或损坏的 JSON 解析失败时返回空字典，**不猜**。

    同一字段命中多个来源时，先取 ``form_component_values`` 里的非空值，
    再看顶层 key；每个字段只取第一次非空命中。返回 :func:`empty_customer_identifiers`
    结构（值为原始串，归一交给 service 层）。
    """
    table = aliases or CUSTOMER_IDENTIFIER_ALIASES
    found = empty_customer_identifiers()
    data = raw_form
    if isinstance(data, (bytes, bytearray)):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError:
            return found
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return found
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return found
    if not isinstance(data, dict):
        return found

    comps = data.get("form_component_values") or []
    if isinstance(comps, list):
        for comp in comps:
            if not isinstance(comp, dict):
                continue
            label = str(comp.get("name") or comp.get("label") or "").strip()
            value = _clean_identifier(comp.get("value"))
            if not label or not value:
                continue
            field = _field_of_label(label)
            if field and not found[field]:
                found[field] = value

    for field in found:
        if found[field]:
            continue
        for alias in table.get(field, ()):
            value = _clean_identifier(data.get(alias))
            if value:
                found[field] = value
                break
    return found


def decide_customer_match(identifiers, *, tax_hits=(), customer_no_hits=(), name_hits=()):
    """客户匹配决策（纯函数）：税号 > 客户编号 > 标准化名称，唯一命中才挂接。

    ``identifiers`` 里的值是**已归一**的字符串（由 service 层调用
    ``tax_no_key`` / ``name_key`` 得到）：

    * ``tax_no``：归一后的税号（空串表示表单没填）；
    * ``customer_no``：去空白后的客户编号；
    * ``name_std``：归一后的标准名称。

    ``tax_hits`` / ``customer_no_hits`` / ``name_hits`` 是 service 层查出的候选
    列表（任意对象，本函数只按**数量**判唯一，不访问对象属性）。

    只有某一层「恰好 1 个候选」才自动挂接；命中多个立即判「不挂接」并停止，
    不退回更弱口径（避免挂错）。三层都没有唯一命中时保持「未关联」。

    返回字典：

    ``matched``
        是否唯一命中、可自动挂接。
    ``customer``
        唯一命中的候选对象（未命中为 None）。
    ``basis`` / ``value``
        命中依据与命中值（写入审计，便于追溯）。
    ``reason``
        未关联原因（字段为空 / 未命中 / 多候选），写入 ``field_missing`` 标注。
    """
    ids = identifiers or {}
    tax_no = str(ids.get("tax_no") or "").strip()
    customer_no = str(ids.get("customer_no") or "").strip()
    name_std = str(ids.get("name_std") or "").strip()

    tiers = (
        (MATCH_BASIS_TAX_NO, tax_no, tuple(tax_hits or ())),
        (MATCH_BASIS_CUSTOMER_NO, customer_no, tuple(customer_no_hits or ())),
        (MATCH_BASIS_NAME, name_std, tuple(name_hits or ())),
    )
    for basis, value, hits in tiers:
        if not value:
            continue
        if len(hits) == 1:
            return {
                "matched": True, "customer": hits[0], "basis": basis,
                "value": value, "reason": "",
            }
        if len(hits) > 1:
            return {
                "matched": False, "customer": None, "basis": MATCH_BASIS_NONE,
                "value": value,
                "reason": f"{basis}命中多个候选（{len(hits)} 条），转人工关联",
            }

    empty = [
        label for label, value in (
            ("税号", tax_no), ("客户编号", customer_no), ("标准化名称", name_std),
        ) if not value
    ]
    reason = ("、".join(empty) + "为空，无法自动匹配") if empty else \
        "税号/客户编号/标准化名称均未匹配到客户"
    return {
        "matched": False, "customer": None, "basis": MATCH_BASIS_NONE,
        "value": "", "reason": reason,
    }
