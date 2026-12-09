"""W12 R1-1 / D45：客户建档与导入的负责人范围收口。"""
import io
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_w12_owner")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import Workbook  # noqa: E402

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Permission, Role, User  # noqa: E402

PREFIX = "W12负责人测试-"
DENIED = "无权指定客户负责人"


def _xlsx(rows):
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    stream = io.BytesIO()
    workbook.save(stream)
    stream.seek(0)
    return stream


class OwnerEntryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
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
        try:
            cls._clean()
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _clean(cls):
        Customer.query.filter(Customer.name.like(PREFIX + "%")).delete(
            synchronize_session=False)
        db.session.commit()

    @classmethod
    def _seed(cls):
        cls._clean()

        def role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        def dept(name, sort, parent=None):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, sort=sort, dept_type="sales")
                db.session.add(row)
                db.session.commit()
            row.parent_id = parent.id if parent is not None else None
            for action in ("view", "edit"):
                permission = Permission.query.filter_by(
                    dept_id=row.id, module="customer", action=action).first()
                if permission is None:
                    db.session.add(Permission(
                        dept_id=row.id, module="customer", action=action,
                        allowed=True))
            db.session.commit()
            return row

        def user(username, name, role_row, dept_row):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(
                    username=username, real_name=name, dept_id=dept_row.id,
                    role_id=role_row.id, password_hash="x", status="启用",
                    must_change_password=False)
                db.session.add(row)
            row.real_name = name
            row.dept_id = dept_row.id
            row.role_id = role_row.id
            row.status = "启用"
            row.must_change_password = False
            db.session.commit()
            return row

        role_staff = role("员工")
        role_manager = role("部门经理")
        role_gm = role("总经理")

        cls.dept_a = dept("W12负责人测试一部", 101)
        cls.dept_a_child = dept("W12负责人测试一部子部门", 102, cls.dept_a)
        cls.dept_b = dept("W12负责人测试二部", 103)

        cls.staff = user(
            "w12_owner_staff", "W12负责人员工", role_staff, cls.dept_a)
        cls.manager = user(
            "w12_owner_manager", "W12负责人经理", role_manager, cls.dept_a)
        cls.peer = user(
            "w12_owner_peer", "W12负责人同部员工", role_staff, cls.dept_a)
        cls.child = user(
            "w12_owner_child", "W12负责人子部门员工", role_staff, cls.dept_a_child)
        cls.outside = user(
            "w12_owner_outside", "W12负责人外部门员工", role_staff, cls.dept_b)
        cls.gm = user(
            "w12_owner_gm", "W12负责人总经理", role_gm, cls.dept_a)

    def setUp(self):
        db.session.rollback()
        self._clean()

    def _client(self, user):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def _form(self, name, **overrides):
        payload = {
            "name": PREFIX + name,
            "type": "企业",
            "stage": "线索",
            "status": "合作中",
            "level": "B",
            "dept_id": str(self.dept_b.id),
        }
        payload.update(overrides)
        return payload

    def _assert_rejected_without_write(self, user, owner):
        before = Customer.query.count()
        client = self._client(user)
        response = client.post(
            "/customers/new",
            data=self._form("员工越权", owner_id=str(owner.id)))
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(DENIED, body)
        self.assertEqual(Customer.query.count(), before)
        self.assertIsNone(Customer.query.filter_by(name=PREFIX + "员工越权").first())

    def test_01_staff_cannot_assign_other_owner(self):
        self._assert_rejected_without_write(self.staff, self.peer)

    def test_01b_staff_form_only_offers_self(self):
        body = self._client(self.staff).get(
            "/customers/new").get_data(as_text=True)
        self.assertIn(self.staff.real_name, body)
        self.assertNotIn(self.peer.real_name, body)

    def test_02_manager_can_assign_same_or_child_department(self):
        client = self._client(self.manager)
        for suffix, target in (("同部门", self.peer), ("子部门", self.child)):
            response = client.post(
                "/customers/new",
                data=self._form(suffix, owner_id=str(target.id)))
            self.assertEqual(response.status_code, 302)
            customer = Customer.query.filter_by(name=PREFIX + suffix).one()
            self.assertEqual(customer.owner_id, target.id)
            self.assertEqual(customer.owner_name, target.real_name)
            self.assertEqual(customer.dept_id, target.dept_id)

    def test_03_manager_cannot_assign_other_department(self):
        self._assert_rejected_without_write(self.manager, self.outside)

    def test_04_gm_can_assign_cross_department(self):
        response = self._client(self.gm).post(
            "/customers/new",
            data=self._form("总经理跨部门", owner_id=str(self.outside.id)))
        self.assertEqual(response.status_code, 302)
        customer = Customer.query.filter_by(name=PREFIX + "总经理跨部门").one()
        self.assertEqual(customer.owner_id, self.outside.id)
        self.assertEqual(customer.dept_id, self.outside.dept_id)

    def test_05_omitted_owner_defaults_to_current_user(self):
        response = self._client(self.staff).post(
            "/customers/new", data=self._form("默认本人"))
        self.assertEqual(response.status_code, 302)
        customer = Customer.query.filter_by(name=PREFIX + "默认本人").one()
        self.assertEqual(customer.owner_id, self.staff.id)
        self.assertEqual(customer.dept_id, self.staff.dept_id)

    def test_06_import_follows_owner_dept_and_unknown_falls_back(self):
        client = self._client(self.manager)
        rows = [
            ["客户名称", "负责人"],
            [PREFIX + "导入同部门", self.peer.real_name],
            [PREFIX + "导入跨部门", self.outside.real_name],
            [PREFIX + "导入查无此人", "W12查无此人"],
        ]
        upload = client.post(
            "/customers/import",
            data={"file": (_xlsx(rows), "w12-owner.xlsx")},
            content_type="multipart/form-data")
        body = upload.get_data(as_text=True)
        token_match = re.search(r'name="token" value="([^"]+)"', body)
        self.assertIsNotNone(token_match)
        self.assertIn(DENIED, body)

        result = client.post(
            "/customers/import/confirm",
            data={"token": token_match.group(1)})
        result_body = result.get_data(as_text=True)
        self.assertIn("成功导入", result_body)
        self.assertIn("第 3 行", result_body)
        self.assertIn(DENIED, result_body)

        same = Customer.query.filter_by(name=PREFIX + "导入同部门").one()
        self.assertEqual(same.owner_id, self.peer.id)
        self.assertEqual(same.owner_name, self.peer.real_name)
        self.assertEqual(same.dept_id, self.peer.dept_id)

        self.assertIsNone(
            Customer.query.filter_by(name=PREFIX + "导入跨部门").first())

        fallback = Customer.query.filter_by(name=PREFIX + "导入查无此人").one()
        self.assertEqual(fallback.owner_id, self.manager.id)
        self.assertEqual(fallback.owner_name, self.manager.real_name)
        self.assertEqual(fallback.dept_id, self.manager.dept_id)


if __name__ == "__main__":
    unittest.main()
