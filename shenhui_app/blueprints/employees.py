"""M3 员工档案表现层：档案、离职交接。"""
import json
from datetime import date

from flask import (Blueprint, abort, flash, redirect, render_template, request,
                   send_file, session, url_for)
from flask_login import current_user, login_required

from decorators import module_permission
from domain.context import GM, SUPER, role_of
from extensions import db
from models import Employee, Dept, ExportLog, User
from domain import people_ops as rules
from services import people_ops_service as svc
from utils.audit import write_log

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

bp = Blueprint("employees", __name__)


def _actor():
    return current_user.real_name or current_user.username


@bp.route("/employees")
@login_required
@module_permission("employee", "view")
def list_employees():
    # P2-05：服务端搜索（工号/姓名/岗位/部门/电话），分页兼容。
    filters = {k: request.args.get(k, "").strip() for k in svc.SEARCH_FIELDS}
    page = request.args.get("page", 1, type=int) or 1
    per_page = request.args.get("per_page", 20, type=int) or 20
    per_page = min(max(per_page, 1), 200)
    q = svc.filter_employees(filters)
    paging = q.paginate(page=page, per_page=per_page, error_out=False)
    prev_args = dict(filters)
    prev_args["page"] = paging.prev_num if paging.has_prev else 1
    next_args = dict(filters)
    next_args["page"] = paging.next_num if paging.has_next else 1
    return render_template(
        "employee_list.html",
        employees=paging.items,
        paging=paging,
        prev_args=prev_args,
        next_args=next_args,
        filters=filters,
        depts=_depts(),
        issued={v for u in User.query.all()
                for v in (u.username, u.employee_no) if v},
        checklist=rules.HANDOVER_CHECKLIST,
        _handover_visible=(
            current_user.has_permission("dept", "edit")
            or role_of(current_user) in (SUPER, GM)
        ),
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
        flash("离职交接已登记，员工名下客户/资料均保留", "success")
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


# ---------------------------------------------------------------------------
# P2-05：员工档案导出 / 批量导入
# ---------------------------------------------------------------------------

def _import_filters_from_args():
    return {k: request.args.get(k, "").strip() for k in svc.SEARCH_FIELDS}


@bp.route("/employees/export")
@login_required
@module_permission("employee", "view")
def export_employees():
    """按当前筛选导出全部（不受分页限制），遵守字段白名单并写 ExportLog。

    导出入口要求 employee:view 权限（由装饰器强制）；字段白名单来自
    ``svc.export_field_keys()``（设置可配，默认不含手机/邮箱/身份证号），
    筛选快照、字段范围、行数写入 ExportLog，并保留 op_logs 留痕。
    """
    if not current_user.has_permission("employee", "view"):
        abort(403)
    filters = _import_filters_from_args()
    rows = svc.filter_employees(filters).all()
    keys = svc.export_field_keys()
    stream = svc.export_xlsx(rows, keys=keys)
    db.session.add(ExportLog(
        user_id=current_user.id,
        module="employee",
        filter_snapshot=json.dumps(filters, ensure_ascii=False),
        field_scope=",".join(keys),
        row_count=len(rows),
    ))
    write_log("导出", "员工档案", "Excel",
              f"按筛选导出 {len(rows)} 条（字段 {len(keys)} 列）")
    db.session.commit()
    return send_file(
        stream, as_attachment=True,
        download_name=f"员工档案_{date.today():%Y%m%d}.xlsx",
        mimetype=XLSX_MIME,
    )


@bp.route("/employees/import/template")
@login_required
@module_permission("employee", "edit")
def import_template():
    """下载员工导入模板：表头与解析口径同源。"""
    return send_file(
        svc.template_xlsx(), as_attachment=True,
        download_name="员工导入模板.xlsx", mimetype=XLSX_MIME,
    )


@bp.route("/employees/import", methods=["GET", "POST"])
@login_required
@module_permission("employee", "edit")
def import_employees():
    """第一段：上传并逐行校验，只出预览不写库；错误明细逐行回显。"""
    if request.method == "GET":
        return render_template("employee_import.html", max_rows=svc.MAX_IMPORT_ROWS)

    file = request.files.get("file")
    if not file or not file.filename:
        flash("请选择要导入的文件", "error")
        return render_template("employee_import.html", max_rows=svc.MAX_IMPORT_ROWS)
    if not file.filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
        flash("只支持 .xlsx 与 .csv 文件", "error")
        return render_template("employee_import.html", max_rows=svc.MAX_IMPORT_ROWS)

    try:
        preview = svc.build_preview(file.read(), file.filename, current_user)
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("employee_import.html", max_rows=svc.MAX_IMPORT_ROWS)

    token = svc.save_preview(preview)
    session["employee_import_token"] = token
    return render_template(
        "employee_import.html",
        preview=preview,
        preview_rows=preview["items"][:50],
        token=token,
        max_rows=svc.MAX_IMPORT_ROWS,
    )


@bp.route("/employees/import/confirm", methods=["POST"])
@login_required
@module_permission("employee", "edit")
def confirm_import():
    """第二段：确认后整批事务写入；成功汇总与跳过明细回显。"""
    token = (request.form.get("token") or "").strip()
    if token != (session.get("employee_import_token") or ""):
        flash("预览已失效，请重新上传文件", "error")
        return redirect(url_for("employees.import_employees"))
    preview = svc.load_preview(token)
    if preview is None:
        flash("预览已失效，请重新上传文件", "error")
        return redirect(url_for("employees.import_employees"))

    try:
        ok, skipped, errors = svc.commit_preview(preview, _actor())
    except svc.ValidationError as exc:
        flash(str(exc), "error")
        return redirect(url_for("employees.import_employees"))
    svc.drop_preview(token)
    session.pop("employee_import_token", None)
    flash(f"导入完成：成功 {ok} 条，跳过 {skipped} 条", "success")
    return render_template("employee_import.html", ok=ok, skipped=skipped, errors=errors)
