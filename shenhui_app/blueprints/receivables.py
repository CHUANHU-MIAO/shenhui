"""应收账龄表现层（阶段 8 / M1，M2 发票 OCR）：接参数、调服务、渲染。"""
import threading
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, jsonify, redirect, render_template,
    request, send_file, url_for,
)
from flask_login import current_user, login_required

from decorators import module_permission
from models import Contract, Attachment
from services import receivable_service as svc
from services.customer_service import ValidationError
from utils.scope import get_scoped_or_404
from utils import ai_jobs, money
from utils.attachments import save_attachment_from_path, resolve_path
from utils.audit import write_log
from services import invoice_ocr_service as invoice_ocr

bp = Blueprint("receivables", __name__)


@bp.route("/receivables")
@login_required
@module_permission("contract", "view")
def aging_report():
    summary = svc.aging_summary()
    # Decimal 不能用 Python/Jinja 的 sum（从 int 0 起加会抛类型错误），显式给零值起点
    total_balance = sum(summary.values(), start=money.ZERO) if summary else money.ZERO
    # 「无到期日」单独给模板（未逾期卡上做副标注），不占一张统计卡：
    # 7 张卡在 4 列栅格里会排成 4+3，最后一行留白很难看
    no_due = summary.get("无到期日", money.ZERO)
    cards = [(k, v) for k, v in summary.items() if k != "无到期日"]
    return render_template(
        "receivable_list.html",
        rows=svc.list_receivables(),
        summary=summary,
        cards=cards,
        no_due=no_due,
        total_balance=total_balance,
    )


@bp.route("/receivables/payment/new", methods=["GET", "POST"])
@login_required
@module_permission("contract", "edit")
def new_payment():
    contracts = svc.repo.scoped_contracts()
    if request.method == "GET":
        return render_template(
            "receivable_payment_form.html", contracts=contracts,
            default_no=svc.repo.next_payment_no(),
        )
    data = request.form.to_dict()
    try:
        contract = get_scoped_or_404(Contract, int(data.get("contract_id", 0)))
        payment = svc.record_payment(contract, data, current_user)
    except ValidationError as e:
        flash(e.message, "error")
        return render_template(
            "receivable_payment_form.html", contracts=contracts,
            default_no=svc.repo.next_payment_no(), form=data,
        )
    flash(f"收款 {payment.payment_no} 已登记，应收余额已实时更新", "success")
    return redirect(url_for("receivables.aging_report"))


@bp.route("/receivables/invoice/new", methods=["GET", "POST"])
@login_required
@module_permission("contract", "edit")
def new_invoice():
    contracts = svc.repo.scoped_contracts()
    if request.method == "GET":
        return render_template(
            "receivable_invoice_form.html", contracts=contracts,
            default_no=svc.repo.next_invoice_no(),
        )
    data = request.form.to_dict()
    contract_ids = [int(x) for x in request.form.getlist("contract_ids") if x.isdigit()]
    try:
        invoice = svc.record_invoice(data, contract_ids, current_user)
    except ValidationError as e:
        flash(e.message, "error")
        return render_template(
            "receivable_invoice_form.html", contracts=contracts,
            default_no=svc.repo.next_invoice_no(), form=data,
        )
    flash(f"发票 {invoice.invoice_no} 已登记，关联 {len(contract_ids)} 份合同", "success")
    return redirect(url_for("receivables.aging_report"))


# ---------------------------------------------------------------- M2 发票 OCR 联动
# 上传发票 → OCR 识别 → 对话模型抽字段 → 人工确认关联合同 → 写库（AI 只建议）。

def _run_invoice_ocr_job(app, job_id):
    with app.app_context():
        job = ai_jobs.get(job_id)
        if job is None:
            return
        from utils.ai_ocr import AiError

        def on_stage(stage, message, **meta):
            ai_jobs.update(job_id, stage=stage, message=message, **meta)

        try:
            fields, raw = invoice_ocr.recognize(
                job["source_path"], filename=job["filename"], on_stage=on_stage,
            )
            ai_jobs.update(job_id, stage="done", message="识别完成", progress=100,
                           fields=fields, raw=(raw or "")[:2000])
            write_log("AI识别", "发票", "发票OCR", f"{job['filename']} 识别完成，待人工核对",
                      operator=job["user_name"], ip="本机")
            db_commit()
        except AiError as exc:
            ai_jobs.update(job_id, stage="error", message=str(exc), error=str(exc))
            write_log("AI识别失败", "发票", "发票OCR", f"{job['filename']}：{exc}",
                      result="失败", operator=job["user_name"], ip="本机")
            db_commit()
        except Exception as exc:  # noqa: BLE001
            message = f"识别出错：{exc}"
            ai_jobs.update(job_id, stage="error", message=message, error=message)
            db_commit()
        finally:
            from extensions import db
            db.session.remove()


def db_commit():
    from extensions import db
    db.session.commit()


@bp.route("/receivables/invoice/ocr")
@login_required
@module_permission("contract", "edit")
def invoice_ocr_page():
    from utils.ai_ocr import ai_config, ocr_config
    achat, aocr = ai_config(), ocr_config()
    return render_template(
        "receivable_invoice_ocr.html",
        ai_status={
            "ready": bool(achat["enabled"] and achat["api_key"] and aocr["api_key"]),
            "enabled": achat["enabled"],
            "chat_key": bool(achat["api_key"]),
            "ocr_key": bool(aocr["api_key"]),
        },
    )


@bp.route("/receivables/invoice/ocr/start", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def invoice_ocr_start():
    if not invoice_ocr.is_ready():
        return jsonify(ok=False, error="AI 识别未就绪，请让超级管理员在系统设置中配置 OCR 与对话 API。")
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify(ok=False, error="请选择发票文件。")
    from utils.ai_ocr import AiError, store_temp_file, preview_kind
    try:
        temp_path, filename = store_temp_file(file)
    except AiError as exc:
        return jsonify(ok=False, error=str(exc))
    job_id = ai_jobs.create(
        user_id=current_user.id,
        user_name=current_user.real_name or current_user.username,
        cid=None, aid=None, temp_path=temp_path, source_path=str(temp_path),
        filename=filename, mime=file.mimetype or "", preview_kind=preview_kind(filename),
    )
    app = current_app._get_current_object()
    threading.Thread(target=_run_invoice_ocr_job, args=(app, job_id), daemon=True).start()
    return jsonify(
        ok=True, job_id=job_id, filename=filename,
        status_url=url_for("receivables.invoice_ocr_status", job_id=job_id),
        discard_url=url_for("receivables.invoice_ocr_discard", job_id=job_id),
    )


@bp.route("/receivables/invoice/ocr/status/<job_id>")
@login_required
def invoice_ocr_status(job_id):
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    payload = {
        "stage": job["stage"], "message": job["message"], "progress": job["progress"],
        "error": job["error"], "filename": job["filename"],
    }
    if job["stage"] == "done":
        contracts = svc.repo.scoped_contracts()
        payload.update(
            fields=job["fields"],
            contracts=[{"id": c.id, "label": f"{c.contract_no} · {c.name}"} for c in contracts],
        )
    return jsonify(ok=True, **payload)


@bp.route("/receivables/invoice/ocr/discard/<job_id>", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def invoice_ocr_discard(job_id):
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    ai_jobs.remove(job_id)
    return jsonify(ok=True)


@bp.route("/receivables/invoice/ocr/apply/<job_id>", methods=["POST"])
@login_required
@module_permission("contract", "edit")
def invoice_ocr_apply(job_id):
    """人工核对后写库：走 receivable_service，保存发票并关联合同。"""
    job = ai_jobs.get(job_id)
    if job is None or job["user_id"] != current_user.id:
        abort(404)
    if job["stage"] != "done":
        flash("识别尚未完成，请稍候。", "error")
        return redirect(url_for("receivables.invoice_ocr_page"))

    data = request.form.to_dict()
    contract_ids = [int(x) for x in request.form.getlist("contract_ids") if x.isdigit()]
    data["source"] = "ai"
    try:
        invoice = svc.record_invoice(data, contract_ids, current_user, source="ai")
    except ValidationError as e:
        flash(e.message, "error")
        return redirect(url_for("receivables.invoice_ocr_page"))

    if job["temp_path"]:
        try:
            att = save_attachment_from_path(
                job["temp_path"], job["filename"], job["mime"], "invoice", invoice.id,
                current_user.id,
            )
            if att:
                write_log("上传附件", "发票", invoice.invoice_no, att.original_name)
        except ValueError as exc:
            from extensions import db
            db.session.rollback()
            flash(f"附件保存失败：{exc}", "error")
            return redirect(url_for("receivables.aging_report"))

    write_log("AI录入", "发票", invoice.invoice_no, f"{job['filename']} 人工核对后保存")
    from extensions import db
    db.session.commit()
    ai_jobs.remove(job_id)
    flash(f"发票 {invoice.invoice_no} 已登记，关联 {len(contract_ids)} 份合同", "success")
    return redirect(url_for("receivables.aging_report"))
