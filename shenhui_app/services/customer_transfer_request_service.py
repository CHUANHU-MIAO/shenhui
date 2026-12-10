"""员工发起的客户移交申请：申请、撤回、经理确认。

申请阶段只落 ``customer_transfer_requests`` 与操作日志，不改客户归属，也不写
归属流水。经理同意时在同一事务内复用
``customer_transfer_service.transfer``，由既有唯一路径更新主负责人/部门并写
``customer_transfers``。所有权限、状态和接收人有效性均在服务端复查。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.exc import IntegrityError

from domain import customer_pool as pool_rules
from domain.context import GM, MANAGER, STAFF, SUPER, PermissionContext
from extensions import db
from models import Customer, CustomerCoOwner, CustomerTransferRequest, User
from services import customer_transfer_service as flow
from utils.audit import write_log
from utils.context_factory import build_permission_context


class TransferRequestError(Exception):
    """移交申请业务异常；``permission=True`` 时路由应返回 403。"""

    def __init__(self, message: str, *, permission: bool = False):
        super().__init__(message)
        self.permission = permission


def _context(user) -> PermissionContext:
    if isinstance(user, PermissionContext):
        return user
    return build_permission_context(user)


def _actor_label(actor) -> str:
    return (
        getattr(actor, "real_name", None)
        or getattr(actor, "username", None)
        or "系统"
    )


def _raise_permission(message: str) -> None:
    raise TransferRequestError(message, permission=True)


def _locked_customer(customer_id: int) -> Customer | None:
    return (
        db.session.query(Customer)
        .filter(Customer.id == customer_id)
        .with_for_update()
        .one_or_none()
    )


def _locked_request(request_id: int) -> CustomerTransferRequest | None:
    return (
        db.session.query(CustomerTransferRequest)
        .filter(CustomerTransferRequest.id == request_id)
        .with_for_update()
        .one_or_none()
    )


def _is_active_coowner(customer_id: int, user_id: int | None) -> bool:
    if user_id is None:
        return False
    return (
        db.session.query(CustomerCoOwner.id)
        .filter(
            CustomerCoOwner.customer_id == customer_id,
            CustomerCoOwner.user_id == user_id,
            CustomerCoOwner.status == "active",
        )
        .first()
        is not None
    )


def can_apply(customer, actor) -> bool:
    """只有当前主负责人可为私有客户发起申请，协办人不可发起。"""
    if customer is None or customer.is_deleted:
        return False
    ctx = _context(actor)
    return (
        customer.pool_status == pool_rules.PRIVATE
        and customer.owner_id is not None
        and customer.owner_id == ctx.user_id
        and not _is_active_coowner(customer.id, ctx.user_id)
    )


def can_decide(customer, actor) -> bool:
    """客户所属部门经理、GM 与超管可确认；协办人不得作为确认人。"""
    if customer is None or customer.is_deleted:
        return False
    ctx = _context(actor)
    if _is_active_coowner(customer.id, ctx.user_id):
        return False
    if ctx.role in (GM, SUPER):
        return True
    return (
        ctx.role == MANAGER
        and ctx.dept_id is not None
        and customer.dept_id == ctx.dept_id
    )


def _validate_receiver(customer: Customer, to_user: User | None) -> None:
    if to_user is None or to_user.id is None:
        raise TransferRequestError("接收人无效")
    if not to_user.can_login:
        raise TransferRequestError("接收人账号必须为启用状态")
    if to_user.id == customer.owner_id:
        raise TransferRequestError("接收人不能是原负责人")
    if customer.dept_id is None or to_user.dept_id != customer.dept_id:
        raise TransferRequestError("员工移交申请只能选择客户所属部门内的启用员工")


def _normalize_reason(reason) -> str:
    code = pool_rules.normalize_optional_reason(
        reason, pool_rules.TRANSFER_REASONS
    )
    if not code:
        raise TransferRequestError("移交申请必须选择字典中的原因编码")
    return code


def pending_for(user):
    """返回当前用户可见的 pending 申请查询。

    员工看本人申请，部门经理看本部门客户，GM/超管看全部；查询同时供工作台
    计数和经理审批列表使用，保证两处口径一致。
    """
    ctx = _context(user)
    query = (
        CustomerTransferRequest.query
        .join(Customer, Customer.id == CustomerTransferRequest.customer_id)
        .filter(
            CustomerTransferRequest.status == "pending",
            Customer.is_deleted.is_(False),
        )
    )
    if ctx.role == STAFF:
        query = query.filter(
            CustomerTransferRequest.applicant_id == ctx.user_id
        )
    elif ctx.role == MANAGER:
        if ctx.dept_id is None:
            query = query.filter(CustomerTransferRequest.id.is_(None))
        else:
            query = query.filter(Customer.dept_id == ctx.dept_id)
    elif ctx.role not in (GM, SUPER):
        query = query.filter(CustomerTransferRequest.id.is_(None))
    return query


def _cancel_request(row: CustomerTransferRequest, customer: Customer | None, actor,
                    reason: str) -> None:
    """把 pending 申请作废为 ``cancelled`` 并留操作日志（不提交事务）。

    与 ``customer_transfer_service.transfer`` 的取消口径一致：状态、裁决人、
    裁决时间、说明一起写，审批列表立即看不到这条申请。
    """
    now = datetime.now()
    row.status = "cancelled"
    row.decided_by_id = getattr(actor, "id", None)
    row.decided_at = now
    row.decision_note = reason
    row.updated_at = now
    write_log(
        "取消移交申请",
        "客户",
        customer.customer_no if customer is not None else str(row.customer_id),
        f"移交申请 #{row.id} 已取消：{reason}",
        operator=_actor_label(actor),
    )


def apply(customer, to_user, reason, note, actor):
    """主负责人发起移交申请；不改变客户归属，不写归属流水。"""
    if customer is None:
        raise TransferRequestError("客户不存在")
    locked = _locked_customer(customer.id)
    if locked is None or locked.is_deleted:
        raise TransferRequestError("客户不存在")
    # 申请所依据的客户快照与库里不一致（申请期间主负责人已被直接移交/离职移交
    # 改过）：拒绝并明确提示，不能让一条注定批不动的申请落库。
    if getattr(customer, "owner_id", None) != locked.owner_id:
        raise TransferRequestError(
            "客户负责人已变更，请刷新客户详情后重新发起移交申请")
    if not can_apply(locked, actor):
        _raise_permission("仅该客户当前主负责人可发起移交申请")
    if locked.pool_status != pool_rules.PRIVATE:
        raise TransferRequestError("只有私有客户可以发起移交申请")
    if getattr(actor, "dept_id", None) != locked.dept_id:
        raise TransferRequestError("移交申请只能在本部门内发起")

    _validate_receiver(locked, to_user)
    reason_code = _normalize_reason(reason)
    pending = (
        CustomerTransferRequest.query
        .filter_by(customer_id=locked.id, status="pending")
        .first()
    )
    if pending is not None:
        raise TransferRequestError("该客户已有待审批的移交申请")

    row = CustomerTransferRequest(
        customer_id=locked.id,
        applicant_id=getattr(actor, "id", None),
        from_user_id=locked.owner_id,
        to_user_id=to_user.id,
        reason=reason_code,
        note=(note or "").strip() or None,
        status="pending",
    )
    db.session.add(row)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        raise TransferRequestError("该客户已有待审批的移交申请") from None

    write_log(
        "申请移交客户",
        "客户",
        locked.customer_no,
        f"移交申请 #{row.id}；接收人 {to_user.real_name}；原因 {reason_code}",
        operator=_actor_label(actor),
    )
    db.session.commit()
    return row


def withdraw(request, actor):
    """申请人撤回 pending 申请：pending -> cancelled，不改变客户归属。"""
    if request is None:
        raise TransferRequestError("移交申请不存在")
    row = _locked_request(request.id)
    if row is None:
        raise TransferRequestError("移交申请不存在")
    if row.applicant_id != getattr(actor, "id", None):
        _raise_permission("只有申请人本人可以撤回移交申请")
    if row.status != "pending":
        raise TransferRequestError("该移交申请已处理，不能撤回")

    customer = db.session.get(Customer, row.customer_id)
    row.status = "cancelled"
    row.updated_at = datetime.now()
    write_log(
        "撤回移交申请",
        "客户",
        customer.customer_no if customer is not None else str(row.customer_id),
        f"移交申请 #{row.id} 由申请人撤回",
        operator=_actor_label(actor),
    )
    db.session.commit()
    return row


def decide(request, approved, actor, note=""):
    """确认或驳回 pending 申请；同意时复用既有 transfer 用例原子改归属。"""
    if request is None:
        raise TransferRequestError("移交申请不存在")

    # 与 apply 保持 customer -> request 的锁顺序，避免并发申请/审批死锁。
    initial = db.session.get(CustomerTransferRequest, request.id)
    if initial is None:
        raise TransferRequestError("移交申请不存在")
    customer = _locked_customer(initial.customer_id)
    if customer is None or customer.is_deleted:
        raise TransferRequestError("客户不存在")
    row = _locked_request(request.id)
    if row is None:
        raise TransferRequestError("移交申请不存在")
    if not can_decide(customer, actor):
        _raise_permission("仅客户所属部门经理、总经理或超管可审批移交申请")
    if row.status != "pending":
        db.session.rollback()
        raise TransferRequestError("该移交申请已处理，不能重复审批")

    decision_note = (note or "").strip()
    if not approved and not decision_note:
        raise TransferRequestError("驳回移交申请必须填写原因")

    if approved:
        if row.from_user_id != customer.owner_id:
            # 审批前复查：申请提交后客户主负责人已被直接移交/离职移交/认领改过。
            # 旧申请不能再批（会把归属从 A 直接写到 B，覆盖中间的真实归属），
            # 也不能留成 pending 幽灵单：置 cancelled 后提交，再抛业务异常。
            _cancel_request(row, customer, actor, "客户负责人已变更")
            db.session.commit()
            raise TransferRequestError("客户负责人已变更，移交申请已取消")
        to_user = db.session.get(User, row.to_user_id)
        _validate_receiver(customer, to_user)

        row.status = "approved"
        row.decided_by_id = getattr(actor, "id", None)
        row.decided_at = datetime.now()
        row.decision_note = decision_note or None
        row.updated_at = row.decided_at
        db.session.flush()

        transfer_note_parts = [
            (row.note or "").strip(),
            f"员工移交申请 #{row.id}",
        ]
        if decision_note:
            transfer_note_parts.append(f"审批意见：{decision_note}")
        transfer_note = "；".join(part for part in transfer_note_parts if part)
        write_log(
            "审批客户移交",
            "客户",
            customer.customer_no,
            f"移交申请 #{row.id} 通过；{row.from_user.real_name if row.from_user else '原负责人'}"
            f" → {to_user.real_name}；原因 {row.reason}"
            + (f"；审批意见：{decision_note}" if decision_note else ""),
            operator=_actor_label(actor),
        )
        try:
            # transfer 内部锁定客户、原子更新归属并提交；此处已 flush 的申请裁决
            # 字段一并由该事务提交，避免“客户已移交、申请仍 pending”的窗口。
            flow.transfer(
                customer,
                to_user,
                actor=actor,
                reason=row.reason,
                note=transfer_note,
                source="transfer_request",
            )
        except flow.TransferError as exc:
            db.session.rollback()
            raise TransferRequestError(str(exc)) from None
        return row

    row.status = "rejected"
    row.decided_by_id = getattr(actor, "id", None)
    row.decided_at = datetime.now()
    row.decision_note = decision_note
    row.updated_at = row.decided_at
    write_log(
        "审批客户移交",
        "客户",
        customer.customer_no,
        f"移交申请 #{row.id} 驳回；原因 {row.reason}；审批意见：{decision_note}",
        operator=_actor_label(actor),
    )
    db.session.commit()
    return row
