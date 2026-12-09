"""合同数据仓：筛选/分页/聚合/状态日志/查重预筛，统一在此收口。"""
from datetime import date

from extensions import db
from models import Contract, ContractStatusLog, Attachment, ExpiryItem, Customer
from sqlalchemy.orm import joinedload
from utils.dateutil_cn import parse_cn_date
from utils.scope import apply_scope


def filtered_query(args, model=Contract):
    """列表与导出共用的筛选查询，保证导出即所见。"""
    q = (args.get("q") or "").strip()
    status = (args.get("status") or "").strip()
    owner = args.get("owner_id", type=int)
    region = (args.get("region") or "").strip()
    date_from = parse_cn_date(args.get("date_from"))
    date_to = parse_cn_date(args.get("date_to"))

    # 列表每行都要显示对方主体名称与部门：预取关联，避免逐行懒加载（50 行就是 50 条 SQL）
    query = apply_scope(Contract.query, Contract).options(
        joinedload(Contract.customer), joinedload(Contract.supplier))
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Contract.name.ilike(like)) | (Contract.counterparty.ilike(like))
            | (Contract.contract_no.ilike(like))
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


def sorted_query(query, sort="end_date", reverse=False):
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
        order_by = (Contract.end_date.is_(None), Contract.end_date.asc())
    return query.order_by(*order_by if isinstance(order_by, tuple) else (order_by,))


def numbers_with_prefix(prefix):
    return [r.contract_no for r in Contract.query.filter(
        Contract.contract_no.like(prefix + "%")
    ).all()]


def exists_by_no(no, exclude_id=None):
    q = Contract.query.filter(Contract.contract_no == no)
    if exclude_id is not None:
        q = q.filter(Contract.id != exclude_id)
    return q.first() is not None


def duplicate_candidates(no, name, counterparty, prefix_len=8,
                         customer_id=None, supplier_id=None):
    """按宽松条件预筛查重候选（规则判定交给 domain.contract）。"""
    from sqlalchemy import and_, or_
    conditions = []
    prefix = (no or "").strip().upper()[:11]
    if len(prefix) >= prefix_len:
        conditions.append(Contract.contract_no.like(prefix + "%"))
    if name:
        # 主数据外键优先：客户改名后对方单位文本变了，仍应查得出重复
        party_conds = []
        if customer_id:
            party_conds.append(Contract.customer_id == customer_id)
        if supplier_id:
            party_conds.append(Contract.supplier_id == supplier_id)
        cp = (counterparty or "").strip()
        if cp:
            party_conds.append(Contract.counterparty == cp)
        if party_conds:
            conditions.append(and_(Contract.name == name.strip(), or_(*party_conds)))
    if not conditions:
        return []
    return Contract.query.filter(or_(*conditions)).limit(50).all()


def status_logs_of(cid):
    return ContractStatusLog.query.filter_by(contract_id=cid).order_by(
        ContractStatusLog.created_at.desc()
    ).all()


def add_status_log(cid, from_status, to_status, operator_id, operator_name):
    db.session.add(ContractStatusLog(
        contract_id=cid, from_status=from_status, to_status=to_status,
        operator_id=operator_id, operator_name=operator_name,
    ))


def active_attachment_biz_ids():
    return {
        a.biz_id for a in Attachment.query.filter_by(
            biz_type="contract", status="active"
        ).all()
    }


def all_customers():
    """合同对方「客户档案」下拉的候选集合。

    软删收口（D17 家族）：逻辑删除的客户（``is_deleted=True``）不得再作为
    合同的对方主体出现在选择框里 —— 否则登记时会把新合同挂到一条已删除档案上，
    「列表看不到、下拉选得中」（AGENTS §2.8 逻辑删除优先、§5.9 删除即不可见）。
    供应商没有逻辑删除列，``all_suppliers`` 无需同等过滤。
    """
    return (
        Customer.query
        .filter(Customer.is_deleted.is_(False))
        .order_by(Customer.name)
        .all()
    )


def all_suppliers():
    from models import Supplier
    return Supplier.query.order_by(Supplier.name).all()


def mark_snapshot_stale(customer_id=None, supplier_id=None):
    """主数据改名/改信用代码后，把受影响合同的快照标记为待核对（不自动改写合同）。"""
    query = Contract.query
    if customer_id:
        query = query.filter(Contract.customer_id == customer_id)
    elif supplier_id:
        query = query.filter(Contract.supplier_id == supplier_id)
    else:
        return 0
    return query.update({"snapshot_stale": True}, synchronize_session=False)


def stale_snapshot_contracts(limit=10):
    return Contract.query.filter(Contract.snapshot_stale.is_(True)).order_by(
        Contract.sign_date.desc()
    ).limit(limit).all()



def scoped_contracts():
    return apply_scope(Contract.query, Contract).all()
