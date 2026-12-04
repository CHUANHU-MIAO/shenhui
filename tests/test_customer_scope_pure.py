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

    def test_has_grant(self):
        ctx = PermissionContext.build(
            user_id=1, dept_id=1, role=STAFF,
            grants={PermissionCode.CUSTOMER_VIEW_ALL}
        )
        self.assertTrue(ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL))
        self.assertFalse(ctx.has_grant(PermissionCode.CUSTOMER_EDIT_ALL))

    def test_super_has_grant_returns_false_for_business(self):
        ctx = PermissionContext.build(
            user_id=1, dept_id=1, role=SUPER,
            grants={PermissionCode.CUSTOMER_VIEW_ALL}
        )
        # 超管在业务接口中不通过 grant 获得权限
        self.assertFalse(ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL))

    def test_with_grants(self):
        ctx = PermissionContext.build(user_id=1, dept_id=1, role=STAFF)
        ctx2 = ctx.with_grants({PermissionCode.CUSTOMER_TRANSFER})
        self.assertTrue(ctx2.has_grant(PermissionCode.CUSTOMER_TRANSFER))
        self.assertFalse(ctx.has_grant(PermissionCode.CUSTOMER_TRANSFER))

    def test_can_participate_business(self):
        self.assertTrue(PermissionContext.build(user_id=1, dept_id=1, role=STAFF).can_participate_business())
        self.assertFalse(PermissionContext.build(user_id=1, dept_id=1, role=SUPER).can_participate_business())


if __name__ == "__main__":
    unittest.main()
