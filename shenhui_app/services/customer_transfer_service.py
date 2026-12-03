"""客户资产流转服务：移交 / 释放 / 认领 / 锁定。

所有操作都在一个事务内完成：更新客户绑定 → 写 customer_transfers 流水 → 写操作日志。
调用方负责权限校验（utils.customer_scope），本层只保证数据一致性。
"""
from flask_login import current_user

from extensions import db
from models import Customer, CustomerClaim, CustomerTransfer, User
from utils.audit import write_log
from utils.people import user_name


class TransferError(Exception):
    pass


def _actor_id(actor=None):
    actor = actor or current_user
    return getattr(actor, "id", None)


def _log(customer, action, from_user, to_user, operator, reason="", source="manual"):
    """写流转流水（只增不改）。"""
    row = CustomerTransfer(
        customer_id=customer.id,
        from_user_id=getattr(from_user, "id", None),
        from_user_name=getattr(from_user, "real_name", None) or (from_user or ""),
        to_user_id=getattr(to_user, "id", None) if isinstance(to_user, User) else None,
        to_user_name=(to_user.real_name if isinstance(to_user, User) else (to_user or "") or None),
        operator_id=getattr(operator, "id", None),
        operator_name=user_name(getattr(operator, "id", None)),
        action=action,
        reason=reason or None,
        source=source,
    )
    db.session.add(row)
    return row


def transfer(customer, to_user, actor=None, reason="", source="manual"):
    """独占转移：owner_id 从原持有人改为 to_user，原持有人立即失去权限。"""
    actor = actor or current_user
    if customer.pool != "private":
        raise TransferError("只有私有客户可以移交，公共池客户请先认领")
    if to_user is None or getattr(to_user, "id", None) == customer.owner_id:
        raise TransferError("接收人不能是原持有人")
    from_user = customer.owner
    old_name = customer.owner_name
    customer.owner_id = to_user.id
    customer.owner_name = to_user.real_name
    # 跨部门移交时同步部门，保证新持有人的数据范围能覆盖
    if to_user.dept_id:
        customer.dept_id = to_user.dept_id
    customer.claim_status = ""
    _log(customer, "transfer", from_user, to_user, actor, reason, source)
    write_log("客户移交", "客户", customer.customer_no,
              f"{old_name or '—'} → {to_user.real_name}",
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def release(customer, actor=None, reason="", source="manual"):
    """释放到公共池：清空绑定，客户对所有销售员工开放名称+地区。"""
    actor = actor or current_user
    if customer.pool != "private":
        raise TransferError("该客户不在私有池，无需释放")
    from_user = customer.owner
    customer.owner_id = None
    customer.owner_name = None
    customer.pool = "public"
    customer.claim_status = ""
    _log(customer, "release", from_user, None, actor, reason, source)
    write_log("客户释放", "客户", customer.customer_no, "释放到公共客户池",
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def lock(customer, actor=None, reason=""):
    """总经理锁定公共客户：从公共池列表消失，员工完全看不到。"""
    actor = actor or current_user
    if customer.pool != "public":
        raise TransferError("只有公共池客户可以锁定")
    customer.claim_status = "总经理锁定"
    _log(customer, "lock", customer.owner, None, actor, reason)
    write_log("锁定公共客户", "客户", customer.customer_no, reason or "总经理锁定",
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def unlock(customer, actor=None, reason=""):
    """解除总经理锁定，客户重新出现在公共池。"""
    actor = actor or current_user
    if customer.claim_status != "总经理锁定":
        raise TransferError("该客户未被总经理锁定")
    customer.claim_status = ""
    _log(customer, "unlock", None, None, actor, reason)
    write_log("解锁公共客户", "客户", customer.customer_no, reason or "解除锁定",
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return customer


def claim(customer, claimant, actor=None):
    """员工认领公共客户：客户状态置为已锁定，生成认领审批单（纸条）。

    认领人所属部门的部门经理为默认审批人；无部门经理时由总经理/超管审批。
    """
    actor = actor or current_user
    if customer.pool != "public":
        raise TransferError("只有公共池客户可以认领")
    if customer.claim_status:
        raise TransferError("该客户已锁定或正在审批中，不能重复认领")
    # 同一客户只能有一个待审批认领单
    pending = CustomerClaim.query.filter_by(customer_id=customer.id, status="pending").first()
    if pending:
        raise TransferError("该客户已有待审批的认领申请")

    customer.claim_status = "待审批"
    approver = None
    dept_id = getattr(claimant, "dept_id", None)
    if dept_id:
        approver = User.query.filter_by(dept_id=dept_id, is_dept_manager=True, status="启用").first()
    claim_row = CustomerClaim(
        customer_id=customer.id,
        claimant_id=claimant.id,
        claimant_name=claimant.real_name,
        approver_id=getattr(approver, "id", None),
        approver_name=approver.real_name if approver else None,
        status="pending",
    )
    db.session.add(claim_row)
    _log(customer, "claim", None, claimant, actor, "员工认领公共客户")
    write_log("认领公共客户", "客户", customer.customer_no,
              f"{claimant.real_name} 认领，待审批",
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return claim_row


def approve_claim(claim_row, approved, actor=None, opinion=""):
    """审批认领：通过 → 绑定给认领人转私有；驳回 → 回公共池。"""
    actor = actor or current_user
    if claim_row.status != "pending":
        raise TransferError("该认领单已处理")
    from datetime import datetime
    customer = db.session.get(Customer, claim_row.customer_id)
    claimant = db.session.get(User, claim_row.claimant_id)
    claim_row.status = "approved" if approved else "rejected"
    claim_row.opinion = opinion or None
    claim_row.approver_id = claim_row.approver_id or _actor_id(actor)
    claim_row.approver_name = claim_row.approver_name or user_name(_actor_id(actor))
    claim_row.approved_at = datetime.now()

    if approved:
        customer.pool = "private"
        customer.owner_id = claimant.id
        customer.owner_name = claimant.real_name
        customer.dept_id = claimant.dept_id or customer.dept_id
        customer.claim_status = ""
        _log(customer, "claim", None, claimant, actor, "认领审批通过")
        msg = "认领通过，客户已转为私有"
    else:
        customer.claim_status = ""
        _log(customer, "release", claimant, None, actor, "认领驳回，退回公共池")
        msg = "认领被驳回，客户已退回公共池"
    write_log("审批认领", "客户", customer.customer_no, msg,
              operator=user_name(_actor_id(actor)))
    db.session.commit()
    return claim_row


def batch_release(from_user, actor=None, reason="离职批量释放", customer_ids=None):
    """批量释放某人名下全部私有客户到公共池（离职一键释放）。"""
    actor = actor or current_user
    query = Customer.query.filter(Customer.owner_id == from_user.id, Customer.pool == "private")
    if customer_ids:
        query = query.filter(Customer.id.in_(customer_ids))
    customers = query.all()
    released = 0
    for customer in customers:
        from_user_obj = customer.owner
        customer.owner_id = None
        customer.owner_name = None
        customer.pool = "public"
        customer.claim_status = ""
        _log(customer, "release", from_user_obj, None, actor, reason)
        released += 1
    if released:
        write_log("离职批量释放", "客户", from_user.real_name,
                  f"释放 {released} 家客户到公共池", operator=user_name(_actor_id(actor)))
        db.session.commit()
    return released


def batch_transfer(from_user, to_user, actor=None, reason="离职批量移交", customer_ids=None):
    """批量移交某人名下全部私有客户（离职一键移交）。"""
    actor = actor or current_user
    query = Customer.query.filter(Customer.owner_id == from_user.id, Customer.pool == "private")
    if customer_ids:
        query = query.filter(Customer.id.in_(customer_ids))
    customers = query.all()
    moved = 0
    for customer in customers:
        from_user_obj = customer.owner
        customer.owner_id = to_user.id
        customer.owner_name = to_user.real_name
        if to_user.dept_id:
            customer.dept_id = to_user.dept_id
        customer.claim_status = ""
        _log(customer, "transfer", from_user_obj, to_user, actor, reason)
        moved += 1
    if moved:
        write_log("离职批量移交", "客户", from_user.real_name,
                  f"移交 {moved} 家客户给 {to_user.real_name}",
                  operator=user_name(_actor_id(actor)))
        db.session.commit()
    return moved
