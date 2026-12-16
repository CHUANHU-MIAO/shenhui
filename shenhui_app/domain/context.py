"""权限上下文：封装「角色 + 授权点 + 部门」的纯领域对象。

domain 层不触库、不触 HTTP。PermissionGrant 的加载由 `utils/context_factory.py`
统一完成，调用方只需传入 user 对象即可拿到完整上下文。

权限码闭集与严格模式（PK-02，施工包-权限与数据范围-V1.3 §PK-02）
----------------------------------------------------------------
- **单一真源**：权限码只登记在 Python 里 —— 本文件的 `PermissionCode` 常量
  （17 个）加 :data:`EXTRA_PERMISSION_CODES`（其它模块显式登记的编码，当前只有
  ``agent.customer_agent``）。一期**闭集**（客户清单 **C8** 建议默认）：不开放
  客户自定义新增，因此不建权限码表、不允许任意字符串。
- **严格模式**（yudao B7 / 客户清单 B17）：`has_grant()` 与上下文构造都会先过
  闭集白名单，**查不到编码 → 判无权限**，绝不因为"库里有一行拼错的编码"而放行。
  白名单比正则更强，所以保留枚举；正则（:data:`CODE_PATTERN`）只用于格式自检，
  与 0012 迁移里的库级 ``CHECK`` 同源。
- 只读边界：本文件不查库；`permission_grants` 行由 `utils/context_factory.py`
  读入，死编码（未登记/拼错）在这里被丢弃，不会进入 `PermissionContext.grants`。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Set


# 业务身份常量
SUPER = "super"
GM = "gm"
MANAGER = "manager"
STAFF = "staff"


def role_of(user) -> str:
    """业务身份判定：由**生效角色集合**推导，优先级 超管 > 总经理 > 部门经理 > 员工。

    2026-12-16 复审修复（P0）：此前读取 ``user.role.name``（主角色），
    与生效角色口径并存两套身份判定——临时授权过期后经 ``role_of`` 的入口
    （部门负责人指派、离职处置等）仍按旧主角色放行；反之临时授予管理角色
    却不生效。改为生效角色集合推导：``user_roles`` 无分配行的历史账号由
    ``effective_role_ids`` 自动回退主角色（兼容存量），有分配行后以生效集为准。
    未匹配/未登录视为 staff/anon。
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return "anon"
    try:
        if user.has_effective_role("超级管理员"):
            return SUPER
        if user.has_effective_role("总经理"):
            return GM
        if user.has_effective_role("部门经理"):
            return MANAGER
        return STAFF
    except Exception:
        # 无应用上下文等极端情况：回退主角色名判定（保持可用）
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
    CUSTOMER_FOLLOWUP_CORRECT = "customer.followup_correct"
    CUSTOMER_FOLLOWUP_VOID = "customer.followup_void"
    CUSTOMER_TRANSFER = "customer.transfer"
    CUSTOMER_TRANSFER_CROSS_DEPT = "customer.transfer.cross_dept"
    CUSTOMER_RELEASE = "customer.release"
    CUSTOMER_LOCK = "customer.lock"
    CUSTOMER_APPROVE_CLAIM = "customer.approve_claim"
    CUSTOMER_EXPORT = "customer.export"
    CUSTOMER_DELETE = "customer.delete"
    # 授权管理员：基础字典与自定义字段定义维护（超管天然拥有）。
    ADMIN_MASTER_DATA = "admin.master_data"


# ---------------------------------------------------------------- 权限码闭集（PK-02）

#: 权限码格式：``模块.动作`` 或 ``模块.动作.范围``（如 ``customer.view`` /
#: ``customer.view.dept``）。以小写字母与下划线分段、点号连接；**段数 2～3**：
#: 现有编码 `PermissionCode` 里有 8 个三段码（``customer.view.dept`` 等），
#: 不能按"两段"卡死。本正则与 0012 迁移的库级 ``CHECK``
#: （``ck_permission_grants_code_format``）逐字同源。
CODE_PATTERN = re.compile(r"^[a-z_]+(\.[a-z_]+){1,2}$")

#: `PermissionCode` 之外、由其它模块显式登记的权限码（同样属于闭集）。
#: 新增编码必须改这里；**不开放客户自定义新增**（一期闭集，C8）。
EXTRA_PERMISSION_CODES: tuple[str, ...] = (
    # V1.3 §12.5 客户关系智能体：services/crm_agent_service.py::AGENT_GRANT
    "agent.customer_agent",
)

#: 闭集白名单（顺序 = 界面展示顺序，来自本文件常量，不另抄一份）。
_CODE_ATTRS: tuple[str, ...] = tuple(
    value for name, value in vars(PermissionCode).items()
    if not name.startswith("_") and isinstance(value, str)
)
KNOWN_PERMISSION_CODES: tuple[str, ...] = _CODE_ATTRS + EXTRA_PERMISSION_CODES
KNOWN_PERMISSION_CODE_SET: frozenset[str] = frozenset(KNOWN_PERMISSION_CODES)


def is_valid_code(code) -> bool:
    """编码是否在**闭集白名单**里（严格模式的第一道闸）。

    非字符串、空串、未登记的拼写（``customer.hack``）一律 False ——
    拼错即"查不到"，查不到即无权限，绝不回落到"放行"。首尾空白按归一处理
    （``" customer.view "`` 等价于 ``customer.view``，与
    `permission_grant_service` 的 ``.strip()`` 口径一致）。
    """
    if not isinstance(code, str):
        return False
    return code.strip() in KNOWN_PERMISSION_CODE_SET


def is_valid_format(code) -> bool:
    """编码是否满足 ``模块.动作[.范围]`` 格式（与库级 CHECK 同源）。

    格式合法 ≠ 已登记：本函数只用于自检/迁移校验，判定权限必须用
    :func:`is_valid_code`（白名单强于正则，PK-02 要点）。
    """
    if not isinstance(code, str):
        return False
    return bool(CODE_PATTERN.match(code.strip()))


def normalize_code(code) -> Optional[str]:
    """编码归一：去首尾空白；非字符串或不在闭集内返回 ``None``。

    调用方拿到 ``None`` 必须按"无权限"处理（fail-closed）。
    """
    if not is_valid_code(code):
        return None
    return code.strip()


@dataclass(frozen=True, slots=True)
class PermissionContext:
    """一次请求/一次智能体调用内的权限上下文。

    Attributes:
        user_id:  当前用户 ID
        dept_id:  当前用户部门 ID
        role:     业务身份 super/gm/manager/staff/anon
        sales_dept_ids: 销售部门白名单
        grants:   当前用户生效的 PermissionGrant 权限码集合
    """

    user_id: int = 0
    dept_id: Optional[int] = None
    role: str = "anon"
    sales_dept_ids: Set[int] = field(default_factory=set)
    grants: frozenset[str] = field(default_factory=frozenset)

    # -------------------- 构造器 --------------------
    @classmethod
    def build(cls, *, user_id: int, dept_id: Optional[int], role: str,
              sales_dept_ids: Optional[Set[int]] = None,
              grants: Optional[Set[str]] = None) -> "PermissionContext":
        """纯构造器：不读数据库，由 factory 调用。

        ``grants`` 会先过闭集白名单（严格模式）：库里遗留的旧编码/拼错编码在这里
        就被丢掉，不会进入上下文，避免下游 `in ctx.grants` 之类的写法被死编码放行。
        """
        return cls(
            user_id=user_id,
            dept_id=dept_id,
            role=role,
            sales_dept_ids=sales_dept_ids or set(),
            grants=frozenset(code for code in (grants or ()) if is_valid_code(code)),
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

        2026-12-10 起不再有 ``crm_enabled`` 开关：判定只有这一条路径
        （超管/总经理放行；白名单为空 = 不限制；否则要求本部门在白名单内）。
        """
        if self.role == "anon":
            return False
        if self.role in (SUPER, GM):
            return True
        if not self.sales_dept_ids:
            return True
        return self.dept_id in self.sales_dept_ids

    # -------------------- 授权点检查 --------------------
    def has_grant(self, permission_code: str) -> bool:
        """是否拥有某个动态授权点。

        **严格模式（PK-02）**：编码不在闭集白名单里（拼错 / 未登记 / 非字符串）
        → 一律 False。顺序上**先查白名单再看超管**：编错了的编码对任何人都不算
        「拥有」，避免留下"拼错即放行"的口子（yudao B7 / B17）。

        【2026-12-08 客户裁定】超管参与业务、拥有最高权限、不受部门限制，
        因此**已登记的**编码对 super 恒返回 True —— 这是"最高权限"的自然含义：
        无需逐项下发。注意 `utils/context_factory.build_permission_context` 对
        super **不加载** grants（性能短路），但这不影响本方法的返回值：grants
        集合为空与「是否拥有该授权点」是两件事（见 `tests/test_permission_grants.py`）。
        """
        code = normalize_code(permission_code)
        if code is None:
            return False
        if self.role == SUPER:
            return True
        return code in self.grants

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
        """返回增加授权点后的新上下文（frozen dataclass 不可变）。

        入参与 `self.grants` 都只保留闭集内的编码（严格模式：死编码不进上下文）。
        """
        return self.__class__(
            user_id=self.user_id,
            dept_id=self.dept_id,
            role=self.role,
            sales_dept_ids=self.sales_dept_ids,
            grants=(frozenset(code for code in grants if is_valid_code(code))
                    | self.grants),
        )
