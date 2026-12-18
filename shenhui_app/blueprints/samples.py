"""样品快递台账表现层（V1.3 §11：表 11-2 / L849-851 / L904-905 / L911-913）。

主要入口：

* ``GET  /samples``                        台账页：按客户/申请人/时间/状态查询，
                                          未关联队列（``?link_status=未关联``）；
* ``GET  /samples/<id>/link``              人工关联：候选客户检索；
* ``POST /samples/<id>/link``              人工关联落库（回写客户 ID + 冗余名称 + op_logs）；
* ``GET  /samples/reconcile`` 等           最近 7 天对账与补数记录（查看 / 人工重试）；
* ``POST /samples/<id>/followup``          维护后续跟踪/处理状态与持续标注（P2-03）。

权限（AGENTS §2.3，服务端强制）：

* 台账与关联页要求 ``customer.view`` / ``customer.edit`` 模块权限；
* 数据范围一律经 ``services.sample_service``（内部复用 ``customer_query``）；
* 客户详情页的「历史寄样记录」区块由 ``templates/customer_detail.html`` 直接读
  ``customer.sample_mails``（该客户已被详情路由的可见性校验过）；
* 对账记录页与重试只对 ``总经理 / 超管`` 开放（运营动作，会触发外部接口调用）。

数据只读：本模块**不发起、不审批**钉钉审批（L850-851），也不自建审批流；
写操作只有「人工关联」（把已有记录挂到客户档案上）、「对账补拉」（重拉已存在的
实例）与「维护后续跟踪状态/标注」（业务侧处理进度，不写审批状态）。
"""
from __future__ import annotations

from datetime import date, datetime, time

from flask import (Blueprint, abort, flash, redirect, render_template, request,
                   url_for)
from flask_login import current_user, login_required
from sqlalchemy import or_

from decorators import module_permission
from domain import custom_field as cf_rules
from domain import sample as sample_rules
from domain.context import GM, SUPER
from extensions import db
from models import SampleCommunication, SampleMail, SampleReconcileLog
from services import custom_field_service
from services import dingtalk_sync_service as sync_svc
from services import sample_service
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.customer_scope import customer_get_or_403

bp = Blueprint("samples", __name__)

# 后续跟踪/处理状态（P2-03）：与钉钉审批状态 approval_status 完全分离。
# 审批仍在钉钉端进行，本系统只维护业务侧处理进度。枚举值见交付说明「待确认项」。
FOLLOWUP_UNHANDLED = "未处理"
FOLLOWUP_IN_PROGRESS = "跟进中"
FOLLOWUP_RECEIVED = "已收件"       # 2026-12-16 客户答复：触发「提醒更新状态」
FOLLOWUP_TESTING = "检测中"
FOLLOWUP_DONE = "已处理"
FOLLOWUP_NO_NEED = "无需处理"
FOLLOWUP_TERMINAL = "测试终结"     # 终结后停止提醒
FOLLOWUP_STATUSES = (
    FOLLOWUP_UNHANDLED, FOLLOWUP_IN_PROGRESS, FOLLOWUP_RECEIVED,
    FOLLOWUP_TESTING, FOLLOWUP_DONE, FOLLOWUP_NO_NEED, FOLLOWUP_TERMINAL,
)
# 需提醒业务人员继续更新状态的中间状态（终结/无需处理/已处理不提醒）
REMIND_STATUSES = (FOLLOWUP_RECEIVED, FOLLOWUP_TESTING)
# 手工补录来源标注与审批状态（不审批）
MANUAL_SOURCE = "手工添加"
MANUAL_APPROVAL_STATUS = "手工补录"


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
        "followup_status": (request.args.get("followup_status") or "").strip(),
        "date_from": datetime.combine(day_from, time.min) if day_from else None,
        "date_to": datetime.combine(day_to, time.max) if day_to else None,
    }


def _list_context(ctx):
    """台账页公共上下文（列表页与关联页共用，保证口径一致）。"""
    filters = _filters()
    # 后续跟踪筛选在表现层收窄：sample_service 归 P2-02 独占，本波不改服务层；
    # 这里只按一个可空状态列追加过滤，不涉及客户数据范围（范围仍由 ledger_query 决定）。
    service_filters = {
        key: value for key, value in filters.items() if key != "followup_status"
    }
    query = sample_service.ledger_query(ctx, service_filters)
    followup_status = filters.get("followup_status")
    if followup_status == FOLLOWUP_UNHANDLED:
        # 未显式保存过的历史行（NULL/空串）按「未处理」展示与筛选。
        query = query.filter(or_(
            SampleMail.followup_status == FOLLOWUP_UNHANDLED,
            SampleMail.followup_status.is_(None),
            SampleMail.followup_status == "",
        ))
    elif followup_status in FOLLOWUP_STATUSES:
        query = query.filter(SampleMail.followup_status == followup_status)
    total = query.count()
    pages = max(1, (total + sample_service.PER_PAGE - 1) // sample_service.PER_PAGE)
    page_num = min(max(1, request.args.get("page", 1, type=int) or 1), pages)
    rows = query.offset(
        (page_num - 1) * sample_service.PER_PAGE
    ).limit(sample_service.PER_PAGE).all()
    cf_cols = custom_field_service.list_fields(custom_field_service.BIZ_SAMPLE)
    cf_map = custom_field_service.values_map(
        custom_field_service.BIZ_SAMPLE, [r.id for r in rows])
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
        "followup_statuses": FOLLOWUP_STATUSES,
        "can_link": current_user.has_permission("customer", "edit"),
        "can_followup": current_user.has_permission("customer", "edit"),
        "can_edit_sample": current_user.has_permission("sample", "edit"),
        "cf_cols": cf_cols,
        "cf_map": cf_map,
        "has_sample_fields": bool(
            custom_field_service.definitions(custom_field_service.BIZ_SAMPLE,
                                             only_enabled=True)),
        "can_reconcile": ctx.role in (GM, SUPER),
        "reminder_count": len(sample_service.pending_reminders(current_user, ctx)),
        "back_url": request.full_path.rstrip("?"),
    }


def _scoped_sample_or_404(sid, ctx):
    """取一条台账可见范围内的样品记录；不存在或越范围一律 404（不泄露存在性）。"""
    row = sample_service.ledger_query(ctx).filter(SampleMail.id == sid).first()
    if row is None:
        abort(404)
    return row


@bp.route("/samples")
@login_required
@module_permission("sample", "view")
def list_samples():
    ctx = _ctx()
    return render_template("samples_list.html", **_list_context(ctx))


def _append_followup_note(existing, text, stamp, operator):
    """持续标注：在原文末尾追加一行「[时间 操作人] 内容」，保留全部历史。"""
    if not text:
        return existing or ""
    line = f"[{stamp} {operator}] {text}"
    if existing and existing.strip():
        return existing.rstrip() + "\n" + line
    return line


@bp.route("/samples/<int:sid>/followup", methods=["POST"])
@login_required
@module_permission("sample", "edit")
def save_followup(sid):
    """维护后续跟踪/处理状态与持续标注（P2-03）。

    只写 ``followup_status`` / ``followup_note``，不碰钉钉审批状态（审批仍在钉钉端，
    本系统不自建审批流）。数据范围沿用台账口径：仅能维护自己可见的记录，否则 404。
    关键写操作写 ``op_logs``（AGENTS §2.6）。
    """
    ctx = _ctx()
    row = _scoped_sample_or_404(sid, ctx)
    status = (request.form.get("followup_status") or "").strip()
    note = (request.form.get("followup_note") or "").strip()
    next_url = (request.form.get("next") or "").strip()
    if not next_url.startswith("/samples") or next_url.startswith("//"):
        next_url = url_for("samples.list_samples")
    if status not in FOLLOWUP_STATUSES:
        flash("处理状态无效，请重新选择", "error")
        return redirect(next_url)

    operator = current_user.real_name or current_user.username
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    before = row.followup_status or FOLLOWUP_UNHANDLED
    row.followup_status = status
    row.followup_note = _append_followup_note(row.followup_note, note, stamp, operator)
    # 测试终结标记：状态设为「测试终结」即停止提醒；退出该状态则恢复提醒。
    terminal_now = status == FOLLOWUP_TERMINAL
    if row.followup_terminal != terminal_now:
        sample_service.set_followup_terminal(row, terminal_now, current_user)
        db.session.expire(row, ["followup_terminal"])
    write_log(
        "更新跟踪状态", "样品快递", row.process_instance_id,
        f"处理状态：{before} → {status}；追加标注：{note or '（无）'}；"
        f"测试终结：{'是' if terminal_now else '否'}",
    )
    db.session.commit()
    flash("跟踪信息已保存" + ("（样品测试已终结，不再提醒）" if terminal_now else ""), "success")
    return redirect(next_url)


@bp.route("/samples/manual", methods=["GET", "POST"])
@login_required
@module_permission("sample", "edit")
def manual_create():
    """不审批的手工补录（客户答复 §三-2）：简化录入一条来源「手工添加」的记录。

    只录入不审批；来源与钉钉同步明确区分。关联客户可选，关联走与人工关联相同的
    数据范围校验。关键写操作留痕。
    """
    ctx = _ctx()
    if request.method == "POST":
        try:
            row = sample_service.create_manual(request.form, current_user, ctx)
        except PermissionError:
            abort(403)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash(
                f"已手工补录样品「{row.sample_name}」（来源：手工添加，无需审批）",
                "success",
            )
            return redirect(url_for("samples.list_samples"))
    return render_template(
        "sample_manual.html",
        followup_statuses=FOLLOWUP_STATUSES,
        candidates=sample_service.candidate_customers(ctx, ""),
        cf_fields=[
            f for f in custom_field_service.form_fields(custom_field_service.BIZ_SAMPLE)
            if f.field_type not in cf_rules.FILE_TYPES
        ],
    )


@bp.route("/samples/<int:sid>/fields", methods=["GET", "POST"])
@login_required
@module_permission("sample", "edit")
def edit_sample_fields(sid):
    """单条样品记录的扩展字段：查看 / 维护自定义字段值。

    数据范围沿用样品台账口径（看不到的记录 404）；必填/类型/选项全部走
    ``custom_field_service`` 与客户、供应商同一套服务端校验。图片与附件字段
    由独立上传端点维护（见 ``attachments.upload_sample_field_attachment``）。
    """
    ctx = _ctx()
    row = _scoped_sample_or_404(sid, ctx)
    all_fields = custom_field_service.definitions(custom_field_service.BIZ_SAMPLE)
    editable = [f for f in all_fields if f.field_type not in cf_rules.FILE_TYPES]
    next_url = (request.values.get("next") or "").strip()
    if not next_url.startswith("/samples") or next_url.startswith("//"):
        next_url = url_for("samples.list_samples")
    if request.method == "POST":
        try:
            cleaned = custom_field_service.clean_values(editable, request.form)
            changed = custom_field_service.save_values(
                custom_field_service.BIZ_SAMPLE, sid,
                fields=editable, cleaned=cleaned)
        except custom_field_service.FieldError as exc:
            db.session.rollback()
            flash(exc.message, "error")
        else:
            labels = [f.label for f in editable if f.field_key in cleaned]
            write_log(
                "更新样品自定义字段", "样品快递", row.process_instance_id,
                f"保存扩展字段（{changed} 项有变化）：" + ("、".join(labels) or "无"),
            )
            db.session.commit()
            flash("扩展字段已保存", "success")
            return redirect(next_url)
    display = {
        item[4]: {"shown": item[1], "type": item[2], "data": item[3]}
        for item in custom_field_service.display_rows(
            custom_field_service.BIZ_SAMPLE, sid, all_fields)
    }
    return render_template(
        "sample_fields.html",
        row=row,
        fields=all_fields,
        editable_fields=editable,
        file_fields=[f for f in all_fields if f.field_type in cf_rules.FILE_TYPES],
        form_values=custom_field_service.form_values(
            custom_field_service.BIZ_SAMPLE, sid, all_fields),
        display=display,
        next_url=next_url,
    )


@bp.route("/samples/<int:sid>/communication", methods=["POST"])
@login_required
@module_permission("sample", "edit")
def add_communication(sid):
    """登记沟通记录（客户答复 §三-2）：只增不改，留操作人/时间。"""
    ctx = _ctx()
    row = _scoped_sample_or_404(sid, ctx)
    content = (request.form.get("content") or "").strip()
    next_url = (request.form.get("next") or "").strip()
    if not next_url.startswith("/samples") or next_url.startswith("//"):
        next_url = url_for("samples.list_samples")
    try:
        sample_service.add_communication(row, content, current_user)
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("沟通记录已保存", "success")
    return redirect(next_url)


@bp.route("/samples/reminders")
@login_required
@module_permission("sample", "view")
def reminders():
    """状态提醒清单：已收件/检测中但未终结，提醒业务人员更新状态。"""
    ctx = _ctx()
    rows = sample_service.pending_reminders(current_user, ctx)
    return render_template("samples_reminders.html", rows=rows)


@bp.route("/samples/<int:sid>/terminal", methods=["POST"])
@login_required
@module_permission("sample", "edit")
def toggle_terminal(sid):
    """显式标记/取消测试终结（独立于状态列，便于「其它状态」也停止提醒）。"""
    ctx = _ctx()
    row = _scoped_sample_or_404(sid, ctx)
    terminal = request.form.get("terminal") == "1"
    sample_service.set_followup_terminal(row, terminal, current_user)
    flash("测试终结标记已更新" + ("，已停止提醒" if terminal else "，已恢复提醒"), "success")
    next_url = (request.form.get("next") or "").strip()
    if not next_url.startswith("/samples") or next_url.startswith("//"):
        next_url = url_for("samples.reminders")
    return redirect(next_url)


@bp.route("/samples/<int:sid>/link", methods=["GET", "POST"])
@login_required
@module_permission("sample", "edit")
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
        followup_statuses=FOLLOWUP_STATUSES,
        can_followup=current_user.has_permission("customer", "edit"),
    )


@bp.route("/samples/reconcile")
@login_required
@module_permission("sample", "view")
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
@module_permission("sample", "edit")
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


@bp.route("/samples/rematch", methods=["POST"])
@login_required
@module_permission("sample", "edit")
def rematch_unlinked():
    """历史补关联（P2-02）：对未关联队列重跑自动匹配，唯一命中才挂接。

    仅总经理/超管可触发（批量写操作与对账补数同口径）；逐条留痕由
    ``sample_service.retry_match_unlinked`` 负责，此处再记一条汇总审计。
    """
    ctx = _ctx()
    if ctx.role not in (GM, SUPER):
        abort(403)
    stats = sample_service.retry_match_unlinked(
        operator=current_user.real_name or current_user.username)
    write_log("重跑样品客户匹配", "样品快递", "未关联队列",
              f"扫描 {stats['scanned']} 条，自动关联 {stats['linked']} 条，"
              f"仍未匹配 {stats['still_unmatched']} 条")
    flash(f"重跑完成：扫描 {stats['scanned']} 条，自动关联 {stats['linked']} 条，"
          f"仍需人工处理 {stats['still_unmatched']} 条", "success")
    return redirect(url_for("samples.list_samples",
                            link_status="未关联"))
