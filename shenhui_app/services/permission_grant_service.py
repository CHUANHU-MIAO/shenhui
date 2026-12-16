"""授权点下发应用服务（PK-01 / 客户 A1 裁定 2026-12-08）。

背景
----
`models.PermissionGrant`（表 ``permission_grants``）与 `utils/context_factory.py`
的读取路径早已就位。本模块提供个人、角色、部门三层授权点的授予、撤销与查询；
`utils/context_factory.py` 按「个人 > 角色 > 部门」逐码解释三层状态。

规则（**本层服务端强制**，不依赖界面隐藏按钮）
------------------------------------------------
1. **只有超级管理员**可以授予/撤销（A1）。总经理、部门经理即使持有其它权限也
   一律 ``PermissionDenied``；调用方（路由）再叠一层 403。
2. ``permission_code`` 必须是**已登记的授权点编码**（   ``PermissionCode`` 的 17 个
   + 其它模块显式登记的编码，见 :data:`EXTRA_PERMISSION_CODES`），禁止自由字符串：
   否则界面/接口勾错一次，库里就会留下永远不会被任何判定读取的死编码。
   同理**拒绝下发到超管账号**：超管已拥有全部权限（``has_grant`` 对 ``super``
   恒返回 True，见 2026-12-08 客户裁定），逐项下发无意义、且会在界面上造出
   「显示已授予、业务判定却根本不看这一行」的假状态。
3. 同一主体（个人 / 角色 / 部门）+ 同一授权点**只有一行**（与唯一约束
   ``uq_permission_grant_subject`` 一致）。重复授予是**幂等更新**（续期 / 撤销后
   重新启用 / 刷新操作人），不产生重复行；撤销是软撤销（``enabled=False``），
   保留行与历史，便于再次授予与审计。
4. ``expires_at`` 为空 = **长期有效**；过期过滤与 ``utils/context_factory.py``
   **同口径**：``enabled`` 为真 **且**（``expire_at`` 为空 或 晚于当前时间）。
5. 每次授予/撤销都写 ``op_logs``（操作人 = OpLog.operator、对象 = object_id、
   授权点 + 有效期 + 原值→新值 = detail、时间 = OpLog.created_at，见 AGENTS §2.6
   「关键操作必须留痕：…授权调整」）。
6. 写入前显式执行三道安全闸：不能修改自己的个人授权；不能授予/撤销操作人自己
   不拥有的授权点；授权主体不能超出操作人的数据范围。超管按 2026-12-08 裁定
   拥有全部权限且数据范围不限，但三闸仍逐条执行；拒绝也写 ``op_logs``，
   ``result='拒绝'``，且不写 ``permission_grants``。

已知缺列（不在本模块擅自改模型，见交付报告「未决问题」）
----------------------------------------------------------
``permission_grants`` 表没有 note/remark 列，``grant(note=...)`` 的备注只能写进
审计 detail（"改备注"表现为追加一条审计，而不是更新某个字段）。
"""
from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Optional

from flask import has_request_context

from domain.context import PermissionCode, SUPER, role_of
from extensions import db
from models import Dept, OpLog, PermissionGrant, Role, User
from utils.audit import write_log
from utils.context_factory import build_permission_context
from utils.data_scope import scope_of
from utils.dateutil_cn import parse_cn_date

# ---------------------------------------------------------------- 常量

#: 授权点主体三层（与 ``PermissionGrant.subject_type`` 一致）。
SUBJECT_USER = "user"
SUBJECT_ROLE = "role"
SUBJECT_DEPT = "dept"
SUBJECT_TYPES = (SUBJECT_USER, SUBJECT_ROLE, SUBJECT_DEPT)

SUBJECT_LABELS = {
    SUBJECT_USER: "个人",
    SUBJECT_ROLE: "角色",
    SUBJECT_DEPT: "部门",
}

ACTION_GRANT = "授予授权点"
ACTION_REVOKE = "撤销授权点"
OBJECT_TYPE = "授权点"

#: 授权点中文标签（界面用；判定永远看编码本身，不看标签）。
PERMISSION_LABELS = {
    PermissionCode.CUSTOMER_VIEW: "查看本人及协办客户",
    PermissionCode.CUSTOMER_VIEW_DEPT: "查看本部门客户",
    PermissionCode.CUSTOMER_VIEW_ALL: "查看全部客户",
    PermissionCode.CUSTOMER_EDIT: "编辑本人及协办客户",
    PermissionCode.CUSTOMER_EDIT_DEPT: "编辑本部门客户",
    PermissionCode.CUSTOMER_EDIT_ALL: "编辑全部客户",
    PermissionCode.CUSTOMER_FOLLOWUP: "协办客户登记进展",
    PermissionCode.CUSTOMER_FOLLOWUP_CORRECT: "更正跟进记录（保留原文与原因）",
    PermissionCode.CUSTOMER_FOLLOWUP_VOID: "作废跟进记录（软删除留痕）",
    PermissionCode.CUSTOMER_TRANSFER: "部门内移交客户",
    PermissionCode.CUSTOMER_TRANSFER_CROSS_DEPT: "跨部门移交客户",
    PermissionCode.CUSTOMER_RELEASE: "释放客户",
    PermissionCode.CUSTOMER_LOCK: "锁定 / 解锁客户",
    PermissionCode.CUSTOMER_APPROVE_CLAIM: "审批认领申请",
    PermissionCode.CUSTOMER_EXPORT: "导出客户",
    PermissionCode.CUSTOMER_DELETE: "删除客户",
    PermissionCode.ADMIN_MASTER_DATA: "基础字典与自定义字段维护（授权管理员）",
}

#: `PermissionCode` 之外、由其它模块登记的授权点编码（同样只能由超管下发）。
#: 用显式白名单而不是"任意字符串"：既不漏掉已落地的能力，也不放行自由输入。
EXTRA_PERMISSION_CODES = {
    # V1.3 §12.5 客户关系智能体：services/crm_agent_service.py::AGENT_GRANT
    "agent.customer_agent": "客户关系智能体",
}

#: 全部合法授权点编码（顺序 = 界面展示顺序，来自 domain 常量，不另抄一份）。
_CODE_ATTRS: tuple[str, ...] = tuple(
    value for name, value in vars(PermissionCode).items()
    if not name.startswith("_") and isinstance(value, str)
)
KNOWN_PERMISSION_CODES: tuple[str, ...] = _CODE_ATTRS + tuple(EXTRA_PERMISSION_CODES)

#: 编码 → 分组（界面分组用）。
_CODE_GROUPS = (
    ("customer.", "客户维护"),
    ("admin.", "系统管理"),
    ("agent.", "智能体"),
)


# ---------------------------------------------------------------- 异常

class GrantError(Exception):
    """授权点下发的业务错误基类（路由负责转成 flash / 403）。"""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class PermissionDenied(GrantError):
    """非超级管理员调用授予/撤销（服务端强制，不靠界面隐藏）。"""


class ValidationError(GrantError):
    """参数非法：授权点编码未登记 / 账号不存在 / 有效期非法。"""


# ---------------------------------------------------------------- 纯查询

def known_codes() -> tuple[str, ...]:
    """全部合法授权点编码（有序列，界面按此顺序渲染）。"""
    return KNOWN_PERMISSION_CODES


def is_valid_code(code) -> bool:
    return isinstance(code, str) and code.strip() in KNOWN_PERMISSION_CODES


def label_of(code) -> str:
    """编码 → 中文标签；未登记的编码回落原样显示（不抛错，只用于展示）。"""
    code = (code or "").strip() if isinstance(code, str) else code
    return PERMISSION_LABELS.get(code) or EXTRA_PERMISSION_CODES.get(code) or str(code or "")


def group_of(code) -> str:
    """编码 → 分组标签（界面分块）。"""
    code = code or ""
    for prefix, label in _CODE_GROUPS:
        if code.startswith(prefix):
            return label
    return "其它"


def catalog() -> list[dict]:
    """界面用的授权点清单：[{code, label, group}, ...]。"""
    return [
        {"code": code, "label": label_of(code), "group": group_of(code)}
        for code in KNOWN_PERMISSION_CODES
    ]


def _now() -> datetime:
    return datetime.now()


def _fmt(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if isinstance(value, datetime) else ""


def _expire_text(expire_at) -> str:
    return _fmt(expire_at) if expire_at else "长期有效"


def _state_text(enabled: bool, expire_at, now: datetime) -> str:
    """一行的状态人话（写进审计 detail 的"原值/新值"）。"""
    if not enabled:
        return "已撤销"
    if expire_at is None:
        return "长期有效"
    if expire_at <= now:
        return f"已过期（{_fmt(expire_at)}）"
    return f"生效至 {_fmt(expire_at)}"


def normalize_expires_at(value) -> Optional[datetime]:
    """把界面/接口传入的有效期统一成 ``datetime``；只给日期时算到当天 23:59:59。

    * ``None`` / 空串 → ``None``（**长期有效**）；
    * ``datetime`` → 原样；
    * ``date`` → 当天 23:59:59（"有效期至某日"= 该日结束前有效）；
    * ``str`` → 先按常见 ISO / 中文写法解析，再回落 ``parse_cn_date``
      （兼容 Excel 序列号等历史写法）；完全无法识别 → ``ValidationError``。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time(23, 59, 59))

    text = str(value).strip()
    if not text:
        return None
    text = (
        text.replace("年", "-").replace("月", "-").replace("日", "")
        .replace("/", "-").replace(".", "-")
    )
    text = re.sub(r"\s+", " ", text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d":
            return datetime.combine(parsed.date(), time(23, 59, 59))
        return parsed

    day = parse_cn_date(text)
    if day is None:
        raise ValidationError(f"无法识别的有效期：{value!r}（示例：2026-12-31）")
    return datetime.combine(day, time(23, 59, 59))


# ---------------------------------------------------------------- 权限与参数校验

def _current_actor():
    """当前登录用户对象；无请求上下文/未登录 → ``None``（fail-closed）。"""
    if not has_request_context():
        return None
    from flask_login import current_user

    if not getattr(current_user, "is_authenticated", False):
        return None
    try:
        return current_user._get_current_object()
    except AttributeError:  # pragma: no cover - 非 LocalProxy 时的兜底
        return current_user


def require_super(actor=None):
    """校验"只有超管能下发授权点"；返回操作人对象，否则抛 ``PermissionDenied``。"""
    actor = actor if actor is not None else _current_actor()
    if actor is None or role_of(actor) != SUPER:
        raise PermissionDenied("只有超级管理员可以下发或撤销授权点")
    return actor


def ensure_code(code) -> str:
    """授权点编码白名单校验，返回规范化编码。"""
    normalized = code.strip() if isinstance(code, str) else ""
    if normalized not in KNOWN_PERMISSION_CODES:
        raise ValidationError(
            f"未登记的授权点编码：{code!r}——只能从系统已登记的授权点中选择，"
            f"不接受自由文本")
    return normalized


def normalize_subject_type(value) -> str:
    """校验并归一授权主体类型：``user`` / ``role`` / ``dept``。"""
    normalized = value.strip().lower() if isinstance(value, str) else ""
    if normalized not in SUBJECT_TYPES:
        raise ValidationError(
            f"授权主体类型非法：{value!r}；只允许 {' / '.join(SUBJECT_TYPES)}")
    return normalized


def _subject_pk(subject_id, *, label="主体") -> int:
    try:
        value = int(subject_id)
    except (TypeError, ValueError):
        raise ValidationError(f"{label} ID 非法") from None
    if value <= 0:
        raise ValidationError(f"{label} ID 非法")
    return value


def _subject_entity(subject_type: str, subject_id) -> tuple[int, object]:
    """返回 ``(规范化 id, Role/Dept/User 对象)``；不存在时抛 ValidationError。"""
    subject_type = normalize_subject_type(subject_type)
    subject_id = _subject_pk(subject_id)
    model, label = {
        SUBJECT_USER: (User, "账号"),
        SUBJECT_ROLE: (Role, "角色"),
        SUBJECT_DEPT: (Dept, "部门"),
    }[subject_type]
    entity = db.session.get(model, subject_id)
    if entity is None:
        raise ValidationError(f"{label}不存在，无法下发授权点")
    return subject_id, entity


def _try_subject_entity(subject_type, subject_id):
    """审计拒绝请求时的宽松解析；目标不存在也不能吞掉拒绝审计。"""
    try:
        return _subject_entity(subject_type, subject_id)
    except (GrantError, TypeError, ValueError):
        return None


def _subject_name(subject_type: str, entity) -> str:
    if entity is None:
        return "未找到主体"
    if subject_type == SUBJECT_USER:
        return f"{entity.real_name}({entity.username})"
    return str(getattr(entity, "name", "") or f"#{getattr(entity, 'id', '')}")


def _subject_audit_label(subject_type: str, subject_id, entity) -> str:
    kind = SUBJECT_LABELS.get(subject_type, str(subject_type or "未知主体"))
    return f"{kind} {_subject_name(subject_type, entity)}（{subject_type}:{subject_id}）"


def _subject_object_id(subject_type: str, subject_id) -> str:
    """op_logs.object_id：个人沿用历史纯数字，角色/部门带类型前缀避免撞号。"""
    if subject_type == SUBJECT_USER:
        return str(subject_id)
    return f"{subject_type}:{subject_id}"


def _row_of_subject(subject_type: str, subject_id: int,
                    code: str) -> Optional[PermissionGrant]:
    return PermissionGrant.query.filter_by(
        subject_type=subject_type, subject_id=subject_id, permission_code=code,
    ).first()


def _grantor_names(ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: u.real_name for u in User.query.filter(User.id.in_(ids)).all()}


def _row_dict(row: PermissionGrant, now: datetime, names: Optional[dict] = None,
              *, subject_name: str = "") -> dict:
    """一行的对外结构（界面与测试共用；不暴露 ORM 对象，避免调用方改到脏数据）。"""
    expire_at = row.expire_at
    if not row.enabled:
        status = "已撤销"
    elif expire_at is not None and expire_at <= now:
        status = "已过期"
    else:
        status = "生效"
    names = names if names is not None else {}
    return {
        "id": row.id,
        "subject_type": row.subject_type,
        "subject_id": row.subject_id,
        "subject_name": subject_name,
        # 兼容旧调用方：个人授权点仍可从 user_id 读取目标账号。
        "user_id": row.subject_id if row.subject_type == SUBJECT_USER else None,
        "permission_code": row.permission_code,
        "label": label_of(row.permission_code),
        "group": group_of(row.permission_code),
        "enabled": bool(row.enabled),
        "expire_at": expire_at,
        "expire_text": _expire_text(expire_at),
        "granted_by": row.granted_by,
        "granted_by_name": names.get(row.granted_by, ""),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "status": status,
        "effective": status == "生效",
    }


# ---------------------------------------------------------------- 授予 / 撤销

def _operator_name(actor) -> str:
    return getattr(actor, "real_name", None) or getattr(actor, "username", "") or "系统"


def _audit_detail(subject_type: str, subject_id, subject_entity, code: str,
                  old_text: str, new_text: str, expire_at, note: str,
                  idempotent: bool, *, denied_reason: str = "") -> str:
    """审计 detail：主体、授权点、有效期、原值→新值（AGENTS §2.6）。"""
    parts = [
        f"主体：{_subject_audit_label(subject_type, subject_id, subject_entity)}",
        f"授权点：{code}（{label_of(code)}）",
        f"原值：{old_text} → 新值：{new_text}",
        f"有效期：{_expire_text(expire_at)}",
        f"备注：{note or '无'}",
    ]
    if denied_reason:
        parts.append(f"安全校验：拒绝；原因：{denied_reason}")
    else:
        parts.append("安全校验：通过（非自授；操作人具备该授权点；主体在数据范围内）")
    if idempotent:
        parts.append("（幂等调用，状态无变化）")
    return "；".join(parts)


def _audit_denied(action: str, subject_type, subject_id, code, actor,
                  reason: str, note: str = "") -> None:
    """拒绝审计：不写授权表，但必须回答"谁尝试改了谁、为什么被拒"。

    参数/编码格式错误发生在安全闸之前，沿用既有口径不留噪音；本函数只用于
    通过基础参数校验后的主体、授权点与数据范围安全拒绝。
    """
    resolved = _try_subject_entity(subject_type, subject_id)
    normalized_type = subject_type
    entity = None
    normalized_id = subject_id
    if resolved is not None:
        normalized_id, entity = resolved
        normalized_type = normalize_subject_type(subject_type)
    write_log(
        action,
        OBJECT_TYPE,
        _subject_object_id(normalized_type or str(subject_type),
                           normalized_id),
        _audit_detail(
            normalized_type or str(subject_type), normalized_id, entity,
            str(code or ""), "未变更", "未变更", None, note,
            idempotent=False, denied_reason=reason,
        ),
        result="拒绝",
        operator=_operator_name(actor),
    )
    db.session.commit()


def _require_super_for_write(actor, action: str, subject_type, subject_id,
                             code, note: str):
    """执行超管闸；非超管拒绝同样留审计。"""
    candidate = actor if actor is not None else _current_actor()
    try:
        return require_super(candidate)
    except PermissionDenied as exc:
        _audit_denied(action, subject_type, subject_id, code, candidate,
                      exc.message, note)
        raise


def _actor_has_code(actor, code: str) -> bool:
    """操作人当前是否拥有该授权点（超管由 PermissionContext 按裁定恒真）。"""
    return build_permission_context(actor).has_grant(code)


def _actor_scope_allows(actor, subject_type: str, subject_entity,
                        code: str) -> bool:
    """主体是否落在操作人数据范围内。

    当前只有超管能到达本函数，其范围为 ``all=True``。函数仍显式实现并可由测试
    替换，作为未来放开非超管写入时不可绕过的服务端闸门。角色授权会影响全局，
    因此只有不限范围的授权人可以下发；部门/个人授权则逐主体比对部门/本人范围。
    """
    actor_id = getattr(actor, "id", None)
    scope = scope_of(build_permission_context(actor))
    if scope.all:
        return True
    if str(code).endswith(".all"):
        return False
    if subject_type == SUBJECT_USER:
        return scope.allows(
            user_id=actor_id,
            dept_id=getattr(subject_entity, "dept_id", None),
            owner_id=getattr(subject_entity, "id", None),
        )
    if subject_type == SUBJECT_DEPT:
        return scope.allows(
            user_id=actor_id,
            dept_id=getattr(subject_entity, "id", None),
        )
    if subject_type == SUBJECT_ROLE:
        members = User.query.filter_by(role_id=subject_entity.id).all()
        return bool(members) and all(
            scope.allows(user_id=actor_id, dept_id=member.dept_id,
                         owner_id=member.id)
            for member in members
        )
    return False


def _enforce_write_gates(actor, action: str, subject_type: str, subject_id,
                         subject_entity, code: str, note: str) -> None:
    """三道服务端安全闸；任一条拒绝都写拒绝审计后抛 PermissionDenied。"""
    actor_id = int(getattr(actor, "id", 0) or 0)
    is_self_subject = (
        subject_type == SUBJECT_USER and int(subject_id) == actor_id)
    reason = ""
    if is_self_subject:
        reason = "不能修改自己的授权"
        if role_of(subject_entity) == SUPER and action == ACTION_GRANT:
            reason += "；超管已拥有全部权限，逐项下发无意义且会造成假状态"
    elif not _actor_has_code(actor, code):
        verb = "授予" if action == ACTION_GRANT else "撤销"
        reason = f"不能{verb}自己没有的授权点：{code}"
    elif not _actor_scope_allows(actor, subject_type, subject_entity, code):
        verb = "授予" if action == ACTION_GRANT else "撤销"
        reason = f"不能{verb}超出自身数据范围的授权点：{code}"

    if reason:
        _audit_denied(
            action, subject_type, subject_id, code, actor, reason, note)
        raise PermissionDenied(reason)


def grant_subject(subject_type, subject_id, code, *, expires_at=None,
                  note=None, actor=None) -> dict:
    """按个人 / 角色 / 部门授予授权点（**只有超管**可调用）。

    幂等：同一 ``(subject_type, subject_id, permission_code)`` 只保留一行；
    重复授予按本次入参续期/清空有效期、重新启用、刷新操作人，**不新增行**。

    Args:
        subject_type: ``user`` / ``role`` / ``dept``。
        subject_id: 对应主体主键。
        code:    ``PermissionCode`` 或已登记编码（见 :func:`known_codes`）。
        expires_at: 有效期；``None``/空 = 长期有效。只给日期时算到当天 23:59:59；
            早于当前时间直接拒绝（不产生"一落库就过期"的死授权）。
        note:    备注（写入审计 detail；表无 note 列，见模块 docstring）。
        actor:   操作人；默认取当前登录用户。显式传入便于脚本/测试调用。

    Returns:
        授予后的行结构（:func:`list_subject_grants` 的元素同构）。

    Raises:
        PermissionDenied: 非超管、自授、授予自己没有的码或超出自身数据范围。
        ValidationError: 编码未登记 / 主体不存在 / 有效期非法 /
            **目标账号是超级管理员**（超管已拥有全部权限，逐项下发会造成假状态）。
    """
    note = (note or "").strip() if isinstance(note, str) else ""
    actor = _require_super_for_write(
        actor, ACTION_GRANT, subject_type, subject_id, code, note)
    subject_type = normalize_subject_type(subject_type)
    subject_id, subject_entity = _subject_entity(subject_type, subject_id)
    code = ensure_code(code)
    if subject_type == SUBJECT_USER and role_of(subject_entity) == SUPER \
            and int(subject_id) != int(getattr(actor, "id", 0)):
        # 2026-12-08 客户裁定：超管参与业务且拥有最高权限 —— `has_grant` 对 super
        # **恒返回 True**，超管不靠授权点取得权限。因此下发到超管账号不会改变任何
        # 业务判定，只会在界面上造出「显示已授予、实际不读这一行」的假状态，
        # 故在服务层直接拒绝（拒绝逻辑保留，理由按新口径改写）。
        raise ValidationError(
            "超管已拥有全部权限，逐项下发无意义且会造成假状态，无需也不应下发授权点")
    expire_at = normalize_expires_at(expires_at)
    now = _now()
    if expire_at is not None and expire_at <= now:
        raise ValidationError("有效期必须晚于当前时间；如需长期有效请留空")
    _enforce_write_gates(
        actor, ACTION_GRANT, subject_type, subject_id, subject_entity, code, note)

    row = _row_of_subject(subject_type, subject_id, code)
    if row is None:
        old_text = "未授予"
        row = PermissionGrant(
            subject_type=subject_type, subject_id=subject_id, permission_code=code,
            enabled=True, expire_at=expire_at,
            granted_by=getattr(actor, "id", None),
        )
        db.session.add(row)
        changed = True
    else:
        old_text = _state_text(bool(row.enabled), row.expire_at, now)
        was_effective = bool(row.enabled) and (
            row.expire_at is None or row.expire_at > now)
        changed = (
            not was_effective or row.expire_at != expire_at
            or row.granted_by != getattr(actor, "id", None)
        )
        row.enabled = True
        row.expire_at = expire_at
        row.granted_by = getattr(actor, "id", None)

    new_text = _state_text(True, expire_at, now)
    write_log(
        ACTION_GRANT, OBJECT_TYPE, _subject_object_id(subject_type, subject_id),
        _audit_detail(subject_type, subject_id, subject_entity, code, old_text,
                      new_text, expire_at, note, idempotent=not changed),
        operator=_operator_name(actor),
    )
    db.session.commit()
    return _row_dict(
        row, now,
        {getattr(actor, "id", None): getattr(actor, "real_name", "")},
        subject_name=_subject_name(subject_type, subject_entity),
    )


def revoke_subject(subject_type, subject_id, code, *, note=None,
                   actor=None) -> Optional[dict]:
    """按个人 / 角色 / 部门撤销授权点（**只有超管**可调用）。

    Args:
        note: 备注，写入审计 detail。
        actor: 操作人，默认当前登录用户。

    Returns:
        撤销后的行结构；该主体**从未持有过**此授权点时返回 ``None``
        （不凭空建行，仅留一条"幂等调用"审计）。

    Raises:
        PermissionDenied / ValidationError: 同 :func:`grant_subject`。
    """
    note = (note or "").strip() if isinstance(note, str) else ""
    actor = _require_super_for_write(
        actor, ACTION_REVOKE, subject_type, subject_id, code, note)
    subject_type = normalize_subject_type(subject_type)
    subject_id, subject_entity = _subject_entity(subject_type, subject_id)
    code = ensure_code(code)
    _enforce_write_gates(
        actor, ACTION_REVOKE, subject_type, subject_id, subject_entity, code, note)
    now = _now()

    row = _row_of_subject(subject_type, subject_id, code)
    if row is None:
        # 从未授予过：不建行，只留痕（谁在什么时候尝试撤销了哪个授权点）。
        write_log(
            ACTION_REVOKE, OBJECT_TYPE, _subject_object_id(subject_type, subject_id),
            _audit_detail(subject_type, subject_id, subject_entity, code,
                          "未授予", "未授予", None, note, idempotent=True),
            operator=_operator_name(actor),
        )
        db.session.commit()
        return None

    old_text = _state_text(bool(row.enabled), row.expire_at, now)
    changed = bool(row.enabled)
    row.enabled = False
    new_text = _state_text(False, row.expire_at, now)
    write_log(
        ACTION_REVOKE, OBJECT_TYPE, _subject_object_id(subject_type, subject_id),
        _audit_detail(subject_type, subject_id, subject_entity, code, old_text,
                      new_text, row.expire_at, note, idempotent=not changed),
        operator=_operator_name(actor),
    )
    db.session.commit()
    return _row_dict(
        row, now,
        {getattr(actor, "id", None): getattr(actor, "real_name", "")},
        subject_name=_subject_name(subject_type, subject_entity),
    )


def grant(user_id, code, *, expires_at=None, note=None, actor=None) -> dict:
    """兼容入口：给指定账号授予授权点（签名与既有调用方保持不变）。"""
    return grant_subject(
        SUBJECT_USER, user_id, code, expires_at=expires_at, note=note, actor=actor)


def revoke(user_id, code, *, note=None, actor=None) -> Optional[dict]:
    """兼容入口：撤销指定账号的授权点（签名与既有调用方保持不变）。"""
    return revoke_subject(SUBJECT_USER, user_id, code, note=note, actor=actor)


# ---------------------------------------------------------------- 查询

def list_subject_grants(subject_type, subject_id, *,
                        now: Optional[datetime] = None) -> list[dict]:
    """主体**全部**授权点台账（含已过期 / 已撤销），按登记顺序排序。

    角色/部门页面用它展示三层配置；只有 :func:`effective_subject_grants`
    才代表该主体当前真正生效的授权点。
    """
    subject_type = normalize_subject_type(subject_type)
    subject_id, subject_entity = _subject_entity(subject_type, subject_id)
    now = now or _now()
    rows = (
        PermissionGrant.query
        .filter_by(subject_type=subject_type, subject_id=subject_id)
        .order_by(PermissionGrant.id)
        .all()
    )
    order = {code: index for index, code in enumerate(KNOWN_PERMISSION_CODES)}
    rows.sort(key=lambda r: (order.get(r.permission_code, len(order)),
                             r.permission_code))
    names = _grantor_names({r.granted_by for r in rows})
    subject_name = _subject_name(subject_type, subject_entity)
    return [
        _row_dict(row, now, names, subject_name=subject_name)
        for row in rows
    ]


def effective_subject_grants(subject_type, subject_id, *,
                             now: Optional[datetime] = None) -> set[str]:
    """该主体**此刻生效**的授权点集合（只读本层，不含继承/覆盖）。

    单层口径：``enabled`` 为真且（``expire_at`` 为空或晚于 ``now``）。
    用户最终权限由 :func:`utils.context_factory.build_permission_context`
    按个人 > 角色 > 部门逐码解释，不能简单把本函数三层结果做并集。
    """
    subject_type = normalize_subject_type(subject_type)
    subject_id = _subject_pk(subject_id)
    now = now or _now()
    rows = PermissionGrant.query.filter_by(
        subject_type=subject_type, subject_id=subject_id, enabled=True,
    ).all()
    return {
        row.permission_code for row in rows
        if row.expire_at is None or row.expire_at > now
    }


def list_grants(user_id, *, now: Optional[datetime] = None) -> list[dict]:
    """兼容入口：账号全部个人授权点台账。"""
    return list_subject_grants(SUBJECT_USER, user_id, now=now)


def effective_grants(user_id, *, now: Optional[datetime] = None) -> set[str]:
    """兼容入口：账号个人授权点中此刻生效的集合（不含角色/部门继承）。"""
    return effective_subject_grants(SUBJECT_USER, user_id, now=now)


def has_enabled_subject_grant(subject_type, subject_id, code) -> bool:
    """主体该授权点是否**启用**（不看有效期），用于差量撤销判断。"""
    subject_type = normalize_subject_type(subject_type)
    row = _row_of_subject(subject_type, _subject_pk(subject_id), code)
    return row is not None and bool(row.enabled)


def has_enabled_grant(user_id, code) -> bool:
    """兼容入口：账号该授权点是否启用（不看有效期）。"""
    return has_enabled_subject_grant(SUBJECT_USER, user_id, code)


def effective_subject_counts(subject_type, *, now: Optional[datetime] = None) -> dict:
    """``{subject_id: 生效授权点数}``（一次查询，供分层列表避免 N+1）。"""
    subject_type = normalize_subject_type(subject_type)
    now = now or _now()
    rows = PermissionGrant.query.filter_by(subject_type=subject_type,
                                           enabled=True).all()
    counts: dict = {}
    for row in rows:
        if row.expire_at is None or row.expire_at > now:
            counts[row.subject_id] = counts.get(row.subject_id, 0) + 1
    return counts


def effective_counts(*, now: Optional[datetime] = None) -> dict:
    """兼容入口：``{user_id: 生效个人授权点数}``。"""
    return effective_subject_counts(SUBJECT_USER, now=now)


def recent_subject_logs(subject_type, subject_id, limit: int = 20) -> list[OpLog]:
    """主体授权点操作流水（最新在前，含成功与拒绝）。"""
    subject_type = normalize_subject_type(subject_type)
    subject_id = _subject_pk(subject_id)
    return (
        OpLog.query
        .filter(
            OpLog.object_type == OBJECT_TYPE,
            OpLog.object_id == _subject_object_id(subject_type, subject_id),
        )
        .order_by(OpLog.id.desc())
        .limit(max(1, int(limit)))
        .all()
    )


def recent_logs(user_id, limit: int = 20) -> list[OpLog]:
    """兼容入口：账号个人授权点操作流水。"""
    return recent_subject_logs(SUBJECT_USER, user_id, limit=limit)


# ---------------------------------------------------------------- 角色 / 部门便捷入口

def grant_role(role_id, code, *, expires_at=None, note=None, actor=None) -> dict:
    return grant_subject(
        SUBJECT_ROLE, role_id, code,
        expires_at=expires_at, note=note, actor=actor)


def revoke_role(role_id, code, *, note=None, actor=None) -> Optional[dict]:
    return revoke_subject(SUBJECT_ROLE, role_id, code, note=note, actor=actor)


def list_role_grants(role_id, *, now: Optional[datetime] = None) -> list[dict]:
    return list_subject_grants(SUBJECT_ROLE, role_id, now=now)


def effective_role_grants(role_id, *, now: Optional[datetime] = None) -> set[str]:
    return effective_subject_grants(SUBJECT_ROLE, role_id, now=now)


def grant_dept(dept_id, code, *, expires_at=None, note=None, actor=None) -> dict:
    return grant_subject(
        SUBJECT_DEPT, dept_id, code,
        expires_at=expires_at, note=note, actor=actor)


def revoke_dept(dept_id, code, *, note=None, actor=None) -> Optional[dict]:
    return revoke_subject(SUBJECT_DEPT, dept_id, code, note=note, actor=actor)


def list_dept_grants(dept_id, *, now: Optional[datetime] = None) -> list[dict]:
    return list_subject_grants(SUBJECT_DEPT, dept_id, now=now)


def effective_dept_grants(dept_id, *, now: Optional[datetime] = None) -> set[str]:
    return effective_subject_grants(SUBJECT_DEPT, dept_id, now=now)
