"""M4 统一文件库表现层：跨业务附件检索、专属链接分享。"""
from flask import (
    Blueprint, abort, flash, redirect, render_template, request, url_for, send_file,
)
from flask_login import current_user, login_required
from pathlib import Path

from decorators import module_permission
from extensions import db
from models import Attachment, FileShare
from services import file_library_service as svc
from utils.attachments import resolve_path

bp = Blueprint("file_library", __name__)


@bp.route("/files")
@login_required
@module_permission("contract", "view")
def library():
    biz = request.args.get("biz_type", "").strip()
    keyword = request.args.get("q", "").strip()
    return render_template(
        "file_library.html",
        files=svc.search_files(biz, keyword),
        biz_types=svc.BIZ_LABELS,
        biz=biz, keyword=keyword,
        shares=FileShare.query.order_by(FileShare.created_at.desc()).limit(30).all(),
    )


@bp.route("/files/<int:fid>/share", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def create_share(fid):
    try:
        share = svc.create_share(
            fid, request.form.get("hours"), request.form.get("passcode"),
            current_user,
        )
    except svc.ValidationError as e:
        flash(e.message, "error")
    else:
        url = url_for("file_library.public_file", token=share.token, _external=True)
        flash(f"分享链接已生成：{url}（请复制保存，关闭后不再完整显示）", "success")
    return redirect(url_for("file_library.library"))


@bp.route("/files/share/<int:sid>/revoke", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def revoke_share(sid):
    try:
        svc.revoke_share(sid, current_user.real_name or current_user.username)
    except svc.ValidationError as e:
        flash(e.message, "error")
    else:
        flash("分享链接已失效", "success")
    return redirect(url_for("file_library.library"))


@bp.route("/f/<token>", methods=["GET", "POST"])
def public_file(token):
    """公开访问：凭 token + 可选提取码下载，不需要登录。"""
    share, error = svc.validate_share(token, request.args.get("code") or request.form.get("code"))
    if error:
        return render_template("file_share_access.html", error=error, token=token), 403
    att = db.session.get(Attachment, share.attachment_id)
    path = resolve_path(att)
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=True, download_name=att.original_name)


@bp.route("/f/<token>/access", methods=["GET", "POST"])
def share_access(token):
    """带提取码的访问页（无需登录）。"""
    error = None
    if request.method == "POST":
        share, error = svc.validate_share(token, request.form.get("code"))
        if not error:
            att = db.session.get(Attachment, share.attachment_id)
            path = resolve_path(att)
            if path.exists():
                return send_file(path, as_attachment=True, download_name=att.original_name)
            error = "文件已丢失"
    return render_template("file_share_access.html", error=error, token=token)
