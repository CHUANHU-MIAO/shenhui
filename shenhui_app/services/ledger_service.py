"""凭证流水服务（阶段 6）：append-only 记账与冲销。

红线：业务金额不可直接改；调整金额只能通过冲销 + 新增凭证实现。
现阶段只有接口与表结构，M1 回款登记时开始接入。
"""
from extensions import db
from utils import money
from models import LedgerEntry
from services.transaction import atomic


def next_entry_no():
    from datetime import date
    prefix = f"PZ-{date.today().year}-"
    rows = LedgerEntry.query.filter(LedgerEntry.entry_no.like(prefix + "%")).all()
    nums = []
    for r in rows:
        tail = r.entry_no[len(prefix):]
        if tail.isdigit():
            nums.append(int(tail))
    return f"{prefix}{max(nums) + 1 if nums else 1:05d}"


def append(biz_type, biz_id, direction, amount, summary, operator=None):
    """记一笔凭证。direction: debit(增) / credit(减)。"""
    if direction not in ("debit", "credit"):
        raise ValueError("凭证方向只能是 debit 或 credit")
    entry = LedgerEntry(
        entry_no=next_entry_no(),
        biz_type=biz_type, biz_id=biz_id,
        direction=direction, amount=money.to_decimal(amount), summary=summary,
        operator_id=getattr(operator, "id", None),
        operator_name=(getattr(operator, "real_name", "") or getattr(operator, "username", "") or "系统"),
    )
    db.session.add(entry)
    return entry


def reverse(entry_id, operator=None, reason=""):
    """冲销：新增一条反向凭证，原记录不动。返回冲销凭证。"""
    original = db.session.get(LedgerEntry, entry_id)
    if original is None:
        raise ValueError("凭证不存在")
    if original.reverses_id:
        raise ValueError("冲销凭证不可再次冲销")
    opposite = "credit" if original.direction == "debit" else "debit"
    rev = LedgerEntry(
        entry_no=next_entry_no(),
        biz_type=original.biz_type, biz_id=original.biz_id,
        direction=opposite, amount=original.amount,
        summary=f"冲销 {original.entry_no}" + (f"：{reason}" if reason else ""),
        reverses_id=original.id,
        operator_id=getattr(operator, "id", None),
        operator_name=(getattr(operator, "real_name", "") or getattr(operator, "username", "") or "系统"),
    )
    db.session.add(rev)
    return rev


def balance_of(biz_type, biz_id):
    """按凭证算净额：debit 加，credit 减。"""
    rows = LedgerEntry.query.filter_by(biz_type=biz_type, biz_id=biz_id).all()
    total = money.ZERO
    for row in rows:
        total += row.amount if row.direction == "debit" else -row.amount
    return total
