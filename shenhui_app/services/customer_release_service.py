"""客户释放申请、审批与直接释放用例。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.exc import IntegrityError

from config import DEPT_MANAGER
from domain import customer_pool as pool_rules
from domain.context import PermissionContext
from extensions import db
from models import (
    Customer,
    CustomerReleaseRequest,
    Role,
    User,
    USER_STATUS_ACTIVE,
)
from services import customer_transfer_service as flow
from services import notification_service
from utils.audit import write_log
from utils.release_scope import (
    can_apply_release,
    can_approve_release,
    can_direct_release,
)


EVENT_RELEASE_APPLIED = "release.applied"
EVENT_RELEASE_APPROVED = "release.approved"
EVENT_RELEASE_REJECTED = "release.rejected"


class ReleaseError(Exception):
    """释放流程统一业务异常；permission=True 时路由转 403。"""

    def __init__(self, message: str, *, permission: bool = False):
        super().__init__(message)
        self.permission = permission


def _raise_permission(message: str) -> None:
    raise ReleaseError(message, permission=True)


def _locked_customer(customer_id: int) -> Customer | None:
    return (
        db.session.query(Customer)
        .filter(Customer.id == customer_id)
        .with_for_update()
        .one_or_none()
    )


def _locked_request(request_id: int) -> CustomerReleaseRequest | None:
    return (
        db.session.query(CustomerReleaseRequest)
        .filter(CustomerReleaseRequest.id == request_id)
        .with_for_update()
        .one_or_none()
    )


def _release_reason(value: str) -> str:
    try:
        return pool_rules.require_release_reason(value)
    except pool_rules.PoolRuleError as exc:
        raise ReleaseError(str(exc)) from None


def _department_manager(dept_id: int | None) -> User | None:
    if dept_id is None:
        return None
    return (
        User.query
        .join(Role, User.role_id == Role.id)
        .filter(
            User.dept_id == dept_id,
            User.status == USER_STATUS_ACTIVE,
            Role.name == DEPT_MANAGER,
        )
        .first()
    )


def _notify(customer: Customer, users, event: str, title: str, body: str):
    return notification_service.emit(
        event,
        "customer",
        customer.customer_no,
        users,
        title,
        body,
        "/crm/release-requests",
    )


def apply(customer, applicant, reason_code, note=""):
    """主负责人提交释放申请；只落申请，不改变客户归属。"""
    if customer is None:
        raise ReleaseError("客户不存在")
    locked = _locked_customer(customer.id)
    if locked is None or locked.is_deleted:
        raise ReleaseError("客户不存在")

    context = applicant if isinstance(applicant, PermissionContext) else applicant
    if not can_apply_release(locked, context):
        _raise_permission("仅当前主负责人可申请释放私有客户")

    reason = _release_reason(reason_code)
    pending = (
        CustomerReleaseRequest.query
        .filter_by(customer_id=locked.id, status="pending")
        .first()
    )
    if pending is not None:
        raise ReleaseError("该客户已有待审批的释放申请")

    request = CustomerReleaseRequest(
        customer_id=locked.id,
        applicant_id=getattr(applicant, "id", None),
        reason_code=reason,
        note=(note or "").strip() or None,
        status="pending",
    )
    db.session.add(request)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        raise ReleaseError("该客户已有待审批的释放申请") from None

    manager = _department_manager(locked.dept_id)
    if manager is not None:
        _notify(
            locked,
            manager,
            EVENT_RELEASE_APPLIED,
            "客户释放申请待审批",
            "主负责人已提交客户释放申请，请审批。",
        )
    write_log(
        "申请释放客户",
        "客户",
        locked.customer_no,
        f"释放申请 #{request.id}；原因 {reason}",
        operator=getattr(applicant, "real_name", None)
        or getattr(applicant, "username", None),
    )
    db.session.commit()
    return request


def decide(request, approved, actor, opinion=""):
    """审批释放申请；批准先复用统一 release 用例。"""
    if request is None:
        raise ReleaseError("释放申请不存在")
    row = _locked_request(request.id)
    if row is None:
        raise ReleaseError("释放申请不存在")
    if row.status != "pending":
        raise ReleaseError("该释放申请已处理，不能重复审批")

    customer = _locked_customer(row.customer_id)
    if customer is None or customer.is_deleted:
        raise ReleaseError("客户不存在")
    if not can_approve_release(customer, actor):
        _raise_permission("无权审批该客户的释放申请")

    opinion_text = (opinion or "").strip()
    if approved:
        release_note = (row.note or "").strip()
        if opinion_text:
            release_note = (
                f"{release_note}\n审批意见：{opinion_text}".strip()
            )
        # 先把申请置为 approved 并在同一事务里 flush，再调用 flow.release；
        # flow.release 内部 commit 会把“申请已批准 + 客户已释放”一起提交，
        # 避免“客户已释放、申请仍 pending”的窗口（崩溃一致性）。
        row.status = "approved"
        row.approver_id = getattr(actor, "id", None)
        row.opinion = opinion_text or None
        row.decided_at = datetime.now()
        db.session.flush()
        write_log(
            "审批客户释放",
            "客户",
            customer.customer_no,
            f"释放申请 #{row.id} 通过；原因 {row.reason_code}"
            + (f"；审批意见：{opinion_text}" if opinion_text else ""),
            operator=getattr(actor, "real_name", None)
            or getattr(actor, "username", None),
        )
        try:
            flow.release(
                customer,
                actor=actor,
                reason=row.reason_code,
                note=release_note,
            )
        except flow.TransferError as exc:
            db.session.rollback()
            raise ReleaseError(str(exc)) from None

        applicant = (
            row.applicant
            or db.session.get(User, row.applicant_id)
        )
        _notify(
            customer,
            applicant,
            EVENT_RELEASE_APPROVED,
            "客户释放申请已通过",
            "客户已释放至公共客户池。",
        )
        db.session.commit()
        return row

    row.status = "rejected"
    row.approver_id = getattr(actor, "id", None)
    row.opinion = opinion_text or None
    row.decided_at = datetime.now()
    write_log(
        "审批客户释放",
        "客户",
        customer.customer_no,
        f"释放申请 #{row.id} 驳回；原因 {row.reason_code}"
        + (f"；审批意见：{opinion_text}" if opinion_text else ""),
        operator=getattr(actor, "real_name", None)
        or getattr(actor, "username", None),
    )
    applicant = row.applicant or db.session.get(User, row.applicant_id)
    _notify(
        customer,
        applicant,
        EVENT_RELEASE_REJECTED,
        "客户释放申请被驳回",
        "释放申请未通过，客户归属保持不变。",
    )
    db.session.commit()
    return row


def withdraw(request, actor):
    """申请人撤回自己待审批的释放申请：``pending → cancelled``。

    不改变客户归属与池状态，也不产生审批通知；只有申请人本人可以撤回，
    经理/GM/超管不能代撤回（服务端强制）。状态写入现有字符串列，无迁移。
    """
    if request is None:
        raise ReleaseError("释放申请不存在")
    row = _locked_request(request.id)
    if row is None:
        raise ReleaseError("释放申请不存在")
    if row.applicant_id != getattr(actor, "id", None):
        _raise_permission("只有申请人本人可以撤回释放申请")
    if row.status != "pending":
        raise ReleaseError("该释放申请已处理，不能撤回")

    customer = db.session.get(Customer, row.customer_id)
    row.status = "cancelled"
    row.opinion = "申请人撤回"
    row.decided_at = datetime.now()
    write_log(
        "撤回释放申请",
        "客户",
        customer.customer_no if customer is not None else str(row.customer_id),
        f"释放申请 #{row.id} 由申请人撤回",
        operator=getattr(actor, "real_name", None)
        or getattr(actor, "username", None),
    )
    db.session.commit()
    return row


def direct_release(customer, actor, reason_code, note=""):
    """经理本部门 / GM / SUPER 直接释放，复用既有归属流水与通知。"""
    if customer is None:
        raise ReleaseError("客户不存在")
    locked = _locked_customer(customer.id)
    if locked is None or locked.is_deleted:
        raise ReleaseError("客户不存在")
    if not can_direct_release(locked, actor):
        _raise_permission("仅本部门经理、总经理或超管可直接释放")
    _release_reason(reason_code)
    try:
        return flow.release(locked, actor=actor, reason=reason_code, note=note)
    except flow.TransferError as exc:
        db.session.rollback()
        raise ReleaseError(str(exc)) from None
