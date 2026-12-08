"""样品快递台账表现层（V1.3 §11：表 11-2 / L849-851 / L904-905 / L911-913）。

四个入口：

* ``GET  /samples``                        台账页：按客户/申请人/时间/状态查询，
                                          未关联队列（``?link_status=未关联``）；
* ``GET  /samples/<id>/link``              人工关联：候选客户检索；
* ``POST /samples/<id>/link``              人工关联落库（回写客户 ID + 冗余名称 + op_logs）；
* ``GET  /samples/reconcile`` 等           最近 7 天对账与补数记录（查看 / 人工重试）。

权限（AGENTS §2.3，服务端强制）：

* 台账与关联页要求 ``customer.view`` / ``customer.edit`` 模块权限；
* 数据范围一律经 ``services.sample_service``（内部复用 ``customer_query``）；
* 客户详情页的「历史寄样记录」区块由 ``templates/customer_detail.html`` 直接读
  ``customer.sample_mails``（该客户已被详情路由的可见性校验过）；
* 对账记录页与重试只对 ``总经理 / 超管`` 开放（运营动作，会触发外部接口调用）。

数据只读：本模块**不发起、不审批**钉钉审批（L850-851），唯一的写操作是
「人工关联」（把已有记录挂到客户档案上）与「对账补拉」（重拉已存在的实例）。
"""
from __future__ import annotations

from datetime import date, datetime, time

from flask import (Blueprint, abort, flash, redirect, render_template, request,
                   url_for)
from flask_login import current_user, login_required

from decorators import module_permission
from domain import sample as sample_rules
from domain.context import GM, SUPER
from extensions import db
from models import SampleMail, SampleReconcileLog
from services import dingtalk_sync_service as sync_svc
from services import sample_service
from utils.context_factory import build_permission_context
from utils.customer_scope import customer_get_or_403

bp = Blueprint("samples", __name__)


def _ctx():
    return build_permission_context(current_user)


def _parse_date(value):
    text = (value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except (ValueError, TypeError):
        return None


def _filters():
    """筛选参数：日期区间转成 datetime（``date_to`` 取当天 23:59:59.999999，
    否则「到 12-08」会把 12-08 当天的记录排除掉）。"""
    day_from = _parse_date(request.args.get("date_from"))
    day_to = _parse_date(request.args.get("date_to"))
    return {
        "q": (request.args.get("q") or "").strip(),
        "customer_id": (request.args.get("customer_id") or "").strip(),
        "applicant": (request.args.get("applicant") or "").strip(),
        "status": (request.args.get("status") or "").strip(),
        "link_status": (request.args.get("link_status") or "").strip(),
        "date_from": datetime.combine(day_from, time.min) if day_from else None,
        "date_to": datetime.combine(day_to, time.max) if day_to else None,
    }


def _list_context(ctx):
    """台账页公共上下文（列表页与关联页共用，保证口径一致）。"""
    filters = _filters()
    query = sample_service.ledger_query(ctx, filters)
    total = query.count()
    pages = max(1, (total + sample_service.PER_PAGE - 1) // sample_service.PER_PAGE)
    page_num = min(max(1, request.args.get("page", 1, type=int) or 1), pages)
    rows = query.offset(
        (page_num - 1) * sample_service.PER_PAGE
    ).limit(sample_service.PER_PAGE).all()
    base_args = {
        key: value for key, value in request.args.items()
        if key != "page" and value
    }
    return {
        "rows": rows,
        "filters": filters,
        "args": request.args,
        "base_args": base_args,
        "total": total,
        "page_num": page_num,
        "pages": pages,
        "counts": sample_service.ledger_counts(ctx),
        "statuses": sample_rules.APPROVAL_STATUSES,
        "link_statuses": sample_rules.LINK_STATUSES,
        "can_link": current_user.has_permission("customer", "edit"),
        "can_reconcile": ctx.role in (GM, SUPER),
    }


def _scoped_sample_or_404(sid, ctx):
    """取一条台账可见范围内的样品记录；不存在或越范围一律 404（不泄露存在性）。"""
    row = sample_service.ledger_query(ctx).filter(SampleMail.id == sid).first()
    if row is None:
        abort(404)
    return row


@bp.route("/samples")
@login_required
@module_permission("customer", "view")
def list_samples():
    ctx = _ctx()
    return render_template("samples_list.html", **_list_context(ctx))


@bp.route("/samples/<int:sid>/link", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def link_sample(sid):
    """人工关联（L904-905）：候选客户检索 + 回写客户 ID 与冗余名称。"""
    ctx = _ctx()
    row = _scoped_sample_or_404(sid, ctx)
    if request.method == "POST":
        customer_id = (request.form.get("customer_id") or "").strip()
        if not customer_id.isdigit():
            flash("请选择要关联的客户", "error")
            return redirect(url_for("samples.link_sample", sid=sid))
        customer = customer_get_or_403(int(customer_id), ctx)
        if not sample_service.can_link_customer(customer, ctx):
            abort(403, description="无权把样品记录关联到该客户")
        sample_service.link_sample(row, customer)
        flash(f"已关联到「{customer.name}」", "success")
        return redirect(url_for("samples.list_samples", link_status="未关联"))

    keyword = (request.args.get("q") or "").strip()
    return render_template(
        "sample_link.html",
        row=row,
        q=keyword,
        candidates=sample_service.candidate_customers(ctx, keyword),
    )


@bp.route("/samples/reconcile")
@login_required
@module_permission("customer", "view")
def reconcile_logs():
    """最近 7 天完整性对账与补数记录（V1.3 L873-876）。"""
    ctx = _ctx()
    if ctx.role not in (GM, SUPER):
        abort(403)
    logs = SampleReconcileLog.query.order_by(
        SampleReconcileLog.created_at.desc()).limit(30).all()
    return render_template(
        "samples_reconcile.html",
        logs=logs,
        days=sync_svc.RECONCILE_DAYS,
        # 最近一次成功时间：与 /settings/logs 同一口径（无人值守时看它判断是否还在跑）
        last_ok=sync_svc.last_success(sync_svc.RECONCILE_JOB),
    )


@bp.route("/samples/reconcile/<int:lid>/retry", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def retry_reconcile(lid):
    """人工重试对账记录里的缺失实例（L876「人工可查看与重试」）。"""
    ctx = _ctx()
    if ctx.role not in (GM, SUPER):
        abort(403)
    log = db.session.get(SampleReconcileLog, lid)
    if log is None:
        abort(404)
    try:
        log = sync_svc.retry_reconcile(lid)
    except sync_svc.SyncError as exc:
        flash(str(exc), "error")
    else:
        flash(f"重试完成：补拉 {log.filled_count} 条，仍缺 {log.missing_count} 条", "success")
    return redirect(url_for("samples.reconcile_logs"))
