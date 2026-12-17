"""管理后台：账号、部门、角色、部门维度权限矩阵、基础字典。

权限分层：
- 超级管理员：全部账号、全部部门、权限矩阵、授权审批
- 部门经理：仅本部门账号增删改停用/重置密码；不能动角色、权限矩阵、跨部门数据
- 工号可删除并释放复用；所有历史记录保存姓名快照，不因删号而断链
"""
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from config import (
    ACTION_KEYS, ACTION_LABELS, DEPT_MANAGER, DEPT_TYPE_HINTS, DEPT_TYPE_LABELS,
    DICT_CATEGORIES, GENERAL_MANAGER, MODULE_KEYS, MODULE_LABELS, SUPER_ADMIN,
    module_enabled,
)
from decorators import is_master_data_admin, is_super_admin
from domain import dept_perms, dept_tree
from domain.context import GM, MANAGER, SUPER, role_of
from extensions import db
from models import (
    User, Role, Dept, Permission, DictItem, Customer,
    HandoverBatch, OpLog, USER_STATUS_ACTIVE,
)
from services import permission_grant_service as grant_svc
from services import people_ops_service as people_svc
from utils.audit import write_log

bp = Blueprint("admin", __name__)

# 部门经理不可授予/修改管理身份，防止自我提权
ELEVATED_ROLES = {SUPER_ADMIN, GENERAL_MANAGER, DEPT_MANAGER}


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not is_super_admin():
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def master_data_admin_required(fn):
    """字典维护：超管或持 ``admin.master_data`` 授权点的授权管理员。"""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not is_master_data_admin():
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def is_dept_admin():
    # 2026-12-16 评审修复：部门经理身份同样只认生效角色（临时过期即失效）。
    return bool(
        current_user.is_authenticated
        and current_user.has_effective_role(DEPT_MANAGER)
    )


def account_admin_required(fn):
    """进入账号管理页：仅超管或部门经理；部门矩阵 dept:view 再叠一层开关。"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(403)
        role_ok = is_super_admin() or is_dept_admin()
        if not role_ok or not current_user.has_permission("dept", "view"):
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def dept_edit_required(fn):
    """账号/部门写操作：超管直通；部门经理还须部门矩阵 dept:edit 打开。"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(403)
        if is_super_admin():
            return fn(*args, **kwargs)
        if not is_dept_admin() or not current_user.has_permission("dept", "edit"):
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def offboard_required(fn):
    """离职处置（R6-1/R6-3/R6-4/R6-7，V1.3 line 404）。

    员工**禁止** / 部门经理**本部门** / 总经理与超管**允许**。这里只挡角色；
    「本部门」的客户维度由 :func:`can_offboard` 逐个目标判定（部门经理只能处置
    本部门账号）。总经理与超管不受部门限制（2026-12-08 客户裁定）。
    """
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(403)
        if role_of(current_user) not in (SUPER, GM, MANAGER):
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def can_set_dept_leader():
    """部门负责人维护：**仅总经理与超管**。

    PK-03（施工包-权限与数据范围 §PK-03）：「一个部门一个负责人」，负责人决定
    「我负责的部门及子部门」这一数据范围档，属于**改数据范围**的动作，
    因此比普通部门编辑更严：
    - 员工（STAFF）：403 —— 不得给自己或别人扩范围；
    - 部门经理（MANAGER）：403 —— 即使矩阵 ``dept:edit`` 打开也不行，
      否则经理可把自己写成负责人、把范围扩到别的部门；
    - 总经理（GM）/ 超管（SUPER）：允许（总经理看全部销售部门，超管不受部门限制，
      2026-12-08 裁定）。
    服务端强制：前端不显示按钮不构成权限控制（AGENTS §2.3）。
    """
    return current_user.is_authenticated and role_of(current_user) in (SUPER, GM)


def dept_leader_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not can_set_dept_leader():
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def visible_users_query():
    """超级管理员看全部；部门经理只看本部门。"""
    if is_super_admin():
        return User.query
    return User.query.filter(User.dept_id == current_user.dept_id)


def can_manage_user(user):
    if user is None:
        return False
    if is_super_admin():
        return True
    # 必须是部门经理角色 + 部门矩阵 dept:edit；只能管本部门，不能操作管理身份账号
    if not is_dept_admin() or not current_user.has_permission("dept", "edit"):
        return False
    if user.dept_id != current_user.dept_id:
        return False
    if user.role and user.role.name in ELEVATED_ROLES:
        return False
    return True


def manageable_roles():
    if is_super_admin():
        return Role.query.order_by(Role.id).all()
    return Role.query.filter(~Role.name.in_(ELEVATED_ROLES)).order_by(Role.id).all()


def can_offboard(target):
    """离职处置权限（V1.3 line 404）：冻结离职账号、一键移交。

    员工**禁止** / 部门经理**本部门** / 总经理与超管**允许**（超管不受部门限制，
    参与业务且有最高权限——2026-12-08 客户裁定，不收口 SUPER）。
    """
    if target is None or not current_user.is_authenticated:
        return False
    if target.id == current_user.id:
        return False  # 不能对自己做离职处置
    role = role_of(current_user)
    if role in (SUPER, GM):
        return True
    if role == MANAGER:
        return (
            current_user.dept_id is not None
            and target.dept_id == current_user.dept_id
        )
    return False


@bp.route("/admin")
@login_required
@account_admin_required
def admin_home():
    """账号管理（复审后导航拆分：部门管理独立到 /admin/departments）。

    权限矩阵已下线（收敛为角色管理）；本页只负责账号清单与新增/编辑/停用。
    """
    depts = Dept.query.order_by(Dept.sort, Dept.id).all()
    return render_template(
        "admin.html",
        users=visible_users_query().order_by(User.id).all(),
        roles=Role.query.order_by(Role.id).all(),
        manageable_roles=manageable_roles(),
        depts=depts,
        is_super=is_super_admin(),
        is_dept_admin=is_dept_admin(),
        scoped_admin=bool(
            not is_super_admin()
            and is_dept_admin()
            and current_user.has_permission("dept", "view")
        ),
    )


@bp.route("/admin/departments")
@login_required
@account_admin_required
def departments_page():
    """部门管理（2026-12-16 复审导航拆分）：只维护部门组织信息。

    与账号管理（/admin）分离；部门经理由角色管理指定（用户决策：不再单独
    维护「部门负责人」指派入口），页面展示各部门经理角色成员，权限按角色
    分配。dept.leader_id 历史字段保留不删（AGENTS §5），不再作为判定口径。
    """
    depts = Dept.query.order_by(Dept.sort, Dept.id).all()
    user_counts = {
        dept_id: count for dept_id, count in
        db.session.query(User.dept_id, db.func.count(User.id)).group_by(User.dept_id)
    }
    # 各部门的「部门经理」角色成员（部门负责人与部门经理角色统一后的展示口径）
    from models import UserRole
    mgr_role = Role.query.filter_by(name="部门经理").first()
    dept_managers: dict[int, list] = {}
    if mgr_role is not None:
        for ur in UserRole.query.filter_by(role_id=mgr_role.id, enabled=True).all():
            u = db.session.get(User, ur.user_id)
            if u is not None and u.status == USER_STATUS_ACTIVE:
                dept_managers.setdefault(u.dept_id, []).append(u)
    return render_template(
        "admin_departments.html",
        depts=depts,
        dept_rows=_dept_tree_rows(depts),
        dept_parent_options={d.id: _dept_parent_options(d.id, depts) for d in depts},
        user_counts=user_counts,
        dept_type_labels=DEPT_TYPE_LABELS,
        dept_type_of={d.id: dept_perms.normalize_type(d.dept_type) for d in depts},
        dept_managers=dept_managers,
        is_super=is_super_admin(),
        is_dept_admin=is_dept_admin(),
    )


@bp.route("/admin/permissions")
@login_required
@admin_required
def permissions_page():
    """权限设置（部门矩阵）已于 2026-12-16 下线：权限唯一配置点收敛为角色管理。

    判定链回退口径仍读 Permission 表（历史数据保留），旧链接统一跳转角色管理。
    """
    return redirect(url_for("admin.roles_page"))


# ---------------------------------------------------------------- 账号

@bp.route("/admin/users", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def create_user():
    username = (request.form.get("username") or "").strip()
    real_name = (request.form.get("real_name") or "").strip()
    password = request.form.get("password") or "123456"
    role_id = request.form.get("role_id", type=int)
    dept_id = request.form.get("dept_id", type=int)

    if not username or not real_name:
        flash("工号与姓名必填", "error")
        return redirect(url_for("admin.admin_home"))
    if User.query.filter_by(username=username).first():
        flash("工号已存在（已删除账号的工号可重新使用）", "error")
        return redirect(url_for("admin.admin_home"))

    role = db.session.get(Role, role_id)
    if role is None:
        flash("角色无效", "error")
        return redirect(url_for("admin.admin_home"))
    if not is_super_admin():
        if role.name in ELEVATED_ROLES:
            flash("无权创建管理员账号", "error")
            return redirect(url_for("admin.admin_home"))
        dept_id = current_user.dept_id  # 强制本部门，防跨部门建号

    user = User(
        username=username, real_name=real_name,
        email=(request.form.get("email") or "").strip(),
        role_id=role_id, dept_id=dept_id,
    )
    user.set_password(password)
    user.must_change_password = True
    db.session.add(user)
    db.session.flush()
    # 复审 P0-2：建号即物化主角色分配行（user_roles），消除"只有主角色、
    # 没有分配行"的中间态——否则加临时授权后原主角色不再回退生效。
    rp_svc.sync_primary_role(user, role_id, actor=current_user)
    # 账号 → 档案联动：登录名即工号，建号即建档（幂等）
    people_svc.ensure_employee_for_user(
        user, actor=current_user.real_name or current_user.username)
    from services import dept_leader_service as leader_svc
    led = leader_svc.sync_user_leader(user)
    detail = f"{real_name} / {role.name}"
    if led:
        detail += f"；自动设为部门负责人：{'、'.join(led)}"
    write_log("新增账号", "用户", username, detail)
    db.session.commit()
    flash(f"账号 {username} 已创建，该用户首次登录需修改密码", "success")
    return redirect(url_for("admin.admin_home"))


@bp.route("/admin/users/<int:uid>/edit", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def edit_user(uid):
    user = db.session.get(User, uid)
    if not can_manage_user(user):
        abort(403)
    real_name = (request.form.get("real_name") or "").strip()
    if not real_name:
        flash("姓名必填", "error")
        return redirect(url_for("admin.admin_home"))
    old_name = user.real_name
    old_role_id = user.role_id
    old_dept_id = user.dept_id
    old_status = user.status
    user.real_name = real_name
    user.email = (request.form.get("email") or "").strip()

    if is_super_admin():
        role_id = request.form.get("role_id", type=int)
        dept_id = request.form.get("dept_id", type=int)
        if role_id:
            # 2026-12-16 评审修复：user_roles 为权威判定源，经角色服务同步
            rp_svc.sync_primary_role(user, role_id, actor=current_user)
        if dept_id:
            user.dept_id = dept_id

    # 账号 → 档案联动：账号姓名/邮箱/部门变更同步对应员工档案（幂等）
    people_svc.ensure_employee_for_user(
        user, actor=current_user.real_name or current_user.username)

    from services import dept_leader_service as leader_svc
    led = leader_svc.sync_user_leader(
        user,
        previous_dept_id=old_dept_id,
        previous_role_id=old_role_id,
        previous_status=old_status,
    )

    # 姓名变更时同步更新本人产生的姓名快照，保证历史显示一致
    _rename_snapshots(uid, old_name, real_name)
    detail = f"{old_name} → {real_name}"
    if old_role_id != user.role_id:
        old_role = db.session.get(Role, old_role_id)
        new_role = db.session.get(Role, user.role_id)
        detail += f"；角色：{old_role.name if old_role else '—'} → {new_role.name if new_role else '—'}"
    if led:
        detail += f"；部门负责人联动：{'、'.join(led)}"
    write_log("编辑账号", "用户", user.username, detail)
    db.session.commit()
    flash("账号已更新", "success")
    return redirect(url_for("admin.admin_home"))


def _rename_snapshots(uid, old_name, new_name):
    """改姓名时把该用户留下的快照同步改名（仅改还没被覆盖的旧名）。"""
    from sqlalchemy import text

    pairs = [
        ("attachments", "uploader_id", "uploader_name"),
        ("customers", "owner_id", "owner_name"),
        ("customer_followups", "owner_id", "owner_name"),
    ]
    for table, id_col, name_col in pairs:
        db.session.execute(
            text(f"UPDATE {table} SET {name_col} = :nm WHERE {id_col} = :uid AND {name_col} = :old"),
            {"nm": new_name, "uid": uid, "old": old_name},
        )


@bp.route("/admin/users/<int:uid>/toggle", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def toggle_user(uid):
    user = db.session.get(User, uid)
    if not can_manage_user(user):
        abort(403)
    if is_super_admin() and user.id == current_user.id:
        flash("不能停用当前登录账号", "error")
        return redirect(url_for("admin.admin_home"))
    old_status = user.status
    user.status = "停用" if user.status == "启用" else "启用"
    from services import dept_leader_service as leader_svc
    led = leader_svc.sync_user_leader(
        user, previous_dept_id=user.dept_id, previous_role_id=user.role_id,
        previous_status=old_status,
    )
    detail = user.status + (f"；部门负责人联动：{'、'.join(led)}" if led else "")
    write_log("切换状态", "用户", user.username, detail)
    db.session.commit()
    return redirect(url_for("admin.admin_home"))


# ---------------------------------------------------------------- 离职处置（W6-A）

@bp.route("/admin/offboard", methods=["GET"])
@login_required
@offboard_required
def offboard():
    """离职交接页（R6-2/R6-6）：待交接清单，优先展示协办人 + 标注协办人数。

    权限（line 404）：员工禁止 / 部门经理本部门 / 总经理与超管允许。
    """
    from services import handover_service as handover_svc

    uid = request.args.get("uid", type=int)
    target = db.session.get(User, uid) if uid else None
    if target is not None and not can_offboard(target):
        abort(403)
    candidates = []
    receivers = []
    batch = None
    if target is not None:
        candidates = handover_svc.handover_candidates(target)
        # 接收人候选：启用账号、非本人；经理限本部门，总经理/超管不受限
        from repositories import customer_repo as repo
        receivers = [u for u in repo.active_users() if u.id != target.id]
        if role_of(current_user) == MANAGER:
            receivers = [u for u in receivers
                         if u.dept_id == current_user.dept_id]
        batch = (
            HandoverBatch.query
            .filter(HandoverBatch.owner_id == target.id,
                    HandoverBatch.status == "draft")
            .order_by(HandoverBatch.id.desc()).first()
        )
    visible = User.query
    if not is_super_admin() and role_of(current_user) == MANAGER:
        visible = visible.filter(User.dept_id == current_user.dept_id)
    from domain import customer_pool as pool_rules
    return render_template(
        "admin_offboard.html",
        target=target,
        candidates=candidates,
        receivers=receivers,
        batch=batch,
        users=visible.order_by(User.id).all(),
        reason_items=pool_rules.reason_display_items(),
        is_super=is_super_admin(),
    )


@bp.route("/admin/offboard/<int:uid>/freeze", methods=["POST"])
@login_required
@offboard_required
def offboard_freeze(uid):
    """冻结离职账号（R6-1）：会话立即失效；记录角色/授权快照（R6-8）。"""
    from services import people_ops_service as people_svc

    target = db.session.get(User, uid)
    if target is None:
        abort(404)
    if not can_offboard(target):
        abort(403)
    people_svc.freeze_user(target, current_user.real_name,
                           reason=(request.form.get("reason") or "").strip())
    flash(f"{target.real_name} 账号已冻结，已登录会话立即失效", "success")
    return redirect(url_for("admin.offboard", uid=uid))


@bp.route("/admin/offboard/<int:uid>/restore", methods=["POST"])
@login_required
@offboard_required
def offboard_restore(uid):
    """复核恢复冻结账号（R6-8）：角色与授权点按冻结前快照复原。"""
    from services import people_ops_service as people_svc

    target = db.session.get(User, uid)
    if target is None:
        abort(404)
    if not can_offboard(target):
        abort(403)
    try:
        people_svc.restore_user(target, current_user.real_name)
    except people_svc.ValidationError as exc:
        flash(exc.message, "error")
    else:
        # 2026-12-16 评审修复：快照复原只写 role_id，user_roles 权威源需同步
        if target.frozen_role_id is not None or target.role_id is not None:
            rp_svc.sync_primary_role(
                target, target.role_id, actor=current_user)
        db.session.commit()
        flash(f"{target.real_name} 账号已恢复，角色与授权按原配置复原", "success")
    return redirect(url_for("admin.offboard", uid=uid))


@bp.route("/admin/offboard/<int:uid>/run", methods=["POST"])
@login_required
@offboard_required
def offboard_run(uid):
    """一键批量移交/释放（R6-3/R6-4/R6-7）：批次内快照 + 逐条明细，成功条目已落库。"""
    from services import handover_service as handover_svc

    target = db.session.get(User, uid)
    if target is None:
        abort(404)
    if not can_offboard(target):
        abort(403)
    mode = request.form.get("mode")
    ids = [int(x) for x in request.form.getlist("customer_ids") if x.isdigit()]
    actor = current_user

    # 先做参数校验（原因/接收人），校验失败不产生任何副作用（含不解除协办）。
    from domain import customer_pool as pool_rules
    to = None
    reason = ""
    if mode == "release":
        reason = (request.form.get("reason") or "").strip()
        if not pool_rules.is_release_reason(reason):
            flash("批量释放必须选择释放原因（表 5-4 字典编码），未做任何变更", "error")
            return redirect(url_for("admin.offboard", uid=uid))
    elif mode == "transfer":
        to = db.session.get(User, request.form.get("to_user_id", type=int))
        if to is None:
            flash("接收人无效", "error")
            return redirect(url_for("admin.offboard", uid=uid))
    else:
        flash("请选择移交或释放", "error")
        return redirect(url_for("admin.offboard", uid=uid))

    # PK-07：先对本批客户做统一范围预检，任何写库（含解除协办）之前整批拒绝。
    from utils import data_scope
    try:
        if ids:
            data_scope.assert_all_in_scope(ids, actor)
        else:
            candidates = handover_svc.handover_candidates(target)
            data_scope.assert_all_in_scope(
                [entry["customer"] for entry in candidates], actor)
    except data_scope.ScopeViolationError as exc:
        db.session.rollback()
        flash(f"客户数据范围校验失败，整批拒绝，未做任何变更：{exc}", "error")
        return redirect(url_for("admin.offboard", uid=uid))

    # R6-5：协办人离职先解除协作（归属不变、不写归属流水）
    try:
        removed = handover_svc.remove_all_coowners_for_user(
            target, actor, reason="离职处置")

        batch = handover_svc.create_batch(target, actor, reason=mode)
        transferred = released = 0
        if mode == "release":
            outcome = handover_svc.apply_batch_release(
                batch, target, actor, reason=reason,
                customer_ids=ids or None, note="离职批量释放")
            released = outcome.ok_count
            failures = outcome.failures
        else:
            outcome = handover_svc.apply_batch_transfer(
                batch, target, to, actor, customer_ids=ids or None)
            transferred = outcome.ok_count
            failures = outcome.failures

        handover_svc.finalize_batch(
            batch, transferred=transferred, released=released)
        if request.form.get("freeze") == "1":
            from services import people_ops_service as people_svc
            people_svc.freeze_user(
                target, actor.real_name, reason="离职交接冻结")
        db.session.commit()
    except data_scope.ScopeViolationError as exc:
        db.session.rollback()
        flash(f"客户数据范围校验失败，整批拒绝：{exc}", "error")
        return redirect(url_for("admin.offboard", uid=uid))

    detail = "、".join(
        f"{it.customer_name or it.customer_no}（{it.reason}）" for it in failures
    ) or "无"
    flash(
        f"已移交 {transferred} 家、释放 {released} 家；解除协办 {removed} 条；"
        f"失败/未处理：{detail}",
        "success" if not failures else "error",
    )
    return redirect(url_for("admin.offboard", uid=uid))


@bp.route("/admin/offboard/batch/<int:bid>/confirm", methods=["POST"])
@login_required
@offboard_required
def offboard_confirm(bid):
    """部门经理确认并归档交接清单（R6-7）。"""
    from services import handover_service as handover_svc

    batch = db.session.get(HandoverBatch, bid)
    if batch is None:
        abort(404)
    owner = db.session.get(User, batch.owner_id)
    if not can_offboard(owner):
        abort(403)
    handover_svc.confirm_batch(batch, current_user)
    flash("交接清单已确认归档", "success")
    return redirect(url_for("admin.offboard", uid=batch.owner_id))


@bp.route("/admin/users/<int:uid>/reset", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def reset_password(uid):
    user = db.session.get(User, uid)
    if not can_manage_user(user):
        abort(403)
    user.set_password("123456")
    user.must_change_password = True
    write_log("重置密码", "用户", user.username, "重置为 123456，要求下次登录修改")
    db.session.commit()
    flash(f"密码已重置为 123456（账号 {user.username}）", "success")
    return redirect(url_for("admin.admin_home"))


@bp.route("/admin/users/<int:uid>/delete", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def delete_user(uid):
    """删除账号、释放工号；历史记录保留姓名快照，不物理改动业务数据。"""
    from sqlalchemy import text

    user = db.session.get(User, uid)
    if not can_manage_user(user):
        abort(403)
    if user.id == current_user.id:
        flash("不能删除当前登录账号", "error")
        return redirect(url_for("admin.admin_home"))

    username, real_name = user.username, user.real_name
    # 名下还有业务记录时禁止直接删：责任人置空会变成"无主"，提醒与待办全部失效。
    # 必须先到「人员交接」转交，再删账号。
    from services import handover_service
    remaining = handover_service.pending_total(uid)
    if remaining:
        flash(
            f"{real_name} 名下还有 {remaining} 条记录（客户 / 跟进），"
            f"请先到「人员交接」转交后再删除账号。",
            "error",
        )
        return redirect(url_for("admin.admin_home"))

    # 2026-12-16 评审修复：0027 的 user_roles.user_id -> users.id 外键无级联，
    # 迁移会给所有存量用户回填分配行，不先删除会稳定触发 IntegrityError。
    from models import UserRole
    UserRole.query.filter_by(user_id=uid).delete()

    # 断开关联引用，避免悬空 FK；姓名快照保留
    # PK-03：depts.leader_id 也指向 users.id。被删账号若是某部门负责人，不先清掉
    # 就删账号会撞外键（500）。删账号 = 负责人没了，按「未指派」处理并留痕
    # （不替部门猜一个新负责人）。
    led_depts = [
        name for (name,) in db.session.execute(
            text("SELECT name FROM depts WHERE leader_id = :uid ORDER BY id"),
            {"uid": uid},
        ).fetchall()
    ]
    from services import dept_leader_service as leader_svc
    led_rows = db.session.execute(
        text("SELECT id, name FROM depts WHERE leader_id = :uid ORDER BY id"),
        {"uid": uid},
    ).fetchall()
    pairs = [
        ("attachments", "uploader_id"), ("customers", "owner_id"),
        ("customer_followups", "owner_id"),
    ]
    for table, id_col in pairs:
        db.session.execute(
            text(f"UPDATE {table} SET {id_col} = NULL WHERE {id_col} = :uid"),
            {"uid": uid},
        )
    for dept_id, _dept_name in led_rows:
        alt_id = leader_svc.replacement_leader_id(dept_id, exclude_user_id=uid)
        db.session.execute(
            text("UPDATE depts SET leader_id = :lid WHERE id = :did AND leader_id = :uid"),
            {"lid": alt_id, "did": dept_id, "uid": uid},
        )
    db.session.delete(user)
    detail = f"{real_name}（工号已释放，历史记录保留姓名）"
    if led_depts:
        detail += f"；原负责部门已置为未指派：{'、'.join(led_depts)}"
    write_log("删除账号", "用户", username, detail)
    db.session.commit()
    flash(f"账号 {username} 已删除，工号可重新使用；历史记录仍显示 {real_name}", "success")
    return redirect(url_for("admin.admin_home"))


# ---------------------------------------------------------------- 部门

def dept_write_allowed():
    """部门编辑：超管全部；其余由矩阵 dept:edit 授权，且限于本部门。"""
    return is_super_admin() or bool(current_user.has_permission("dept", "edit"))


def _dept_tree_rows(depts):
    """部门树前序展开成 ``[(dept, level), ...]``，供页面按企业层级缩进展示。

    只负责表现层的排序/层级标注，复用 :mod:`domain.dept_tree` 的纯函数建
    ``{id: parent_id}``、子节点索引与根集合；成环时 ``ancestor_ids``/``descendant_ids``
    才会抛错，这里只取根/子节点索引，本身不遍历整棵树，异常部门按顶级兜底，
    保证任何脏数据都不会让部门列表 500。
    """
    parent_map = dept_tree.build_parent_map(depts)
    children = dept_tree.children_index(parent_map)
    roots = dept_tree.root_ids(parent_map)
    by_id = {d.id: d for d in depts}
    rows = []
    seen = set()

    def walk(dept_id, level):
        if dept_id in seen or dept_id not in by_id or level > dept_tree.MAX_DEPTH:
            return
        seen.add(dept_id)
        rows.append((by_id[dept_id], level))
        for child in children.get(dept_id, ()):
            walk(child, level + 1)

    for root in roots:
        walk(root, 0)
    # 环里的部门不会出现在 roots；兜底按原始顺序补上，避免整部门消失。
    for d in depts:
        if d.id not in seen:
            rows.append((d, 0))
    return rows


def _dept_parent_options(dept_id, depts):
    """某部门的上级候选：排除自身及其全部后代，防止表单把树接成环。

    复用 ``dept_tree.descendant_ids``（含防环/深度上限）。若现有数据已异常
    成环，则只排除自身，不因读取页面而 500；真正写入时 :func:`_validate_parent`
    会再强校验一次并 fail-closed。
    """
    parent_map = dept_tree.build_parent_map(depts)
    try:
        forbidden = set(dept_tree.descendant_ids(dept_id, parent_map))
    except dept_tree.DeptTreeError:
        forbidden = {dept_id}
    return [d for d in depts if d.id not in forbidden]


def _validate_parent(dept_id, parent_id, depts):
    """校验 parent_id：返回 ``(parent_id|None, 错误文案|None)``。

    - 空/0 → 顶级（None）；必须指向真实存在的部门；不能指向自身或自身后代
      （否则成环）。遍历复用 ``dept_tree.ancestor_ids``，不重写。
    - 只做参数校验，不写库、不提交；返回错误时调用方 flash + 重定向、零副作用。
    """
    if parent_id in (None, 0):
        return None, None
    if parent_id == dept_id:
        return None, "上级部门不能是自身"
    if not any(d.id == parent_id for d in depts):
        return None, "上级部门不存在"
    if dept_id is not None:
        parent_map = dept_tree.build_parent_map(depts)
        try:
            ancestors = dept_tree.ancestor_ids(parent_id, parent_map)
        except dept_tree.DeptTreeError:
            return None, "部门层级数据异常（成环或过深），请先修正"
        # parent_id 的上级链里若出现 dept_id，说明要把 dept_id 挂到自己的子孙下 → 成环。
        if dept_id in ancestors:
            return None, "上级部门不能是自身或其下级部门（会形成循环）"
    return parent_id, None


@bp.route("/admin/depts", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def create_dept():
    if not is_super_admin():
        abort(403)  # 新建部门只有超级管理员可做
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("部门名称必填", "error")
        return redirect(url_for("admin.admin_home"))
    if Dept.query.filter_by(name=name).first():
        flash("部门已存在", "error")
        return redirect(url_for("admin.admin_home"))
    dept_type = request.form.get("dept_type") or dept_perms.infer_type(name)
    # P2-01：上级部门 + 职能简介。新建部门尚无 id，不可能成为别人的祖先，
    # 但仍校验 parent_id 指向真实存在的部门（fail-closed）。
    all_depts = Dept.query.all()
    parent_id, perr = _validate_parent(
        None, request.form.get("parent_id", type=int), all_depts)
    if perr:
        flash(perr, "error")
        return redirect(url_for("admin.admin_home"))
    function_desc = (request.form.get("function_desc") or "").strip()
    parent_name = next((d.name for d in all_depts if d.id == parent_id), "顶级")
    dept = Dept(name=name, sort=request.form.get("sort", type=int) or 0,
                dept_type=dept_perms.normalize_type(dept_type),
                parent_id=parent_id, function_desc=function_desc)
    db.session.add(dept)
    db.session.flush()  # 先拿到 dept.id 才能生成权限行
    from app import seed_department_permissions

    # 新部门按类型套模板，而不是一律全开：钉钉同步进来的部门也走这套
    n = seed_department_permissions(
        dept.id, defaults=dept_perms.seed_defaults(dept.dept_type))
    write_log("新增部门", "部门", name,
              f"类型 {dept_perms.type_label(dept.dept_type)}，上级 {parent_name}，"
              f"职能简介：{function_desc or '—'}，已同步 {n} 项权限")
    db.session.commit()
    flash(
        f"部门 {name} 已新增，按「{dept_perms.type_label(dept.dept_type)}」"
        f"套用权限模板 {n} 项，可在权限设置页微调",
        "success",
    )
    return redirect(url_for("admin.admin_home"))


@bp.route("/admin/depts/<int:did>/edit", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def edit_dept(did):
    dept = db.session.get(Dept, did)
    if not dept or not dept_write_allowed():
        abort(403)
    if not is_super_admin() and dept.id != current_user.dept_id:
        abort(403)
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("部门名称必填", "error")
        return redirect(url_for("admin.admin_home"))
    dup = Dept.query.filter(Dept.name == name, Dept.id != did).first()
    if dup:
        flash("部门名称已存在", "error")
        return redirect(url_for("admin.admin_home"))
    old = dept.name
    # P2-01：上级部门（防成环）+ 职能简介。校验失败零写库。
    all_depts = Dept.query.all()
    parent_name_of = {d.id: d.name for d in all_depts}
    old_parent = parent_name_of.get(dept.parent_id, "顶级")
    old_desc = dept.function_desc or ""
    parent_id, perr = _validate_parent(
        did, request.form.get("parent_id", type=int), all_depts)
    if perr:
        flash(perr, "error")
        return redirect(url_for("admin.admin_home"))
    function_desc = (request.form.get("function_desc") or "").strip()
    dept.name = name
    dept.sort = request.form.get("sort", type=int) or dept.sort
    dept.parent_id = parent_id
    dept.function_desc = function_desc
    if is_super_admin() and request.form.get("dept_type"):
        dept.dept_type = dept_perms.normalize_type(request.form.get("dept_type"))
    new_parent = parent_name_of.get(parent_id, "顶级")
    detail = f"{old} → {name}"
    if old_parent != new_parent:
        detail += f"；上级：{old_parent} → {new_parent}"
    if old_desc != function_desc:
        detail += f"；职能简介：{old_desc or '—'} → {function_desc or '—'}"
    write_log("编辑部门", "部门", old, detail)
    db.session.commit()
    flash("部门已更新", "success")
    return redirect(url_for("admin.admin_home"))


@bp.route("/admin/depts/<int:did>/delete", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def delete_dept(did):
    if not is_super_admin():
        abort(403)  # 删除部门只有超级管理员可做
    dept = db.session.get(Dept, did)
    if not dept:
        abort(404)
    reasons = []
    user_count = User.query.filter_by(dept_id=did).count()
    if user_count:
        reasons.append(f"{user_count} 个账号")
    # P2-01：有子部门时禁止删除，避免子部门 parent_id 悬空、组织树被剪断。
    child_count = Dept.query.filter_by(parent_id=did).count()
    if child_count:
        reasons.append(f"{child_count} 个子部门（请先将下级改挂到其他部门）")
    for model, label in ((Customer, "客户"),):
        n = model.query.filter_by(dept_id=did).count()
        if n:
            reasons.append(f"{n} 条{label}")
    if reasons:
        flash(f"部门「{dept.name}」仍被引用（{'、'.join(reasons)}），不能删除。可改为停用。", "error")
        return redirect(url_for("admin.admin_home"))
    name = dept.name
    Permission.query.filter_by(dept_id=did).delete(synchronize_session=False)
    db.session.delete(dept)
    write_log("删除部门", "部门", name, "无引用，权限矩阵已同步清理")
    db.session.commit()
    flash(f"部门 {name} 已删除", "success")
    return redirect(url_for("admin.admin_home"))


@bp.route("/admin/depts/<int:did>/toggle", methods=["POST"])
@login_required
@account_admin_required
@dept_edit_required
def toggle_dept(did):
    if not is_super_admin():
        abort(403)
    dept = db.session.get(Dept, did)
    if not dept:
        abort(404)
    dept.status = "停用" if dept.status == "启用" else "启用"
    write_log("切换部门状态", "部门", dept.name, dept.status)
    db.session.commit()
    return redirect(url_for("admin.admin_home"))


# ---------------------------------------------------------------- 部门负责人（PK-03）

#: 负责人变更的 op_logs 动作名（PK-03 留痕口径：谁能改、改成谁、改前是谁）。
LEADER_LOG_ACTION = "设置部门负责人"
#: 允许的返回页（白名单，防止开放重定向）：admin_home 与负责人独立页。
LEADER_RETURN_ENDPOINTS = ("admin.admin_home", "admin.dept_leaders_page")


def _leader_candidates():
    """候选负责人：**启用**（在职）账号，按工号排序。

    冻结/停用账号不给选：冻结账号不可登录，把它挂在部门上等于让「我负责的部门」
    永远无人使用，是隐性数据范围黑洞。已离职用户如仍需要保留范围，应先恢复账号。
    """
    return User.query.filter_by(status=USER_STATUS_ACTIVE).order_by(User.id).all()


def _leader_label(user_id):
    if user_id is None:
        return "未指派"
    user = db.session.get(User, user_id)
    if user is None:
        return f"已删账号#{user_id}"
    return f"{user.real_name}（{user.username}）"


def _leader_redirect(origin):
    endpoint = origin if origin in LEADER_RETURN_ENDPOINTS else "admin.admin_home"
    return redirect(url_for(endpoint))


@bp.route("/admin/dept-leaders", methods=["GET"])
@login_required
@dept_leader_required
def dept_leaders_page():
    """部门负责人页已下线（2026-12-16 客户决策）。

    「部门负责人」与「部门经理」角色统一：部门的负责人即其部门经理角色
    成员，由「系统设置 → 角色管理」指定（账号编辑可变更角色，形成
    员工 → 部门经理的提升通道）。旧链接统一跳转部门管理页；
    ``depts.leader_id`` 历史字段与 set_dept_leader 路由保留（AGENTS §5，
    存量数据兼容），不再作为判定口径，也不在页面暴露指派入口。
    """
    return redirect(url_for("admin.departments_page"))


@bp.route("/admin/depts/<int:did>/leader", methods=["POST"])
@login_required
@dept_leader_required
def set_dept_leader(did):
    """设置/清空部门负责人（仅总经理与超管，服务端强制 + op_logs 留痕）。

    - **一个部门一个负责人**：写 ``depts.leader_id`` 单值列，不新增关联表；
      「同一个负责人管多个部门」是允许的（唯一索引会拦住它，所以我们用单值列 +
      普通索引，见 0011 的说明）。
    - 空值 = 撤销指派（``leader_id = NULL``），不猜默认负责人。
    - 候选必须是**启用**账号；冻结/停用/已删账号一律拒绝（fail-closed）。
    """
    origin = (request.form.get("origin") or "").strip()
    dept = db.session.get(Dept, did)
    if dept is None:
        abort(404)

    raw = (request.form.get("leader_id") or "").strip()
    if raw in ("", "0", "none", "null", "None"):
        new_id = None
    elif raw.isdigit():
        new_id = int(raw)
    else:
        flash("负责人参数不合法", "error")
        return _leader_redirect(origin)

    if new_id is not None:
        leader = db.session.get(User, new_id)
        if leader is None or (leader.status or "") != USER_STATUS_ACTIVE:
            flash("负责人必须是启用状态的账号（冻结/停用账号不能担任）", "error")
            return _leader_redirect(origin)

    old_id = dept.leader_id
    if old_id == new_id:
        flash(f"部门「{dept.name}」负责人未变化", "success")
        return _leader_redirect(origin)

    from services import dept_leader_service as leader_svc
    old_leader = db.session.get(User, old_id) if old_id is not None else None
    role_change = ""
    if new_id is not None:
        leader = db.session.get(User, new_id)
        if old_leader is not None and old_leader.id != leader.id and old_leader.dept_id == dept.id:
            if leader_svc.demote_dept_manager(old_leader):
                role_change += f"；{old_leader.real_name} 角色同步为员工"
        if leader.dept_id is None:
            leader.dept_id = dept.id
        if leader_svc.promote_to_manager(leader):
            role_change += f"；{leader.real_name} 角色同步为部门经理"
        dept.leader_id = new_id
    else:
        if old_leader is not None and old_leader.dept_id == dept.id:
            if leader_svc.demote_dept_manager(old_leader):
                role_change += f"；{old_leader.real_name} 角色同步为员工"
        dept.leader_id = None

    write_log(
        LEADER_LOG_ACTION, "部门", dept.name,
        f"负责人：{_leader_label(old_id)} → {_leader_label(new_id)}"
        "（一个部门一个负责人）" + role_change,
    )
    db.session.commit()
    flash(f"部门「{dept.name}」负责人已设为 {_leader_label(new_id)}", "success")
    return _leader_redirect(origin)


# ---------------------------------------------------------------- 权限与授权

@bp.route("/admin/permissions", methods=["POST"])
@login_required
@admin_required
def save_permissions():
    """保存权限矩阵（可同时保存各部门类型）。

    硬约束：编辑必须建立在可查看之上——某模块 view 未勾选时，edit 一律落库为 False，
    不依赖前端联动（表单可以被绕过）。
    """
    changed = 0
    type_changed = 0
    for dept in Dept.query.all():
        new_type = request.form.get(f"dept_type_{dept.id}")
        if new_type and dept_perms.normalize_type(new_type) != dept.dept_type:
            dept.dept_type = dept_perms.normalize_type(new_type)
            type_changed += 1
        for module in MODULE_KEYS:
            allowed_view = f"perm_{dept.id}_{module}_view" in request.form
            for action in ACTION_KEYS:
                key = f"perm_{dept.id}_{module}_{action}"
                allowed = key in request.form
                if action != "view" and not allowed_view:
                    allowed = False
                p = Permission.query.filter_by(
                    dept_id=dept.id, module=module, action=action
                ).first()
                if p is None:
                    p = Permission(dept_id=dept.id, module=module, action=action)
                    db.session.add(p)
                if p.allowed != allowed:
                    p.allowed = allowed
                    changed += 1
    detail = f"变更 {changed} 项（按部门）"
    if type_changed:
        detail += f"，部门类型调整 {type_changed} 个"
    write_log("保存权限", "权限矩阵", None, detail)
    db.session.commit()
    flash(f"权限已保存，{detail}", "success")
    return redirect(url_for("admin.permissions_page"))


@bp.route("/admin/permissions/apply-template", methods=["POST"])
@login_required
@admin_required
def apply_permission_templates():
    """按各部门当前类型重设权限（覆盖式），用于钉钉灌完部门后一次性对齐。

    提交了 dept_id 就只处理这些部门；一个都没提交视为「全部部门」，
    供权限页底部的「按类型套用并立即保存」使用。套用即落库。
    """
    ids = [int(v) for v in request.form.getlist("dept_id") if str(v).isdigit()]
    query = Dept.query
    if ids:
        query = query.filter(Dept.id.in_(ids))
    depts = query.order_by(Dept.sort).all()
    if not depts:
        flash("没有可套用的部门", "error")
        return redirect(url_for("admin.permissions_page"))
    changed = 0
    applied = []
    for dept in depts:
        tpl = dept_perms.template(dept.dept_type)
        for module in MODULE_KEYS:
            for action in ACTION_KEYS:
                allowed = tpl[module][action]
                p = Permission.query.filter_by(
                    dept_id=dept.id, module=module, action=action
                ).first()
                if p is None:
                    p = Permission(dept_id=dept.id, module=module, action=action)
                    db.session.add(p)
                if p.allowed != allowed:
                    p.allowed = allowed
                    changed += 1
        applied.append(f"{dept.name}({dept_perms.type_label(dept.dept_type)})")
    write_log("套用权限模板", "权限矩阵", None,
              f"{'、'.join(applied)}：变更 {changed} 项")
    db.session.commit()
    flash(
        f"已按部门类型套用模板：{'、'.join(applied)}，变更 {changed} 项",
        "success",
    )
    return redirect(url_for("admin.permissions_page"))


# ---------------------------------------------------------------- 基础字典

@bp.route("/settings/dictionary")
@login_required
@master_data_admin_required
def dictionary_home():
    """基础字典独立二级页面：不放在部门与权限主页面里。"""
    return render_template(
        "dictionary.html",
        dict_items=DictItem.query.order_by(
            DictItem.category, DictItem.sort, DictItem.id
        ).all(),
        dict_categories=DICT_CATEGORIES,
        active_tab="dictionary",
        title="字典维护",
    )


@bp.route("/admin/dicts", methods=["POST"])
@login_required
@master_data_admin_required
def create_dict_item():
    category = (request.form.get("category") or "").strip()
    label = (request.form.get("label") or "").strip()
    value = (request.form.get("value") or "").strip() or label
    if category not in DICT_CATEGORIES or not label:
        flash("字典分类与显示名称必填", "error")
        return redirect(url_for("admin.dictionary_home"))
    if DictItem.query.filter_by(category=category, value=value).first():
        flash("该选项值已存在", "error")
        return redirect(url_for("admin.dictionary_home"))
    item = DictItem(
        category=category, label=label, value=value,
        sort=request.form.get("sort", type=int) or 0,
    )
    db.session.add(item)
    write_log("新增字典项", "基础字典", category, f"{label} / {value}")
    db.session.commit()
    flash(f"字典项「{label}」已新增，相关下拉即时生效", "success")
    return redirect(url_for("admin.dictionary_home"))


@bp.route("/admin/dicts/<int:did>/edit", methods=["POST"])
@login_required
@master_data_admin_required
def edit_dict_item(did):
    item = db.session.get(DictItem, did)
    if not item:
        abort(404)
    label = (request.form.get("label") or "").strip()
    if not label:
        flash("显示名称必填", "error")
        return redirect(url_for("admin.dictionary_home"))
    old = item.label
    item.label = label
    item.sort = request.form.get("sort", type=int) or item.sort
    write_log("编辑字典项", "基础字典", item.category, f"{old} → {label}")
    db.session.commit()
    flash("字典项已更新", "success")
    return redirect(url_for("admin.dictionary_home"))


@bp.route("/admin/dicts/<int:did>/toggle", methods=["POST"])
@login_required
@master_data_admin_required
def toggle_dict_item(did):
    item = db.session.get(DictItem, did)
    if not item:
        abort(404)
    item.status = "停用" if item.status == "启用" else "启用"
    write_log("切换字典项状态", "基础字典", item.label, item.status)
    db.session.commit()
    return redirect(url_for("admin.dictionary_home"))


@bp.route("/admin/dicts/<int:did>/delete", methods=["POST"])
@login_required
@master_data_admin_required
def delete_dict_item(did):
    item = db.session.get(DictItem, did)
    if not item:
        abort(404)
    label = item.label
    db.session.delete(item)
    write_log("删除字典项", "基础字典", item.category, label)
    db.session.commit()
    flash(f"字典项「{label}」已删除；已使用该值的历史记录仍可正常查看", "success")
    return redirect(url_for("admin.dictionary_home"))

# ================================================================ 角色管理与权限审计
# （GoodJob 式权限管理板块，2026-12-16 重做：权限唯一配置点 = 角色绑定）

from services import role_permission_service as rp_svc  # noqa: E402
from config import ACTION_KEYS, MODULE_KEYS, MODULE_LABELS  # noqa: E402

#: 权限审计关注的动作闭集：角色绑定发布/模块开关/授权点授予撤销/矩阵旧动作。
PERMISSION_LOG_ACTIONS = (
    "发布权限", "开通界面模块", "关闭界面模块", "调整角色权限",
    "新增角色", "删除角色", "分配角色",
    "授予授权点", "撤销授权点", "保存权限", "套用权限模板",
)


@bp.route("/admin/roles")
@login_required
@admin_required
def roles_page():
    """角色管理：左列角色（成员数/权限数/系统预设标记），右侧权限明细与发布。"""
    rid = request.args.get("role_id", type=int)
    overview = rp_svc.role_overview()
    selected = next((o for o in overview if o["role"].id == rid),
                    overview[0] if overview else None)
    selected_bindings = rp_svc.bindings(selected["role"].id) if selected else {}
    return render_template(
        "admin_roles.html",
        overview=overview,
        selected=selected,
        selected_bindings=selected_bindings,
        modules=MODULE_KEYS,
        actions=ACTION_KEYS,
        module_labels=MODULE_LABELS,
        action_labels={"view": "查看", "edit": "编辑"},
    )


@bp.route("/admin/roles/create", methods=["GET", "POST"])
@login_required
@admin_required
def roles_create():
    """新增角色（可复制现有角色绑定）。"""
    # 兼容旧页面/书签的 GET：不再抛 405，回到角色管理并直接展开新增表单。
    if request.method == "GET":
        return redirect(url_for("admin.roles_page", new=1))
    try:
        role = rp_svc.create_role(
            request.form.get("name"), request.form.get("remark"),
            copy_from_id=request.form.get("copy_from", type=int),
            actor=current_user)
        db.session.commit()
        flash(f"角色「{role.name}」已创建，请在权限明细中配置后发布", "success")
        return redirect(url_for("admin.roles_page", role_id=role.id))
    except rp_svc.RolePermissionError as exc:
        db.session.rollback()
        flash(exc.message, "error")
        return redirect(url_for("admin.roles_page"))


@bp.route("/admin/roles/<int:rid>/copy", methods=["POST"])
@login_required
@admin_required
def roles_copy(rid):
    """复制角色（GoodJob：复制后可自由调整，绕开预设角色保护基线）。"""
    src_role = db.session.get(Role, rid)
    if src_role is None:
        abort(404)
    new_name = (request.form.get("name") or "").strip() or f"{src_role.name}-副本"
    try:
        role = rp_svc.create_role(new_name, request.form.get("remark", ""),
                                  copy_from_id=rid, actor=current_user)
        db.session.commit()
        flash(f"已复制为「{role.name}」，可自由调整权限后发布", "success")
        return redirect(url_for("admin.roles_page", role_id=role.id))
    except rp_svc.RolePermissionError as exc:
        db.session.rollback()
        flash(exc.message, "error")
        return redirect(url_for("admin.roles_page", role_id=rid))


@bp.route("/admin/roles/<int:rid>/publish", methods=["POST"])
@login_required
@admin_required
def roles_publish(rid):
    """发布权限：全量替换该角色绑定（保护基线强制保留）。"""
    allowed = set()
    for module in MODULE_KEYS:
        for action in ACTION_KEYS:
            if request.form.get(f"perm_{module}_{action}") == "1":
                allowed.add((module, action))
    try:
        changed, locked = rp_svc.save_bindings(rid, allowed, actor=current_user)
        db.session.commit()
        role = db.session.get(Role, rid)
        if changed:
            flash(f"角色「{role.name}」权限已发布", "success")
        else:
            flash("权限未变化，无需发布", "info")
        if locked:
            flash(f"保护基线已保留：{'、'.join(sorted(f'{m}.{a}' for m, a in locked))}", "info")
    except rp_svc.RolePermissionError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    return redirect(url_for("admin.roles_page", role_id=rid))


@bp.route("/admin/roles/<int:rid>/delete", methods=["POST"])
@login_required
@admin_required
def roles_delete(rid):
    """删除自定义角色（预设角色/仍有成员的角色服务端拒绝）。"""
    try:
        name = rp_svc.delete_role(rid, actor=current_user)
        db.session.commit()
        flash(f"角色「{name}」已删除", "success")
    except rp_svc.RolePermissionError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    return redirect(url_for("admin.roles_page"))


@bp.route("/admin/permission-logs")
@login_required
@admin_required
def permission_logs_page():
    """权限审计：授权点与权限矩阵变更的专项流水（超管/部门管理员可见）。"""
    def _perm_action_filter(qobj):
        """审计动作闭集过滤：前缀动作（开通界面模块：xxx）与精确动作并存。"""
        from sqlalchemy import or_ as _or
        conds = [OpLog.action.in_(_A for _A in PERMISSION_LOG_ACTIONS)]
        conds += [OpLog.action.like(f"{a}%") for a in
                  ("开通界面模块", "关闭界面模块")]
        return qobj.filter(_or(*conds))

    q = _perm_action_filter(OpLog.query)
    action = (request.args.get("action") or "").strip()
    operator = (request.args.get("operator") or "").strip()
    if action:
        q = q.filter(OpLog.action.ilike(f"%{action}%"))
    if operator:
        q = q.filter(OpLog.operator.ilike(f"%{operator}%"))
    logs = q.order_by(OpLog.created_at.desc()).limit(300).all()
    operators = (
        db.session.query(OpLog.operator)
        .filter(OpLog.action.in_(PERMISSION_LOG_ACTIONS))
        .distinct().order_by(OpLog.operator).all()
    )
    return render_template(
        "admin_permission_logs.html",
        logs=logs,
        actions=PERMISSION_LOG_ACTIONS,
        cur_action=action,
        cur_operator=operator,
        operators=[o[0] for o in operators],
    )
