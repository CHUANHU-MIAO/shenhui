"""看板应用服务：待办卷宗、统计聚合。路由只取结果渲染。"""
import os
import time
from datetime import date, timedelta
from decimal import Decimal

from config import DATA_DIR, module_enabled
from domain import masterdata
from models import Contract, ExpiryItem, CustomerFollowup, Customer, Supplier
from sqlalchemy.orm import joinedload, selectinload
from utils.scope import apply_scope


def _recent_months(contract_on, today, months=6):
    """近 N 个月签约额：给工作台右栏的画柱状条用。

    按 sign_date 所属月份归集（不是 created_at——补录历史合同不应算进本月业绩）。
    数据范围与列表一致，普通员工只看到自己部门与本人的合同。
    """
    if not contract_on:
        return []
    keys = []
    year, month = today.year, today.month
    for _ in range(months):
        keys.append((year, month))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    keys.reverse()

    totals = {key: Decimal("0") for key in keys}
    rows = (
        apply_scope(Contract.query, Contract)
        .with_entities(Contract.sign_date, Contract.amount)
        .all()
    )
    for sign_date, amount in rows:
        if not sign_date:
            continue
        key = (sign_date.year, sign_date.month)
        if key in totals:
            totals[key] += amount or Decimal("0")

    peak = max(totals.values()) if totals else Decimal("0")
    out = []
    for key in keys:
        amount = totals[key]
        pct = int(round(float(amount / peak) * 100)) if peak else 0
        out.append({
            "label": f"{key[1]}月",
            "amount": amount,
            "pct": max(pct, 2) if amount else 0,   # 有金额至少画 2%，否则条子贴地看不见
            "current": key == (today.year, today.month),
        })
    return out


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
        query = apply_scope(model.query, model)
        if model is Customer:
            # 缺项判定要看"有没有联系人"，不预取就是每个客户一条 SQL（实测首页 25 条）
            query = query.options(selectinload(Customer.contacts))
        for row in query.all():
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
    ).options(
        joinedload(Contract.customer), joinedload(Contract.supplier)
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
            )
            .options(joinedload(Contract.customer), joinedload(Contract.supplier))
            .order_by(Contract.end_date.asc()).limit(20).all()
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
            CustomerFollowup.query
            .options(joinedload(CustomerFollowup.customer))
            .filter(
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

    month_start = date(today.year, today.month, 1)

    contract_amount = Decimal("0")
    if contract_on:
        amounts = (
            apply_scope(Contract.query, Contract)
            .with_entities(Contract.amount)
            .all()
        )
        contract_amount = sum((a or Decimal("0")) for (a,) in amounts)

    recent_months = _recent_months(contract_on, today)

    return {
        "todos": todos,
        "recent_months": recent_months,
        "recent_total": float(sum((m["amount"] for m in recent_months), Decimal("0"))),
        "contract_amount": contract_amount,
        "contract_amount_wan": float(contract_amount / 10000) if contract_amount else 0.0,
        "total_contracts": apply_scope(Contract.query, Contract).count() if contract_on else 0,
        "total_expiry": (
            apply_scope(
                ExpiryItem.query.filter(ExpiryItem.status != "已作废"), ExpiryItem
            ).count() if expiry_on else 0
        ),
        "total_customers": apply_scope(Customer.query, Customer).count() if customer_on else 0,
        "month_contracts": (
            apply_scope(
                Contract.query.filter(Contract.created_at >= month_start), Contract
            ).count() if contract_on else 0
        ),
        "month_customers": (
            apply_scope(
                Customer.query.filter(Customer.created_at >= month_start), Customer
            ).count() if customer_on else 0
        ),
        "usage_mb": _usage_mb(),
    }


# 数据目录体积：递归遍历整个上传/备份目录，附件上万后会明显拖慢首页，
# 而磁盘占用并不需要秒级准确 —— 60 秒缓存即可。
_USAGE_CACHE = {"at": 0.0, "mb": 0.0}
_USAGE_TTL = 60.0


def _usage_mb():
    now = time.time()
    if now - _USAGE_CACHE["at"] < _USAGE_TTL:
        return _USAGE_CACHE["mb"]
    total = 0
    try:
        stack = [str(DATA_DIR)]
        while stack:
            current = stack.pop()
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
    except OSError:
        total = 0
    mb = round(total / 1024 / 1024, 1)
    _USAGE_CACHE.update(at=now, mb=mb)
    return mb
