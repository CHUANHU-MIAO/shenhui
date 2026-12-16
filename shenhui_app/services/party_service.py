"""客户 ↔ 供应商双身份：同一家单位既是客户又是供应商时的关联与联动。

设计取舍（方案甲）：
- 保留 customers / suppliers 两张表，不合并成"往来单位"——两边编号规则、
  责任人、完备度口径本来就不同，合并要动所有外键和历史数据；
- 用 party_links 一条记录表达"同一主体"，任一方向都能查；
- 关联时复制一份档案，之后**身份类字段（名称/信用代码/地址/地区）双向同步**，
  避免两家档案各存一个名字、越用越不一致（这正是"数据同源"要解决的问题）；
- 解除关联只删关联行，档案都保留，历史合同不受影响。
"""
from domain import masterdata
from extensions import db
from models import Customer, PartyLink, Supplier
from utils.audit import write_log
from utils.people import user_name

# 双向同步的身份字段：改了一边，另一边跟着改（合同快照仍按原规则置为待核对）
IDENTITY_FIELDS = ("name", "credit_code", "address", "region")


# ---------------------------------------------------------------- 查询

def supplier_of(customer):
    """客户关联的供应商档案（没有则 None）。"""
    if customer is None:
        return None
    link = PartyLink.query.filter_by(customer_id=customer.id).first()
    return link.supplier if link else None


def customer_of(supplier):
    """供应商关联的客户档案（没有则 None）。"""
    if supplier is None:
        return None
    link = PartyLink.query.filter_by(supplier_id=supplier.id).first()
    return link.customer if link else None


def _link(customer_id, supplier_id, actor):
    link = PartyLink(
        customer_id=customer_id,
        supplier_id=supplier_id,
        created_by=getattr(actor, "id", None),
        created_name=user_name(getattr(actor, "id", None), ""),
    )
    db.session.add(link)
    return link


# ---------------------------------------------------------------- 建关联

def _primary_contact(customer):
    contacts = getattr(customer, "contacts", None) or []
    for contact in contacts:
        if getattr(contact, "is_primary", False):
            return contact
    return contacts[0] if contacts else None


def _supplier_data_from_customer(customer):
    contact = _primary_contact(customer)
    return {
        "name": customer.name,
        "credit_code": customer.credit_code or "",
        "address": customer.address or "",
        "region": customer.region or "",
        "contact": getattr(contact, "name", "") or "",
        "phone": getattr(contact, "phone", "") or "",
        "status": "合作中",
        "owner_id": customer.owner_id,
        "owner_name": customer.owner_name or user_name(customer.owner_id, ""),
        "dept_id": customer.dept_id,
        "remark": f"由客户档案 {customer.customer_no} 关联建立",
        "data_source": "客户兼供应商",
    }


def _customer_data_from_supplier(supplier):
    return {
        "name": supplier.name,
        "credit_code": supplier.credit_code or "",
        "address": supplier.address or "",
        "region": supplier.region or "",
        "status": "合作中",
        "level": "B",
        "owner_id": supplier.owner_id,
        "owner_name": supplier.owner_name or user_name(supplier.owner_id, ""),
        "dept_id": supplier.dept_id,
        "remark": f"由供应商档案 {supplier.supplier_no} 关联建立",
    }


def _next_supplier_no():
    from datetime import date

    from domain import supplier as supplier_rules
    from repositories import supplier_repo

    return supplier_rules.next_supplier_no(
        supplier_repo.numbers_with_prefix(f"GYS-{date.today().year}-"))


def _next_customer_no():
    from datetime import date

    from domain import customer as customer_rules
    from repositories import customer_repo

    return customer_rules.next_customer_no(
        customer_repo.numbers_with_prefix(f"KH-{date.today().year}-"))


def ensure_supplier(customer, actor):
    """客户勾选"同时是供应商"时调用：能复用已有供应商档案就只建关联。

    复用规则：信用代码相同，或名称归一后指向同一主体。
    返回 (supplier, created)。
    """
    existing = supplier_of(customer)
    if existing is not None:
        return existing, False

    data = _supplier_data_from_customer(customer)
    target = _find_supplier(data.get("credit_code"), data.get("name"))
    if target is not None:
        _link(customer.id, target.id, actor)
        write_log("关联主数据", "客户", customer.customer_no,
                  f"关联已有供应商档案 {target.supplier_no}（{target.name}）")
        return target, False

    supplier = Supplier(supplier_no=_next_supplier_no(), **data)
    db.session.add(supplier)
    db.session.flush()
    _link(customer.id, supplier.id, actor)
    write_log("关联主数据", "客户", customer.customer_no,
              f"同步建立供应商档案 {supplier.supplier_no}")
    return supplier, True


class PartyPermissionError(Exception):
    """双身份联动缺少客户侧操作权限或目标客户越出可编辑范围。"""


def _actor_can_edit_customers(actor):
    """复审 P0-3：双身份联动必须有 customer.edit 权限。

    供应商链路（suppliers.edit → 勾选"同时作为客户"）此前完全绕过
    ``customer.edit`` 与客户数据范围——仅持 supplier.edit 的账号可借
    联动匹配/改写全库客户主数据。
    """
    from flask_login import current_user
    user = actor or (current_user if current_user else None)
    if user is None or not getattr(user, "is_authenticated", False):
        raise PartyPermissionError("双身份联动需要登录账号")
    try:
        if not user.has_permission("customer", "edit"):
            raise PartyPermissionError(
                "无客户编辑权限（customer.edit），不能建立/同步双身份关联")
        return user
    except PartyPermissionError:
        raise
    except Exception:
        raise PartyPermissionError("双身份联动权限校验失败")


def ensure_customer(supplier, actor):
    """供应商勾选"同时是客户"时调用，逻辑与 ensure_supplier 对称。

    2026-12-16 复审修复（P0-3）：入口强制 ``customer.edit`` 权限；
    匹配已有客户只匹配**当前账号可见范围**内的客户；新建客户受客户
    建档权限约束。越权抛 ``PartyPermissionError``（调用方转译为 403）。
    """
    user = _actor_can_edit_customers(actor)
    existing = customer_of(supplier)
    if existing is not None:
        return existing, False

    data = _customer_data_from_supplier(supplier)
    from utils.context_factory import build_permission_context
    from utils.customer_scope import visible_customer_query
    ctx = build_permission_context(user)
    q = visible_customer_query(user)
    code = (data.get("credit_code") or "").strip()
    name = (data.get("name") or "").strip()
    from sqlalchemy import or_
    target = None
    if code or name:
        conds = []
        if code:
            conds.append(Customer.credit_code == code)
        if name:
            conds.append(Customer.name == name)
        target = q.filter(or_(*conds)).first()
    if target is not None:
        _link(target.id, supplier.id, actor)
        write_log("关联主数据", "供应商", supplier.supplier_no,
                  f"关联已有客户档案 {target.customer_no}（{target.name}）")
        return target, False

    customer = Customer(customer_no=_next_customer_no(), **data)
    db.session.add(customer)
    db.session.flush()
    _link(customer.id, supplier.id, actor)
    write_log("关联主数据", "供应商", supplier.supplier_no,
              f"同步建立客户档案 {customer.customer_no}")
    return customer, True


def _find_supplier(credit_code, name):
    code = (credit_code or "").strip()
    if code:
        hit = Supplier.query.filter_by(credit_code=code).first()
        if hit is not None:
            return hit
    key = masterdata.name_key(name)
    if not key:
        return None
    for row in Supplier.query.limit(500).all():
        if masterdata.same_party_name(row.name, name):
            return row
    return None


def _find_customer(credit_code, name):
    """按信用代码 / 名称归一匹配已有客户档案；匹配不上返回 None。

    软删收口（D17 家族）：逻辑删除的客户不得再被匹配成「已有档案」而挂上新关联
    （否则供应商会关联到一条已删除的客户，两处读路径都点不开）。
    """
    code = (credit_code or "").strip()
    if code:
        hit = Customer.query.filter(
            Customer.is_deleted.is_(False),
            Customer.credit_code == code,
        ).first()
        if hit is not None:
            return hit
    key = masterdata.name_key(name)
    if not key:
        return None
    for row in Customer.query.filter(Customer.is_deleted.is_(False)).limit(500).all():
        if masterdata.same_party_name(row.name, name):
            return row
    return None


def unlink(link, actor=None):
    """解除关联：只删关联行，两个档案都保留。"""
    if link is None:
        return False
    db.session.delete(link)
    write_log("解除关联", "主数据", link.customer_id,
              f"客户 #{link.customer_id} 与供应商 #{link.supplier_id} 解除关联")
    return True


# ---------------------------------------------------------------- 改名同步

def _sync_fields(source, target, source_label, target_label):
    """把身份字段从 source 同步到 target，并写操作日志。"""
    changed = []
    for field in IDENTITY_FIELDS:
        before = getattr(target, field, None) or ""
        after = getattr(source, field, None) or ""
        if before != after:
            setattr(target, field, after)
            changed.append(field)
    if not changed:
        return []
    write_log("同步主数据", source_label, getattr(source, "id", ""),
              f"{'、'.join(changed)} 同步至{target_label} {getattr(target, 'name', '')}")
    return changed


def sync_to_supplier(customer):
    """客户档案身份字段改动后，同步到关联的供应商档案。"""
    supplier = supplier_of(customer)
    if supplier is None:
        return []
    return _sync_fields(customer, supplier, "客户", "供应商档案")


def sync_to_customer(supplier, actor=None):
    """供应商档案身份字段改动后，同步到关联的客户档案。

    复审 P0-3：写客户主数据必须有 ``customer.edit`` 权限且目标客户在
    可编辑范围内；越权抛 ``PartyPermissionError``（不改客户数据）。
    """
    customer = customer_of(supplier)
    if customer is None:
        return []
    from services.customer_scope_guard import can_edit_customer_record
    if not can_edit_customer_record(actor, customer):
        raise PartyPermissionError(
            f"无权编辑客户「{customer.name}」的主数据，双身份同步已阻止")
    return _sync_fields(supplier, customer, "供应商", "客户档案")
