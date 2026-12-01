"""全局搜索：给 Ctrl+K 命令面板提供"找东西"的数据。

口径与权限保持一致：

- 走登录态，不额外开权限——每个模块只在该用户有 ``view`` 权限时才会被搜到。
- 结果统一过 ``utils.scope.apply_scope``，越出部门/本人范围的记录不出现。
  （与列表页同一套过滤，所以"搜得到"必然"打得开"。）
- 只返回跳转所需的最小字段：标题、副标题、链接。不返回金额等业务数据，
  免得命令面板成为绕开页面权限的取数通道。
- 每个模块限量，命中即止；总量上限 20 条，命令面板一屏放得下。
"""
from flask import Blueprint, jsonify, request, url_for
from flask_login import current_user, login_required

from models import Contract, Customer, ExpiryItem, Supplier
from utils.scope import apply_scope

bp = Blueprint("search", __name__)

MAX_TOTAL = 20
PER_MODULE = {"contract": 6, "customer": 4, "supplier": 3, "expiry": 4}


def _like(value):
    """把用户输入包成 LIKE 模式，转义 % 与 _ 避免整表匹配。"""
    text = (value or "").strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{text}%"


def _hit(kind, icon, title, sub, endpoint, **params):
    return {
        "type": kind,
        "icon": icon,
        "title": title,
        "sub": sub or "",
        "url": url_for(endpoint, **params),
    }


def _search_contracts(q, limit):
    if not current_user.has_permission("contract", "view"):
        return []
    like = _like(q)
    rows = (
        apply_scope(Contract.query, Contract)
        .filter(
            Contract.contract_no.ilike(like, escape="\\")
            | Contract.name.ilike(like, escape="\\")
            | Contract.counterparty.ilike(like, escape="\\")
        )
        .order_by(Contract.updated_at.desc())
        .limit(limit)
        .all()
    )
    return [
        _hit(
            "contract", "doc", c.contract_no,
            " · ".join(x for x in (c.name, c.counterparty) if x),
            "contracts.contract_detail", cid=c.id,
        )
        for c in rows
    ]


def _search_customers(q, limit):
    if not current_user.has_permission("customer", "view"):
        return []
    rows = (
        apply_scope(Customer.query, Customer)
        .filter(Customer.name.ilike(_like(q), escape="\\"))
        .order_by(Customer.updated_at.desc())
        .limit(limit)
        .all()
    )
    return [
        _hit("customer", "org", c.name, c.region or "", "customers.customer_detail", cid=c.id)
        for c in rows
    ]


def _search_suppliers(q, limit):
    if not current_user.has_permission("supplier", "view"):
        return []
    rows = (
        apply_scope(Supplier.query, Supplier)
        .filter(Supplier.name.ilike(_like(q), escape="\\"))
        .order_by(Supplier.updated_at.desc())
        .limit(limit)
        .all()
    )
    return [
        _hit("supplier", "truck", s.name, s.region or "", "suppliers.supplier_detail", sid=s.id)
        for s in rows
    ]


def _search_expiry(q, limit):
    if not current_user.has_permission("expiry", "view"):
        return []
    like = _like(q)
    rows = (
        apply_scope(ExpiryItem.query, ExpiryItem)
        .filter(
            ExpiryItem.name.ilike(like, escape="\\")
            | ExpiryItem.cert_no.ilike(like, escape="\\")
            | ExpiryItem.holder.ilike(like, escape="\\")
        )
        .order_by(ExpiryItem.expiry_date.asc())
        .limit(limit)
        .all()
    )
    out = []
    for e in rows:
        sub = " · ".join(x for x in (e.cert_no, e.holder) if x) or (
            e.expiry_date.strftime("%Y-%m-%d") if e.expiry_date else ""
        )
        out.append(_hit("expiry", "clock", e.name, sub, "expiry.expiry_detail", iid=e.id))
    return out


@bp.route("/search")
@login_required
def global_search():
    keyword = (request.args.get("q") or "").strip()
    if len(keyword) < 1:
        return jsonify({"data": [], "q": keyword})

    data = []
    for searcher, limit in (
        (_search_contracts, PER_MODULE["contract"]),
        (_search_customers, PER_MODULE["customer"]),
        (_search_suppliers, PER_MODULE["supplier"]),
        (_search_expiry, PER_MODULE["expiry"]),
    ):
        data.extend(searcher(keyword, limit))
        if len(data) >= MAX_TOTAL:
            break

    return jsonify({"data": data[:MAX_TOTAL], "q": keyword})
