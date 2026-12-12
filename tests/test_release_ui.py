"""释放申请/审批 UI 专项测试。"""
import os
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402


setup_env("runtime_d4_release_ui")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app  # noqa: E402
from config import DEPT_MANAGER, STAFF  # noqa: E402
from db_bootstrap import ensure_database_exists  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer,
    CustomerReleaseRequest,
    CustomerTransfer,
    Dept,
    NotificationLog,
    Permission,
    Role,
    User,
    USER_STATUS_ACTIVE,
)
from services import customer_release_service as release_service  # noqa: E402


NO = "D4RUI-"


class ReleaseUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        ensure_database_exists()
        db.create_all()
        cls._seed()

    @classmethod
    def tearDownClass(cls):
        try:
            cls._clean()
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _role(cls, name):
        row = Role.query.filter_by(name=name).first()
        if row is None:
            row = Role(name=name)
            db.session.add(row)
            db.session.flush()
        return row

    @classmethod
    def _seed(cls):
        staff_role = cls._role(STAFF)
        manager_role = cls._role(DEPT_MANAGER)
        dept = Dept.query.filter_by(name="D4释放UI销售部").first()
        if dept is None:
            dept = Dept(name="D4释放UI销售部", sort=106)
            db.session.add(dept)
            db.session.flush()
        for action in ("view", "edit"):
            permission = Permission.query.filter_by(
                dept_id=dept.id, module="customer", action=action
            ).first()
            if permission is None:
                db.session.add(Permission(
                    dept_id=dept.id,
                    module="customer",
                    action=action,
                    allowed=True,
                ))
            else:
                permission.allowed = True

        def ensure_user(username, real_name, role):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, password_hash="x")
                db.session.add(row)
            row.real_name = real_name
            row.role_id = role.id
            row.dept_id = dept.id
            row.status = USER_STATUS_ACTIVE
            row.must_change_password = False
            db.session.flush()
            return row

        cls.owner = ensure_user(
            "d4rui_owner", "D4释放UI主负责人", staff_role
        )
        cls.employee = ensure_user(
            "d4rui_employee", "D4释放UI员工", staff_role
        )
        cls.manager = ensure_user(
            "d4rui_manager", "D4释放UI部门经理", manager_role
        )
        db.session.commit()
        cls.dept_id = dept.id
        cls.owner_id = cls.owner.id
        cls.employee_id = cls.employee.id
        cls.manager_id = cls.manager.id

    @classmethod
    def _clean(cls):
        customer_ids = [
            row.id
            for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        if customer_ids:
            CustomerReleaseRequest.query.filter(
                CustomerReleaseRequest.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            NotificationLog.query.filter(
                NotificationLog.object_id.like(NO + "%")
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(customer_ids)
            ).delete(synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()

    def tearDown(self):
        db.session.rollback()

    def customer(self, suffix="001", name="D4释放UI客户"):
        owner = db.session.get(User, self.owner_id)
        row = Customer(
            customer_no=NO + suffix,
            name=name,
            std_name=name,
            owner_id=owner.id,
            owner_name=owner.real_name,
            dept_id=self.dept_id,
            pool_status=pool_rules.PRIVATE,
            stage="线索",
        )
        db.session.add(row)
        db.session.commit()
        return db.session.get(Customer, row.id)

    def login(self, user_id):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user_id)
            session["_fresh"] = True
        return client

    def apply(self, customer):
        owner = db.session.get(User, self.owner_id)
        row = release_service.apply(
            customer, owner, "CAPACITY", "UI 审批测试备注"
        )
        return row.id

    def fresh_customer(self, customer_id):
        db.session.expire_all()
        return db.session.get(Customer, customer_id)

    def fresh_request(self, request_id):
        db.session.expire_all()
        return db.session.get(CustomerReleaseRequest, request_id)

    def test_owner_detail_shows_apply_release(self):
        customer = self.customer()
        response = self.login(self.owner_id).get(
            f"/customers/{customer.id}"
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("申请释放", body)
        self.assertIn(
            f"/crm/customers/{customer.id}/release/apply", body
        )

    def test_manager_detail_shows_direct_release_only(self):
        customer = self.customer("002", "D4释放UI经理查看客户")
        response = self.login(self.manager_id).get(
            f"/customers/{customer.id}"
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("直接释放", body)
        self.assertNotIn("申请释放", body)
        self.assertIn(f"/crm/customers/{customer.id}/release", body)
        # 全局审批入口不再出现在单个客户的「更多」菜单里，审批统一走导航「审批中心」。
        self.assertNotIn("/crm/release-requests", body)

    def test_manager_sees_pending_list_and_employee_gets_403(self):
        customer = self.customer("003", "D4释放UI待审批客户")
        request_id = self.apply(customer)

        manager_response = self.login(self.manager_id).get(
            "/crm/release-requests"
        )
        self.assertEqual(manager_response.status_code, 200)
        manager_body = manager_response.get_data(as_text=True)
        self.assertIn(customer.name, manager_body)
        self.assertIn(self.owner.real_name, manager_body)
        self.assertIn("CAPACITY", manager_body)
        self.assertIn("批准", manager_body)
        self.assertIn("驳回", manager_body)
        self.assertIn("我可审批", manager_body)
        self.assertIn(
            f"/crm/release-requests/{request_id}/decide", manager_body
        )

        json_response = self.login(self.manager_id).get(
            "/crm/release-requests?format=json"
        )
        self.assertEqual(json_response.status_code, 200)
        self.assertIn(
            request_id,
            {row["id"] for row in json_response.get_json()},
        )

        employee_response = self.login(self.employee_id).get(
            "/crm/release-requests"
        )
        self.assertEqual(employee_response.status_code, 403)

    def test_approve_via_page_form_releases_customer(self):
        customer = self.customer("004", "D4释放UI页面批准客户")
        request_id = self.apply(customer)
        client = self.login(self.manager_id)

        page = client.get("/crm/release-requests")
        self.assertEqual(page.status_code, 200)
        self.assertIn(
            f"/crm/release-requests/{request_id}/decide",
            page.get_data(as_text=True),
        )

        response = client.post(
            f"/crm/release-requests/{request_id}/decide",
            data={"decision": "approve", "opinion": "页面审批通过"},
        )
        self.assertEqual(response.status_code, 302)

        decided = self.fresh_request(request_id)
        fresh = self.fresh_customer(customer.id)
        self.assertEqual(decided.status, "approved")
        self.assertEqual(decided.opinion, "页面审批通过")
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertIsNone(fresh.owner_id)
        self.assertEqual(fresh.release_reason, "CAPACITY")


if __name__ == "__main__":
    unittest.main(verbosity=2)
