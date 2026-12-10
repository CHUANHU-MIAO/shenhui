"""今日工作台 / 审批中心（V1.3 P0：把待跟进、待审批、待处理、提醒收在一页）。

设计边界（AGENTS §2）：
* 本蓝图只做**聚合读取 + 权限转发 + 行内动作转发**。认领、释放、回收复核等
  业务状态机、必填校验、留痕、通知全部复用既有服务：
  ``services.customer_transfer_service`` / ``services.customer_release_service`` /
  ``services.recycle_service``，本文件不改写它们。
* 数据范围只走 ``utils.customer_scope.customer_query``（列表/详情/看板同一口径）；
  审批资格只走 ``can_approve_claim`` / ``can_approve_release`` / ``recycle``。
  前端隐藏按钮不构成权限控制，所有 POST 都在服务端再判一次，越权 403。
* 所有写操作都是 POST，表单带 CSRF（Flask-WTF 全局保护）。

页签口径：
* **待跟进**：当前用户可见私有客户中，**每人每客户取最新一条有效跟进记录**
  （``status='active'``，按 id 倒序；id 是插入顺序，等价于“最新计划”），
  其 ``next_at`` 已到期/超期（旧库回退 ``next_date <= 今天``）即进入列表。
  不新建“跟进计划表”：``CustomerFollowup.next_at`` 就是下次跟进时间。
  若客户没有任何跟进计划，则归入「提醒」的停滞/缺字段清单，见页面口径说明。
* **待审批**：pending 认领单、释放申请、移交申请与回收候选。
  员工只看自己的申请（只读，不出现审批按钮）；部门经理看本部门；总经理/超管看全部。
* **待处理**：当前登录人未读站内通知（``channel='inapp' AND read_at IS NULL``），
  深链到客户或审批页；标记已读复用同一份“只能操作本人站内行”口径。
* **提醒**：停滞客户（超过配置阈值未跟进）+ 缺关键字段客户（税号/地区编码）。
"""
from datetime import date, datetime, timedelta

from flask import (Blueprint, abort, flash, redirect, render_template, request,
                   url_for)
from flask_login import current_user, login_required
from sqlalchemy import and_, func, or_

from domain import customer as customer_rules
from domain.context import GM, MANAGER, STAFF, SUPER
from extensions import db
from models import (Customer, CustomerClaim, CustomerFollowup,
                    CustomerRecycleCandidate, CustomerReleaseRequest,
                    CustomerTransferRequest, NotificationLog, User)
from services import customer_followup_plan_service as followup_plan_service
from services import customer_release_service as release_service
from services import customer_transfer_service as flow
from services import customer_transfer_request_service as transfer_requests
from services import recycle_service as recycle
from services.notification_service import EVENT_LABELS
from utils.context_factory import build_permission_context
from utils.customer_scope import can_approve_claim, customer_query
from utils.release_scope import can_approve_release

bp = Blueprint("workbench", __name__)

# 单页每个区块的最大行数：工作台是“今日入口”，不做无限长列表。
ROW_LIMIT = 200

TABS = ("followups", "approvals", "todo", "reminders")


def _tab_arg():
    tab = (request.args.get("tab") or "").strip()
    return tab if tab in TABS else "followups"


def _visible_customer_ids(ctx):
    """当前用户可见客户 ID 子查询（与客户列表同一数据范围函数）。"""
    return customer_query(ctx).with_entities(Customer.id)


# ---------------------------------------------------------------- 待跟进

def _due_followup_query(ctx):
    """到期跟进查询（不含排序/截断，供列表与精确计数共用同一口径）。"""
    visible_ids = _visible_customer_ids(ctx)
    latest_id = (
        db.session.query(func.max(CustomerFollowup.id).label("id"))
        .filter(
            CustomerFollowup.status == "active",
            CustomerFollowup.customer_id.in_(visible_ids),
        )
        .group_by(CustomerFollowup.customer_id)
        .subquery()
    )
    due_clause = or_(
        CustomerFollowup.next_at <= datetime.now(),
        and_(
            CustomerFollowup.next_at.is_(None),
            CustomerFollowup.next_date.is_not(None),
            CustomerFollowup.next_date <= date.today(),
        ),
    )
    return (
        CustomerFollowup.query
        .join(latest_id, CustomerFollowup.id == latest_id.c.id)
        .join(Customer, Customer.id == CustomerFollowup.customer_id)
        .filter(
            Customer.is_deleted.is_(False),
            CustomerFollowup.status == "active",
            due_clause,
        )
    )


def _legacy_due_followups(ctx):
    """Existing next_at/next_date follow-ups kept for compatibility."""
    rows = (
        _due_followup_query(ctx)
        .order_by(
            CustomerFollowup.next_at.asc().nulls_last(),
            CustomerFollowup.next_date.asc().nulls_last(),
            CustomerFollowup.id.desc(),
        )
        .limit(ROW_LIMIT)
        .all()
    )
    today = date.today()
    result = []
    for row in rows:
        due_date = row.next_at.date() if row.next_at else row.next_date
        result.append({
            "row": row,
            "customer": row.customer,
            "due_date": due_date,
            "overdue_days": (today - due_date).days if due_date else None,
            "way": row.way,
            "content": row.content,
            "kind": "legacy",
        })
    return result


def _due_plan_items(ctx):
    """Adapt due plan objects to the existing workbench table contract."""
    today = date.today()
    result = []
    for plan in followup_plan_service.due_plans(current_user, ctx):
        owner_name = plan.owner.real_name if plan.owner else f"#{plan.owner_id}"
        result.append({
            "row": plan,
            "customer": plan.customer,
            "due_date": plan.plan_date,
            "overdue_days": (today - plan.plan_date).days,
            "way": f"计划 · {plan.way or '待跟进'} · 负责人：{owner_name}",
            "content": plan.note or "待完成跟进计划",
            "kind": "plan",
            "owner_name": owner_name,
        })
    return result


def _due_followups(ctx):
    """Due plans plus legacy due follow-ups in one bounded list."""
    result = _due_plan_items(ctx) + _legacy_due_followups(ctx)
    result.sort(key=lambda item: (
        item["due_date"] or date.max,
        0 if item["kind"] == "plan" else 1,
        getattr(item["row"], "id", 0),
    ))
    return result[:ROW_LIMIT]


# ---------------------------------------------------------------- 待审批

def _claims_query(ctx):
    """pending 认领查询（列表与计数共用）。"""
    query = (
        CustomerClaim.query
        .join(Customer, Customer.id == CustomerClaim.customer_id)
        .join(User, User.id == CustomerClaim.claimant_id)
        .filter(
            CustomerClaim.status == "pending",
            Customer.is_deleted.is_(False),
        )
    )
    if ctx.role == STAFF:
        query = query.filter(CustomerClaim.claimant_id == ctx.user_id)
    elif ctx.role == MANAGER:
        if ctx.dept_id is None:
            query = query.filter(CustomerClaim.id.is_(None))
        else:
            query = query.filter(User.dept_id == ctx.dept_id)
    return query


def _pending_claims(ctx):
    """pending 认领：员工本人提交 / 经理本部门 / GM/SUPER 全部。"""
    rows = (
        _claims_query(ctx)
        .order_by(CustomerClaim.submitted_at.desc(), CustomerClaim.id.desc())
        .limit(ROW_LIMIT)
        .all()
    )
    return [
        {
            "row": row,
            "customer": row.customer,
            "claimant": row.claimant,
            "can_approve": can_approve_claim(ctx, row.claimant),
        }
        for row in rows
    ]


def _releases_query(ctx):
    """pending 释放申请查询（列表与计数共用）。"""
    query = (
        CustomerReleaseRequest.query
        .join(Customer, Customer.id == CustomerReleaseRequest.customer_id)
        .filter(
            CustomerReleaseRequest.status == "pending",
            Customer.is_deleted.is_(False),
        )
    )
    if ctx.role == STAFF:
        query = query.filter(CustomerReleaseRequest.applicant_id == ctx.user_id)
    elif ctx.role == MANAGER:
        if ctx.dept_id is None:
            query = query.filter(CustomerReleaseRequest.id.is_(None))
        else:
            query = query.filter(Customer.dept_id == ctx.dept_id)
    return query


def _pending_releases(ctx):
    """pending 释放申请：员工本人提交 / 经理本部门客户 / GM/SUPER 全部。"""
    rows = (
        _releases_query(ctx)
        .order_by(CustomerReleaseRequest.created_at.asc(),
                  CustomerReleaseRequest.id.asc())
        .limit(ROW_LIMIT)
        .all()
    )
    return [
        {
            "row": row,
            "customer": row.customer,
            "applicant": row.applicant,
            "can_approve": can_approve_release(row.customer, ctx),
        }
        for row in rows
    ]


def _transfers_query(ctx):
    """pending 移交申请查询（列表与计数共用，服务层负责数据范围）。"""
    return transfer_requests.pending_for(current_user)


def _pending_transfers(ctx):
    """待审批移交申请：员工本人 / 经理本部门 / GM/SUPER 全部。"""
    rows = (
        _transfers_query(ctx)
        .order_by(CustomerTransferRequest.created_at.asc(),
                  CustomerTransferRequest.id.asc())
        .limit(ROW_LIMIT)
        .all()
    )
    return [
        {
            "row": row,
            "customer": row.customer,
            "applicant": row.applicant,
            "to_user": row.to_user,
            "can_approve": transfer_requests.can_decide(
                row.customer, current_user
            ),
            "approval_url": url_for(
                "crm.transfer_request_list",
                _anchor=f"transfer-request-{row.id}",
            ),
        }
        for row in rows
    ]


def _recycle_query(ctx):
    """pending 回收候选查询（列表与计数共用；员工恒空）。"""
    if ctx.role not in (MANAGER, GM, SUPER):
        return CustomerRecycleCandidate.query.filter(
            CustomerRecycleCandidate.id.is_(None))
    return recycle.reviewable_query(
        ctx=ctx, status=customer_rules.REVIEW_PENDING)


def _pending_recycle(ctx):
    """pending 回收候选：仅部门经理（本部门）/ GM / SUPER。"""
    rows = (
        _recycle_query(ctx)
        .order_by(CustomerRecycleCandidate.due_at.asc(),
                  CustomerRecycleCandidate.id.desc())
        .limit(ROW_LIMIT)
        .all()
    )
    return [
        {
            "row": row,
            "customer": row.customer,
            "due_at": row.due_at,
            "trigger_type": row.trigger_type,
        }
        for row in rows
    ]


# ---------------------------------------------------------------- 待处理

def _notification_link(row):
    """站内待办深链：审批类进工作台审批页，业务结果类进客户详情。"""
    event = row.event or ""
    if event in {
        "claim.submitted", "release.applied", "recycle.candidate",
        "handover.pending",
    }:
        return url_for("workbench.index", tab="approvals")
    if row.object_type == "customer" and row.object_id:
        customer = Customer.query.filter_by(customer_no=row.object_id).first()
        if customer is not None:
            return url_for("customers.customer_detail", cid=customer.id)
    if event.startswith(("claim.", "release.", "recycle.", "handover.")):
        return url_for("workbench.index", tab="approvals")
    return url_for("notifications.inbox")


def _unread_query():
    return NotificationLog.query.filter(
        NotificationLog.user_id == current_user.id,
        NotificationLog.channel == "inapp",
        NotificationLog.read_at.is_(None),
    )


def _unread_notifications():
    rows = (
        _unread_query()
        .order_by(NotificationLog.created_at.desc(), NotificationLog.id.desc())
        .limit(ROW_LIMIT)
        .all()
    )
    return [
        {
            "row": row,
            "label": EVENT_LABELS.get(row.event, row.event or "业务待办"),
            "link": _notification_link(row),
        }
        for row in rows
    ]


# ---------------------------------------------------------------- 提醒

def _stale_query(ctx):
    """停滞客户：超过配置阈值未跟进（含从未跟进）。"""
    days = recycle.stale_days()
    cutoff = datetime.now() - timedelta(days=days)
    return customer_query(ctx).filter(
        Customer.pool_status == "private",
        or_(
            and_(
                Customer.last_followup_at.is_(None),
                Customer.last_followup_date.is_(None),
            ),
            Customer.last_followup_at < cutoff,
            and_(
                Customer.last_followup_at.is_(None),
                Customer.last_followup_date.is_not(None),
                Customer.last_followup_date < cutoff.date(),
            ),
        ),
    )


def _stale_customers(ctx):
    days = recycle.stale_days()
    rows = (
        _stale_query(ctx)
        .order_by(Customer.last_followup_at.asc().nulls_first(),
                  Customer.last_followup_date.asc().nulls_first(),
                  Customer.id.asc())
        .limit(ROW_LIMIT)
        .all()
    )
    today = date.today()
    result = []
    for customer in rows:
        last = customer.last_followup_at or customer.last_followup_date
        if last is None:
            stalled_days = None
        elif isinstance(last, datetime):
            stalled_days = (today - last.date()).days
        else:
            stalled_days = (today - last).days
        result.append({"customer": customer, "stalled_days": stalled_days})
    return result, _stale_query(ctx).count(), days


def _missing_field_customers(ctx):
    """缺关键字段：税号 / 地区编码缺失（客户主数据的最低完备项）。"""
    rows = (
        customer_query(ctx)
        .filter(
            Customer.pool_status == "private",
            or_(
                Customer.tax_no.is_(None),
                Customer.tax_no == "",
                Customer.region_code.is_(None),
                Customer.region_code == "",
            ),
        )
        .order_by(Customer.id.asc())
        .limit(ROW_LIMIT)
        .all()
    )
    result = []
    for customer in rows:
        missing = []
        if not (customer.tax_no or "").strip():
            missing.append("税号")
        if not (customer.region_code or "").strip():
            missing.append("地区编码")
        result.append({"customer": customer, "missing": missing})
    return result


# ---------------------------------------------------------------- 汇总

def build_workbench_data(ctx):
    """一次性组装四个页签与数字卡；模板只渲染，不做业务判断。"""
    followups = _due_followups(ctx)
    due_plan_count = len(
        followup_plan_service.due_plans(current_user, ctx)
    )
    claims = _pending_claims(ctx)
    releases = _pending_releases(ctx)
    transfers = _pending_transfers(ctx)
    candidates = _pending_recycle(ctx)
    unread = _unread_notifications()
    stale_rows, stale_total, stale_days = _stale_customers(ctx)
    missing_rows = _missing_field_customers(ctx)
    return {
        "followups": followups,
        "claims": claims,
        "releases": releases,
        "transfers": transfers,
        "recycle_candidates": candidates,
        "unread_notifications": unread,
        "stale_customers": stale_rows,
        "missing_field_customers": missing_rows,
        # 卡片用精确计数；上面的列表只取前 ROW_LIMIT 行，避免工作台无限长。
        "followup_count": _due_followup_query(ctx).count() + due_plan_count,
        "approval_count": (
            _claims_query(ctx).count()
            + _releases_query(ctx).count()
            + _transfers_query(ctx).count()
            + _recycle_query(ctx).count()
        ),
        "unread_count": _unread_query().count(),
        "stale_count": stale_total,
        "stale_days": stale_days,
        "role": ctx.role,
    }


# ---------------------------------------------------------------- 页面

@bp.route("/workbench")
@login_required
def index():
    ctx = build_permission_context(current_user)
    return render_template(
        "workbench.html",
        tab=_tab_arg(),
        batch_result=None,
        **build_workbench_data(ctx),
    )


# ---------------------------------------------------------------- 行内动作

def _redirect_workbench(tab):
    return redirect(url_for("workbench.index", tab=tab))


@bp.route("/workbench/claims/<int:claim_id>/decide", methods=["POST"])
@login_required
def decide_claim(claim_id):
    """认领审批：同意 / 驳回（驳回必须填写原因）。"""
    ctx = build_permission_context(current_user)
    row = db.session.get(CustomerClaim, claim_id)
    if row is None:
        abort(404)
    action = (request.form.get("action") or "").strip().lower()
    if action not in ("approve", "reject"):
        abort(400)
    if row.status != "pending":
        flash("该认领单已处理，请刷新后再试", "error")
        return _redirect_workbench("approvals")
    claimant = db.session.get(User, row.claimant_id)
    if not can_approve_claim(ctx, claimant):
        abort(403)
    opinion = (request.form.get("opinion") or "").strip()
    if action == "reject" and not opinion:
        flash("驳回认领必须填写原因", "error")
        return _redirect_workbench("approvals")
    try:
        flow.approve_claim(
            row, action == "approve", actor=current_user, opinion=opinion
        )
    except flow.TransferError as exc:
        flash(str(exc), "error")
    else:
        flash("认领已通过" if action == "approve" else "认领已驳回，客户退回公共池",
              "success")
    return _redirect_workbench("approvals")


@bp.route("/workbench/claims/batch-approve", methods=["POST"])
@login_required
def batch_approve_claims():
    """批量同意认领：逐条执行，返回成功/失败清单（失败不阻断其余行）。"""
    ctx = build_permission_context(current_user)
    ids = []
    seen = set()
    for raw in request.form.getlist("claim_ids"):
        if raw.isdigit():
            value = int(raw)
            if value not in seen:
                seen.add(value)
                ids.append(value)
    if not ids:
        flash("请先勾选要同意的认领申请", "error")
        return _redirect_workbench("approvals")

    ok, failed = [], []
    for claim_id in ids:
        row = db.session.get(CustomerClaim, claim_id)
        if row is None:
            failed.append({"id": claim_id, "name": f"认领单 #{claim_id}",
                           "reason": "认领单不存在"})
            continue
        label = row.customer.name if row.customer else f"认领单 #{claim_id}"
        if row.status != "pending":
            failed.append({"id": claim_id, "name": label,
                           "reason": "已处理，不能重复审批"})
            continue
        claimant = db.session.get(User, row.claimant_id)
        if not can_approve_claim(ctx, claimant):
            failed.append({"id": claim_id, "name": label, "reason": "无权审批该认领申请"})
            continue
        try:
            flow.approve_claim(
                row, True, actor=current_user, opinion="工作台批量同意"
            )
        except flow.TransferError as exc:
            failed.append({"id": claim_id, "name": label, "reason": str(exc)})
        except Exception as exc:  # noqa: BLE001 - 单条失败不阻断整批
            db.session.rollback()
            failed.append({"id": claim_id, "name": label,
                           "reason": f"处理失败：{exc}"})
        else:
            ok.append({"id": claim_id, "name": label})

    flash(
        f"批量同意完成：成功 {len(ok)} 条，失败 {len(failed)} 条",
        "success" if not failed else "error",
    )
    return render_template(
        "workbench.html",
        tab="approvals",
        batch_result={"ok": ok, "failed": failed},
        **build_workbench_data(ctx),
    )


@bp.route("/workbench/release-requests/<int:request_id>/decide", methods=["POST"])
@login_required
def decide_release(request_id):
    """释放申请审批：批准 / 驳回，权限与状态机交给释放服务。"""
    ctx = build_permission_context(current_user)
    row = db.session.get(CustomerReleaseRequest, request_id)
    if row is None:
        abort(404)
    decision = (
        request.form.get("decision")
        or request.form.get("action")
        or ""
    ).strip().lower()
    if decision not in ("approve", "reject"):
        abort(400)
    if not can_approve_release(row.customer, ctx):
        abort(403)
    try:
        release_service.decide(
            row,
            approved=decision == "approve",
            actor=current_user,
            opinion=(request.form.get("opinion") or "").strip(),
        )
    except release_service.ReleaseError as exc:
        if exc.permission:
            abort(403)
        flash(str(exc), "error")
    else:
        flash("释放申请已通过" if decision == "approve" else "释放申请已驳回",
              "success")
    return _redirect_workbench("approvals")


# ---------------------------------------------------------------- 待办已读

def _own_inapp_or_404(nid):
    row = db.session.get(NotificationLog, nid)
    if row is None or row.user_id != current_user.id or row.channel != "inapp":
        abort(404)
    return row


@bp.route("/workbench/notifications/<int:nid>/read", methods=["POST"])
@login_required
def mark_notification_read(nid):
    """标记本人一条站内待办已读；他人/邮件行 404，重复提交幂等。"""
    row = _own_inapp_or_404(nid)
    if row.read_at is None:
        row.read_at = datetime.now()
        db.session.commit()
    return _redirect_workbench("todo")


@bp.route("/workbench/notifications/read-all", methods=["POST"])
@login_required
def mark_all_notifications_read():
    """把本人所有未读站内待办标为已读。"""
    NotificationLog.query.filter(
        NotificationLog.user_id == current_user.id,
        NotificationLog.channel == "inapp",
        NotificationLog.read_at.is_(None),
    ).update(
        {NotificationLog.read_at: datetime.now()},
        synchronize_session=False,
    )
    db.session.commit()
    return _redirect_workbench("todo")
