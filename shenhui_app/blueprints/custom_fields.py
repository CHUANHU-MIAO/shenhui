"""自定义字段管理：在页面上增删改客户档案 / 合同的扩展字段，不用改表结构。

权限分两层（D47）：
- 查看定义：跟着各自主模块的编辑权限走 —— customer:edit / contract:edit 即可进列表页；
- 维护定义（新建 / 编辑 / 启停 / 删除）：仅系统管理员（超管）。
  定义是全局口径，改一次影响所有人的表单、台账列与导入模板，不能按部门各自为政。
两套字段键空间互相独立。
"""
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from decorators import is_super_admin, module_permission
from domain.custom_field import FieldError, MAX_LIST_COLUMNS
from repositories import custom_field_repo as repo
from services import custom_field_service as svc

bp = Blueprint("custom_fields", __name__)


def admin_required(fn):
    """字段定义维护入口只放系统管理员。

    判定口径与 ``blueprints/settings.py`` 的 ``admin_required`` 完全一致：都调用
    ``decorators.is_super_admin``，不另外维护一套角色名单。列表页不加这道锁，
    普通员工仍可按 customer:edit / contract:edit 只读查看。
    """

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not is_super_admin():
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


@bp.before_request
def hide_disabled_contract():
    """客户模块的开关由 web/hooks.py 统一 404；合同单独关掉时在这里补一刀。

    蓝图粒度的映射分不出"客户字段页"和"合同字段页"，所以合同这边按路径判。
    """
    from config import module_enabled
    if request.path.startswith("/contracts/") and not module_enabled("contract"):
        abort(404)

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
    svc.BIZ_CONTRACT: {
        "path": "/contracts/fields",
        "module": "contract",
        "back": ("contracts.list_contracts", "返回合同台账"),
        "return_label": "合同台账",
        "hint": "加完立刻出现在合同登记表单与详情页，勾了「列表显示」的还会出现在合同台账里",
        "endpoints": ("custom_fields.list_contract_fields", "custom_fields.create_contract_field",
                      "custom_fields.edit_contract_field", "custom_fields.toggle_contract_field",
                      "custom_fields.delete_contract_field"),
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
        max_list=MAX_LIST_COLUMNS,
        urls=_urls(biz),
        back_url=url_for(page["back"][0]),
        back_label=page["back"][1],
        return_label=page["return_label"],
        hint=page["hint"],
        # 前端显隐只是观感：真正拦写在 admin_required 里（AGENTS §2.3）
        can_manage=is_super_admin(),
        switch_url=url_for(BIZ_PAGES[svc.BIZ_CONTRACT if biz == svc.BIZ_CUSTOMER
                                   else svc.BIZ_CUSTOMER]["endpoints"][0]),
        switch_label=svc.label_of(svc.BIZ_CONTRACT if biz == svc.BIZ_CUSTOMER
                                  else svc.BIZ_CUSTOMER),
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
@admin_required
def create_field():
    return _create(svc.BIZ_CUSTOMER)


@bp.route("/customers/fields/<int:fid>/edit", methods=["POST"])
@login_required
@admin_required
def edit_field(fid):
    return _edit(svc.BIZ_CUSTOMER, fid)


@bp.route("/customers/fields/<int:fid>/toggle", methods=["POST"])
@login_required
@admin_required
def toggle_field(fid):
    return _toggle(svc.BIZ_CUSTOMER, fid)


@bp.route("/customers/fields/<int:fid>/delete", methods=["POST"])
@login_required
@admin_required
def delete_field(fid):
    return _delete(svc.BIZ_CUSTOMER, fid)


# ---------------------------------------------------------------- 合同

@bp.route("/contracts/fields")
@login_required
@module_permission("contract", "edit")
def list_contract_fields():
    return _render(svc.BIZ_CONTRACT)


@bp.route("/contracts/fields/new", methods=["POST"])
@login_required
@admin_required
def create_contract_field():
    return _create(svc.BIZ_CONTRACT)


@bp.route("/contracts/fields/<int:fid>/edit", methods=["POST"])
@login_required
@admin_required
def edit_contract_field(fid):
    return _edit(svc.BIZ_CONTRACT, fid)


@bp.route("/contracts/fields/<int:fid>/toggle", methods=["POST"])
@login_required
@admin_required
def toggle_contract_field(fid):
    return _toggle(svc.BIZ_CONTRACT, fid)


@bp.route("/contracts/fields/<int:fid>/delete", methods=["POST"])
@login_required
@admin_required
def delete_contract_field(fid):
    return _delete(svc.BIZ_CONTRACT, fid)
