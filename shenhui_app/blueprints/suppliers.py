"""供应商维护表现层：接参数、调服务、渲染模板/跳转。"""
from datetime import date

import json
from datetime import datetime

from flask import (
    Blueprint, abort, flash, redirect, render_template, request, session,
    url_for, send_file,
)
from flask_login import current_user, login_required

from extensions import db
from decorators import module_permission
from domain import supplier as rules
from repositories import supplier_repo as repo
from services import party_service as party_svc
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
    # 自定义字段（键名 cf_0001 形式）原样带上，由服务层按字段定义校验与清洗
        # 复审 P1-10：多选字段是复选框组（同名多值），items() 只取到 hidden 空值——
    # 改用 getlist 收集 dict-of-lists；clean_values 对 multi_select 取列表，其余取首值
    data["__custom__"] = {k: request.form.getlist(k) for k in request.form if k.startswith("cf")}
    return data


def render_form(supplier=None, data=None):
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(supplier, key, None) or default)
    from services import party_service
    linked = party_service.customer_of(supplier) if supplier else None
    checked = data["also_customer"] if "also_customer" in data else bool(linked)
    from services import custom_field_service as cf_svc
    cf_fields = cf_svc.form_fields(cf_svc.BIZ_SUPPLIER)
    cf_values = cf_svc.values_of(cf_svc.BIZ_SUPPLIER, supplier.id) \
        if supplier is not None else {}
    return render_template(
        "supplier_form.html",
        supplier=supplier,
        form=data,
        get=get,
        cf_fields=cf_fields,
        cf_values=cf_values,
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
    from models import Supplier

    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip()
    query = repo.list_query(q, status)
    total = query.count()
    per_page = 20
    pages = max(1, (total + per_page - 1) // per_page)
    page_num = min(max(1, request.args.get("page", 1, type=int) or 1), pages)
    page_rows = (
        query.order_by(Supplier.created_at.desc())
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
    raw_custom = data.pop("__custom__", None) or {}
    from services import custom_field_service as cf_svc
    try:
        cleaned = cf_svc.clean_values(cf_svc.form_fields(cf_svc.BIZ_SUPPLIER),
                                      raw_custom)
        supplier = svc.create_supplier(data, current_user)
        cf_svc.save_values(cf_svc.BIZ_SUPPLIER, supplier.id, cleaned=cleaned)
        db.session.commit()  # save_values 只 flush，服务内部 commit 在其之前
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(data=e.data or data)
    except cf_svc.FieldError as e:
        flash(e.message, "error")
        return render_form(data=data)
    except party_svc.PartyPermissionError as exc:
        abort(403, description=str(exc))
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
    from services import custom_field_service as cf_svc
    cf_rows = cf_svc.display_rows(
        cf_svc.BIZ_SUPPLIER, supplier.id,
        fields=cf_svc.form_fields(cf_svc.BIZ_SUPPLIER))
    return render_template(
        "supplier_detail.html",
        supplier=supplier,
        missing=masterdata.missing_labels(masterdata.PARTY_SUPPLIER, supplier),
        linked_customer=party_service.customer_of(supplier),
        cf_rows=cf_rows,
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
    raw_custom = data.pop("__custom__", None) or {}
    from services import custom_field_service as cf_svc
    try:
        cleaned = cf_svc.clean_values(cf_svc.form_fields(cf_svc.BIZ_SUPPLIER),
                                      raw_custom)
        supplier = svc.update_supplier(supplier, data, current_user)
        cf_svc.save_values(cf_svc.BIZ_SUPPLIER, supplier.id, cleaned=cleaned)
        db.session.commit()
    except svc.ValidationError as e:
        flash(e.message, "error")
        return render_form(supplier=supplier, data=e.data or data)
    except cf_svc.FieldError as e:
        flash(e.message, "error")
        return render_form(supplier=supplier, data=data)
    except party_svc.PartyPermissionError as exc:
        abort(403, description=str(exc))
    flash("已保存", "success")
    return redirect(url_for("suppliers.supplier_detail", sid=sid))

# -------------------------------------------------------------- 导出 / 导入（对齐客户维护）

EXPORT_LIMIT = 5000
IMPORT_MAX_ROWS = 200


@bp.route("/suppliers/export")
@login_required
@module_permission("supplier", "view")
def export_suppliers():
    """按当前筛选导出全部供应商（xlsx），含自定义字段列；写导出日志。"""
    from models import ExportLog, PartyLink
    from services import custom_field_service as cf_svc
    from utils import supplier_excel
    from utils.audit import write_log
    from extensions import db

    from models import Supplier
    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip()
    query = repo.list_query(q, status).order_by(Supplier.created_at.desc())
    rows = query.limit(EXPORT_LIMIT).all()
    ids = [s.id for s in rows]
    # 关联客户名（双身份展示）
    linked_names = {}
    if ids:
        links = PartyLink.query.filter(PartyLink.supplier_id.in_(ids)).all()
        cust_ids = [l.customer_id for l in links]
        cust_map = {}
        if cust_ids:
            from models import Customer
            for c in Customer.query.filter(Customer.id.in_(cust_ids)).all():
                cust_map[c.id] = c.name
        for l in links:
            if l.customer_id in cust_map:
                linked_names[l.supplier_id] = cust_map[l.customer_id]
    for s in rows:
        s._linked_customer_name = linked_names.get(s.id)
    fields = cf_svc.form_fields(cf_svc.BIZ_SUPPLIER)
    values_map = cf_svc.values_map(cf_svc.BIZ_SUPPLIER, ids)
    stream = supplier_excel.export_suppliers_xlsx(rows, fields, values_map)
    db.session.add(ExportLog(
        user_id=current_user.id, module="supplier",
        filter_snapshot=json.dumps({"q": q, "status": status}),
        field_scope=json.dumps({
            "fixed": list(supplier_excel.DEFAULT_EXPORT_KEYS),
            "custom": [f.field_key for f in fields],
        }),
        row_count=len(rows)))
    write_log("导出", "供应商", "台账",
              f"导出 {len(rows)} 条供应商（筛选：q={q or '—'}，状态={status or '全部'}）")
    db.session.commit()
    return send_file(
        stream, as_attachment=True, download_name="供应商台账.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _import_token():
    return ""


@bp.route("/suppliers/import/template")
@login_required
@module_permission("supplier", "edit")
def import_template():
    """下载导入模板：表头与解析口径同源，含自定义字段列与填写说明。"""
    from services import custom_field_service as cf_svc
    from utils import supplier_excel
    stream = supplier_excel.supplier_template_xlsx(
        cf_svc.form_fields(cf_svc.BIZ_SUPPLIER))
    return send_file(
        stream, as_attachment=True, download_name="供应商导入模板.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.route("/suppliers/import", methods=["GET", "POST"])
@login_required
@module_permission("supplier", "edit")
def import_suppliers():
    """第一段：上传解析，只出预览不写库（同步小批量口径，上限 200 行）。"""
    if request.method == "GET":
        return render_template("supplier_import.html",
                               max_rows=IMPORT_MAX_ROWS)
    file = request.files.get("file")
    if not file or not file.filename:
        flash("请选择要导入的文件", "error")
        return render_template("supplier_import.html", max_rows=IMPORT_MAX_ROWS)
    if not file.filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
        flash("只支持 .xlsx 与 .csv 文件", "error")
        return render_template("supplier_import.html", max_rows=IMPORT_MAX_ROWS)

    from services import custom_field_service as cf_svc
    from utils import supplier_excel
    try:
        _headers, table = supplier_excel.read_table(file.read(), file.filename)
        # 模板说明行（首列以 # 开头）忽略
        table = [row for row in table
                 if not str(next(iter(row.values()), "") or "").startswith("#")]
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("supplier_import.html", max_rows=IMPORT_MAX_ROWS)
    if not table:
        flash("文件里没有可导入的数据行", "error")
        return render_template("supplier_import.html", max_rows=IMPORT_MAX_ROWS)
    if len(table) > IMPORT_MAX_ROWS:
        flash(f"一次最多导入 {IMPORT_MAX_ROWS} 行（当前 {len(table)} 行），"
              "请分批导入", "error")
        return render_template("supplier_import.html", max_rows=IMPORT_MAX_ROWS)

    cf_fields = cf_svc.form_fields(cf_svc.BIZ_SUPPLIER)
    label_to_key = {f.label: f.field_key for f in cf_fields}
    header_alias = {h: k for k, h, _ in supplier_excel.IMPORT_HEADERS}
    items = []
    for line_no, row in enumerate(table, start=2):
        item = {"line": line_no, "errors": [], "data": {}, "custom": {}}
        for header, value in row.items():
            key = header_alias.get((header or "").strip())
            if key:
                item["data"][key] = (value or "").strip()
            elif (header or "").strip() in label_to_key:
                item["custom"][label_to_key[header.strip()]] = (value or "").strip()
        if not item["data"].get("name"):
            item["errors"].append("供应商名称必填")
        status = item["data"].get("status") or ""
        if status and status not in rules.SUPPLIER_STATUS:
            item["errors"].append(
                f"状态「{status}」无效（{'、'.join(rules.SUPPLIER_STATUS)}）")
        code = item["data"].get("credit_code") or ""
        if code and repo.exists_by_credit_code(code):
            item["errors"].append("统一社会信用代码已存在，疑似重复建档")
        if item["data"].get("supplier_no") and repo.exists_by_no(
                item["data"]["supplier_no"]):
            item["errors"].append("供应商编号已存在")
        try:
            cf_svc.clean_values(cf_fields, item["custom"])
        except cf_svc.FieldError as exc:
            item["errors"].append(f"自定义字段：{exc.message}")
        items.append(item)

    # 复审 P1-7：快照放**服务端落盘**（复用客户导入预览存储，2 小时 TTL）——
    # session 是签名 Cookie，~40 行就超 4KB 浏览器拒绝；且 Cookie 重放可重复导入。
    from services.customer_import_service import (
        drop_preview, load_preview, save_preview,
    )
    snapshot = [
        {"line": it["line"], "errors": it["errors"],
         "data": it["data"], "custom": it["custom"],
         "user_id": current_user.id}
        for it in items
    ]
    token = save_preview({"kind": "supplier_import", "items": snapshot})
    ok_count = sum(1 for it in items if not it["errors"])
    return render_template(
        "supplier_import.html",
        preview=items,
        preview_rows=items[:50],
        ok_count=ok_count,
        bad_count=len(items) - ok_count,
        token=token,
        max_rows=IMPORT_MAX_ROWS,
    )


@bp.route("/suppliers/import/confirm", methods=["POST"])
@login_required
@module_permission("supplier", "edit")
def confirm_import():
    """第二段：确认后同步写入；错误行跳过并报告（不中断整批）。

    复审 P1-7：快照/令牌走服务端落盘存储；**先取后删**（drop 即消费），
    同一 token 二次提交拿不到快照，杜绝重放重复建档。
    """
    token = (request.form.get("token") or "").strip()
    from services.customer_import_service import (
        drop_preview, load_preview, save_preview,
    )
    preview = load_preview(token)
    drop_preview(token)  # 原子消费：读后立即删除，重放拿不到
    if (
        not preview
        or preview.get("kind") != "supplier_import"
        or not preview.get("items")
    ):
        flash("预览已失效，请重新上传文件", "error")
        return redirect(url_for("suppliers.import_suppliers"))
    snapshot = preview["items"]
    if snapshot and snapshot[0].get("user_id") not in (None, current_user.id):
        flash("该预览不属于当前账号，请重新上传", "error")
        return redirect(url_for("suppliers.import_suppliers"))

    from services import custom_field_service as cf_svc
    created, skipped = 0, []
    for item in snapshot:
        if item.get("errors"):
            skipped.append(f"第 {item['line']} 行：{'；'.join(item['errors'])}")
            continue
        data = dict(item["data"])
        try:
            cleaned = cf_svc.clean_values(
                cf_svc.form_fields(cf_svc.BIZ_SUPPLIER), item.get("custom") or {})
            supplier = svc.create_supplier(data, current_user)
            cf_svc.save_values(cf_svc.BIZ_SUPPLIER, supplier.id, cleaned=cleaned)
            db.session.commit()
            created += 1
        except svc.ValidationError as exc:
            db.session.rollback()
            skipped.append(f"第 {item['line']} 行：{exc.message}")
        except cf_svc.FieldError as exc:
            db.session.rollback()
            skipped.append(f"第 {item['line']} 行：{exc.message}")
    if created:
        flash(f"成功导入 {created} 家供应商", "success")
    if skipped:
        flash("以下行被跳过：" + "；".join(skipped[:10])
              + ("…" if len(skipped) > 10 else ""), "error")
    return redirect(url_for("suppliers.list_suppliers"))

