"""权限上下文：封装「角色 + 授权点 + 部门」的纯领域对象。

domain 层不触库、不触 HTTP。PermissionGrant 的加载由 `utils/context_factory.py`
统一完成，调用方只需传入 user 对象即可拿到完整上下文。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Set


# 业务身份常量
SUPER = "super"
GM = "gm"
MANAGER = "manager"
STAFF = "staff"


def role_of(user) -> str:
    """按 role.name 判定业务身份；未匹配/未登录视为 staff/anon。

    注意：不再读取 User.is_dept_manager / is_general_manager 布尔列，
    这两个字段仅作为查询索引保留。
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return "anon"
    role = getattr(getattr(user, "role", None), "name", None)
    if role == "超级管理员":
        return SUPER
    if role == "总经理":
        return GM
    if role == "部门经理":
        return MANAGER
    return STAFF


# 标准 PermissionGrant 权限码
class PermissionCode:
    CUSTOMER_VIEW = "customer.view"
    CUSTOMER_VIEW_DEPT = "customer.view.dept"
    CUSTOMER_VIEW_ALL = "customer.view.all"
    CUSTOMER_EDIT = "customer.edit"
    CUSTOMER_EDIT_DEPT = "customer.edit.dept"
    CUSTOMER_EDIT_ALL = "customer.edit.all"
    CUSTOMER_FOLLOWUP = "customer.followup"
    CUSTOMER_TRANSFER = "customer.transfer"
    CUSTOMER_TRANSFER_CROSS_DEPT = "customer.transfer.cross_dept"
    CUSTOMER_RELEASE = "customer.release"
    CUSTOMER_LOCK = "customer.lock"
    CUSTOMER_APPROVE_CLAIM = "customer.approve_claim"
    CUSTOMER_EXPORT = "customer.export"
    CUSTOMER_DELETE = "customer.delete"


@dataclass(frozen=True, slots=True)
class PermissionContext:
    """一次请求/一次智能体调用内的权限上下文。

    Attributes:
        user_id:  当前用户 ID
        dept_id:  当前用户部门 ID
        role:     业务身份 super/gm/manager/staff/anon
        sales_dept_ids: 销售部门白名单
        crm_enabled:    CRM 分级模式开关
        grants:   当前用户生效的 PermissionGrant 权限码集合
    """

    user_id: int = 0
    dept_id: Optional[int] = None
    role: str = "anon"
    sales_dept_ids: Set[int] = field(default_factory=set)
    crm_enabled: bool = True
    grants: frozenset[str] = field(default_factory=frozenset)

    # -------------------- 构造器 --------------------
    @classmethod
    def build(cls, *, user_id: int, dept_id: Optional[int], role: str,
              sales_dept_ids: Optional[Set[int]] = None,
              crm_enabled: bool = True,
              grants: Optional[Set[str]] = None) -> "PermissionContext":
        """纯构造器：不读数据库，由 factory 调用。"""
        return cls(
            user_id=user_id,
            dept_id=dept_id,
            role=role,
            sales_dept_ids=sales_dept_ids or set(),
            crm_enabled=crm_enabled,
            grants=frozenset(grants) if grants else frozenset(),
        )

    # -------------------- 角色快速判断 --------------------
    @property
    def is_super(self) -> bool:
        return self.role == SUPER

    @property
    def is_gm(self) -> bool:
        return self.role == GM

    @property
    def is_manager(self) -> bool:
        return self.role == MANAGER

    @property
    def is_staff(self) -> bool:
        return self.role == STAFF

    # -------------------- 销售条线判定 --------------------
    def in_sales_scope(self) -> bool:
        """用户是否属于 CRM 销售条线可见范围。

        匿名上下文必须 fail-closed：否则「销售部门白名单为空 = 不限制」会让
        未登录请求在公共池上拿到整个池子。
        """
        if self.role == "anon":
            return False
        if self.role in (SUPER, GM):
            return True
        if not self.crm_enabled:
            return True
        if not self.sales_dept_ids:
            return True
        return self.dept_id in self.sales_dept_ids

    # -------------------- 授权点检查 --------------------
    def has_grant(self, permission_code: str) -> bool:
        """是否拥有某个动态授权点。

        【2026-12-08 客户裁定】超管参与业务、拥有最高权限、不受部门限制，
        因此对 super **恒返回 True** —— 这是"最高权限"的自然含义：无需逐项下发。
        注意 `utils/context_factory.build_permission_context` 对 super **不加载**
        grants（性能短路），但这不影响本方法的返回值：grants 集合为空与
        「是否拥有该授权点」是两件事（见 `tests/test_permission_grants.py`）。
        """
        if self.role == SUPER:
            return True
        return permission_code in self.grants

    # -------------------- 业务身份 --------------------
    def can_participate_business(self) -> bool:
        """当前身份是否可以参与客户业务动作。

        【2026-12-08 客户裁定】超管参与业务，拥有最高权限，不受部门限制，
        **含删除客户**。据此，V1.3 §3.4 对系统管理员职责的限定已收口，
        故本方法对所有身份一律 True，仅作为语义占位保留（调用方不再据此
        拦截 super；历史上也没有生产调用点）。
        """
        return True

    def can_view_public_pool(self) -> bool:
        return self.in_sales_scope()

    def with_grants(self, grants: set[str]) -> "PermissionContext":
        """返回增加授权点后的新上下文（frozen dataclass 不可变）。"""
        return self.__class__(
            user_id=self.user_id,
            dept_id=self.dept_id,
            role=self.role,
            sales_dept_ids=self.sales_dept_ids,
            crm_enabled=self.crm_enabled,
            grants=frozenset(grants) | self.grants,
        )
