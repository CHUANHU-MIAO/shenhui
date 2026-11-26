"""合同管理：台账、详情、状态流转、附件、重复检测、CSV 导入、Excel 导出、看板。"""
import csv
import io
import threading
import uuid
from collections import Counter
from datetime import date
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, jsonify, redirect, render_template,
    request, send_file, url_for,
)
from flask_login import current_user, login_required

from decorators import module_permission
from extensions import db
from models import Contract, Customer, User, Attachment, ContractStatusLog, ExpiryItem
from utils import ai_jobs
from utils.audit import write_log
from utils.people import user_name
from utils.dateutil_cn import parse_cn_date
from utils.duplicate import detect_duplicate_contract
from utils.export import export_contracts_xlsx
from utils.scope import apply_scope, get_scoped_or_404
from utils.attachments import (
    save_attachment, save_attachment_from_path, save_form_files, download_attachment,
    preview_attachment, soft_delete_attachment, attachments_for, clean_filename,
    allowed_file, max_size_bytes, get_upload_dir, resolve_path,
)

bp = Blueprint("contracts", __name__)
PER_PAGE = 20

FORM_FIELDS = [
    "contract_no", "name", "customer_id", "counterparty", "type", "amount",
    "sign_date", "start_date", "end_date", "status", "region", "owner_id",
    "remark",
]


def next_contract_no():
    year = date.today().year
    prefix = f"HT-{year}-"
    rows = Contract.query.filter(Contract.contract_no.like(prefix + "%")).all()
    nums = []
    for r in rows:
        tail = r.contract_no[len(prefix):]
        if tail.isdigit():
            nums.append(int(tail))
    n = max(nums) + 1 if nums else (412 if year == 2026 else 1)
    return f"{prefix}{n:04d}"


def sync_owner_name(contract):
    """责任人换人时同步姓名快照，避免删账号后列表显示错人。"""
    if contract.owner_id:
        name = user_name(contract.owner_id, "")
        if name:
            contract.owner_name = name


def form_data():
    data = {k: (request.form.get(k) or "").strip() for k in FORM_FIELDS}
    data["customer_id"] = int(data["customer_id"]) if data["customer_id"].isdigit() else None
    data["owner_id"] = int(data["owner_id"]) if data["owner_id"].isdigit() else None
    try:
        data["amount"] = float(data["amount"] or 0)
    except ValueError:
        data["amount"] = 0.0
    for key in ("sign_date", "start_date", "end_date"):
        data[key] = parse_cn_date(data[key])
    return data


def render_form(contract=None, data=None, duplicates=None):
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(contract, key, None) or default)

    return render_template(
        "contract_form.html",
        contract=contract,
        form=data,
        get=get,
        customers=Customer.query.order_by(Customer.name).all(),
        users=User.query.filter_by(status="启用").all(),
        duplicates=duplicates or [],
        default_no=next_contract_no(),
    )


def filtered_contract_query(args=None):
    """列表与导出共用的筛选逻辑，保证导出即所见。"""
    args = args if args is not None else request.args
    q = (args.get("q") or "").strip()
    status = (args.get("status") or "").strip()
    owner = args.get("owner_id", type=int)
    region = (args.get("region") or "").strip()
    date_from = parse_cn_date(args.get("date_from"))
    date_to = parse_cn_date(args.get("date_to"))

    query = apply_scope(Contract.query, Contract)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Contract.name.like(like)) | (Contract.counterparty.like(like))
            | (Contract.contract_no.like(like))
        )
    if status:
        query = query.filter(Contract.status == status)
    if owner:
        query = query.filter(Contract.owner_id == owner)
    if region:
        query = query.filter(Contract.region == region)
    if date_from:
        query = query.filter(Contract.end_date >= date_from)
    if date_to:
        query = query.filter(Contract.end_date <= date_to)
    return query


@bp.route("/contracts")
@login_required
@module_permission("contract", "view")
def list_contracts():
    query = filtered_contract_query()
    sort = (request.args.get("sort") or "end_date").strip()
    reverse = request.args.get("order", "asc") == "desc"
    sort_map = {
        "contract_no": Contract.contract_no,
        "name": Contract.name,
        "amount": Contract.amount,
        "sign_date": Contract.sign_date,
        "end_date": Contract.end_date,
    }
    sort_col = sort_map.get(sort, Contract.end_date)
    order_by = sort_col.desc() if reverse else sort_col.asc()
    if sort == "end_date" and not reverse:
        order_by = Contract.end_date.is_(None), Contract.end_date.asc()

    page = query.order_by(*order_by if isinstance(order_by, tuple) else (order_by,)).paginate(
        page=request.args.get("page", 1, type=int), per_page=PER_PAGE, error_out=False
    )
    total = filtered_contract_query().count()
    attachment_ids = {
        a.biz_id for a in Attachment.query.filter_by(
            biz_type="contract", status="active"
        ).all()
    }
    base_args = {k: v for k, v in request.args.items() if k not in ("page", "sort", "order")}
    from utils.ai_ocr import is_configured

    return render_template(
        "contract_list.html",
        page=page,
        contracts=page.items,
        total=total,
        attachment_ids=attachment_ids,
        users=User.query.filter_by(status="启用").all(),
        filters=request.args.to_dict(),
        base_args=base_args,
        sort=sort,
        order="desc" if reverse else "asc",
        # 演示态未配置 API Key，也要露出「AI 识别合同」入口（点击进纯前端示例页）
        ai_ready=is_configured() or bool(current_app.config.get("DEMO_MODE")),
    )


@bp.route("/contracts/new", methods=["GET", "POST"])
@login_required
@module_permission("contract", "edit")
def new_contract():
    if request.method == "GET":
        return render_form()

    data = form_data()
    if not data["name"]:
        flash("合同名称必填", "error")
        return render_form(data=data)
    if not data["contract_no"]:
        data["contract_no"] = next_contract_no()

    dupes = detect_duplicate_contract(
        data["contract_no"], data["name"], data["counterparty"],
        data["amount"], data["sign_date"],
    )
    if dupes and request.form.get("force") != "1":
        return render_form(data=data, duplicates=dupes)

    if Contract.query.filter_by(contract_no=data["contract_no"]).first():
        flash("合同编号已存在，请修改", "error")
        return render_form(data=data)

    contract = Contract(**data)
    contract.status = data["status"] or "pending"
    contract.extra_info = (request.form.get("extra_info") or "").strip() or None
    if not contract.owner_id:
        contract.owner_id = current_user.id
    if not contract.owner_name:
        contract.owner_name = user_name(contract.owner_id)
    if not contract.dept_id:
        contract.dept_id = current_user.dept_id
    db.session.add(contract)
    db.session.flush()
    db.session.add(
        ContractStatusLog(
            contract_id=contract.id, from_status=None, to_status=contract.status,
            operator_id=current_user.id, operator_name=user_name(),
        )
    )
    n_files, file_errors = save_form_files(
        "contract", contract.id, current_user.id,
        contract.dept.name if contract.dept else None,
    )
    write_log("登记", "合同", contract.contract_no, contract.name)
    db.session.commit()
    flash("合同登记成功" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("contracts.contract_detail", cid=contract.id))


@bp.route("/contracts/<int:cid>")
@login_required
@module_permission("contract", "view")
def contract_detail(cid):
    contract = get_scoped_or_404(Contract, cid)
    from utils.ai_ocr import is_configured

    return render_template(
        "contract_detail.html",
        contract=contract,
        ai_ready=is_configured() or bool(current_app.config.get("DEMO_MODE")),
        attachments=attachments_for("contract", cid),
        logs=ContractStatusLog.query.filter_by(contract_id=cid).order_by(
            ContractStatusLog.created_at.desc()
        ).all(),
    )


def abort404():
    from flask import abort

    abort(404)


@bp.route("/contracts/<int:cid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("contract", "edit")
def edit_contract(cid):
    contract = get_scoped_or_404(Contract, cid)
    if request.method == "GET":
        return render_form(contract=contract)
    data = form_data()
    if not data["name"]:
        flash("合同名称必填", "error")
        return render_form(contract=contract, data=data)
    dupes = detect_duplicate_contract(
        data["contract_no"], data["name"], data["counterparty"],
        data["amount"], data["sign_date"], exclude_id=cid,
    )
    if dupes and request.form.get("force") != "1":
        return render_form(contract=contract, data=data, duplicates=dupes)
    for key, value in data.items():
        setattr(contract, key, value)
    if "extra_info" in request.form:
        contract.extra_info = (request.form.get("extra_info") or "").strip() or None
    sync_owner_name(contract)
    n_files, file_errors = save_form_files(
        "contract", cid, current_user.id,
        contract.dept.name if contract.dept else None,
    )
    write_log("编辑", "合同", contract.contract_no, "修改合同信息")
    db.session.commit()
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("contracts.contract_detail", cid=cid))


ALLOWED_TRANSITIONS = {
    "pending": ["active", "terminated"],
    "active": ["archived", "terminated"],
    "archived": [],
    "terminated": [],
}
STATUS_LABELS = {
    "pending": "待签署", "active": "履行中",
    "archived": "已归档", "terminated": "已终止",
}


@bp.route("/contracts/<int:cid>/status", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def change_status(cid):
    contract = get_scoped_or_404(Contract, cid)
    target = request.form.get("status", "")
    if target not in ALLOWED_TRANSITIONS.get(contract.status, []):
        flash("不允许的状态流转", "error")
        return redirect(url_for("contracts.contract_detail", cid=cid))
    old = contract.status
    contract.status = target
    db.session.add(
        ContractStatusLog(
            contract_id=cid, from_status=old, to_status=target,
            operator_id=current_user.id, operator_name=user_name(),
        )
    )
    write_log("状态流转", "合同", contract.contract_no,
              f"{STATUS_LABELS.get(old, old)} → {STATUS_LABELS.get(target, target)}")
    db.session.commit()
    flash("状态已更新", "success")
    return redirect(url_for("contracts.contract_detail", cid=cid))


@bp.route("/contracts/<int:cid>/void", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def void_contract(cid):
    contract = get_scoped_or_404(Contract, cid)
    contract.status = "terminated"
    contract.remark = (contract.remark or "") + "\n[作废] " + (request.form.get("reason") or "")
    write_log("作废", "合同", contract.contract_no, request.form.get("reason") or "")
    db.session.commit()
    flash("合同已作废", "success")
    return redirect(url_for("contracts.contract_detail", cid=cid))


@bp.route("/contracts/<int:cid>/attachment", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def upload_attachment(cid):
    contract = get_scoped_or_404(Contract, cid)
    try:
        att = save_attachment(
            request.files.get("file"), "contract", cid, current_user.id,
            contract.dept.name if contract.dept else None,
        )
        if not att:
            flash("未选择文件", "error")
        else:
            write_log("上传附件", "合同", contract.contract_no, att.original_name)
            db.session.commit()
            flash("附件已上传", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("contracts.contract_detail", cid=cid))


BIZ_MODELS = {"contract": Contract, "expiry": ExpiryItem, "customer": Customer}


def attachment_guard(att, action="view"):
    """附件通用校验：模块权限 + 业务对象数据范围。"""
    from flask import abort

    biz_model = BIZ_MODELS.get(att.biz_type)
    if biz_model is None or not current_user.has_permission(att.biz_type, action):
        abort(403)
    get_scoped_or_404(biz_model, att.biz_id)
    return att


@bp.route("/attachment/<int:aid>/delete", methods=["POST"])
@login_required
def delete_attachment(aid):
    att = db.session.get(Attachment, aid) or abort404()
    attachment_guard(att, "edit")
    soft_delete_attachment(att)
    write_log("作废附件", att.biz_type, att.biz_id, att.original_name)
    db.session.commit()
    flash("附件已移入回收站", "success")
    ref = request.form.get("back") or "/"
    return redirect(ref)


@bp.route("/attachment/<int:aid>/download")
@login_required
def attachment_download(aid):
    att = db.session.get(Attachment, aid) or abort404()
    attachment_guard(att, "view")
    write_log("下载附件", att.biz_type, att.biz_id, att.original_name)
    db.session.commit()
    return download_attachment(att)


@bp.route("/attachment/<int:aid>/preview")
@login_required
def attachment_preview(aid):
    att = db.session.get(Attachment, aid) or abort404()
    attachment_guard(att, "view")
    return preview_attachment(att)


# ---------------------------------------------------------------- AI 识别合同

def _preview_kind(filename):
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        return "pdf"
    if ext in {"jpg", "jpeg", "png", "gif", "bmp", "webp"}:
        return "image"
    return "none"


def _store_temp_file(file_storage):
    """把刚选中、还没入库的文件落到临时目录，供识别使用；调用方负责删除。"""
    from utils.ai_ocr import OCR_EXTS

    name = clean_filename(file_storage.filename)
    if not allowed_file(name):
        raise ValueError("文件类型不支持，请选择 PDF、Word、PPT 或图片")
    ext = name.rsplit(".", 1)[1].lower()
    if ext not in OCR_EXTS:
        raise ValueError(
            f"AI 识别不支持 .{ext} 格式：请选择 PDF、Word（doc/docx）、PPT 或图片。"
        )
    content = file_storage.read()
    if not content:
        raise ValueError("文件内容为空，请重新选择")
    if len(content) > max_size_bytes():
        raise ValueError(f"文件 {len(content) / 1024 / 1024:.1f}MB 超过上限 {max_size_bytes() // 1024 // 1024}MB")

    tmp_dir = get_upload_dir() / ".ai_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_dir / f"{uuid.uuid4().hex}.{ext}"
    path.write_bytes(content)
    return path, name


def _run_ai_job(app, job_id):
    """后台线程：OCR 取文字 → 对话模型归纳字段，阶段写进 ai_jobs。"""
    with app.app_context():
        job = ai_jobs.get(job_id)
        if job is None:
            return
        from utils.ai_ocr import AiError, recognize_contract

        def on_stage(stage, message, **meta):
            ai_jobs.update(job_id, stage=stage, message=message, **meta)

        try:
            fields, extra_text, raw = recognize_contract(
                job["source_path"], filename=job["filename"], on_stage=on_stage,
            )
            ai_jobs.update(
                job_id, stage="done", message="识别完成", progress=100,
                fields=fields, extra=extra_text, raw=(raw or "")[:2000],
            )
            write_log(
                "AI识别", "合同", "AI识别",
                f"{job['filename']} 识别完成，待人工核对",
                operator=job["user_name"], ip="本机",
            )
            db.session.commit()
        except AiError as exc:
            ai_jobs.update(job_id, stage="error", message=str(exc), error=str(exc))
            write_log(
                "AI识别失败", "合同", "AI识别", f"{job['filename']}：{exc}",
                result="失败", operator=job["user_name"], ip="本机",
            )
            db.session.commit()
        except Exception as exc:  # noqa: BLE001
            message = f"识别出错：{exc}"
            ai_jobs.update(job_id, stage="error", message=message, error=message)
            write_log(
                "AI识别失败", "合同", "AI识别", f"{job['filename']}：{exc}",
                result="失败", operator=job["user_name"], ip="本机",
            )
            db.session.commit()
        finally:
            db.session.remove()


@bp.route("/contracts/ai-recognize")
@login_required
def ai_recognize_page():
    """AI 识别合同：上传/选择附件 → 进度 → 左预览右字段核对保存。

    演示态（DEMO_MODE）不读取 Key、不调接口，改为渲染纯前端的自动回填示例页。
    """
    # 演示态示例页不写库、不调接口，按「合同可查看」开放；正式态仍需编辑权限
    action = "view" if current_app.config.get("DEMO_MODE") else "edit"
    if not current_user.has_permission("contract", action):
        abort(403)

    from utils.ai_ocr import is_configured

    cid = request.args.get("cid", type=int)
    contract = get_scoped_or_404(Contract, cid) if cid else None

    if current_app.config.get("DEMO_MODE"):
        return render_template(
            "contract_ai_demo.html",
            contract=contract,
            back_url=url_for("contracts.contract_detail", cid=cid) if cid
                     else url_for("contracts.list_contracts"),
        )

    return render_template(
        "contract_ai_recognize.html",
        contract=contract,
        attachments=attachments_for("contract", cid) if cid else [],
        ai_ready=is_configured(),
        default_no=next_contract_no(),
        customers=Customer.query.order_by(Customer.name).all(),
        users=User.query.filter_by(status="启用").all(),
    )


@bp.route("/contracts/ai-recognize/start", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def ai_recognize_start():
    """接收文件/已有附件，登记作业并立即返回；识别在后台线程继续。"""
    from utils.ai_ocr import is_configured

    if not is_configured():
        return jsonify(ok=False, error="AI 识别未启用，请先在系统设置中配置。")

    cid = request.form.get("cid", type=int)
    contract = get_scoped_or_404(Contract, cid) if cid else None
    aid = request.form.get("aid", type=int)
    temp_path = None

    if aid:
        if contract is None:
            return jsonify(ok=False, error="缺少合同信息，请从合同详情进入。")
        att = db.session.get(Attachment, aid)
        if (
            att is None or att.biz_type != "contract" or att.biz_id != contract.id
            or att.status != "active"
        ):
            return jsonify(ok=False, error="附件不存在或已作废，请重新选择。")
        source_path = resolve_path(att)
        filename = att.original_name
        mime = att.mime or ""
    else:
        file = request.files.get("file")
        if not file or not file.filename:
            return jsonify(ok=False, error="请选择合同文件。")
        try:
            temp_path, filename = _store_temp_file(file)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc))
        source_path = temp_path
        mime = file.mimetype or ""

    job_id = ai_jobs.create(
        user_id=current_user.id,
        user_name=current_user.real_name or current_user.username,
        cid=cid,
        aid=aid,
        temp_path=temp_path,
        source_path=str(source_path),
        filename=filename,
        mime=mime,
        preview_kind=_preview_kind(filename),
    )
    app = current_app._get_current_object()
    threading.Thread(target=_run_ai_job, args=(app, job_id), daemon=True).start()
    return jsonify(
        ok=True,
        job_id=job_id,
        filename=filename,
        status_url=url_for("contracts.ai_recognize_status", job_id=job_id),
        discard_url=url_for("contracts.ai_recognize_discard", job_id=job_id),
    )


@bp.route("/contracts/ai-recognize/status/<job_id>")
@login_required
def ai_recognize_status(job_id):
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    payload = {
        "stage": job["stage"],
        "message": job["message"],
        "progress": job["progress"],
        "pages": job["pages"],
        "elapsed": job["elapsed"],
        "error": job["error"],
        "filename": job["filename"],
        "preview_kind": job["preview_kind"],
    }
    if job["stage"] == "done":
        payload.update(
            fields=job["fields"],
            extra=job["extra"],
            apply_url=url_for("contracts.ai_recognize_apply", job_id=job_id),
        )
        if job["aid"]:
            payload["preview_url"] = url_for("contracts.attachment_preview", aid=job["aid"])
            payload["download_url"] = url_for("contracts.attachment_download", aid=job["aid"])
        else:
            payload["preview_url"] = url_for("contracts.ai_recognize_preview", job_id=job_id)
            payload["download_url"] = url_for(
                "contracts.ai_recognize_preview", job_id=job_id, download=1
            )
    return jsonify(ok=True, **payload)


@bp.route("/contracts/ai-recognize/preview/<job_id>")
@login_required
def ai_recognize_preview(job_id):
    """预览还没入库的临时文件；只允许作业本人查看。"""
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id or not job["temp_path"]:
        abort(404)
    path = Path(job["temp_path"])
    if not path.exists():
        abort(404)
    return send_file(
        path,
        as_attachment=request.args.get("download") == "1",
        download_name=job["filename"],
        mimetype=job["mime"] or None,
    )


@bp.route("/contracts/ai-recognize/discard/<job_id>", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def ai_recognize_discard(job_id):
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    ai_jobs.remove(job_id)
    return jsonify(ok=True)


def _apply_result(back, message=None, redirect_url=None):
    """核对页保存：前端用 fetch 提交时返回 JSON，禁用 JS 时退回普通跳转。"""
    fetch_mode = request.headers.get("X-Requested-With") == "fetch"
    if message:
        if fetch_mode:
            return jsonify(ok=False, error=message)
        flash(message, "error")
        return redirect(back)
    if fetch_mode:
        flash("合同已保存", "success")
        return jsonify(ok=True, redirect=redirect_url)
    flash("合同已保存", "success")
    return redirect(redirect_url)


@bp.route("/contracts/ai-recognize/apply/<job_id>", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def ai_recognize_apply(job_id):
    """人工核对后的字段写库；新合同同时把临时文件转为正式附件。"""
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    back = url_for("contracts.ai_recognize_page", cid=job["cid"] or None)
    if job["stage"] != "done":
        return _apply_result(back, "识别尚未完成，请稍候。")

    data = form_data()
    if not data["name"]:
        return _apply_result(back, "合同名称必填")

    cid = job["cid"]
    if cid:
        contract = get_scoped_or_404(Contract, cid)
        if data["contract_no"] and data["contract_no"] != contract.contract_no:
            dup = Contract.query.filter(
                Contract.contract_no == data["contract_no"], Contract.id != cid
            ).first()
            if dup:
                return _apply_result(
                    back, f"合同编号 {data['contract_no']} 已被占用，请修改后再保存。"
                )
        if not data["contract_no"]:
            data["contract_no"] = contract.contract_no
        for key, value in data.items():
            setattr(contract, key, value)
        contract.status = data["status"] or contract.status or "pending"
        sync_owner_name(contract)
    else:
        if not data["contract_no"]:
            data["contract_no"] = next_contract_no()
        if Contract.query.filter_by(contract_no=data["contract_no"]).first():
            return _apply_result(
                back, f"合同编号 {data['contract_no']} 已被占用，请修改后再保存。"
            )
        contract = Contract(**data)
        contract.status = data["status"] or "pending"
        contract.owner_id = data["owner_id"] or current_user.id
        contract.owner_name = user_name(contract.owner_id)
        contract.dept_id = current_user.dept_id
        db.session.add(contract)
        db.session.flush()
        db.session.add(
            ContractStatusLog(
                contract_id=contract.id, from_status=None, to_status=contract.status,
                operator_id=current_user.id, operator_name=user_name(),
            )
        )

    contract.extra_info = (request.form.get("extra_info") or "").strip() or None

    if job["temp_path"]:
        try:
            att = save_attachment_from_path(
                job["temp_path"], job["filename"], job["mime"], "contract", contract.id,
                current_user.id, contract.dept.name if contract.dept else None,
            )
            if att:
                write_log("上传附件", "合同", contract.contract_no, att.original_name)
        except ValueError as exc:
            db.session.rollback()
            return _apply_result(back, f"附件保存失败：{exc}")

    write_log("AI录入", "合同", contract.contract_no, f"{job['filename']} 人工核对后保存")
    from sqlalchemy.exc import IntegrityError

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _apply_result(back, "合同编号或数据冲突，请检查后重试。")

    ai_jobs.remove(job_id)
    return _apply_result(
        back, redirect_url=url_for("contracts.contract_detail", cid=contract.id)
    )


IMPORT_MAP = {
    "编号": "contract_no", "合同编号": "contract_no",
    "名称": "name", "合同名称": "name",
    "对方单位": "counterparty", "客户": "counterparty",
    "类型": "type", "金额（元）": "amount", "金额": "amount",
    "签订日": "sign_date", "到期日": "end_date",
    "起始日": "start_date", "状态": "status",
    "地区": "region", "责任人": "owner_name", "备注": "remark",
}
STATUS_REVERSE = {v: k for k, v in STATUS_LABELS.items()}


@bp.route("/contracts/import", methods=["GET", "POST"])
@login_required
@module_permission("contract", "edit")
def import_contracts():
    if request.method == "GET":
        return render_template("contract_import.html")
    file = request.files.get("file")
    if not file or not file.filename.lower().endswith(".csv"):
        flash("请上传 CSV 文件", "error")
        return render_template("contract_import.html")
    raw = file.read()
    text = None
    for enc in ("utf-8-sig", "gbk", "utf-8"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        flash("文件编码无法识别", "error")
        return render_template("contract_import.html")

    reader = csv.DictReader(io.StringIO(text))
    ok, skipped, errors = 0, 0, []
    user_map = {u.real_name: u.id for u in User.query.all()}
    for idx, row in enumerate(reader, start=2):
        try:
            mapped = {}
            for header, value in row.items():
                key = IMPORT_MAP.get((header or "").strip())
                if key:
                    mapped[key] = (value or "").strip()
            if not mapped.get("name"):
                skipped += 1
                errors.append(f"第 {idx} 行：缺少合同名称")
                continue
            no = mapped.get("contract_no") or next_contract_no()
            if Contract.query.filter_by(contract_no=no).first():
                skipped += 1
                errors.append(f"第 {idx} 行：编号 {no} 已存在")
                continue
            sign = parse_cn_date(mapped.get("sign_date"))
            end = parse_cn_date(mapped.get("end_date"))
            if mapped.get("sign_date") and sign is None:
                errors.append(f"第 {idx} 行：签订日无法解析，已留空")
            status_raw = mapped.get("status", "")
            status = STATUS_REVERSE.get(status_raw, "active")
            contract = Contract(
                contract_no=no,
                name=mapped["name"],
                counterparty=mapped.get("counterparty", ""),
                type=mapped.get("type", ""),
                amount=float(mapped.get("amount") or 0),
                sign_date=sign,
                start_date=parse_cn_date(mapped.get("start_date")),
                end_date=end,
                status=status,
                region=mapped.get("region", ""),
                owner_id=user_map.get(mapped.get("owner_name", ""), current_user.id),
                owner_name=mapped.get("owner_name") or current_user.real_name,
                dept_id=current_user.dept_id,
                remark=mapped.get("remark", ""),
            )
            db.session.add(contract)
            db.session.flush()
            db.session.add(
                ContractStatusLog(
                    contract_id=contract.id, from_status=None, to_status=status,
                    operator_id=current_user.id, operator_name=user_name(),
                )
            )
            ok += 1
        except Exception as e:
            skipped += 1
            errors.append(f"第 {idx} 行：{e}")
    write_log("导入", "合同", "CSV", f"成功 {ok} 条 / 跳过 {skipped} 条")
    db.session.commit()
    return render_template(
        "contract_import.html", ok=ok, skipped=skipped, errors=errors[:50]
    )


@bp.route("/contracts/export")
@login_required
@module_permission("contract", "view")
def export_contracts():
    # 带当前筛选条件导出：列表看到什么就导出什么
    contracts = filtered_contract_query().order_by(Contract.contract_no).all()
    stream = export_contracts_xlsx(contracts)
    write_log("导出", "合同", "Excel", f"按筛选导出 {len(contracts)} 条")
    db.session.commit()
    return send_file(
        stream,
        as_attachment=True,
        download_name=f"合同台账_{date.today():%Y%m%d}.xlsx",
    )


@bp.route("/contracts/dashboard")
@login_required
@module_permission("contract", "view")
def contract_dashboard():
    rows = apply_scope(Contract.query, Contract).all()
    # 用原始状态分组，才能精确下钻到列表筛选
    raw_status = Counter(c.status for c in rows)
    status_count = [
        (value, STATUS_LABELS.get(value, value), n)
        for value, n in raw_status.most_common()
    ]
    region_count = Counter((c.region or "未填写") for c in rows)
    month_count = Counter(
        c.sign_date.strftime("%Y-%m") for c in rows if c.sign_date
    )
    return render_template(
        "contract_dashboard.html",
        total=len(rows),
        amount=sum(c.amount or 0 for c in rows),
        status_count=status_count,
        region_count=region_count.most_common(10),
        month_count=sorted(month_count.items())[-12:],
    )
