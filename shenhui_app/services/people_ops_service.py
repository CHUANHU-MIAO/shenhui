"""M3 应用服务：员工档案（含离职交接、发放账号）。

规则在 domain/people_ops.py，本层编排校验、编号、写日志。
离职只改状态与交接字段，不删档案、不动其名下客户/合同/附件。
"""
from domain import people_ops as rules
from extensions import db
from models import Dept, Employee, Role, User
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
    dept = (form.get("dept_id") or "").strip()
    data["dept_id"] = int(dept) if dept.isdigit() else None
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


def issue_account(employee, actor):
    """按工号发放账号：登录名=工号，初始密码 123456，部门取员工档案登记部门。

    角色固定为「普通成员」，不授予管理员；离职员工、缺部门、账号已存在一律不发。
    首次登录强制改密，避免弱口令长期存在。
    """
    if employee.status == "离职":
        raise ValidationError("离职员工不发放账号")
    username = (employee.employee_no or "").strip() or next_employee_no()
    if not employee.dept_id or db.session.get(Dept, employee.dept_id) is None:
        raise ValidationError("请先在员工档案登记有效部门，再发放账号")
    if User.query.filter_by(username=username).first() is not None:
        raise ValidationError(f"工号 {username} 的账号已存在，请勿重复发放")
    role = Role.query.filter_by(name=rules.ISSUE_ACCOUNT_ROLE).first()
    if role is None:
        raise ValidationError("系统缺少「普通成员」角色，请先执行数据库初始化")

    if not employee.employee_no:
        employee.employee_no = username
    user = User(
        username=username,
        real_name=employee.name,
        email=employee.email or "",
        role_id=role.id,
        dept_id=employee.dept_id,
    )
    user.set_password(rules.ISSUE_ACCOUNT_PASSWORD)
    user.must_change_password = True
    db.session.add(user)
    dept = db.session.get(Dept, employee.dept_id)
    write_log("发放账号", "员工档案", username,
              f"{employee.name} / 普通成员 / {dept.name}", operator=actor, ip="本机")
    db.session.commit()
    return user
