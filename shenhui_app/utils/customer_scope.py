"""CRM 客户可见范围：四级分层 + 公共池脱敏。

四级权限（业务身份在 User 上，与模块角色解耦）：
- 超级管理员：全部客户（含公共池、总经理锁定）
- 总经理：全部销售部门客户
- 部门经理：本部门客户
- 普通员工：仅自己绑定的私有客户 + 公共池脱敏字段

所有客户相关接口（列表/详情/编辑/导出/移交/进展）统一走这里，
杜绝「列表看不到、改 URL 能打开」。
"""
from flask import abort
from flask_login import current_user

from config import (
    DEPT_MANAGER, GENERAL_MANAGER, SUPER_ADMIN, crm_enabled, crm_sales_dept_ids,
)
from extensions import db
from models import Customer, User


def crm_mode():
    """CRM 分级模式是否生效。关闭时所有入口沿用旧口径，保护存量部署。"""
    return crm_enabled()


def role_of(user):
    """返回 CRM 业务身份：super / gm / manager / staff。身份来自服务端会话。

    优先看角色名（四个角色里三个决定身份）；旧库里没同步角色的账号，
    回落到 is_general_manager / is_dept_manager 布尔列。
    """
    if not getattr(user, "is_authenticated", False):
        return "anon"
    role = getattr(getattr(user, "role", None), "name", None)
    if role == SUPER_ADMIN:
        return "super"
    if role == GENERAL_MANAGER or getattr(user, "is_general_manager", False):
        return "gm"
    if role == DEPT_MANAGER or getattr(user, "is_dept_manager", False):
        return "manager"
    return "staff"


def in_sales_scope(user):
    """用户是否在 CRM 销售条线范围内。

    超管与总经理恒真（总经理看全部销售部门，不因本人挂在综合部而被挡住）；
    其余按部门白名单判定。白名单为空表示不限制（未配置部门时的过渡期）。
    """
    role = role_of(user)
    if role in ("super", "gm"):
        return True
    if not crm_mode():
        return True
    allowed = crm_sales_dept_ids()
    if not allowed:
        return True
    return bool(getattr(user, "dept_id", None) and user.dept_id in allowed)


def visible_customer_query(user=None, *, include_public=True):
    """返回当前用户可见客户的查询对象（只含私有客户；公共池另走 public_query）。

    超管/总经理看全部；经理看本部门；员工只看 owner_id = 自己。
    """
    user = user or current_user
    from sqlalchemy import or_

    # 开关关闭：完全沿用旧的部门∪本人范围，且不过滤 pool（存量客户 pool 默认 private，
    # 但若历史数据被改过也不该在过渡期突然消失）。
    if not crm_mode():
        from utils.scope import apply_scope
        return apply_scope(Customer.query, Customer)

    query = Customer.query.filter(Customer.pool == "private")
    role = role_of(user)

    if role in ("super", "gm"):
        pass  # 不加部门/ owner 条件
    elif role == "manager":
        query = query.filter(Customer.dept_id == user.dept_id)
    else:  # staff / anon
        uid = getattr(user, "id", None)
        query = query.filter(Customer.owner_id == uid if uid else False)

    # 销售部门白名单：非销售部门的用户（除超管）在客户模块内什么都看不到
    allowed = crm_sales_dept_ids()
    if allowed and role != "super":
        query = query.filter(
            or_(Customer.dept_id.in_(allowed), Customer.owner_id == getattr(user, "id", -1))
        )
    return query


def customer_visible_or_404(cid, user=None):
    """取单条客户并校验可见性；越权 403，不存在 404。"""
    user = user or current_user
    customer = db.session.get(Customer, cid)
    if customer is None:
        abort(404)
    if customer.pool == "public":
        # 公共池客户用脱敏详情，不进入私有详情校验
        if not in_sales_scope(user):
            abort(403)
        return customer
    if not in_scope(customer, user):
        abort(403)
    return customer


def in_scope(customer, user=None):
    """判断单条私有客户是否对当前用户可见（含角色与部门白名单）。"""
    user = user or current_user
    role = role_of(user)
    if role == "super":
        return True
    if not crm_mode():
        # 过渡期沿用旧口径：本部门即可见（apply_scope 的语义）
        return (getattr(customer, "dept_id", None) == getattr(user, "dept_id", None)
                or getattr(customer, "owner_id", None) == getattr(user, "id", None))
    if not in_sales_scope(user):
        return False
    if role == "gm":
        return True
    if role == "manager":
        return customer.dept_id == user.dept_id
    return customer.owner_id == getattr(user, "id", None)


def can_transfer(user, customer, target=None, *, cross_dept=False):
    """移交权限：员工无；经理仅本部门内；总经理/超管可跨部门。"""
    role = role_of(user)
    if role in ("gm", "super"):
        return True
    if role != "manager":
        return False
    if not in_sales_scope(user):
        return False
    if customer.dept_id != user.dept_id:
        return False
    if target is not None and getattr(target, "dept_id", None) != user.dept_id:
        return False
    return not cross_dept


def can_release_or_lock(user):
    """释放到公共池 / 锁定公共客户：仅总经理与超管。"""
    return role_of(user) in ("gm", "super")


def can_approve_claim(user, claimant):
    """认领审批：认领人的上级部门经理、总经理、超管可批。"""
    role = role_of(user)
    if role in ("gm", "super"):
        return True
    return (
        role == "manager"
        and getattr(user, "dept_id", None)
        and getattr(claimant, "dept_id", None) == user.dept_id
    )


# ------------------------------------------------------------------ 公共客户池

PUBLIC_FIELDS = ("id", "customer_no", "name", "region")  # 服务端白名单：仅名称+地区(+编号用于认领)


def public_query(q="", region=""):
    """公共池查询：排除总经理锁定，只返回未绑定客户。"""
    query = Customer.query.filter(
        Customer.pool == "public",
        Customer.claim_status != "总经理锁定",
    )
    if q:
        query = query.filter(Customer.name.ilike(f"%{q}%"))
    if region:
        query = query.filter(Customer.region == region)
    return query


def public_masked(customer):
    """公共池脱敏序列化：字段白名单，杜绝前端 F12 绕过。"""
    return {key: getattr(customer, key, None) for key in PUBLIC_FIELDS}
