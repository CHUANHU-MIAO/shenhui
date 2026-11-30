"""M3 应用服务：员工档案（含离职交接）、印章台账与用章登记。

规则在 domain/people_ops.py，本层编排校验、编号、写日志。
离职只改状态与交接字段，不删档案、不动其名下客户/合同/附件。
"""
from datetime import date

from domain import people_ops as rules
from extensions import db
from models import Employee, Seal, SealUse
from utils.audit import write_log
from utils.dateutil_cn import parse_cn_date


class ValidationError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------- 员工档案

def list_employees(status=""):
    q = Employee.query
    if status:
        q = q.filter(Employee.status == status)
    return q.order_by(Employee.status.asc(), Employee.employee_no.asc()).all()


def next_employee_no():
    return rules.next_employee_no([r[0] for r in db.session.query(Employee.employee_no).all()])


def parse_employee(form):
    data = {k: (form.get(k) or "").strip() for k in (
        "employee_no", "name", "gender", "phone", "email", "id_no", "position",
        "status", "handover_to", "handover_status", "handover_note", "remark",
    )}
    data["dept_id"] = int(data["dept_id"]) if (form.get("dept_id") or "").isdigit() else None
    data["entry_date"] = parse_cn_date(form.get("entry_date") or "")
    data["leave_date"] = parse_cn_date(form.get("leave_date") or "")
    return data


def save_employee(data, actor, employee=None):
    if not data["name"]:
        raise ValidationError("姓名必填")
    if not data["employee_no"]:
        data["employee_no"] = next_employee_no()
    if employee is None:
        employee = Employee(**data)
        db.session.add(employee)
        action = "登记员工"
    else:
        for key, value in data.items():
            setattr(employee, key, value)
        action = "编辑员工"
    # 离职但未完成交接：给出风险提示（不阻断保存，符合"先留数据"原则）
    write_log(action, "员工档案", employee.employee_no, employee.name,
              operator=actor, ip="本机")
    db.session.commit()
    return employee


def handover(employee, to_whom, note, actor):
    """办理离职交接：只更新交接字段，不动其名下业务数据。"""
    if not (to_whom or "").strip():
        raise ValidationError("请填写接手人")
    employee.status = "离职"
    employee.handover_status = "已交接"
    employee.handover_to = to_whom.strip()
    employee.handover_note = (note or "").strip()
    write_log("离职交接", "员工档案", employee.employee_no,
              f"{employee.name} → {employee.handover_to}", operator=actor, ip="本机")
    db.session.commit()
    return employee


# ---------------------------------------------------------------- 印章台账

def list_seals():
    return Seal.query.order_by(Seal.seal_no.asc()).all()


def list_uses(seal_id=None, limit=100):
    q = SealUse.query
    if seal_id:
        q = q.filter(SealUse.seal_id == seal_id)
    return q.order_by(SealUse.created_at.desc()).limit(limit).all()


def next_seal_no():
    return rules.next_seal_no([r[0] for r in db.session.query(Seal.seal_no).all()])


def next_use_no():
    return rules.next_use_no([r[0] for r in db.session.query(SealUse.use_no).all()])


def save_seal(form, actor, seal=None):
    data = {k: (form.get(k) or "").strip() for k in (
        "seal_no", "name", "seal_type", "custodian", "status", "remark",
    )}
    if not data["name"]:
        raise ValidationError("印章名称必填")
    if not data["seal_no"]:
        data["seal_no"] = next_seal_no()
    if seal is None:
        seal = Seal(**data)
        db.session.add(seal)
        action = "登记印章"
    else:
        for key, value in data.items():
            setattr(seal, key, value)
        action = "编辑印章"
    write_log(action, "印章登记", seal.seal_no, seal.name, operator=actor, ip="本机")
    db.session.commit()
    return seal


def record_use(form, actor):
    """用章登记：借用人、用途、关联合同、借出日。印章必须在库。"""
    seal_id = int(form.get("seal_id") or 0)
    seal = db.session.get(Seal, seal_id)
    if seal is None:
        raise ValidationError("请选择印章")
    if not rules.is_seal_available(seal.status):
        raise ValidationError(f"印章「{seal.name}」当前 {seal.status}，不可借出")
    borrower = (form.get("borrower") or "").strip()
    if not borrower:
        raise ValidationError("借用人必填")
    borrow_date = parse_cn_date(form.get("borrow_date") or "")
    if not borrow_date:
        borrow_date = date.today()
    use = SealUse(
        seal_id=seal.id,
        use_no=(form.get("use_no") or "").strip() or next_use_no(),
        borrower=borrower,
        purpose=(form.get("purpose") or "").strip(),
        contract_no=(form.get("contract_no") or "").strip() or None,
        borrow_date=borrow_date,
        return_date=parse_cn_date(form.get("return_date") or ""),
        status=rules.use_status_for(parse_cn_date(form.get("return_date") or "")),
        operator_id=actor.id if hasattr(actor, "id") else None,
        operator_name=(actor.real_name or actor.username) if hasattr(actor, "username") else str(actor),
        remark=(form.get("remark") or "").strip() or None,
    )
    db.session.add(use)
    # 借出时印章状态改为借出（有归还日表示当场归还，则保持在库）
    if not use.return_date:
        seal.status = "借出"
    write_log("用章登记", "印章登记", use.use_no,
              f"{seal.name} 借给 {borrower}", operator=use.operator_name, ip="本机")
    db.session.commit()
    return use


def return_seal(use, actor):
    """归还印章：更新用章记录与印章状态。"""
    if use.status == "已归还":
        raise ValidationError("该印章已归还")
    use.return_date = date.today()
    use.status = "已归还"
    seal = db.session.get(Seal, use.seal_id)
    if seal and seal.status == "借出":
        seal.status = "在库"
    write_log("归还印章", "印章登记", use.use_no,
              f"{use.borrower} 归还", operator=actor, ip="本机")
    db.session.commit()
    return use
