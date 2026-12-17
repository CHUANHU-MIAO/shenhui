"""档案管理工作台表现层：列表、上传、下载、分享链接与公开下载。"""
from flask import (
    Blueprint, abort, flash, redirect, render_template, request, url_for, send_file,
)
from flask_login import current_user, login_required

from decorators import module_permission
from extensions import db
from models import Archive, Attachment, Dept, FileShare
from services import archive_service as svc
from utils.attachments import download_attachment, resolve_path

bp = Blueprint("archives", __name__)


def _permission_template_context():
    """上传表单与抽屉编辑共用的权限选项/标签（前后端同一口径）。"""
    return {
        "visibility_values": svc.VISIBILITY_VALUES,
        "visibility_labels": svc.VISIBILITY_LABELS,
        "action_scope_values": svc.ACTION_SCOPE_VALUES,
        "action_labels": svc.ACTION_LABELS,
        "action_ui_order": svc.ACTION_UI_ORDER,
        "action_ui_rules": svc.permission_ui_rules(),
    }


def _render_permission_editor(archive):
    """权限编辑抽屉/独立页（GET 显示，POST 校验失败时回显）。"""
    from models import User

    return render_template(
        "archive_permissions.html",
        archive=archive,
        perm_state=svc.permission_form_state(archive),
        all_depts=Dept.query.order_by(Dept.name).all(),
        all_users=User.query.filter_by(is_active=True).order_by(User.real_name).all(),
        **_permission_template_context(),
    )


def _render_index(category="", keyword="", page=1):
    rows, total, page, pages = svc.list_archives(
        current_user, category=category, keyword=keyword, page=page
    )
    attachments = {a.id: svc.active_attachment(a) for a in rows}
    from models import Dept, User

    return render_template(
        "archives.html",
        archives=rows,
        attachments=attachments,
        categories=svc.enabled_categories(),
        category_label=svc.category_label,
        shares=svc.list_shares(current_user),
        perm_state=svc.permission_form_state(None),
        all_depts=Dept.query.order_by(Dept.name).all(),
        all_users=User.query.filter_by(is_active=True).order_by(User.real_name).all(),
        can_perm=svc.can_manage_permissions,
        **_permission_template_context(),
        category=category,
        keyword=keyword,
        total=total,
        page=page,
        pages=pages,
    )


@bp.route("/archives/library")
@login_required
@module_permission("archive", "view")
def library():
    """档案管理（2026-12-16 导航重组·业务管理只读视图）。

    与资料管理→档案管理（文件中心 index，含上传/删除/分享/开放范围）共用
    同一数据与可见范围口径；本视图 ``g.archive_library=True``：模板隐藏
    上传/删除/分享等管理入口，只保留查看与下载——用户决策「业务管理用来
    办理业务，编辑和增删改在资料管理」。
    """
    from flask import g
    g.archive_library = True
    return index()


@bp.route("/archives")
@login_required
@module_permission("archive", "view")
def index():
    category = (request.args.get("category") or "").strip()
    keyword = (request.args.get("q") or "").strip()
    page = request.args.get("page", 1, type=int) or 1
    return _render_index(category, keyword, page)


@bp.route("/archives/upload", methods=["POST"])
@login_required
@module_permission("archive", "edit")
def upload():
    try:
        archive = svc.create_archive(request.form, request.files.get("file"), current_user)
    except svc.ArchiveError as exc:
        flash(str(exc), "error")
    else:
        flash(f"档案 {archive.archive_no}「{archive.title}」已上传", "success")
    return redirect(url_for("archives.index"))


@bp.route("/archives/<int:aid>/replace", methods=["POST"])
@login_required
@module_permission("archive", "edit")
def replace_file(aid):
    """资料管理（文件中心）替换档案文件：保留档案记录与权限，旧链接失效。"""
    try:
        archive, att = svc.replace_archive_file(
            aid, request.files.get("file"), current_user
        )
    except svc.ArchivePermissionError:
        abort(403)
    except svc.ArchiveError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"档案「{archive.title}」已替换为 {att.original_name}，"
            "原下载链接已失效",
            "success",
        )
    return redirect(url_for("archives.index"))


@bp.route("/archives/<int:aid>/download")
@login_required
@module_permission("archive", "view")
def download(aid):
    try:
        # 下载单独按 perm_download 校验（默认继承 visibility）
        archive = svc.get_or_403(aid, current_user, "download")
    except svc.ArchiveError:
        abort(403)
    att = svc.active_attachment(archive)
    if att is None:
        abort(404)
    return download_attachment(att)


@bp.route("/archives/<int:aid>/permissions", methods=["GET", "POST"])
@login_required
@module_permission("archive", "edit")
def update_permissions(aid):
    """按档案调整可见范围与动作权限（服务端强制 + 留痕）。"""
    if request.method == "GET":
        archive = db.session.get(Archive, aid)
        if archive is None or archive.status != svc.ARCHIVE_STATUS_ACTIVE:
            abort(404)
        if not svc.can_manage_permissions(archive, current_user):
            abort(403)
        return _render_permission_editor(archive)
    try:
        archive = svc.update_permissions(aid, request.form, current_user)
    except svc.ArchivePermissionError:
        abort(403)
    except svc.ArchiveError as exc:
        flash(str(exc), "error")
        if request.form.get("embed") == "1":
            db.session.rollback()
            archive = db.session.get(Archive, aid)
            if archive is not None and svc.can_manage_permissions(archive, current_user):
                return _render_permission_editor(archive)
    else:
        flash(f"档案「{archive.title}」的可见范围与操作权限已更新", "success")
    return redirect(url_for("archives.index"))


@bp.route("/archives/<int:aid>/delete", methods=["POST"])
@login_required
@module_permission("archive", "edit")
def delete(aid):
    try:
        svc.delete_archive(aid, current_user)
    except svc.ArchivePermissionError:
        abort(403)
    except svc.ArchiveError as exc:
        flash(str(exc), "error")
    else:
        flash("档案已作废", "success")
    return redirect(url_for("archives.index"))


@bp.route("/archives/<int:aid>/share", methods=["POST"])
@login_required
@module_permission("archive", "edit")
def create_share(aid):
    try:
        share = svc.create_share(
            aid, request.form.get("hours"), request.form.get("passcode"), current_user
        )
    except svc.ArchivePermissionError:
        abort(403)
    except svc.ArchiveError as exc:
        flash(str(exc), "error")
    else:
        url = url_for("archives.public_file", token=share.token, _external=True)
        flash(f"下载链接已生成：{url}", "success")
    return redirect(url_for("archives.index"))


@bp.route("/archives/shares/<int:sid>/revoke", methods=["POST"])
@login_required
@module_permission("archive", "edit")
def revoke_share(sid):
    try:
        svc.revoke_share(sid, current_user)
    except svc.ArchivePermissionError:
        abort(403)
    except svc.ArchiveError as exc:
        flash(str(exc), "error")
    else:
        flash("分享链接已失效", "success")
    return redirect(url_for("archives.index"))


@bp.route("/a/<token>", methods=["GET", "POST"])
def public_file(token):
    """公开下载：凭分享 token + 可选提取码下载，无需登录。"""
    code = request.args.get("code") or request.form.get("code")
    share, error = svc.validate_share(token, code)
    if error:
        return render_template("archive_share_access.html", error=error, token=token), 403
    att = db.session.get(Attachment, share.attachment_id)
    if att is None:
        abort(404)
    path = resolve_path(att)
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=True, download_name=att.original_name)
