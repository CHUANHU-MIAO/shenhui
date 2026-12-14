"""附件下载 / 预览 / 作废：跨模块通用端点（不随任何业务模块的交付开关关闭）。

为什么单独成蓝图（D90）
----------------------
客户档案、跟进记录、合同、时效档案、统一文件库共用同一组路由
``/attachment/<id>/download|preview|delete``，权限也不按"谁拥有这个蓝图"判定，
而是按 ``Attachment.biz_type`` 指向的业务对象（见 :func:`attachment_guard`）。

这组路由原先挂在 ``contracts`` 蓝图下，而交付时按 V1.3 §1.3 一期边界要关掉
``contract``（见 ``docs/交付范围-V1.3.md``）。``web/hooks.py`` 的
``hide_disabled_modules`` 会把被关模块蓝图的**所有**路由 404，于是"客户/跟进
附件下载"也被一起关掉——但上传/查看附件是 V1.3 表 3-2 一期明确要求的动作。

因此把通用附件端点提到本蓝图，且**不登记**到 ``BLUEPRINT_MODULE``：
它没有对应权限行，也不属于任何业务模块；真正的越权防护仍是
``attachment_guard``（按 biz_type 找业务对象，再走该模块的权限与数据范围）。
"""
from flask import Blueprint, abort, flash, redirect, request, url_for
from flask_login import current_user, login_required

from extensions import db
from models import Archive, Attachment, Contract, Customer, ExpiryItem
from utils.attachments import (download_attachment, preview_attachment,
                               soft_delete_attachment)
from utils.audit import write_log
from utils.scope import get_scoped_or_404

bp = Blueprint("attachments", __name__)

# biz_type → 归属业务对象（用于权限与数据范围判定）。
# followup 特殊：挂在跟进记录上，可见性跟客户走（见 attachment_guard）。
BIZ_MODELS = {"contract": Contract, "expiry": ExpiryItem, "customer": Customer}


def attachment_guard(att, action="view"):
    """附件操作的越权防护：按 biz_type 落到业务对象，再走该模块权限 + 数据范围。"""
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
        if action == "edit":
            if not archive_service.can_manage(archive, current_user):
                abort(403)
        elif not archive_service.can_view(archive, current_user):
            abort(403)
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
    attachment_guard(att, "view")
    write_log("下载附件", att.biz_type, att.biz_id, att.original_name)
    db.session.commit()
    return download_attachment(att)


@bp.route("/attachment/<int:aid>/preview")
@login_required
def preview(aid):
    att = db.session.get(Attachment, aid) or abort(404)
    attachment_guard(att, "view")
    return preview_attachment(att)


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
