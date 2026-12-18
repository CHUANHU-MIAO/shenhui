"""附件下载 / 预览 / 作废：跨模块通用端点（不随任何业务模块的交付开关关闭）。

为什么单独成蓝图（D90）
----------------------
客户档案、跟进记录、档案共用同一组路由
``/attachment/<id>/download|preview|delete``，权限也不按"谁拥有这个蓝图"判定，
而是按 ``Attachment.biz_type`` 指向的业务对象（见 :func:`attachment_guard`）。

通用附件端点独立成蓝图，且**不登记**到 ``BLUEPRINT_MODULE``：
它没有对应权限行，也不属于任何业务模块；真正的越权防护仍是
``attachment_guard``（按 biz_type 找业务对象，再走该模块的权限与数据范围）。
"""
from flask import Blueprint, abort, flash, redirect, request, url_for
from flask_login import current_user, login_required

from extensions import db
from models import Archive, Attachment, Customer
from utils.attachments import (download_attachment, preview_attachment,
                               soft_delete_attachment)
from utils.audit import write_log
from utils.scope import get_scoped_or_404

bp = Blueprint("attachments", __name__)

# biz_type → 归属业务对象（用于权限与数据范围判定）。
# followup 特殊：挂在跟进记录上，可见性跟客户走（见 attachment_guard）。
BIZ_MODELS = {"customer": Customer}


def attachment_guard(att, action="view"):
    """附件操作的越权防护：按 biz_type 落到业务对象，再走该模块权限 + 数据范围。"""
    # 档案附件区分下载/查看；其他业务附件只有 view/edit，下载等价于查看。
    if att.biz_type != "archive" and action == "download":
        action = "view"
    # 跟进附件挂在跟进记录上，可见性跟客户走（跟进记录本身没有部门字段）
    if att.biz_type == "followup":
        from models import CustomerFollowup
        if not current_user.has_permission("customer", action):
            abort(403)
        follow = db.session.get(CustomerFollowup, att.biz_id) or abort(404)
        get_scoped_or_404(Customer, follow.customer_id)
        return att
    if att.biz_type == "archive":
        from services import archive_service
        archive = db.session.get(Archive, att.biz_id) or abort(404)
        # 2026-12-16 按档案动作权限：下载走 perm_download，编辑走 perm_edit
        action_map = {"view": "view", "download": "download", "edit": "edit"}
        if not archive_service.can(
            archive, current_user, action_map.get(action, "view")
        ):
            abort(403)
        return att
    if att.biz_type == "sample":
        # 2026-12-18：样品快递自定义「图片/附件」字段。权限与数据范围沿用样品台账
        # （sample:view/edit + ledger_query），看不到的记录一律 404。
        from models import SampleMail
        from services import sample_service
        from utils.context_factory import build_permission_context
        if not current_user.has_permission("sample", action):
            abort(403)
        ctx = build_permission_context(current_user)
        visible = sample_service.ledger_query(ctx).filter(
            SampleMail.id == att.biz_id).first()
        if visible is None:
            abort(404)
        return att
    biz_model = BIZ_MODELS.get(att.biz_type)
    if biz_model is None or not current_user.has_permission(att.biz_type, action):
        abort(403)
    get_scoped_or_404(biz_model, att.biz_id)
    return att


@bp.route("/attachment/<int:aid>/download")
@login_required
def download(aid):
    att = db.session.get(Attachment, aid) or abort(404)
    attachment_guard(att, "download")
    write_log("下载附件", att.biz_type, att.biz_id, att.original_name)
    db.session.commit()
    return download_attachment(att)


@bp.route("/attachment/<int:aid>/preview")
@login_required
def preview(aid):
    att = db.session.get(Attachment, aid) or abort(404)
    attachment_guard(att, "view")
    return preview_attachment(att)


@bp.route("/attachment/custom-field/<int:cid>/<field_key>", methods=["POST"])
@login_required
def upload_custom_field_attachment(cid, field_key):
    """P2-14：自定义「图片/附件」字段按客户档案权限上传，值随附件同事务落库。

    下载/预览复用通用 ``attachments.download`` / ``attachments.preview`` 端点，
    其权限仍由 ``attachment_guard`` 按 biz_type=customer 判定。
    """
    from domain import custom_field as cf_rules
    from domain.context import SUPER
    from repositories import custom_field_repo as cf_repo
    from services import custom_field_service as cf_svc
    from utils.attachments import save_attachment
    from utils.context_factory import build_permission_context
    from utils.customer_scope import can_edit_customer

    customer = get_scoped_or_404(Customer, cid)
    if not current_user.has_permission("customer", "edit"):
        abort(403)
    ctx = build_permission_context(current_user)
    if ctx.role != SUPER and not can_edit_customer(customer, ctx):
        abort(403, description="无权上传该客户的字段附件")
    field = next(
        (f for f in cf_repo.list_fields("customer", only_enabled=True)
         if f.field_key == field_key and f.field_type in cf_rules.FILE_TYPES),
        None,
    )
    if field is None:
        abort(404)
    att = save_attachment(
        request.files.get("file"), "customer", cid, current_user.id,
        customer.dept.name if customer.dept else None,
    )
    if att is None:
        flash("未选择文件", "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    short_label = (request.form.get("short_label") or "").strip()[:64]
    if short_label:
        att.short_label = short_label
    db.session.flush()   # 拿到附件 ID 后再写字段结构化值
    cf_svc.append_attachment_value(cid, field, att.id, actor=current_user)
    write_log("上传附件", "客户", cid, short_label or att.original_name)
    db.session.commit()   # 附件与字段值同生共死
    flash("文件已上传并关联到该字段", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/attachment/<int:aid>/delete", methods=["POST"])
@login_required
def delete(aid):
    att = db.session.get(Attachment, aid) or abort(404)
    attachment_guard(att, "edit")
    soft_delete_attachment(att)
    write_log("作废附件", att.biz_type, att.biz_id, att.original_name)
    db.session.commit()
    flash("附件已移入回收站", "success")
    return redirect(request.form.get("back") or "/")


@bp.route("/attachment/custom-field/sample/<int:sid>/<field_key>", methods=["POST"])
@login_required
def upload_sample_field_attachment(sid, field_key):
    """2026-12-18：样品快递自定义「图片/附件」字段上传。

    记录可见范围走 ``sample_service.ledger_query``；字段必须启用且是图片/附件类型。
    附件与字段值同事务提交，下载/预览走通用端点并按 biz_type=sample 再判范围。
    """
    from domain import custom_field as cf_rules
    from models import SampleMail
    from repositories import custom_field_repo as cf_repo
    from services import custom_field_service as cf_svc
    from services import sample_service
    from utils.attachments import save_attachment
    from utils.context_factory import build_permission_context

    if not current_user.has_permission("sample", "edit"):
        abort(403)
    ctx = build_permission_context(current_user)
    row = sample_service.ledger_query(ctx).filter(SampleMail.id == sid).first()
    if row is None:
        abort(404)
    field = next(
        (f for f in cf_repo.list_fields("sample", only_enabled=True)
         if f.field_key == field_key and f.field_type in cf_rules.FILE_TYPES),
        None,
    )
    if field is None:
        abort(404)
    next_url = (request.form.get("next") or "").strip()
    if not next_url.startswith("/samples") or next_url.startswith("//"):
        next_url = url_for("samples.edit_sample_fields", sid=sid)
    att = save_attachment(
        request.files.get("file"), "sample", sid, current_user.id,
        row.applicant_dept or None,
    )
    if att is None:
        flash("未选择文件", "error")
        return redirect(next_url)
    short_label = (request.form.get("short_label") or "").strip()[:64]
    if short_label:
        att.short_label = short_label
    db.session.flush()
    cf_svc.append_attachment_value(
        sid, field, att.id, actor=current_user, biz_type="sample")
    write_log("上传附件", "样品快递", row.process_instance_id,
              short_label or att.original_name)
    db.session.commit()
    flash("文件已上传并关联到该字段", "success")
    return redirect(next_url)
