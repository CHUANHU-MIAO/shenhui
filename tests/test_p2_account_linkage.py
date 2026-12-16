"""账号 → 员工档案 联动（2026-12-16 用户确认口径：工号=登录名）。

锁以下行为：

1. ``ensure_employee_for_user``：无档案则建（employee_no=username，姓名/邮箱/
   部门照抄账号，状态在职），顺带补齐 User.employee_no；重复调用幂等；
2. 档案已存在时仅同步有差异的字段（name/email/dept_id），逐一留痕；
3. admin ``create_user`` 建号即自动建档；
4. admin ``edit_user`` 账号姓名/部门变更同步档案；
5. ``issue_account`` 发放账号同样自动建档。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_linkage")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Dept, Employee, Role, User  # noqa: E402
from services import people_ops_service as svc  # noqa: E402


class LinkageBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls.dept = Dept.query.order_by(Dept.id).first()
            if cls.dept is None:
                cls.dept = Dept(name="联动测试部", dept_type="综合管理", sort=998)
                db.session.add(cls.dept)
                db.session.commit()

            def _user(username, real_name, role_name="员工"):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, real_name=real_name,
                                password_hash="x", status="启用")
                    db.session.add(user)
                user.real_name = real_name
                user.dept_id = cls.dept_id
                role = Role.query.filter_by(name=role_name).first()
                if role is not None:
                    user.role_id = role.id
                user.must_change_password = False
                db.session.commit()
                return user

            cls.dept_id = cls.dept.id
            cls.mk_user = staticmethod(_user)
            super_user = _user("lnk_admin", "联动管理员", "超级管理员")
            cls.super_id = super_user.id
            cls.roles = {r.name: r for r in Role.query.all()}
            cls.dept = None
            cls.super = None
        cls.client = cls.app.test_client()

    def _login(self, user_id):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            for emp in Employee.query.filter(
                    Employee.employee_no.like("lnk_%")).all():
                db.session.delete(emp)
            for u in User.query.filter(User.username.like("lnk_%")).all():
                db.session.delete(u)
            db.session.commit()


class TestServiceLinkage(LinkageBase):
    def test_01_creates_archive_and_fills_employee_no(self):
        with self.app.app_context():
            user = self.mk_user("lnk_u01", "张联动")
            user.email = "lnk_u01@test.local"
            db.session.commit()
            result = svc.ensure_employee_for_user(user, actor="测试")
            db.session.commit()
            self.assertEqual(result, "created")
            emp = Employee.query.filter_by(employee_no="lnk_u01").one()
            self.assertEqual(emp.name, "张联动")
            self.assertEqual(emp.status, "在职")
            self.assertEqual(emp.dept_id, user.dept_id)
            self.assertEqual(user.employee_no, "lnk_u01")
            self.assertEqual(emp.email, "lnk_u01@test.local")

    def test_02_idempotent_second_call(self):
        with self.app.app_context():
            user = User.query.filter_by(username="lnk_u01").one()
            first = svc.ensure_employee_for_user(user, actor="测试")
            second = svc.ensure_employee_for_user(user, actor="测试")
            db.session.commit()
            self.assertIsNone(second)
            self.assertEqual(
                Employee.query.filter_by(employee_no="lnk_u01").count(), 1)

    def test_03_syncs_changed_fields(self):
        with self.app.app_context():
            user = User.query.filter_by(username="lnk_u01").one()
            other_dept = Dept.query.filter(Dept.id != self.dept_id).first()
            if other_dept is None:
                other_dept = Dept(name="联动二部", dept_type="综合管理", sort=997)
                db.session.add(other_dept)
                db.session.commit()
            user.real_name = "张联动改"
            user.dept_id = other_dept.id
            result = svc.ensure_employee_for_user(user, actor="测试")
            db.session.commit()
            self.assertIn("name", result)
            self.assertIn("dept_id", result)
            emp = Employee.query.filter_by(employee_no="lnk_u01").one()
            self.assertEqual(emp.name, "张联动改")
            self.assertEqual(emp.dept_id, other_dept.id)


class TestRouteLinkage(LinkageBase):
    def test_04_create_user_creates_archive(self):
        self._login(self.super_id)
        resp = self.client.post("/admin/users", data={
            "username": "lnk_new01",
            "real_name": "新建联动",
            "password": "Init@12345",
            "role_id": self.roles["员工"].id,
            "dept_id": self.dept_id,
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            emp = Employee.query.filter_by(employee_no="lnk_new01").one()
            self.assertEqual(emp.name, "新建联动")
            user = User.query.filter_by(username="lnk_new01").one()
            self.assertEqual(user.employee_no, "lnk_new01")

    def test_05_edit_user_syncs_archive(self):
        self._login(self.super_id)
        with self.app.app_context():
            user = User.query.filter_by(username="lnk_new01").one()
            uid = user.id
        resp = self.client.post(f"/admin/users/{uid}/edit", data={
            "real_name": "新建联动改",
            "email": "new01@test.local",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            emp = Employee.query.filter_by(employee_no="lnk_new01").one()
            self.assertEqual(emp.name, "新建联动改")
            self.assertEqual(emp.email, "new01@test.local")

    def test_06_issue_account_creates_archive(self):
        with self.app.app_context():
            emp_in = Employee(
                employee_no="lnk_hire01", name="发放联动",
                dept_id=self.dept_id, status="在职",
            )
            db.session.add(emp_in)
            db.session.commit()
            user = svc.issue_account(emp_in, actor="测试")
            db.session.commit()
            self.assertIsNotNone(user)
            row = Employee.query.filter_by(employee_no="lnk_hire01").one()
            self.assertEqual(row.name, "发放联动")
            self.assertEqual(row.status, "在职")
            self.assertEqual(user.employee_no, "lnk_hire01")


if __name__ == "__main__":
    unittest.main()
