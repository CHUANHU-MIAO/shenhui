"""客户维护表现层：接参数、调服务、渲染模板/跳转。业务规则见 domain/services。"""
from datetime import date

from flask import (Blueprint, flash, redirect, render_template, request,
                   send_file, session, url_for)
from flask_login import current_user, login_required

from config import CUSTOMER_TYPES
from decorators import module_permission
from repositories import customer_repo as repo
from domain import customer as rules
from services import customer_service as svc
from services import customer_import_service as import_svc
from services import custom_field_service
from utils import customer_excel
from utils.customer_scope import (visible_customer_query, customer_visible_or_404,
                                  in_scope, crm_mode, role_of)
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
    # 双身份开关：表单没勾即 False（服务层据此解除关联）
    data["also_supplier"] = request.form.get("also_supplier") == "1"
    # 自定义字段（键名 cf_0001 形式）原样带上，由服务层按字段定义校验与清洗
    data["__custom__"] = {k: v for k, v in request.form.items() if k.startswith("cf")}
    return data


def render_form(customer=None, data=None):
    from services import custom_field_service
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(customer, key, None) or default)
    prefix = f"KH-{date.today().year}-"
    from services import party_service
    linked = party_service.supplier_of(customer) if customer else None
    checked = data["also_supplier"] if "also_supplier" in data else bool(linked)
    return render_template(
        "customer_form.html",
        customer=customer,
        form=data,
        get=get,
        types=CUSTOMER_TYPES,
        users=repo.active_users(),
        depts=repo.active_depts(),
        linked_supplier=linked,
        also_supplier_checked=checked,
        cf_fields=custom_field_service.form_fields(),
        cf_values=custom_field_service.values_of("customer", customer.id) if customer else {},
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
    # 统一可见范围：CRM 模式四级分层，非 CRM 模式沿用旧部门∪本人。
    all_customers = visible_customer_query(current_user)
    if q:
        from sqlalchemy import or_
        all_customers = all_customers.filter(or_(
            Customer.name.ilike(f"%{q}%"), Customer.customer_no.ilike(f"%{q}%")))
    if ctype:
        all_customers = all_customers.filter(Customer.type == ctype)
    all_customers = all_customers.order_by(Customer.created_at.desc()).all()
    total = len(all_customers)
    per_page = 20
    page_num = request.args.get("page", 1, type=int) or 1
    pages = max(1, (total + per_page - 1) // per_page)
    page_num = min(max(1, page_num), pages)
    customers = all_customers[(page_num - 1) * per_page: page_num * per_page]
    base_args = {k: v for k, v in request.args.items() if k != "page"}
    from models import PartyLink
    ids = [c.id for c in customers]
    linked_supplier_ids = {
        link.customer_id for link in PartyLink.query.filter(
            PartyLink.customer_id.in_(ids)).all()
    } if ids else set()
    from services import custom_field_service
    cf_cols = custom_field_service.list_fields()
    cf_map = custom_field_service.values_map("customer", ids) if cf_cols else {}
    return render_template(
        "customer_list.html",
        customers=customers,
        types=CUSTOMER_TYPES,
        total=total,
        page_num=page_num,
        pages=pages,
        base_args=base_args,
        filters=request.args.to_dict(),
        linked_supplier_ids=linked_supplier_ids,
        cf_cols=cf_cols,
        cf_map=cf_map,
        crm_on=crm_mode(),
        crm_role=role_of(current_user),
        transfer_users=repo.active_users() if crm_mode() and role_of(current_user) in ("manager", "gm", "super") else [],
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
    except custom_field_service.FieldError as e:
        # 自定义字段校验失败：值已在 request.form 里，重新渲染即可回填
        flash(e.message, "error")
        return render_form(data=data)
    flash("客户建档成功" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=customer.id))


@bp.route("/customers/<int:cid>")
@login_required
@module_permission("customer", "view")
def customer_detail(cid):
    from models import Customer, Attachment
    from domain import masterdata
    from services import party_service
    from services import custom_field_service
    customer = customer_visible_or_404(cid)
    active = rules.active_followups(customer.followups)
    followups = rules.sort_followups(active)
    # 跟进附件按跟进记录分组（一次查询，避免逐条查库）
    followup_atts = {}
    if followups:
        rows = Attachment.query.filter(
            Attachment.biz_type == "followup",
            Attachment.biz_id.in_([f.id for f in followups]),
            Attachment.status == "active",
        ).order_by(Attachment.created_at.desc()).all()
        for att in rows:
            followup_atts.setdefault(att.biz_id, []).append(att)
    return render_template(
        "customer_detail.html",
        customer=customer,
        contracts=customer.contracts,
        contacts=customer.contacts,
        followups=followups,
        followup_atts=followup_atts,
        editable_followup_ids=svc.followup_editable_ids(customer, current_user, followups),
        attachments=attachments_for("customer", cid),
        users=repo.active_users(),
        missing=masterdata.missing_labels(masterdata.PARTY_CUSTOMER, customer),
        linked_supplier=party_service.supplier_of(customer),
        cf_rows=custom_field_service.display_rows("customer", customer.id),
        cf_all_fields=custom_field_service.definitions("customer"),
    )


@bp.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def edit_customer(cid):
    from models import Customer
    customer = customer_visible_or_404(cid)
    if request.method == "GET":
        return render_form(customer=customer)
    data = form_data()
    try:
        customer, n_files, file_errors = svc.update_customer(customer, data, current_user, _save_files_for)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(customer=customer, data=e.data or data)
    except custom_field_service.FieldError as e:
        flash(e.message, "error")
        return render_form(customer=customer, data=data)
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/contacts", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_contact(cid):
    from models import Customer
    customer = customer_visible_or_404(cid)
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
    customer = customer_visible_or_404(cid)
    svc.delete_contact(customer, contact_id)
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def add_followup(cid):
    from models import Customer
    customer = customer_visible_or_404(cid)
    svc.add_followup(customer, request.form, current_user)
    flash("跟进记录已保存", "success")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/<int:fid>/delete", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def delete_followup(cid, fid):
    from models import Customer
    customer = customer_visible_or_404(cid)
    try:
        svc.delete_followup(customer, fid, current_user)
        flash("该条跟进已作废（保留痕迹，可查操作日志）", "success")
    except svc.ValidationError as e:
        flash(e.message, "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/<int:fid>/attachment", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def upload_followup_attachment(cid, fid):
    """给单条跟进记录挂附件（合同、报价单、沟通截图等）。"""
    from models import Customer
    from extensions import db
    from utils.audit import write_log
    customer = customer_visible_or_404(cid)
    follow = next((f for f in customer.followups if f.id == fid), None)
    if follow is None:
        flash("跟进记录不存在", "error")
        return redirect(url_for("customers.customer_detail", cid=cid))
    try:
        att = save_attachment(request.files.get("file"), "followup", fid, current_user.id)
        if not att:
            flash("未选择文件", "error")
        else:
            write_log("上传附件", "客户跟进", fid, att.original_name)
            db.session.commit()
            flash("跟进附件已上传", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("customers.customer_detail", cid=cid))


@bp.route("/customers/<int:cid>/followups/export")
@login_required
@module_permission("customer", "view")
def export_followups(cid):
    """导出该客户全部有效跟进记录（客户要求"所有记录可查看可导出"）。"""
    from models import Customer
    from datetime import datetime
    from flask import send_file
    from utils.export import export_followups_xlsx
    customer = customer_visible_or_404(cid)
    rows = rules.sort_followups(rules.active_followups(customer.followups))
    stream = export_followups_xlsx(customer, rows)
    name = f"跟进记录_{customer.name}_{datetime.now():%Y%m%d}.xlsx"
    return send_file(
        stream, as_attachment=True, download_name=name,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.route("/customers/<int:cid>/attachment", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def upload_attachment(cid):
    from models import Customer
    from extensions import db
    from utils.audit import write_log
    customer = customer_visible_or_404(cid)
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


# ---------------------------------------------------------------- 批量导入导出

@bp.route("/customers/export")
@login_required
@module_permission("customer", "view")
def export_customers():
    """按当前筛选导出全部（不受分页限制），含所有启用的自定义字段列。"""
    from models import Customer
    from extensions import db
    from utils.audit import write_log
    q = (request.args.get("q") or "").strip()
    ctype = (request.args.get("type") or "").strip()
    rows = visible_customer_query(current_user)
    if q:
        from sqlalchemy import or_
        rows = rows.filter(or_(
            Customer.name.ilike(f"%{q}%"), Customer.customer_no.ilike(f"%{q}%")))
    if ctype:
        rows = rows.filter(Customer.type == ctype)
    rows = rows.order_by(Customer.customer_no).all()
    fields = custom_field_service.form_fields()
    values_map = custom_field_service.values_map("customer", [c.id for c in rows])
    stream = customer_excel.export_customers_xlsx(rows, fields, values_map)
    write_log("导出", "客户", "Excel", f"按筛选导出 {len(rows)} 条")
    db.session.commit()
    return send_file(
        stream, as_attachment=True,
        download_name=f"客户档案_{date.today():%Y%m%d}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.route("/customers/import/template")
@login_required
@module_permission("customer", "edit")
def import_template():
    """下载导入模板：表头与解析口径同源，含示例行与填写说明。"""
    stream = customer_excel.customer_template_xlsx(custom_field_service.form_fields())
    return send_file(
        stream, as_attachment=True, download_name="客户导入模板.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.route("/customers/import", methods=["GET", "POST"])
@login_required
@module_permission("customer", "edit")
def import_customers():
    """第一段：上传并校验，只出预览不写库。"""
    if request.method == "GET":
        return render_template("customer_import.html",
                               max_rows=import_svc.MAX_ROWS)

    file = request.files.get("file")
    if not file or not file.filename:
        flash("请选择要导入的文件", "error")
        return render_template("customer_import.html", max_rows=import_svc.MAX_ROWS)
    if not file.filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
        flash("只支持 .xlsx 与 .csv 文件", "error")
        return render_template("customer_import.html", max_rows=import_svc.MAX_ROWS)

    try:
        preview = import_svc.build_preview(file.read(), file.filename)
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("customer_import.html", max_rows=import_svc.MAX_ROWS)

    token = import_svc.save_preview(preview)
    session["customer_import_token"] = token
    return render_template(
        "customer_import.html",
        preview=preview,
        preview_rows=preview["items"][:50],
        token=token,
        max_rows=import_svc.MAX_ROWS,
    )


@bp.route("/customers/import/confirm", methods=["POST"])
@login_required
@module_permission("customer", "edit")
def confirm_import():
    """第二段：用户确认后落库。预览过期或 token 不符则要求重新上传。"""
    token = (request.form.get("token") or "").strip()
    if token != (session.get("customer_import_token") or ""):
        flash("预览已失效，请重新上传文件", "error")
        return redirect(url_for("customers.import_customers"))
    preview = import_svc.load_preview(token)
    if preview is None:
        flash("预览已过期（超过 2 小时），请重新上传文件", "error")
        return redirect(url_for("customers.import_customers"))

    ok, skipped, errors = import_svc.commit_preview(preview, current_user)
    if ok:
        import_svc.drop_preview(token)
        session.pop("customer_import_token", None)
    return render_template(
        "customer_import.html",
        result={"ok": ok, "skipped": skipped, "errors": errors,
                "filename": preview.get("filename", "")},
        max_rows=import_svc.MAX_ROWS,
    )
