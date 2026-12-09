"""权限上下文工厂：把 User + PermissionGrant 组装成 PermissionContext。

本文件承担数据库访问，保持 domain/context.py 的纯净。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import and_, or_

from config import crm_enabled as _crm_enabled, crm_sales_dept_ids
from domain.context import PermissionContext, role_of, SUPER
from models import PermissionGrant, User


def build_permission_context(user: User | None, *, _now: Optional[datetime] = None) -> PermissionContext:
    """由用户对象构造完整的 PermissionContext，包括逐码解释的三层授权点。

    **优先级（PK-01）**：同一权限码按 ``个人 > 角色 > 部门`` 取最高层的显式决定：

    * 该层行 ``enabled=True`` 且未过期 → 授予，并停止向下看；
    * 该层行 ``enabled=False`` → 拒绝，并停止向下看（可压过低层的授予）；
    * 该层行 ``enabled=True`` 但已过期 → 该层没有决定，继续看下一层；
    * 三层都没有决定 → 不授予。

    这是有意的口径变更：旧实现把三层生效行做简单并集，导致“个人显式撤销后仍被
    角色授权复活”。现口径下个人撤销压过角色，角色撤销压过部门。一次性读取
    三层所有行（包括 ``enabled=False``）后逐码解释，不在循环内查库。

    超管不加载具体授权点：这是**性能短路**（省掉 user/role/dept 三次授权点查询），
    **不影响** `PermissionContext.has_grant` 对 super 返回 True —— 按 2026-12-08
    客户裁定「超管参与业务、拥有最高权限」，超管本就无需逐项授权，grants 为空
    与不空对超管的业务判定完全等价。旧注释里「业务接口通过
    can_participate_business() 拦截 super」的口径已按裁定废止。
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return PermissionContext()

    role = role_of(user)
    dept_id = getattr(user, "dept_id", None)
    base = PermissionContext.build(
        user_id=getattr(user, "id", 0),
        dept_id=dept_id,
        role=role,
        sales_dept_ids=crm_sales_dept_ids(),
        crm_enabled=_crm_enabled(),
    )

    if role == SUPER:
        # 保留短路（性能）：超管 has_grant 恒 True，见本函数 docstring。
        return base

    now = _now or datetime.now()
    user_id = getattr(user, "id", None)
    role_id = getattr(getattr(user, "role", None), "id", None)

    subjects: list[tuple[str, int]] = []
    if user_id is not None:
        subjects.append(("user", user_id))
    if role_id is not None:
        subjects.append(("role", role_id))
    if dept_id is not None:
        subjects.append(("dept", dept_id))

    if not subjects:
        return base

    # 三层一次性加载。刻意不过滤 enabled：显式拒绝本身也是更高优先级的决定。
    rows = PermissionGrant.query.filter(or_(*[
        and_(
            PermissionGrant.subject_type == subject_type,
            PermissionGrant.subject_id == subject_id,
        )
        for subject_type, subject_id in subjects
    ])).all()

    by_subject = {
        (row.subject_type, row.subject_id, row.permission_code): row
        for row in rows
    }
    codes = {row.permission_code for row in rows}
    grants: set[str] = set()
    for code in codes:
        for subject_type, subject_id in subjects:  # 已按 user -> role -> dept 排序
            row = by_subject.get((subject_type, subject_id, code))
            if row is None:
                continue
            if not row.enabled:
                break  # 显式拒绝压过低层；本码最终不授予
            if row.expire_at is None or row.expire_at > now:
                grants.add(code)
                break
            # enabled=True 但已过期：本层没有决定，继续看下一层。

    if not grants:
        return base
    return base.with_grants(grants)
