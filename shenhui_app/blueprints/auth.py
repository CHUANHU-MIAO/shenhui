from flask import (
    Blueprint, current_app, flash, redirect, render_template, request, url_for,
)
from flask_login import current_user, login_required, login_user, logout_user

from extensions import db
from models import User
from utils.audit import write_log

bp = Blueprint("auth", __name__)


@bp.route("/login", methods=["GET", "POST"])
def login():
    # 演示模式不看登录页：直接进工作台
    if current_app.config.get("NO_LOGIN"):
        return redirect(url_for("dashboard.index"))
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = User.query.filter_by(username=username).first()
        if user and user.status == "启用" and user.check_password(password):
            login_user(user)
            from flask import session

            session.permanent = True
            write_log("登录", "用户", user.id, f"{username} 登录成功")
            db.session.commit()
            if user.must_change_password:
                flash("首次登录或密码被重置，请先设置新密码", "error")
                return redirect(url_for("auth.change_password"))
            next_page = request.args.get("next")
            if next_page and next_page.startswith("/"):
                return redirect(next_page)
            return redirect(url_for("dashboard.index"))
        write_log("登录", "用户", username, "账号或密码错误", result="失败")
        db.session.commit()
        flash("账号或密码错误，或账号已停用", "error")
    return render_template("login.html")


@bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    # 演示模式没有账号体系，直接回工作台
    if current_app.config.get("NO_LOGIN"):
        return redirect(url_for("dashboard.index"))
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
            return redirect(url_for("dashboard.index"))
    return render_template("change_password.html", forced=forced)


@bp.route("/logout")
@login_required
def logout():
    # 演示副本支持退出并切换到其它部门账号，统一交给演示账号选择页
    if current_app.config.get("DEMO_MODE"):
        return redirect("/demo/logout")
    # 旧版免登录模式没有"退出"这件事，误点也直接回工作台
    if current_app.config.get("NO_LOGIN"):
        return redirect(url_for("dashboard.index"))
    write_log("退出", "用户", current_user.id, "退出登录")
    db.session.commit()
    logout_user()
    return redirect(url_for("auth.login"))
