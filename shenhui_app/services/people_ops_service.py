"""M3 应用服务：员工档案（含离职交接、发放账号、账号三态）。

规则在 domain/people_ops.py，本层编排校验、编号、写日志。
离职只改状态与交接字段，不删档案、不动其名下客户/合同/附件。

账号三态（V1.3 §九 R6-1 / R6-8，D74）
------------------------------------
* 在职（``启用``）/ 冻结（``冻结``）/ 停用（``停用``）。只有「启用」能登录；
* 冻结由组织同步或管理员触发；冻结时记录**角色与授权快照**，复核恢复时按原配置
  复原（R6-8）。状态变更会自增 ``User.session_epoch``（模型钩子），使已登录会话
  立即失效（R6-1/D72）。
"""
import json
from datetime import datetime

from domain import people_ops as rules
from extensions import db
from models import (
    Dept, Employee, PermissionGrant, Role, User,
    USER_STATUS_ACTIVE, USER_STATUS_DISABLED, USER_STATUS_FROZEN,
)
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

    角色固定为「员工」，不授予管理身份；离职员工、缺部门、账号已存在一律不发。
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
        raise ValidationError("系统缺少「员工」角色，请先执行数据库初始化")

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
              f"{employee.name} / 员工 / {dept.name}", operator=actor, ip="本机")
    db.session.commit()
    return user


# ---------------------------------------------------------------- 账号三态（R6-1/R6-8）

def _user_grant_codes(user_id):
    """该用户**个人**新增的授权点编码集合（subject_type='user' 且启用未过期）。"""
    rows = PermissionGrant.query.filter(
        PermissionGrant.subject_type == "user",
        PermissionGrant.subject_id == user_id,
        PermissionGrant.enabled.is_(True),
    ).all()
    now = datetime.now()
    return sorted({
        r.permission_code for r in rows
        if r.expire_at is None or r.expire_at > now
    })


def freeze_user(user, actor, reason="", snapshot=True):
    """冻结账号（R6-1/R6-8）：三态之一，禁止登录、会话立即失效。

    冻结时记录**角色与授权快照**（R6-8），复核恢复时按原配置复原。
    状态变更会自增 ``session_epoch``（模型钩子），已登录 cookie 下次请求即失效。
    """
    if user is None:
        raise ValidationError("账号不存在")
    if user.status == USER_STATUS_FROZEN:
        return user  # 幂等：已冻结不重复快照
    if snapshot:
        user.frozen_role_id = user.role_id
        user.frozen_dept_id = user.dept_id
        user.frozen_grants = json.dumps(_user_grant_codes(user.id), ensure_ascii=False)
        user.frozen_at = datetime.now()
    old_status = user.status
    user.status = USER_STATUS_FROZEN
    from services import dept_leader_service as leader_svc
    leader_svc.sync_user_leader(
        user, previous_dept_id=user.dept_id, previous_role_id=user.role_id,
        previous_status=old_status,
    )
    write_log("冻结账号", "用户", user.username,
              reason or "离职/移除冻结，会话立即失效", operator=actor, ip="本机")
    db.session.commit()
    return user


def restore_user(user, actor, reason=""):
    """复核恢复冻结账号（R6-8）：角色与授权点按**冻结前快照**复原。

    仅对「冻结」态有效；停用是终态，不提供恢复（如需复用走重新发放账号）。
    """
    if user is None:
        raise ValidationError("账号不存在")
    if user.status != USER_STATUS_FROZEN:
        raise ValidationError("只有「冻结」账号可以复核恢复（停用为终态）")
    if user.frozen_role_id is not None:
        user.role_id = user.frozen_role_id
    if user.frozen_dept_id is not None:
        user.dept_id = user.frozen_dept_id
    # 授权点：把用户个人授权恢复到快照状态——快照里的重新启用，冻结期间新增的停用。
    wanted = set()
    if user.frozen_grants:
        try:
            wanted = set(json.loads(user.frozen_grants))
        except (ValueError, TypeError):
            wanted = set()
    existing = PermissionGrant.query.filter_by(
        subject_type="user", subject_id=user.id).all()
    by_code = {r.permission_code: r for r in existing}
    for code in wanted:
        row = by_code.get(code)
        if row is None:
            db.session.add(PermissionGrant(
                subject_type="user", subject_id=user.id,
                permission_code=code, enabled=True, granted_by=getattr(actor, "id", None),
            ))
        else:
            row.enabled = True
    for code, row in by_code.items():
        if code not in wanted:
            row.enabled = False
    # 清空快照（已消费）
    user.frozen_role_id = None
    user.frozen_dept_id = None
    user.frozen_grants = None
    user.frozen_at = None
    old_status = user.status
    user.status = USER_STATUS_ACTIVE
    from services import dept_leader_service as leader_svc
    leader_svc.sync_user_leader(
        user, previous_dept_id=user.dept_id, previous_role_id=user.role_id,
        previous_status=old_status,
    )
    write_log("恢复冻结账号", "用户", user.username,
              reason or "复核恢复，角色与授权按原配置复原", operator=actor, ip="本机")
    db.session.commit()
    return user


def disable_user(user, actor, reason=""):
    """停用账号（终态）：禁止登录、会话立即失效。"""
    if user is None:
        raise ValidationError("账号不存在")
    old_status = user.status
    user.status = USER_STATUS_DISABLED
    from services import dept_leader_service as leader_svc
    leader_svc.sync_user_leader(
        user, previous_dept_id=user.dept_id, previous_role_id=user.role_id,
        previous_status=old_status,
    )
    write_log("停用账号", "用户", user.username,
              reason or "账号停用，会话立即失效", operator=actor, ip="本机")
    db.session.commit()
    return user
