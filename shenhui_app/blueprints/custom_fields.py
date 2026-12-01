"""自定义字段管理：在页面上增删改客户档案的扩展字段，不用改表结构。

权限跟客户编辑走（customer:edit）：谁能改客户档案，谁就能决定要收集哪些信息。
"""
from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import login_required

from decorators import module_permission
from domain.custom_field import FieldError, MAX_LIST_COLUMNS
from repositories import custom_field_repo as repo
from services import custom_field_service as svc

bp = Blueprint("custom_fields", __name__)


def _rows():
    fields = svc.definitions(svc.BIZ_CUSTOMER)
    return [{"field": f, "count": svc.value_count(f)} for f in fields]


@bp.route("/customers/fields")
@login_required
@module_permission("customer", "edit")
def list_fields():
    edit_id = request.args.get("edit", type=int)
    editing = None
    if edit_id:
        for row in _rows():
            if row["field"].id == edit_id:
                editing = row["field"]
                break
    _, type_labels = svc.field_types()
    return render_template(
        "custom_fields.html",
        rows=_rows(),
        editing=editing,
        type_labels=type_labels,
        max_list=MAX_LIST_COLUMNS,
    )


@bp.route("/customers/fields/new", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def create_field():
    try:
        svc.create_field(svc.BIZ_CUSTOMER, request.form)
        flash("字段已添加，客户表单与详情页立即可用", "success")
    except FieldError as e:
        flash(e.message, "error")
    return redirect(url_for("custom_fields.list_fields"))


@bp.route("/customers/fields/<int:fid>/edit", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def edit_field(fid):
    field = repo.get_field(fid, svc.BIZ_CUSTOMER)
    if field is None:
        flash("字段不存在", "error")
        return redirect(url_for("custom_fields.list_fields"))
    try:
        svc.update_field(field, request.form)
        flash("字段已更新，历史数据保持不变", "success")
    except FieldError as e:
        flash(e.message, "error")
        return redirect(url_for("custom_fields.list_fields", edit=fid))
    return redirect(url_for("custom_fields.list_fields"))


@bp.route("/customers/fields/<int:fid>/toggle", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def toggle_field(fid):
    field = repo.get_field(fid, svc.BIZ_CUSTOMER)
    if field is None:
        flash("字段不存在", "error")
        return redirect(url_for("custom_fields.list_fields"))
    svc.toggle_field(field)
    flash(f"字段已{'停用，历史数据保留，表单不再出现' if field.status == '停用' else '启用'}",
          "success")
    return redirect(url_for("custom_fields.list_fields"))


@bp.route("/customers/fields/<int:fid>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_field(fid):
    field = repo.get_field(fid, svc.BIZ_CUSTOMER)
    if field is None:
        flash("字段不存在", "error")
        return redirect(url_for("custom_fields.list_fields"))
    n = svc.delete_field(field)
    flash(f"字段已删除{'，并清除 ' + str(n) + ' 条已填数据' if n else ''}", "success")
    return redirect(url_for("custom_fields.list_fields"))
