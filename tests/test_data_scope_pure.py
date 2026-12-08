"""PK-04 数据范围三态 + 六档解析 / PK-06「我负责的部门及子部门」档（纯逻辑，不连库）。

覆盖（施工包-权限与数据范围-V1.3 §PK-04 验收 + §PK-06 验收）：

1. 六档各自的解析结果：``ALL`` / ``DEPT_CUSTOM`` / ``DEPT_ONLY`` / ``DEPT_AND_CHILD``
   / ``SELF`` / ``DEPT_LEAD_AND_CHILD``；
2. 组合语义：**多角色并集**、**``dept_ids`` 与 ``self_`` 之间是 OR**、
   **无角色 → ``self_=True``**、**零权限 → 恒假**（``is_empty()``，且绝不是 ``all=True``）；
3. PK-06 四个场景：经理负责 A（A 下有 A1/A2），客户分布在 A/A1/A2/B/公共池 →
   可见集合恰为 A∪A1∪A2 且不含 B；经理**本人挂在总部**时该档仍成立；负责人是
   **下属 / 同级同事**两种情形都在档内；**不实现下级继承**（上级身份不放大范围）；
4. 依赖单向守卫：`domain/data_scope.py` 不得 import `models` / `flask` / `sqlalchemy`，
   不得引入 `tenant_id`，不得用 `return None` 表示"无限制"。

本文件**不需要 PostgreSQL**（不 import `app` / `models`），组织方式参照
`tests/test_customer_scope_pure.py`。
"""
import ast
import re
import sys
import unittest
from dataclasses import FrozenInstanceError, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain import data_scope, dept_tree  # noqa: E402
from domain.data_scope import DataScope, ScopeTier  # noqa: E402


# --- PK-06 夹具：总部 1 → {A=10, B=20}；A=10 → {A1=11, A2=12} ------------------
#     负责人只写在 depts.leader_id 上：经理 5 负责 A=10，本人却挂在总部 1。
#     同级同事 9 负责总部 1 与 B=20。
TREE = {1: None, 10: 1, 11: 10, 12: 10, 20: 1}

ROWS = [
    {"id": 1, "parent_id": None, "leader_id": 9},
    {"id": 10, "parent_id": 1, "leader_id": 5},
    {"id": 11, "parent_id": 10, "leader_id": None},
    {"id": 12, "parent_id": 10, "leader_id": None},
    {"id": 20, "parent_id": 1, "leader_id": 9},
]

MANAGER_ID = 5       # 负责 A=10；users.dept_id=1（总部）
PEER_ID = 9          # 同级同事（在 A 部门干活）
SUBORDINATE_ID = 8   # 经理的下属（在 A 部门干活）
DEPARTED_ID = 777    # 已离职 / 调岗到别部门
OTHER_ID = 6

# (说明, customers.dept_id, customers.owner_id)
CUSTOMERS = [
    ("A-负责人是下属", 10, SUBORDINATE_ID),
    ("A1-负责人是同级同事", 11, PEER_ID),
    ("A2-负责人已离职调岗", 12, DEPARTED_ID),
    ("B-兄弟部门（经理不负责）", 20, SUBORDINATE_ID),
    ("公共池-无部门无负责人", None, None),
]


class DataScopePureTest(unittest.TestCase):
    """六档解析 + 组合语义：全部为纯逻辑断言。"""

    # ------------------------------------------------------------ 夹具助手

    def manager_scope(self) -> DataScope:
        """经理档：输入是 dept.leader_id == 经理（不是 users.dept_id）。"""
        return data_scope.resolve_tier(
            ScopeTier.DEPT_LEAD_AND_CHILD,
            dept_id=1,  # 本人挂在总部，刻意不等于他负责的 A=10
            source=ROWS,
            lead_dept_ids=data_scope.led_dept_ids(MANAGER_ID, ROWS),
        )

    def visible(self, scope: DataScope, user_id, rows=CUSTOMERS):
        """按 OR 语义逐行判定，返回"看得见"的客户说明集合。"""
        return {
            name for name, dept_id, owner_id in rows
            if scope.allows(user_id=user_id, dept_id=dept_id, owner_id=owner_id)
        }

    # ------------------------------------------------------------ 六档

    def test_01_all_tier_is_the_only_unrestricted_form(self):
        scope = data_scope.resolve_tier(ScopeTier.ALL)
        self.assertTrue(scope.all)
        self.assertTrue(scope.is_unrestricted)
        self.assertFalse(scope.is_empty())
        self.assertFalse(scope.self_)
        self.assertEqual(scope.dept_ids, frozenset())
        # "没有部门" ≠ "无限制"：ALL 与空范围必须可区分
        self.assertNotEqual(scope, DataScope())
        self.assertTrue(scope.allows(user_id=1, dept_id=None, owner_id=None))
        self.assertTrue(scope.allows(user_id=1, dept_id=999, owner_id=999))
        # ALL 不因为传了部门/树而收窄
        self.assertTrue(
            data_scope.resolve_tier(ScopeTier.ALL, dept_id=10, source=TREE).all)

    def test_02_dept_custom_is_custom_plus_own_without_descendants(self):
        scope = data_scope.resolve_tier(
            ScopeTier.DEPT_CUSTOM, dept_id=10, custom_dept_ids=[20, 999])
        self.assertEqual(scope.dept_ids, frozenset({10, 20, 999}))
        self.assertFalse(scope.self_)
        self.assertFalse(scope.all)
        self.assertNotIn(11, scope.dept_ids, "DEPT_CUSTOM 不含子部门")
        self.assertTrue(scope.allows(user_id=1, dept_id=20, owner_id=OTHER_ID))
        self.assertFalse(scope.allows(user_id=1, dept_id=11, owner_id=OTHER_ID))
        # 只有"自己部门"时退化成 {自己部门}
        self.assertEqual(
            data_scope.resolve_tier(ScopeTier.DEPT_CUSTOM, dept_id=10).dept_ids,
            frozenset({10}))
        # 非法 id 逐项丢弃（不推测、不放行）
        self.assertEqual(
            data_scope.resolve_tier(ScopeTier.DEPT_CUSTOM, dept_id=None,
                                    custom_dept_ids=["abc", None, "20"]).dept_ids,
            frozenset({20}))

    def test_03_dept_only_is_single_department(self):
        scope = data_scope.resolve_tier(ScopeTier.DEPT_ONLY, dept_id=10, source=TREE)
        self.assertEqual(scope.dept_ids, frozenset({10}))
        self.assertFalse(scope.self_)
        self.assertTrue(scope.allows(user_id=7, dept_id=10, owner_id=SUBORDINATE_ID))
        self.assertFalse(scope.allows(user_id=7, dept_id=11, owner_id=7),
                         "DEPT_ONLY 不含子部门")
        self.assertFalse(scope.allows(user_id=7, dept_id=None, owner_id=7),
                         "DEPT_ONLY 不含本人")

    def test_04_dept_and_child_includes_all_descendants(self):
        scope = data_scope.resolve_tier(ScopeTier.DEPT_AND_CHILD, dept_id=10, source=TREE)
        self.assertEqual(scope.dept_ids, frozenset({10, 11, 12}))
        self.assertTrue(scope.allows(user_id=7, dept_id=11, owner_id=SUBORDINATE_ID))
        self.assertTrue(scope.allows(user_id=7, dept_id=12, owner_id=PEER_ID))
        self.assertFalse(scope.allows(user_id=7, dept_id=20, owner_id=7), "兄弟部门不进子树")
        self.assertFalse(scope.allows(user_id=7, dept_id=1, owner_id=7), "上级部门不进子树")

    def test_05_self_tier_only_own_rows(self):
        scope = data_scope.resolve_tier(ScopeTier.SELF)
        self.assertTrue(scope.self_)
        self.assertEqual(scope.dept_ids, frozenset())
        self.assertFalse(scope.all)
        self.assertTrue(scope.allows(user_id=7, dept_id=None, owner_id=7))
        self.assertTrue(scope.allows(user_id=7, dept_id=20, owner_id=7),
                        "只认负责人：别的部门也可见")
        self.assertFalse(scope.allows(user_id=7, dept_id=10, owner_id=8), "别人的客户不可见")
        self.assertFalse(scope.allows(user_id=7, dept_id=10, owner_id=None),
                         "无负责人在本档不可见")

    def test_06_dept_lead_and_child_uses_leader_id_not_user_dept(self):
        led = data_scope.led_dept_ids(MANAGER_ID, ROWS)
        self.assertEqual(led, frozenset({10}))
        self.assertNotIn(1, led, "1 是经理本人的部门，不是他负责的部门")
        self.assertNotIn(20, led)
        # 同级同事 9 负责总部与 B（同一映射里另一条 1:N 关系）
        self.assertEqual(data_scope.led_dept_ids(PEER_ID, ROWS), frozenset({1, 20}))
        self.assertEqual(data_scope.led_dept_ids(None, ROWS), frozenset())
        # 行列表 / 纯映射两种入参同解
        self.assertEqual(data_scope.led_dept_ids(MANAGER_ID, {10: 5, 20: 9, 11: None}),
                         frozenset({10}))
        # 一个人负责多个部门 → 并上各自子孙
        multi = data_scope.resolve_tier(
            ScopeTier.DEPT_LEAD_AND_CHILD,
            lead_dept_ids=data_scope.led_dept_ids(PEER_ID, ROWS),
            source=ROWS)
        self.assertEqual(multi.dept_ids, frozenset({1, 10, 11, 12, 20}))
        # 结果与 PK-03 的 dept_tree 逐字一致（证明子孙遍历是复用而非另写一套）
        expected: set[int] = set()
        for lead in led:
            expected |= dept_tree.descendant_ids(lead, TREE)
        self.assertEqual(set(self.manager_scope().dept_ids), expected)
        # 行列表与 {id: parent_id} 映射同解
        self.assertEqual(
            data_scope.resolve_tier(ScopeTier.DEPT_LEAD_AND_CHILD,
                                    lead_dept_ids=[10], source=ROWS),
            data_scope.resolve_tier(ScopeTier.DEPT_LEAD_AND_CHILD,
                                    lead_dept_ids=[10], source=TREE))

    # ------------------------------------------------------------ PK-06 场景

    def test_07_pk06_visible_set_is_a_subtree_excluding_sibling_dept(self):
        """验收 1：客户分布在 A/A1/A2/B/公共池 → 可见集合恰为 A∪A1∪A2，不含 B。"""
        scope = self.manager_scope()
        self.assertEqual(scope.dept_ids, frozenset({10, 11, 12}))
        self.assertFalse(scope.all)
        self.assertFalse(scope.self_)
        visible = self.visible(scope, MANAGER_ID)
        self.assertEqual(visible, {
            "A-负责人是下属",
            "A1-负责人是同级同事",
            "A2-负责人已离职调岗",
        })
        self.assertNotIn("B-兄弟部门（经理不负责）", visible)
        self.assertNotIn("公共池-无部门无负责人", visible,
                         "公共池另有规则，不由本档放行")
        # 可见部门集合恰好是 A ∪ A1 ∪ A2，B=20 不在
        self.assertEqual(
            {dept for name, dept, _owner in CUSTOMERS if name in visible},
            {10, 11, 12})
        self.assertNotIn(20, scope.dept_ids)

    def test_08_pk06_leader_hangs_in_headquarters_still_applies(self):
        """验收 2：经理本人不挂在自己负责的部门（挂总部）时该档仍成立。

        对照：若按 ``users.dept_id`` 展开（``DEPT_AND_CHILD`` 取 dept_id=1），会把
        兄弟部门 B=20 一起圈进来 —— 那正是 yudao 表达不了"我负责的部门"的后果。
        """
        scope = self.manager_scope()
        self.assertEqual(scope.dept_ids, frozenset({10, 11, 12}))
        self.assertEqual(set(scope.dept_ids) & {1}, set(),
                         "本人所属的总部不在他负责的范围里")
        by_own_dept = data_scope.resolve_tier(
            ScopeTier.DEPT_AND_CHILD, dept_id=1, source=TREE)
        self.assertEqual(by_own_dept.dept_ids, frozenset({1, 10, 11, 12, 20}))
        self.assertIn(20, by_own_dept.dept_ids)
        self.assertNotIn(20, scope.dept_ids)
        self.assertTrue(scope.allows(user_id=MANAGER_ID, dept_id=11, owner_id=PEER_ID))
        self.assertFalse(scope.allows(user_id=MANAGER_ID, dept_id=20, owner_id=PEER_ID))

    def test_09_pk06_subordinate_and_peer_owners_are_both_in_scope(self):
        """验收 3：负责人是下属 / 同级同事两种情形都在档内（yudao 漏同级）。"""
        scope = self.manager_scope()
        # 负责人是下属 → 可见
        self.assertTrue(scope.allows(user_id=MANAGER_ID, dept_id=10,
                                     owner_id=SUBORDINATE_ID))
        # 负责人是同级同事 → 可见（yudao 的下级继承看不到这条）
        self.assertTrue(scope.allows(user_id=MANAGER_ID, dept_id=11, owner_id=PEER_ID))
        # 可见性由 customers.dept_id 决定，与负责人是谁无关
        self.assertTrue(scope.allows(user_id=MANAGER_ID, dept_id=11, owner_id=OTHER_ID))
        # 离职 / 调岗：负责人已不在组织里，客户随 customers.dept_id 归属仍可见
        self.assertTrue(scope.allows(user_id=MANAGER_ID, dept_id=12,
                                     owner_id=DEPARTED_ID))
        # 边界在部门：下属跑到兄弟部门后，其客户不入档
        self.assertFalse(scope.allows(user_id=MANAGER_ID, dept_id=20,
                                      owner_id=SUBORDINATE_ID))

    def test_10_no_subordinate_inheritance(self):
        """验收 4：不实现"下级继承"——上级身份本身不放大任何范围。"""
        # 1) 同级同事 9 是总部与 B 的负责人，但 DEPT_ONLY 仍只给他那一个部门
        plain = data_scope.resolve_tier(ScopeTier.DEPT_ONLY, dept_id=1, source=TREE)
        self.assertEqual(plain.dept_ids, frozenset({1}))
        self.assertNotIn(10, plain.dept_ids, "不因为 1 有子部门就放大")
        self.assertNotIn(20, plain.dept_ids, "不因为 9 也是 20 的负责人就放大")
        # 2) 经理档不因"下属的客户"而放大：OWNER 级的下级继承在本模块不存在
        scope = self.manager_scope()
        self.assertFalse(scope.allows(user_id=MANAGER_ID, dept_id=None,
                                      owner_id=SUBORDINATE_ID))
        self.assertFalse(scope.allows(user_id=MANAGER_ID, dept_id=20,
                                      owner_id=SUBORDINATE_ID))
        # 3) 模块里没有该能力的任何公开入口
        names = [name for name in dir(data_scope) if not name.startswith("_")]
        self.assertEqual(
            [name for name in names
             if "subordinate" in name.lower() or "inherit" in name.lower()],
            [])

    # ------------------------------------------------------------ 组合语义

    def test_11_roles_union_and_dept_self_are_or_not_and(self):
        """组合 OR：``dept_ids`` 与 ``self_`` 同时存在时是 OR（用判定结果断言）。"""
        scope = data_scope.resolve_roles(
            [("manager", ScopeTier.DEPT_ONLY), ("staff", ScopeTier.SELF)],
            dept_id=10)
        self.assertEqual(scope.dept_ids, frozenset({10}))
        self.assertTrue(scope.self_)
        self.assertFalse(scope.all)
        # 只命中部门分支（负责人不是我）→ 必须可见（AND 会判 False）
        self.assertTrue(scope.allows(user_id=7, dept_id=10, owner_id=SUBORDINATE_ID))
        # 只命中 self 分支（别的部门但是我的客户）→ 必须可见（AND 会判 False）
        self.assertTrue(scope.allows(user_id=7, dept_id=20, owner_id=7))
        # 两条分支都不命中 → 不可见
        self.assertFalse(scope.allows(user_id=7, dept_id=20, owner_id=SUBORDINATE_ID))
        # combine 的空参是恒假；并集逐项取或
        self.assertTrue(data_scope.combine().is_empty())
        self.assertEqual(
            data_scope.combine(DataScope(), DataScope(dept_ids=frozenset({10}))),
            DataScope(dept_ids=frozenset({10})))

    def test_12_multi_role_union_never_escalates_to_all(self):
        scope = data_scope.resolve_roles(
            {"manager": ScopeTier.DEPT_AND_CHILD, "staff": ScopeTier.SELF},
            dept_id=10, source=TREE)
        self.assertEqual(scope.dept_ids, frozenset({10, 11, 12}))
        self.assertTrue(scope.self_)
        self.assertFalse(scope.all, "多角色只能取并集，不得升级为 ALL")
        # 并集不是交集：两个不同部门的 DEPT_ONLY 并起来是两个部门
        merged = data_scope.combine(
            data_scope.resolve_tier(ScopeTier.DEPT_ONLY, dept_id=10),
            data_scope.resolve_tier(ScopeTier.DEPT_AND_CHILD, dept_id=20, source=TREE))
        self.assertEqual(merged.dept_ids, frozenset({10, 20}))
        self.assertFalse(merged.self_)
        self.assertFalse(merged.all)
        # 只有某个角色本身是 ALL 档才会 all=True
        with_all = data_scope.combine(
            data_scope.resolve_tier(ScopeTier.DEPT_ONLY, dept_id=10),
            data_scope.resolve_tier(ScopeTier.ALL))
        self.assertTrue(with_all.all)
        self.assertTrue(with_all.is_unrestricted)

    def test_13_no_role_degrades_to_self(self):
        for empty in (None, [], (), frozenset(), {}):
            scope = data_scope.resolve_roles(empty, dept_id=10, source=TREE)
            self.assertEqual(scope, DataScope(self_=True), f"入参 {empty!r}")
            self.assertFalse(scope.is_empty())
            self.assertTrue(scope.allows(user_id=3, dept_id=None, owner_id=3))
            self.assertFalse(scope.allows(user_id=3, dept_id=10,
                                          owner_id=SUBORDINATE_ID))

    def test_14_role_labels_do_not_affect_resolution(self):
        """角色名只是标签：中文角色名 / `role_of()` 的业务身份串都能直接用。"""
        for label in ("manager", "部门经理", "super", "GM", "staff"):
            scope = data_scope.resolve_roles([(label, ScopeTier.DEPT_AND_CHILD)],
                                             dept_id=10, source=TREE)
            self.assertEqual(scope, DataScope(dept_ids=frozenset({10, 11, 12})),
                             f"标签 {label!r} 不得改变解析结果")
        # 映射入参同义
        by_mapping = data_scope.resolve_roles({"部门经理": ScopeTier.DEPT_AND_CHILD},
                                              dept_id=10, source=TREE)
        self.assertEqual(by_mapping, DataScope(dept_ids=frozenset({10, 11, 12})))

    def test_15_anonymous_and_anon_label_are_empty(self):
        anon_label = data_scope.resolve_roles([("anon", ScopeTier.ALL)])
        self.assertTrue(anon_label.is_empty(), "anon 标签不得因其档位写成 ALL 而放行")
        self.assertFalse(anon_label.all)
        self.assertFalse(anon_label.allows(user_id=0, dept_id=10, owner_id=0))
        anon_flag = data_scope.resolve_roles(
            [("staff", ScopeTier.ALL)], authenticated=False)
        self.assertTrue(anon_flag.is_empty())
        self.assertNotEqual(anon_flag, DataScope(self_=True),
                            "未登录不适用'无角色降级'")
        self.assertTrue(
            data_scope.resolve_roles([("", ScopeTier.ALL)]).is_empty(),
            "空角色标签同 anon：fail-closed")

    def test_16_zero_permission_is_empty_never_unrestricted(self):
        cases = [
            ("DEPT_ONLY 无自己部门",
             data_scope.resolve_tier(ScopeTier.DEPT_ONLY, dept_id=None)),
            ("DEPT_AND_CHILD 无自己部门",
             data_scope.resolve_tier(ScopeTier.DEPT_AND_CHILD, dept_id=None, source=TREE)),
            ("DEPT_AND_CHILD 部门不在快照里",
             data_scope.resolve_tier(ScopeTier.DEPT_AND_CHILD, dept_id=999, source=TREE)),
            ("DEPT_LEAD_AND_CHILD 不负责任何部门",
             data_scope.resolve_tier(ScopeTier.DEPT_LEAD_AND_CHILD, source=TREE)),
            ("DEPT_LEAD_AND_CHILD 负责的部门不在快照里",
             data_scope.resolve_tier(ScopeTier.DEPT_LEAD_AND_CHILD,
                                     lead_dept_ids=[999], source=TREE)),
            ("DEPT_CUSTOM 指定空且自己没有部门",
             data_scope.resolve_tier(ScopeTier.DEPT_CUSTOM)),
            ("多角色全部落到空集",
             data_scope.resolve_roles([("staff", ScopeTier.DEPT_ONLY)], dept_id=None)),
        ]
        for label, scope in cases:
            self.assertTrue(scope.is_empty(), label)
            self.assertFalse(scope.all, f"{label}：零权限绝不能用 all/不加条件表示")
            self.assertFalse(scope.is_unrestricted, label)
            self.assertFalse(scope.allows(user_id=1, dept_id=10, owner_id=1), label)
            self.assertFalse(scope.allows(user_id=1, dept_id=None, owner_id=None), label)

    def test_17_unknown_tier_raises_and_bool_is_rejected(self):
        for bad in ("DEPT_HACK", "", "   ", None, 0, 7, 999, True, False, 3.5,
                    object(), ScopeTier):
            with self.assertRaises(ValueError, msg=f"档位 {bad!r} 必须拒绝"):
                data_scope.parse_tier(bad)
        # 合法口径：枚举 / 档位名（大小写不敏感）/ yudao 数字码 / 数字字符串
        self.assertIs(data_scope.parse_tier(ScopeTier.ALL), ScopeTier.ALL)
        self.assertIs(data_scope.parse_tier("dept_custom"), ScopeTier.DEPT_CUSTOM)
        self.assertIs(data_scope.parse_tier(" DEPT_lead_and_CHILD "),
                      ScopeTier.DEPT_LEAD_AND_CHILD)
        self.assertIs(data_scope.parse_tier(4), ScopeTier.DEPT_AND_CHILD)
        self.assertIs(data_scope.parse_tier("6"), ScopeTier.DEPT_LEAD_AND_CHILD)
        # 布尔值硬拒：True 会被 IntEnum 当成 1=ALL（静默放大权限）
        with self.assertRaises(ValueError):
            data_scope.resolve_tier(True)
        with self.assertRaises(ValueError):
            data_scope.resolve_roles([("staff", True)], dept_id=10)
        # 角色档位入参形状不对：抛 TypeError（不静默当成"无角色"降级）
        with self.assertRaises(TypeError):
            data_scope.resolve_roles(42)
        with self.assertRaises(TypeError):
            data_scope.resolve_roles(["staff"], dept_id=10)
        with self.assertRaises(TypeError):
            data_scope.led_dept_ids(MANAGER_ID, object())

    def test_18_allows_ignores_invalid_ids(self):
        """非法 / 缺省 id 不得被当成命中（尤其 ``None == None`` 与 ``0 == 0`` 的陷阱）。

        2026-12-08 有意翻转：原断言认为 ``user_id=0`` 与 ``owner_id=0`` 是"有效 id 相等"
        因而命中。但主键是 SERIAL（从 1 开始），``0`` 不是合法 id；把它当有效会让
        ``allows()`` 与 ``scoped()`` 在 ``user_id=0`` 边界上口径分叉（PK-05 测试发现）。
        现统一为「非正数 = 无」，两侧同口径。
        """
        scope = DataScope(dept_ids=frozenset({10}))
        # 非法 / 缺省 id 不得被当成命中（尤其 None == None 的陷阱）
        self.assertFalse(scope.allows(user_id=None, dept_id=None, owner_id=None))
        self.assertTrue(scope.allows(user_id=None, dept_id=10, owner_id=None))
        self.assertFalse(DataScope(self_=True).allows(user_id=0, dept_id=None, owner_id=0))
        self.assertFalse(DataScope(self_=True).allows(user_id="0", dept_id=None,
                                                      owner_id="0"))
        self.assertTrue(DataScope(self_=True).allows(user_id=3, dept_id=None, owner_id=3))
        self.assertFalse(DataScope(self_=True).allows(user_id="abc", dept_id=None,
                                                      owner_id="abc"))
        self.assertFalse(DataScope(self_=True).allows(user_id=None, dept_id=None,
                                                      owner_id=None))

    def test_19_is_empty_truth_table_and_immutability(self):
        self.assertTrue(DataScope().is_empty())
        self.assertFalse(DataScope(all=True).is_empty())
        self.assertFalse(DataScope(self_=True).is_empty())
        self.assertFalse(DataScope(dept_ids=frozenset({1})).is_empty())
        # 表示形式：三个字段、默认全 False / 空 frozenset、frozen + slots
        self.assertEqual([f.name for f in fields(DataScope)],
                         ["all", "self_", "dept_ids"])
        self.assertEqual([f.default for f in fields(DataScope)],
                         [False, False, frozenset()])
        self.assertEqual(DataScope.__slots__, ("all", "self_", "dept_ids"))
        with self.assertRaises(FrozenInstanceError):
            DataScope().all = True  # type: ignore[misc]
        # 刻意不实现 __bool__：避免"空范围"与"无限制"在真值判断里被混淆
        self.assertFalse(hasattr(DataScope, "__bool__"))

    def test_20_cycle_detection_is_reused_from_dept_tree(self):
        cycle = {10: 11, 11: 10}
        with self.assertRaises(dept_tree.DeptTreeCycleError):
            data_scope.resolve_tier(ScopeTier.DEPT_AND_CHILD, dept_id=10, source=cycle)
        with self.assertRaises(dept_tree.DeptTreeCycleError):
            data_scope.resolve_tier(ScopeTier.DEPT_LEAD_AND_CHILD,
                                    lead_dept_ids=[10], source=cycle)
        with self.assertRaises(dept_tree.DeptTreeCycleError):
            data_scope.resolve_tier(ScopeTier.DEPT_LEAD_AND_CHILD,
                                    lead_dept_ids=[7], source={7: 7})
        # 未知负责人部门只贡献空集，但不牵连其他合法部门
        partial = data_scope.resolve_tier(ScopeTier.DEPT_LEAD_AND_CHILD,
                                          lead_dept_ids=[10, 999], source=TREE)
        self.assertEqual(partial.dept_ids, frozenset({10, 11, 12}))

    def test_21_module_is_pure_domain(self):
        source_path = ROOT / "shenhui_app" / "domain" / "data_scope.py"
        source = source_path.read_text(encoding="utf-8")
        forbidden = re.findall(
            r"^\s*(?:from|import)\s+(models|flask|sqlalchemy)\b",
            source, flags=re.MULTILINE)
        self.assertEqual(forbidden, [], f"domain/data_scope.py 不得引用 {forbidden}")
        # 绝不允许用 None 表示无限制（清单 N27）：解析 / 判定入口一律返回 DataScope，
        # 不得 `return None`（`_as_int` 之类的 id 归一私有函数返回 None 是"无此 id"，不算）
        module = ast.parse(source)
        public_functions = [node for node in ast.walk(module)
                            if isinstance(node, ast.FunctionDef)
                            and not node.name.startswith("_")]
        self.assertTrue(public_functions)
        for function in public_functions:
            returns_none = [
                node for node in ast.walk(function)
                if isinstance(node, ast.Return)
                and isinstance(node.value, ast.Constant)
                and node.value.value is None
            ]
            self.assertEqual(returns_none, [],
                             f"{function.name}() 不得 return None 表示无限制")
        # tenant_id 那套（清单 N30）不得进入代码（docstring 里的"禁止"说明不算）
        identifiers = set()
        for node in ast.walk(module):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
            elif isinstance(node, ast.keyword) and node.arg:
                identifiers.add(node.arg)
        self.assertNotIn("tenant_id", identifiers)
        self.assertNotIn("tenant", identifiers)


if __name__ == "__main__":
    unittest.main()
