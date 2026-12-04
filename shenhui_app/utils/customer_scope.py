"""CRM 客户数据范围：基于 PermissionContext 统一过滤。

规则（V1.3）：
- 超管：不参与业务操作（业务接口提前拦截）。
- 总经理：全部销售部门客户。
- 部门经理：本部门客户。
- 员工：自己主负责 或 自己协办。
- 公共池：销售条线可见，但详情脱敏。
- 锁定客户：仅总经理/超管可见。

PermissionGrant 可作为角色之外的补充授权：
- customer.view.dept  / customer.view.all
- customer.edit.dept  / customer.edit.all
- customer.transfer / customer.transfer.cross_dept
- customer.release / customer.lock / customer.approve_claim
"""
from __future__ import annotations

from flask import abort
from sqlalchemy import or_

from domain.context import GM, MANAGER, STAFF, SUPER, PermissionCode, PermissionContext, role_of
from extensions import db
from models import Customer, CustomerCoOwner, User
from utils.context_factory import build_permission_context


# 公共池返回字段白名单
PUBLIC_FIELDS = (
    "id", "customer_no", "name", "std_name", "region", "region_code", "stage", "pool_status"
)


def _active_coowner_subquery(user_id: int):
    """当前用户作为有效协办人的客户 ID 子查询。"""
    return (
        db.session.query(CustomerCoOwner.customer_id)
        .filter(
            CustomerCoOwner.user_id == user_id,
            CustomerCoOwner.status == "active",
        )
    )


def _is_active_coowner(customer_id: int, user_id: int) -> bool:
    return (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.customer_id == customer_id,
            CustomerCoOwner.user_id == user_id,
            CustomerCoOwner.status == "active",
        )
        .first()
        is not None
    )


def customer_query(ctx: PermissionContext, *, include_public: bool = False, include_locked: bool = False):
    """返回当前用户可见客户的 SQLAlchemy 查询对象。"""
    query = Customer.query.filter(Customer.is_deleted.is_(False))

    # 1. 池状态过滤
    allowed_pools = ["private"]
    if include_public and ctx.in_sales_scope():
        allowed_pools.append("public")
    if include_locked and ctx.role in (SUPER, GM):
        allowed_pools.append("locked")
    query = query.filter(Customer.pool_status.in_(allowed_pools))

    # 2. 数据范围
    if ctx.role == SUPER:
        return query
    if ctx.role == GM:
        return query

    # 动态授权：可查看全部
    if ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL):
        return query
    # 动态授权 / 角色：可查看本部门
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_DEPT):
        if ctx.dept_id is None:
            return query.filter(False)
        return query.filter(Customer.dept_id == ctx.dept_id)

    if ctx.role == STAFF:
        return query.filter(
            or_(
                Customer.owner_id == ctx.user_id,
                Customer.id.in_(_active_coowner_subquery(ctx.user_id))
            )
        )
    # anon / 未匹配
    return query.filter(False)


def customer_visible(customer: Customer, ctx: PermissionContext) -> bool:
    """单条客户可见性判断。"""
    if customer.is_deleted:
        return False
    if not ctx.in_sales_scope() and ctx.role != SUPER:
        return False

    if ctx.role == SUPER:
        return True
    if ctx.role == GM:
        return True
    if ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL):
        return True

    # 锁定
    if customer.pool_status == "locked":
        return ctx.role in (SUPER, GM)
    # 公共池
    if customer.pool_status == "public":
        return ctx.in_sales_scope()

    # private
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_DEPT):
        return customer.dept_id == ctx.dept_id
    if ctx.role == STAFF:
        if customer.owner_id == ctx.user_id:
            return True
        return _is_active_coowner(customer.id, ctx.user_id)
    return False


def customer_get_or_403(cid: int, ctx: PermissionContext) -> Customer:
    """取单条并校验可见性；不存在 404，越权 403。"""
    customer = db.session.get(Customer, cid)
    if customer is None or customer.is_deleted:
        abort(404)
    if not customer_visible(customer, ctx):
        abort(403)
    return customer


# ---------------------------------------------------------------------------
# 业务动作权限
# ---------------------------------------------------------------------------

def can_edit_customer(customer: Customer, ctx: PermissionContext) -> bool:
    """编辑客户主数据权限：主负责、本部门经理、总经理。
    协办人禁止编辑主数据。系统管理员不参与业务操作。
    """
    if not customer_visible(customer, ctx):
        return False
    if ctx.role == SUPER:
        return False  # 管理员不参与业务操作
    if ctx.role == GM or ctx.has_grant(PermissionCode.CUSTOMER_EDIT_ALL):
        return True
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_EDIT_DEPT):
        return customer.dept_id == ctx.dept_id
    if ctx.role == STAFF:
        # 仅主负责可编辑；协办人不可编辑主数据
        return customer.owner_id == ctx.user_id
    return False


def can_write_followup(customer: Customer, ctx: PermissionContext) -> bool:
    """写跟进权限：主负责、协办人、部门经理、总经理。
    系统管理员不参与业务操作。
    """
    if ctx.role == SUPER:
        return False
    if can_edit_customer(customer, ctx):
        return True
    if ctx.has_grant(PermissionCode.CUSTOMER_FOLLOWUP):
        return customer_visible(customer, ctx)
    if ctx.role == STAFF and _is_active_coowner(customer.id, ctx.user_id):
        return True
    return False


def can_transfer(customer: Customer, ctx: PermissionContext, target: User | None = None, *, cross_dept: bool = False) -> bool:
    """移交、释放、锁定等流转操作权限。系统管理员不参与业务操作。"""
    if ctx.role == SUPER:
        return False
    if not customer_visible(customer, ctx):
        return False

    # 总经理 / 跨部门授权
    if ctx.role == GM or ctx.has_grant(PermissionCode.CUSTOMER_TRANSFER_CROSS_DEPT):
        return True

    # 部门经理或 transfer 授权：本部门内
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_TRANSFER):
        if cross_dept:
            return False
        if customer.dept_id != ctx.dept_id:
            return False
        if target is not None and target.dept_id != ctx.dept_id:
            return False
        return True

    return False


def can_release_or_lock(ctx_or_user: PermissionContext | User) -> bool:
    """释放到公共池 / 锁定公共客户 / 解锁。系统管理员不参与业务操作。

    兼容旧接口：参数可以是 PermissionContext，也可以是 User。
    """
    ctx = ctx_or_user if isinstance(ctx_or_user, PermissionContext) else build_permission_context(ctx_or_user)
    if ctx.role == SUPER:
        return False
    return ctx.role == GM or ctx.has_grant(PermissionCode.CUSTOMER_LOCK) or ctx.has_grant(PermissionCode.CUSTOMER_RELEASE)


def can_approve_claim(ctx_or_user: PermissionContext | User, claimant: User | None = None) -> bool:
    """认领审批：上级部门经理、总经理。系统管理员不参与业务操作。

    兼容旧接口：第一个参数可以是 PermissionContext，也可以是 User。
    """
    ctx = ctx_or_user if isinstance(ctx_or_user, PermissionContext) else build_permission_context(ctx_or_user)
    if ctx.role == SUPER:
        return False
    if ctx.role == GM or ctx.has_grant(PermissionCode.CUSTOMER_APPROVE_CLAIM):
        return True
    if ctx.role == MANAGER and claimant is not None:
        return claimant.dept_id == ctx.dept_id
    return False


def can_delete_customer(ctx: PermissionContext) -> bool:
    """客户删除仅限管理员，但系统管理员不参与业务操作，
    因此业务蓝图中实际上由总经理承担删除权限（或 future 授权）。
    """
    if ctx.role == SUPER:
        return False
    return ctx.role == GM or ctx.has_grant(PermissionCode.CUSTOMER_DELETE)


# ---------------------------------------------------------------------------
# 公共池序列化
# ---------------------------------------------------------------------------

def public_masked(customer: Customer) -> dict:
    """公共池脱敏：仅返回白名单字段，杜绝前端 F12 绕过。"""
    return {key: getattr(customer, key, None) for key in PUBLIC_FIELDS}


# ---------------------------------------------------------------------------
# 旧接口兼容包装（后续逐步迁移到 PermissionContext）
# ---------------------------------------------------------------------------

def public_query(q: str = "", region: str = ""):
    """兼容旧接口：返回公共池查询对象（仅名称/地区筛选，排除锁定）。"""
    query = Customer.query.filter(
        Customer.is_deleted.is_(False),
        Customer.pool_status == "public",
    )
    if q:
        query = query.filter(Customer.name.ilike(f"%{q}%"))
    if region:
        query = query.filter(Customer.region == region)
    return query

def crm_mode() -> bool:
    """兼容旧接口：返回 CRM 分级模式是否开启。"""
    from config import crm_enabled
    return crm_enabled()


def in_sales_scope(user: User | None) -> bool:
    """兼容旧接口：判定用户是否在 CRM 销售条线范围内。"""
    ctx = build_permission_context(user)
    return ctx.in_sales_scope()


def visible_customer_query(user: User | None = None, *, include_public: bool = True, include_locked: bool = False):
    """兼容旧接口：返回当前用户可见客户的查询对象。"""
    ctx = build_permission_context(user)
    return customer_query(ctx, include_public=include_public, include_locked=include_locked)


def in_scope(customer: Customer, user: User | None = None) -> bool:
    """兼容旧接口：单条客户可见性判断。"""
    ctx = build_permission_context(user)
    return customer_visible(customer, ctx)


def customer_visible_or_404(cid: int, user: User | None = None) -> Customer:
    """兼容旧接口：取单条并校验可见性；不存在 404，越权 403。"""
    ctx = build_permission_context(user)
    return customer_get_or_403(cid, ctx)
