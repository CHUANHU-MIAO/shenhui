"""员工档案发放账号：工号登录、初始密码、部门归属与重复发放拦截。"""
import os
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_employee_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from config import MODULE_OFF_ENV  # noqa: E402
from extensions import db  # noqa: E402
from models import Dept, Employee, Permission, Role, User  # noqa: E402
from services import people_ops_service as svc  # noqa: E402


class EmployeeAccountTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ.pop(MODULE_OFF_ENV, None)
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
            cls.dept_id = admin.dept_id
        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    def _employee(self, dept_id=None, status="在职", with_no=True):
        no = ("YG-T" + uuid.uuid4().hex[:8]) if with_no else ""
        with self.app.app_context():
            emp = Employee(employee_no=no, name="发放账号测试", status=status, dept_id=dept_id)
            db.session.add(emp)
            db.session.commit()
            return emp.id

    def test_parse_employee_accepts_missing_or_invalid_dept(self):
        self.assertIsNone(svc.parse_employee({"name": "张三"})["dept_id"])
        self.assertEqual(svc.parse_employee({"dept_id": " 3 "})["dept_id"], 3)
        self.assertIsNone(svc.parse_employee({"dept_id": "abc"})["dept_id"])

    def test_issue_account_uses_employee_no_and_dept(self):
        no = "YG-T" + uuid.uuid4().hex[:8]
        with self.app.app_context():
            emp = Employee(employee_no=no, name="账号员工", dept_id=self.dept_id,
                           email="account@test.local", status="在职")
            db.session.add(emp)
            db.session.commit()
            user = svc.issue_account(emp, "测试管理员")
            self.assertEqual(user.username, no)
            self.assertEqual(user.real_name, "账号员工")
            self.assertEqual(user.dept_id, self.dept_id)
            self.assertEqual(user.email, "account@test.local")
            self.assertTrue(user.check_password("123456"))
            self.assertTrue(user.must_change_password)
            self.assertEqual(user.role.name, "员工")

    def test_issue_account_rejects_duplicate_and_missing_dept(self):
        with self.app.app_context():
            no = "YG-T" + uuid.uuid4().hex[:8]
            emp = Employee(employee_no=no, name="重复发放", dept_id=self.dept_id, status="在职")
            db.session.add(emp)
            db.session.commit()
            svc.issue_account(emp, "测试管理员")
            with self.assertRaises(svc.ValidationError) as ctx:
                svc.issue_account(emp, "测试管理员")
            self.assertIn("已存在", ctx.exception.message)

            no2 = "YG-T" + uuid.uuid4().hex[:8]
            no_dept = Employee(employee_no=no2, name="无部门", dept_id=None, status="在职")
            db.session.add(no_dept)
            db.session.commit()
            with self.assertRaises(svc.ValidationError) as ctx:
                svc.issue_account(no_dept, "测试管理员")
            self.assertIn("部门", ctx.exception.message)

            no3 = "YG-T" + uuid.uuid4().hex[:8]
            left = Employee(employee_no=no3, name="已离职", dept_id=self.dept_id, status="离职")
            db.session.add(left)
            db.session.commit()
            with self.assertRaises(svc.ValidationError) as ctx:
                svc.issue_account(left, "测试管理员")
            self.assertIn("离职", ctx.exception.message)

    def test_route_issue_account_and_list_button(self):
        eid = self._employee(dept_id=self.dept_id)
        resp = self.client.post(f"/employees/{eid}/issue-account", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("初始密码 123456", body)
        self.assertIn("已发放账号", body)
        html = self.client.get("/employees").get_data(as_text=True)
        self.assertIn("已发放账号", html)
        self.assertIn('<td class="actions nowrap">', html,
                      "员工行操作必须横排，不能挤成竖排")
        self.assertIn(
            "margin-right:10px\">办理离职交接</summary>", html,
            "离职交接入口应与编辑/账号状态在同一行",
        )
        self.assertNotIn('<details style="display:inline">', html)

    def test_route_without_employee_permission_is_forbidden(self):
        """发放账号属于员工档案写权限，不能绕过模块权限。"""
        with self.app.app_context():
            tag = uuid.uuid4().hex[:6]
            dept = Dept(name=f"无权部{tag}", sort=99)
            db.session.add(dept)
            db.session.flush()
            seed_department_permissions(dept.id)
            role = Role.query.filter_by(name="员工").first()
            user = User(username=f"noperm{tag}", real_name="无权用户",
                        role_id=role.id, dept_id=dept.id)
            user.set_password("123456")
            user.must_change_password = False
            db.session.add(user)
            db.session.flush()
            Permission.query.filter_by(dept_id=dept.id, module="employee").delete(
                synchronize_session=False
            )
            # 复审 P1-9：共享基线员工角色 employee.edit=True（角色绑定口径），
            # 删矩阵行不再影响判定——改给该账号显式绑定全 FALSE 行来构造"无权"。
            from models import RolePermission as _RP, UserRole as _UR
            no_perm = Role.query.filter_by(name="EA-无权角色").first()
            if no_perm is None:
                no_perm = Role(name="EA-无权角色")
                db.session.add(no_perm)
                db.session.flush()
                from config import MODULE_KEYS, ACTION_KEYS
                for _m in MODULE_KEYS:
                    for _a in ACTION_KEYS:
                        db.session.add(_RP(role_id=no_perm.id, module=_m,
                                           action=_a, allowed=False,
                                           updated_by="测试"))
            user.role_id = no_perm.id
            ur = _UR.query.filter_by(user_id=user.id, role_id=no_perm.id).first()
            if ur is None:
                ur = _UR(user_id=user.id, role_id=no_perm.id)
                db.session.add(ur)
            ur.enabled = True
            db.session.commit()
            uid = user.id

        eid = self._employee(dept_id=self.dept_id)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        self.assertEqual(client.post(f"/employees/{eid}/issue-account").status_code, 403)


if __name__ == "__main__":
    unittest.main()
