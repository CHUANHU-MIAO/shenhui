"""授权点下发表现层（PK-01 / 客户 A1 裁定 2026-12-08）。

超管在后台按个人、角色、部门三层勾选授权点、设有效期、撤销，并看到各层当前
台账与操作流水。最终员工权限按个人 > 角色 > 部门逐码解释。

分层（AGENTS §2.2）：
    * 本层只做参数解析、权限转发、响应组装；
    * "只有超管能下发"与"编码必须登记"等业务规则全在
      ``services/permission_grant_service.py``（服务端强制；界面隐藏按钮不算控制）。

接入方式：本蓝图需在 ``shenhui_app/app.py`` 的 create_app 里注册（见交付报告给的
两行 diff）。未注册时：本文件的所有路由不存在，``templates/admin.html`` 的入口
因为拿不到注入变量而自动隐藏，不会出现 url_for BuildError。
"""
from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from config import SUPER_ADMIN, disabled_modules, ACTION_KEYS, ACTION_LABELS, MODULE_KEYS
from decorators import is_super_admin
from extensions import db
from models import Dept, Role, User, UserRole
from services import permission_grant_service as svc
from services import role_permission_service as rp_svc

bp = Blueprint("grants", __name__)

#: 本页归属「部门与权限」模块（docs/交付范围-V1.3.md 表：dept → 账号初始化、
#: 授权点下发 §3.4）。关掉 dept 时直达 URL 返回 404，与其它模块口径一致。
PAGE_MODULE = "dept"


def super_required():
    """服务端角色闸门：非超管一律 403（不靠隐藏入口）。"""
    if not current_user.is_authenticated or not is_super_admin():
        abort(403)


@bp.before_request
def _hide_when_module_off():
    if PAGE_MODULE in disabled_modules():
        abort(404)


@bp.app_context_processor
def _nav():
    """给 admin.html 用的入口变量（app 级上下文处理器：admin 蓝图渲染的页面也能拿到）。

    只在**本蓝图已注册**时才会注入，因此 app.py 尚未接入时 admin.html 的
    ``{% if grants_nav_home %}`` 自动为假 —— 不会因为 url_for 找不到端点而 500。
    用 ``app_context_processor`` 而不是 ``context_processor``：后者的变量只对本蓝图
    自己渲染的模板可见，admin.html 是 admin 蓝图的视图渲染的。
    """
    return {
        "grants_nav_home": url_for("grants.grants_home"),
        "grants_user_url": lambda uid: url_for("grants.grant_detail", uid=uid),
        # 界面开通（base.html 导航用）：蓝图未注册时变量缺失 → 入口自动隐藏
        "grants_interface_url": url_for("grants.interface_page"),
    }


@bp.route("/admin/grants")
@bp.route("/admin/grants/roles")
@bp.route("/admin/grants/depts")
@bp.route("/admin/grants/department")
@bp.route("/admin/grants/departments")
@login_required
def grants_home():
    """成员授权（GoodJob 口径重做，2026-12-16）：给成员分配角色 + 个人临时授权点。

    - 角色的权限配置收敛到唯一的「角色管理」（role_permissions）；
    - 本页只做两件事：① 成员 ↔ 角色分配（多选，并集生效）；
      ② 个人临时授权点（原因 + 截止时间，PermissionGrant user 粒度）。
    - 旧三粒度管理视图下线：角色/部门详情路由重定向回本页。
    """
    super_required()
    roles = Role.query.order_by(Role.id).all()
    users = User.query.order_by(User.dept_id, User.username).all()
    now = datetime.now()
    assignments = {}
    for ur in UserRole.query.filter_by(enabled=True).all():
        assignments.setdefault(ur.user_id, []).append(ur)
    member_rows = []
    for u in users:
        rows = assignments.get(u.id, [])
        member_rows.append({
            "user": u,
            # 复审 P1-4：永久分配复选框只回显永久行（临时授权在临时表单展示）
            "role_ids": rp_svc.permanent_user_role_ids(u),
            # 2026-12-16 评审修复：过期临时授权不再展示为"生效中"
            "temp_rows": [
                r for r in rows
                if r.expires_at is not None and r.expires_at > now
            ],
        })
    return render_template(
        "admin_grants.html",
        member_rows=member_rows,
        roles=roles,
        preset_names=rp_svc.PRESET_ROLE_NAMES,
        highlight_uid=request.args.get("uid", type=int),
        user_counts=svc.effective_counts(),
        total_codes=len(svc.known_codes()),
    )


@bp.route("/admin/grants/<int:uid>/roles")
@login_required
def member_roles_page(uid):
    """成员角色授权抽屉：永久角色与临时授权分区填写，不再堆在表格行内。"""
    super_required()
    user = db.session.get(User, uid)
    if user is None:
        abort(404)
    roles = Role.query.order_by(Role.id).all()
    now = datetime.now()
    rows = UserRole.query.filter_by(user_id=uid, enabled=True).all()
    return render_template(
        "admin_member_roles.html",
        user=user,
        roles=roles,
        preset_names=rp_svc.PRESET_ROLE_NAMES,
        selected_role_ids=rp_svc.permanent_user_role_ids(user),
        # 管理身份（超管/总经理/部门经理）只能永久分配，临时授权只列业务角色。
        temp_roles=[
            r for r in roles if r.name not in rp_svc.PRIVILEGED_ROLE_NAMES
        ],
        temp_rows=[
            r for r in rows
            if r.expires_at is not None and r.expires_at > now
        ],
    )


@bp.route("/admin/grants/<int:uid>/assign", methods=["POST"])
@login_required
def assign_roles(uid):
    """保存成员的**永久**角色分配（复选框全集，全量替换）。"""
    super_required()
    user = db.session.get(User, uid)
    if user is None:
        abort(404)
    role_ids = request.form.getlist("role_ids", type=int)
    before, after = rp_svc.assign_roles(user, role_ids, actor=current_user)
    db.session.commit()
    if before == after:
        flash("角色分配未变化", "info")
    else:
        flash(f"成员「{user.real_name or user.username}」角色已更新", "success")
    return redirect(url_for("grants.grants_home", uid=uid))


@bp.route("/admin/grants/<int:uid>/assign-temp", methods=["POST"])
@login_required
def assign_temp_role(uid):
    """新增单个**临时**角色授权（原因+截止时间必填，不碰其他角色）。"""
    super_required()
    user = db.session.get(User, uid)
    if user is None:
        abort(404)
    rid = request.form.get("temp_role_id", type=int)
    expires_raw = (request.form.get("expires_at") or "").strip()
    expires_at = None
    if expires_raw:
        try:
            from datetime import datetime as _dt
            expires_at = _dt.fromisoformat(expires_raw.replace("T", " "))
        except ValueError:
            flash("截止时间格式不正确（示例：2026-12-31 18:00）", "error")
            return redirect(url_for("grants.grants_home", uid=uid))
    try:
        rp_svc.add_temp_role(
            user, rid, actor=current_user,
            reason=request.form.get("reason"), expires_at=expires_at)
        db.session.commit()
        flash(
            f"已临时授予「{db.session.get(Role, rid).name}」，到期自动失效",
            "success")
    except rp_svc.RolePermissionError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    return redirect(url_for("grants.grants_home", uid=uid))


def _subject_entity(subject_type, subject_id):
    model = {
        svc.SUBJECT_USER: User,
        svc.SUBJECT_ROLE: Role,
        svc.SUBJECT_DEPT: Dept,
    }[subject_type]
    entity = db.session.get(model, subject_id)
    if entity is None:
        abort(404)
    return entity


def _subject_detail_url(subject_type, subject_id):
    if subject_type == svc.SUBJECT_ROLE:
        return url_for("grants.role_detail", rid=subject_id)
    if subject_type == svc.SUBJECT_DEPT:
        return url_for("grants.dept_detail", did=subject_id)
    return url_for("grants.grant_detail", uid=subject_id)


def _render_subject_detail(subject_type, subject_id):
    """个人/角色/部门共用分层详情视图。"""
    super_required()
    subject = _subject_entity(subject_type, subject_id)
    rows = svc.list_subject_grants(subject_type, subject_id)
    if subject_type == svc.SUBJECT_USER:
        subject_name = subject.real_name
        subject_code = subject.username
        meta = " · ".join(filter(None, [
            subject.dept.name if subject.dept else "未分配部门",
            subject.role.name if subject.role else "未分配角色",
        ]))
        impact_text = "影响该账号"
    elif subject_type == svc.SUBJECT_ROLE:
        subject_name = subject.name
        subject_code = f"role:{subject.id}"
        member_count = User.query.filter_by(role_id=subject.id).count()
        meta = f"{member_count} 个账号使用此角色"
        impact_text = f"影响该角色下 {member_count} 个账号"
    else:
        subject_name = subject.name
        subject_code = f"dept:{subject.id}"
        member_count = User.query.filter_by(dept_id=subject.id).count()
        meta = subject.dept_type or "未标注部门类型"
        impact_text = f"影响该部门 {member_count} 个账号"

    detail_url = _subject_detail_url(subject_type, subject_id)
    return render_template(
        "admin_grant_detail.html",
        subject_type=subject_type,
        subject_kind_label=svc.SUBJECT_LABELS[subject_type],
        subject=subject,
        subject_name=subject_name,
        subject_code=subject_code,
        subject_meta=meta,
        impact_text=impact_text,
        rows=rows,
        catalog=svc.catalog(),
        effective={row["permission_code"] for row in rows if row["effective"]},
        expire_values={
            row["permission_code"]: row["expire_at"].strftime("%Y-%m-%d")
            for row in rows if row["expire_at"]
        },
        logs=svc.recent_subject_logs(subject_type, subject_id),
        super_role=SUPER_ADMIN,
        is_super_subject=(subject_type == svc.SUBJECT_USER
                          and subject.role
                          and subject.role.name == SUPER_ADMIN),
        save_action=detail_url + "/save",
        grant_action=detail_url + "/grant",
        revoke_action=detail_url + "/revoke",
    )


@bp.route("/admin/grants/<int:uid>")
@login_required
def grant_detail(uid):
    """单个账号的个人授权点（成员授权体系内的个人微调层，GoodJob 行内「权限」入口）。"""
    return _render_subject_detail(svc.SUBJECT_USER, uid)


@bp.route("/admin/grants/role/<int:rid>")
@bp.route("/admin/grants/roles/<int:rid>")
@login_required
def role_detail(rid):
    """旧角色授权点详情：角色权限配置已收敛到角色管理页。"""
    return redirect(url_for("admin.roles_page", role_id=rid))


@bp.route("/admin/grants/dept/<int:did>")
@bp.route("/admin/grants/depts/<int:did>")
@bp.route("/admin/grants/department/<int:did>")
@bp.route("/admin/grants/departments/<int:did>")
@login_required
def dept_detail(did):
    """旧部门授权点详情：部门粒度界面已下线（历史授权行仍生效，判定保留）。"""
    return redirect(url_for("grants.grants_home"))


def _grant_and_flash(subject_type, subject_id, code, expires_at, note):
    """授予单个授权点（路由与批量保存共用），返回 (成功?, 结果或错误消息)。"""
    try:
        result = svc.grant_subject(
            subject_type, subject_id, code,
            expires_at=expires_at, note=note, actor=current_user)
    except svc.GrantError as exc:
        return False, exc.message
    return True, result


def _save_subject(subject_type, subject_id):
    """勾选式保存：表单声明该主体该层的**最终授权集合**。

    * 勾选 → 授予（已生效的按表单里的有效期/备注幂等刷新）；
    * 未勾选但**当前启用** → 撤销（从未授予过的直接跳过，不留噪音日志）；
    * 说明：有效期留空 = 长期有效。表单里每一行都回填了现有有效期，
      因此"原样保存"不会意外清掉别人的到期时间。
    """
    super_required()
    _subject_entity(subject_type, subject_id)

    checked = set(request.form.getlist("permission_code"))
    granted = revoked = 0
    failures: list[str] = []
    for code in svc.known_codes():
        if code in checked:
            ok, payload = _grant_and_flash(
                subject_type, subject_id, code,
                request.form.get(f"expire_{code}"),
                request.form.get(f"note_{code}"),
            )
            if ok:
                granted += 1
            else:
                failures.append(f"{svc.label_of(code)}：{payload}")
        elif svc.has_enabled_subject_grant(subject_type, subject_id, code):
            try:
                svc.revoke_subject(
                    subject_type, subject_id, code,
                    note="在授权点页面取消勾选", actor=current_user)
            except svc.GrantError as exc:
                failures.append(f"{svc.label_of(code)}：{exc.message}")
            else:
                revoked += 1

    if failures:
        flash(
            f"已勾选 {granted} 项、撤销 {revoked} 项；未生效："
            + "；".join(failures),
            "error",
        )
    else:
        flash(f"已保存：勾选 {granted} 项、撤销 {revoked} 项", "success")
    return redirect(_subject_detail_url(subject_type, subject_id))


@bp.route("/admin/grants/<int:uid>/save", methods=["POST"])
@login_required
def save_grants(uid):
    """保存账号个人层授权点。"""
    return _save_subject(svc.SUBJECT_USER, uid)


@bp.route("/admin/grants/role/<int:rid>/save", methods=["POST"])
@bp.route("/admin/grants/roles/<int:rid>/save", methods=["POST"])
@login_required
def save_role_grants(rid):
    """保存角色授权点层。"""
    return _save_subject(svc.SUBJECT_ROLE, rid)


@bp.route("/admin/grants/dept/<int:did>/save", methods=["POST"])
@bp.route("/admin/grants/depts/<int:did>/save", methods=["POST"])
@bp.route("/admin/grants/department/<int:did>/save", methods=["POST"])
@bp.route("/admin/grants/departments/<int:did>/save", methods=["POST"])
@login_required
def save_dept_grants(did):
    """保存部门授权点层。"""
    return _save_subject(svc.SUBJECT_DEPT, did)


def _grant_code(subject_type, subject_id):
    """授予 / 续期单个授权点（单行表单，语义最直白的一条写入路径）。"""
    super_required()
    code = (request.form.get("permission_code") or "").strip()
    ok, payload = _grant_and_flash(
        subject_type, subject_id, code,
        request.form.get("expires_at"), request.form.get("note"))
    if ok:
        flash(
            f"已授予「{payload['label']}」（{payload['permission_code']}）："
            f"{payload['expire_text']}",
            "success",
        )
    else:
        flash(payload, "error")
    return redirect(_subject_detail_url(subject_type, subject_id))


@bp.route("/admin/grants/<int:uid>/grant", methods=["POST"])
@login_required
def grant_code(uid):
    """授予账号个人授权点。"""
    return _grant_code(svc.SUBJECT_USER, uid)


@bp.route("/admin/grants/role/<int:rid>/grant", methods=["POST"])
@bp.route("/admin/grants/roles/<int:rid>/grant", methods=["POST"])
@login_required
def grant_role_code(rid):
    """授予角色授权点。"""
    return _grant_code(svc.SUBJECT_ROLE, rid)


@bp.route("/admin/grants/dept/<int:did>/grant", methods=["POST"])
@bp.route("/admin/grants/depts/<int:did>/grant", methods=["POST"])
@bp.route("/admin/grants/department/<int:did>/grant", methods=["POST"])
@bp.route("/admin/grants/departments/<int:did>/grant", methods=["POST"])
@login_required
def grant_dept_code(did):
    """授予部门授权点。"""
    return _grant_code(svc.SUBJECT_DEPT, did)


def _revoke_code(subject_type, subject_id):
    """撤销单个授权点（软撤销：保留行与历史，可再次授予）。"""
    super_required()
    code = (request.form.get("permission_code") or "").strip()
    try:
        result = svc.revoke_subject(
            subject_type, subject_id, code,
            note=request.form.get("note"), actor=current_user)
    except svc.GrantError as exc:
        flash(exc.message, "error")
    else:
        if result is None:
            flash(f"该主体未持有「{svc.label_of(code)}」，未做变更", "error")
        else:
            flash(f"已撤销「{result['label']}」（{result['permission_code']}）", "success")
    return redirect(_subject_detail_url(subject_type, subject_id))


@bp.route("/admin/grants/<int:uid>/revoke", methods=["POST"])
@login_required
def revoke_code(uid):
    """撤销账号个人授权点。"""
    return _revoke_code(svc.SUBJECT_USER, uid)


@bp.route("/admin/grants/role/<int:rid>/revoke", methods=["POST"])
@bp.route("/admin/grants/roles/<int:rid>/revoke", methods=["POST"])
@login_required
def revoke_role_code(rid):
    """撤销角色授权点。"""
    return _revoke_code(svc.SUBJECT_ROLE, rid)


@bp.route("/admin/grants/dept/<int:did>/revoke", methods=["POST"])
@bp.route("/admin/grants/depts/<int:did>/revoke", methods=["POST"])
@bp.route("/admin/grants/department/<int:did>/revoke", methods=["POST"])
@bp.route("/admin/grants/departments/<int:did>/revoke", methods=["POST"])
@login_required
def revoke_dept_code(did):
    """撤销部门授权点。"""
    return _revoke_code(svc.SUBJECT_DEPT, did)


# ================================================================ 界面开通
# （GoodJob 式「界面开通」，2026-12-16 重做：数据源 = role_permissions 角色绑定）
#
# 布局对齐 GoodJob：左列角色（首字徽章 + 成员数 · 权限数 · 系统预设/可自定义 +
# 模块数徽章），右侧模块卡片网格（已开通/部分开通/未开通 徽章 + 图例 +
# 菜单可见性 + 单格微调 + 保护基线锁定说明）。写入全部走
# ``role_permission_service``（服务端超管闸 + op_logs 审计）；判定走
# ``User.has_permission`` 的角色口径，部门矩阵已退役为回退口径。


@bp.route("/admin/interface")
@login_required
def interface_page():
    """旧「界面开通」入口下线：与角色管理写同一批角色绑定，统一收口到角色管理。"""
    super_required()
    rid = request.args.get("role_id", type=int)
    if rid:
        return redirect(url_for("admin.roles_page", role_id=rid))
    return redirect(url_for("admin.roles_page"))


def _interface_redirect(rid: int):
    """旧模块开关接口保留兼容，提交后统一回到唯一配置点「角色管理」。"""
    return redirect(url_for("admin.roles_page", role_id=rid))


@bp.route("/admin/interface/role/<int:rid>/module", methods=["POST"])
@login_required
def interface_module_toggle(rid):
    """整模块一键开通 / 关闭（幂等，只写状态增量；保护基线服务端拦截）。"""
    super_required()
    module = (request.form.get("module") or "").strip()
    on = request.form.get("on") == "1"
    if module not in MODULE_KEYS:
        abort(404)
    try:
        changed = rp_svc.toggle_module(
            rid, module, on=on, actor=current_user)
        db.session.commit()
        if changed:
            flash(f"模块「{module}」已{'开通' if on else '关闭'}", "success")
        else:
            flash("模块已是目标状态，无需变更", "info")
    except rp_svc.RolePermissionError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    return _interface_redirect(rid)


@bp.route("/admin/interface/role/<int:rid>/perm", methods=["POST"])
@login_required
def interface_perm_toggle(rid):
    """单格微调（module.action 开/关），与发布权限同一写入路径。"""
    super_required()
    module = (request.form.get("module") or "").strip()
    action = (request.form.get("action") or "").strip()
    on = request.form.get("on") == "1"
    if module not in MODULE_KEYS or action not in ACTION_KEYS:
        abort(404)
    try:
        changed = rp_svc.perm_toggle(
            rid, module, action, on=on, actor=current_user)
        db.session.commit()
        if changed:
            flash(f"已{'开通' if on else '关闭'} {module}.{action}", "success")
        else:
            flash("权限未变化", "info")
    except rp_svc.RolePermissionError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    return _interface_redirect(rid)
