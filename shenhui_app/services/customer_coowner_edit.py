"""A3 协办人可编辑业务字段白名单（字段级授权，补齐 D43 的未决项）。

背景（V1.3 表 3-2 line 347 vs 表 3-3 line 373）
---------------------------------------------
V1.3 表 3-2 写协办人可「查看完整档案、**编辑业务字段**、填写进展、上传附件」，
表 3-3 又写「编辑客户：**仅本人主负责**」，两者冲突且基线未定义「业务字段」的
字段清单。D41/D43 之前一律按**严格解**处理：协办人编辑客户主数据 403。
本模块按客户已确认口径给出「业务字段」清单，把协办人的编辑权**收敛到白名单**：

* 可编辑（固定常量，后续可配置）：``industry`` 行业、``region`` 地区、
  ``country`` 国别（2026-12-18 与地区联动）、``region_code`` 地区编码、
  ``type`` 客户类型、``address`` 地址、``remark`` 备注；
* 只读：``name`` / ``std_name``、``tax_no`` / ``credit_code``、``customer_no``、
  ``owner_id`` / ``dept_id``、``stage``、``last_deal_date``、
  ``pool_status`` / ``claim_status`` / ``release_reason``、``status``、``level``、
  ``is_deleted``；自定义字段本包不动（同样不在白名单）。

拒绝口径（fail-closed）
-----------------------
协办人一次提交里**只要**含任何非白名单字段的**变更**，整次拒绝：不得静默丢弃、
不得部分保存。值与原值相同的字段（含未提交字段）视为「没改」，直接忽略。

分层
----
本模块是**纯判定 + 过滤**，不写库、不触 HTTP：路由拿到 ``(allowed, rejected)``
后自行决定 403/回显与调 ``customer_service.update_customer``。
协办身份判定复用 ``services/customer_coowner_service`` 现有查询，不另抄一套。
"""
from __future__ import annotations

from services import customer_coowner_service as coowners

# 协办人可编辑的业务字段白名单（固定常量；列名 = customers 表列名）。
# 后续要配置化时，这里换成读取配置即可，调用方不感知。
COOWNER_EDITABLE_FIELDS: tuple[str, ...] = (
    "industry",      # 行业
    "country",       # 国别（与地区联动，2026-12-18）
    "region",        # 地区
    "region_code",   # 地区编码
    "type",          # 客户类型
    "address",       # 地址
    "remark",        # 备注
)

# 字段中文名（提示语用，避免把列名直接抛给用户）。
FIELD_LABELS: dict[str, str] = {
    "customer_no": "客户编号",
    "name": "客户名称",
    "std_name": "标准化名称",
    "credit_code": "统一社会信用代码",
    "tax_no": "税号",
    "type": "客户类型",
    "stage": "客户阶段",
    "industry": "行业",
    "country": "国别",
    "region": "地区",
    "region_code": "地区编码",
    "level": "客户等级",
    "status": "状态",
    "owner_id": "主负责人",
    "dept_id": "归属部门",
    "address": "地址",
    "remark": "备注",
    "last_deal_date": "成交日期",
    "pool_status": "池状态",
    "claim_status": "认领状态",
    "release_reason": "释放原因",
    "is_deleted": "删除标记",
}

# 需要在提交体里被「变更检测」的客户业务字段（表单可能下发的列）。
# 白名单之外的成员只要值有变化就会进 rejected。
TRACKED_FIELDS: tuple[str, ...] = (
    "customer_no", "name", "credit_code", "tax_no", "type", "stage",
    "industry", "region", "region_code", "level", "status",
    "country",
    "owner_id", "dept_id", "address", "remark",
)

# 非「客户业务字段」的控件/辅助键：它们不代表主数据变更，直接跳过，
# 避免协办人填备注等白名单字段时被 ``also_supplier`` / ``contact_phone`` 误伤。
IGNORED_KEYS: frozenset[str] = frozenset({
    "csrf_token", "embed", "confirm", "also_supplier",
    "coowner_edit",
    "contact_name", "contact_phone",
    "deal_date", "basis", "relation_note", "__custom__",
})

# 自定义字段键前缀（cf_0001 形式）：本包不动，一律视为非白名单 → 有提交即拒绝。
CUSTOM_FIELD_PREFIX = "cf"


def is_active_coowner(customer, user_id) -> bool:
    """当前用户是否该客户的**有效**协办人（复用协办服务的现有查询）。

    ``customer_coowner_service.coowner_user_ids`` 已经是「只数 status='active'」
    的口径（与上限统计、详情页展示同源），这里不再复制 SQL。
    """
    if customer is None or getattr(customer, "id", None) is None:
        return False
    if user_id is None:
        return False
    return int(user_id) in coowners.coowner_user_ids(customer)


def _norm(value) -> str:
    """比较口的归一：None → ""，其余转字符串去首尾空白（数字也能与表单串对齐）。"""
    if value is None:
        return ""
    return str(value).strip()


def filter_coowner_update(customer, data):
    """把协办人的提交体拆成 ``(allowed_data, rejected_fields)``。

    规则（逐字段，对比客户**当前值**与 ``data`` 中的提交值）：

    * ``data`` 里**空值**（``None`` / ""）视为「控件没提交」——协办人编辑态里非白名单
      控件被 ``disabled``，浏览器根本不会带它们的键；``form_data()`` 又会把缺失键
      补成 ""/None。若把这种空值当成"变更"，协办人连白名单字段都存不下去（D26 同类
      陷阱）。因此空值一律忽略，既不算允许也不算拒绝；
    * 值相同 → 忽略；
    * 值不同且在 ``COOWNER_EDITABLE_FIELDS`` → 进 ``allowed_data``；
    * 值不同（非空）且不在白名单 → 进 ``rejected_fields``（哪怕同一次也带了白名单变更）。

    ``rejected_fields`` 非空时调用方必须**整次拒绝、零写库**。
    """
    allowed: dict = {}
    rejected: list[str] = []
    for key, value in (data or {}).items():
        if key == "__custom__":
            # 表单把 cf_* 收进嵌套键；协办人自定义字段一律不可改。
            # 有任一非空提交（伪造表单/脚本）→ 整次拒绝，不静默丢弃。
            if any(_norm(v) for v in (value or {}).values()):
                rejected.append("自定义字段")
            continue
        if key in IGNORED_KEYS or key.startswith("__"):
            continue
        is_custom = key.lower().startswith(CUSTOM_FIELD_PREFIX)
        editable = key in COOWNER_EDITABLE_FIELDS
        if not is_custom and key not in TRACKED_FIELDS:
            continue  # 未知键（非客户业务字段）忽略
        norm = _norm(value)
        if is_custom:
            # 自定义字段不在本包白名单：有提交（非空）即拒绝。
            if norm:
                rejected.append(key)
            continue
        if norm == _norm(getattr(customer, key, None)):
            continue  # 没改 → 忽略
        if editable:
            allowed[key] = value
        elif norm:
            # 非白名单字段：有非空提交且值不同 → 拒绝；空值视为控件未提交，忽略。
            rejected.append(key)
    return allowed, rejected


def rejected_message(rejected_fields) -> str:
    """把被拒字段组合成给用户看的、明确的整次拒绝提示。"""
    labels = "、".join(
        "自定义字段" if f.lower().startswith(CUSTOM_FIELD_PREFIX)
        else FIELD_LABELS.get(f, f)
        for f in _dedupe(rejected_fields)
    )
    return (
        f"协办人只能修改业务字段（{'、'.join(FIELD_LABELS[f] for f in COOWNER_EDITABLE_FIELDS)}）"
        f"；本次提交包含无权修改的字段：{labels}。整次未保存，请移除这些改动后重试"
        "（V1.3 表 3-2 协办人「编辑业务字段」白名单口径）。"
    )


def _dedupe(items):
    seen = set()
    out = []
    for item in items or ():
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out
