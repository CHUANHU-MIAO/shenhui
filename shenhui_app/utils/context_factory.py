"""权限上下文工厂：把 User + PermissionGrant 组装成 PermissionContext。

本文件承担数据库访问，保持 domain/context.py 的纯净。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from config import crm_enabled as _crm_enabled, crm_sales_dept_ids
from domain.context import PermissionContext, role_of, SUPER
from models import PermissionGrant, User


def build_permission_context(user: User | None, *, _now: Optional[datetime] = None) -> PermissionContext:
    """由用户对象构造完整的 PermissionContext，包括有效的 PermissionGrant 授权点。

    超管不加载具体授权点（系统配置/审计另有入口），只保留角色标记；
    业务接口通过 can_participate_business() 拦截 super。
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

    grants: set[str] = set()
    for subject_type, subject_id in subjects:
        rows = PermissionGrant.query.filter(
            PermissionGrant.subject_type == subject_type,
            PermissionGrant.subject_id == subject_id,
            PermissionGrant.enabled.is_(True),
        ).all()
        for row in rows:
            if row.expire_at is None or row.expire_at > now:
                grants.add(row.permission_code)

    if not grants:
        return base
    return base.with_grants(grants)
