"""PermissionContext 纯逻辑单元测试（不依赖 PostgreSQL）。

覆盖 role_of、in_sales_scope、has_grant、with_grants 等不触库的函数。
完整数据范围测试见 tests/test_customer_scope.py，需要 PostgreSQL。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shenhui_app"))

import unittest

from domain.context import GM, MANAGER, STAFF, SUPER, PermissionCode, PermissionContext, role_of


class FakeUser:
    def __init__(self, *, role_name=None, dept_id=1, user_id=1, authenticated=True):
        self.id = user_id
        self.dept_id = dept_id
        self.role_name = role_name
        self.is_authenticated = authenticated

    @property
    def role(self):
        class Role:
            def __init__(self, name):
                self.name = name
        return Role(self.role_name) if self.role_name else None


class PermissionContextPureTest(unittest.TestCase):

    def test_role_of(self):
        self.assertEqual(role_of(FakeUser(role_name="员工")), STAFF)
        self.assertEqual(role_of(FakeUser(role_name="部门经理")), MANAGER)
        self.assertEqual(role_of(FakeUser(role_name="总经理")), GM)
        self.assertEqual(role_of(FakeUser(role_name="超级管理员")), SUPER)
        self.assertEqual(role_of(None), "anon")
        self.assertEqual(role_of(FakeUser(role_name="员工", authenticated=False)), "anon")

    def test_in_sales_scope(self):
        ctx = PermissionContext.build(
            user_id=1, dept_id=1, role=STAFF,
            sales_dept_ids={1, 2}, crm_enabled=True
        )
        self.assertTrue(ctx.in_sales_scope())

        ctx2 = PermissionContext.build(
            user_id=1, dept_id=3, role=STAFF,
            sales_dept_ids={1, 2}, crm_enabled=True
        )
        self.assertFalse(ctx2.in_sales_scope())

        ctx3 = PermissionContext.build(
            user_id=1, dept_id=3, role=GM,
            sales_dept_ids={1, 2}, crm_enabled=True
        )
        self.assertTrue(ctx3.in_sales_scope())

        # 匿名上下文 fail-closed：白名单为空也不能放行。
        self.assertFalse(PermissionContext().in_sales_scope())

        # 已登录用户仍沿用「白名单为空 = 不限制」的过渡口径。
        ctx4 = PermissionContext.build(
            user_id=1, dept_id=3, role=STAFF,
            sales_dept_ids=set(), crm_enabled=True
        )
        self.assertTrue(ctx4.in_sales_scope())

    def test_has_grant(self):
        ctx = PermissionContext.build(
            user_id=1, dept_id=1, role=STAFF,
            grants={PermissionCode.CUSTOMER_VIEW_ALL}
        )
        self.assertTrue(ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL))
        self.assertFalse(ctx.has_grant(PermissionCode.CUSTOMER_EDIT_ALL))

    def test_super_has_grant_returns_true_without_any_grant(self):
        """有意翻转：原用例 ``test_super_has_grant_returns_false_for_business`` 编码的
        是 2026-12-08 之前的旧口径「超管在业务接口中不通过 grant 获得权限」。

        2026-12-08 客户裁定：超管参与业务且拥有最高权限 —— `has_grant` 对 super
        恒为 True，无需逐项授权，与 grants 集合内容无关。
        """
        ctx = PermissionContext.build(
            user_id=1, dept_id=1, role=SUPER,
            grants={PermissionCode.CUSTOMER_VIEW_ALL}
        )
        self.assertTrue(ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL))
        # 未下发的授权点同样为 True —— 「最高权限」= 无需逐项授权
        self.assertTrue(ctx.has_grant(PermissionCode.CUSTOMER_DELETE))

    def test_with_grants(self):
        ctx = PermissionContext.build(user_id=1, dept_id=1, role=STAFF)
        ctx2 = ctx.with_grants({PermissionCode.CUSTOMER_TRANSFER})
        self.assertTrue(ctx2.has_grant(PermissionCode.CUSTOMER_TRANSFER))
        self.assertFalse(ctx.has_grant(PermissionCode.CUSTOMER_TRANSFER))

    def test_can_participate_business(self):
        """有意翻转：``SUPER`` 一行原断言 ``assertFalse``（2026-12-08 之前的旧口径
        「系统管理员不参与业务操作」）；按该日客户裁定改为 ``assertTrue``。"""
        self.assertTrue(PermissionContext.build(user_id=1, dept_id=1, role=STAFF).can_participate_business())
        self.assertTrue(PermissionContext.build(user_id=1, dept_id=1, role=SUPER).can_participate_business())

    def test_can_transfer_new_signature(self):
        """D3 回归：can_transfer(customer, ctx, ...) 第一个参数必须是客户。"""
        from types import SimpleNamespace

        from utils import customer_scope as scope

        def make_customer(dept_id):
            return SimpleNamespace(
                id=1, is_deleted=False, pool_status="private",
                dept_id=dept_id, owner_id=2,
            )

        ctx = PermissionContext.build(
            user_id=1, dept_id=1, role=MANAGER,
            sales_dept_ids={1}, crm_enabled=True,
        )
        self.assertTrue(scope.can_transfer(make_customer(1), ctx))
        self.assertFalse(scope.can_transfer(make_customer(2), ctx))

    def test_crm_transfer_call_uses_new_signature(self):
        """D3 回归：移交蓝图不能把 current_user 当成 customer 传进去。"""
        import ast

        source = (Path(__file__).resolve().parent.parent
                  / "shenhui_app" / "blueprints" / "crm.py").read_text(encoding="utf-8")
        calls = [
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "can_transfer"
        ]
        self.assertTrue(calls, "crm.py 中应存在 can_transfer 调用")
        for call in calls:
            self.assertGreaterEqual(len(call.args), 2, "需同时传 customer 与 PermissionContext")
            self.assertEqual(ast.unparse(call.args[0]), "customer")


if __name__ == "__main__":
    unittest.main()
