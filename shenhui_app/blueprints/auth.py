from datetime import datetime, timedelta

from flask import (
    Blueprint, flash, redirect, render_template, request, session, url_for,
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
    return render_template("login.html")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("workbench.index"))

    if request.method == "POST":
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
    return render_template("login.html")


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
