"""供应商数据仓：查询/判重/编号，口径与客户数据仓一致。"""
from extensions import db
from models import Supplier, User, Dept
from utils.scope import apply_scope


def list_query(q="", status="", category=""):
    query = apply_scope(Supplier.query, Supplier)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Supplier.name.ilike(like)) | (Supplier.supplier_no.ilike(like))
            | (Supplier.credit_code.ilike(like)) | (Supplier.contact.ilike(like))
        )
    if status:
        query = query.filter(Supplier.status == status)
    if category:
        query = query.filter(Supplier.category == category)
    return query


def get_by_id(sid):
    return db.session.get(Supplier, sid)


def exists_by_no(supplier_no, exclude_id=None):
    q = Supplier.query.filter(Supplier.supplier_no == supplier_no)
    if exclude_id is not None:
        q = q.filter(Supplier.id != exclude_id)
    return q.first() is not None


def exists_by_credit_code(code, exclude_id=None):
    if not code:
        return False
    q = Supplier.query.filter(Supplier.credit_code == code)
    if exclude_id is not None:
        q = q.filter(Supplier.id != exclude_id)
    return q.first() is not None


def numbers_with_prefix(prefix):
    return [r.supplier_no for r in Supplier.query.filter(
        Supplier.supplier_no.like(prefix + "%")
    ).all()]


def name_index():
    """(id, name) 全量名称，供归一化匹配使用（主数据规模小，走内存匹配）。"""
    return Supplier.query.with_entities(Supplier.id, Supplier.name).all()


def add(supplier):
    from extensions import db

    db.session.add(supplier)
    return supplier


def active_users():
    return User.query.filter_by(status="启用").all()


def active_depts():
    return Dept.query.filter_by(status="启用").order_by(Dept.sort).all()


def categories():
    """已有供应商分类，供表单下拉复用，避免自由输入产生同义分类。"""
    rows = Supplier.query.with_entities(Supplier.category).distinct().all()
    return sorted({r[0] for r in rows if r[0]})
