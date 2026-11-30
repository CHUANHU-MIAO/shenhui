"""应收账龄域规则（阶段 8 / M1）：纯 Python，可单测、可审计。

红线（规划）：账龄/金额精确计算一律代码完成，AI 只做识别建议。
应收余额 = 合同额 - 有效收款合计（实时算，不存冗余字段）。
"""
from datetime import date

from utils import money


# 账龄从到期日起算：未到期（负数）才是"未逾期"；逾期后按天数分桶
AGING_BUCKETS = [
    (0, 30, "1-30天"),
    (31, 60, "31-60天"),
    (61, 90, "61-90天"),
    (91, 180, "91-180天"),
    (181, 10 ** 9, "180天以上"),
]


def receivable_balance(contract_amount, payments):
    """应收余额 = 合同额 - 有效收款。payments 为 (amount, status) 可迭代。

    全程 Decimal 精确到分：浮点会让"合同 1000.00 - 收款 333.33 - 333.33 = 333.34"
    这类账出现一分钱漂移。
    """
    received = money.sum_of(p[0] for p in payments if p[1] == "有效")
    return money.to_decimal(contract_amount) - received


def aging_days(due_date, today=None):
    """账龄天数：到期日起算，未到期为负。"""
    if not due_date:
        return None
    today = today or date.today()
    return (today - due_date).days


def aging_bucket(days):
    """账龄分桶。负数（未到期）归"未逾期"。"""
    if days is None:
        return "无到期日"
    if days < 0:
        return "未逾期"
    for lo, hi, label in AGING_BUCKETS:
        if lo <= days <= hi:
            return label
    return "180天以上"


def aging_summary(contracts, payments_by_contract, today=None):
    """按账龄桶汇总应收余额，供看板展示。

    contracts: [(id, amount, end_date), ...]
    payments_by_contract: {contract_id: [(amount, status), ...]}
    """
    summary = {"未逾期": money.ZERO}
    for _lo, _hi, label in AGING_BUCKETS:
        summary[label] = money.ZERO
    summary["无到期日"] = money.ZERO
    for cid, amount, end_date in contracts:
        balance = receivable_balance(amount, payments_by_contract.get(cid, []))
        if balance <= 0:
            continue
        label = aging_bucket(aging_days(end_date, today))
        summary[label] = summary[label] + balance
    return summary


def ai_suggestion_to_fields(fields, defaults=None):
    """AI 识别结果 → 字段字典（只产建议，不写库；人工确认后由服务层落库）。

    仅保留已知字段，过滤多余键；数值字段保持字符串，交给服务层校验。
    """
    allowed = {"invoice_no", "title", "amount", "invoice_date", "remark"}
    result = dict(defaults or {})
    for key in allowed:
        if key in fields and fields[key] not in (None, ""):
            result[key] = fields[key]
    return result
