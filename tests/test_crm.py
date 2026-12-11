"""CRM 客户资产流转专项测试：四级可见性、查重、公共池脱敏、移交、认领、进展预警、智能体工具隔离。

使用独立 PostgreSQL 库 runtime_crm_test，每个测试文件一个库。
"""
import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_crm_test")
# 本文件锁定独立库，不受外部环境变量干扰（CRM 能力始终开启，无开关）。
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim, CustomerTransfer, Dept, Permission,  # noqa: E402
                    Role, User, CustomerFollowup)
from config import SUPER_ADMIN  # noqa: E402
from utils import customer_duplicate as dup  # noqa: E402
from utils import customer_scope as scope  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402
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
        # 清掉可能被别的测试写进同库的销售部门白名单，否则本文件会被误挡
        from models import set_setting
        set_setting("crm_sales_depts", "")
        set_setting("crm_stale_days", "180")
        db.session.commit()
        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if not row:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        role = ensure_role("CRM测试角色")
        manager_role = ensure_role("部门经理")
        gm_role = ensure_role("总经理")
        super_role = ensure_role(SUPER_ADMIN)

        def dept(name):
            d = Dept.query.filter_by(name=name).first()
            if not d:
                d = Dept(name=name, sort=90)
                db.session.add(d)
                db.session.commit()
            return d

        cls.d_sales = dept("CRM销售部")
        cls.d_other = dept("CRM非销售部")

        # 销售部授予客户模块查看/编辑权限，HTTP 级用例才有意义（超管不受此限）
        for mod in ("customer",):
            for act in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=cls.d_sales.id, module=mod, action=act).first():
                    db.session.add(Permission(
                        dept_id=cls.d_sales.id, module=mod, action=act, allowed=True))
        db.session.commit()

        def user(username, name, d, mgr=False, gm=False, is_super=False):
            u = User.query.filter_by(username=username).first()
            # role_of() 只看 role.name，不再看 is_dept_manager/is_general_manager
            # 布尔列；夹具必须给 manager/gm 真实角色，否则会被当成普通员工。
            role_id = super_role.id if is_super else (
                gm_role.id if gm else (manager_role.id if mgr else role.id))
            if not u:
                u = User(username=username, real_name=name, dept_id=d.id,
                         role_id=role_id,
                         password_hash="x", status="启用", must_change_password=False)
                db.session.add(u)
            u.dept_id = d.id
            u.role_id = role_id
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
            "outsider": user("crm_outsider", "非销售员工", cls.d_other).id,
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
        # 公共池/锁定客户无归属部门；只有私有客户跟随主负责人部门。
        c.dept_id = u.dept_id if u is not None else None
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
            self.assertFalse(scope.can_transfer(
                c, build_permission_context(u["staff_a"]), u["staff_b"]))
            self.assertTrue(scope.can_transfer(
                c, build_permission_context(u["manager"]), u["staff_b"]))
            self.assertTrue(scope.can_transfer(
                c, build_permission_context(u["gm"]), None))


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
            row = flow.claim(c, u["staff_b"], actor=u["staff_b"], reason="测试认领理由", followup_plan="测试跟进计划")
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
            row = flow.claim(c, u["staff_b"], actor=u["staff_b"], reason="测试认领理由", followup_plan="测试跟进计划")
            flow.approve_claim(row, False, actor=u["manager"])
            self.assertEqual(c.pool, "public")
            self.assertIsNone(c.owner_id)

    def test_lock_hides_from_pool(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-P004", "锁定客户", None, pool="public")
            flow.lock(c, actor=u["gm"], reason="RISK")
            visible = [x.id for x in scope.public_query().all()]
            self.assertNotIn(c.id, visible)


class TestTransfer(CrmBase):
    def test_transfer_revokes_previous_owner(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-T001", "移交客户", u["staff_a"])
            # R3-6：移交必须选择原因（字典编码）并填写备注
            flow.transfer(c, u["staff_b"], actor=u["manager"],
                          reason="DEPT_ADJUST", note="部门内调整")
            self.assertEqual(c.owner_id, u["staff_b"].id)
            self.assertFalse(scope.in_scope(c, u["staff_a"]))
            self.assertTrue(scope.in_scope(c, u["staff_b"]))

    def test_batch_release(self):
        with self.app.app_context():
            u = self.users()
            self.customer("CRM-T002", "离职客户1", u["staff_a"])
            self.customer("CRM-T003", "离职客户2", u["staff_a"])
            # R2-8 / 清单 #10：批量释放的原因必填且必须是表 5-4 字典编码
            n = flow.batch_release(u["staff_a"], actor=u["manager"],
                                   reason="CAPACITY", note="离职批量释放")
            self.assertEqual(n, 2)
            self.assertEqual(Customer.query.filter_by(owner_id=u["staff_a"].id,
                                                      pool="private").count(), 0)
            for no in ("CRM-T002", "CRM-T003"):
                self.assertEqual(Customer.query.filter_by(
                    customer_no=no).one().release_reason, "CAPACITY")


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
        """智能体会话期间只暴露 CRM 白名单工具（V1.3 §12.3 的 6 个），结束后恢复。"""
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
                # V1.3 §12.3 工具白名单：6 个工具，命名与基线逐条一致
                self.assertEqual(names, {
                    "search_customers", "get_customer_detail", "list_followups",
                    "stats_by_dimension", "health_score", "create_todo",
                })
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
                    result = ai_gateway.invoke_tool("search_customers", {})
                    names = {x["名称"] for x in result["items"]}
                    self.assertIn("甲的客户", names)
                    self.assertNotIn("乙的客户", names)


class TestCrmHttp(CrmBase):
    """HTTP 级用例：页面能渲染、权限门禁生效、认领审批真的改归属。

    服务层用例覆盖不到模板和路由里的字段名，这里补一层（认领页的排序字段
    就曾被服务层用例漏掉，只有真正渲染才暴露）。
    """

    def _login(self, who):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.ids[who])
            sess["_fresh"] = True
        return client

    def test_pages_render_for_manager(self):
        with self.app.app_context():
            u = self.users()
            self.customer("CRM-H001", "甲的客户", u["staff_a"])
        client = self._login("manager")
        for path in ("/crm/public", "/crm/claims", "/crm/board", "/crm/assistant"):
            with self.subTest(path=path):
                self.assertEqual(client.get(path).status_code, 200, path)

    def test_board_claim_window_filter(self):
        """C3 认领后成交窗口＝看板筛选（query 参数 claim_window），不再是系统设置。"""
        client = self._login("manager")
        html = client.get("/crm/board").get_data(as_text=True)
        self.assertIn('name="claim_window"', html)
        self.assertIn('<option value="" selected>不限</option>', html)

        html = client.get("/crm/board?claim_window=90").get_data(as_text=True)
        self.assertIn('<option value="90" selected>90 天</option>', html)
        self.assertIn("90 天内成交", html)

        # 非白名单值不报错，按「不限」处理（不悄悄换成某个窄窗口）
        html = client.get("/crm/board?claim_window=45").get_data(as_text=True)
        self.assertIn('<option value="" selected>不限</option>', html)
        self.assertNotIn('value="45"', html)

    def test_staff_blocked_from_transfer_and_handover(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-H002", "甲的客户", u["staff_a"])
            cid = c.id
        client = self._login("staff_a")
        self.assertEqual(client.get(f"/crm/customers/{cid}/transfer").status_code, 403)
        self.assertEqual(client.get(f"/crm/handover/{self.ids['staff_b']}").status_code, 403)

    def test_manager_allowed_but_outsider_blocked(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-H003", "甲的客户", u["staff_a"])
            cid = c.id
        self.assertEqual(self._login("manager").get(
            f"/crm/customers/{cid}/transfer").status_code, 200)
        # 配好销售部门白名单后，非销售部门即使有客户模块权限，也必须被 404 挡在门外
        os.environ["SHENHUI_CRM_SALES_DEPTS"] = str(self.d_sales_id)
        try:
            self.assertEqual(self._login("outsider").get("/crm/public").status_code, 404)
            self.assertEqual(self._login("staff_a").get("/crm/public").status_code, 200)
        finally:
            os.environ.pop("SHENHUI_CRM_SALES_DEPTS", None)

    def test_claim_and_approve_over_http(self):
        with self.app.app_context():
            pub = self.customer("CRM-H004", "公共池客户", None, pool="public", region="石家庄")
            pub_id = pub.id
        client = self._login("staff_b")
        client.post(f"/crm/public/{pub_id}/claim", data={"reason": "测试认领理由", "followup_plan": "测试跟进计划"})
        with self.app.app_context():
            claim = CustomerClaim.query.filter_by(
                customer_id=pub_id, status="pending").first()
            self.assertIsNotNone(claim)
            claim_id = claim.id
        # 员工无权审批自己的认领
        self.assertEqual(client.post(
            f"/crm/claims/{claim_id}/approve", data={"opinion": "自己批"}).status_code, 403)
        client = self._login("manager")
        client.post(f"/crm/claims/{claim_id}/approve", data={"opinion": "同意"})
        with self.app.app_context():
            c = db.session.get(Customer, pub_id)
            self.assertEqual(c.pool, "private")
            self.assertEqual(c.owner_id, self.ids["staff_b"])

    def test_transfer_requires_confirm(self):
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-H005", "甲的客户", u["staff_a"])
            cid = c.id
        client = self._login("manager")
        client.post(f"/crm/customers/{cid}/transfer", data={"to_user_id": self.ids["staff_b"]})
        with self.app.app_context():
            self.assertEqual(db.session.get(Customer, cid).owner_id, self.ids["staff_a"])
        client.post(f"/crm/customers/{cid}/transfer",
                    data={"to_user_id": self.ids["staff_b"], "confirm": "1",
                          "reason": "DEPT_ADJUST", "note": "部门内调整"})
        with self.app.app_context():
            self.assertEqual(db.session.get(Customer, cid).owner_id, self.ids["staff_b"])

    def test_transfer_without_reason_is_rejected(self):
        """W4a 新增负例：R3-6 不带原因/备注发起移交 → 拒绝、归属不变、无流水。"""
        with self.app.app_context():
            u = self.users()
            c = self.customer("CRM-H006", "甲的客户", u["staff_a"])
            cid = c.id
        client = self._login("manager")
        client.post(f"/crm/customers/{cid}/transfer",
                    data={"to_user_id": self.ids["staff_b"], "confirm": "1"})
        with self.app.app_context():
            c = db.session.get(Customer, cid)
            self.assertEqual(c.owner_id, self.ids["staff_a"])
            self.assertEqual(CustomerTransfer.query.filter_by(
                customer_id=cid, action="transfer").count(), 0)
            # 非法编码同样拒绝
            client.post(f"/crm/customers/{cid}/transfer",
                        data={"to_user_id": self.ids["staff_b"], "confirm": "1",
                              "reason": "随便写的文本", "note": "备注"})
            self.assertEqual(db.session.get(Customer, cid).owner_id, self.ids["staff_a"])
            self.assertEqual(CustomerTransfer.query.filter_by(
                customer_id=cid, action="transfer").count(), 0)


if __name__ == "__main__":
    unittest.main()
