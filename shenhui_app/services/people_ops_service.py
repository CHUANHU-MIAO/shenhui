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
import io
import json
import secrets
import time
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from config import DATA_DIR
from domain import people_ops as rules
from extensions import db
from models import (
    ExportLog,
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
    """兼容旧调用：返回 list。支持额外搜索字段时改用 filter_employees。"""
    return filter_employees({"status": status}).all()


# ---------------------------------------------------------------------------
# P2-05：员工档案检索 / 批量导入 / 导出
# ---------------------------------------------------------------------------

# 列表页顶部搜索字段：精确匹配与模糊匹配共用一份口径（与模板 input name 对齐）
SEARCH_EXACT_FIELDS = ("employee_no", "dept_id", "status")
SEARCH_LIKE_FIELDS = ("name", "position", "phone")
SEARCH_FIELDS = SEARCH_EXACT_FIELDS + SEARCH_LIKE_FIELDS


def filter_employees(filters):
    """按搜索条件构造 query（服务端过滤；分页由表现层 paginate）。

    精确字段：工号、部门、状态；模糊字段：姓名、岗位、电话（like）。
    dept_id 非数字时视为无匹配，避免字符串注入与误命中。
    """
    from sqlalchemy import false as sql_false

    q = Employee.query
    filters = filters or {}
    for key in SEARCH_EXACT_FIELDS:
        raw = filters.get(key)
        if raw is None:
            continue
        val = raw.strip() if isinstance(raw, str) else str(raw).strip()
        if not val:
            continue
        col = getattr(Employee, key)
        if key == "dept_id":
            q = q.filter(col == int(val)) if val.isdigit() else q.filter(sql_false())
        else:
            q = q.filter(col == val)
    for key in SEARCH_LIKE_FIELDS:
        val = (filters.get(key) or "").strip() if isinstance(filters.get(key), str) else ""
        if val:
            q = q.filter(getattr(Employee, key).like(f"%{val}%"))
    return q.order_by(Employee.status.asc(), Employee.employee_no.asc())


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


# 员工档案 → 账号联动：以工号关联，同步账号基本信息（P2-06）。
# 只同步「基本信息」四列，绝不碰 status / role_id / 授权快照，
# 以免影响离职交接、角色与权限（验收口径）。联动前后差异写 op_logs。
LINKED_USER_FIELDS = ("real_name", "email", "dept_id")


def sync_user_from_employee(employee, actor):
    """按 employee_no 找到对应 User，同步基本信息；返回同步字段列表。

    重复工号：Employee.employee_no 有唯一约束，员工侧不会重复；User.employee_no
    仅索引不唯一——若历史脏数据出现多账号同工号，按 id 顺序全部同步并逐一留痕，
    不让「两处资料不一致」因重复数据长期存在。空工号不做任何联动。
    """
    from sqlalchemy import or_

    no = (employee.employee_no or "").strip()
    if not no:
        return []
    # 兼容两类账号：① 底座新增的 User.employee_no；② 历史「发放账号」流程以工号
    # 作为登录名的账号（issue_account 只写 username，未写 employee_no）。两者都联动。
    users = User.query.filter(
        or_(User.employee_no == no, User.username == no)
    ).order_by(User.id).all()
    if not users:
        return []
    source = {
        "real_name": employee.name,
        "email": (employee.email or "").strip() or None,
        "dept_id": employee.dept_id,
    }
    changed_fields = []
    for user in users:
        diffs = []
        for field in LINKED_USER_FIELDS:
            new_val = source[field]
            if getattr(user, field) != new_val:
                setattr(user, field, new_val)
                diffs.append(field)
        if diffs:
            write_log(
                "工号联动", "账号", user.id,
                f"工号 {no} 员工档案变更同步账号 {','.join(diffs)}",
                operator=actor, ip="本机",
            )
            changed_fields.extend(diffs)
    return changed_fields


# 账号 → 档案 联动字段（与 LINKED_USER_FIELDS 对称）
LINKED_EMPLOYEE_FIELDS = ("name", "email", "dept_id")


def ensure_employee_for_user(user, actor=None):
    """账号 → 档案联动（幂等）：登录名即工号，保证每个账号都有对应员工档案。

    2026-12-16 用户确认口径：工号=登录名。历史账号是直接建号产生的、没有档案，
    除一次性回填外，此函数挂在建号/发账号/编辑账号链路上，保证此后不再出现断层。

    - 档案不存在：创建（employee_no=username，状态在职，姓名/邮箱/部门照抄账号）
    - 档案已存在：仅同步 name/email/dept_id 有差异的字段，逐一留痕
    - 顺带补齐 User.employee_no（历史发放账号只写了 username）
    返回 "created" / 变更字段列表 / None（无需变更）。
    """
    no = (user.username or "").strip()
    if not no:
        return None
    changed = []
    if not (user.employee_no or "").strip():
        user.employee_no = no
        changed.append("账号补工号")
    employee = Employee.query.filter_by(employee_no=no).first()
    source = {
        "name": (user.real_name or "").strip() or no,
        "email": (user.email or "").strip() or None,
        "dept_id": user.dept_id,
    }
    if employee is None:
        employee = Employee(employee_no=no, **source)
        db.session.add(employee)
        db.session.flush()
        write_log(
            "档案联动", "员工档案", no,
            f"账号 {no} 自动建立员工档案（{source['name']}）",
            operator=actor, ip="本机",
        )
        return "created"
    for field in LINKED_EMPLOYEE_FIELDS:
        new_val = source[field]
        if getattr(employee, field) != new_val:
            setattr(employee, field, new_val)
            changed.append(field)
    if changed:
        write_log(
            "档案联动", "员工档案", no,
            f"账号 {no} 信息变更同步档案：{'、'.join(changed)}",
            operator=actor, ip="本机",
        )
        return changed
    return None


def save_employee(data, actor, employee=None):
    from services.transaction import atomic

    if not data["name"]:
        raise ValidationError("姓名必填")
    if not data["employee_no"]:
        data["employee_no"] = next_employee_no()
    with atomic():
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
        db.session.flush()
        # P2-06：档案保存后立即以工号联动账号基本信息，同一事务内完成。
        sync_user_from_employee(employee, actor)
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
    # 账号 → 档案联动：登录名即工号，发账号即建档，保证两处资料不再断层
    ensure_employee_for_user(user, actor=actor)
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


# ===========================================================================
# P2-05：员工档案 Excel 批量导入 / 导出
# 模板、解析、导出列共用同一份定义，避免各处表头漂移。
# ===========================================================================

# (表头, 字段名, 是否必填, 列宽)：部门列填部门名称，写入时映射到 dept_id。
IMPORT_COLUMNS = [
    ("工号", "employee_no", False, 14),
    ("姓名", "name", True, 12),
    ("性别", "gender", False, 8),
    ("岗位", "position", False, 16),
    ("部门", "dept_name", False, 16),
    ("状态", "status", False, 10),
    ("手机", "phone", False, 16),
    ("邮箱", "email", False, 22),
    ("身份证号", "id_no", False, 20),
    ("入职日", "entry_date", False, 12),
    ("离职日", "leave_date", False, 12),
    ("备注", "remark", False, 28),
]
MAX_IMPORT_ROWS = 3000

# 导出字段白名单：(表头, 字段键, 列宽)。顺序即导出列顺序。
EXPORT_COLUMNS = [
    ("工号", "employee_no", 14),
    ("姓名", "name", 12),
    ("性别", "gender", 8),
    ("岗位", "position", 16),
    ("部门", "dept", 16),
    ("状态", "status", 10),
    ("入职日", "entry_date", 12),
    ("离职日", "leave_date", 12),
    ("交接状态", "handover_status", 12),
    ("接手人", "handover_to", 12),
    ("备注", "remark", 28),
    # ---- 以下三项含个人信息，默认关闭，需管理员在设置中显式开启 ----
    ("手机", "phone", 16),
    ("邮箱", "email", 22),
    ("身份证号", "id_no", 20),
]
EXPORT_FIELD_KEYS = tuple(k for _h, k, _w in EXPORT_COLUMNS)
EXPORT_SENSITIVE_FIELDS = ("phone", "email", "id_no")
DEFAULT_EXPORT_FIELD_KEYS = (
    "employee_no", "name", "gender", "position", "dept", "status",
    "entry_date", "leave_date", "handover_status", "handover_to",
)
EXPORT_FIELDS_SETTING = "employee_export_fields"

IMPORT_DIR = Path(DATA_DIR) / "imports" / "employees"
_HEAD_FILL = PatternFill("solid", fgColor="101B3A")
_HEAD_FONT = Font(color="FFFFFF", bold=True)


def export_field_keys():
    """当前生效的员工导出白名单（设置项可配，空/全非法回落默认，绝不含未知键）。

    敏感字段（手机/邮箱/身份证号）不在默认白名单内，只有管理员显式配置才会导出，
    与「导出遵守字段和权限控制」验收口径一致。
    """
    from models import get_setting

    raw = str(get_setting(EXPORT_FIELDS_SETTING, "") or "")
    picked = {x.strip() for x in raw.split(",") if x.strip()}
    valid = tuple(key for key in EXPORT_FIELD_KEYS if key in picked)
    return valid or DEFAULT_EXPORT_FIELD_KEYS


def _style_header(ws, headers):
    ws.append(headers)
    for cell in ws[1]:
        cell.font = _HEAD_FONT
        cell.fill = _HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"


def _build_xlsx(sheet_title, headers, rows, widths=None, notes=None):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    _style_header(ws, headers)
    for row in rows:
        ws.append(row)
    for idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(idx)].width = (
            widths[idx - 1] if widths and idx <= len(widths) else 18)
    if notes:
        guide = wb.create_sheet("填写说明")
        _style_header(guide, ["列名", "是否必填", "填写要求"])
        for item in notes:
            guide.append(list(item))
        for col, width in zip("ABC", (16, 12, 66)):
            guide.column_dimensions[col].width = width
        for row in guide.iter_rows(min_row=2):
            row[2].alignment = Alignment(wrap_text=True, vertical="top")
    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


def template_xlsx():
    """下载导入模板：表头与解析口径同源，含示例行与填写说明。"""
    headers = [h for h, _k, _r, _w in IMPORT_COLUMNS]
    widths = [w for _h, _k, _r, w in IMPORT_COLUMNS]
    sample = [
        "YG-9001", "示例员工", "男", "销售经理", "", "在职",
        "", "", "", "2026-01-01", "", "示例行，导入前请删除",
    ]
    notes = [
        ("工号", "选填", "留空则按 YG-xxxx 自动生成；填写必须与库内已有工号不重复。"),
        ("姓名", "必填", "为空的行会在预览里标红并跳过。"),
        ("部门", "选填", "填写系统里的部门名称；找不到会留空并在预览里提示。"),
        ("状态", "选填", "在职 / 离职；无法识别按「在职」处理。"),
        ("日期", "选填", "入职日 / 离职日支持 2026-01-01 或 2026/1/1；格式错误会标红。"),
        ("手机/邮箱/身份证号", "选填", "属个人信息，仅在有权限时随导出披露；导入照常保存。"),
    ]
    return _build_xlsx("员工档案", headers, [sample], widths=widths, notes=notes)


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if hasattr(value, "isoformat") and callable(value.isoformat):
        try:
            return value.isoformat()
        except (ValueError, TypeError):
            pass
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def read_table(raw, filename=""):
    """把上传的 xlsx / csv 读成 (headers, rows)，rows 为「表头 → 文本」。"""
    import csv

    name = (filename or "").lower()
    if name.endswith(".csv"):
        text = None
        for enc in ("utf-8-sig", "gbk", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError("文件编码无法识别，请另存为 UTF-8 或 GBK 的 CSV")
        table = [[_cell_text(v) for v in row] for row in csv.reader(io.StringIO(text))]
    else:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = wb.active
        table = [[_cell_text(v) for v in row] for row in ws.iter_rows(values_only=True)]
        wb.close()
    table = [row for row in table if any(cell for cell in row)]
    if not table:
        return [], []
    headers = [str(h or "").replace("\ufeff", "").strip() for h in table[0]]
    rows = []
    for raw_row in table[1:]:
        item = {}
        for idx, header in enumerate(headers):
            if header:
                item[header] = raw_row[idx] if idx < len(raw_row) else ""
        if any(v for v in item.values()):
            rows.append(item)
    return headers, rows


def build_preview(raw, filename, actor=None):
    """解析并逐行校验，返回预览结构（不写库）。整体性问题抛 ValueError。"""
    headers, rows = read_table(raw, filename)
    if not headers:
        raise ValueError("文件是空的，或第一行没有表头")
    if len(rows) > MAX_IMPORT_ROWS:
        raise ValueError(f"单次最多导入 {MAX_IMPORT_ROWS} 行，当前 {len(rows)} 行，请拆成多个文件")

    mapped = {h: key for h, key, _r, _w in IMPORT_COLUMNS}
    if not any(key == "name" for key in mapped.values()):
        raise ValueError("表头里找不到「姓名」列，请先下载模板对照")

    statuses = list(getattr(rules, "EMPLOYEE_STATUS", ()) or ())
    dept_map = {d.name: d.id for d in Dept.query.all()}
    existing_nos = {r[0] for r in db.session.query(Employee.employee_no).all()}
    seen_no, items = {}, []

    for idx, row in enumerate(rows, start=2):
        data = {mapped[h]: v for h, v in row.items() if h in mapped}
        errors, warnings = [], []

        name = (data.get("name") or "").strip()
        if not name:
            errors.append("姓名为空")

        no = (data.get("employee_no") or "").strip()
        if no:
            if no in seen_no:
                errors.append(f"文件内工号 {no} 与第 {seen_no[no]} 行重复")
            elif no in existing_nos:
                errors.append(f"工号 {no} 已存在")
            seen_no[no] = idx

        dept_name = (data.get("dept_name") or "").strip()
        dept_id = dept_map.get(dept_name)
        if dept_name and dept_id is None:
            warnings.append(f"部门「{dept_name}」不在系统里，已留空")
            dept_id = None

        status = (data.get("status") or "").strip()
        if status and statuses and status not in statuses:
            warnings.append(f"状态「{status}」无法识别，按「在职」处理")
            status = ""
        if not status:
            status = statuses[0] if statuses else "在职"

        gender = (data.get("gender") or "").strip()
        if gender and gender not in ("男", "女"):
            warnings.append(f"性别「{gender}」无法识别，已留空")
            gender = ""

        entry_raw = (data.get("entry_date") or "").strip()
        leave_raw = (data.get("leave_date") or "").strip()
        entry_date = parse_cn_date(entry_raw) if entry_raw else None
        leave_date = parse_cn_date(leave_raw) if leave_raw else None
        if entry_raw and entry_date is None:
            errors.append(f"入职日「{entry_raw}」格式无法识别")
        if leave_raw and leave_date is None:
            errors.append(f"离职日「{leave_raw}」格式无法识别")
        if entry_date and leave_date and leave_date < entry_date:
            errors.append("离职日早于入职日")

        clean = {
            "employee_no": no,
            "name": name,
            "gender": gender,
            "position": (data.get("position") or "").strip(),
            "dept_id": dept_id,
            "status": status,
            "phone": (data.get("phone") or "").strip(),
            "email": (data.get("email") or "").strip(),
            "id_no": (data.get("id_no") or "").strip(),
            "entry_date": entry_date.isoformat() if entry_date else "",
            "leave_date": leave_date.isoformat() if leave_date else "",
            "remark": (data.get("remark") or "").strip(),
            "handover_status": "未交接",
        }
        items.append({
            "line": idx,
            "name": name or "（无姓名）",
            "data": clean,
            "errors": errors,
            "warnings": warnings,
        })

    ok = sum(1 for it in items if not it["errors"])
    return {
        "filename": filename,
        "total": len(items),
        "ok": ok,
        "bad": len(items) - ok,
        "items": items,
    }


def save_preview(preview):
    """预览落盘，返回 token；顺带清理过期文件。"""
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in IMPORT_DIR.glob("*.json"):
        try:
            if now - old.stat().st_mtime > 2 * 60 * 60:
                old.unlink()
        except OSError:
            pass
    token = secrets.token_urlsafe(16)
    (IMPORT_DIR / f"{token}.json").write_text(
        json.dumps(preview, ensure_ascii=False), encoding="utf-8")
    return token


def load_preview(token):
    if not token or not token.replace("-", "").replace("_", "").isalnum():
        return None
    path = IMPORT_DIR / f"{token}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def drop_preview(token):
    try:
        path = IMPORT_DIR / f"{token}.json"
        if path.exists():
            path.unlink()
    except OSError:
        pass


def commit_preview(preview, actor):
    """把预览里通过校验的行一次性写入；整体事务，任一失败整体回滚。

    返回 (成功数, 跳过数, 错误清单)。工号写入前再查一次库，防止预览到确认
    之间出现新档案导致唯一约束冲突；空工号按编号规则生成。联动账号基本信息
    复用 save_employee 的规则（导入的行通常与现有账号工号不重合，但仍走同一口径）。
    """
    from services.transaction import atomic
    from utils.dateutil_cn import parse_cn_date as _parse_date

    ok, skipped, errors = 0, 0, []
    with atomic():
        existing = {r[0] for r in db.session.query(Employee.employee_no).all()}
        for item in preview.get("items", []):
            line = item["line"]
            if item["errors"]:
                skipped += 1
                errors.append(f"第 {line} 行：{'；'.join(item['errors'])}")
                continue
            data = dict(item["data"])
            entry = _parse_date(data.get("entry_date") or "") if data.get("entry_date") else None
            leave = _parse_date(data.get("leave_date") or "") if data.get("leave_date") else None
            data.pop("entry_date", None)
            data.pop("leave_date", None)
            no = (data.get("employee_no") or "").strip()
            if not no:
                no = next_employee_no()
                while no in existing:
                    no = rules.next_employee_no(list(existing) + [no])
            if no in existing:
                skipped += 1
                errors.append(f"第 {line} 行：工号 {no} 已存在，已跳过")
                continue
            existing.add(no)
            data["employee_no"] = no
            data["entry_date"] = entry
            data["leave_date"] = leave
            emp = Employee(**data)
            db.session.add(emp)
            ok += 1
        write_log("导入", "员工档案", "Excel",
                  f"{preview.get('filename', '')}：成功 {ok} 条 / 跳过 {skipped} 条",
                  operator=actor, ip="本机")
    return ok, skipped, errors[:50]


def export_xlsx(employees, keys=None):
    """按字段白名单导出员工档案。keys 为当前生效白名单，None 时取配置。"""
    keys = tuple(keys) if keys is not None else export_field_keys()
    columns = [c for c in EXPORT_COLUMNS if c[1] in keys]
    headers = [h for h, _k, _w in columns]
    widths = [w for _h, _k, w in columns]

    def cell(emp, key):
        if key == "dept":
            return emp.dept.name if getattr(emp, "dept", None) else ""
        value = getattr(emp, key, None)
        if hasattr(value, "isoformat") and callable(value.isoformat):
            try:
                return value.isoformat()
            except (ValueError, TypeError):
                pass
        return value or ""

    rows = [[cell(emp, key) for _h, key, _w in columns] for emp in employees]
    return _build_xlsx("员工档案", headers, rows, widths=widths)
