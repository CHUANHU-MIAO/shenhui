"""应收数据仓：发票/收款存取与实时汇总查询。"""
from collections import defaultdict

from extensions import db
from models import Contract, Invoice, InvoiceContract, Payment
from utils.scope import apply_scope


def scoped_contracts():
    from sqlalchemy.orm import joinedload

    # 账龄页每行都要显示对方单位，不预取就是每个合同两条 SQL（实测 37 条）
    return apply_scope(Contract.query, Contract).options(
        joinedload(Contract.customer), joinedload(Contract.supplier)
    ).all()


def payments_by_contract(contract_ids=None):
    q = Payment.query.filter(Payment.status == "有效")
    if contract_ids is not None:
        q = q.filter(Payment.contract_id.in_(contract_ids))
    result = defaultdict(list)
    for p in q.all():
        result[p.contract_id].append((p.amount, p.status))
    return result


def invoices_for(contract_id):
    return Invoice.query.join(
        InvoiceContract, InvoiceContract.invoice_id == Invoice.id
    ).filter(
        InvoiceContract.contract_id == contract_id, Invoice.status == "有效"
    ).all()


def add_invoice(invoice, contract_ids):
    db.session.add(invoice)
    db.session.flush()
    for cid in contract_ids:
        db.session.add(InvoiceContract(invoice_id=invoice.id, contract_id=cid))
    return invoice


def add_payment(payment):
    db.session.add(payment)
    return payment


def exists_payment_no(no, exclude_id=None):
    q = Payment.query.filter(Payment.payment_no == no)
    if exclude_id is not None:
        q = q.filter(Payment.id != exclude_id)
    return q.first() is not None


def next_payment_no():
    from datetime import date
    prefix = f"SK-{date.today().year}-"
    rows = Payment.query.filter(Payment.payment_no.like(prefix + "%")).all()
    nums = []
    for r in rows:
        tail = r.payment_no[len(prefix):]
        if tail.isdigit():
            nums.append(int(tail))
    return f"{prefix}{max(nums) + 1 if nums else 1:05d}"


def next_invoice_no():
    from datetime import date
    prefix = f"FP-{date.today().year}-"
    rows = Invoice.query.filter(Invoice.invoice_no.like(prefix + "%")).all()
    nums = []
    for r in rows:
        tail = r.invoice_no[len(prefix):]
        if tail.isdigit():
            nums.append(int(tail))
    return f"{prefix}{max(nums) + 1 if nums else 1:05d}"
