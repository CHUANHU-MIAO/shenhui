"""客户维护：客户档案、联系人、跟进记录、与合同关联。方案外新增模块，独立授权。"""
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from config import CUSTOMER_TYPES
from decorators import module_permission
from extensions import db
from models import Customer, CustomerContact, CustomerFollowup, User, Dept
from utils.audit import write_log
from utils.people import user_name
from utils.dateutil_cn import parse_cn_date
from utils.scope import apply_scope, get_scoped_or_404
from utils.attachments import save_attachment, save_form_files, attachments_for

bp = Blueprint("customers", __name__)

FORM_FIELDS = [
    "customer_no", "name", "credit_code", "type", "industry", "region",
    "level", "status", "owner_id", "dept_id", "address", "remark",
]


def next_customer_no():
    prefix = f"KH-{date.today().year}-"
    rows = Customer.query.filter(Customer.customer_no.like(prefix + "%")).all()
    nums = []
    for r in rows:
        tail = r.customer_no[len(prefix):]
        if tail.isdigit():
            nums.append(int(tail))
    return f"{prefix}{max(nums) + 1 if nums else 1:04d}"


def form_data():
    data = {k: (request.form.get(k) or "").strip() for k in FORM_FIELDS}
    data["owner_id"] = int(data["owner_id"]) if data["owner_id"].isdigit() else None
    data["dept_id"] = int(data["dept_id"]) if data["dept_id"].isdigit() else None
    return data


def render_form(customer=None, data=None):
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(customer, key, None) or default)
    return render_template(
        "customer_form.html",
        customer=customer,
        form=data,
        get=get,
        types=CUSTOMER_TYPES,
        users=User.query.filter_by(status="启用").all(),
        depts=Dept.query.filter_by(status="启用").order_by(Dept.sort).all(),
        default_no=next_customer_no(),
    )


@bp.route("/customers")
@login_required
@module_permission("customer", "view")
def list_customers():
    q = (request.args.get("q") or "").strip()
    ctype = (request.args.get("type") or "").strip()
    query = apply_scope(Customer.query, Customer)
    if q:
        query = query.filter(
            (Customer.name.like(f"%{q}%")) | (Customer.customer_no.like(f"%{q}%"))
        )
    if ctype:
        query = query.filter(Customer.type == ctype)
    all_customers = query.order_by(Customer.created_at.desc()).all()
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
    if not data["name"]:
        flash("客户名称必填", "error")
        return render_form(data=data)
    if not data["customer_no"]:
        data["customer_no"] = next_customer_no()
    if Customer.query.filter_by(customer_no=data["customer_no"]).first():
        flash("客户编号已存在", "error")
        return render_form(data=data)
    code = (data.get("credit_code") or "").strip()
    if code and Customer.query.filter_by(credit_code=code).first():
        flash("统一社会信用代码已存在，疑似重复建档", "error")
        return render_form(data=data)
    customer = Customer(**data)
    customer.status = data["status"] or "合作中"
    if not customer.owner_id:
        customer.owner_id = current_user.id
    if not customer.owner_name:
        customer.owner_name = user_name(customer.owner_id)
    if not customer.dept_id:
        customer.dept_id = current_user.dept_id
    db.session.add(customer)
    db.session.flush()
    n_files, file_errors = save_form_files(
        "customer", customer.id, current_user.id,
        customer.dept.name if customer.dept else None,
    )
    write_log("登记", "客户", customer.customer_no, customer.name)
    db.session.commit()
    flash("客户建档成功" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=customer.id))


@bp.route("/customers/<int:cid>")
@login_required
@module_permission("customer", "view")
def customer_detail(cid):
    customer = get_scoped_or_404(Customer, cid)
    return render_template(
        "customer_detail.html",
        customer=customer,
        contracts=customer.contracts,
        contacts=customer.contacts,
        followups=sorted(
            customer.followups,
            key=lambda f: (f.follow_date or date.min),
            reverse=True,
        ),
        attachments=attachments_for("customer", cid),
        users=User.query.filter_by(status="启用").all(),
    )


@bp.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def edit_customer(cid):
    customer = get_scoped_or_404(Customer, cid)
    if request.method == "GET":
        return render_form(customer=customer)
    data = form_data()
    if not data["name"]:
        flash("客户名称必填", "error")
        return render_form(customer=customer, data=data)
    for key, value in data.items():
        setattr(customer, key, value)
    n_files, file_errors = save_form_files(
        "customer", cid, current_user.id,
        customer.dept.name if customer.dept else None,
    )
    write_log("编辑", "客户", customer.customer_no, "修改客户档案")
    db.session.commit()
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/contacts", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_contact(cid):
    get_scoped_or_404(Customer, cid)
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("联系人姓名必填", "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    contact = CustomerContact(
        customer_id=cid,
        name=name,
        position=(request.form.get("position") or "").strip(),
        phone=(request.form.get("phone") or "").strip(),
        email=(request.form.get("email") or "").strip(),
        is_primary=request.form.get("is_primary") == "1",
    )
    if contact.is_primary:
        for old in CustomerContact.query.filter_by(customer_id=cid).all():
            old.is_primary = False
    db.session.add(contact)
    write_log("新增联系人", "客户", cid, name)
    db.session.commit()
    flash("联系人已添加", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/contacts/<int:contact_id>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_contact(cid, contact_id):
    get_scoped_or_404(Customer, cid)
    contact = db.session.get(CustomerContact, contact_id)
    if contact and contact.customer_id == cid:
        db.session.delete(contact)
        write_log("删除联系人", "客户", cid, contact.name)
        db.session.commit()
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_followup(cid):
    get_scoped_or_404(Customer, cid)
    follow_date = parse_cn_date(request.form.get("follow_date")) or date.today()
    next_date = parse_cn_date(request.form.get("next_date"))
    owner_id = request.form.get("owner_id", type=int) or current_user.id
    follow = CustomerFollowup(
        customer_id=cid,
        follow_date=follow_date,
        way=(request.form.get("way") or "").strip(),
        content=(request.form.get("content") or "").strip(),
        next_date=next_date,
        owner_id=owner_id,
        owner_name=user_name(owner_id),
    )
    db.session.add(follow)
    write_log("新增跟进", "客户", cid, f"跟进日期 {follow_date}")
    db.session.commit()
    flash("跟进记录已保存", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/<int:fid>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_followup(cid, fid):
    get_scoped_or_404(Customer, cid)
    follow = db.session.get(CustomerFollowup, fid)
    if follow and follow.customer_id == cid:
        db.session.delete(follow)
        write_log("删除跟进", "客户", cid, str(follow.follow_date))
        db.session.commit()
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/attachment", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def upload_attachment(cid):
    get_scoped_or_404(Customer, cid)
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
