"""看板应用服务：待办卷宗、统计聚合。路由只取结果渲染。"""
from datetime import date, timedelta

from config import DATA_DIR, module_enabled
from domain import masterdata
from models import Contract, ExpiryItem, CustomerFollowup, Customer, Supplier
from utils.scope import apply_scope


def _masterdata_todos(limit=12):
    """主数据缺关键字段 → 首页待办，点进去就是编辑页，补齐即消失。

    交付时关掉的模块（如只卖合同、不卖供应商）不再往首页塞对应待办。
    """
    todos = []
    sources = []
    if module_enabled("customer"):
        sources.append((masterdata.PARTY_CUSTOMER, Customer, "/customers/"))
    if module_enabled("supplier"):
        sources.append((masterdata.PARTY_SUPPLIER, Supplier, "/suppliers/"))
    for role, model, url_prefix in sources:
        label = masterdata.role_label(role)
        for row in apply_scope(model.query, model).all():
            missing = masterdata.missing_labels(role, row)
            if not missing:
                continue
            todos.append({
                "type": f"{label}资料", "label": "待补全", "title": row.name,
                "meta": f"缺 {'、'.join(missing)}",
                "days": None, "url": f"{url_prefix}{row.id}",
            })
    return todos[:limit]


def _snapshot_todos(limit=8):
    """签约快照与主数据不一致：客户/供应商改名后，历史合同需要人确认是否补签。"""
    if not module_enabled("contract"):
        return []
    rows = apply_scope(
        Contract.query.filter(Contract.snapshot_stale.is_(True)), Contract
    ).limit(limit).all()
    todos = []
    for c in rows:
        snapshot = masterdata.load_snapshot(c.party_snapshot)
        todos.append({
            "type": "合同快照", "label": "待核对", "title": c.name,
            "meta": f"签约主体「{snapshot.get('name') or '—'}」与主数据「{c.party_name}」不一致",
            "days": None, "url": f"/contracts/{c.id}",
        })
    return todos


def build_dashboard():
    today = date.today()
    horizon = today + timedelta(days=30)

    contract_on = module_enabled("contract")
    expiry_on = module_enabled("expiry")
    customer_on = module_enabled("customer")

    contracts = []
    if contract_on:
        contracts = (
            apply_scope(
                Contract.query.filter(
                    Contract.status.in_(["pending", "active"]),
                    Contract.end_date.isnot(None),
                    Contract.end_date <= horizon,
                ),
                Contract,
            ).order_by(Contract.end_date.asc()).limit(20).all()
        )
    expiries = []
    if expiry_on:
        expiries = (
            apply_scope(
                ExpiryItem.query.filter(
                    ExpiryItem.status != "已作废",
                    ExpiryItem.expiry_date.isnot(None),
                    ExpiryItem.expiry_date <= horizon,
                ),
                ExpiryItem,
            ).order_by(ExpiryItem.expiry_date.asc()).limit(20).all()
        )
    followups = []
    if customer_on:
        followups = (
            CustomerFollowup.query.filter(
                CustomerFollowup.next_date.isnot(None),
                CustomerFollowup.next_date <= today + timedelta(days=7),
                # 作废（软删除）的跟进不再进入待办
                (CustomerFollowup.status.is_(None)) | (CustomerFollowup.status != "deleted"),
            ).order_by(CustomerFollowup.next_date.asc()).limit(20).all()
        )

    todos = []
    for c in contracts:
        todos.append({
            "type": "合同", "label": c.display_status, "title": c.name,
            "meta": f"{c.contract_no} · 到期 {c.end_date}",
            "days": c.remaining_days, "url": f"/contracts/{c.id}",
        })
    for e in expiries:
        todos.append({
            "type": "时效文件", "label": e.category, "title": e.name,
            "meta": f"有效期至 {e.expiry_date}",
            "days": e.remaining_days, "url": f"/expiry/{e.id}",
        })
    for f in followups:
        todos.append({
            "type": "客户跟进", "label": "待跟进",
            "title": f.customer.name if f.customer else "客户",
            "meta": f"下次跟进 {f.next_date}",
            "days": (f.next_date - today).days,
            "url": f"/customers/{f.customer_id}",
        })
    todos.sort(key=lambda x: x["days"] if x["days"] is not None else 9999)
    # 主数据治理类待办放在最后：没有到期日，但需要有人去补
    todos.extend(_masterdata_todos())
    todos.extend(_snapshot_todos())

    month_prefix = today.strftime("%Y-%m")
    try:
        usage_mb = round(sum(
            p.stat().st_size for p in DATA_DIR.rglob("*") if p.is_file()
        ) / 1024 / 1024, 1)
    except OSError:
        usage_mb = 0

    return {
        "todos": todos,
        "total_contracts": apply_scope(Contract.query, Contract).count() if contract_on else 0,
        "total_expiry": (
            apply_scope(
                ExpiryItem.query.filter(ExpiryItem.status != "已作废"), ExpiryItem
            ).count() if expiry_on else 0
        ),
        "total_customers": apply_scope(Customer.query, Customer).count() if customer_on else 0,
        "month_contracts": (
            Contract.query.filter(Contract.created_at >= month_prefix + "-01").count()
            if contract_on else 0
        ),
        "month_customers": (
            Customer.query.filter(Customer.created_at >= month_prefix + "-01").count()
            if customer_on else 0
        ),
        "usage_mb": usage_mb,
    }
