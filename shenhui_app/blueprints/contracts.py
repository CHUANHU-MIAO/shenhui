"""合同管理表现层：接参数、调服务、渲染/跳转。

规则在 domain/contract.py，存取在 repositories/contract_repo.py，
用例编排在 services/contract_service.py。路由只做表现层工作。
AI 识别：ai_ocr 只产出"建议字段"，人工确认后经服务层写库。
"""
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
from models import Contract, Customer, User, Attachment, ExpiryItem
from domain import contract as rules
from domain import masterdata
from repositories import contract_repo as repo
from services import contract_service as svc
from services import custom_field_service
from services import masterdata_service
from services.customer_service import ValidationError
from utils import ai_jobs
from utils import money
from utils.audit import write_log
from utils.people import user_name
from utils.dateutil_cn import parse_cn_date
from utils.export import export_contracts_xlsx
from utils.scope import apply_scope, get_scoped_or_404
from utils.attachments import (
    save_attachment, save_attachment_from_path, save_form_files, download_attachment,
    preview_attachment, soft_delete_attachment, attachments_for, clean_filename,
    allowed_file, max_size_bytes, get_upload_dir, resolve_path,
)

bp = Blueprint("contracts", __name__)
PER_PAGE = 20


def render_form(contract=None, data=None, duplicates=None):
    data = data or {}
    get = lambda key, default="": data.get(key, getattr(contract, key, None) or default)
    from models import User as UserModel
    return render_template(
        "contract_form.html",
        contract=contract,
        form=data,
        get=get,
        customers=repo.all_customers(),
        suppliers=repo.all_suppliers(),
        users=UserModel.query.filter_by(status="启用").all(),
        duplicates=duplicates or [],
        default_no=rules.next_contract_no(repo.numbers_with_prefix(f"HT-{date.today().year}-")),
        cf_fields=custom_field_service.form_fields(custom_field_service.BIZ_CONTRACT),
        cf_values=(custom_field_service.values_of(custom_field_service.BIZ_CONTRACT, contract.id)
                   if contract else {}),
    )


def _save_files_for(contract):
    return save_form_files(
        "contract", contract.id, current_user.id,
        contract.dept.name if contract.dept else None,
    )


def _ai_ready():
    from utils.ai_ocr import is_configured
    return is_configured()


@bp.route("/contracts")
@login_required
@module_permission("contract", "view")
def list_contracts():
    query = repo.filtered_query(request.args)
    sort = (request.args.get("sort") or "end_date").strip()
    reverse = request.args.get("order", "asc") == "desc"
    page = repo.sorted_query(query, sort, reverse).paginate(
        page=request.args.get("page", 1, type=int), per_page=PER_PAGE, error_out=False
    )
    total = repo.filtered_query(request.args).count()
    base_args = {k: v for k, v in request.args.items() if k not in ("page", "sort", "order")}
    cf_cols = custom_field_service.list_fields(custom_field_service.BIZ_CONTRACT)
    ids = [c.id for c in page.items]
    cf_map = custom_field_service.values_map(custom_field_service.BIZ_CONTRACT, ids) if cf_cols else {}
    return render_template(
        "contract_list.html",
        page=page,
        contracts=page.items,
        total=total,
        attachment_ids=repo.active_attachment_biz_ids(),
        users=User.query.filter_by(status="启用").all(),
        filters=request.args.to_dict(),
        base_args=base_args,
        sort=sort,
        order="desc" if reverse else "asc",
        ai_ready=_ai_ready(),
        cf_cols=cf_cols,
        cf_map=cf_map,
    )


@bp.route("/contracts/new", methods=["GET", "POST"])
@login_required
@module_permission("contract", "edit")
def new_contract():
    if request.method == "GET":
        return render_form()
    data = svc.parse_form(request.form)
    try:
        contract, n_files, file_errors, dupes = svc.create_contract(
            data, current_user, extra_info=request.form.get("extra_info"),
            force=request.form.get("force") == "1", save_files=_save_files_for,
        )
    except ValidationError as e:
        flash(e.message, "error")
        return render_form(data=e.data or data)
    except custom_field_service.FieldError as e:
        # 自定义字段校验失败：值仍留在 request.form 里，重新渲染即可回填
        flash(e.message, "error")
        return render_form(data=data)
    if dupes:
        return render_form(data=data, duplicates=dupes)
    flash("合同登记成功" + (f"，已上传 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("contracts.contract_detail", cid=contract.id))


@bp.route("/contracts/<int:cid>")
@login_required
@module_permission("contract", "view")
def contract_detail(cid):
    contract = get_scoped_or_404(Contract, cid)
    return render_template(
        "contract_detail.html",
        contract=contract,
        ai_ready=_ai_ready(),
        attachments=attachments_for("contract", cid),
        logs=repo.status_logs_of(cid),
        snapshot=masterdata.load_snapshot(contract.party_snapshot),
        cf_rows=custom_field_service.display_rows(custom_field_service.BIZ_CONTRACT, cid),
    )


@bp.route("/contracts/<int:cid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("contract", "edit")
def edit_contract(cid):
    contract = get_scoped_or_404(Contract, cid)
    if request.method == "GET":
        return render_form(contract=contract)
    data = svc.parse_form(request.form)
    try:
        contract, n_files, file_errors, dupes = svc.update_contract(
            contract, data, current_user, extra_info=request.form.get("extra_info"),
            force=request.form.get("force") == "1", save_files=_save_files_for,
        )
    except ValidationError as e:
        flash(e.message, "error")
        return render_form(contract=contract, data=e.data or data)
    except custom_field_service.FieldError as e:
        flash(e.message, "error")
        return render_form(contract=contract, data=data)
    if dupes:
        return render_form(contract=contract, data=data, duplicates=dupes)
    flash("已保存" + (f"，新增 {n_files} 个附件" if n_files else ""), "success")
    for msg in file_errors:
        flash(msg, "error")
    return redirect(url_for("contracts.contract_detail", cid=cid))


@bp.route("/contracts/<int:cid>/status", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def change_status(cid):
    contract = get_scoped_or_404(Contract, cid)
    if not svc.change_status(contract, request.form.get("status", ""), current_user):
        flash("不允许的状态流转", "error")
    else:
        flash("状态已更新", "success")
    return redirect(url_for("contracts.contract_detail", cid=cid))


@bp.route("/contracts/<int:cid>/void", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def void_contract(cid):
    contract = get_scoped_or_404(Contract, cid)
    svc.void_contract(contract, request.form.get("reason"), current_user)
    flash("合同已作废", "success")
    return redirect(url_for("contracts.contract_detail", cid=cid))


# ---------------------------------------------------------------- 附件（跨模块通用）

BIZ_MODELS = {"contract": Contract, "expiry": ExpiryItem, "customer": Customer}


def attachment_guard(att, action="view"):
    # 跟进附件挂在跟进记录上，可见性跟客户走（跟进记录本身没有部门字段）
    if att.biz_type == "followup":
        from models import CustomerFollowup
        if not current_user.has_permission("customer", action):
            abort(403)
        follow = db.session.get(CustomerFollowup, att.biz_id) or abort(404)
        get_scoped_or_404(Customer, follow.customer_id)
        return att
    biz_model = BIZ_MODELS.get(att.biz_type)
    if biz_model is None or not current_user.has_permission(att.biz_type, action):
        abort(403)
    get_scoped_or_404(biz_model, att.biz_id)
    return att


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


@bp.route("/attachment/<int:aid>/delete", methods=["POST"])
@login_required
def delete_attachment(aid):
    att = db.session.get(Attachment, aid) or abort(404)
    attachment_guard(att, "edit")
    soft_delete_attachment(att)
    write_log("作废附件", att.biz_type, att.biz_id, att.original_name)
    db.session.commit()
    flash("附件已移入回收站", "success")
    return redirect(request.form.get("back") or "/")


@bp.route("/attachment/<int:aid>/download")
@login_required
def attachment_download(aid):
    att = db.session.get(Attachment, aid) or abort(404)
    attachment_guard(att, "view")
    write_log("下载附件", att.biz_type, att.biz_id, att.original_name)
    db.session.commit()
    return download_attachment(att)


@bp.route("/attachment/<int:aid>/preview")
@login_required
def attachment_preview(aid):
    att = db.session.get(Attachment, aid) or abort(404)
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
    from utils.ai_ocr import OCR_EXTS
    name = clean_filename(file_storage.filename)
    if not allowed_file(name):
        raise ValueError("文件类型不支持，请选择 PDF、Word、PPT 或图片")
    ext = name.rsplit(".", 1)[1].lower()
    if ext not in OCR_EXTS:
        raise ValueError(f"AI 识别不支持 .{ext} 格式：请选择 PDF、Word（doc/docx）、PPT 或图片。")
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
    """后台线程：OCR → 字段建议写进 ai_jobs；不写业务库。"""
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
            write_log("AI识别失败", "合同", "AI识别", f"{job['filename']}：{exc}",
                      result="失败", operator=job["user_name"], ip="本机")
            db.session.commit()
        except Exception as exc:  # noqa: BLE001
            message = f"识别出错：{exc}"
            ai_jobs.update(job_id, stage="error", message=message, error=message)
            write_log("AI识别失败", "合同", "AI识别", f"{job['filename']}：{exc}",
                      result="失败", operator=job["user_name"], ip="本机")
            db.session.commit()
        finally:
            db.session.remove()


@bp.route("/contracts/ai-recognize")
@login_required
def ai_recognize_page():
    """AI 识别合同：渲染字段核对页，识别结果仅作建议由人工确认。"""
    if not current_user.has_permission("contract", "edit"):
        abort(403)
    cid = request.args.get("cid", type=int)
    contract = get_scoped_or_404(Contract, cid) if cid else None
    from utils.ai_ocr import ai_config, ocr_config
    achat, aocr = ai_config(), ocr_config()
    ai_status = {
        "ready": bool(achat["enabled"] and achat["api_key"] and aocr["api_key"]),
        "enabled": achat["enabled"],
        "chat_key": bool(achat["api_key"]),
        "ocr_key": bool(aocr["api_key"]),
    }
    return render_template(
        "contract_ai_recognize.html",
        contract=contract,
        attachments=attachments_for("contract", cid) if cid else [],
        ai_ready=ai_status["ready"],
        ai_status=ai_status,
        default_no=rules.next_contract_no(repo.numbers_with_prefix(f"HT-{date.today().year}-")),
        customers=repo.all_customers(),
        suppliers=repo.all_suppliers(),
        users=User.query.filter_by(status="启用").all(),
    )


@bp.route("/contracts/ai-recognize/start", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def ai_recognize_start():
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
        if (att is None or att.biz_type != "contract" or att.biz_id != contract.id
                or att.status != "active"):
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
        cid=cid, aid=aid, temp_path=temp_path, source_path=str(source_path),
        filename=filename, mime=mime, preview_kind=_preview_kind(filename),
    )
    app = current_app._get_current_object()
    threading.Thread(target=_run_ai_job, args=(app, job_id), daemon=True).start()
    return jsonify(
        ok=True, job_id=job_id, filename=filename,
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
        "stage": job["stage"], "message": job["message"], "progress": job["progress"],
        "pages": job["pages"], "elapsed": job["elapsed"], "error": job["error"],
        "filename": job["filename"], "preview_kind": job["preview_kind"],
    }
    if job["stage"] == "done":
        payload.update(
            fields=job["fields"], extra=job["extra"],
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
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id or not job["temp_path"]:
        abort(404)
    path = Path(job["temp_path"])
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=request.args.get("download") == "1",
                     download_name=job["filename"], mimetype=job["mime"] or None)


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
    """人工核对后的字段写库：走服务层，AI 不直接写业务库。"""
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    back = url_for("contracts.ai_recognize_page", cid=job["cid"] or None)
    if job["stage"] != "done":
        return _apply_result(back, "识别尚未完成，请稍候。")
    data = svc.parse_form(request.form)
    # AI 识别页没有自定义字段控件：这里只丢弃，不写也不清已有值
    data.pop("__custom__", None)
    if not data["name"]:
        return _apply_result(back, "合同名称必填")

    # 对方单位 → 客户/供应商档案：优先用下拉选择，其次按名称匹配，允许时自动建档
    auto_create = request.form.get("auto_create_party") == "1"
    role, party, _created = svc.resolve_party(
        data, current_user, create=auto_create, source="合同识别")
    if role and party is None:
        return _apply_result(
            back,
            f"未匹配到{masterdata.role_label(role)}档案：请从下拉中选择已有档案，"
            f"或勾选“未匹配时自动建档”。",
        )

    cid = job["cid"]
    if cid:
        contract = get_scoped_or_404(Contract, cid)
        old_party = (contract.customer_id, contract.supplier_id)
        if data["contract_no"] and data["contract_no"] != contract.contract_no:
            if repo.exists_by_no(data["contract_no"], exclude_id=cid):
                return _apply_result(
                    back, f"合同编号 {data['contract_no']} 已被占用，请修改后再保存。")
        if not data["contract_no"]:
            data["contract_no"] = contract.contract_no
        for key, value in data.items():
            setattr(contract, key, value)
        contract.status = data["status"] or contract.status or "pending"
        if contract.owner_id:
            contract.owner_name = user_name(contract.owner_id, "")
        contract.extra_info = (request.form.get("extra_info") or "").strip() or None
        masterdata_service.freeze_snapshot(
            contract, force=((contract.customer_id, contract.supplier_id) != old_party))
    else:
        if not data["contract_no"]:
            data["contract_no"] = rules.next_contract_no(
                repo.numbers_with_prefix(f"HT-{date.today().year}-"))
        if repo.exists_by_no(data["contract_no"]):
            return _apply_result(
                back, f"合同编号 {data['contract_no']} 已被占用，请修改后再保存。")
        contract = Contract(**data)
        contract.status = data["status"] or "pending"
        contract.owner_id = data["owner_id"] or current_user.id
        contract.owner_name = user_name(contract.owner_id)
        contract.dept_id = current_user.dept_id
        contract.extra_info = (request.form.get("extra_info") or "").strip() or None
        db.session.add(contract)
        db.session.flush()
        masterdata_service.freeze_snapshot(contract, force=True)
        repo.add_status_log(contract.id, None, contract.status, current_user.id, user_name())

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
        back, redirect_url=url_for("contracts.contract_detail", cid=contract.id))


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
        mapped = {}
        for header, value in row.items():
            key = svc.IMPORT_MAP.get((header or "").strip())
            if key:
                mapped[key] = (value or "").strip()
        try:
            _contract, err = svc.import_row(mapped, current_user, user_map)
            if err:
                skipped += 1
                errors.append(f"第 {idx} 行：{err}")
            else:
                if mapped.get("sign_date") and parse_cn_date(mapped.get("sign_date")) is None:
                    errors.append(f"第 {idx} 行：签订日无法解析，已留空")
                ok += 1
        except Exception as e:  # noqa: BLE001
            skipped += 1
            errors.append(f"第 {idx} 行：{e}")
    write_log("导入", "合同", "CSV", f"成功 {ok} 条 / 跳过 {skipped} 条")
    db.session.commit()
    return render_template("contract_import.html", ok=ok, skipped=skipped, errors=errors[:50])


@bp.route("/contracts/export")
@login_required
@module_permission("contract", "view")
def export_contracts():
    """导出 Excel：默认按当前筛选导出；带 ids 时只导出勾选的那几条。

    批量导出走同一条路由，避免为"导出所选"再开一个接口；
    勾选的 id 仍要过一次 apply_scope，防止改 URL 导出范围外的合同。
    """
    raw_ids = (request.args.get("ids") or "").strip()
    if raw_ids:
        id_list = [int(x) for x in raw_ids.split(",") if x.strip().isdigit()][:500]
        contracts = (
            apply_scope(Contract.query.filter(Contract.id.in_(id_list)), Contract)
            .order_by(Contract.contract_no)
            .all()
        ) if id_list else []
        log_detail = f"批量导出所选 {len(contracts)} 条"
    else:
        contracts = repo.filtered_query(request.args).order_by(Contract.contract_no).all()
        log_detail = f"按筛选导出 {len(contracts)} 条"
    # 自定义字段列与台账一致：启用字段全部导出，不只勾了「列表显示」的那几个
    fields = custom_field_service.form_fields(custom_field_service.BIZ_CONTRACT)
    values_map = (custom_field_service.values_map(
        custom_field_service.BIZ_CONTRACT, [c.id for c in contracts]) if fields else {})
    stream = export_contracts_xlsx(contracts, fields, values_map)
    write_log("导出", "合同", "Excel", log_detail)
    db.session.commit()
    return send_file(stream, as_attachment=True,
                     download_name=f"合同台账_{date.today():%Y%m%d}.xlsx")


@bp.route("/contracts/dashboard")
@login_required
@module_permission("contract", "view")
def contract_dashboard():
    rows = repo.scoped_contracts()
    raw_status = Counter(c.status for c in rows)
    status_count = [
        (value, rules.STATUS_LABELS.get(value, value), n)
        for value, n in raw_status.most_common()
    ]
    region_count = Counter((c.region or "未填写") for c in rows)
    month_count = Counter(
        c.sign_date.strftime("%Y-%m") for c in rows if c.sign_date
    )
    return render_template(
        "contract_dashboard.html",
        total=len(rows),
        amount=money.sum_of(c.amount for c in rows),
        status_count=status_count,
        region_count=region_count.most_common(10),
        month_count=sorted(month_count.items())[-12:],
    )
