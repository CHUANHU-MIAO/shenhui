"""员工客户移交申请：申请、撤回、经理确认与页面接入。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d8_transfer")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer,
    CustomerCoOwner,
    CustomerTransfer,
    CustomerTransferRequest,
    Dept,
    OpLog,
    Permission,
    Role,
    User,
    set_setting,
)
from services import customer_transfer_request_service as svc  # noqa: E402


NO = "TRQ-"


class TransferRequestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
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
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _seed(cls):
        cls._clean()
        set_setting("crm_sales_depts", "")
        db.session.commit()

        def role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.flush()
            return row

        cls.staff_role = role("员工")
        cls.manager_role = role("部门经理")
        cls.gm_role = role("总经理")
        cls.super_role = role("超级管理员")

        def dept(name, sort):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, dept_type="sales", sort=sort)
                db.session.add(row)
                db.session.flush()
            for action in ("view", "edit"):
                permission = Permission.query.filter_by(
                    dept_id=row.id, module="customer", action=action
                ).first()
                if permission is None:
                    db.session.add(Permission(
                        dept_id=row.id,
                        module="customer",
                        action=action,
                        allowed=True,
                    ))
                else:
                    permission.allowed = True
            return row

        cls.dept_a = dept("TRQ销售一部", 301)
        cls.dept_b = dept("TRQ销售二部", 302)

        def user(username, real_name, role_row, dept_row):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, password_hash="x")
                db.session.add(row)
            row.real_name = real_name
            row.role_id = role_row.id
            row.dept_id = dept_row.id
            row.status = "启用"
            row.must_change_password = False
            db.session.flush()
            return row

        cls.owner = user("trq_owner", "移交申请人", cls.staff_role, cls.dept_a)
        cls.target = user("trq_target", "同部门接收人", cls.staff_role, cls.dept_a)
        cls.coowner = user("trq_coowner", "移交协办人", cls.staff_role, cls.dept_a)
        cls.manager = user(
            "trq_manager", "移交部门经理", cls.manager_role, cls.dept_a
        )
        cls.other_manager = user(
            "trq_other_manager", "他部经理", cls.manager_role, cls.dept_b
        )
        cls.outside = user(
            "trq_outside", "跨部门员工", cls.staff_role, cls.dept_b
        )
        cls.gm = user("trq_gm", "移交总经理", cls.gm_role, cls.dept_b)
        cls.super_user = user(
            "trq_super", "移交超管", cls.super_role, cls.dept_a
        )
        db.session.commit()

    @classmethod
    def _clean(cls):
        customer_ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(f"{NO}%")
            ).all()
        ]
        if customer_ids:
            CustomerTransferRequest.query.filter(
                CustomerTransferRequest.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(customer_ids)
            ).delete(synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like(f"{NO}%")).delete(
            synchronize_session=False
        )
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()
        self.customer = Customer(
            customer_no=NO + "MAIN",
            name="移交申请主客户",
            owner_id=self.owner.id,
            owner_name=self.owner.real_name,
            dept_id=self.dept_a.id,
            pool_status=pool_rules.PRIVATE,
            stage="意向",
            region="上海市",
            region_code="310000",
            tax_no="TRQ-TAX-MAIN",
        )
        db.session.add(self.customer)
        db.session.flush()
        db.session.add(CustomerCoOwner(
            customer_id=self.customer.id,
            user_id=self.coowner.id,
            status="active",
            added_by=self.manager.id,
        ))
        db.session.commit()

    def _fresh_customer(self):
        db.session.expire_all()
        return db.session.get(Customer, self.customer.id)

    def _request(self):
        db.session.expire_all()
        return (
            CustomerTransferRequest.query
            .filter_by(customer_id=self.customer.id)
            .order_by(CustomerTransferRequest.id.desc())
            .first()
        )

    def _login(self, user):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def _apply(self):
        return svc.apply(
            self._fresh_customer(),
            db.session.get(User, self.target.id),
            "DEPT_ADJUST",
            "客户维护分工调整",
            db.session.get(User, self.owner.id),
        )

    # ---------------------------------------------------------------- tests

    def test_apply_and_duplicate_pending_rejected(self):
        with self.assertRaises(svc.TransferRequestError):
            svc.apply(
                self._fresh_customer(),
                db.session.get(User, self.target.id),
                "FREE_TEXT",
                "非法原因",
                db.session.get(User, self.owner.id),
            )
        self.assertEqual(CustomerTransferRequest.query.count(), 0)

        row = self._apply()
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.applicant_id, self.owner.id)
        self.assertEqual(row.from_user_id, self.owner.id)
        self.assertEqual(row.to_user_id, self.target.id)
        self.assertEqual(self._fresh_customer().owner_id, self.owner.id)
        self.assertEqual(
            CustomerTransfer.query.filter_by(
                customer_id=self.customer.id
            ).count(),
            0,
        )
        self.assertIsNotNone(
            OpLog.query.filter_by(
                action="申请移交客户", object_id=NO + "MAIN"
            ).first()
        )

        with self.assertRaises(svc.TransferRequestError):
            self._apply()
        self.assertEqual(
            CustomerTransferRequest.query.filter_by(
                customer_id=self.customer.id, status="pending"
            ).count(),
            1,
        )

    def test_withdraw_only_applicant_and_pending(self):
        row = self._apply()
        self.assertEqual(
            self._login(self.manager).post(
                f"/crm/transfer-requests/{row.id}/withdraw"
            ).status_code,
            403,
        )
        self.assertEqual(self._request().status, "pending")

        response = self._login(self.owner).post(
            f"/crm/transfer-requests/{row.id}/withdraw"
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._request().status, "cancelled")
        self.assertEqual(self._fresh_customer().owner_id, self.owner.id)

    def test_manager_approve_updates_owner_and_writes_transfer_history(self):
        row = self._apply()
        response = self._login(self.manager).post(
            f"/crm/transfer-requests/{row.id}/decide",
            data={"decision": "approve", "decision_note": "同意调整"},
        )
        self.assertEqual(response.status_code, 302)

        request = self._request()
        customer = self._fresh_customer()
        self.assertEqual(request.status, "approved")
        self.assertEqual(request.decided_by_id, self.manager.id)
        self.assertIsNotNone(request.decided_at)
        self.assertEqual(request.decision_note, "同意调整")
        self.assertEqual(customer.owner_id, self.target.id)
        self.assertEqual(customer.owner_name, self.target.real_name)
        self.assertEqual(customer.dept_id, self.dept_a.id)

        history = CustomerTransfer.query.filter_by(
            customer_id=self.customer.id, action="transfer"
        ).one()
        self.assertEqual(history.from_user_id, self.owner.id)
        self.assertEqual(history.to_user_id, self.target.id)
        self.assertEqual(history.operator_id, self.manager.id)
        self.assertEqual(history.reason, "DEPT_ADJUST")
        self.assertEqual(history.source, "transfer_request")

        repeated = self._login(self.manager).post(
            f"/crm/transfer-requests/{row.id}/decide",
            data={"decision": "approve"},
        )
        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(self._request().status, "approved")
        self.assertEqual(self._fresh_customer().owner_id, self.target.id)

    def test_manager_reject_requires_note_and_keeps_owner(self):
        row = self._apply()
        client = self._login(self.manager)
        empty = client.post(
            f"/crm/transfer-requests/{row.id}/decide",
            data={"decision": "reject", "decision_note": ""},
        )
        self.assertEqual(empty.status_code, 302)
        self.assertEqual(self._request().status, "pending")
        self.assertEqual(self._fresh_customer().owner_id, self.owner.id)

        rejected = client.post(
            f"/crm/transfer-requests/{row.id}/decide",
            data={"decision": "reject", "decision_note": "暂不调整"},
        )
        self.assertEqual(rejected.status_code, 302)
        request = self._request()
        self.assertEqual(request.status, "rejected")
        self.assertEqual(request.decision_note, "暂不调整")
        self.assertEqual(self._fresh_customer().owner_id, self.owner.id)
        self.assertEqual(
            CustomerTransfer.query.filter_by(
                customer_id=self.customer.id
            ).count(),
            0,
        )

    def test_apply_and_decide_authorization_is_server_enforced(self):
        self.assertEqual(
            self._login(self.coowner).post(
                f"/customers/{self.customer.id}/transfer-request",
                data={
                    "to_user_id": str(self.target.id),
                    "reason": "DEPT_ADJUST",
                    "note": "协办越权",
                },
            ).status_code,
            403,
        )
        self.assertEqual(CustomerTransferRequest.query.count(), 0)

        with self.assertRaises(svc.TransferRequestError):
            svc.apply(
                self._fresh_customer(),
                db.session.get(User, self.outside.id),
                "DEPT_ADJUST",
                "跨部门接收",
                db.session.get(User, self.owner.id),
            )

        row = self._apply()
        self.assertEqual(
            self._login(self.other_manager).post(
                f"/crm/transfer-requests/{row.id}/decide",
                data={"decision": "approve"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self._login(self.owner).post(
                f"/crm/transfer-requests/{row.id}/decide",
                data={"decision": "approve"},
            ).status_code,
            403,
        )
        self.assertEqual(self._request().status, "pending")

    def test_workbench_counts_pending_transfer_and_manager_list_links_to_customer(self):
        row = self._apply()
        manager_body = self._login(self.manager).get(
            "/workbench?tab=approvals"
        ).get_data(as_text=True)
        self.assertIn('id="wb-card-approvals" data-count="1"', manager_body)

        listing = self._login(self.manager).get("/crm/transfer-requests")
        self.assertEqual(listing.status_code, 200)
        body = listing.get_data(as_text=True)
        self.assertIn(self.customer.name, body)
        self.assertIn(self.owner.real_name, body)
        self.assertIn(self.target.real_name, body)
        self.assertIn(f'href="/customers/{self.customer.id}"', body)
        self.assertIn(f'id="transfer-request-{row.id}"', body)
        self.assertIn(
            f'action="/crm/transfer-requests/{row.id}/decide"', body
        )

    def test_customer_360_switches_apply_to_withdraw_and_keeps_manager_direct_transfer(self):
        cid = self.customer.id
        owner_body = self._login(self.owner).get(
            f"/customers/{cid}"
        ).get_data(as_text=True)
        self.assertIn("申请移交", owner_body)
        self.assertIn('data-dialog-open="transferRequestDialog"', owner_body)
        self.assertIn(f'action="/customers/{cid}/transfer-request"', owner_body)
        self.assertNotIn(f'href="/crm/customers/{cid}/transfer"', owner_body)

        manager_body = self._login(self.manager).get(
            f"/customers/{cid}"
        ).get_data(as_text=True)
        self.assertIn(f'href="/crm/customers/{cid}/transfer"', manager_body)

        row = self._apply()
        pending_body = self._login(self.owner).get(
            f"/customers/{cid}"
        ).get_data(as_text=True)
        self.assertIn("撤回移交申请", pending_body)
        self.assertIn("移交申请待审批", pending_body)
        self.assertIn(
            f'action="/crm/transfer-requests/{row.id}/withdraw"', pending_body
        )
        self.assertNotIn(
            f'data-dialog-open="transferRequestDialog"', pending_body
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
