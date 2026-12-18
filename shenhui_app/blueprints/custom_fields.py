"""自定义字段管理：在页面上增删改客户档案的扩展字段，不用改表结构。

权限分两层（D47 + 2026-12-16 需求批次）：
- 查看定义：跟着模块的编辑权限走，普通业务人员只使用字段；
- 维护定义（新建 / 编辑 / 启停 / 删除）：系统管理员（超管）或持
  ``admin.master_data`` 授权点的授权管理员。定义是全局口径，改一次影响所有人的
  表单、台账列与导入模板，不能按部门各自为政。
"""
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from decorators import is_master_data_admin, module_permission
from domain import custom_field as field_rules
from domain.custom_field import FieldError, MAX_LIST_COLUMNS
from extensions import db
from models import ProductCategory
from repositories import custom_field_repo as repo
from services import custom_field_service as svc
from services import product_category_service as category_svc

bp = Blueprint("custom_fields", __name__)


def master_data_admin_required(fn):
    """字段定义维护入口：超管或 ``admin.master_data`` 授权管理员。

    列表页不加这道锁，普通员工仍可按模块编辑权限只读查看/使用字段。
    """

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not is_master_data_admin():
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


#: 每个业务对象的页面口径：路径、模块权限、返回入口、模板里用的 endpoint 名
BIZ_PAGES = {
    svc.BIZ_CUSTOMER: {
        "path": "/customers/fields",
        "module": "customer",
        "back": ("customers.list_customers", "返回客户档案"),
        "return_label": "客户档案",
        "hint": "加完立刻出现在客户登记表单与详情页，勾了「列表显示」的还会出现在客户台账里",
        "endpoints": ("custom_fields.list_fields", "custom_fields.create_field",
                      "custom_fields.edit_field", "custom_fields.toggle_field",
                      "custom_fields.delete_field"),
    },
    svc.BIZ_SUPPLIER: {
        "path": "/suppliers/fields",
        "module": "supplier",
        "back": ("suppliers.list_suppliers", "返回供应商列表"),
        "return_label": "供应商列表",
        "hint": "加完立刻出现在供应商登记表单与详情页（2026-12-16 供应商向客户对齐）",
        "endpoints": ("custom_fields.list_supplier_fields", "custom_fields.create_supplier_field",
                      "custom_fields.edit_supplier_field", "custom_fields.toggle_supplier_field",
                      "custom_fields.delete_supplier_field"),
    },
    svc.BIZ_SAMPLE: {
        "path": "/samples/fields",
        "module": "sample",
        "back": ("samples.list_samples", "返回样品快递台账"),
        "return_label": "样品快递台账",
        "hint": "加完立刻出现在样品快递的手工补录与单条扩展字段编辑页；与钉钉组件同名的文本/多行/数字/日期/单选/多选字段，会在同步审批时自动取值",
        "endpoints": ("custom_fields.list_sample_fields", "custom_fields.create_sample_field",
                      "custom_fields.edit_sample_field", "custom_fields.toggle_sample_field",
                      "custom_fields.delete_sample_field"),
    },
}


def _urls(biz):
    endpoints = BIZ_PAGES[biz]["endpoints"]
    return {
        "list": url_for(endpoints[0]),
        "create": url_for(endpoints[1]),
        "edit": endpoints[2],
        "toggle": endpoints[3],
        "delete": endpoints[4],
    }


def _render(biz):
    """管理页：左侧字段清单，右侧新增/编辑表单。"""
    page = BIZ_PAGES[biz]
    rows = [{"field": f, "count": svc.value_count(f)} for f in svc.definitions(biz)]
    edit_id = request.args.get("edit", type=int)
    editing = next((r["field"] for r in rows if r["field"].id == edit_id), None)
    _, type_labels = svc.field_types()
    return render_template(
        "custom_fields.html",
        biz=biz,
        biz_label=svc.label_of(biz),
        rows=rows,
        editing=editing,
        type_labels=type_labels,
        # P2-14：定义页按类型给说明，并据此显隐「选项/列名」输入框。
        type_hints=svc.type_hints(),
        # frozenset 不能过 tojson（Jinja JSON 序列化 500），统一转有序 list
        option_types=sorted(field_rules.OPTION_TYPES),
        file_types=sorted(field_rules.FILE_TYPES),
        # 样品快递页签用来标注每类字段是否参与「同名钉钉组件」单向同步
        dingtalk_sync_types=sorted(field_rules.DINGTALK_SYNC_TYPES),
        max_list=MAX_LIST_COLUMNS,
        urls=_urls(biz),
        back_url=url_for(page["back"][0]),
        back_label=page["back"][1],
        return_label=page["return_label"],
        hint=page["hint"],
        # 前端显隐只是观感：真正拦写在 admin_required 里（AGENTS §2.3）
        can_manage=is_master_data_admin(),
    )


def _create(biz):
    try:
        svc.create_field(biz, request.form)
        flash(f"字段已添加，{svc.label_of(biz)}表单与详情页立即可用", "success")
    except FieldError as e:
        flash(e.message, "error")
    return redirect(url_for(BIZ_PAGES[biz]["endpoints"][0]))


def _edit(biz, fid):
    list_url = url_for(BIZ_PAGES[biz]["endpoints"][0])
    field = repo.get_field(fid, biz)
    if field is None:
        flash("字段不存在", "error")
        return redirect(list_url)
    try:
        svc.update_field(field, request.form)
        flash("字段已更新，历史数据保持不变", "success")
    except FieldError as e:
        flash(e.message, "error")
        return redirect(url_for(BIZ_PAGES[biz]["endpoints"][0], edit=fid))
    return redirect(list_url)


def _toggle(biz, fid):
    list_url = url_for(BIZ_PAGES[biz]["endpoints"][0])
    field = repo.get_field(fid, biz)
    if field is None:
        flash("字段不存在", "error")
        return redirect(list_url)
    svc.toggle_field(field)
    flash(f"字段已{'停用，历史数据保留，表单不再出现' if field.status == '停用' else '启用'}",
          "success")
    return redirect(list_url)


def _delete(biz, fid):
    list_url = url_for(BIZ_PAGES[biz]["endpoints"][0])
    field = repo.get_field(fid, biz)
    if field is None:
        flash("字段不存在", "error")
        return redirect(list_url)
    n = svc.delete_field(field)
    flash(f"字段已删除{'，并清除 ' + str(n) + ' 条已填数据' if n else ''}", "success")
    return redirect(list_url)


# ---------------------------------------------------------------- 客户档案

@bp.route("/customers/fields")
@login_required
@module_permission("customer", "edit")
def list_fields():
    return _render(svc.BIZ_CUSTOMER)


@bp.route("/customers/fields/new", methods=["POST"])
@login_required
@master_data_admin_required
def create_field():
    return _create(svc.BIZ_CUSTOMER)


@bp.route("/customers/fields/<int:fid>/edit", methods=["POST"])
@login_required
@master_data_admin_required
def edit_field(fid):
    return _edit(svc.BIZ_CUSTOMER, fid)


@bp.route("/customers/fields/<int:fid>/toggle", methods=["POST"])
@login_required
@master_data_admin_required
def toggle_field(fid):
    return _toggle(svc.BIZ_CUSTOMER, fid)


@bp.route("/customers/fields/<int:fid>/delete", methods=["POST"])
@login_required
@master_data_admin_required
def delete_field(fid):
    return _delete(svc.BIZ_CUSTOMER, fid)


# -------------------------------------------------------------- 供应商自定义字段
# 2026-12-16 供应商模块向客户对齐：同构字段定义/值体系（biz_type=supplier）。
# 列表守卫与供应商模块一致（supplier.edit）；字段增删改仍仅超管。

@bp.route("/suppliers/fields")
@login_required
@module_permission("supplier", "edit")
def list_supplier_fields():
    return _render(svc.BIZ_SUPPLIER)


@bp.route("/suppliers/fields/new", methods=["POST"])
@login_required
@master_data_admin_required
def create_supplier_field():
    return _create(svc.BIZ_SUPPLIER)


@bp.route("/suppliers/fields/<int:fid>/edit", methods=["POST"])
@login_required
@master_data_admin_required
def edit_supplier_field(fid):
    return _edit(svc.BIZ_SUPPLIER, fid)


@bp.route("/suppliers/fields/<int:fid>/toggle", methods=["POST"])
@login_required
@master_data_admin_required
def toggle_supplier_field(fid):
    return _toggle(svc.BIZ_SUPPLIER, fid)


@bp.route("/suppliers/fields/<int:fid>/delete", methods=["POST"])
@login_required
@master_data_admin_required
def delete_supplier_field(fid):
    return _delete(svc.BIZ_SUPPLIER, fid)


# ------------------------------------------------------------ 样品快递自定义字段
# 2026-12-18：样品快递接入同一套字段定义/值体系（biz_type=sample）。
# 查看跟着样品模块的 edit 权限（与供应商页一致）；增删改仍仅超管/字段授权管理员。

@bp.route("/samples/fields")
@login_required
@module_permission("sample", "edit")
def list_sample_fields():
    return _render(svc.BIZ_SAMPLE)


@bp.route("/samples/fields/new", methods=["POST"])
@login_required
@master_data_admin_required
def create_sample_field():
    return _create(svc.BIZ_SAMPLE)


@bp.route("/samples/fields/<int:fid>/edit", methods=["POST"])
@login_required
@master_data_admin_required
def edit_sample_field(fid):
    return _edit(svc.BIZ_SAMPLE, fid)


@bp.route("/samples/fields/<int:fid>/toggle", methods=["POST"])
@login_required
@master_data_admin_required
def toggle_sample_field(fid):
    return _toggle(svc.BIZ_SAMPLE, fid)


@bp.route("/samples/fields/<int:fid>/delete", methods=["POST"])
@login_required
@master_data_admin_required
def delete_sample_field(fid):
    return _delete(svc.BIZ_SAMPLE, fid)


# ------------------------------------------------------------ 产品大类选项目录
# 2026-12-18：字段管理新增页签。目录记录添加人/来源；业务员登记客户时确认新增的
# 值由 customer_service -> product_category_service 自动入目录；本页由管理员
# 直接新增 / 重命名 / 启停 / 删除未使用项，页面展示添加人。

@bp.route("/customers/fields/product-categories")
@login_required
@module_permission("customer", "edit")
def list_product_categories():
    rows = category_svc.list_all()
    counts = category_svc.usage_counts()
    edit_id = request.args.get("edit", type=int)
    editing = db.session.get(ProductCategory, edit_id) if edit_id else None
    return render_template(
        "product_categories.html",
        rows=rows, counts=counts, editing=editing,
        can_manage=is_master_data_admin(),
        source_admin=category_svc.SOURCE_ADMIN,
    )


@bp.route("/customers/fields/product-categories/new", methods=["POST"])
@login_required
@master_data_admin_required
def create_product_category():
    try:
        category_svc.create_category(
            request.form.get("name"), current_user,
            source=category_svc.SOURCE_ADMIN)
        db.session.commit()
        flash("产品大类已添加", "success")
    except category_svc.ProductCategoryError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    return redirect(url_for("custom_fields.list_product_categories"))


@bp.route("/customers/fields/product-categories/<int:pid>/edit", methods=["POST"])
@login_required
@master_data_admin_required
def edit_product_category(pid):
    row = db.session.get(ProductCategory, pid)
    if row is None:
        abort(404)
    try:
        category_svc.rename_category(row, request.form.get("name"), current_user)
        db.session.commit()
        flash("产品大类已重命名，使用该值的客户已同步", "success")
    except category_svc.ProductCategoryError as exc:
        db.session.rollback()
        flash(exc.message, "error")
        return redirect(url_for("custom_fields.list_product_categories", edit=pid))
    return redirect(url_for("custom_fields.list_product_categories"))


@bp.route("/customers/fields/product-categories/<int:pid>/toggle", methods=["POST"])
@login_required
@master_data_admin_required
def toggle_product_category(pid):
    row = db.session.get(ProductCategory, pid)
    if row is None:
        abort(404)
    category_svc.toggle_category(row, current_user)
    db.session.commit()
    flash(f"产品大类已{'停用，登记搜索不再出现该选项，历史客户值保留' if row.status == '停用' else '启用'}",
          "success")
    return redirect(url_for("custom_fields.list_product_categories"))


@bp.route("/customers/fields/product-categories/<int:pid>/delete", methods=["POST"])
@login_required
@master_data_admin_required
def delete_product_category(pid):
    row = db.session.get(ProductCategory, pid)
    if row is None:
        abort(404)
    try:
        category_svc.delete_category(row, current_user)
        db.session.commit()
        flash("产品大类已删除", "success")
    except category_svc.ProductCategoryError as exc:
        db.session.rollback()
        flash(exc.message, "error")
    return redirect(url_for("custom_fields.list_product_categories"))
