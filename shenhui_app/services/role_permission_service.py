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

# 复审 P1-9：**共享预设角色基线**——0028 迁移回填与全新库 seed 播种使用
# 同一份定义，保证新装与升级的权限结果一致。口径与存量库 0028 迁移结果
# 对齐（现行为零收窄）：全部预设角色全部模块 view/edit=True，唯一例外
# assistant.edit=False（无调用方；入口由 view 与 agent.customer_agent
# 授权点控制）。超管整表 True（直通一致）。
def preset_role_baseline_pairs(role_name):
    from config import ACTION_KEYS, MODULE_KEYS
    pairs = set()
    for module in MODULE_KEYS:
        for action in ACTION_KEYS:
            if module == "assistant" and action == "edit" \
                    and role_name != "超级管理员":
                continue
            pairs.add((module, action))
    return pairs


# 保护基线：预设角色不可关闭的绑定（删掉即业务全锁死）。
# 超管角色整表锁定（超管判定本身直通，绑定仅作为基线展示）；
# 其余预设角色至少保留客户查看、样品台账、档案管理与智能体入口
# （2026-12-16 扩展：三者均为登录即用的基础能力，0028 按现行为回填）。
PROTECTED_BASELINE_MIN = {
    ("customer", "view"),
    ("sample", "view"),
    ("archive", "view"),
    ("assistant", "view"),
}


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
        # 复审：超管整表锁定随模块闭集扩展（7 模块全动作，与 has_permission
        # 直通口径一致，界面展示不再出现"关闭却直通"的矛盾）
        from config import ACTION_KEYS, MODULE_KEYS
        return {(m, a) for m in MODULE_KEYS for a in ACTION_KEYS}
    return set(PROTECTED_BASELINE_MIN)


def _actor_name(actor):
    if actor is None:
        return "系统"
    return getattr(actor, "real_name", None) or getattr(actor, "username", None) or str(actor)


def _log(action, object_id, detail, actor):
    write_log(action, "角色权限", object_id, detail, operator=_actor_name(actor), ip="本机")


# ---------------------------------------------------------------- 角色绑定读写

def seed_preset_role_permissions():
    """全新空库的预设角色权限播种（幂等：仅当角色尚无任何绑定行时播种）。

    与 0027 迁移回填的分工：迁移面向**已有数据的旧库**（按成员部门矩阵
    并集投影）；本函数面向**全新库**（init_db 建角色时迁移回填无从投影，
    按部门类型模板给预设角色开箱基线）：
    - 超级管理员 / 总经理：全模块可查可改；
    - 部门经理：sales 模板（客户可查可改、供应商/员工只读、部门与账号可查可改）；
    - 员工：other 模板（全模块只读）。
    自定义角色由 ``create_role`` 落全 FALSE 行，不在此处理。

    守卫：仅当库中**除 admin 外没有任何用户**（真正全新库）才播种——
    测试库/老库升级路径已有历史用户，播种会覆盖「角色无绑定行 → 回退
    部门矩阵」的迁移兜底口径，导致依赖矩阵夹具的既有行为变化。
    """
    from config import ACTION_KEYS, MODULE_KEYS
    from models import User as UserModel

    if UserModel.query.filter(UserModel.username != "admin").count() > 0:
        return 0

    # 复审 P1-9：改用共享基线（与 0028 迁移回填结果一致）
    baselines = {
        name: preset_role_baseline_pairs(name)
        for name in ("超级管理员", "总经理", "部门经理", "员工")
    }
    seeded = 0
    for name, pairs in baselines.items():
        role = Role.query.filter_by(name=name).first()
        if role is None:
            continue
        rows = RolePermission.query.filter_by(role_id=role.id).all()
        # 复审 P1-9 补丁：0027 迁移在**空库**（建角色在迁移之后……实际顺序为
        # 迁移链中已存在预设角色行）上按"角色成员部门矩阵投影"回填——零成员
        # 角色投影出**全 FALSE 行**，阻断矩阵回退，新装库员工瞬间全无权限。
        # 校正规则：预设角色的绑定行**全部来自迁移回填**（updated_by='迁移回填'）
        # 且与共享基线不符时，覆盖为共享基线；只要有一行是界面发布（非迁移）
        # 写的，说明有人真实配置过，不覆盖。
        if rows and any(r.updated_by != "迁移回填" for r in rows):
            continue
        desired = {(m, a): ((m, a) in pairs) for m in MODULE_KEYS for a in ACTION_KEYS}
        if rows and all(
            next((r.allowed for r in rows
                  if r.module == pair[0] and r.action == pair[1]), None) == allowed
            for pair, allowed in desired.items()
        ) and len(rows) == len(desired):
            continue  # 已与基线一致
        for module in MODULE_KEYS:
            for action in ACTION_KEYS:
                row = next((r for r in rows
                            if r.module == module and r.action == action), None)
                if row is None:
                    row = RolePermission(role_id=role.id, module=module, action=action)
                    db.session.add(row)
                row.allowed = desired[(module, action)]
                row.updated_by = "init-db"
        seeded += 1
    return seeded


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

    from config import module_enabled

    role = db.session.get(Role, role_id)
    if role is None:
        raise RolePermissionError("角色不存在")

    requested = {(m, a) for (m, a) in allowed_pairs
                 if m in MODULE_KEYS and a in ACTION_KEYS}
    # 复审"其他"项：关停模块**保持现状**——从 new_state 排除这些键（写库
    # 时跳过），而不是强制写 False。临时关闭某模块期间发布其他模块，
    # 不会清掉该模块已有授权；恢复交付后原授权仍在。
    off_pairs = {
        (m, a) for m in MODULE_KEYS for a in ACTION_KEYS
        if not module_enabled(m)
    }
    baseline_locked = set()
    for pair in protected_baseline(role):
        if pair not in requested:
            baseline_locked.add(pair)
        requested.add(pair)

    current = bindings(role_id)
    full = {(m, a) for m in MODULE_KEYS for a in ACTION_KEYS} - off_pairs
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
    from config import ACTION_KEYS, module_enabled

    role = db.session.get(Role, role_id)
    if role is None:
        raise RolePermissionError("角色不存在")
    if not module_enabled(module):
        raise RolePermissionError(
            f"模块「{module}」不在当前交付范围内，无法开通"
            "（如需启用请调整 SHENHUI_OFF_MODULES 交付配置）。"
        )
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
    # 开通：当前已开通集 ∪ 新模块全动作（2026-12-16 评审修复：不得清空其他模块）
    keep = {pair for pair, allowed in bindings(role_id).items() if allowed}
    keep |= {(module, a) for a in ACTION_KEYS}
    changed, _ = save_bindings(
        role_id, keep, actor=actor,
        action_label=f"开通界面模块：{module}")
    return changed


def perm_toggle(role_id, module, action, on: bool, actor=None):
    from config import module_enabled
    if on and not module_enabled(module):
        raise RolePermissionError(
            f"模块「{module}」不在当前交付范围内，无法开通"
            "（如需启用请调整 SHENHUI_OFF_MODULES 交付配置）。")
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
    from config import ACTION_KEYS, MODULE_KEYS
    if copy_from_id:
        src_role = db.session.get(Role, copy_from_id)
        if src_role is not None:
            for (module, action), allowed in bindings(copy_from_id).items():
                db.session.add(RolePermission(
                    role_id=role.id, module=module, action=action,
                    allowed=allowed, updated_by=_actor_name(actor)))
    else:
        # 2026-12-16 评审修复：空白角色落全量 False 行（最小权限）——
        # 没有绑定行会触发旧矩阵回退，导致"空白角色继承部门权限"。
        for module in MODULE_KEYS:
            for action in ACTION_KEYS:
                db.session.add(RolePermission(
                    role_id=role.id, module=module, action=action,
                    allowed=False, updated_by=_actor_name(actor)))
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
    name = role.name
    db.session.delete(role)
    return name


# ---------------------------------------------------------------- 成员授权

def effective_user_role_ids(user, now=None) -> list[int]:
    """用户的生效角色 id 集（委托模型方法，便于集中 mock 与复用）。"""
    now = now or datetime.now()
    return user.effective_role_ids(now)


def permanent_user_role_ids(user) -> list[int]:
    """永久分配的角色 id 集（启用且无截止时间）。

    复审 P1-4：成员授权页的**永久分配**复选框只回显/修改本集合——
    生效中的临时授权不混入回显，避免"临时角色被误勾成永久"。
    完全没有 UserRole 行的历史账号与 effective_role_ids 同口径回退主角色，
    否则抽屉会显示"未勾选"，保存时误清空原有主角色。
    """
    rows = UserRole.query.filter_by(user_id=user.id).all()
    if not rows:
        return [user.role_id] if user.role_id else []
    return [
        row.role_id
        for row in rows
        if row.enabled and row.expires_at is None
    ]


def assign_roles(user, role_ids, actor=None):
    """保存成员的**永久**角色分配（全量替换启用集，不带有效期）。

    - user_roles 全量重写：本次未勾选的行 enabled=False（保留行与历史），
      勾选的行 enabled=True 并清除临时标记（reason/expires_at）；
    - 同步 ``User.role_id`` = 第一个启用角色（显示兼容与旧代码回退）；
    - 角色变更即 ``bump_session_epoch``：旧会话立即失效，权限即时生效；
    - 审计「分配角色」。
    返回 (before: list[int], after: list[int])。

    2026-12-16 评审修复：本函数只处理永久分配；临时授权走 ``add_temp_role``，
    两者分离，杜绝"临时表单覆盖永久角色"。
    """
    before = user.effective_role_ids()
    after: list[int] = []
    for rid in role_ids:
        if db.session.get(Role, rid) is None:
            continue
        row = UserRole.query.filter_by(user_id=user.id, role_id=rid).first()
        if row is None:
            row = UserRole(user_id=user.id, role_id=rid)
            db.session.add(row)
        row.enabled = True
        row.reason = None
        row.expires_at = None
        row.assigned_by = _actor_name(actor)
        if rid not in after:
            after.append(rid)
    # 复审 P1-4：**临时行**（有截止时间）不属于永久分配管辖——既不禁用
    # 也不清除 expires_at，避免"保存永久分配把生效中的临时授权变永久/清掉"。
    for row in UserRole.query.filter_by(user_id=user.id).all():
        if row.expires_at is not None:
            continue
        if row.role_id not in after:
            row.enabled = False
    user.role_id = after[0] if after else None
    if before != after:
        user.bump_session_epoch()
        old_names = "、".join(
            r.name for r in Role.query.filter(Role.id.in_(before or [0])).all()) or "无"
        new_names = "、".join(
            r.name for r in Role.query.filter(Role.id.in_(after or [0])).all()) or "无"
        _log("分配角色", user.id,
             f"{user.username}：{old_names} → {new_names}", actor)
    return before, after


def sync_primary_role(user, role_id, actor=None):
    """旧入口（账号编辑/部门负责人升降/冻结恢复）改主角色后的双源同步。

    2026-12-16 评审修复：历史路径直接写 ``User.role_id``，与权威判定源
    ``user_roles`` 脱节。本函数在该角色行上 upsert 一条**启用、无有效期**
    的分配，并写回主角色；主角色实际变化时 bump 会话纪元并审计。

    2026-12-16 复审修复（P0）：语义明确为「**替换**主角色」——目标角色
    以外的**永久启用行全部禁用**（降级/撤权后旧高权限角色不再生效），
    仅保留**仍在有效期内**的临时行（到期自然失效）。降级账号编辑、
    部门负责人 demote 等路径由此闭环。
    """
    from datetime import datetime as _dt

    if role_id is None or db.session.get(Role, role_id) is None:
        return False
    now = _dt.now()
    before = user.effective_role_ids()
    row = UserRole.query.filter_by(user_id=user.id, role_id=role_id).first()
    if row is None:
        row = UserRole(user_id=user.id, role_id=role_id)
        db.session.add(row)
    row.enabled = True
    row.reason = None
    row.expires_at = None
    row.assigned_by = _actor_name(actor)
    # 复审 P0-1：替换语义——其他启用行中，永久行禁用；仍有效的临时行保留；
    # 已过期的临时行一并禁用（清理语义）
    for other in UserRole.query.filter(
            UserRole.user_id == user.id,
            UserRole.role_id != role_id).all():
        if not other.enabled:
            continue
        still_valid_temp = (
            other.expires_at is not None and other.expires_at > now)
        if not still_valid_temp:
            other.enabled = False
    changed = user.role_id != role_id
    user.role_id = role_id
    if changed or before != user.effective_role_ids():
        user.bump_session_epoch()
        role = db.session.get(Role, role_id)
        _log("分配角色", user.id,
             f"{user.username}：主角色同步为「{role.name}」（来自账号编辑/"
             f"部门负责人联动/冻结恢复）", actor)
    return changed


#: 管理身份角色：不允许作为**临时**授权下发（临时超管/总经理/部门经理过期后
#  仍会残留管理身份判定路径，评审 P0-1；如需临时提升，走复制角色等可控流程）。
PRIVILEGED_ROLE_NAMES = {"超级管理员", "总经理", "部门经理"}


def add_temp_role(user, role_id, actor=None, reason="", expires_at=None):
    """新增单个**临时**角色授权（只 upsert 该角色，不碰其他角色）。

    校验（GoodJob 口径）：临时授权必须填写原因和截止时间；截止时间必须
    在未来；管理身份角色（超管/总经理/部门经理）不允许临时授予。
    返回该角色 id。
    """
    role = db.session.get(Role, role_id)
    if role is None:
        raise RolePermissionError("角色不存在")
    if role.name in PRIVILEGED_ROLE_NAMES:
        raise RolePermissionError(
            f"「{role.name}」是管理身份角色，不允许临时授予；"
            "如需调整请在成员授权中保存永久角色分配。"
        )
    reason = (reason or "").strip()
    if not reason:
        raise RolePermissionError("临时授权必须填写原因")
    if expires_at is None:
        raise RolePermissionError("临时授权必须填写截止时间")
    if expires_at <= datetime.now():
        raise RolePermissionError("截止时间必须晚于当前时间")
    existing = UserRole.query.filter_by(user_id=user.id, role_id=role_id).first()
    if existing is not None and existing.enabled and existing.expires_at is None:
        raise RolePermissionError(
            f"用户已永久持有「{role.name}」，无需临时授予")
    # 复审 P1-4：无任何分配行的账号（新建后未做过角色分配）先物化主角色
    # 永久行——否则临时期间只剩临时权限，到期后连主角色都不再回退生效。
    if not UserRole.query.filter_by(user_id=user.id).first() \
            and user.role_id and user.role_id != role_id:
        base_row = UserRole.query.filter_by(
            user_id=user.id, role_id=user.role_id).first()
        if base_row is None:
            db.session.add(UserRole(
                user_id=user.id, role_id=user.role_id,
                enabled=True, assigned_by=_actor_name(actor)))
    row = existing or UserRole(user_id=user.id, role_id=role_id)
    if row.id is None:
        db.session.add(row)
    row.enabled = True
    row.reason = reason
    row.expires_at = expires_at
    row.assigned_by = _actor_name(actor)
    if user.role_id is None:
        user.role_id = role_id
    user.bump_session_epoch()
    _log("临时授权", user.id,
         f"{user.username}：临时授予「{role.name}」至 "
         f"{expires_at:%Y-%m-%d %H:%M}，原因：{reason}", actor)
    return role_id


# ---------------------------------------------------------------- 界面开通视图

def module_blocks(role_id):
    """界面开通卡片数据：[{module, label, allowed_pairs, state, locked_pairs}]。

    state（GoodJob 口径）：open=已开通（该模块全部动作允许）、
    partial=部分开通（查看开了但操作未全配）、closed=未开通。
    菜单显示 = 该模块 view 是否允许（菜单可见性取决于查看权限）。
    """
    from config import ACTION_KEYS, MODULE_KEYS, MODULE_LABELS

    from config import module_enabled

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
            "off_delivery": not module_enabled(module),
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
