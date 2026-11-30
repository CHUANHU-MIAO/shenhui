"""合同数据仓：筛选/分页/聚合/状态日志/查重预筛，统一在此收口。"""
from datetime import date

from extensions import db
from models import Contract, ContractStatusLog, Attachment, ExpiryItem, Customer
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

    query = apply_scope(Contract.query, Contract)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Contract.name.like(like)) | (Contract.counterparty.like(like))
            | (Contract.contract_no.like(like))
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


def duplicate_candidates(no, name, counterparty, prefix_len=8):
    """按宽松条件预筛查重候选（规则判定交给 domain.contract）。"""
    from sqlalchemy import or_
    conditions = []
    prefix = (no or "").strip().upper()[:11]
    if len(prefix) >= prefix_len:
        conditions.append(Contract.contract_no.like(prefix + "%"))
    if name and counterparty:
        conditions.append(
            (Contract.name == name.strip()) & (Contract.counterparty == counterparty.strip())
        )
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
    return Customer.query.order_by(Customer.name).all()


def scoped_contracts():
    return apply_scope(Contract.query, Contract).all()
