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
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from config import SUPER_ADMIN, disabled_modules
from decorators import is_super_admin
from extensions import db
from models import Dept, Role, User
from services import permission_grant_service as svc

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
    """授权点首页：个人、角色、部门三个入口与各自生效授权点数。"""
    super_required()
    users = User.query.order_by(User.dept_id, User.username).all()
    roles = Role.query.order_by(Role.id).all()
    depts = Dept.query.order_by(Dept.sort, Dept.id).all()
    role_users = dict(
        db.session.query(User.role_id, func.count(User.id))
        .filter(User.role_id.is_not(None))
        .group_by(User.role_id)
        .all()
    )
    return render_template(
        "admin_grants.html",
        users=users,
        counts=svc.effective_counts(),
        roles=roles,
        depts=depts,
        role_users=role_users,
        role_counts=svc.effective_subject_counts(svc.SUBJECT_ROLE),
        dept_counts=svc.effective_subject_counts(svc.SUBJECT_DEPT),
        total_codes=len(svc.known_codes()),
    )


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
    """单个账号的个人层授权点。"""
    return _render_subject_detail(svc.SUBJECT_USER, uid)


@bp.route("/admin/grants/role/<int:rid>")
@bp.route("/admin/grants/roles/<int:rid>")
@login_required
def role_detail(rid):
    """单个角色的授权点层。"""
    return _render_subject_detail(svc.SUBJECT_ROLE, rid)


@bp.route("/admin/grants/dept/<int:did>")
@bp.route("/admin/grants/depts/<int:did>")
@bp.route("/admin/grants/department/<int:did>")
@bp.route("/admin/grants/departments/<int:did>")
@login_required
def dept_detail(did):
    """单个部门的授权点层。"""
    return _render_subject_detail(svc.SUBJECT_DEPT, did)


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
# （GoodJob 式角色视角授权点控制台，2026-12-16 需求）
#
# 布局对齐 GoodJob「界面开通」：左列选择角色（成员数 + 授权点数），右侧按
# 模块分块展示每块「已开通 / 部分开通 / 未开通」，支持整模块一键开通/关闭、
# 单码微调。写入完全走 ``svc.grant_subject`` / ``svc.revoke_subject``（服务端
# 超管闸 + op_logs 审计）；判定走 ``has_grant``，**不改任何判定逻辑**。
# 模块底座可见性仍由部门权限矩阵（/admin/permissions）承载，两层互补。


def _interface_blocks(role_id: int) -> list[dict]:
    """角色 × 模块块视图：[{group, codes, total, on, state}]，保持闭集顺序。"""
    rows = svc.list_subject_grants(svc.SUBJECT_ROLE, role_id)
    row_by_code = {r["permission_code"]: r for r in rows}
    enabled = {r["permission_code"] for r in rows if r["effective"]}
    order: list[dict] = []
    for item in svc.catalog():
        block = next((b for b in order if b["group"] == item["group"]), None)
        if block is None:
            block = {"group": item["group"], "codes": [], "total": 0, "on": 0}
            order.append(block)
        row = row_by_code.get(item["code"])
        block["codes"].append({
            "code": item["code"],
            "label": item["label"],
            "enabled": item["code"] in enabled,
            "status": row["status"] if row else "",
            "expire_text": row["expire_text"] if row else "",
            "granted_by_name": row["granted_by_name"] if row else "",
        })
        block["total"] += 1
        if item["code"] in enabled:
            block["on"] += 1
    for block in order:
        if block["on"] == 0:
            block["state"] = "未开通"
        elif block["on"] == block["total"]:
            block["state"] = "已开通"
        else:
            block["state"] = "部分开通"
    return order


@bp.route("/admin/interface")
@login_required
def interface_page():
    """界面开通首页：左列角色选择，右侧模块块与单码明细。"""
    super_required()
    roles = Role.query.order_by(Role.id).all()
    role_id = request.args.get("role_id", type=int)
    selected = next((r for r in roles if r.id == role_id),
                    roles[0] if roles else None)
    role_users = dict(
        db.session.query(User.role_id, func.count(User.id))
        .filter(User.role_id.is_not(None))
        .group_by(User.role_id)
        .all()
    )
    role_counts = svc.effective_subject_counts(svc.SUBJECT_ROLE)
    blocks = _interface_blocks(selected.id) if selected else []
    return render_template(
        "admin_interface.html",
        roles=roles,
        selected=selected,
        blocks=blocks,
        role_users=role_users,
        role_counts=role_counts,
    )


def _interface_redirect(rid: int):
    return redirect(url_for("grants.interface_page", role_id=rid))


@bp.route("/admin/interface/role/<int:rid>/module", methods=["POST"])
@login_required
def interface_module_toggle(rid):
    """整模块一键开通 / 关闭：只对状态有变化的编码写入，幂等且不刷审计。"""
    super_required()
    group = (request.form.get("group") or "").strip()
    on = request.form.get("on") == "1"
    codes = [i["code"] for i in svc.catalog() if i["group"] == group]
    if not codes:
        abort(404)
    verb = "开通" if on else "关闭"
    current = {
        r["permission_code"]: r
        for r in svc.list_subject_grants(svc.SUBJECT_ROLE, rid)
    }
    done, failed = 0, []
    for code in codes:
        row = current.get(code)
        is_on = bool(row and row["effective"])
        if on and is_on:
            continue
        if not on and not is_on:
            if row is None:
                continue  # 从未持有过，撤销是幂等空操作
        try:
            if on:
                svc.grant_subject(svc.SUBJECT_ROLE, rid, code, actor=current_user)
            else:
                svc.revoke_subject(svc.SUBJECT_ROLE, rid, code, actor=current_user)
            done += 1
        except svc.GrantError as exc:
            failed.append(f"{code}：{exc.message}")
    if failed:
        flash(f"「{group}」部分编码未{verb}：{'；'.join(failed)}", "error")
    elif done == 0:
        flash(f"「{group}」已是目标状态，无需变更", "info")
    else:
        flash(f"「{group}」模块已{verb} {done} 项授权点", "success")
    return _interface_redirect(rid)


@bp.route("/admin/interface/role/<int:rid>/code", methods=["POST"])
@login_required
def interface_code_toggle(rid):
    """单码微调：与授权点下发的授予/撤销同一服务端写入路径。"""
    super_required()
    code = (request.form.get("permission_code") or "").strip()
    on = request.form.get("on") == "1"
    if svc.is_valid_code(code) is False:
        abort(404)
    try:
        if on:
            payload = svc.grant_subject(svc.SUBJECT_ROLE, rid, code, actor=current_user)
            flash(f"已开通「{payload['label']}」（{code}）", "success")
        else:
            payload = svc.revoke_subject(svc.SUBJECT_ROLE, rid, code, actor=current_user)
            if payload is None:
                flash(f"「{code}」本就未开通，无需关闭", "info")
            else:
                flash(f"已关闭「{payload['label']}」（{code}）", "success")
    except svc.GrantError as exc:
        flash(exc.message, "error")
    return _interface_redirect(rid)
