"""产品大类选项目录服务（2026-12-18）。

* 目录存 ``product_categories``：字段管理「产品大类」页签维护，记录添加人/来源；
* 客户表 ``customers.product_category`` 仍保存名称文本，旧列表/公共池筛选不改；
* 业务员登记/编辑客户时若填写目录外的新值：
    - 表单路径带 ``confirm_add_product_category``：True 才自动新增并记为
      「业务员新增」+ 当前登录人；False 直接拒绝并提示确认；
    - 直接服务调用/导入不带该键（None）时兼容旧调用，自动补录目录（来源按管理员维护）。
* 停用选项不再出现在登记搜索候选；历史客户已填的停用值在未改动时允许保留。
* 写入只 flush 不 commit，跟随客户保存/管理页动作的事务。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from sqlalchemy import func

from extensions import db
from models import Customer, ProductCategory
from utils.audit import write_log

SOURCE_ADMIN = "管理员维护"
SOURCE_SALES = "业务员新增"
SOURCE_LEGACY = "存量数据"


class ProductCategoryError(ValueError):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def normalize_name(raw):
    text = unicodedata.normalize("NFKC", str(raw or ""))
    return re.sub(r"\s+", " ", text).strip()


def validate_name(raw):
    name = normalize_name(raw)
    if not name:
        raise ProductCategoryError("产品大类名称必填")
    if len(name) > 64:
        raise ProductCategoryError("产品大类名称不要超过 64 个字")
    return name


def _actor_name(actor):
    if actor is None:
        return "系统"
    return (getattr(actor, "real_name", None)
            or getattr(actor, "username", None)
            or f"#{getattr(actor, 'id', '')}")


def list_all():
    return ProductCategory.query.order_by(ProductCategory.id.asc()).all()


def enabled_names():
    return [row.name for row in list_all() if row.status == "启用"]


def get_by_name(raw):
    name = normalize_name(raw)
    if not name:
        return None
    return ProductCategory.query.filter_by(name=name).first()


def usage_counts():
    """未删除客户中各产品大类的使用数量（按规范化名称汇总）。"""
    rows = (db.session.query(Customer.product_category, func.count(Customer.id))
            .filter(Customer.is_deleted.is_(False),
                    Customer.product_category.isnot(None),
                    Customer.product_category != "")
            .group_by(Customer.product_category).all())
    out = {}
    for name, count in rows:
        key = normalize_name(name)
        if key:
            out[key] = out.get(key, 0) + int(count)
    return out


def picker_data(current=""):
    return {"options": enabled_names(), "current": normalize_name(current or "")}


def create_category(name, actor=None, source=SOURCE_ADMIN):
    name = validate_name(name)
    if get_by_name(name) is not None:
        raise ProductCategoryError(f"产品大类「{name}」已存在")
    now = datetime.now()
    row = ProductCategory(
        name=name, status="启用", source=source,
        created_by_id=getattr(actor, "id", None),
        created_by_name=_actor_name(actor),
        created_at=now, updated_at=now,
    )
    db.session.add(row)
    db.session.flush()
    write_log("新增产品大类", "产品大类", name,
              f"来源：{source}；添加人：{_actor_name(actor)}",
              operator=_actor_name(actor))
    return row


def rename_category(row, new_name, actor=None):
    if row is None:
        raise ProductCategoryError("产品大类不存在")
    name = validate_name(new_name)
    if name == row.name:
        return row
    other = get_by_name(name)
    if other is not None and other.id != row.id:
        raise ProductCategoryError(f"产品大类「{name}」已存在")
    old = row.name
    changed = (Customer.query.filter(Customer.product_category == old)
               .update({"product_category": name}, synchronize_session=False))
    row.name = name
    row.updated_at = datetime.now()
    write_log("重命名产品大类", "产品大类", name,
              f"{old} → {name}（已同步 {changed} 家客户）",
              operator=_actor_name(actor))
    db.session.flush()
    return row


def toggle_category(row, actor=None):
    if row is None:
        raise ProductCategoryError("产品大类不存在")
    row.status = "停用" if row.status == "启用" else "启用"
    row.updated_at = datetime.now()
    write_log("切换产品大类状态", "产品大类", row.name, row.status,
              operator=_actor_name(actor))
    db.session.flush()
    return row


def delete_category(row, actor=None):
    if row is None:
        raise ProductCategoryError("产品大类不存在")
    used = Customer.query.filter(Customer.product_category == row.name).count()
    if used > 0:
        raise ProductCategoryError(
            f"仍有 {used} 家客户使用「{row.name}」，不能删除；可改为停用，历史值保留")
    name = row.name
    db.session.delete(row)
    write_log("删除产品大类", "产品大类", name, "无客户使用",
              operator=_actor_name(actor))
    db.session.flush()


def resolve_for_customer(value, actor=None, confirmed=None, current_value=None):
    """登记/编辑客户时解析产品大类；返回规范后的文本。

    confirmed：True=已确认新增（业务员）；False=表单未确认（新值拒绝）；
    None=非表单旧调用/导入，兼容自动补录目录。
    """
    name = validate_name(value) if normalize_name(value) else ""
    if not name:
        return ""
    row = get_by_name(name)
    if row is not None:
        if row.status == "启用":
            return row.name
        if current_value and normalize_name(current_value) == row.name:
            return row.name
        raise ProductCategoryError(
            f"产品大类「{name}」已停用，请选择其他产品大类或联系管理员启用")
    if confirmed is False:
        raise ProductCategoryError(
            f"产品大类「{name}」不在现有选项中，请确认是否新增到产品大类字段")
    source = SOURCE_SALES if confirmed is True else SOURCE_ADMIN
    row = create_category(name, actor, source=source)
    return row.name
