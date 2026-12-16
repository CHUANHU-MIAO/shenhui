"""部门经理 ↔ 部门负责人联动（2026-12-14 客户裁定）。

业务口径：**部门经理就是部门负责人**。
- 账号角色设为「部门经理」（且启用、有部门）时，其所属部门 ``depts.leader_id``
  自动指向该账号；
- 角色不再是部门经理、账号停用/冻结/删除或调离原部门时，原部门负责人自动清空
  （若该部门还有其它启用状态的部门经理，则顺延给其中一位）；
- 在「部门负责人」页手动指派负责人时，若目标账号还不是部门经理，则自动提升为
  「部门经理」；手动撤销本部门负责人时，若其角色为部门经理且属于该部门，则降回
  「员工」，保持「一个部门一个部门经理/负责人」的单一口径。

本模块只做同步与写库前编排，不自行提交事务，由调用方统一 commit；
所有入口（账号新增/编辑/启停/删除/冻结/恢复、负责人页面）共用本模块。
"""
from config import DEPT_MANAGER, STAFF
from extensions import db
from models import Dept, Role, User, USER_STATUS_ACTIVE


def _role_id(name):
    role = Role.query.filter_by(name=name).first()
    return role.id if role is not None else None


def _is_manager_role(role_id):
    dm_id = _role_id(DEPT_MANAGER)
    return dm_id is not None and role_id == dm_id


def _is_active_manager(user):
    return (
        user is not None
        and (user.status or USER_STATUS_ACTIVE) == USER_STATUS_ACTIVE
        and user.role is not None
        and user.role.name == DEPT_MANAGER
    )


def _other_active_manager(dept_id, exclude_user_id=None):
    dm_id = _role_id(DEPT_MANAGER)
    if dm_id is None:
        return None
    query = User.query.filter(
        User.dept_id == dept_id,
        User.role_id == dm_id,
        User.status == USER_STATUS_ACTIVE,
    )
    if exclude_user_id is not None:
        query = query.filter(User.id != exclude_user_id)
    return query.order_by(User.id).first()


def replacement_leader_id(dept_id, exclude_user_id=None):
    """部门负责人脱钩后的顺延人选：本部门另一位启用经理，否则 None。"""
    alt = _other_active_manager(dept_id, exclude_user_id)
    return alt.id if alt is not None else None


def _release_dept(dept, old_user_id=None):
    """部门负责人脱钩：优先顺延给本部门另一位启用经理，否则置空。"""
    if dept is None or dept.leader_id is None:
        return
    if old_user_id is not None and dept.leader_id != old_user_id:
        return
    alt = _other_active_manager(dept.id, old_user_id)
    dept.leader_id = alt.id if alt is not None else None


def sync_user_leader(user, *, previous_dept_id=None, previous_role_id=None,
                     previous_status=None):
    """账号角色/部门/状态变化后同步部门负责人，返回被修改的部门名称列表。

    调用方负责 ``db.session.commit()`` 与操作日志。
    """
    if user is None or user.id is None:
        return []
    touched = []
    now_manager = _is_active_manager(user)
    dm_id = _role_id(DEPT_MANAGER)
    old_was_manager = (
        previous_role_id is not None
        and dm_id is not None
        and previous_role_id == dm_id
        and (previous_status or USER_STATUS_ACTIVE) == USER_STATUS_ACTIVE
    )

    # 1) 调离原部门或不再是启用经理：原负责部门脱钩
    stale_ids = set()
    if previous_dept_id and previous_dept_id != user.dept_id:
        stale_ids.add(previous_dept_id)
    if old_was_manager and not now_manager:
        for dept in Dept.query.filter_by(leader_id=user.id).all():
            stale_ids.add(dept.id)
    if previous_status == USER_STATUS_ACTIVE and (user.status or "") != USER_STATUS_ACTIVE:
        for dept in Dept.query.filter_by(leader_id=user.id).all():
            stale_ids.add(dept.id)
    for dept_id in stale_ids:
        if now_manager and dept_id == user.dept_id:
            continue
        dept = db.session.get(Dept, dept_id)
        if dept is not None and dept.leader_id == user.id:
            _release_dept(dept, user.id)
            touched.append(dept.name)

    # 2) 当前是启用部门经理：本部门负责人 = 本人
    if now_manager and user.dept_id:
        dept = db.session.get(Dept, user.dept_id)
        if dept is not None and dept.leader_id != user.id:
            dept.leader_id = user.id
            if dept.name not in touched:
                touched.append(dept.name)
    return touched


def sync_dept_leader(user, actor=None, previous_dept_id=None,
                     previous_role_id=None, previous_status=None):
    """后台/初始化等无页面入口场景的统一补联函数（不写日志，幂等）。"""
    return sync_user_leader(
        user,
        previous_dept_id=previous_dept_id,
        previous_role_id=previous_role_id,
        previous_status=previous_status,
    )


def promote_to_manager(user):
    """手动指派部门负责人时：目标账号不是经理则提升为部门经理。返回是否变更。"""
    if user is None:
        return False
    if _is_manager_role(user.role_id):
        return False
    dm_id = _role_id(DEPT_MANAGER)
    if dm_id is None:
        return False
    user.role_id = dm_id
    user.is_dept_manager = True
    user.is_general_manager = False
    # 2026-12-16 评审修复：user_roles 为权威判定源，主角色变更必须同步分配行
    from services import role_permission_service as rp_svc
    rp_svc.sync_primary_role(user, dm_id)
    return True


def demote_dept_manager(user):
    """撤销本部门负责人且其角色为部门经理时：降回员工。返回是否变更。"""
    if user is None or not _is_manager_role(user.role_id):
        return False
    staff_id = _role_id(STAFF)
    if staff_id is None:
        return False
    user.role_id = staff_id
    user.is_dept_manager = False
    # 2026-12-16 评审修复：user_roles 为权威判定源，主角色变更必须同步分配行
    from services import role_permission_service as rp_svc
    rp_svc.sync_primary_role(user, staff_id)
    return True


def sync_all_existing():
    """补齐历史数据：每个启用部门经理自动成为其所属部门负责人。"""
    dm_id = _role_id(DEPT_MANAGER)
    if dm_id is None:
        return 0
    changed = 0
    managers = (
        User.query.filter(
            User.role_id == dm_id,
            User.status == USER_STATUS_ACTIVE,
            User.dept_id.isnot(None),
        )
        .order_by(User.id)
        .all()
    )
    for user in managers:
        dept = db.session.get(Dept, user.dept_id)
        if dept is not None and dept.leader_id != user.id:
            dept.leader_id = user.id
            changed += 1
    return changed
