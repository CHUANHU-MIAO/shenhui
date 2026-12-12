"""PK-05 统一数据范围出口（``utils/data_scope.py``）连库验收测试。

施工依据
--------
``docs/archive/施工包-权限与数据范围-V1.3.md`` §PK-05「同一数据范围出口」。
本文件只测**统一出口**，不改任何调用方，也不改 ``utils/scope.py`` /
``utils/customer_scope.py`` 的旧口径。

覆盖的七个验收点
----------------
1. **角色矩阵**：员工只看本人 ``owner_id``；部门经理看本部门 + 子部门（不含兄弟
   部门 B）；经理若同时是某部门 ``Dept.leader_id``（PK-03），该部门及子部门也
   在范围内；总经理 / 超管看全部；未登录 / ``anon`` 为空集（**不是全量**）。
2. **模型缺列**：既无 ``dept_id`` 也无 ``owner_id`` 的模型调用 ``scoped()`` /
   ``visible()`` 必须抛 :class:`ScopeModelError`，即便当前是超管或系统调用。
3. **零权限恒假**：无档位上下文 → ``scoped()`` 为空（记录数对比，明确不是全量），
   且 ``extra_or`` 也救不回来。
4. **单对象与列表同口径**：``visible()`` 对每条记录的返回值，逐条等于该记录是否
   出现在 ``scoped()`` 结果里。
5. **``scoped_or_404``**：不存在 → 404；越权 → 403；范围内 → 返回对象。
6. **系统调用白名单**：``system_call("cli")`` 可用且返回全量；
   ``system_call("hack")`` 抛 ``ValueError``。
7. **``assert_in_scope``**：范围内原样返回；越权抛 ``ScopeViolationError``。

库与环境
--------
独立库 ``runtime_pk05_scope``（D25：一个测试文件一个库；本文件不使用
``setdefault``，环境由 ``tests/_env.py::setup_env`` 硬赋值）。
建库：``python scripts\\create_test_dbs.py``（幂等）。

role → tier 的裁定见 ``utils/data_scope.py::ROLE_TIERS``：
``super/gm → ALL``；``manager → DEPT_AND_CHILD ∪ DEPT_LEAD_AND_CHILD``；
``staff → SELF``；``anon → 无档位``。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_pk05_scope")  # 硬赋值，禁止 setdefault（D25）
sys.path.insert(0, str(ROOT / "shenhui_app"))

from werkzeug.exceptions import HTTPException  # noqa: E402

from app import create_app, init_db  # noqa: E402
from config import (  # noqa: E402
    DEPT_MANAGER, GENERAL_MANAGER, STAFF, SUPER_ADMIN,
)
from domain.context import PermissionContext  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Permission, Role, User  # noqa: E402
from utils import data_scope as ds  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

# 夹具前缀：清理 / 过滤只动本文件造的数据。
CUSTOMER_PREFIX = "PK05-"
DEPT_PREFIX = "PK05-部门"
USER_PREFIX = "pk05_"


class DataScopeDbTest(unittest.TestCase):
    """一个类共享夹具；所有用例只读，不修改夹具。"""

    # ------------------------------------------------------------ 夹具

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        # 夹具对象跨用例复用，app context（以及 session）必须活到 tearDownClass。
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls._seed()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    def setUp(self):
        db.session.rollback()

    @classmethod
    def _seed(cls):
        cls._clean()

        # 组织树：A → A1；B；C → C1。A/B 是兄弟部门，C 是经理“负责的部门”。
        cls.dept_a = cls._dept("A")
        cls.dept_a1 = cls._dept("A1", parent_id=cls.dept_a.id)
        cls.dept_b = cls._dept("B")
        cls.dept_c = cls._dept("C")
        cls.dept_c1 = cls._dept("C1", parent_id=cls.dept_c.id)

        # 角色用户：员工 / 部门经理 / 总经理 / 超管。
        cls.u_staff_a = cls._user("pk05_staff_a", "员工A", STAFF, cls.dept_a)
        cls.u_staff_other = cls._user("pk05_staff_other", "员工B", STAFF, cls.dept_a)
        cls.u_manager_a = cls._user("pk05_manager_a", "A部经理", DEPT_MANAGER,
                                    cls.dept_a)
        cls.u_manager_lead = cls._user("pk05_manager_lead", "B部经理兼C部负责人",
                                       DEPT_MANAGER, cls.dept_b)
        cls.u_gm = cls._user("pk05_gm", "总经理", GENERAL_MANAGER, cls.dept_b)
        cls.u_super = cls._user("pk05_super", "超管", SUPER_ADMIN, None)

        # PK-03：C 部门负责人 = B 部经理（manager_lead），其余部门未指派负责人。
        cls.dept_c.leader_id = cls.u_manager_lead.id
        db.session.commit()

        # 8 条记录，覆盖“本人 / 本部门 / 子部门 / 兄弟部门 / 负责部门 / 负责部门子部门”。
        records = [
            cls._customer("A-own", cls.u_staff_a, cls.dept_a),
            cls._customer("A-other", cls.u_staff_other, cls.dept_a),
            cls._customer("A1-other", cls.u_staff_other, cls.dept_a1),
            cls._customer("B-other", cls.u_staff_other, cls.dept_b),
            cls._customer("B-own", cls.u_staff_a, cls.dept_b),
            # 记录在 B、负责人是 A 部经理：经理档**不含 SELF**，所以 manager_a 看不到；
            # 若实现误把 SELF 并进 manager 档，这条会立刻暴露。
            cls._customer("B-manager-owned", cls.u_manager_a, cls.dept_b),
            cls._customer("C-other", cls.u_staff_other, cls.dept_c),
            cls._customer("C1-other", cls.u_staff_other, cls.dept_c1),
        ]
        cls.records = records
        cls.records_by_name = {cls._short(row.customer_no): row for row in records}

    @classmethod
    def _clean(cls):
        """只清本文件前缀的数据；调用方必须已在 app context 内。"""
        Customer.query.filter(
            Customer.customer_no.like(CUSTOMER_PREFIX + "%")
        ).delete(synchronize_session=False)
        db.session.flush()

        depts = Dept.query.filter(Dept.name.like(DEPT_PREFIX + "%")).all()
        dept_ids = [dept.id for dept in depts]
        for dept in depts:
            # 先断开自引用与外键，避免按任意顺序删除时撞 depts.parent_id /
            # depts.leader_id 约束。
            dept.parent_id = None
            dept.leader_id = None
        db.session.flush()
        if dept_ids:
            # init_db 的 seed_department_permissions 可能给旧夹具部门补过矩阵行。
            Permission.query.filter(
                Permission.dept_id.in_(dept_ids)
            ).delete(synchronize_session=False)
        for user in User.query.filter(User.username.like(USER_PREFIX + "%")).all():
            db.session.delete(user)
        for dept in depts:
            db.session.delete(dept)
        db.session.commit()

    @classmethod
    def _dept(cls, label, *, parent_id=None, sort=950):
        dept = Dept(
            name=DEPT_PREFIX + label, parent_id=parent_id, sort=sort,
            dept_type="sales",
        )
        db.session.add(dept)
        db.session.commit()
        return dept

    @classmethod
    def _user(cls, username, real_name, role_name, dept):
        role = Role.query.filter_by(name=role_name).first()
        if role is None:
            role = Role(name=role_name)
            db.session.add(role)
            db.session.commit()
        user = User(
            username=username, real_name=real_name, role_id=role.id,
            dept_id=dept.id if dept is not None else None,
            password_hash="x", status="启用", must_change_password=False,
        )
        db.session.add(user)
        db.session.commit()
        return user

    @classmethod
    def _customer(cls, label, owner, dept):
        row = Customer(
            customer_no=CUSTOMER_PREFIX + label,
            name=CUSTOMER_PREFIX + label,
            std_name=CUSTOMER_PREFIX + label,
            owner_id=owner.id,
            owner_name=owner.real_name,
            dept_id=dept.id,
            pool_status="private",
            stage="线索",
        )
        db.session.add(row)
        db.session.commit()
        return row

    # ------------------------------------------------------------ 断言助手

    @staticmethod
    def _short(customer_no):
        return (customer_no[len(CUSTOMER_PREFIX):]
                if customer_no.startswith(CUSTOMER_PREFIX) else customer_no)

    @staticmethod
    def _report(label, names):
        print(f"[PK05] {label} 可见集合（{len(names)} 条）= {sorted(names)}")

    def _fixture_query(self):
        """先限定本文件夹具，再把统一出口叠上去（范围过滤是最后一道条件）。"""
        return Customer.query.filter(
            Customer.customer_no.like(CUSTOMER_PREFIX + "%"))

    def _scoped_rows(self, ctx=None, **kwargs):
        return ds.scoped(self._fixture_query(), Customer, ctx, **kwargs).all()

    def _scoped_names(self, ctx=None, **kwargs):
        return {self._short(row.customer_no)
                for row in self._scoped_rows(ctx, **kwargs)}

    def _scoped_names_via_system_call(self, name):
        rows = ds.scoped(self._fixture_query(), Customer, system_call=name).all()
        return {self._short(row.customer_no) for row in rows}

    def _visible_names(self, ctx):
        return {self._short(row.customer_no)
                for row in self.records if ds.visible(row, ctx)}

    def _ctx_of(self, user):
        return build_permission_context(user)

    def _all_names(self):
        return set(self.records_by_name)

    def _no_tier_ctx(self):
        """已登录、带真实 user_id / dept_id，但角色没有任何档位（零权限）。"""
        return PermissionContext.build(
            user_id=self.u_staff_a.id, dept_id=self.dept_a.id,
            role="no_such_role")

    def _cases(self):
        """(标签, 上下文, 期望可见集合)：供角色矩阵与逐条对拍共用。"""
        all_names = self._all_names()
        return [
            ("staff_a", self._ctx_of(self.u_staff_a), {"A-own", "B-own"}),
            ("manager_a", self._ctx_of(self.u_manager_a),
             {"A-own", "A-other", "A1-other"}),
            ("manager_lead", self._ctx_of(self.u_manager_lead),
             {"B-other", "B-own", "B-manager-owned", "C-other", "C1-other"}),
            ("gm", self._ctx_of(self.u_gm), all_names),
            ("super", self._ctx_of(self.u_super), all_names),
            ("anon", PermissionContext(), set()),
            ("no_tier", self._no_tier_ctx(), set()),
            ("system_call_cli", ds.system_call("cli"), all_names),
        ]

    # ------------------------------------------------------------ 1. 角色矩阵

    def test_01_staff_sees_only_rows_owned_by_self(self):
        """员工档 = SELF：只认 owner_id，与记录所在部门无关。"""
        ctx = self._ctx_of(self.u_staff_a)
        names = self._scoped_names(ctx)
        expected = {"A-own", "B-own"}
        self.assertEqual(names, expected)
        self._report("员工 staff_a", names)

        # 同部门但负责人不是我 → 不可见；我在 B 部门的客户 → 仍可见（口径是 owner）。
        self.assertNotIn("A-other", names)
        self.assertNotIn("A1-other", names)
        self.assertNotIn("B-other", names)
        self.assertIn("B-own", names)
        self.assertTrue(ds.visible(self.records_by_name["B-own"], ctx))
        self.assertFalse(ds.visible(self.records_by_name["A-other"], ctx))

    def test_02_manager_sees_own_department_and_child_not_sibling(self):
        """部门经理档（DEPT_AND_CHILD）：本部门 A + 子部门 A1，不含兄弟部门 B。"""
        ctx = self._ctx_of(self.u_manager_a)
        names = self._scoped_names(ctx)
        expected = {"A-own", "A-other", "A1-other"}
        self.assertEqual(names, expected)
        self._report("部门经理 manager_a", names)

        self.assertIn("A1-other", names, "子部门 A1 必须在范围内")
        self.assertNotIn("B-other", names, "兄弟部门 B 不得进入范围")
        self.assertNotIn("B-own", names)
        self.assertNotIn("C-other", names)
        # 经理档刻意不含 SELF：他在 B 部门主负责的记录不应因“负责人是我”而可见。
        self.assertNotIn("B-manager-owned", names,
                         "manager 档 = DEPT_AND_CHILD ∪ DEPT_LEAD_AND_CHILD，不含 SELF")

    def test_03_manager_as_dept_leader_gets_that_dept_and_child(self):
        """PK-03/PK-06：经理同时是 C 的 leader_id → C 及子部门 C1 也在范围内。"""
        self.assertEqual(self.dept_c.leader_id, self.u_manager_lead.id,
                         "前置：C 部门负责人必须是该经理")
        ctx = self._ctx_of(self.u_manager_lead)
        names = self._scoped_names(ctx)
        expected = {"B-other", "B-own", "B-manager-owned", "C-other", "C1-other"}
        self.assertEqual(names, expected)
        self._report("部门经理 manager_lead（本部门 B + 负责部门 C）", names)

        # 本部门 B（DEPT_AND_CHILD）与负责部门 C（DEPT_LEAD_AND_CHILD）取并集。
        self.assertIn("B-other", names, "经理本人所属部门 B 必须在范围内")
        self.assertIn("C-other", names, "leader_id 指向他的部门 C 必须在范围内")
        self.assertIn("C1-other", names, "负责部门 C 的子部门 C1 也必须在范围内")
        # 不含不是他负责、也不是他所属的 A / A1。
        self.assertNotIn("A-own", names)
        self.assertNotIn("A-other", names)
        self.assertNotIn("A1-other", names)

    def test_04_gm_and_super_see_all_records(self):
        """GM / SUPER 档 = ALL：八条记录全可见，且范围确实是 all=True。"""
        all_names = self._all_names()
        self.assertEqual(len(all_names), len(self.records))
        self.assertGreater(len(all_names), 0, "夹具必须非空，否则“全量”没有判别力")
        for label, user in (("总经理 gm", self.u_gm), ("超管 super", self.u_super)):
            ctx = self._ctx_of(user)
            scope = ds.scope_of(ctx)
            self.assertTrue(scope.all, f"{label} 必须是 ALL 档")
            names = self._scoped_names(ctx)
            self.assertEqual(names, all_names, label)
            self.assertEqual(len(names), len(self.records), label)
            self._report(label, names)

    def test_05_anon_and_unauthenticated_are_empty_not_full(self):
        """未登录 / anon：空集（不是全量）。用记录数对比，避免“恰好没数据”的假绿。"""
        total = len(self.records)
        self.assertGreater(total, 0, "夹具必须非空，才能证明“不是全量”")

        anon_cases = [
            ("PermissionContext()", PermissionContext()),
            ("role=anon 且带 user_id/dept_id", PermissionContext.build(
                user_id=self.u_staff_a.id, dept_id=self.dept_a.id, role=ds.ANON)),
            ("current_context() 无请求上下文", ds.current_context()),
        ]
        for label, ctx in anon_cases:
            scope = ds.scope_of(ctx)
            self.assertTrue(scope.is_empty(), f"{label}: 零权限必须 is_empty()")
            self.assertFalse(scope.all, f"{label}: 未登录绝不能是 ALL")
            names = self._scoped_names(ctx)
            self.assertEqual(names, set(), label)
            self.assertNotEqual(len(names), total,
                                f"{label}: 未登录不得退化成全量")
            self._report(label, names)

        # 真实“未登录请求”路径：有 request context、current_user 是 AnonymousUser。
        with self.app.test_request_context("/"):
            ctx = ds.current_context()
            self.assertEqual(ctx.role, ds.ANON)
            self.assertEqual(self._scoped_names(ctx), set())
            self.assertNotEqual(len(self._scoped_names(ctx)), total)

    # ------------------------------------------------------------ 4. 同口径对拍

    def test_06_visible_matches_scoped_for_every_record_and_context(self):
        """``visible()`` 与 ``scoped()`` 同口径：逐条记录 × 每个上下文对拍。"""
        for label, ctx, expected in self._cases():
            scoped_names = self._scoped_names(ctx)
            self.assertEqual(scoped_names, expected, f"{label}: scoped 集合")
            self.assertEqual(self._visible_names(ctx), scoped_names,
                             f"{label}: visible 汇总集合")
            for record in self.records:
                short = self._short(record.customer_no)
                with self.subTest(context=label, record=short):
                    self.assertEqual(
                        ds.visible(record, ctx),
                        short in scoped_names,
                        f"{label} / {short}: visible 与 scoped 必须同口径")

        # 判别力守卫：员工上下文里必须同时存在“可见”和“不可见”两种记录。
        staff_ctx = self._ctx_of(self.u_staff_a)
        self.assertTrue(ds.visible(self.records_by_name["A-own"], staff_ctx))
        self.assertFalse(ds.visible(self.records_by_name["A-other"], staff_ctx))

    # ------------------------------------------------------------ 2. 模型缺列

    def test_07_model_without_dept_or_owner_column_raises(self):
        """既无 dept_id 也无 owner_id → ScopeModelError（绝不静默全量）。"""
        self.assertFalse(hasattr(Dept, "dept_id"),
                         "前置：Dept 不得有 dept_id 列")
        self.assertFalse(hasattr(Dept, "owner_id"),
                         "前置：Dept 不得有 owner_id 列")

        # 即使当前是超管（all=True），也要先暴露调用方的编程错误。
        super_ctx = self._ctx_of(self.u_super)
        with self.assertRaises(ds.ScopeModelError) as raised:
            ds.scoped(Dept.query, Dept, ctx=super_ctx)
        self.assertIn("dept_id", str(raised.exception))
        self.assertIn("owner_id", str(raised.exception))

        with self.assertRaises(ds.ScopeModelError):
            ds.visible(self.dept_a, super_ctx)

        # 系统调用同样不能绕过“模型能不能按范围过滤”的契约检查。
        with self.assertRaises(ds.ScopeModelError):
            ds.scoped(Dept.query, Dept, system_call="scheduler")

    # ------------------------------------------------------------ 3. 零权限恒假

    def test_08_no_tier_context_is_empty_even_with_extra_or(self):
        """无档位上下文 → 恒假；记录数对比证明不是全量，extra_or 也救不回来。"""
        ctx = self._no_tier_ctx()
        scope = ds.scope_of(ctx)
        self.assertTrue(scope.is_empty())
        self.assertFalse(scope.all)
        self.assertEqual(scope.dept_ids, frozenset())
        self.assertFalse(scope.self_)

        total = len(self.records)
        self.assertGreater(total, 0, "夹具必须非空，才能对比记录数")
        names = self._scoped_names(ctx)
        self.assertEqual(names, set())
        self.assertNotEqual(len(names), total, "零权限不得返回全量")
        self.assertEqual(len(self._scoped_rows(ctx)), 0)
        for record in self.records:
            self.assertFalse(ds.visible(record, ctx),
                             f"零权限下 {record.customer_no} 必须不可见")

        # 恒假档位不能被调用方传入的 OR 分支“救回来”（fail-closed）。
        rescue = ds.scoped(
            self._fixture_query(), Customer, ctx=ctx,
            extra_or=(Customer.customer_no ==
                      self.records_by_name["A-own"].customer_no,))
        self.assertEqual(rescue.count(), 0,
                         "extra_or 只能在档位非恒假时生效，不得把零权限救成全量")

    # ------------------------------------------------------------ 5. scoped_or_404

    def test_09_scoped_or_404_returns_404_403_and_hit(self):
        """不存在 → 404；越权 → 403；范围内 → 返回对象（含子部门）。"""
        staff_ctx = self._ctx_of(self.u_staff_a)
        missing_id = max(row.id for row in self.records) + 1_000_000
        with self.assertRaises(HTTPException) as missing:
            ds.scoped_or_404(Customer, missing_id, staff_ctx)
        self.assertEqual(missing.exception.code, 404)

        with self.assertRaises(HTTPException) as forbidden:
            ds.scoped_or_404(
                Customer, self.records_by_name["A-other"].id, staff_ctx)
        self.assertEqual(forbidden.exception.code, 403)

        hit = ds.scoped_or_404(
            Customer, self.records_by_name["A-own"].id, staff_ctx)
        self.assertEqual(hit.id, self.records_by_name["A-own"].id)

        # 经理对子部门 A1 命中；对兄弟部门 B 越权。
        manager_ctx = self._ctx_of(self.u_manager_a)
        sub_hit = ds.scoped_or_404(
            Customer, self.records_by_name["A1-other"].id, manager_ctx)
        self.assertEqual(sub_hit.id, self.records_by_name["A1-other"].id)
        with self.assertRaises(HTTPException) as manager_forbidden:
            ds.scoped_or_404(
                Customer, self.records_by_name["B-other"].id, manager_ctx)
        self.assertEqual(manager_forbidden.exception.code, 403)

    # ------------------------------------------------------------ 6. 系统调用白名单

    def test_10_system_call_whitelist_cli_all_and_hack_rejected(self):
        """白名单内 ``cli`` 可声明且返回全量；白名单外 ``hack`` 立刻 ValueError。"""
        self.assertEqual(set(ds.SYSTEM_CALL_WHITELIST),
                         {"scheduler", "cli", "ai_tool"})

        marker = ds.system_call("cli")
        self.assertIsInstance(marker, ds.SystemCall)
        self.assertEqual(marker.name, "cli")

        all_names = self._all_names()
        # 用法一：SystemCall 作为上下文对象（_as_context 接受）。
        self.assertEqual(self._scoped_names(marker), all_names)
        # 用法二：把白名单名传给 system_call= 关键字（模块 docstring 的写法）。
        self.assertEqual(self._scoped_names_via_system_call("cli"), all_names)
        self.assertTrue(ds.scope_of(system_call="cli").all)
        self._report("system_call('cli')", self._scoped_names(marker))

        with self.assertRaises(ValueError):
            ds.system_call("hack")
        with self.assertRaises(ValueError):
            ds.SystemCall("hack")
        with self.assertRaises(ValueError):
            ds.scoped(self._fixture_query(), Customer, system_call="hack")

    # ------------------------------------------------------------ 7. assert_in_scope

    def test_11_assert_in_scope_passes_inside_raises_outside(self):
        """范围内原样返回；越权抛 ScopeViolationError（批量入口据此整批拒绝）。"""
        staff_ctx = self._ctx_of(self.u_staff_a)
        inside = self.records_by_name["A-own"]
        self.assertIs(ds.assert_in_scope(inside, staff_ctx), inside)

        outside = self.records_by_name["A-other"]
        with self.assertRaises(ds.ScopeViolationError) as raised:
            ds.assert_in_scope(outside, staff_ctx)
        self.assertIn("越出当前数据范围", str(raised.exception))

        manager_ctx = self._ctx_of(self.u_manager_a)
        sub_inside = self.records_by_name["A1-other"]
        self.assertIs(ds.assert_in_scope(sub_inside, manager_ctx), sub_inside)
        with self.assertRaises(ds.ScopeViolationError):
            ds.assert_in_scope(self.records_by_name["B-other"], manager_ctx)


if __name__ == "__main__":
    unittest.main(verbosity=2)
