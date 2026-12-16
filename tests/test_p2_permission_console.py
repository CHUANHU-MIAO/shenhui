"""P2 权限管理板块（GoodJob 式，2026-12-16）：角色管理 / 界面开通 / 权限审计。

锁以下行为（写入全部走 ``permission_grant_service``，判定逻辑零改动）：

1. 角色管理页：角色列表 + 成员数 + 生效授权点数；非超管 403；
2. 界面开通页：左列角色、右侧模块块状态（已开通/部分开通/未开通）；
3. 整模块一键开通：该组全部编码落 ``permission_grants(role)`` 并写审计；
   再点一次为幂等提示、不重复写；一键关闭撤销全部；
4. 单码微调：开通/关闭即时生效（``effective_subject_grants`` 口径）；
5. 非超管写入 403（服务端闸门，不靠隐藏按钮）；
6. 权限审计页：授权动作流水可见、动作/操作人筛选生效。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_console")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import OpLog, PermissionGrant, Role, User  # noqa: E402
from services import permission_grant_service as svc  # noqa: E402

MODULE_GROUP = "客户维护"
CODE = "customer.export"
AGENT_CODE = "agent.customer_agent"


class ConsoleBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            roles = {r.name: r for r in Role.query.all()}
            from models import Dept
            dept = Dept.query.order_by(Dept.id).first()
            if dept is None:
                dept = Dept(name="P2Console部", dept_type="综合管理", sort=999)
                db.session.add(dept)
                db.session.commit()

            def _user(username, real_name, role_name):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, real_name=real_name,
                                password_hash="x", status="启用")
                    db.session.add(user)
                user.dept_id = dept.id
                user.role_id = roles[role_name].id
                user.must_change_password = False
                db.session.commit()
                return user

            cls.super = _user("p2c_super", "P2C超管", "超级管理员")
            cls.mgr = _user("p2c_mgr", "P2C经理", "部门经理")
            cls.ids = {"super": cls.super.id, "mgr": cls.mgr.id}
            cls.dept_id = dept.id
            cls.role_ids = {name: r.id for name, r in roles.items()}

    def setUp(self):
        with self.app.app_context():
            self._reset()
        self.super_client = self._client(self.ids["super"])

    def _reset(self):
        """清空角色层授权点与授权审计，用例间互不残留。"""
        role_ids = list(self.role_ids.values())
        PermissionGrant.query.filter(
            PermissionGrant.subject_type == svc.SUBJECT_ROLE,
            PermissionGrant.subject_id.in_(role_ids),
        ).delete(synchronize_session=False)
        OpLog.query.filter(
            OpLog.action.in_(("授予授权点", "撤销授权点")),
        ).delete(synchronize_session=False)
        db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            self._reset()

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client


class TestRolesPage(ConsoleBase):
    def test_01_lists_roles_with_counts(self):
        resp = self.super_client.get("/admin/roles")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("角色管理", html)
        self.assertIn("界面开通", html)
        self.assertIn("超级管理员", html)

    def test_02_non_super_403(self):
        resp = self._client(self.ids["mgr"]).get("/admin/roles")
        self.assertEqual(resp.status_code, 403)


class TestInterfacePage(ConsoleBase):
    def test_03_page_shows_blocks_and_default_state(self):
        resp = self.super_client.get("/admin/interface")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("界面开通", html)
        self.assertIn(MODULE_GROUP, html)
        self.assertIn("未开通", html)

    def test_04_module_toggle_grants_all_codes_with_audit(self):
        rid = self.role_ids["员工"]
        resp = self.super_client.post(
            f"/admin/interface/role/{rid}/module",
            data={"group": MODULE_GROUP, "on": "1"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            effective = svc.effective_subject_grants(svc.SUBJECT_ROLE, rid)
            self.assertIn(CODE, effective)
            logs = OpLog.query.filter_by(action="授予授权点").all()
            self.assertGreaterEqual(len(logs), 1)
            # 幂等：重复开通不产生新审计
            before = OpLog.query.filter_by(action="授予授权点").count()
            self.super_client.post(
                f"/admin/interface/role/{rid}/module",
                data={"group": MODULE_GROUP, "on": "1"}, follow_redirects=True)
            self.assertEqual(
                OpLog.query.filter_by(action="授予授权点").count(), before)

    def test_05_module_close_revokes_all(self):
        rid = self.role_ids["员工"]
        self.super_client.post(
            f"/admin/interface/role/{rid}/module",
            data={"group": MODULE_GROUP, "on": "1"}, follow_redirects=True)
        resp = self.super_client.post(
            f"/admin/interface/role/{rid}/module",
            data={"group": MODULE_GROUP, "on": "0"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            effective = svc.effective_subject_grants(svc.SUBJECT_ROLE, rid)
            self.assertNotIn(CODE, effective)

    def test_06_single_code_toggle(self):
        rid = self.role_ids["员工"]
        resp = self.super_client.post(
            f"/admin/interface/role/{rid}/code",
            data={"permission_code": AGENT_CODE, "on": "1"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertIn(
                AGENT_CODE,
                svc.effective_subject_grants(svc.SUBJECT_ROLE, rid))
        resp = self.super_client.post(
            f"/admin/interface/role/{rid}/code",
            data={"permission_code": AGENT_CODE, "on": "0"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertNotIn(
                AGENT_CODE,
                svc.effective_subject_grants(svc.SUBJECT_ROLE, rid))

    def test_07_write_non_super_403(self):
        rid = self.role_ids["员工"]
        resp = self._client(self.ids["mgr"]).post(
            f"/admin/interface/role/{rid}/module",
            data={"group": MODULE_GROUP, "on": "1"})
        self.assertEqual(resp.status_code, 403)
        resp = self._client(self.ids["mgr"]).post(
            f"/admin/interface/role/{rid}/code",
            data={"permission_code": CODE, "on": "1"})
        self.assertEqual(resp.status_code, 403)


class TestPermissionLogsPage(ConsoleBase):
    def test_08_lists_and_filters(self):
        rid = self.role_ids["员工"]
        self.super_client.post(
            f"/admin/interface/role/{rid}/code",
            data={"permission_code": CODE, "on": "1"}, follow_redirects=True)
        resp = self.super_client.get("/admin/permission-logs")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("授予授权点", html)
        self.assertIn("customer.export", html)
        # 动作筛选：查一个必然为空的动作值时不出现授予记录
        resp = self.super_client.get("/admin/permission-logs?action=套用权限模板")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("customer.export", resp.get_data(as_text=True))

    def test_09_non_super_403(self):
        resp = self._client(self.ids["mgr"]).get("/admin/permission-logs")
        self.assertEqual(resp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
