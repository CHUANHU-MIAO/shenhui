"""合同域规则：纯 Python，无数据库/HTTP 依赖。

- 状态机：允许的状态流转（唯一真相，路由/服务/模板共用）
- 编号生成：给定已有编号集合 → 下一个合同编号
- 查重规则：编号前缀+金额+签订日相近，或名称+对方单位完全一致
- 日期/看板：显示状态、账龄用日期计算
"""
from datetime import date, timedelta

from utils import money


# 状态机：合同状态流转的唯一定义
ALLOWED_TRANSITIONS = {
    "pending": ["active", "terminated"],
    "active": ["archived", "terminated"],
    "archived": [],
    "terminated": [],
}

STATUS_LABELS = {
    "pending": "待签署", "active": "履行中",
    "archived": "已归档", "terminated": "已终止",
}

STATUS_REVERSE = {v: k for k, v in STATUS_LABELS.items()}


def can_transition(current, target):
    return target in ALLOWED_TRANSITIONS.get(current, [])


def next_contract_no(existing_numbers, today=None):
    """给定同前缀编号集合，生成下一个 HT-年-0001 编号。

    existing_numbers: 已按前缀查出的编号字符串集合。
    注意：2026 年历史编号起点为 412，保留该兼容性。
    """
    today = today or date.today()
    year = today.year
    prefix = f"HT-{year}-"
    nums = []
    for no in existing_numbers:
        if no and no.startswith(prefix):
            tail = no[len(prefix):]
            if tail.isdigit():
                nums.append(int(tail))
    n = max(nums) + 1 if nums else (412 if year == 2026 else 1)
    return f"{prefix}{n:04d}"


def normalize_no(no):
    return (no or "").strip().upper()


def same_party(other, counterparty, customer_id=None, supplier_id=None):
    """两份合同是否指向同一对方主体。

    优先按主数据外键判定（客户改名后外键不变，文本会变），
    无外键的老数据退回文本比对，保证历史记录仍能查重。
    """
    if customer_id and getattr(other, "customer_id", None) == customer_id:
        return True
    if supplier_id and getattr(other, "supplier_id", None) == supplier_id:
        return True
    cp = (counterparty or "").strip()
    return bool(cp and (other.counterparty or "").strip() == cp)


def is_duplicate_candidate(no, name, counterparty, amount, sign_date, existing,
                           customer_id=None, supplier_id=None):
    """判断候选重复，在旧 utils.duplicate 规则上加"按主体判重"。

    existing: 由 repo 按宽松条件预筛出的合同对象集合（最多 50 条）。
    判定：名称 + 同一对方主体；或编号前缀≥8位 + 金额相同 + 签订日相差≤7天。
    同一主体含"同一客户/供应商档案"，不再依赖对方单位文本（改名后文本会变）。
    """
    if not name and not no:
        return []
    prefix = normalize_no(no)[:11]
    result = []
    for other in existing:
        exact = bool(
            name
            and same_party(other, counterparty, customer_id, supplier_id)
            and other.name == name.strip()
        )
        near_no = bool(prefix and len(prefix) >= 8
                       and normalize_no(other.contract_no).startswith(prefix))
        same_amount = abs(
            money.to_decimal(other.amount) - money.to_decimal(amount)
        ) < money.CENT
        near_date = bool(
            sign_date and other.sign_date
            and abs((other.sign_date - sign_date).days) <= 7
        )
        if exact or (near_no and same_amount and near_date):
            result.append(other)
    return result


def display_status(status, end_date, today=None):
    """履行中合同的细分显示：已到期/待续签/临期/履行中。"""
    if status == "pending":
        return "待签署"
    if status == "archived":
        return "已归档"
    if status == "terminated":
        return "已终止"
    today = today or date.today()
    if not end_date:
        return "履行中"
    remaining = (end_date - today).days
    if remaining < 0:
        return "已到期"
    if remaining <= 7:
        return "待续签"
    if remaining <= 30:
        return "临期"
    return "履行中"


def remaining_days(end_date, today=None):
    if not end_date:
        return None
    return (end_date - (today or date.today())).days
