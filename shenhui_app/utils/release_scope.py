"""客户释放权限口径：申请、审批与直接释放分开判定。"""
from __future__ import annotations

from domain.customer_pool import PRIVATE
from domain.context import GM, MANAGER, SUPER, PermissionContext
from models import User
from utils.context_factory import build_permission_context


def _context(ctx_or_user: PermissionContext | User) -> PermissionContext:
    if isinstance(ctx_or_user, PermissionContext):
        return ctx_or_user
    return build_permission_context(ctx_or_user)


def can_apply_release(customer, ctx: PermissionContext | User) -> bool:
    """仅当前主负责人可申请释放，且客户必须处于私有池。"""
    if customer is None or getattr(customer, "is_deleted", False):
        return False
    context = _context(ctx)
    return (
        customer.pool_status == PRIVATE
        and customer.owner_id is not None
        and customer.owner_id == context.user_id
    )


def can_approve_release(customer, ctx: PermissionContext | User) -> bool:
    """部门经理审批本部门客户；GM/SUPER 可审批任意部门客户。"""
    if customer is None or getattr(customer, "is_deleted", False):
        return False
    context = _context(ctx)
    if context.role in (GM, SUPER):
        return True
    return (
        context.role == MANAGER
        and context.dept_id is not None
        and customer.dept_id == context.dept_id
    )


def can_direct_release(customer, ctx: PermissionContext | User) -> bool:
    """部门经理可直接释放本部门客户；员工不可直接释放。"""
    return can_approve_release(customer, ctx)
