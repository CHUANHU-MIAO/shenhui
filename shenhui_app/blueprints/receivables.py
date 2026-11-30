"""应收账龄表现层（阶段 8 / M1）：接参数、调服务、渲染。"""
from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from decorators import module_permission
from models import Contract
from services import receivable_service as svc
from services.customer_service import ValidationError
from utils.scope import get_scoped_or_404

bp = Blueprint("receivables", __name__)


@bp.route("/receivables")
@login_required
@module_permission("contract", "view")
def aging_report():
    return render_template(
        "receivable_list.html",
        rows=svc.list_receivables(),
        summary=svc.aging_summary(),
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
