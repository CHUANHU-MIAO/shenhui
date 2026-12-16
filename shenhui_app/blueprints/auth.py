from datetime import datetime, timedelta

from flask import (
    Blueprint, abort, flash, redirect, render_template, request, session, url_for,
)
from flask_login import current_user, login_required, login_user, logout_user

from config import LOGIN_LOCK_DURATION_MINUTES, LOGIN_MAX_FAILED_ATTEMPTS
from extensions import db
from models import User
from utils.audit import write_log

bp = Blueprint("auth", __name__)
LOGIN_FAILURE_MESSAGE = "账号或密码错误，或账号已停用"


def _login_failed(user, username, detail):
    """统一处理失败登录：保留通用提示并写一条失败审计。"""
    write_log(
        "登录",
        "用户",
        user.id if user is not None else username,
        detail,
        result="失败",
    )
    db.session.commit()
    flash(LOGIN_FAILURE_MESSAGE, "error")
    return render_template("login.html", dingtalk_ready=_dingtalk_oauth_ready_safe())


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("workbench.index"))
    # 钉钉扫码入口：设置页配齐 app_key/secret/公网回调域名才显示
    try:
        dt_ready, _values = _dingtalk_oauth_ready()
    except Exception:
        dt_ready = False

    if request.method == "POST":
        # IP 层限流（2026-12-16 基础设施补课）：同 IP 5 分钟 20 次尝试即拒绝；
        # 账号级连续失败锁定（R6-1）仍是主防线，这里是最前面的减速带。
        from utils.rate_limit import check_login_rate_limit, DEFAULT_LIMIT, DEFAULT_WINDOW
        if not check_login_rate_limit():
            flash(f"登录尝试过于频繁，请 {DEFAULT_WINDOW // 60} 分钟后再试"
                  f"（同 IP 限 {DEFAULT_LIMIT} 次）", "error")
            return render_template("login.html", dingtalk_ready=_dingtalk_oauth_ready_safe()), 429
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        # 行锁把同一账号的并发失败请求串行化，避免计数更新丢失。
        user = User.query.filter_by(username=username).with_for_update().first()
        now = datetime.now()
        if user and user.locked_until and user.locked_until > now:
            return _login_failed(user, username, "账号锁定期间尝试登录")
        if user and user.can_login and user.check_password(password):
            user.failed_login_count = 0
            user.locked_until = None
            login_user(user)
            session.permanent = True
            # R6-1/D72：把登录时刻的会话纪元写进会话，后续 load_user 逐请求比对；
            # 账号被停用/冻结/恢复（纪元自增）后，本 cookie 立刻失效。
            session["_session_epoch"] = int(user.session_epoch or 0)
            write_log("登录", "用户", user.id, f"{username} 登录成功")
            db.session.commit()
            if user.must_change_password:
                flash("首次登录或密码被重置，请先设置新密码", "error")
                return redirect(url_for("auth.change_password"))
            next_page = request.args.get("next")
            if next_page and next_page.startswith("/"):
                return redirect(next_page)
            return redirect(url_for("workbench.index"))
        if user and user.can_login:
            user.failed_login_count = int(user.failed_login_count or 0) + 1
            if user.failed_login_count >= LOGIN_MAX_FAILED_ATTEMPTS:
                user.locked_until = now + timedelta(
                    minutes=LOGIN_LOCK_DURATION_MINUTES
                )
                detail = (
                    f"密码错误；连续失败 {user.failed_login_count} 次，"
                    f"账号锁定至 {user.locked_until:%Y-%m-%d %H:%M:%S}"
                )
            else:
                detail = "账号或密码错误"
            return _login_failed(user, username, detail)
        return _login_failed(user, username, "账号停用或密码错误")
    return render_template("login.html", dingtalk_ready=_dingtalk_oauth_ready_safe())


@bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    forced = bool(current_user.must_change_password)
    if request.method == "POST":
        old = request.form.get("old_password") or ""
        new = request.form.get("new_password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not current_user.check_password(old):
            flash("原密码不正确", "error")
        elif len(new) < 6:
            flash("新密码至少 6 位", "error")
        elif new != confirm:
            flash("两次输入的新密码不一致", "error")
        else:
            current_user.set_password(new)
            current_user.must_change_password = False
            write_log("修改密码", "用户", current_user.id, "密码已更新")
            db.session.commit()
            flash("密码已修改，请使用新密码", "success")
            return redirect(url_for("workbench.index"))
    return render_template("change_password.html", forced=forced)


@bp.route("/logout")
@login_required
def logout():
    write_log("退出", "用户", current_user.id, "退出登录")
    db.session.commit()
    logout_user()
    return redirect(url_for("auth.login"))

# ---------------------------------------------------------------- 钉钉扫码登录（2026-12-16 基础设施补课）
# 配置开关式：设置页填 dingtalk_app_key/secret + dingtalk_redirect_host（公网域名）
# 后自动启用；未配置时入口隐藏、路由 404，不影响账号密码登录。
# 身份匹配：unionid → external_id_map(source=dingtalk, biz_type=employee, biz_id=user.id)
# ——由钉钉组织同步建档，未同步过的钉钉账号无法扫码进入（保守放行面）。


def _dingtalk_oauth_ready():
    from models import Setting
    need = ("dingtalk_app_key", "dingtalk_app_secret", "dingtalk_redirect_host")
    values = {
        k: (Setting.query.filter_by(key=k).first().value
            if Setting.query.filter_by(key=k).first() else "")
        for k in need
    }
    ready = all(values.values())
    return ready, values


def _dingtalk_oauth_ready_safe():
    """登录页用的安全探测：任何异常都按未配置处理。"""
    try:
        ready, _values = _dingtalk_oauth_ready()
        return ready
    except Exception:
        return False


@bp.route("/login/dingtalk")
def login_dingtalk_start():
    """跳钉钉扫码授权页（qrConnect）。"""
    import secrets
    from urllib.parse import quote

    ready, values = _dingtalk_oauth_ready()
    if not ready:
        abort(404)
    state = secrets.token_urlsafe(24)
    session["dt_oauth_state"] = state
    redirect_uri = (
        f"https://{values['dingtalk_redirect_host']}/login/dingtalk/callback")
    qrcode_url = (
        "https://login.dingtalk.com/oauth2/auth?"
        f"redirect_uri={quote(redirect_uri, safe='')}"
        "&response_type=code"
        f"&client_id={values['dingtalk_app_key']}"
        "&scope=openid"
        f"&state={state}"
        "&prompt=consent")
    return redirect(qrcode_url)


@bp.route("/login/dingtalk/callback")
def login_dingtalk_callback():
    """扫码回调：code 换 unionid → 身份映射 → 登录。"""
    from models import ExternalIdMap
    from services import dingtalk_client as dt

    ready, values = _dingtalk_oauth_ready()
    if not ready:
        abort(404)
    state = session.pop("dt_oauth_state", None)
    code = request.args.get("code", "")
    if not state or request.args.get("state") != state or not code:
        flash("扫码登录状态校验失败，请重试", "error")
        return redirect(url_for("auth.login"))
    try:
        unionid = dt.exchange_code_for_unionid(code, values)
    except Exception as exc:
        write_log("扫码登录", "用户", code[:8], f"钉钉换取身份失败：{exc}",
                  result="失败")
        db.session.commit()
        flash("钉钉扫码登录失败，请使用账号密码登录", "error")
        return redirect(url_for("auth.login"))
    mapping = ExternalIdMap.query.filter_by(
        source="dingtalk", external_id=str(unionid),
        biz_type="employee").first()
    user = db.session.get(User, mapping.biz_id) if mapping else None
    if user is None or not user.can_login:
        write_log("扫码登录", "用户", str(unionid),
                  "钉钉账号未绑定本系统用户或账号不可登录", result="失败")
        db.session.commit()
        flash("该钉钉账号尚未绑定系统账号，请联系管理员", "error")
        return redirect(url_for("auth.login"))
    login_user(user)
    session.permanent = True
    session["_session_epoch"] = int(user.session_epoch or 0)
    write_log("扫码登录", "用户", user.id, f"{user.username} 钉钉扫码登录成功")
    db.session.commit()
    return redirect(url_for("workbench.index"))

