"""PK-01：授权点个人 / 角色 / 部门三层与逐码优先级。"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d2_grants")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from sqlalchemy import or_  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain.context import PermissionCode  # noqa: E402
from extensions import db  # noqa: E402
from models import Dept, OpLog, PermissionGrant, Role, User  # noqa: E402
from services import permission_grant_service as svc  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

CODE = PermissionCode.CUSTOMER_EXPORT
ROLE_NAME = "D2授权角色"
DEPT_A_NAME = "D2授权甲部"
DEPT_B_NAME = "D2授权乙部"


class PermissionGrantLayersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

        with cls.app.app_context():
            init_db()
            cls.role = cls._role(ROLE_NAME)
            cls.staff_role = cls._role("D2其他员工")
            cls.super_role = Role.query.filter_by(name="超级管理员").one()
            cls.manager_role = Role.query.filter_by(name="部门经理").one()
            cls.dept_a = cls._dept(DEPT_A_NAME, 301)
            cls.dept_b = cls._dept(DEPT_B_NAME, 302)
            cls.super = cls._make_user(
                "d2_super", "D2超管", cls.super_role.id, cls.dept_a.id)
            cls.manager = cls._make_user(
                "d2_manager", "D2部门经理", cls.manager_role.id, cls.dept_a.id)
            cls.staff = cls._make_user(
                "d2_staff", "D2甲部员工", cls.role.id, cls.dept_a.id)
            cls.staff_b = cls._make_user(
                "d2_staff_b", "D2乙部员工", cls.role.id, cls.dept_b.id)
            cls.other = cls._make_user(
                "d2_other", "D2其他员工", cls.staff_role.id, cls.dept_a.id)
            cls.ids = {
                "super": cls.super.id,
                "manager": cls.manager.id,
                "staff": cls.staff.id,
                "staff_b": cls.staff_b.id,
                "other": cls.other.id,
            }
            cls.role_id = cls.role.id
            cls.dept_a_id = cls.dept_a.id
            cls.dept_b_id = cls.dept_b.id

    @classmethod
    def _role(cls, name):
        row = Role.query.filter_by(name=name).first()
        if row is None:
            row = Role(name=name)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _dept(cls, name, sort):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=sort, dept_type="sales")
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _make_user(cls, username, real_name, role_id, dept_id):
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(username=username, password_hash="x")
            db.session.add(row)
        row.real_name = real_name
        row.role_id = role_id
        row.dept_id = dept_id
        row.status = "启用"
        row.must_change_password = False
        db.session.commit()
        return row

    def setUp(self):
        with self.app.app_context():
            self._reset_rows()

    def tearDown(self):
        with self.app.app_context():
            self._reset_rows()

    def _reset_rows(self):
        user_ids = list(self.ids.values())
        subject_filters = [
            (PermissionGrant.subject_type == "user")
            & PermissionGrant.subject_id.in_(user_ids),
            (PermissionGrant.subject_type == "role")
            & (PermissionGrant.subject_id == self.role_id),
            (PermissionGrant.subject_type == "dept")
            & PermissionGrant.subject_id.in_([self.dept_a_id, self.dept_b_id]),
        ]
        PermissionGrant.query.filter(or_(*subject_filters)).delete(
            synchronize_session=False)
        object_ids = [str(uid) for uid in user_ids]
        object_ids.extend([f"role:{self.role_id}",
                           f"dept:{self.dept_a_id}",
                           f"dept:{self.dept_b_id}"])
        OpLog.query.filter(
            OpLog.object_type == svc.OBJECT_TYPE,
            OpLog.object_id.in_(object_ids),
        ).delete(synchronize_session=False)
        db.session.commit()

    def _user(self, key="staff"):
        return db.session.get(User, self.ids[key])

    def _super(self):
        return self._user("super")

    def _ctx(self, key="staff", *, now=None):
        return build_permission_context(self._user(key), _now=now)

    def _records(self):
        return PermissionGrant.query.filter(
            PermissionGrant.permission_code == CODE).all()

    def _logs(self, object_id):
        return (
            OpLog.query
            .filter(OpLog.object_type == svc.OBJECT_TYPE,
                    OpLog.object_id == str(object_id))
            .order_by(OpLog.id)
            .all()
        )

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    # ---------------------------------------------------------------- 三层生效
    def test_role_grant_applies_to_all_role_members(self):
        with self.app.app_context():
            svc.grant_role(
                self.role_id, CODE, note="角色层授权",
                actor=self._super())
            self.assertTrue(self._ctx("staff").has_grant(CODE))
            self.assertTrue(self._ctx("staff_b").has_grant(CODE))
            self.assertFalse(self._ctx("other").has_grant(CODE))
            log = self._logs(f"role:{self.role_id}")[-1]
            self.assertEqual(log.action, svc.ACTION_GRANT)
            self.assertIn("主体：角色 D2授权角色", log.detail)
            self.assertIn(f"role:{self.role_id}", log.detail)

    def test_dept_grant_applies_only_to_members_of_that_dept(self):
        with self.app.app_context():
            svc.grant_dept(
                self.dept_a_id, CODE, note="部门层授权",
                actor=self._super())
            self.assertTrue(self._ctx("staff").has_grant(CODE))
            self.assertTrue(self._ctx("other").has_grant(CODE))
            self.assertFalse(self._ctx("staff_b").has_grant(CODE))
            log = self._logs(f"dept:{self.dept_a_id}")[-1]
            self.assertIn("主体：部门 D2授权甲部", log.detail)

    def test_personal_grant_overrides_role_and_dept(self):
        with self.app.app_context():
            actor = self._super()
            svc.grant_dept(self.dept_a_id, CODE, actor=actor)
            svc.grant_role(self.role_id, CODE, actor=actor)
            svc.grant(self.ids["staff"], CODE, actor=actor)
            self.assertTrue(self._ctx("staff").has_grant(CODE))
            self.assertEqual(
                self._ctx("staff").grants,
                frozenset({CODE}),
            )

    # ---------------------------------------------------------------- 逐码优先级
    def test_personal_disabled_suppresses_role_grant(self):
        with self.app.app_context():
            actor = self._super()
            svc.grant_role(self.role_id, CODE, actor=actor)
            svc.grant(self.ids["staff"], CODE, actor=actor)
            svc.revoke(self.ids["staff"], CODE, actor=actor)
            self.assertFalse(self._ctx("staff").has_grant(CODE))
            self.assertTrue(self._ctx("staff_b").has_grant(CODE))

    def test_role_disabled_suppresses_dept_grant(self):
        with self.app.app_context():
            actor = self._super()
            svc.grant_dept(self.dept_a_id, CODE, actor=actor)
            svc.grant_role(self.role_id, CODE, actor=actor)
            svc.revoke_role(self.role_id, CODE, actor=actor)
            self.assertFalse(self._ctx("staff").has_grant(CODE))

    def test_expired_personal_row_falls_back_to_role(self):
        base = datetime.now()
        with self.app.app_context():
            actor = self._super()
            svc.grant_role(self.role_id, CODE, actor=actor)
            svc.grant(
                self.ids["staff"], CODE,
                expires_at=base + timedelta(days=1), actor=actor)
            later = base + timedelta(days=2)
            self.assertFalse(
                svc.effective_grants(self.ids["staff"], now=later))
            self.assertTrue(self._ctx("staff", now=later).has_grant(CODE))

    # ---------------------------------------------------------------- 安全三闸与审计
    def test_self_grant_is_rejected_and_audited_without_grant_row(self):
        with self.app.app_context():
            before = len(self._records())
            with self.assertRaises(svc.PermissionDenied):
                svc.grant(self.ids["super"], CODE, actor=self._super())
            self.assertEqual(len(self._records()), before)
            log = self._logs(self.ids["super"])[-1]
            self.assertEqual(log.result, "拒绝")
            self.assertEqual(log.action, svc.ACTION_GRANT)
            self.assertIn("不能修改自己的授权", log.detail)
            self.assertIn("主体：个人 D2超管", log.detail)

    def test_granting_code_actor_does_not_hold_is_rejected_and_audited(self):
        with self.app.app_context():
            before = len(self._records())
            with patch.object(svc, "_actor_has_code", return_value=False):
                with self.assertRaises(svc.PermissionDenied):
                    svc.grant(self.ids["staff"], CODE, actor=self._super())
            self.assertEqual(len(self._records()), before)
            log = self._logs(self.ids["staff"])[-1]
            self.assertEqual(log.result, "拒绝")
            self.assertIn("不能授予自己没有的授权点", log.detail)

    def test_grant_outside_actor_scope_is_rejected_and_audited(self):
        with self.app.app_context():
            before = len(self._records())
            with patch.object(svc, "_actor_scope_allows", return_value=False):
                with self.assertRaises(svc.PermissionDenied):
                    svc.grant_role(self.role_id, CODE, actor=self._super())
            self.assertEqual(len(self._records()), before)
            log = self._logs(f"role:{self.role_id}")[-1]
            self.assertEqual(log.result, "拒绝")
            self.assertIn("不能授予超出自身数据范围的授权点", log.detail)
            self.assertIn("主体：角色 D2授权角色", log.detail)

    def test_non_super_is_rejected_and_audited_without_grant_row(self):
        with self.app.app_context():
            before = len(self._records())
            with self.assertRaises(svc.PermissionDenied):
                svc.grant(self.ids["staff"], CODE, actor=self._user("manager"))
            self.assertEqual(len(self._records()), before)
            log = self._logs(self.ids["staff"])[-1]
            self.assertEqual(log.result, "拒绝")
            self.assertIn("只有超级管理员", log.detail)
            self.assertIn("主体：个人 D2甲部员工", log.detail)

    # ---------------------------------------------------------------- 分层页面
    def test_super_can_open_layer_pages_and_write_role_grant(self):
        client = self._client(self.ids["super"])
        home = client.get("/admin/grants")
        self.assertEqual(home.status_code, 200)
        body = home.get_data(as_text=True)
        # 2026-12-16 收敛：/admin/grants 重做为「成员授权」（分配角色）
        self.assertIn("成员授权", body)
        self.assertIn("角色授权", body)
        self.assertIn("个人授权点", body)
        self.assertNotIn("保存分配", body, "角色表单已移入抽屉，不再堆在表格行内")
        self.assertNotIn("name=\"temp_role_id\"", body)

        # 角色授权抽屉：永久角色（含管理身份）与临时授权（仅非管理角色）分区
        drawer = client.get(
            f"/admin/grants/{self.ids['staff']}/roles?embed=1")
        self.assertEqual(drawer.status_code, 200)
        drawer_html = drawer.get_data(as_text=True)
        self.assertIn("永久角色", drawer_html)
        self.assertIn("保存永久角色", drawer_html)
        self.assertIn("临时授权", drawer_html)
        self.assertIn("增加临时授权", drawer_html)
        self.assertIn("超级管理员", drawer_html)
        self.assertIn("管理身份", drawer_html)

        # 2026-12-16 收敛：角色/部门授权点详情页下线，分别重定向到
        # 角色管理（唯一配置点）与成员授权（部门粒度界面已撤）
        detail = client.get(f"/admin/grants/role/{self.role_id}")
        self.assertEqual(detail.status_code, 302)
        self.assertIn("/admin/roles", detail.headers.get("Location", ""))

        dept_detail = client.get(f"/admin/grants/department/{self.dept_a_id}")
        self.assertEqual(dept_detail.status_code, 302)
        self.assertIn("/admin/grants", dept_detail.headers.get("Location", ""))

        # 角色粒度授权点仍可经直接路由下发（历史能力保留，判定走 has_grant）
        saved = client.post(
            f"/admin/grants/role/{self.role_id}/grant",
            data={"permission_code": CODE, "note": "页面角色授权"},
        )
        self.assertEqual(saved.status_code, 302)
        with self.app.app_context():
            self.assertTrue(self._ctx("staff").has_grant(CODE))
            self.assertIn("页面角色授权", self._logs(f"role:{self.role_id}")[-1].detail)

    def test_non_super_layer_write_is_403_without_grant_row(self):
        client = self._client(self.ids["manager"])
        response = client.post(
            f"/admin/grants/role/{self.role_id}/grant",
            data={"permission_code": CODE},
        )
        self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            self.assertEqual(self._records(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
