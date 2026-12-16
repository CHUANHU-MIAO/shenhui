"""角色权限服务（2026-12-16 权限模型收敛，对齐 GoodJob）。

**权限的唯一配置点是角色**（GoodJob 口径）：

- ``role_permissions``（角色×模块×动作）是 ``User.has_permission`` 的判定源；
- 角色管理页逐项配置后「发布权限」落库（服务端超管闸 + op_logs 审计）；
- 界面开通 = 同一批绑定的模块视角：整模块开通/关闭，幂等只写增量；
- 系统预设角色有**保护基线**（基础权限不可关闭，提示复制角色后调整）；
- 成员授权 = 给成员分配角色（多角色并集，User.user_roles 权威判定源），
  临时授权必须填原因与截止时间；同步 ``User.role_id`` 主角色（显示兼容）。

本服务不改变 ``has_grant``（PermissionGrant 授权点）判定——那是模块外
细粒度功能码的叠加层；部门矩阵（Permission 表）已退役为回退口径。
"""
from datetime import datetime

from extensions import db
from models import Role, RolePermission, User, UserRole
from utils.audit import write_log

# 系统预设角色：有保护基线、不可删除（GoodJob「系统预设」概念）。
PRESET_ROLE_NAMES = ("超级管理员", "总经理", "部门经理", "员工")

# 保护基线：预设角色不可关闭的绑定（删掉即业务全锁死）。
# 超管角色整表锁定（超管判定本身直通，绑定仅作为基线展示）；
# 其余预设角色至少保留客户查看（登录后的业务入口）。
PROTECTED_BASELINE_MIN = {("customer", "view")}


class RolePermissionError(Exception):
    """角色权限配置错误（校验失败 / 保护基线 / 重名等）。"""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def is_preset_role(role) -> bool:
    return bool(role) and role.name in PRESET_ROLE_NAMES


def protected_baseline(role) -> set[tuple[str, str]]:
    """该角色的保护基线：预设角色的最低保留绑定。"""
    if not is_preset_role(role):
        return set()
    if role.name == "超级管理员":
        return {(m, a) for m in ("customer", "supplier", "employee", "dept")
                for a in ("view", "edit")}
    return set(PROTECTED_BASELINE_MIN)


def _actor_name(actor):
    if actor is None:
        return "系统"
    return getattr(actor, "real_name", None) or getattr(actor, "username", None) or str(actor)


def _log(action, object_id, detail, actor):
    write_log(action, "角色权限", object_id, detail, operator=_actor_name(actor), ip="本机")


# ---------------------------------------------------------------- 角色绑定读写

def bindings(role_id) -> dict[tuple[str, str], bool]:
    """角色绑定表 {(module, action): allowed}。"""
    rows = RolePermission.query.filter_by(role_id=role_id).all()
    return {(r.module, r.action): bool(r.allowed) for r in rows}


def permission_count(role_id) -> int:
    return sum(1 for allowed in bindings(role_id).values() if allowed)


def member_count(role_id) -> int:
    """角色成员数：user_roles 启用行 + 主角色回退（去重口径近似即可）。"""
    via_table = {
        ur.user_id for ur in UserRole.query.filter_by(
            role_id=role_id, enabled=True).all()
        if ur.expires_at is None or ur.expires_at >= datetime.now()
    }
    via_primary = {
        u.id for u in User.query.filter_by(role_id=role_id).all()
    }
    return len(via_table | via_primary)


def _apply_baseline(role, new_bindings: dict[tuple[str, str], bool]):
    """保护基线强制 True；试图关闭基线 → 报错（路由层给出可读提示）。"""
    for pair in protected_baseline(role):
        if pair in new_bindings and not new_bindings[pair]:
            raise RolePermissionError(
                f"「{role.name}」是系统预设角色，必须保留基础权限"
                f"（{pair[0]}.{pair[1]}）。如需完全自定义，请先复制角色。"
            )
        if pair in new_bindings:
            new_bindings[pair] = True


def save_bindings(role_id, allowed_pairs: set[tuple[str, str]], actor=None,
                  action_label="发布权限"):
    """全量替换角色绑定（闭集内的每一格都落行，allowed 以入参为准）。

    ``allowed_pairs``：勾选为 True 的 (module, action) 集；未勾选的一律 False。
    保护基线强制 True。幂等：内容不变则不写、不刷审计。
    返回 (changed: bool, baseline_locked: set)。
    """
    from config import ACTION_KEYS, MODULE_KEYS

    role = db.session.get(Role, role_id)
    if role is None:
        raise RolePermissionError("角色不存在")

    requested = {(m, a) for (m, a) in allowed_pairs
                 if m in MODULE_KEYS and a in ACTION_KEYS}
    baseline_locked = set()
    for pair in protected_baseline(role):
        if pair not in requested:
            baseline_locked.add(pair)
        requested.add(pair)

    current = bindings(role_id)
    full = {(m, a) for m in MODULE_KEYS for a in ACTION_KEYS}
    new_state = {pair: (pair in requested) for pair in full}
    if new_state == current:
        return False, baseline_locked

    for pair, allowed in new_state.items():
        row = RolePermission.query.filter_by(
            role_id=role_id, module=pair[0], action=pair[1]).first()
        if row is None:
            row = RolePermission(role_id=role_id, module=pair[0], action=pair[1])
            db.session.add(row)
        row.allowed = allowed
        row.updated_at = datetime.now()
        row.updated_by = _actor_name(actor)

    turns_on = sorted(
        f"{m}.{a}" for (m, a), v in new_state.items()
        if v and current.get((m, a)) is not True)
    turns_off = sorted(
        f"{m}.{a}" for (m, a), v in new_state.items()
        if not v and current.get((m, a)) is True)
    detail = f"角色「{role.name}」"
    if turns_on:
        detail += f" 开通：{'、'.join(turns_on)}"
    if turns_off:
        detail += f"{'；' if turns_on else ''}关闭：{'、'.join(turns_off)}"
    if baseline_locked:
        detail += (f"；保护基线保留：{'、'.join(sorted(f'{m}.{a}' for m, a in baseline_locked))}")
    _log(action_label, role_id, detail, actor)
    return True, baseline_locked


def toggle_module(role_id, module, on: bool, actor=None):
    """界面开通：整模块一键开通/关闭（幂等，只写状态增量）。

    关闭前先查保护基线：系统预设角色的基线模块不允许整体关闭。
    """
    from config import ACTION_KEYS

    role = db.session.get(Role, role_id)
    if role is None:
        raise RolePermissionError("角色不存在")
    if not on:
        blocked = sorted(
            f"{module}.{a}" for a in ACTION_KEYS
            if (module, a) in protected_baseline(role)
            and bindings(role_id).get((module, a))
        )
        if blocked:
            raise RolePermissionError(
                f"系统预设角色必须保留基础权限（{'、'.join(blocked)}），"
                f"模块「{module}」无法整体关闭；如需自定义请先复制角色。"
            )
        keep = {pair for pair, allowed in bindings(role_id).items()
                if allowed and pair[0] != module}
        return save_bindings(role_id, keep, actor=actor,
                             action_label=f"关闭界面模块：{module}")[0]
    pairs = {(module, a) for a in ACTION_KEYS}
    changed, _ = save_bindings(
        role_id, pairs, actor=actor,
        action_label=f"开通界面模块：{module}")
    return changed


def perm_toggle(role_id, module, action, on: bool, actor=None):
    """界面开通单格微调（module.action 开/关），幂等。"""
    current = bindings(role_id)
    keep = {pair for pair, allowed in current.items()
            if allowed and pair != (module, action)}
    if on:
        keep.add((module, action))
    changed, _ = save_bindings(
        role_id, keep, actor=actor, action_label="调整角色权限")
    return changed


# ---------------------------------------------------------------- 角色生命周期

def create_role(name, remark="", copy_from_id=None, actor=None):
    """新增角色（可从现有角色复制绑定）。重名拒绝。"""
    name = (name or "").strip()
    if not name:
        raise RolePermissionError("角色名称必填")
    if Role.query.filter_by(name=name).first() is not None:
        raise RolePermissionError(f"角色「{name}」已存在")
    role = Role(name=name, status="启用", remark=(remark or "").strip())
    db.session.add(role)
    db.session.flush()
    if copy_from_id:
        src = db.session.get(Role, copy_from_id)
        if src is not None:
            for (module, action), allowed in bindings(copy_from_id).items():
                db.session.add(RolePermission(
                    role_id=role.id, module=module, action=action,
                    allowed=allowed, updated_by=_actor_name(actor)))
    _log("新增角色", role.id,
         f"角色「{name}」"
         + (f"（复制自「{db.session.get(Role, copy_from_id).name}」的权限绑定）"
            if copy_from_id and db.session.get(Role, copy_from_id) else "（空白权限，待发布）"),
         actor)
    return role


def delete_role(role_id, actor=None):
    """删除自定义角色（预设角色与仍有成员的角色拒绝）。"""
    role = db.session.get(Role, role_id)
    if role is None:
        raise RolePermissionError("角色不存在")
    if is_preset_role(role):
        raise RolePermissionError("系统预设角色不可删除")
    if member_count(role_id) > 0:
        raise RolePermissionError(f"角色「{role.name}」仍有成员，请先在成员授权中移除")
    UserRole.query.filter_by(role_id=role_id).delete()
    RolePermission.query.filter_by(role_id=role_id).delete()
    _log("删除角色", role_id, f"删除角色「{role.name}」", actor)
    db.session.delete(role)


# ---------------------------------------------------------------- 成员授权

def effective_user_role_ids(user, now=None) -> list[int]:
    """用户的生效角色 id 集（委托模型方法，便于集中 mock 与复用）。"""
    now = now or datetime.now()
    return user.effective_role_ids(now)


def assign_roles(user, role_ids, actor=None, reason="", expires_at=None):
    """给成员分配角色（全量替换启用集）。

    - user_roles 全量重写：本次未勾选的行 enabled=False（保留行与历史），
      勾选的行 enabled=True 并记录 reason / expires_at / assigned_by；
    - 同步 ``User.role_id`` = 第一个启用角色（显示兼容与旧代码回退）；
    - 角色变更即 ``bump_session_epoch``：旧会话立即失效，权限即时生效；
    - 审计「分配角色」。
    返回 (before: list[int], after: list[int])。
    """
    before = user.effective_role_ids()
    after: list[int] = []
    now = datetime.now()
    for rid in role_ids:
        if db.session.get(Role, rid) is None:
            continue
        row = UserRole.query.filter_by(user_id=user.id, role_id=rid).first()
        if row is None:
            row = UserRole(user_id=user.id, role_id=rid)
            db.session.add(row)
        row.enabled = True
        row.reason = (reason or "").strip() or None
        row.expires_at = expires_at
        row.assigned_by = _actor_name(actor)
        if rid not in after:
            after.append(rid)
    for row in UserRole.query.filter_by(user_id=user.id).all():
        if row.role_id not in after:
            row.enabled = False
    user.role_id = after[0] if after else None
    changed = sorted(set(before) ^ set(after)) or (
        sorted(before) != sorted(after))
    if before != after:
        user.bump_session_epoch()
        old_names = "、".join(
            r.name for r in Role.query.filter(Role.id.in_(before or [0])).all()) or "无"
        new_names = "、".join(
            r.name for r in Role.query.filter(Role.id.in_(after or [0])).all()) or "无"
        suffix = ""
        if expires_at:
            suffix = f"（临时授权至 {expires_at:%Y-%m-%d %H:%M}，原因：{reason or '未填写'}）"
        _log("分配角色", user.id,
             f"{user.username}：{old_names} → {new_names}{suffix}", actor)
    return before, after


# ---------------------------------------------------------------- 界面开通视图

def module_blocks(role_id):
    """界面开通卡片数据：[{module, label, allowed_pairs, state, locked_pairs}]。

    state（GoodJob 口径）：open=已开通（该模块全部动作允许）、
    partial=部分开通（查看开了但操作未全配）、closed=未开通。
    菜单显示 = 该模块 view 是否允许（菜单可见性取决于查看权限）。
    """
    from config import ACTION_KEYS, MODULE_KEYS, MODULE_LABELS

    role = db.session.get(Role, role_id)
    current = bindings(role_id)
    baseline = protected_baseline(role)
    blocks = []
    for module in MODULE_KEYS:
        allowed_pairs = {
            a for a in ACTION_KEYS if current.get((module, a))
        }
        if len(allowed_pairs) == len(ACTION_KEYS):
            state = "open"
        elif (module, "view") in allowed_pairs:
            state = "partial"
        else:
            state = "closed"
        locked = sorted(
            f"{module}.{a}" for a in ACTION_KEYS
            if (module, a) in baseline and not (
                state == "open" and (module, a) in allowed_pairs)
        ) if state != "open" else []
        blocks.append({
            "module": module,
            "label": MODULE_LABELS.get(module, module),
            "allowed_pairs": allowed_pairs,
            "state": state,
            "state_label": {"open": "已开通", "partial": "部分开通",
                            "closed": "未开通"}[state],
            "menu_visible": (module, "view") in allowed_pairs,
            "close_locked": bool(baseline & {
                (module, a) for a in ACTION_KEYS}),
            "locked_pairs": locked,
        })
    return blocks


def role_overview():
    """左列角色列表数据：成员数、权限数、是否系统预设、模块数。"""
    from config import ACTION_KEYS, MODULE_KEYS

    roles = Role.query.order_by(Role.id).all()
    out = []
    for role in roles:
        b = bindings(role.id)
        opened = sum(
            1 for m in MODULE_KEYS
            if all(b.get((m, a)) for a in ACTION_KEYS))
        out.append({
            "role": role,
            "member_count": member_count(role.id),
            "permission_count": permission_count(role.id),
            "module_count": opened,
            "is_protected": is_preset_role(role),
            "total_actions": len(MODULE_KEYS) * len(ACTION_KEYS),
        })
    return out
