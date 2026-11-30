"""应收应用服务（阶段 8 / M1）：登记收款、发票、账龄汇总。

验证点：
1. 应收余额从明细实时算，不存冗余字段
2. AI 只做识别建议，人工确认后由本层写库
3. 不修改任何既有模块核心代码（只用既有 domain/repo/service 接口）
"""
from datetime import date

from domain import receivable as rules
from domain import events
from extensions import db
from models import Invoice, Payment
from repositories import receivable_repo as repo
from services.customer_service import ValidationError
from services.transaction import atomic
from utils import money
from utils.audit import write_log
from utils.dateutil_cn import parse_cn_date


def list_receivables(today=None):
    """返回 [(contract, received, balance, aging_days, bucket)]，实时算。"""
    contracts = repo.scoped_contracts()
    payments = repo.payments_by_contract([c.id for c in contracts])
    today = today or date.today()
    result = []
    for c in contracts:
        received = money.sum_of(
            a for a, status in payments.get(c.id, []) if status == "有效")
        balance = rules.receivable_balance(c.amount, payments.get(c.id, []))
        days = rules.aging_days(c.end_date, today)
        result.append({
            "contract": c,
            "received": received,
            "balance": balance,
            "aging_days": days,
            "bucket": rules.aging_bucket(days),
        })
    result.sort(key=lambda x: (x["aging_days"] is None, -(x["aging_days"] or 0)))
    return result


def aging_summary(today=None):
    contracts = repo.scoped_contracts()
    payments = repo.payments_by_contract([c.id for c in contracts])
    return rules.aging_summary(
        [(c.id, c.amount, c.end_date) for c in contracts], payments, today
    )


def record_payment(contract, data, actor, source="manual"):
    """登记收款：显式事务 + 凭证流水 + 事件。余额不入库，实时算。"""
    if not money.is_valid(data.get("amount")):
        raise ValidationError("收款金额必须是数字")
    amount = money.to_decimal(data.get("amount"))
    if amount <= 0:
        raise ValidationError("收款金额必须大于 0")
    paid_date = parse_cn_date(data.get("paid_date")) or date.today()
    no = (data.get("payment_no") or "").strip() or repo.next_payment_no()
    if repo.exists_payment_no(no):
        raise ValidationError("收款单号已存在")

    payment = Payment(
        payment_no=no, contract_id=contract.id, amount=amount,
        paid_date=paid_date, method=(data.get("method") or "").strip(),
        source=source, remark=(data.get("remark") or "").strip(),
    )
    with atomic():
        repo.add_payment(payment)
        write_log("登记收款", "合同", contract.contract_no, f"{no} ¥{amount:.2f}")
        db.session.flush()
    events.publish(events.PAYMENT_RECORDED, {
        "payment_id": payment.id, "contract_id": contract.id, "amount": amount,
    })
    return payment


def record_invoice(data, contract_ids, actor, source="manual"):
    """登记发票：多对多关联合同，不直接改合同的"已开票"字段。"""
    if not money.is_valid(data.get("amount")):
        raise ValidationError("发票金额必须是数字")
    amount = money.to_decimal(data.get("amount"))
    no = (data.get("invoice_no") or "").strip() or repo.next_invoice_no()
    invoice = Invoice(
        invoice_no=no, title=(data.get("title") or "").strip(),
        amount=amount, invoice_date=parse_cn_date(data.get("invoice_date")),
        source=source, remark=(data.get("remark") or "").strip(),
    )
    with atomic():
        repo.add_invoice(invoice, contract_ids)
        write_log("登记发票", "发票", no, f"关联 {len(contract_ids)} 份合同 · ¥{amount:.2f}")
        db.session.flush()
    events.publish(events.INVOICE_RECORDED, {"invoice_id": invoice.id, "amount": amount})
    return invoice


def apply_ai_suggestion(fields, actor=None):
    """AI 识别结果 → 建议字段（不写库）。人工核对后由路由调 record_* 落库。

    actor 保留为可选参数仅为接口对称，AI 建议阶段无需身份。
    """
    return rules.ai_suggestion_to_fields(fields)
