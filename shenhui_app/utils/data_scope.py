"""统一数据范围出口（PK-05 · **第一阶段**：新出口 + 角色档位映射 + 系统调用白名单）。

施工依据
--------
* `docs/archive/施工包-权限与数据范围-V1.3.md` 的 **§PK-05「同一数据范围出口」**；
* 六档与组合语义的**真源**是 PK-04 交付的 `domain/data_scope.py`（**先读它的
  docstring**）：``ALL`` / ``DEPT_CUSTOM`` / ``DEPT_ONLY`` / ``DEPT_AND_CHILD`` /
  ``SELF`` / ``DEPT_LEAD_AND_CHILD``，以及"角色之间=并集、``dept_ids`` 与 ``self_``
  之间=OR、无角色降级为仅本人、**零权限恒假**、fail-closed 兜底"五条语义；
* `AGENTS.md` §2.4「所有查询、详情、导出、AI 工具共用同一数据范围函数」；
* 参考清单 **N26**（"登录用户为空就放行"）、**N27**（未传范围静默全量）、
  **N28**（不重写 SQL 文本）。

本阶段的边界（**务必遵守，下一阶段才迁移调用方**）
--------------------------------------------------
* 本文件**只新增**统一出口：**不改** `utils/scope.py`、**不改** `utils/customer_scope.py`，
  两个旧实现本阶段保持**原样可用**；
* 本阶段**不迁移任何调用方**（迁移清单见 §PK-05 表格，由第二阶段执行）；
* 因此现在**不会**出现"两套口径同时被同一入口调用"的风险，旧行为的回归由既有
  测试（`test_scope_roles.py` / `test_customer_scope*.py` …）继续守着。

历史缺陷的修法（§1.2 问题 b / 清单 N27）
----------------------------------------
`utils/scope.py::apply_scope` 在"模型既无 ``dept_id`` 也无 ``owner_id``"时执行
``if not conditions: return query`` —— **未过滤 = 全量**。本出口的对应修法是：

1. 解析后**必须显式拿到范围**（:func:`scope_of` 恒有返回值，绝不返回 ``None``）；
2. 模型两列都缺 → :class:`ScopeModelError`（**抛错**，不静默全量，也不是悄悄过滤成空）；
3. 零权限 / 无任何可用分支 → ``Model.id.is_(None)``（**恒假**），
   **绝不**用"不加条件"表示无限制（"无限制"只有 PK-04 的 ``DataScope.all=True`` 一种）。

角色 → 档位映射（**单一真源**，Lead 已裁定；见 :data:`ROLE_TIERS`）
-------------------------------------------------------------------
=================  ======================================================  ==========================================
角色               档位（PK-04 ``ScopeTier``）                              依据
=================  ======================================================  ==========================================
``super``          ``ALL``                                                 2026-12-08 客户裁定：超管参与业务、最高权限、不受部门限制
``gm``             ``ALL``                                                 总经理不受部门限制（与既有口径一致，D94）
``manager``        ``DEPT_AND_CHILD`` ∪ ``DEPT_LEAD_AND_CHILD``            **施工单认可的两处有意修正之一**（"子部门"档）：
                                                                           本部门及以下 + 他担任 ``dept.leader_id`` 的部门及以下
``staff``          ``SELF``                                                本人主负责（协办见下方"扩展点"）
``anon`` / 未登录   （无档位）``is_empty()`` 恒假                          fail-closed，与现状一致
=================  ======================================================  ==========================================

三点纪律：

1. **角色名 → 档位只在本文件的 :data:`ROLE_TIERS` 里解析**，不得散落到调用方，
   也不要在领域层（`domain/**`）发明口径 —— PK-04 只接受"随标签一起传入的档位"；
2. 档位随**角色名**走（``ctx.role``），**不**按"部门负责人布尔列"或"我所属部门"
   猜测；``manager`` 的第二档来自 ``depts.leader_id``（PK-03/PK-06），
   与 ``users.dept_id`` **无关**（经理可以挂在总部而同时负责下级部门）；
3. ``manager`` 档**不含** ``SELF``：经理看到的是"本部门及以下 + 我负责的部门及以下"
   两个部门的并集，**不**额外并入"我在别的部门主负责的记录"（按裁定档位实现）。

协办 / 公共池 / locked / 授权点：本阶段的**扩展点**（不迁移、不改写）
--------------------------------------------------------------------
`utils/customer_scope.py` 现有语义（本人协办 ``CustomerCoOwner``、公共池
（含板块闸门）、``locked`` 仅 GM/SUPER、``customer.view.all`` / ``view.dept``
授权点、``is_deleted`` 排除、销售条线 ``in_sales_scope``）**本阶段一律保留可用**。
统一出口为此留两个显式扩展点，供第二阶段落地（**本阶段不改任何调用方**）：

* ``extra_or=(...)`` —— 允许在同一档位内**追加 OR 分支**。协办
  （``Customer.id.in_(有效协办子查询)``）、公共池
  （``and_(pool_status=='public', 板块闸门)``）、``locked``
  （``pool_status=='locked'``）、部门授权点（``and_(pool_status=='private',
  dept_id == ctx.dept_id)``）都用它叠加。**它只在档位非恒假时生效**——恒假档位
  不能被 OR 分支"救回来"（否则就是 fail-open）；
* ``extra_scope=DataScope`` —— 允许调用方把**显式判定过的授权点**（如
  ``customer.view.all`` → ``DataScope(all=True)``）经 PK-04 的 :func:`combine`
  并进角色档位。这是**唯一**能把恒假档位放开的通道，且**必须由调用方在授权点
  判定通过后**自己传入：入口绝不替调用方放行。

系统调用白名单（清单 **N26**）
------------------------------
内部调用（APScheduler 定时任务、CLI/运维脚本、智能体只读工具）**不得**用
"未登录就放行"判断。本出口要求它们**显式声明**：

::

    from utils.data_scope import scoped, system_call
    scoped(Contract.query, Contract, system_call="scheduler")

:class:`SystemCall` 只能由 :data:`SYSTEM_CALL_WHITELIST` 里的名字构造，
未登记的名字**抛 ValueError**（配置错误立刻暴露，不静默放行）。
**未登录仍然恒假**（与现状一致）：``ctx=None`` 时按当前 Flask-Login 用户构造
上下文，未登录 = ``anon`` = 零权限。

依赖方向（AGENTS §2）
---------------------
本文件属 `utils/` 横切能力层，**允许**触库（一次查全部门快照）；领域规则全部来自
`domain/data_scope.py`，本文件**不**解析、**不**拼接、**不**重写任何 SQL 文本
（N28），只用 SQLAlchemy 条件对象。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from flask import abort, has_request_context
from flask_login import current_user
from sqlalchemy import or_

from domain.context import GM, MANAGER, STAFF, SUPER, PermissionContext
from domain.data_scope import (ANON, DataScope, ScopeTier, combine,
                               led_dept_ids, resolve_roles)
from extensions import db
from models import Customer, Dept
from utils.context_factory import build_permission_context

__all__ = [
    "ANON",
    "ROLE_TIERS",
    "SYSTEM_CALL_WHITELIST",
    "ScopeModelError",
    "ScopeViolationError",
    "SystemCall",
    "assert_all_in_scope",
    "assert_in_scope",
    "current_context",
    "role_tiers",
    "scope_of",
    "scoped",
    "scoped_or_404",
    "system_call",
    "visible",
]


# ---------------------------------------------------------------- 角色 → 档位

#: **角色 → 档位**的单一真源（Lead 裁定，逐条依据见模块 docstring 的表格）。
#: 键是 `domain.context.role_of()` 的五种取值（小写）；值是 PK-04 的档位**元组**
#: ——元组里多于一项表示"多档并集"（`manager` 是本项目唯一的多档角色）。
#: 未登记的键一律**没有档位**（= 恒假），不适用 PK-04"无角色降级为仅本人"
#: （那条只用于"已登录但没有可用角色"；这里未登记的键含 `anon`）。
ROLE_TIERS: dict[str, tuple[ScopeTier, ...]] = {
    # 超管：2026-12-08 客户裁定「参与业务、拥有最高权限、不受部门限制」。
    SUPER: (ScopeTier.ALL,),
    # 总经理：全部销售部门的数据，不受本部门限制（D94 已修正）。
    GM: (ScopeTier.ALL,),
    # 部门经理：本部门及以下 ∪ 我担任 dept.leader_id 的部门及以下。
    # 前者是"子部门"档（施工单认可的有意修正之一），后者是 PK-06 自补档。
    MANAGER: (ScopeTier.DEPT_AND_CHILD, ScopeTier.DEPT_LEAD_AND_CHILD),
    # 员工：本人主负责（协办由 customer 专用包装经 extra_or 叠加，见模块 docstring）。
    STAFF: (ScopeTier.SELF,),
    # 匿名 / 未登录：**没有档位** → DataScope() → is_empty() 恒假（fail-closed）。
    ANON: (),
}


def role_tiers(ctx_or_role: Any) -> tuple[tuple[str, ScopeTier], ...]:
    """角色 → ``(角色名, 档位)`` 二元组序列（:data:`ROLE_TIERS` 的读取口）。

    入参可以是 ``PermissionContext``（读 ``.role``），也可以是角色名字符串。
    未登记 / ``None`` / 空串 / ``anon`` 一律返回**空序列**（= 恒假），
    绝不回落到"仅本人"以外的任何放大口径。
    """
    role = (ctx_or_role if isinstance(ctx_or_role, str)
            else getattr(ctx_or_role, "role", None))
    label = str(role).strip().lower() if role is not None else ANON
    return tuple((label, tier) for tier in ROLE_TIERS.get(label, ()))


# ---------------------------------------------------------------- 系统调用白名单

#: **系统调用白名单**（清单 N26）：只有登记在这里的内部通道才能声明为系统调用。
#: 新增通道**必须改这张表**（单一真源），不许调用方自造字符串。
SYSTEM_CALL_WHITELIST: frozenset[str] = frozenset({
    # APScheduler 独立进程：组织同步、回收候选、健康度重算、看板聚合 …
    "scheduler",
    # 命令行 / 运维脚本：一次性回填、对账、迁移后的数据修订 …
    "cli",
    # V1.3 §3.1 客户关系智能体的只读工具（search_customers / stats_by_dimension …）
    "ai_tool",
})


@dataclass(frozen=True, slots=True)
class SystemCall:
    """**显式声明**的系统调用（清单 N26）。

    只有 :data:`SYSTEM_CALL_WHITELIST` 里的名字能构造（校验在
    :meth:`__post_init__`，所以绕过 :func:`system_call` 直接构造也拦得住）。
    数据范围上它等价于 ``DataScope(all=True)``，但与"某个人登录了"在**审计上
    可区分**：日志 / 测试 / 报错里都能看出这批数据是哪个内部通道取的。
    """

    name: str

    def __post_init__(self) -> None:
        if self.name not in SYSTEM_CALL_WHITELIST:
            raise ValueError(
                f"未登记的系统调用：{self.name!r}；白名单 = "
                f"{sorted(SYSTEM_CALL_WHITELIST)}（清单 N26：内部调用必须显式声明）")


def system_call(name: str) -> SystemCall:
    """构造系统调用标记（白名单校验见 :meth:`SystemCall.__post_init__`）。"""
    return SystemCall(name=str(name).strip())


# ---------------------------------------------------------------- 异常


class ScopeModelError(TypeError):
    """模型既无 ``dept_id`` 也无 ``owner_id``：无法解析数据范围，**必须抛错**。

    对应 ``utils/scope.py`` 的历史缺陷 ``if not conditions: return query``
    （静默全量，清单 N27）。本出口宁可让调用方当场看见编程错误，也绝不静默放行。
    """


class ScopeViolationError(Exception):
    """对象越出当前数据范围（批量校验用，PK-07 据此**整体拒绝**该批）。

    ``out_of_scope_ids`` / ``reasons`` 供调用方直接组装错误响应，避免只有一段
    无法机读的文本。单对象旧调用仍可只传 ``message``。
    """

    def __init__(self, message: str, *, out_of_scope_ids: Iterable[Any] = (),
                 reasons: dict[Any, str] | None = None):
        super().__init__(message)
        self.out_of_scope_ids = tuple(out_of_scope_ids)
        self.reasons = dict(reasons or {})


# ---------------------------------------------------------------- 上下文解析


def current_context() -> PermissionContext:
    """按当前请求的登录用户构造 :class:`PermissionContext`。

    无请求上下文 / 未登录 → ``PermissionContext()``（``role='anon'``）→ 恒假。
    这是"未登录默认不放行"的落地位置，**不**是系统调用通道（见
    :class:`SystemCall`）。
    """
    user = current_user if has_request_context() else None
    return build_permission_context(user)


def _as_context(ctx: Any) -> PermissionContext | SystemCall:
    """把入参归一成上下文对象（``None`` 由调用方先转成 :func:`current_context`）。"""
    if isinstance(ctx, (PermissionContext, SystemCall)):
        return ctx
    if hasattr(ctx, "is_authenticated"):
        # 兼容旧调用方传 User：未登录的 User 会被工厂转成 anon（恒假）。
        return build_permission_context(ctx)
    if hasattr(ctx, "role"):
        # 鸭子类型上下文（测试 / 第二阶段 customer 包装可用轻量对象）。
        return ctx
    raise TypeError(
        "ctx 只接受 PermissionContext / SystemCall / User / 带 role 的上下文对象，"
        f"收到 {type(ctx).__name__}")


def _resolve_ctx(ctx: Any, system_call_name: Any) -> PermissionContext | SystemCall:
    """``ctx`` 与 ``system_call=`` 二者取一；都缺 → 当前请求上下文。

    ``system_call=`` 接受**白名单字符串**或已构造好的 :class:`SystemCall`
    （2026-12-08：此前把 ``SystemCall`` 对象再喂给 ``system_call()``，``str()``
    后变成 ``"SystemCall(name='cli')"`` 而被误拒，属类型契约不一致）。
    """
    if system_call_name is not None:
        if ctx is not None:
            raise ValueError(
                "ctx 与 system_call 不能同时给出：系统调用要么显式声明，"
                "要么用登录用户上下文，不允许两者混用")
        if isinstance(system_call_name, SystemCall):
            return system_call_name
        return system_call(system_call_name)
    if ctx is None:
        return current_context()
    return _as_context(ctx)


def _load_dept_rows() -> list[dict[str, Any]]:
    """一次查全「部门树 + 负责人」（PK-03 要点：子部门遍历**不要**循环查库）。

    刻意转成**普通 dict**再交给 `domain` 的构建器：SQLAlchemy 2.0 的 ``Row``
    是 ``tuple`` 子类，`domain/data_scope.build_leader_map` 会把 ``row[1]``
    当成负责人（那里刚好是 ``parent_id``）—— 转 dict 才能让按名取值生效。
    """
    rows = db.session.query(Dept.id, Dept.parent_id, Dept.leader_id).all()
    return [{"id": row.id, "parent_id": row.parent_id, "leader_id": row.leader_id}
            for row in rows]


def scope_of(ctx: Any = None, *, system_call: Any = None,
             dept_rows: Any = None) -> DataScope:
    """把上下文解析成 PK-04 的 :class:`DataScope`（**单一真源出口**）。

    Args:
        ctx: ``PermissionContext`` / ``SystemCall`` / User / 带 ``role`` 的对象；
            ``None`` → 当前请求的登录用户（未登录 = anon = 恒假）。
        system_call: 白名单里的系统调用名（如 ``"scheduler"``）；与 ``ctx`` 互斥。
        dept_rows: 部门行（``id`` / ``parent_id`` / ``leader_id``）快照；
            ``None`` → 现查一次全表（供纯逻辑测试注入夹具）。

    返回值**永远是** :class:`DataScope`：可能是 ``all=True``（唯一无限制表示）、
    有限集合、或者 :meth:`DataScope.is_empty` 为真的零权限。
    **绝不返回 ``None``、也绝不"不返回范围"**（N27）。
    """
    resolved = _resolve_ctx(ctx, system_call)

    # 系统调用：唯一由"显式声明"得到的无限制范围（白名单构造时已校验）。
    if isinstance(resolved, SystemCall):
        return DataScope(all=True)

    entries = role_tiers(resolved)
    if not entries:
        # anon / 未登录 / 未登记角色：恒假。
        # **刻意不调用** resolve_roles 的"无角色降级为仅本人"（PK-04 组合语义第 3 条
        # 只适用于"已登录但没有可用角色"）；未登录必须按第 4 条 fail-closed。
        return DataScope()

    rows = dept_rows if dept_rows is not None else _load_dept_rows()
    return resolve_roles(
        entries,
        authenticated=True,
        dept_id=getattr(resolved, "dept_id", None),
        source=rows,
        lead_dept_ids=led_dept_ids(getattr(resolved, "user_id", None), rows),
    )


# ---------------------------------------------------------------- SQL 构造


def _scope_columns(model: Any) -> tuple[bool, bool]:
    """模型是否有 ``dept_id`` / ``owner_id`` 两列。"""
    return hasattr(model, "dept_id"), hasattr(model, "owner_id")


def _require_scopeable(model: Any, has_dept: bool, has_owner: bool) -> None:
    """两列都缺 → 抛 :class:`ScopeModelError`（**绝不静默返回全量**）。

    检查刻意**排在** ``all=True`` 短路之前：即便当前是超管/系统调用，"这个模型
    能不能按数据范围过滤"仍是调用方的编程契约，早暴露胜过早放行。
    """
    if not (has_dept or has_owner):
        raise ScopeModelError(
            f"模型 {getattr(model, '__name__', model)!r} 既无 dept_id 也无 owner_id，"
            "无法解析数据范围；请给模型补列，或对确实需要跨范围取数的内部调用"
            "显式声明 data_scope.system_call(...)。绝不静默返回全量（清单 N27）")


def _as_int(value: Any) -> int | None:
    """归一 id：``None`` / 空串 / 非数字 / ``0`` 都当成"无"（与 ``domain`` 同口径）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value or None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text) or None
    except (TypeError, ValueError):
        return None


def _scope_parts(model: Any, scope: DataScope, *, has_dept: bool, has_owner: bool,
                 user_id: Any) -> list[Any]:
    """本档位对应的 SQL **OR 分支**列表；**空列表 = 恒假**。

    * ``dept_ids`` 与 ``self_`` 之间是 **OR**（PK-04 组合语义第 2 条），
      写成 AND 会同时漏掉"本部门里别人的记录"和"我在别的部门的记录"；
    * ``user_id`` 拿不到（``None`` / ``0`` / 非数字）时 **``self_`` 分支不产出**：
      否则 ``owner_id == None`` 会退化成 ``IS NULL``，反而命中"无负责人"的脏行
      ——那才是放大权限；
    * 模型缺某一列时该分支静默不产出是对的：模型根本没有这个维度，
      剩下为空即恒假（fail-closed），而不是放行。
    """
    if scope.is_empty():
        return []
    parts: list[Any] = []
    if has_dept and scope.dept_ids:
        parts.append(model.dept_id.in_(sorted(scope.dept_ids)))
    if has_owner and scope.self_:
        uid = _as_int(user_id)
        if uid is not None:
            parts.append(model.owner_id == uid)
    return parts


def _combine_extra_scope(scope: DataScope, extra_scope: Any) -> DataScope:
    if extra_scope is None:
        return scope
    if not isinstance(extra_scope, DataScope):
        raise TypeError(
            "extra_scope 只接受 domain.data_scope.DataScope（PK-04），收到 "
            f"{type(extra_scope).__name__}")
    return combine(scope, extra_scope)


# ---------------------------------------------------------------- 公开出口


def scoped(query: Any, model: Any, ctx: Any = None, *,
           system_call: Any = None, extra_scope: DataScope | None = None,
           extra_or: Any = ()) -> Any:
    """给查询对象叠加当前数据范围（**取代** ``utils/scope.apply_scope``）。

    Args:
        query: SQLAlchemy ``Query``（或 ``select()`` 的等价物，只要 ``.filter`` 可链）。
        model: 被查询的模型类；**既无 ``dept_id`` 也无 ``owner_id`` → 抛
            :class:`ScopeModelError`**（不静默全量）。
        ctx / system_call: 见 :func:`scope_of`。
        extra_scope: 调用方**显式判定过**的补充范围（授权点等），经 :func:`combine`
            并入角色档位；这是唯一能放开恒假档位的通道，须由调用方自己对授权点负责。
        extra_or: 追加的 OR 分支序列（协办客户、公共池、locked、部门授权点 …）。
            只在档位非恒假时生效 —— 恒假档位不会被 OR 分支救回来。

    返回新的 ``Query``（不修改入参）。语义：

    * ``all=True`` → 原样返回（唯一无限制表示）；
    * 否则 ``WHERE (档位分支 OR extra_or...)``；
    * 零权限 / 无可用分支 → ``WHERE Model.id IS NULL``（**恒假**），
      **不是**"不加条件"。

    分页 ``total`` 必须与本函数同源（先过滤再分页，不要在 Python 里二次过滤，
    §PK-05 要点）。
    """
    has_dept, has_owner = _scope_columns(model)
    _require_scopeable(model, has_dept, has_owner)

    resolved = _resolve_ctx(ctx, system_call)
    scope = _combine_extra_scope(scope_of(resolved), extra_scope)
    if scope.all:
        # 无限制：不加条件是对的（"无限制"由 all=True 显式表达，不是"忘了传范围"）。
        return query

    user_id = getattr(resolved, "user_id", None)
    parts = _scope_parts(model, scope, has_dept=has_dept, has_owner=has_owner,
                         user_id=user_id)
    if not parts:
        return query.filter(model.id.is_(None))

    clauses = list(parts) + list(extra_or)
    return query.filter(or_(*clauses))


def visible(obj: Any, ctx: Any = None, *, system_call: Any = None,
            extra_scope: DataScope | None = None,
            dept_rows: Any = None) -> bool:
    """单对象是否在当前数据范围内（**取代** ``utils/scope.in_scope``）。

    与 :func:`scoped` **同口径**：``dept_ids`` 与 ``self_`` 之间是 OR，
    判定的"我"取自上下文的 ``user_id``（不是对象上的任意 ``owner_id``）。
    ``all=True`` 恒真；零权限恒假；``owner_id`` 取不到（``None``）不算命中。
    模型两列都缺 → 抛 :class:`ScopeModelError`。

    注意：软删（``is_deleted``）、公共池状态、locked 等**业务**条件不在这里，
    由调用方（第二阶段的 customer 专用包装）在查询 / 判定上叠加。
    """
    model = type(obj)
    has_dept, has_owner = _scope_columns(model)
    _require_scopeable(model, has_dept, has_owner)

    resolved = _resolve_ctx(ctx, system_call)
    scope = _combine_extra_scope(
        scope_of(resolved, dept_rows=dept_rows), extra_scope)
    if scope.all:
        return True
    return scope.allows(
        user_id=getattr(resolved, "user_id", None),
        dept_id=getattr(obj, "dept_id", None) if has_dept else None,
        owner_id=getattr(obj, "owner_id", None) if has_owner else None,
    )


def assert_all_in_scope(objs_or_ids: Any, ctx: Any = None, *,
                        system_call: Any = None,
                        extra_scope: DataScope | None = None) -> list[Any]:
    """整批数据范围校验（PK-07 唯一入口）。

    接受 Customer 对象、客户 id，或二者混合的可迭代对象。id 会先解析成
    Customer；任一条不存在、无法解析或越出当前数据范围，都汇总抛
    :class:`ScopeViolationError`，调用方据此在**任何业务写库前**整批拒绝。

    同一个上下文只解析一次部门树，逐条判定仍复用 :func:`visible` / PK-04 的
    ``DataScope.allows`` 口径。返回按入参顺序解析后的对象，空批次返回空列表。
    """
    if (isinstance(objs_or_ids, (str, bytes))
            or not isinstance(objs_or_ids, Iterable)
            or hasattr(objs_or_ids, "owner_id")
            or hasattr(objs_or_ids, "dept_id")):
        items = [objs_or_ids]
    else:
        items = list(objs_or_ids)
    if not items:
        return []

    resolved_ctx = _resolve_ctx(ctx, system_call)
    dept_rows = _load_dept_rows()
    resolved: list[Any] = []
    violations: list[tuple[Any, str]] = []
    seen_ids: set[Any] = set()

    for item in items:
        obj = item
        if not hasattr(item, "owner_id") and not hasattr(item, "dept_id"):
            customer_id = _as_int(item)
            obj = db.session.get(Customer, customer_id) if customer_id else None
            if obj is None:
                violations.append((
                    item,
                    f"客户 id={item!r} 不存在或无法解析，不能确认数据范围",
                ))
                continue

        obj_id = getattr(obj, "id", None)
        if obj_id in seen_ids:
            continue
        seen_ids.add(obj_id)

        if not visible(
                obj, resolved_ctx, extra_scope=extra_scope,
                dept_rows=dept_rows):
            violations.append((
                obj_id,
                f"{type(obj).__name__} id={obj_id!r} 超出当前数据范围",
            ))
            continue
        resolved.append(obj)

    if violations:
        reasons = {obj_id: reason for obj_id, reason in violations}
        ids = [obj_id for obj_id, _reason in violations]
        detail = "；".join(reason for _obj_id, reason in violations)
        raise ScopeViolationError(
            f"批量数据范围校验失败，整批拒绝（PK-07）；越权 ID：{ids}；{detail}",
            out_of_scope_ids=ids,
            reasons=reasons,
        )
    return resolved


def scoped_or_404(model: Any, obj_id: Any, ctx: Any = None, *,
                  system_call: Any = None,
                  extra_scope: DataScope | None = None) -> Any:
    """取单条并校验数据范围（**取代** ``utils/scope.get_scoped_or_404``）。

    与旧函数**语义一致**：不存在 → **404**；存在但越出范围 → **403**；
    命中 → 返回对象。差别只在"范围"由本出口计算，且模型两列都缺时**先抛**
    :class:`ScopeModelError`（旧实现会静默放行 —— 详情/编辑/下载的越权来源）。
    """
    has_dept, has_owner = _scope_columns(model)
    _require_scopeable(model, has_dept, has_owner)

    obj = db.session.get(model, obj_id)
    if obj is None:
        abort(404)
    if not visible(obj, ctx, system_call=system_call, extra_scope=extra_scope):
        abort(403)
    return obj


def assert_in_scope(obj: Any, ctx: Any = None, *, system_call: Any = None,
                    extra_scope: DataScope | None = None) -> Any:
    """越权校验（批量入口复用，PK-07 会用）：越权抛 :class:`ScopeViolationError`。

    与 :func:`visible` 同口径；命中时原样返回 ``obj``，便于
    ``for row in rows: assert_in_scope(row, ctx)`` 这种逐条校验的写法。
    批量入口捕获本异常后应**整体拒绝**该批（§PK-07 建议口径），
    不得在循环里静默跳过越权条目。
    """
    if not visible(obj, ctx, system_call=system_call, extra_scope=extra_scope):
        obj_id = getattr(obj, "id", None)
        reason = f"{type(obj).__name__} id={obj_id!r} 越出当前数据范围"
        raise ScopeViolationError(
            reason + "（PK-07：权限范围类错误 → 整批拒绝）",
            out_of_scope_ids=[obj_id],
            reasons={obj_id: reason},
        )
    return obj
