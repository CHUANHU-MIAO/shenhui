"""部门树纯领域工具（不触库、不触 HTTP、不 import models / flask）。

职责边界（AGENTS §2 依赖单向）
------------------------------
本模块只对「调用方传进来的部门数据」做纯函数运算：

* 输入是 **部门行列表**（任何带 ``.id`` / ``.parent_id`` 属性的对象，或
  ``{"id": ..., "parent_id": ...}`` 字典，或 ``(id, parent_id)`` 二元组），
  **或**已经建好的 ``{id: parent_id}`` 映射；``parent_id`` 为空（``None`` /
  ``""``）表示顶级部门；
* 输出是 ``int`` 的集合 / 列表；
* 模块**不查询数据库**——取数由调用方（repository / service）一次查完再传进来
  （PK-03 要点：「子部门遍历要一次查询建 map，不要在循环里查库」）。

缓存口径（PK-03 要点，务必遵守）
-------------------------------
:class:`DeptTree` 的缓存**只依赖调用方一次性传入的完整部门快照**，缓存构建时
**不带任何数据范围**：不按角色、可见部门、业务板块过滤，也不记住上一次查询的
起始部门。

数据范围必须在**拿到 id 集合之后**由调用方施加，例如::

    tree = DeptTree(Dept.query.all())          # 全量快照，不带范围
    ids = tree.descendant_ids(my_dept_id)      # {本部门} ∪ 全部子孙
    visible = ids & allowed_dept_ids           # 范围在这里施加

反过来做（先按数据范围过滤部门行、再建树）会把树剪断：被过滤掉的中间节点会让
它的子孙在树里"变成顶级部门"，同一份缓存再被另一个范围的请求复用时就是污染。
因此本模块**不提供**任何接受"可见部门集合"的入口。

防环与深度上限（PK-03 要点）
----------------------------
* ``parent_id`` 指向自己、或两条以上的链构成环时抛 :class:`DeptTreeCycleError`
  （**抛错**而不是静默截断：静默截断会把环里的部门悄悄排除出数据范围，那是一种
  越权/漏数风险，宁可让调用方看见脏数据）；
* 遍历深度超过 :data:`MAX_DEPTH`（或调用方传入的更小 ``max_depth``）抛
  :class:`DeptTreeDepthError`（兜底保护，
  正常部门层级远小于它；参照 yudao ``Short.MAX_VALUE`` 的兜底思路）。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

__all__ = [
    "MAX_DEPTH",
    "DeptTree",
    "DeptTreeError",
    "DeptTreeCycleError",
    "DeptTreeDepthError",
    "ancestor_ids",
    "ancestors",
    "build_parent_map",
    "children_index",
    "descendant_ids",
    "is_in_subtree",
    "root_ids",
    "tree",
]

#: 部门树遍历深度上限。正常企业部门不会超过 10 层；这里留足余量，只用于
#: 「脏数据成环 + 递归不收敛」时的确定性兜底。
MAX_DEPTH = 64


class DeptTreeError(ValueError):
    """部门树数据本身有问题（成环 / 过深）。"""


class DeptTreeCycleError(DeptTreeError):
    """部门 ``parent_id`` 成环（含自引用 ``parent_id == id``）。"""


class DeptTreeDepthError(DeptTreeError):
    """部门树深度超过 :data:`MAX_DEPTH`，拒绝继续遍历。"""


# ---------------------------------------------------------------- 输入归一

def _is_row_mapping(row: Any) -> bool:
    return isinstance(row, Mapping)


def _row_id(row: Any) -> Any:
    if _is_row_mapping(row):
        return row.get("id")
    return getattr(row, "id", None)


def _row_parent_id(row: Any) -> Any:
    if _is_row_mapping(row):
        return row.get("parent_id")
    return getattr(row, "parent_id", None)


def _as_int(value: Any) -> int | None:
    """归一 id：``None`` / 空串 / 非数字都当成「无」。"""
    if value is None:
        return None
    if isinstance(value, bool):  # bool 是 int 的子类，显式排除
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def build_parent_map(source: Any) -> dict[int, int | None]:
    """把「部门行列表 / ``{id: parent_id}`` 映射」归一成 ``{id: parent_id}``。

    * 映射入参：键是部门 id，值是父部门 id（``None`` / 空串 = 顶级）；
    * 序列入参：元素可以是对象（``.id`` / ``.parent_id``）、字典
      （``{"id": ..., "parent_id": ...}``）或 ``(id, parent_id)`` 二元组；
    * 重复 id 后写覆盖先写（不做去重报错：调用方传的是同一张表的快照）；
    * 非法 id（``None`` / 非数字）的行被跳过；
    * **自引用不归一成 NULL**：``parent_id == id`` 是脏数据，原样保留，让遍历时
      的环检测把它抓出来（静默当成顶级部门会把一个环藏起来）。
    """
    if source is None:
        return {}
    if isinstance(source, DeptTree):
        return dict(source.parent_map)
    if isinstance(source, Mapping):
        result: dict[int, int | None] = {}
        for raw_id, raw_parent in source.items():
            dept_id = _as_int(raw_id)
            if dept_id is None:
                continue
            result[dept_id] = _as_int(raw_parent)
        return result
    if isinstance(source, Iterable) and not isinstance(source, (str, bytes)):
        result = {}
        for row in source:
            if isinstance(row, (tuple, list)) and not isinstance(row, Mapping):
                if len(row) < 1:
                    continue
                raw_id = row[0]
                raw_parent = row[1] if len(row) > 1 else None
            else:
                raw_id = _row_id(row)
                raw_parent = _row_parent_id(row)
            dept_id = _as_int(raw_id)
            if dept_id is None:
                continue
            result[dept_id] = _as_int(raw_parent)
        return result
    raise TypeError(
        "部门树输入只接受「部门行列表」或 {id: parent_id} 映射，收到 "
        f"{type(source).__name__}")


def _as_parent_map(source: Any) -> dict[int, int | None]:
    if isinstance(source, DeptTree):
        return dict(source.parent_map)
    return build_parent_map(source)


def _check_depth(depth: int, dept_id: int, max_depth: int = MAX_DEPTH) -> None:
    if depth > max_depth:
        raise DeptTreeDepthError(
            f"部门树深度超过上限 {max_depth}（在部门 {dept_id} 处），"
            "疑似 parent_id 数据异常，拒绝继续遍历")


# ---------------------------------------------------------------- 纯函数

def children_index(parent_map: Any) -> dict[int, tuple[int, ...]]:
    """``{父部门 id: (子部门 id, ...)}``；只收 parent_id 非空且父确实存在的边。

    父不存在的 ``parent_id``（悬空引用）不进子表：否则遍历时会把"父不在快照里"
    的部门当成某个不存在的节点的子节点。
    """
    mapping = _as_parent_map(parent_map)
    buckets: dict[int, list[int]] = {}
    for dept_id, parent_id in mapping.items():
        if parent_id is None or parent_id not in mapping:
            continue
        buckets.setdefault(parent_id, []).append(dept_id)
    return {parent: tuple(sorted(children)) for parent, children in buckets.items()}


def root_ids(parent_map: Any) -> set[int]:
    """顶级部门：``parent_id`` 为空，或父部门不在快照里（悬空引用按顶级处理）。"""
    mapping = _as_parent_map(parent_map)
    return {
        dept_id for dept_id, parent_id in mapping.items()
        if parent_id is None or parent_id not in mapping
    }


def descendant_ids(dept_id: Any, source: Any, *, max_depth: int = MAX_DEPTH) -> set[int]:
    """**本部门 ∪ 全部子孙**（PK-03 约定的数据范围口径）。

    * 未知部门（不在快照里）返回空集——fail-closed：不存在的部门不进任何范围；
    * 无子部门时返回 ``{dept_id}``；
    * 检测到环抛 :class:`DeptTreeCycleError`，超深抛 :class:`DeptTreeDepthError`。
    """
    root = _as_int(dept_id)
    mapping = _as_parent_map(source)
    if root is None or root not in mapping:
        return set()
    children = children_index(mapping)
    found: set[int] = set()
    stack: list[tuple[int, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        _check_depth(depth, node, max_depth)
        if node in found:
            # 每个部门只有一个父：走到已访问节点只可能是环（含自引用）。
            raise DeptTreeCycleError(
                f"部门树成环：从部门 {root} 遍历时重复到达部门 {node}")
        found.add(node)
        for child in children.get(node, ()):
            stack.append((child, depth + 1))
    return found


def ancestor_ids(dept_id: Any, source: Any, *, max_depth: int = MAX_DEPTH) -> list[int]:
    """上级链，由近及远：``[父, 祖父, ...]``，不含自己。

    供「向上查找」使用（如判断某部门是否属于我负责的部门子树）。未知部门返回
    空列表；成环抛 :class:`DeptTreeCycleError`；超过 ``max_depth`` 抛
    :class:`DeptTreeDepthError`。
    """
    node = _as_int(dept_id)
    mapping = _as_parent_map(source)
    if node is None or node not in mapping:
        return []
    chain: list[int] = []
    seen = {node}
    current = mapping.get(node)
    while current is not None:
        _check_depth(len(chain) + 1, current, max_depth)
        if current in seen:
            raise DeptTreeCycleError(
                f"部门树成环：部门 {dept_id} 的上级链回到部门 {current}")
        seen.add(current)
        chain.append(current)
        current = mapping.get(current)
    return chain


#: 中文语序别名，与 ``ancestor_ids`` 同一实现。
ancestors = ancestor_ids


def is_in_subtree(dept_id: Any, root_id: Any, source: Any,
                  *, max_depth: int = MAX_DEPTH) -> bool:
    """``dept_id`` 是否落在 ``root_id`` 的子树里（**含 root 自己**）。"""
    node = _as_int(dept_id)
    root = _as_int(root_id)
    mapping = _as_parent_map(source)
    if node is None or root is None or node not in mapping or root not in mapping:
        return False
    if node == root:
        return True
    return root in ancestor_ids(node, mapping, max_depth=max_depth)


# ---------------------------------------------------------------- 带缓存的树

class DeptTree:
    """把「一次查全的部门快照」缓存起来，重复查询不再重建子表。

    缓存口径（见模块 docstring）：**只依赖构造时传入的完整部门快照，不带数据
    范围**。同一实例可被不同请求复用；数据范围由调用方在拿到 id 集合之后施加
    （``ids & allowed``），本类**不记得**上一次查询的起始部门，也不会把上一次的
    结果当作下一次的子集。

    用法::

        tree = DeptTree(Dept.query.all())     # 一次查询，缓存整个树
        tree.descendant_ids(7)                # {7} ∪ 子孙（已缓存）
        tree.ancestor_ids(12)                 # [父, 祖父, ...]
        tree.is_in_subtree(12, 7)             # True/False
    """

    __slots__ = ("parent_map", "_children", "_descendants", "_ancestors")

    def __init__(self, source: Any):
        self.parent_map: dict[int, int | None] = build_parent_map(source)
        self._children = children_index(self.parent_map)
        self._descendants: dict[int, frozenset[int]] = {}
        self._ancestors: dict[int, tuple[int, ...]] = {}

    # -- 只读视图 ---------------------------------------------------------

    def __len__(self) -> int:
        return len(self.parent_map)

    def __contains__(self, dept_id: Any) -> bool:
        node = _as_int(dept_id)
        return node is not None and node in self.parent_map

    @property
    def roots(self) -> tuple[int, ...]:
        return tuple(sorted(root_ids(self.parent_map)))

    def children_of(self, dept_id: Any) -> tuple[int, ...]:
        node = _as_int(dept_id)
        if node is None:
            return ()
        return self._children.get(node, ())

    # -- 查询（带缓存） ---------------------------------------------------

    def descendant_ids(self, dept_id: Any, *,
                       max_depth: int = MAX_DEPTH) -> frozenset[int]:
        """**本部门 ∪ 全部子孙**；结果按部门缓存（同一实例内幂等）。"""
        node = _as_int(dept_id)
        if node is None or node not in self.parent_map:
            return frozenset()
        cached = self._descendants.get(node)
        if cached is not None:
            return cached
        result = frozenset(descendant_ids(node, self.parent_map,
                                         max_depth=max_depth))
        self._descendants[node] = result
        return result

    def ancestor_ids(self, dept_id: Any, *,
                     max_depth: int = MAX_DEPTH) -> tuple[int, ...]:
        """上级链，由近及远；结果按部门缓存。"""
        node = _as_int(dept_id)
        if node is None or node not in self.parent_map:
            return ()
        cached = self._ancestors.get(node)
        if cached is not None:
            return cached
        result = tuple(ancestor_ids(node, self.parent_map, max_depth=max_depth))
        self._ancestors[node] = result
        return result

    #: 中文语序别名。
    ancestors = ancestor_ids

    def is_in_subtree(self, dept_id: Any, root_id: Any, *,
                      max_depth: int = MAX_DEPTH) -> bool:
        node = _as_int(dept_id)
        root = _as_int(root_id)
        if node is None or root is None:
            return False
        if node not in self.parent_map or root not in self.parent_map:
            return False
        if node == root:
            return True
        return root in self.ancestor_ids(node, max_depth=max_depth)

    def submap(self, dept_ids: Iterable[Any]) -> dict[int, int | None]:
        """只保留给定部门的 ``{id: parent_id}`` 视图（**不裁剪父链**）。

        纯视图，不注册为缓存：调用方若确实要按范围建子树，请自行决定父指针是否
        重挂到根，本类不替调用方做这个决定（那正是"带范围建树"的坑）。
        """
        keep = {_as_int(item) for item in dept_ids}
        keep.discard(None)
        return {k: v for k, v in self.parent_map.items() if k in keep}


def tree(source: Any) -> DeptTree:
    """``DeptTree`` 的工厂别名（保持调用点可读：``tree(Dept.query.all())``）。"""
    return DeptTree(source)
