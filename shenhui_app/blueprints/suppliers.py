"""供应商维护表现层：接参数、调服务、渲染模板/跳转。

与客户维护同构：供应商是采购合同的唯一对方主体，档案变更走同一套快照过期机制。
"""
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from decorators import module_permission
from domain import supplier as rules
from repositories import supplier_repo as repo
from services import supplier_service as svc
from utils.scope import get_scoped_or_404

bp = Blueprint("suppliers", __name__)

FORM_FIELDS = [
    "supplier_no", "name", "credit_code", "contact", "phone", "address",
    "region", "category", "status", "owner_id", "dept_id", "remark",
]


def form_data():
    data = {k: (request.form.get(k) or "").strip() for k in FORM_FIELDS}
    data["owner_id"] = int(data["owner_id"]) if data["owner_id"].isdigit() else None
    data["dept_id"] = int(data["dept_id"]) if data["dept_id"].isdigit() else None
    # 双身份开关：表单没勾即 False（服务层据此解除关联）
    data["also_customer"] = request.form.get("also_customer") == "1"
    return data


def render_form(supplier=None, data=None):
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(supplier, key, None) or default)
    from services import party_service
    linked = party_service.customer_of(supplier) if supplier else None
    checked = data["also_customer"] if "also_customer" in data else bool(linked)
    return render_template(
        "supplier_form.html",
        supplier=supplier,
        form=data,
        get=get,
        users=repo.active_users(),
        depts=repo.active_depts(),
        categories=repo.categories(),
        linked_customer=linked,
        also_customer_checked=checked,
        default_no=svc.next_no(),
    )


@bp.route("/suppliers")
@login_required
@module_permission("supplier", "view")
def list_suppliers():
    from sqlalchemy.orm import selectinload

    from models import Supplier
    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip()
    query = repo.list_query(q, status)
    # 分页下推到 SQL，并批量取合同（列表要显示「合作合同数」）
    total = query.count()
    per_page = 20
    pages = max(1, (total + per_page - 1) // per_page)
    page_num = min(max(1, request.args.get("page", 1, type=int) or 1), pages)
    page_rows = (
        query.options(selectinload(Supplier.contracts))
        .order_by(Supplier.created_at.desc())
        .offset((page_num - 1) * per_page).limit(per_page).all()
    )
    base_args = {k: v for k, v in request.args.items() if k != "page"}
    from models import PartyLink
    ids = [s.id for s in page_rows]
    linked_customer_ids = {
        link.supplier_id for link in PartyLink.query.filter(
            PartyLink.supplier_id.in_(ids)).all()
    } if ids else set()
    return render_template(
        "supplier_list.html",
        suppliers=page_rows,
        total=total,
        page_num=page_num,
        pages=pages,
        base_args=base_args,
        filters=request.args.to_dict(),
        statuses=rules.SUPPLIER_STATUS,
        linked_customer_ids=linked_customer_ids,
    )


@bp.route("/suppliers/new", methods=["GET", "POST"])
@login_required
@module_permission("supplier", "edit")
def new_supplier():
    if request.method == "GET":
        return render_form()
    data = form_data()
    try:
        supplier = svc.create_supplier(data, current_user)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(data=e.data or data)
    flash("供应商建档成功", "success")
    return redirect(url_for("suppliers.supplier_detail", sid=supplier.id))


@bp.route("/suppliers/<int:sid>")
@login_required
@module_permission("supplier", "view")
def supplier_detail(sid):
    from models import Supplier
    from domain import masterdata
    from services import party_service
    supplier = get_scoped_or_404(Supplier, sid)
    return render_template(
        "supplier_detail.html",
        supplier=supplier,
        contracts=supplier.contracts,
        missing=masterdata.missing_labels(masterdata.PARTY_SUPPLIER, supplier),
        linked_customer=party_service.customer_of(supplier),
    )


@bp.route("/suppliers/<int:sid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("supplier", "edit")
def edit_supplier(sid):
    from models import Supplier
    supplier = get_scoped_or_404(Supplier, sid)
    if request.method == "GET":
        return render_form(supplier=supplier)
    data = form_data()
    try:
        supplier = svc.update_supplier(supplier, data, current_user)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(supplier=supplier, data=e.data or data)
    flash("已保存", "success")
    return redirect(url_for("suppliers.supplier_detail", sid=sid))
