"""客户数据仓：所有客户相关查询/写入集中在此，路由与服务不直接写 ORM。

数据范围通过 utils.scope 统一过滤，避免越权。
"""
from extensions import db
from models import Customer, CustomerContact, CustomerFollowup, User, Dept
from utils.scope import apply_scope


def list_query(q="", ctype=""):
    # 当前无生产调用方；保留兼容入口，待确认后可随本仓库清理任务删除。
    """返回带筛选的查询对象，分页/排序由调用方决定。"""
    query = apply_scope(Customer.query, Customer)
    if q:
        query = query.filter(
            (Customer.name.ilike(f"%{q}%")) | (Customer.customer_no.ilike(f"%{q}%"))
        )
    if ctype:
        query = query.filter(Customer.type == ctype)
    return query


def get_by_id(cid):
    # 当前无生产调用方；保留兼容入口，待确认后可随本仓库清理任务删除。
    return db.session.get(Customer, cid)


def exists_by_no(customer_no, exclude_id=None):
    q = Customer.query.filter(Customer.customer_no == customer_no)
    if exclude_id is not None:
        q = q.filter(Customer.id != exclude_id)
    return q.first() is not None


def exists_by_credit_code(code, exclude_id=None):
    if not code:
        return False
    q = Customer.query.filter(Customer.credit_code == code)
    if exclude_id is not None:
        q = q.filter(Customer.id != exclude_id)
    return q.first() is not None


def numbers_with_prefix(prefix):
    return [r.customer_no for r in Customer.query.filter(
        Customer.customer_no.like(prefix + "%")
    ).all()]


def add(customer):
    from extensions import db
    db.session.add(customer)
    return customer


def active_users():
    return User.query.filter_by(status="启用").all()


def active_depts():
    return Dept.query.filter_by(status="启用").order_by(Dept.sort).all()


def contacts_of(cid):
    return CustomerContact.query.filter_by(customer_id=cid).all()


def name_index():
    """(id, name) 全量名称，供归一化匹配使用（主数据规模小，走内存匹配）。"""
    return Customer.query.filter(
        Customer.is_deleted.is_(False)
    ).with_entities(Customer.id, Customer.name).all()


def followups_of(cid):
    return CustomerFollowup.query.filter_by(customer_id=cid).all()


def get_contact(contact_id, cid=None):
    obj = db.session.get(CustomerContact, contact_id)
    if obj and (cid is None or obj.customer_id == cid):
        return obj
    return None


def get_followup(fid, cid=None):
    obj = db.session.get(CustomerFollowup, fid)
    if obj and (cid is None or obj.customer_id == cid):
        return obj
    return None


def demote_primary_contacts(changes):
    for contact, _is_primary in changes:
        contact.is_primary = False
