"""授权点下发表现层（D96 / 客户 A1 裁定 2026-12-08）。

超管在后台给指定账号**勾选授权点、设有效期、撤销**，并看到该账号当前生效的
授权点与该账号的授权操作流水。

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

from config import SUPER_ADMIN, disabled_modules
from decorators import is_super_admin
from extensions import db
from models import User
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
    }


@bp.route("/admin/grants")
@login_required
def grants_home():
    """授权点下发首页：全部账号 + 各自生效授权点数。"""
    super_required()
    users = User.query.order_by(User.dept_id, User.username).all()
    return render_template(
        "admin_grants.html",
        users=users,
        counts=svc.effective_counts(),
        total_codes=len(svc.known_codes()),
    )


@bp.route("/admin/grants/<int:uid>")
@login_required
def grant_detail(uid):
    """单个账号的授权点：当前生效清单 + 勾选下发 + 撤销 + 操作流水。"""
    super_required()
    user = db.session.get(User, uid)
    if user is None:
        abort(404)
    rows = svc.list_grants(uid)
    return render_template(
        "admin_grant_detail.html",
        user=user,
        rows=rows,
        catalog=svc.catalog(),
        effective={row["permission_code"] for row in rows if row["effective"]},
        expire_values={
            row["permission_code"]: row["expire_at"].strftime("%Y-%m-%d")
            for row in rows if row["expire_at"]
        },
        logs=svc.recent_logs(uid),
        super_role=SUPER_ADMIN,
    )


def _grant_and_flash(uid, code, expires_at, note):
    """授予单个授权点（路由与批量保存共用），返回 (成功?, 结果或错误消息)。"""
    try:
        result = svc.grant(uid, code, expires_at=expires_at, note=note,
                           actor=current_user)
    except svc.ValidationError as exc:
        return False, exc.message
    return True, result


@bp.route("/admin/grants/<int:uid>/save", methods=["POST"])
@login_required
def save_grants(uid):
    """勾选式保存：表单声明该账号的**最终授权集合**。

    * 勾选 → 授予（已生效的按表单里的有效期/备注幂等刷新）；
    * 未勾选但**当前启用** → 撤销（从未授予过的直接跳过，不留噪音日志）；
    * 说明：有效期留空 = 长期有效。表单里每一行都回填了现有有效期，
      因此"原样保存"不会意外清掉别人的到期时间。
    """
    super_required()
    user = db.session.get(User, uid)
    if user is None:
        abort(404)

    checked = set(request.form.getlist("permission_code"))
    granted = revoked = 0
    failures: list[str] = []
    for code in svc.known_codes():
        if code in checked:
            ok, payload = _grant_and_flash(
                uid, code,
                request.form.get(f"expire_{code}"),
                request.form.get(f"note_{code}"),
            )
            if ok:
                granted += 1
            else:
                failures.append(f"{svc.label_of(code)}：{payload}")
        elif svc.has_enabled_grant(uid, code):
            try:
                svc.revoke(uid, code, note="在授权点页面取消勾选", actor=current_user)
            except svc.ValidationError as exc:
                failures.append(f"{svc.label_of(code)}：{exc.message}")
            else:
                revoked += 1

    if failures:
        flash(f"已勾选 {granted} 项、撤销 {revoked} 项；未生效：" + "；".join(failures),
              "error")
    else:
        flash(f"已保存：勾选 {granted} 项、撤销 {revoked} 项", "success")
    return redirect(url_for("grants.grant_detail", uid=uid))


@bp.route("/admin/grants/<int:uid>/grant", methods=["POST"])
@login_required
def grant_code(uid):
    """授予 / 续期单个授权点（单行表单，语义最直白的一条写入路径）。"""
    super_required()
    code = (request.form.get("permission_code") or "").strip()
    ok, payload = _grant_and_flash(
        uid, code, request.form.get("expires_at"), request.form.get("note"))
    if ok:
        flash(
            f"已授予「{payload['label']}」（{payload['permission_code']}）："
            f"{payload['expire_text']}",
            "success",
        )
    else:
        flash(payload, "error")
    return redirect(url_for("grants.grant_detail", uid=uid))


@bp.route("/admin/grants/<int:uid>/revoke", methods=["POST"])
@login_required
def revoke_code(uid):
    """撤销单个授权点（软撤销：保留行与历史，可再次授予）。"""
    super_required()
    code = (request.form.get("permission_code") or "").strip()
    try:
        result = svc.revoke(uid, code, note=request.form.get("note"),
                            actor=current_user)
    except svc.ValidationError as exc:
        flash(exc.message, "error")
    else:
        if result is None:
            flash(f"该账号未持有「{svc.label_of(code)}」，未做变更", "error")
        else:
            flash(f"已撤销「{result['label']}」（{result['permission_code']}）", "success")
    return redirect(url_for("grants.grant_detail", uid=uid))
