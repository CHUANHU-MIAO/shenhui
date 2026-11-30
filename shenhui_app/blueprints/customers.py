"""客户维护表现层：接参数、调服务、渲染模板/跳转。业务规则见 domain/services。"""
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from config import CUSTOMER_TYPES
from decorators import module_permission
from repositories import customer_repo as repo
from domain import customer as rules
from services import customer_service as svc
from utils.scope import get_scoped_or_404
from utils.attachments import save_attachment, save_form_files, attachments_for

bp = Blueprint("customers", __name__)

FORM_FIELDS = [
    "customer_no", "name", "credit_code", "type", "industry", "region",
    "level", "status", "owner_id", "dept_id", "address", "remark",
]


def form_data():
    data = {k: (request.form.get(k) or "").strip() for k in FORM_FIELDS}
    data["owner_id"] = int(data["owner_id"]) if data["owner_id"].isdigit() else None
    data["dept_id"] = int(data["dept_id"]) if data["dept_id"].isdigit() else None
    return data


def render_form(customer=None, data=None):
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(customer, key, None) or default)
    prefix = f"KH-{date.today().year}-"
    from models import Customer
    return render_template(
        "customer_form.html",
        customer=customer,
        form=data,
        get=get,
        types=CUSTOMER_TYPES,
        users=repo.active_users(),
        depts=repo.active_depts(),
        default_no=rules.next_customer_no(repo.numbers_with_prefix(prefix)),
    )


def _save_files_for(customer):
    """附件回调：由服务在事务中调用，保持写入顺序与日志一致。"""
    return save_form_files(
        "customer", customer.id, current_user.id,
        customer.dept.name if customer.dept else None,
    )


@bp.route("/customers")
@login_required
@module_permission("customer", "view")
def list_customers():
    from models import Customer
    q = (request.args.get("q") or "").strip()
    ctype = (request.args.get("type") or "").strip()
    all_customers = repo.list_query(q, ctype).order_by(
        Customer.created_at.desc()
    ).all()
    total = len(all_customers)
    per_page = 20
    page_num = request.args.get("page", 1, type=int) or 1
    pages = max(1, (total + per_page - 1) // per_page)
    page_num = min(max(1, page_num), pages)
    customers = all_customers[(page_num - 1) * per_page: page_num * per_page]
    base_args = {k: v for k, v in request.args.items() if k != "page"}
    return render_template(
        "customer_list.html",
        customers=customers,
        types=CUSTOMER_TYPES,
        total=total,
        page_num=page_num,
        pages=pages,
        base_args=base_args,
        filters=request.args.to_dict(),
    )


@bp.route("/customers/new", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def new_customer():
    if request.method == "GET":
        return render_form()
    data = form_data()
    try:
        customer, n_files, file_errors = svc.create_customer(data, current_user, _save_files_for)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(data=e.data or data)
    flash("客户建档成功" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=customer.id))


@bp.route("/customers/<int:cid>")
@login_required
@module_permission("customer", "view")
def customer_detail(cid):
    from models import Customer
    customer = get_scoped_or_404(Customer, cid)
    return render_template(
        "customer_detail.html",
        customer=customer,
        contracts=customer.contracts,
        contacts=customer.contacts,
        followups=rules.sort_followups(customer.followups),
        attachments=attachments_for("customer", cid),
        users=repo.active_users(),
    )


@bp.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def edit_customer(cid):
    from models import Customer
    customer = get_scoped_or_404(Customer, cid)
    if request.method == "GET":
        return render_form(customer=customer)
    data = form_data()
    try:
        customer, n_files, file_errors = svc.update_customer(customer, data, current_user, _save_files_for)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(customer=customer, data=e.data or data)
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/contacts", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_contact(cid):
    from models import Customer
    customer = get_scoped_or_404(Customer, cid)
    try:
        svc.add_contact(customer, request.form, current_user)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    flash("联系人已添加", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/contacts/<int:contact_id>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_contact(cid, contact_id):
    from models import Customer
    customer = get_scoped_or_404(Customer, cid)
    svc.delete_contact(customer, contact_id)
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_followup(cid):
    from models import Customer
    customer = get_scoped_or_404(Customer, cid)
    svc.add_followup(customer, request.form, current_user)
    flash("跟进记录已保存", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/<int:fid>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_followup(cid, fid):
    from models import Customer
    customer = get_scoped_or_404(Customer, cid)
    svc.delete_followup(customer, fid)
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/attachment", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def upload_attachment(cid):
    from models import Customer
    from extensions import db
    from utils.audit import write_log
    customer = get_scoped_or_404(Customer, cid)
    try:
        att = save_attachment(request.files.get("file"), "customer", cid, current_user.id)
        if not att:
            flash("未选择文件", "error")
        else:
            write_log("上传附件", "客户", cid, att.original_name)
            db.session.commit()
            flash("附件已上传", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("customers.customer_detail", cid=cid))
