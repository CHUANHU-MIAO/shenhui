"""合同重复检测：编号前 11 位一致 + 金额一致 + 签订日相近，或名称与对方单位完全一致。"""
from datetime import timedelta

from utils import money

from models import Contract


def normalize_no(no):
    return (no or "").strip().upper()


def detect_duplicate_contract(no, name, counterparty, amount, sign_date, exclude_id=None):
    if not name and not no:
        return []
    conditions = []
    prefix = normalize_no(no)[:11]
    if len(prefix) >= 8:
        conditions.append(Contract.contract_no.like(prefix + "%"))
    if name and counterparty:
        conditions.append(
            (Contract.name == name.strip()) & (Contract.counterparty == counterparty.strip())
        )
    if not conditions:
        return []
    from sqlalchemy import or_

    query = Contract.query.filter(or_(*conditions))
    if exclude_id:
        query = query.filter(Contract.id != exclude_id)

    result = []
    for other in query.limit(50).all():
        exact = bool(
            name and counterparty
            and other.name == name.strip()
            and other.counterparty == counterparty.strip()
        )
        near_no = bool(prefix and len(prefix) >= 8 and normalize_no(other.contract_no).startswith(prefix))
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
