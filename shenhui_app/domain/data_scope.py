"""数据范围三态 + 六档解析（纯领域：不触库、不触 HTTP、不 import models / flask / sqlalchemy）。

施工依据
--------
`docs/archive/施工包-权限与数据范围-V1.3.md` 的 **§PK-04（数据范围三态 + 五档解析）** 与
**§PK-06（"我负责的部门及子部门"档）**；参考 `docs/archive/参考-yudao-CRM-可复用清单.md`
的 B8 / B9 / B10 / B11 / B17 与 N26 / N27 / N28 / N30、§3.2 的场景表。

> 章节标题写作"五档"（对齐 yudao），档表实为**六档**：yudao 的五档
> （``ALL`` / ``DEPT_CUSTOM`` / ``DEPT_ONLY`` / ``DEPT_AND_CHILD`` / ``SELF``）加本
> 项目自补的 ``DEPT_LEAD_AND_CHILD``（⭐，见 §PK-06）。

分层边界（AGENTS §2 依赖单向）
------------------------------
本模块**只接受普通数据**：角色字符串（只作标签，见下）、`dept_id`、"指定部门" id
集合、`{id: parent_id}` 映射或部门行列表、"我负责的部门" id 集合（可用
:func:`led_dept_ids` 从"部门行 / `{部门 id: leader_id}` 映射"里算出）。
**本模块不查询数据库**：取数由 `utils/data_scope.py`（PK-05）一次查全后传进来；
子部门遍历复用 PK-03 的 :mod:`domain.dept_tree`（环抛
:class:`domain.dept_tree.DeptTreeCycleError`、超深抛
:class:`domain.dept_tree.DeptTreeDepthError`、未知部门返回空集）。

三态表示
--------
::

    @dataclass(frozen=True, slots=True)
    class DataScope:
        all: bool = False                 # 默认全 False（fail-closed）
        self_: bool = False               # 避开内置名 self
        dept_ids: frozenset[int] = frozenset()

``all=True`` 是**唯一**的"无限制"表示；其余一切情况要么是"有限集合"，要么由
:meth:`DataScope.is_empty` 判为恒假。

六档（对齐 yudao 的 `DataScopeEnum` 命名，便于对照）
----------------------------------------------------
==================================== ======================================================
:class:`ScopeTier`                    解析结果
==================================== ======================================================
``ALL`` = 1                            ``all=True``
``DEPT_CUSTOM`` = 2                    ``dept_ids = 指定部门 ∪ {自己部门}``（**不含**子部门）
``DEPT_ONLY`` = 3                      ``dept_ids = {自己部门}``
``DEPT_AND_CHILD`` = 4                 ``dept_ids = {自己部门} ∪ 全部子孙``
``SELF`` = 5                           ``self_=True``
``DEPT_LEAD_AND_CHILD`` = 6（⭐自补）  ``dept_ids = {我负责的部门} ∪ 全部子孙``；
                                      输入用 ``dept.leader_id == 当前用户``，
                                      **不是** ``users.dept_id``
==================================== ======================================================

组合语义（★ 必须逐字遵守，否则实现者一定写错）
----------------------------------------------

1. **角色之间 = 并集**（多角色取并）：一个用户有多个角色（档位）时，把每个角色解析出
   的 :class:`DataScope` 用 :func:`combine` 逐项并起来（``all`` 取或、``self_`` 取或、
   ``dept_ids`` 取并）。多角色只能得到"各角色并集"，**不会**因为"角色多"而升级成
   ``all=True``。
2. **``dept_ids`` 与 ``self_`` 之间 = OR**（不是 AND）：单对象 / 单行判定是
   ``WHERE dept_id IN (dept_ids) OR owner_id = :uid`` —— 命中部门 **或** 命中"我是
   负责人"任一成立即可见；写成 AND 会同时漏掉"本部门里别人的客户"和"我在别的部门的
   客户"。纯逻辑入口见 :meth:`DataScope.allows`。
3. **无角色 → 降级为 ``self_=True``**：已登录用户没有任何可用角色 / 档位时退到"仅本人"
   （``dept_ids=frozenset()``、``self_=True``）。**匿名不适用本条**：未登录
   （``authenticated=False``）或角色标签为 ``anon`` 时一律恒假（见第 4 条）。
4. **零权限 = 恒假**：``all=False and not dept_ids and not self_``，即
   :meth:`DataScope.is_empty()` 为真。SQL 层**必须**把它映射成
   ``Model.id.is_(None)``；**绝不允许**用"不加条件"（``return query`` / 返回 ``None``）
   表示无限制——那等于全量放行（清单 N27，`utils/scope.py` 的历史缺陷）。
5. **fail-closed 兜底**：``DEPT_ONLY`` / ``DEPT_AND_CHILD`` / ``DEPT_LEAD_AND_CHILD``
   在自己部门未知、或部门不在传入的部门快照里时**返回空集**（不是"放行"，也不是
   "静默跳过该部门只留自己"）；未知档位（拼错的字符串 / 越界数字 / ``None`` /
   布尔值）**抛 ValueError**：配置错误必须立刻暴露，静默为空会把权限故障伪装成"没数据"，
   静默放行更不可接受（``True`` 会被当成 ``1=ALL``，所以布尔值必须硬拒）。

明确不做（本包禁止事项）
------------------------

* ❌ **字符串重写式解析**（yudao 对 ``MultiDataPermissionHandler`` + JSqlParser 的透明
  WHERE 重写，清单 **N28**）：本模块只产出结构化 :class:`DataScope`，条件由 PK-05 显式
  构造，**不解析、不拼接、不重写 SQL 文本**。
* ❌ **用 ``None`` 表示"无限制"**（清单 N27）：无限制只有 ``all=True`` 一种表示。
* ❌ **``tenant_id`` 那套**（清单 **N30**）：本模块没有租户维度。
* ❌ **yudao 的"下级继承（subordinate inheritance）"**：清单已判定它漏同级、漏公海、
  漏离职调岗，且会把上级放大到 OWNER 级（含删除）。"我负责的部门"只看
  ``depts.leader_id == 当前用户``（:func:`led_dept_ids`），**不看下属是谁**；上级身份
  本身**不**放大任何范围（父部门负责人用 ``DEPT_ONLY`` 仍只拿到自己那一个部门）。

角色字符串的用法
----------------
角色名（``"manager"`` / ``"staff"`` / …）在本模块里只是 ``(角色名, 档位)`` 二元组的
**标签**：档位由调用方随标签一起传入（真源是角色配置，PK-05 负责读库），本模块**不**按
角色名硬编码档位（尤其**不**把 ``super`` / ``gm`` 写死成 ``ALL``——超管不受部门限制是
2026-12-08 客户裁定，其档位由配置给出 ``ALL``）。标签只用于"匿名判定"与可读性。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from domain import dept_tree

__all__ = [
    "ANON",
    "DataScope",
    "ScopeTier",
    "build_leader_map",
    "combine",
    "led_dept_ids",
    "parse_tier",
    "resolve_roles",
    "resolve_tier",
]

#: 匿名 / 未登录的角色标签。出现该标签的调用一律恒假（见模块 docstring 组合语义第 3、4 条）。
ANON = "anon"


# ---------------------------------------------------------------- 档位


class ScopeTier(IntEnum):
    """六档数据范围。前五档的数字码与 yudao ``DataScopeEnum`` 对齐，便于对照。"""

    ALL = 1
    DEPT_CUSTOM = 2
    DEPT_ONLY = 3
    DEPT_AND_CHILD = 4
    SELF = 5
    #: ⭐ 本项目自补：yudao 的 ``DataScope`` 表达不了"我负责的部门"，见清单 §3.2 / B9。
    DEPT_LEAD_AND_CHILD = 6


def parse_tier(value: Any) -> ScopeTier:
    """把"档位"归一成 :class:`ScopeTier`；不认识的档位**抛 ValueError**（fail-closed）。

    * 接受 :class:`ScopeTier`、档位名（``"DEPT_CUSTOM"``，大小写不敏感）、yudao 数字码
      （``2``）、数字字符串（``"4"``）；
    * 布尔值**硬拒**：``True`` 会被 ``IntEnum`` 当成 ``1=ALL`` —— 那是静默放大权限；
    * ``None`` / 越界数字 / 拼错的字符串一律 ValueError：配置错误必须立刻暴露，
      不静默为空、更不静默放行。
    """
    if isinstance(value, ScopeTier):
        return value
    if isinstance(value, bool):
        raise ValueError("布尔值不是数据范围档位（True 会被当成 1=ALL 放大权限）")
    if isinstance(value, int):
        try:
            return ScopeTier(value)
        except ValueError:
            raise ValueError(f"未知数据范围档位：{value!r}") from None
    if isinstance(value, str):
        text = value.strip()
        if text:
            upper = text.upper()
            for tier in ScopeTier:
                if tier.name == upper:
                    return tier
            try:
                return ScopeTier(int(text))
            except ValueError:
                pass
        raise ValueError(f"未知数据范围档位：{value!r}")
    raise ValueError(f"数据范围档位只接受 ScopeTier / 档位名 / yudao 数字码，收到 {value!r}")


# ---------------------------------------------------------------- 三态


@dataclass(frozen=True, slots=True)
class DataScope:
    """一次请求 / 一次智能体调用解析出的数据范围（三态）。

    Attributes:
        all:    是否无限制。``all=True`` 是**唯一**的"无限制"表示。
        self_:  是否包含"我本人负责 / 我参与"的那部分（与 ``dept_ids`` 之间是 **OR**）。
        dept_ids: 可见部门集合；对 `customers` 这类按部门归属的表即
                  ``dept_id IN dept_ids``；**不含**任何隐式子部门（子部门已在解析时展开）。
    """

    all: bool = False
    self_: bool = False
    dept_ids: frozenset[int] = frozenset()

    # -- 判定 -------------------------------------------------------------

    def is_empty(self) -> bool:
        """零权限恒假（组合语义第 4 条）：SQL 层必须映射成 ``Model.id.is_(None)``。

        ``all=False and not dept_ids and not self_``。注意这是**独立的**判定，
        不要用 ``if not scope`` / ``scope is None`` 之类的写法替代——本类刻意不实现
        ``__bool__``，避免"空范围"与"无限制"在真值判断里被混为一谈。
        """
        return not self.all and not self.dept_ids and not self.self_

    @property
    def is_unrestricted(self) -> bool:
        """是否无限制（唯一入口，便于守卫测试钉住"没有别的不受限表示"）。"""
        return self.all

    def allows(self, *, user_id: Any, dept_id: Any = None,
               owner_id: Any = None) -> bool:
        """单对象 / 单行是否落在本范围内：**``dept_ids`` 与 ``self_`` 之间是 OR**。

        对应 SQL 的 ``WHERE dept_id IN (dept_ids) OR owner_id = :uid``：

        * ``all=True`` → 恒真；
        * ``self_=True`` 且 ``owner_id == user_id`` → 真（不管部门）；
        * ``dept_id ∈ dept_ids`` → 真（不管负责人是谁）；
        * 两者都不命中 → 假（含 :meth:`is_empty` 的零权限）。

        ``user_id`` 必填，正是为了把 ``self_`` 钉在"当前用户"上，而不是任何"负责人"
        都算数。非法 / 缺省 id（``None``、``""``、非数字）一律按"不命中"处理。
        """
        if self.all:
            return True
        uid = _as_int(user_id)
        owner = _as_int(owner_id)
        if self.self_ and uid is not None and owner is not None and owner == uid:
            return True
        dept = _as_int(dept_id)
        return dept is not None and dept in self.dept_ids


def combine(*scopes: DataScope) -> DataScope:
    """多角色**并集**（组合语义第 1 条）：``all`` 取或、``self_`` 取或、``dept_ids`` 取并。

    ``combine()``（无参）返回恒假的空范围。并集**不会**因为"角色多"而升级成
    ``all=True``（只有某个角色本身就是 ``ALL`` 档才会）。
    """
    if not scopes:
        return DataScope()
    return DataScope(
        all=any(scope.all for scope in scopes),
        self_=any(scope.self_ for scope in scopes),
        dept_ids=frozenset().union(*(scope.dept_ids for scope in scopes)),
    )


# ---------------------------------------------------------------- 输入归一


def _as_int(value: Any) -> int | None:
    """归一 id：``None`` / 空串 / 非数字 / **非正数**都当成"无"。

    与 ``utils/data_scope._as_int`` **同口径**：主键是 SERIAL（从 1 开始），
    把 ``0`` 当有效 id 会让 ``user_id=0`` 与 ``owner_id=0`` 意外相等而误命中，
    导致"单对象判定"与"列表判定"分叉（2026-12-08 由 PK-05 测试发现并统一）。
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool 是 int 的子类，显式排除
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _id_set(values: Any) -> set[int]:
    """把 id 集合归一成 ``set[int]``（逐项丢弃非法 id，不做任何推测）。"""
    if values is None:
        return set()
    return {item for item in (_as_int(value) for value in values) if item is not None}


def build_leader_map(source: Any) -> dict[int, int | None]:
    """"部门行 / ``{部门 id: 负责人 id}`` 映射"归一成 ``{dept_id: leader_id}``。

    * 映射入参：键是部门 id，值是负责人 id（``None`` / 空串 = 未指派）；
    * 序列入参：元素可以是对象（``.id`` / ``.leader_id``）、字典
      （``{"id": ..., "leader_id": ...}``）或 ``(id, leader_id)`` 二元组；
    * 非法部门 id 的行被跳过；未指派负责人的部门**保留**（值是 ``None``）。

    取数仍由调用方负责（PK-05 一次查全 `depts` 后传进来），本模块不查库。
    """
    if source is None:
        return {}
    if isinstance(source, Mapping):
        result: dict[int, int | None] = {}
        for raw_id, raw_leader in source.items():
            dept_id = _as_int(raw_id)
            if dept_id is None:
                continue
            result[dept_id] = _as_int(raw_leader)
        return result
    if isinstance(source, Iterable) and not isinstance(source, (str, bytes)):
        result = {}
        for row in source:
            if isinstance(row, (tuple, list)) and not isinstance(row, Mapping):
                if len(row) < 1:
                    continue
                raw_id = row[0]
                raw_leader = row[1] if len(row) > 1 else None
            elif isinstance(row, Mapping):
                raw_id = row.get("id")
                raw_leader = row.get("leader_id")
            else:
                raw_id = getattr(row, "id", None)
                raw_leader = getattr(row, "leader_id", None)
            dept_id = _as_int(raw_id)
            if dept_id is None:
                continue
            result[dept_id] = _as_int(raw_leader)
        return result
    raise TypeError(
        "负责人映射只接受「部门行列表」或 {部门 id: 负责人 id} 映射，收到 "
        f"{type(source).__name__}")


def led_dept_ids(user_id: Any, source: Any) -> frozenset[int]:
    """"我负责的部门" id 集合 = ``{dept.id | dept.leader_id == 当前用户}``。

    **只看 ``depts.leader_id``，不看 ``users.dept_id``**（PK-06 要点：经理可以挂在总部
    而同时负责下级部门；用"我所属的部门"取子树的 yudao 做法表达不了这种组织形态）。
    本函数不查库：``source`` 是"部门行列表"或 ``{部门 id: leader_id}`` 映射。
    """
    uid = _as_int(user_id)
    if uid is None:
        return frozenset()
    mapping = build_leader_map(source)
    return frozenset(dept_id for dept_id, leader in mapping.items() if leader == uid)


def _role_entries(role_tiers: Any) -> list[tuple[str, Any]]:
    """把"``(角色名, 档位)`` 二元组序列 / ``{角色名: 档位}`` 映射"归一成二元组列表。"""
    if role_tiers is None:
        return []
    if isinstance(role_tiers, Mapping):
        return [(_role_label(name), tier) for name, tier in role_tiers.items()]
    if isinstance(role_tiers, Iterable) and not isinstance(role_tiers, (str, bytes)):
        entries: list[tuple[str, Any]] = []
        for item in role_tiers:
            if isinstance(item, (tuple, list)) and len(item) == 2:
                entries.append((_role_label(item[0]), item[1]))
            else:
                raise TypeError(
                    "角色档位只接受 (角色名, 档位) 二元组序列或 {角色名: 档位} 映射，"
                    f"收到元素 {item!r}")
        return entries
    raise TypeError(
        f"角色档位只接受二元组序列或映射，收到 {type(role_tiers).__name__}")


def _role_label(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()


# ---------------------------------------------------------------- 解析


def resolve_tier(tier: Any, *, dept_id: Any = None,
                 custom_dept_ids: Iterable[Any] = (),
                 source: Any = None,
                 lead_dept_ids: Iterable[Any] = ()) -> DataScope:
    """解析**单档**数据范围（PK-04 六档）。

    Args:
        tier: :class:`ScopeTier` / 档位名 / yudao 数字码；未知档抛 ValueError。
        dept_id: "我所属的部门"（``users.dept_id``）；``DEPT_*`` 三档需要它。
        custom_dept_ids: ``DEPT_CUSTOM`` 的"指定部门"集合（调用方校验过的普通 id）。
        source: 部门树输入——``{id: parent_id}`` 映射或部门行列表（交给
            :mod:`domain.dept_tree` 遍历，含防环与深度上限）；``DEPT_AND_CHILD`` /
            ``DEPT_LEAD_AND_CHILD`` 需要它。
        lead_dept_ids: "我负责的部门" id 集合（可由 :func:`led_dept_ids` 从
            ``dept.leader_id`` 算出）；只有 ``DEPT_LEAD_AND_CHILD`` 用它。

    fail-closed：``DEPT_ONLY`` / ``DEPT_AND_CHILD`` 在 ``dept_id`` 缺失时返回空集；
    ``DEPT_AND_CHILD`` / ``DEPT_LEAD_AND_CHILD`` 在部门不在快照里时**该部门贡献空集**
    （``dept_tree.descendant_ids`` 对未知部门返回空集）；``DEPT_LEAD_AND_CHILD`` 在
    ``lead_dept_ids`` 为空（即当前用户不是任何部门的负责人）时返回空集。
    """
    parsed = parse_tier(tier)

    if parsed is ScopeTier.ALL:
        # 唯一的不受限表示；与 dept_id / 树无关。
        return DataScope(all=True)

    if parsed is ScopeTier.SELF:
        return DataScope(self_=True)

    own = _as_int(dept_id)

    if parsed is ScopeTier.DEPT_CUSTOM:
        # 指定部门 ∪ {自己部门}，**不含子部门**。
        ids = _id_set(custom_dept_ids)
        if own is not None:
            ids.add(own)
        return DataScope(dept_ids=frozenset(ids))

    if parsed is ScopeTier.DEPT_ONLY:
        if own is None:
            return DataScope()  # 零权限恒假，绝不放过
        return DataScope(dept_ids=frozenset({own}))

    if parsed is ScopeTier.DEPT_AND_CHILD:
        if own is None:
            return DataScope()
        return DataScope(dept_ids=frozenset(
            dept_tree.descendant_ids(own, source)))

    if parsed is ScopeTier.DEPT_LEAD_AND_CHILD:
        leads = _id_set(lead_dept_ids)
        if not leads:
            return DataScope()
        ids: set[int] = set()
        for lead in leads:
            # 子孙递归复用 PK-03 的 dept_tree（防环 / 深度上限一起复用）。
            ids |= dept_tree.descendant_ids(lead, source)
        return DataScope(dept_ids=frozenset(ids))

    raise ValueError(f"未实现的数据范围档位：{parsed!r}")  # pragma: no cover


def resolve_roles(role_tiers: Any = None, *, authenticated: bool = True,
                  dept_id: Any = None,
                  custom_dept_ids: Iterable[Any] = (),
                  source: Any = None,
                  lead_dept_ids: Iterable[Any] = ()) -> DataScope:
    """多角色**并集**解析（PK-04 组合语义第 1、3、4 条）。

    Args:
        role_tiers: ``(角色名, 档位)`` 二元组序列，或 ``{角色名: 档位}`` 映射；
            ``None`` / 空序列 = "无角色"。
        authenticated: 是否已登录。``False``（匿名）一律返回恒假空范围，**不**适用
            "无角色降级"；角色标签为 ``anon`` / 空串时同样恒假（fail-closed）。
        dept_id / custom_dept_ids / source / lead_dept_ids: 与 :func:`resolve_tier` 同义，
            对每个角色的档位各解析一次。

    结果：
        * 已登录且无任何角色 → ``DataScope(self_=True)``（降级为"仅本人"）；
        * 有角色 → 各角色 :func:`combine` 并集（多角色只并集，不升级为 ``all``）；
        * 匿名 / ``anon`` 标签 → :meth:`DataScope.is_empty` 为真的空范围。
    """
    if not authenticated:
        # 匿名 fail-closed：绝不因为"没有角色"就放过（那正是历史缺陷 N27）。
        return DataScope()
    entries = _role_entries(role_tiers)
    if any(not label or label == ANON for label, _tier in entries):
        return DataScope()
    if not entries:
        # 无角色 → 降级为仅本人。
        return DataScope(self_=True)
    return combine(*(
        resolve_tier(tier, dept_id=dept_id, custom_dept_ids=custom_dept_ids,
                     source=source, lead_dept_ids=lead_dept_ids)
        for _label, tier in entries
    ))
