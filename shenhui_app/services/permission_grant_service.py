"""授权点下发应用服务（D96 / 客户 A1 裁定 2026-12-08）。

背景
----
`models.PermissionGrant`（表 ``permission_grants``）与 `utils/context_factory.py`
的**读取**路径早就就位，但全仓没有"授予 / 撤销 / 查询"的写入链路 —— 客户裁定的
「超管参与业务并拥有最高权限，且**由超管给其他参与人员授予权限**」在系统里做不到
（D96）。本模块补上这条链路。

规则（**本层服务端强制**，不依赖界面隐藏按钮）
------------------------------------------------
1. **只有超级管理员**可以授予/撤销（A1）。总经理、部门经理即使持有其它权限也
   一律 ``PermissionDenied``；调用方（路由）再叠一层 403。
2. ``permission_code`` 必须是**已登记的授权点编码**（``PermissionCode`` 的 14 个
   + 其它模块显式登记的编码，见 :data:`EXTRA_PERMISSION_CODES`），禁止自由字符串：
   否则界面/接口勾错一次，库里就会留下永远不会被任何判定读取的死编码。
   同理**拒绝下发到超管账号**：超管已拥有全部权限（``has_grant`` 对 ``super``
   恒返回 True，见 2026-12-08 客户裁定），逐项下发无意义、且会在界面上造出
   「显示已授予、业务判定却根本不看这一行」的假状态。
3. 同一用户 + 同一授权点**只有一行**（与唯一约束 ``uq_permission_grant_subject``
   一致）。重复授予是**幂等更新**（续期 / 改备注 / 撤销后重新启用），不产生重复行；
   撤销是软撤销（``enabled=False``），保留行与历史，便于再次授予与审计。
4. ``expires_at`` 为空 = **长期有效**；过期过滤与 ``utils/context_factory.py``
   **同口径**：``enabled`` 为真 **且**（``expire_at`` 为空 或 晚于当前时间）。
5. 每次授予/撤销都写 ``op_logs``（操作人 = OpLog.operator、对象 = object_id、
   授权点 + 有效期 + 原值→新值 = detail、时间 = OpLog.created_at，见 AGENTS §2.6
   「关键操作必须留痕：…授权调整」）。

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
from models import OpLog, PermissionGrant, User
from utils.audit import write_log
from utils.dateutil_cn import parse_cn_date

# ---------------------------------------------------------------- 常量

#: 授权点登记主体（表里 subject_type 的三层：role / dept / user）。
#: 本服务只下发**个人**授权点（客户裁定：超管给"其他参与人员"授予权限）；
#: 角色/部门两层保持只读，避免绕过部门矩阵整层放大。
SUBJECT_USER = "user"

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
    PermissionCode.CUSTOMER_TRANSFER: "部门内移交客户",
    PermissionCode.CUSTOMER_TRANSFER_CROSS_DEPT: "跨部门移交客户",
    PermissionCode.CUSTOMER_RELEASE: "释放客户",
    PermissionCode.CUSTOMER_LOCK: "锁定 / 解锁客户",
    PermissionCode.CUSTOMER_APPROVE_CLAIM: "审批认领申请",
    PermissionCode.CUSTOMER_EXPORT: "导出客户",
    PermissionCode.CUSTOMER_DELETE: "删除客户",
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


def _target_user(user_id) -> User:
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        raise ValidationError("账号 ID 非法") from None
    user = db.session.get(User, uid)
    if user is None:
        raise ValidationError("账号不存在，无法下发授权点")
    return user


def _row_of(user_id: int, code: str) -> Optional[PermissionGrant]:
    return PermissionGrant.query.filter_by(
        subject_type=SUBJECT_USER, subject_id=user_id, permission_code=code,
    ).first()


def _grantor_names(ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: u.real_name for u in User.query.filter(User.id.in_(ids)).all()}


def _row_dict(row: PermissionGrant, now: datetime, names: Optional[dict] = None) -> dict:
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
        "user_id": row.subject_id,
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

def _audit_detail(user: User, code: str, old_text: str, new_text: str,
                  expire_at, note: str, idempotent: bool) -> str:
    """审计 detail：对象、授权点、有效期、原值→新值（AGENTS §2.6）。"""
    parts = [
        f"{user.real_name}({user.username}) 授权点 {code}（{label_of(code)}）",
        f"原值：{old_text} → 新值：{new_text}",
        f"有效期：{_expire_text(expire_at)}",
        f"备注：{note or '无'}",
    ]
    if idempotent:
        parts.append("（幂等调用，状态无变化）")
    return "；".join(parts)


def grant(user_id, code, *, expires_at=None, note=None, actor=None) -> dict:
    """给指定账号授予授权点（**只有超管**可调用）。

    幂等：同一账号 + 同一授权点只保留一行；重复授予按本次入参续期/清空有效期、
    重新启用、刷新操作人，**不新增行**。

    Args:
        user_id: 目标账号 ID（``users.id``，不是员工档案工号）。
        code:    ``PermissionCode`` 或已登记编码（见 :func:`known_codes`）。
        expires_at: 有效期；``None``/空 = 长期有效。只给日期时算到当天 23:59:59；
            早于当前时间直接拒绝（不产生"一落库就过期"的死授权）。
        note:    备注（写入审计 detail；表无 note 列，见模块 docstring）。
        actor:   操作人；默认取当前登录用户。显式传入便于脚本/测试调用。

    Returns:
        授予后的行结构（:func:`list_grants` 的元素同构），含 ``effective``。

    Raises:
        PermissionDenied: 调用者不是超级管理员。
        ValidationError: 编码未登记 / 账号不存在 / 有效期非法 /
            **目标账号是超级管理员**（超管已拥有全部权限，逐项下发会造成假状态）。
    """
    actor = require_super(actor)
    user = _target_user(user_id)
    code = ensure_code(code)
    if role_of(user) == SUPER:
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
    note = (note or "").strip() if isinstance(note, str) else ""

    row = _row_of(user.id, code)
    if row is None:
        old_text = "未授予"
        row = PermissionGrant(
            subject_type=SUBJECT_USER, subject_id=user.id, permission_code=code,
            enabled=True, expire_at=expire_at,
            granted_by=getattr(actor, "id", None),
        )
        db.session.add(row)
        changed = True
    else:
        old_text = _state_text(bool(row.enabled), row.expire_at, now)
        changed = (
            (not row.enabled) or row.expire_at != expire_at
            or row.granted_by != getattr(actor, "id", None)
        )
        row.enabled = True
        row.expire_at = expire_at
        row.granted_by = getattr(actor, "id", None)

    new_text = _state_text(True, expire_at, now)
    write_log(
        ACTION_GRANT, OBJECT_TYPE, user.id,
        _audit_detail(user, code, old_text, new_text, expire_at, note,
                      idempotent=not changed),
        operator=getattr(actor, "real_name", None) or getattr(actor, "username", ""),
    )
    db.session.commit()
    return _row_dict(row, now, {getattr(actor, "id", None): getattr(actor, "real_name", "")})


def revoke(user_id, code, *, note=None, actor=None) -> Optional[dict]:
    """撤销指定账号的授权点（**只有超管**可调用）；软撤销，保留行与历史。

    Args:
        note: 备注，写入审计 detail。
        actor: 操作人，默认当前登录用户。

    Returns:
        撤销后的行结构；该账号**从未持有过**此授权点时返回 ``None``
        （不凭空建行，仅留一条"幂等调用"审计）。

    Raises:
        PermissionDenied / ValidationError: 同 :func:`grant`。
    """
    actor = require_super(actor)
    user = _target_user(user_id)
    code = ensure_code(code)
    note = (note or "").strip() if isinstance(note, str) else ""
    now = _now()

    row = _row_of(user.id, code)
    if row is None:
        # 从未授予过：不建行，只留痕（谁在什么时候尝试撤销了哪个授权点）。
        write_log(
            ACTION_REVOKE, OBJECT_TYPE, user.id,
            _audit_detail(user, code, "未授予", "未授予", None, note, idempotent=True),
            operator=getattr(actor, "real_name", None) or getattr(actor, "username", ""),
        )
        db.session.commit()
        return None

    old_text = _state_text(bool(row.enabled), row.expire_at, now)
    changed = bool(row.enabled)
    row.enabled = False
    new_text = _state_text(False, row.expire_at, now)
    write_log(
        ACTION_REVOKE, OBJECT_TYPE, user.id,
        _audit_detail(user, code, old_text, new_text, row.expire_at, note,
                      idempotent=not changed),
        operator=getattr(actor, "real_name", None) or getattr(actor, "username", ""),
    )
    db.session.commit()
    return _row_dict(row, now, {getattr(actor, "id", None): getattr(actor, "real_name", "")})


# ---------------------------------------------------------------- 查询

def list_grants(user_id, *, now: Optional[datetime] = None) -> list[dict]:
    """该账号**全部**授权点台账（含已过期 / 已撤销），按登记顺序排序。

    界面用它回答"这个人现在有哪些、哪些过期了、谁在什么时候给的"；
    只有下属 :func:`effective_grants` 才代表"此刻真正生效"。
    """
    uid = int(user_id)
    now = now or _now()
    rows = (
        PermissionGrant.query
        .filter_by(subject_type=SUBJECT_USER, subject_id=uid)
        .order_by(PermissionGrant.id)
        .all()
    )
    order = {code: index for index, code in enumerate(KNOWN_PERMISSION_CODES)}
    rows.sort(key=lambda r: (order.get(r.permission_code, len(order)),
                             r.permission_code))
    names = _grantor_names({r.granted_by for r in rows})
    return [_row_dict(row, now, names) for row in rows]


def effective_grants(user_id, *, now: Optional[datetime] = None) -> set[str]:
    """该账号**此刻生效**的个人授权点集合（**与 context_factory 同口径**）。

    口径：``subject_type='user'`` 且 ``enabled`` 为真 且（``expire_at`` 为空 或
    晚于 ``now``）。``utils/context_factory.build_permission_context`` 读的是同一
    组条件（它还额外并入角色/部门两层），因此单用户场景下
    ``effective_grants(uid) == build_permission_context(user).grants``。
    """
    uid = int(user_id)
    now = now or _now()
    rows = PermissionGrant.query.filter_by(
        subject_type=SUBJECT_USER, subject_id=uid, enabled=True,
    ).all()
    return {
        row.permission_code for row in rows
        if row.expire_at is None or row.expire_at > now
    }


def has_enabled_grant(user_id, code) -> bool:
    """是否**启用了**该授权点（不看有效期）——用于"取消勾选即撤销"的差量判断。"""
    row = _row_of(int(user_id), code)
    return row is not None and bool(row.enabled)


def effective_counts(*, now: Optional[datetime] = None) -> dict:
    """``{user_id: 生效授权点数}``（一次查询，供列表页避免 N+1）。"""
    now = now or _now()
    rows = PermissionGrant.query.filter_by(subject_type=SUBJECT_USER,
                                           enabled=True).all()
    counts: dict = {}
    for row in rows:
        if row.expire_at is None or row.expire_at > now:
            counts[row.subject_id] = counts.get(row.subject_id, 0) + 1
    return counts


def recent_logs(user_id, limit: int = 20) -> list[OpLog]:
    """该账号的授权点操作流水（最新在前），用于详情页"谁在什么时候改了什么"。"""
    return (
        OpLog.query
        .filter(OpLog.object_type == OBJECT_TYPE, OpLog.object_id == str(user_id))
        .order_by(OpLog.id.desc())
        .limit(max(1, int(limit)))
        .all()
    )
