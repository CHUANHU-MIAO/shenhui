"""供应商应用服务：建档、编辑的用例编排。

规则在 domain/supplier.py，存取在 repositories/supplier_repo.py；
与客户服务保持同一套校验口径（编号唯一、信用代码唯一）。
"""
from datetime import date

from domain import supplier as rules
from extensions import db
from models import Supplier
from repositories import supplier_repo as repo
from services.customer_service import ValidationError
from utils.audit import write_log
from utils.people import user_name


def build_supplier(data, actor, source="手工"):
    entity = Supplier(**data)
    entity.status = rules.default_status(data.get("status"))
    if not entity.owner_id:
        entity.owner_id = actor.id
    if not entity.owner_name:
        entity.owner_name = user_name(entity.owner_id)
    if not entity.dept_id:
        entity.dept_id = actor.dept_id
    if not entity.data_source:
        entity.data_source = source
    return entity


def next_no():
    return rules.next_supplier_no(repo.numbers_with_prefix(f"GYS-{date.today().year}-"))


def create_supplier(data, actor, source="手工"):
    also_customer = bool(data.pop("also_customer", False))
    if not data.get("name"):
        raise ValidationError("供应商名称必填", data)
    if not data.get("supplier_no"):
        data["supplier_no"] = next_no()
    if repo.exists_by_no(data["supplier_no"]):
        raise ValidationError("供应商编号已存在", data)
    code = (data.get("credit_code") or "").strip()
    if repo.exists_by_credit_code(code):
        raise ValidationError("统一社会信用代码已存在，疑似重复建档", data)

    supplier = build_supplier(data, actor, source=source)
    repo.add(supplier)
    db.session.flush()
    write_log("登记", "供应商", supplier.supplier_no, supplier.name)
    if also_customer:
        from services import party_service
        _customer, created = party_service.ensure_customer(supplier, actor)
        if created:
            write_log("关联主数据", "供应商", supplier.supplier_no, "同步建立客户档案")
    db.session.commit()
    return supplier


def update_supplier(supplier, data, actor):
    explicit = "also_customer" in data
    also_customer = bool(data.pop("also_customer", False))
    if not data.get("name"):
        raise ValidationError("供应商名称必填", data)
    # 复审"其他"项：编辑同样执行编号/信用代码查重（此前改重复编号会
    # 撞唯一约束 500，改重复信用代码会静默成功）
    new_no = (data.get("supplier_no") or "").strip()
    if new_no and new_no != supplier.supplier_no \
            and repo.exists_by_no(new_no):
        raise ValidationError("供应商编号已存在", data)
    new_code = (data.get("credit_code") or "").strip()
    if new_code and new_code != (supplier.credit_code or "") \
            and repo.exists_by_credit_code(new_code):
        raise ValidationError("统一社会信用代码已存在，疑似重复建档", data)
    for key, value in data.items():
        setattr(supplier, key, value)
    supplier.status = rules.default_status(supplier.status)
    if supplier.owner_id:
        supplier.owner_name = user_name(supplier.owner_id, supplier.owner_name or "")

    from services import party_service
    if also_customer:
        party_service.ensure_customer(supplier, actor)
    elif explicit:
        link = getattr(supplier, "party_link", None)
        if link is not None:
            party_service.unlink(link, actor)
    party_service.sync_to_customer(supplier, actor=actor)

    write_log("编辑", "供应商", supplier.supplier_no, "修改供应商档案")
    db.session.commit()
    return supplier
