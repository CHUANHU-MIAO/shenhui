"""工作台：待办卷宗、到期提醒、本月新增、存储占用。"""
from datetime import date, timedelta

from flask import Blueprint, render_template
from flask_login import login_required

from config import DATA_DIR
from extensions import db
from models import Contract, ExpiryItem, CustomerFollowup, Customer
from utils.scope import apply_scope

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@login_required
def index():
    today = date.today()
    horizon = today + timedelta(days=30)

    contracts = (
        apply_scope(
            Contract.query.filter(
                Contract.status.in_(["pending", "active"]),
                Contract.end_date.isnot(None),
                Contract.end_date <= horizon,
            ),
            Contract,
        )
        .order_by(Contract.end_date.asc())
        .limit(20)
        .all()
    )
    expiries = (
        apply_scope(
            ExpiryItem.query.filter(
                ExpiryItem.status != "已作废",
                ExpiryItem.expiry_date.isnot(None),
                ExpiryItem.expiry_date <= horizon,
            ),
            ExpiryItem,
        )
        .order_by(ExpiryItem.expiry_date.asc())
        .limit(20)
        .all()
    )
    followups = (
        CustomerFollowup.query.filter(
            CustomerFollowup.next_date.isnot(None),
            CustomerFollowup.next_date <= today + timedelta(days=7),
        )
        .order_by(CustomerFollowup.next_date.asc())
        .limit(20)
        .all()
    )

    todos = []
    for c in contracts:
        todos.append(
            {
                "type": "合同",
                "label": c.display_status,
                "title": c.name,
                "meta": f"{c.contract_no} · 到期 {c.end_date}",
                "days": c.remaining_days,
                "url": f"/contracts/{c.id}",
            }
        )
    for e in expiries:
        todos.append(
            {
                "type": "时效文件",
                "label": e.category,
                "title": e.name,
                "meta": f"有效期至 {e.expiry_date}",
                "days": e.remaining_days,
                "url": f"/expiry/{e.id}",
            }
        )
    for f in followups:
        todos.append(
            {
                "type": "客户跟进",
                "label": "待跟进",
                "title": f.customer.name if f.customer else "客户",
                "meta": f"下次跟进 {f.next_date}",
                "days": (f.next_date - today).days,
                "url": f"/customers/{f.customer_id}",
            }
        )
    todos.sort(key=lambda x: x["days"] if x["days"] is not None else 9999)

    total_contracts = apply_scope(Contract.query, Contract).count()
    total_expiry = apply_scope(
        ExpiryItem.query.filter(ExpiryItem.status != "已作废"), ExpiryItem
    ).count()
    total_customers = apply_scope(Customer.query, Customer).count()
    month_prefix = today.strftime("%Y-%m")

    try:
        usage = sum(
            p.stat().st_size
            for p in DATA_DIR.rglob("*")
            if p.is_file()
        )
        usage_mb = round(usage / 1024 / 1024, 1)
    except OSError:
        usage_mb = 0

    return render_template(
        "dashboard.html",
        todos=todos,
        total_contracts=total_contracts,
        total_expiry=total_expiry,
        total_customers=total_customers,
        month_contracts=Contract.query.filter(
            Contract.created_at >= month_prefix + "-01"
        ).count(),
        month_customers=Customer.query.filter(
            Customer.created_at >= month_prefix + "-01"
        ).count(),
        usage_mb=usage_mb,
    )
