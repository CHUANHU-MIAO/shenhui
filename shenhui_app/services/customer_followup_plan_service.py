"""Customer follow-up plan lifecycle and workbench queries."""
from __future__ import annotations

from datetime import date, datetime, time

from domain.context import GM, MANAGER, STAFF, SUPER
from extensions import db
from models import Customer, CustomerFollowup, CustomerFollowupPlan, User
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.customer_scope import can_write_followup, customer_query


STATUS_PLANNED = "planned"
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"
VALID_STATUSES = (STATUS_PLANNED, STATUS_COMPLETED, STATUS_CANCELLED)


class FollowupPlanError(Exception):
    """Business validation failed for a follow-up plan."""


class FollowupPlanPermissionError(FollowupPlanError):
    """The actor may not manage this plan."""


def _actor_name(actor) -> str:
    return (
        getattr(actor, "real_name", None)
        or getattr(actor, "username", None)
        or "系统"
    )


def _date_value(value, *, required=False, label="计划日期") -> date | None:
    if value in (None, ""):
        if required:
            raise FollowupPlanError(f"{label}必填")
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise FollowupPlanError(f"{label}格式不正确") from None


def _context(actor, scope=None):
    return scope if scope is not None else build_permission_context(actor)


def _require_planned(plan):
    if plan is None:
        raise FollowupPlanError("跟进计划不存在")
    if plan.status != STATUS_PLANNED:
        raise FollowupPlanError("仅待完成的跟进计划可完成、改期或取消")


def _locked_plan(plan):
    """Reload the plan under a row lock so concurrent actions cannot double-run."""
    if plan is None or getattr(plan, "id", None) is None:
        raise FollowupPlanError("跟进计划不存在")
    locked = (
        CustomerFollowupPlan.query
        .filter(CustomerFollowupPlan.id == plan.id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if locked is None:
        raise FollowupPlanError("跟进计划不存在")
    return locked


def _owner_record(owner) -> User:
    if isinstance(owner, User):
        return owner
    if getattr(owner, "id", None) is None:
        raise FollowupPlanError("计划负责人必填")
    row = db.session.get(User, owner.id)
    if row is None:
        raise FollowupPlanError("计划负责人不存在")
    return row


def can_manage_plan(plan, actor=None, *, ctx=None) -> bool:
    """Whether the actor can complete/reschedule/cancel this plan."""
    if plan is None or plan.customer is None:
        return False
    context = _context(actor, ctx)
    if not can_write_followup(plan.customer, context):
        return False
    if context.role == STAFF:
        return plan.owner_id == context.user_id
    return context.role in (MANAGER, GM, SUPER)


def _require_manage_plan(plan, actor, *, ctx=None):
    if not can_manage_plan(plan, actor, ctx=ctx):
        raise FollowupPlanPermissionError("无权管理该跟进计划")


def create_plan(customer, plan_date, way, note, owner, actor):
    """Create one planned follow-up and persist its audit log."""
    if customer is None or getattr(customer, "id", None) is None:
        raise FollowupPlanError("客户不存在")
    plan_day = _date_value(plan_date, required=True)
    owner_row = _owner_record(owner)
    context = build_permission_context(actor)
    if not can_write_followup(customer, context):
        raise FollowupPlanPermissionError("无权为该客户创建跟进计划")
    if context.role == STAFF and owner_row.id != context.user_id:
        raise FollowupPlanPermissionError("员工只能创建自己的跟进计划")
    if (context.role == MANAGER and owner_row.id != context.user_id
            and getattr(owner_row, "dept_id", None) != context.dept_id):
        raise FollowupPlanPermissionError("部门经理只能指派本部门员工")

    plan = CustomerFollowupPlan(
        customer_id=customer.id,
        plan_date=plan_day,
        way=(way or "").strip() or None,
        note=(note or "").strip() or None,
        owner_id=owner_row.id,
        created_by_id=getattr(actor, "id", None),
        status=STATUS_PLANNED,
    )
    db.session.add(plan)
    db.session.flush()
    write_log(
        "创建跟进计划",
        "客户",
        customer.id,
        f"计划 #{plan.id}：{plan_day} / {plan.way or '未填写方式'} / "
        f"负责人 {_actor_name(owner_row)}",
        operator=_actor_name(actor),
    )
    db.session.commit()
    return plan


def complete_plan(plan, result, next_action, next_date, actor):
    """Complete a plan, append a follow-up, and optionally create the next plan."""
    try:
        plan = _locked_plan(plan)
        _require_planned(plan)
        clean_result = (result or "").strip()
        if not clean_result:
            raise FollowupPlanError("跟进结果必填")
        next_day = _date_value(next_date, label="下次日期")
        _require_manage_plan(plan, actor)
    except Exception:
        db.session.rollback()
        raise

    now = datetime.now()
    plan.status = STATUS_COMPLETED
    plan.completed_at = now
    plan.result = clean_result
    plan.next_action = (next_action or "").strip() or None
    plan.updated_at = now

    follow = CustomerFollowup(
        customer_id=plan.customer_id,
        follow_date=date.today(),
        way=plan.way or "跟进",
        content=clean_result,
        next_at=datetime.combine(next_day, time.min) if next_day else None,
        next_date=next_day,
        user_id=getattr(actor, "id", None),
        owner_id=getattr(actor, "id", None),
        owner_name=_actor_name(actor),
        status="active",
    )
    db.session.add(follow)
    db.session.flush()

    from services.customer_service import refresh_last_followup_times

    refresh_last_followup_times(plan.customer)

    next_plan = None
    if next_day is not None:
        next_plan = CustomerFollowupPlan(
            customer_id=plan.customer_id,
            plan_date=next_day,
            way=plan.way,
            note=plan.next_action,
            owner_id=plan.owner_id,
            created_by_id=getattr(actor, "id", None),
            status=STATUS_PLANNED,
        )
        db.session.add(next_plan)
        db.session.flush()

    detail = (
        f"计划 #{plan.id} 已完成；结果：{clean_result}；"
        f"跟进记录 #{follow.id}"
    )
    if plan.next_action:
        detail += f"；下次行动：{plan.next_action}"
    if next_day:
        detail += f"；下次日期：{next_day}"
    if next_plan is not None:
        detail += f"；自动生成计划 #{next_plan.id}"
    write_log(
        "完成跟进计划",
        "客户",
        plan.customer_id,
        detail,
        operator=_actor_name(actor),
    )
    db.session.commit()
    return {"plan": plan, "followup": follow, "next_plan": next_plan}


def reschedule_plan(plan, new_date, actor):
    """Move a planned item to another date."""
    try:
        plan = _locked_plan(plan)
        _require_planned(plan)
        plan_day = _date_value(new_date, required=True)
        _require_manage_plan(plan, actor)
    except Exception:
        db.session.rollback()
        raise
    old_date = plan.plan_date
    plan.plan_date = plan_day
    plan.updated_at = datetime.now()
    write_log(
        "调整跟进计划",
        "客户",
        plan.customer_id,
        f"计划 #{plan.id}：{old_date} -> {plan_day}",
        operator=_actor_name(actor),
    )
    db.session.commit()
    return plan


def cancel_plan(plan, actor, reason=""):
    """Cancel a planned item without creating a follow-up record."""
    try:
        plan = _locked_plan(plan)
        _require_planned(plan)
        _require_manage_plan(plan, actor)
    except Exception:
        db.session.rollback()
        raise
    plan.status = STATUS_CANCELLED
    plan.updated_at = datetime.now()
    detail = f"计划 #{plan.id}（{plan.plan_date}）已取消"
    clean_reason = (reason or "").strip()
    if clean_reason:
        detail += f"；原因：{clean_reason}"
    write_log(
        "取消跟进计划",
        "客户",
        plan.customer_id,
        detail,
        operator=_actor_name(actor),
    )
    db.session.commit()
    return plan


def plans_for_customer(customer):
    """Return open plans in schedule order for customer 360."""
    return (
        CustomerFollowupPlan.query
        .filter(
            CustomerFollowupPlan.customer_id == customer.id,
            CustomerFollowupPlan.status == STATUS_PLANNED,
        )
        .order_by(
            CustomerFollowupPlan.plan_date.asc(),
            CustomerFollowupPlan.id.asc(),
        )
        .all()
    )


def open_plans(user, scope=None, *, mine_only=False, due_only=False):
    """Return open plans in plan-date order under the normal customer scope.

    ``mine_only=True`` means "plans assigned to this user"; the default keeps
    the legacy workbench contract where staff see only their own items while
    managers/GM/SUPER see all open plans for customers in their data scope.
    Staff can never widen the range to other owners, regardless of the flag.
    """
    context = _context(user, scope)
    visible_customers = customer_query(context).with_entities(Customer.id)
    query = (
        CustomerFollowupPlan.query
        .filter(
            CustomerFollowupPlan.status == STATUS_PLANNED,
            CustomerFollowupPlan.customer_id.in_(visible_customers),
        )
    )
    if mine_only or context.role == STAFF:
        query = query.filter(CustomerFollowupPlan.owner_id == context.user_id)
    if due_only:
        query = query.filter(CustomerFollowupPlan.plan_date <= date.today())
    return (
        query
        .order_by(
            CustomerFollowupPlan.plan_date.asc(),
            CustomerFollowupPlan.id.asc(),
        )
        .all()
    )


def my_plans(user, scope=None, *, mine_only=True):
    """集中展示当前用户未办结计划；默认只看本人负责的计划。"""
    return open_plans(user, scope, mine_only=mine_only, due_only=False)


def due_plans(user, scope):
    """Return due/overdue planned items visible in the supplied scope.

    Staff see their own planned items. Managers and GM/SUPER see all planned
    items for customers in their normal server-side data scope.
    """
    return open_plans(user, scope, mine_only=False, due_only=True)
