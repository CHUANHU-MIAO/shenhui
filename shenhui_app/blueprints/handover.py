"""人员交接表现层：选离任人/接收人/范围，批量转交名下业务。

权限与账号管理一致：超级管理员可跨部门；其余需 dept:edit 且只看本部门账号。
"""
from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from decorators import is_super_admin
from extensions import db
from models import User
from services import handover_service as svc
from utils.data_scope import ScopeViolationError
from utils.scope import in_scope

bp = Blueprint("handover", __name__)


def _allowed():
    return is_super_admin() or bool(current_user.has_permission("dept", "edit"))


def _candidate_users():
    """离任人候选：超管看全部，其余只本部门。"""
    query = User.query.order_by(User.dept_id, User.username)
    if not is_super_admin():
        query = query.filter(User.dept_id == current_user.dept_id)
    return query.all()


@bp.route("/admin/handover", methods=["GET", "POST"])
@login_required
def handover():
    if not _allowed():
        flash("没有人员交接权限", "error")
        return redirect(url_for("dashboard.index"))

    users = _candidate_users()
    # 接收人只能选启用账号，且不能是自己（自己转给自己没有意义）
    receivers = [u for u in users if u.status == "启用"]

    if request.method == "POST":
        from_id = request.form.get("from_user_id", type=int)
        to_id = request.form.get("to_user_id", type=int)
        scopes = request.form.getlist("scopes")
        source = next((u for u in users if u.id == from_id), None)
        target = next((u for u in receivers if u.id == to_id), None)

        if source is None or target is None:
            flash("请选择离任人和接收人", "error")
        elif source.id == target.id:
            flash("离任人与接收人不能是同一个人", "error")
        elif not scopes:
            flash("请至少勾选一类要转交的记录", "error")
        elif not in_scope(source) and not is_super_admin():
            flash("只能交接本部门账号", "error")
        else:
            try:
                moved = svc.apply(source, target, scopes, current_user)
            except ScopeViolationError as exc:
                db.session.rollback()
                flash(f"客户数据范围校验失败，整批拒绝：{exc}", "error")
            else:
                detail = "、".join(
                    f"{svc.SCOPE_LABELS[k]} {v} 条" for k, v in moved.items() if v
                ) or "无记录"
                flash(f"{source.real_name} → {target.real_name}：{detail}", "success")
        return redirect(url_for("handover.handover",
                                from_user_id=from_id or "",
                                to_user_id=to_id or ""))

    from_id = request.args.get("from_user_id", type=int)
    to_id = request.args.get("to_user_id", type=int)
    source = next((u for u in users if u.id == from_id), None)
    counts = svc.counts(source.id) if source else {k: 0 for k in svc.SCOPE_KEYS}
    return render_template(
        "handover.html",
        users=users,
        receivers=receivers,
        source=source,
        target_id=to_id,
        counts=counts,
        total=sum(counts.values()),
        scopes=svc.SCOPES,
    )
