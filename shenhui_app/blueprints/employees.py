"""M3 员工档案表现层：档案、离职交接。"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from decorators import module_permission
from extensions import db
from models import Employee, Dept, User
from domain import people_ops as rules
from services import people_ops_service as svc

bp = Blueprint("employees", __name__)


def _actor():
    return current_user.real_name or current_user.username


@bp.route("/employees")
@login_required
@module_permission("employee", "view")
def list_employees():
    return render_template(
        "employee_list.html",
        employees=svc.list_employees(request.args.get("status", "").strip()),
        issued={u.username for u in User.query.all()},
        checklist=rules.HANDOVER_CHECKLIST,
    )


@bp.route("/employees/new", methods=["GET", "POST"])
@login_required
@module_permission("employee", "edit")
def new_employee():
    if request.method == "GET":
        return render_template("employee_form.html", form={}, employee=None,
                               get=_get(None, {}),
                               default_no=svc.next_employee_no(), depts=_depts(),
                               statuses=rules.EMPLOYEE_STATUS,
                               handover_statuses=rules.HANDOVER_STATUS)
    data = svc.parse_employee(request.form)
    try:
        emp = svc.save_employee(data, _actor())
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_template("employee_form.html", form=data, employee=None,
                               get=_get(None, data),
                               default_no=data["employee_no"], depts=_depts(),
                               statuses=rules.EMPLOYEE_STATUS,
                               handover_statuses=rules.HANDOVER_STATUS)
    flash(f"员工 {emp.name} 已登记", "success")
    return redirect(url_for("employees.list_employees"))


@bp.route("/employees/<int:eid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("employee", "edit")
def edit_employee(eid):
    emp = db.session.get(Employee, eid) or abort(404)
    if request.method == "GET":
        return render_template("employee_form.html", form={}, employee=emp,
                               get=_get(emp, {}),
                               default_no=emp.employee_no, depts=_depts(),
                               statuses=rules.EMPLOYEE_STATUS,
                               handover_statuses=rules.HANDOVER_STATUS)
    data = svc.parse_employee(request.form)
    data["employee_no"] = emp.employee_no
    try:
        svc.save_employee(data, _actor(), employee=emp)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return redirect(url_for("employees.edit_employee", eid=eid))
    flash("已保存", "success")
    return redirect(url_for("employees.list_employees"))


@bp.route("/employees/<int:eid>/issue-account", methods=["POST"])
@login_required
@module_permission("employee", "edit")
def issue_account(eid):
    """从员工档案直接发放账号，工号即登录名，部门沿用档案登记值。"""
    emp = db.session.get(Employee, eid) or abort(404)
    try:
        user = svc.issue_account(emp, _actor())
    except svc.ValidationError as e:
        flash(e.message, "error")
    else:
        flash(f"账号 {user.username} 已发放：初始密码 123456，首次登录需修改密码", "success")
    return redirect(url_for("employees.list_employees"))


@bp.route("/employees/<int:eid>/handover", methods=["POST"])
@login_required
@module_permission("employee", "edit")
def handover(eid):
    emp = db.session.get(Employee, eid) or abort(404)
    try:
        svc.handover(emp, request.form.get("handover_to"),
                     request.form.get("handover_note"), _actor())
    except svc.ValidationError as e:
        flash(e.message, "error")
    else:
        flash("离职交接已登记，员工名下客户/合同/资料均保留", "success")
    return redirect(url_for("employees.list_employees"))


def _depts():
    return Dept.query.filter_by(status="启用").order_by(Dept.sort).all()


def _get(employee, data):
    """表单回显：优先提交数据，其次库里的值。"""
    def get(key, default=""):
        if data and key in data:
            return data[key]
        if employee is None:
            return default
        return getattr(employee, key, None) or default
    return get
