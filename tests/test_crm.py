"""CRM 客户资产流转专项测试：四级可见性、查重、公共池脱敏、移交、认领、进展预警、智能体工具隔离。

使用独立 PG 库 runtime_crm_test（切 PG 后每个测试文件一个库，等价过去的 SQLite 文件隔离）。
"""
import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["SHENHUI_DATA_DIR"] = str(ROOT / "runtime_crm_test")
# CRM 测试全程开启分级模式，并锁定为独立库，不受外部环境变量干扰。
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim, CustomerTransfer, Dept, Role,  # noqa: E402
                    User, CustomerFollowup)
from config import SUPER_ADMIN  # noqa: E402
from utils import customer_duplicate as dup  # noqa: E402
from utils import customer_scope as scope  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from services import customer_health_service as health  # noqa: E402


class CrmBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._seed()

    @classmethod
    def _seed(cls):
        # 幂等清理
        CustomerClaim.query.delete()
        CustomerTransfer.query.delete()
        CustomerFollowup.query.delete()
        Customer.query.filter(Customer.customer_no.like("CRM-%")).delete(
            synchronize_session=False)
        db.session.commit()
        role = Role.query.filter_by(name="CRM测试角色").first()
        if not role:
            role = Role(name="CRM测试角色")
            db.session.add(role)
            db.session.commit()
        super_role = Role.query.filter_by(name=SUPER_ADMIN).first()
        if not super_role:
            super_role = Role(name=SUPER_ADMIN)
            db.session.add(super_role)
            db.session.commit()

        def dept(name):
            d = Dept.query.filter_by(name=name).first()
            if not d:
                d = Dept(name=name, sort=90)
                db.session.add(d)
                db.session.commit()
            return d

        cls.d_sales = dept("CRM销售部")
        cls.d_other = dept("CRM非销售部")

        def user(username, name, d, mgr=False, gm=False, is_super=False):
            u = User.query.filter_by(username=username).first()
            if not u:
                u = User(username=username, real_name=name, dept_id=d.id,
                         role_id=super_role.id if is_super else role.id,
                         password_hash="x", status="启用", must_change_password=False)
                db.session.add(u)
            u.dept_id = d.id
            u.role_id = super_role.id if is_super else role.id
            u.is_dept_manager = mgr
            u.is_general_manager = gm
            u.status = "启用"
            db.session.commit()
            return u

        cls.ids = {
            "staff_a": user("crm_staff_a", "员工甲", cls.d_sales).id,
            "staff_b": user("crm_staff_b", "员工乙", cls.d_sales).id,
            "manager": user("crm_manager", "部门经理", cls.d_sales, mgr=True).id,
            "gm": user("crm_gm", "总经理", cls.d_sales, gm=True).id,
            "super": user("crm_super", "超管", cls.d_sales, is_super=True).id,
        }
        cls.d_sales_id = cls.d_sales.id

    # 每个测试在 app_context 内按需取回 User（避免对象跨 context detached）
    def users(self):
        return {k: db.session.get(User, v) for k, v in self.ids.items()}

    def customer(self, no, name, owner, pool="private", region="邯郸", ctype="enterprise"):
        # owner 传 user id（int）或 None；helper 始终在 app_context 内调用
        if isinstance(owner, User):
            owner = owner.id
        u = db.session.get(User, owner) if owner else None
        c = Customer.query.filter_by(customer_no=no).first()
        if not c:
            c = Customer(customer_no=no, name=name)
            db.session.add(c)
        c.pool = pool
        c.customer_type = ctype
        c.region = region
        c.owner_id = u.id if u else None
        c.owner_name = u.real_name if u else None
        c.dept_id = u.dept_id if u else self.d_sales_id
        c.claim_status = ""
        c.created_at = date.today() - timedelta(days=10)
        db.session.commit()
        return c

    def setUp(self):
        with self.app.app_context():
            u = self.users()
            CustomerClaim.query.delete()
            CustomerTransfer.query.delete()
            CustomerFollowup.query.delete()
            Customer.query.filter(Customer.customer_no.like("CRM-%")).delete(
                synchronize_session=False)
            db.session.commit()


class TestVisibility(CrmBase):
    def test_four_level_visibility(self):
        with self.app.app_context():
            u = self.users()
            a = self.customer("CRM-V001", "甲的客户", u["staff_a"].id)
            b = self.customer("CRM-V002", "乙的客户", u["staff_b"].id)
            ids_staff = {c.id for c in scope.visible_customer_query(u["staff_a"]).all()}
            ids_mgr = {c.id for c in scope.visible_customer_query(u["manager"]).all()}
            ids_gm = {c.id for c in scope.visible_customer_query(u["gm"]).all()}
            ids_super = {c.id for c in scope.visible_customer_query(u["super"]).all()}
            # 用包含关系断言层级（共享库里可能有其他测试的客户，不假设只有这两条）
            self.assertIn(a.id, ids_staff)
            self.assertNotIn(b.id, ids_staff)          # 员工只看自己
            self.assertIn(a.id, ids_mgr)
            self.assertIn(b.id, ids_mgr)               # 经理看全部门
            self.assertIn(a.id, ids_gm)
            self.assertIn(b.id, ids_gm)                # 总经理看全部
            self.assertIn(a.id, ids_super)
            self.assertTrue(ids_super.issuperset(ids_gm))

    def test_staff_cannot_transfer(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-V003", "甲客户", u["staff_a"].id)
            self.assertFalse(scope.can_transfer(u["staff_a"], c, u["staff_b"]))
            self.assertTrue(scope.can_transfer(u["manager"], c, u["staff_b"]))
            self.assertTrue(scope.can_transfer(u["gm"], c, None))


class TestDuplicate(CrmBase):
    def test_enterprise_by_name_and_credit_code(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-D001", "河北某某有限公司", u["staff_a"])
            c.credit_code = "91130100MA00000001"
            db.session.commit()
            self.assertTrue(dup.is_duplicate({
                "customer_type": "enterprise", "name": "河北某某有限公司"}))
            self.assertTrue(dup.is_duplicate({
                "customer_type": "enterprise", "name": "另一家公司",
                "credit_code": "91130100MA00000001"}))
            self.assertFalse(dup.is_duplicate({
                "customer_type": "enterprise", "name": "完全无关公司"}))

    def test_government_by_name_and_region(self):
        with self.app.app_context():
            u = self.users()
            self.customer("CRM-D002", "邯郸市审批局", u["staff_a"], ctype="government", region="邯郸市")
            self.assertTrue(dup.is_duplicate({
                "customer_type": "government", "name": "邯郸市审批局", "region": "邯郸"}))
            self.assertFalse(dup.is_duplicate({
                "customer_type": "government", "name": "邯郸市审批局", "region": "保定"}))


class TestPublicPool(CrmBase):
    def test_masked_fields_only(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-P001", "公共客户甲", None, pool="public", region="石家庄")
            c.address = "机密地址"
            db.session.commit()
            masked = scope.public_masked(c)
            self.assertIn("name", masked)
            self.assertIn("region", masked)
            self.assertNotIn("address", masked)
            self.assertNotIn("credit_code", masked)

    def test_claim_then_approve(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-P002", "待认领客户", None, pool="public")
            row = flow.claim(c, u["staff_b"], actor=u["staff_b"])
            self.assertEqual(row.status, "pending")
            self.assertEqual(c.claim_status, "待审批")
            self.assertEqual(row.approver_id, u["manager"].id)
            flow.approve_claim(row, True, actor=u["manager"])
            self.assertEqual(c.pool, "private")
            self.assertEqual(c.owner_id, u["staff_b"].id)
            self.assertEqual(c.claim_status, "")

    def test_reject_returns_to_pool(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-P003", "被驳回客户", None, pool="public")
            row = flow.claim(c, u["staff_b"], actor=u["staff_b"])
            flow.approve_claim(row, False, actor=u["manager"])
            self.assertEqual(c.pool, "public")
            self.assertIsNone(c.owner_id)

    def test_lock_hides_from_pool(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-P004", "锁定客户", None, pool="public")
            flow.lock(c, actor=u["gm"])
            visible = [x.id for x in scope.public_query().all()]
            self.assertNotIn(c.id, visible)


class TestTransfer(CrmBase):
    def test_transfer_revokes_previous_owner(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-T001", "移交客户", u["staff_a"])
            flow.transfer(c, u["staff_b"], actor=u["manager"])
            self.assertEqual(c.owner_id, u["staff_b"].id)
            self.assertFalse(scope.in_scope(c, u["staff_a"]))
            self.assertTrue(scope.in_scope(c, u["staff_b"]))

    def test_batch_release(self):
        with self.app.app_context():
            u = self.users()
            self.customer("CRM-T002", "离职客户1", u["staff_a"])
            self.customer("CRM-T003", "离职客户2", u["staff_a"])
            n = flow.batch_release(u["staff_a"], actor=u["manager"])
            self.assertEqual(n, 2)
            self.assertEqual(Customer.query.filter_by(owner_id=u["staff_a"].id,
                                                      pool="private").count(), 0)


class TestHealth(CrmBase):
    def test_stale_detection(self):
        with self.app.app_context():
            u = self.users()
            old = self.customer("CRM-H001", "停滞客户", u["staff_a"])
            old.created_at = date.today() - timedelta(days=200)
            fresh = self.customer("CRM-H002", "活跃客户", u["staff_a"])
            CustomerFollowup.query.filter_by(customer_id=fresh.id).delete(
                synchronize_session=False)
            db.session.add(CustomerFollowup(
                customer_id=fresh.id, content="已拜访", follow_date=date.today(),
                owner_id=u["staff_a"].id, status="active"))
            db.session.commit()
            self.assertTrue(health.is_stale(old))
            self.assertFalse(health.is_stale(fresh))
            self.assertGreaterEqual(health.health_score(old)[0], 0)
            self.assertLessEqual(health.health_score(old)[0], 100)

    def test_board_respects_scope(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-H003", "甲停滞客户", u["staff_a"])
            c.created_at = date.today() - timedelta(days=300)
            db.session.commit()
            ids = {row[0].id for row in health.stale_board(u["staff_a"])}
            self.assertIn(c.id, ids)
            self.assertNotIn(c.id, {row[0].id for row in health.stale_board(u["staff_b"])})


class TestAgentIsolation(CrmBase):
    def test_agent_tools_isolated(self):
        """智能体会话期间只暴露 CRM 工具，结束后恢复通用助手工具。"""
        with self.app.app_context():
            u = self.users()
            from services import ai_gateway
            from services import crm_agent_service as agent

            ai_gateway.TOOLS.clear()
            ai_gateway.register_tool("generic_tool", "通用工具", {}, lambda a: {})
            before = set(ai_gateway.TOOLS)
            with agent._isolated_tools():
                agent._register_tools()
                names = set(ai_gateway.TOOLS)
                self.assertIn("query_customers", names)
                self.assertIn("customer_health", names)
                self.assertNotIn("generic_tool", names)
            self.assertEqual(set(ai_gateway.TOOLS), before)

    def test_agent_tools_respect_scope(self):
        """智能体工具必须只返回登录人可见客户（身份只认 session）。"""
        with self.app.app_context():
            u = self.users()
            self.customer("CRM-A001", "甲的客户", u["staff_a"])
            self.customer("CRM-A002", "乙的客户", u["staff_b"])
            # 用 test_request_context + login_user 模拟真实登录态
            from flask_login import login_user
            from services import crm_agent_service as agent
            from services import ai_gateway
            with self.app.test_request_context("/"):
                login_user(u["staff_a"])
                with agent._isolated_tools():
                    agent._register_tools()
                    result = ai_gateway.invoke_tool("query_customers", {})
                    names = {x["名称"] for x in result["items"]}
                    self.assertIn("甲的客户", names)
                    self.assertNotIn("乙的客户", names)


if __name__ == "__main__":
    unittest.main()
