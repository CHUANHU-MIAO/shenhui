"""批量移交五步向导专项测试。"""
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402


setup_env("runtime_d7_bulk")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from flask import g  # noqa: E402

from app import create_app, init_db  # noqa: E402
from config import (  # noqa: E402
    DEPT_MANAGER,
    GENERAL_MANAGER,
    STAFF,
    SUPER_ADMIN,
)
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer,
    CustomerCoOwner,
    CustomerTransfer,
    Dept,
    NotificationLog,
    OpLog,
    Permission,
    Role,
    User,
    USER_STATUS_ACTIVE,
    set_setting,
)


NO = "D7BULK-"


class BulkTransferTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        init_db()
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
    def _dept(cls, name, sort):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=sort, dept_type="sales")
            db.session.add(row)
            db.session.flush()
        return row

    @classmethod
    def _user(cls, username, real_name, role, dept):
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

    @classmethod
    def _seed(cls):
        set_setting("crm_sales_depts", "")
        staff_role = cls._role(STAFF)
        manager_role = cls._role(DEPT_MANAGER)
        gm_role = cls._role(GENERAL_MANAGER)
        super_role = cls._role(SUPER_ADMIN)
        cls.dept_a = cls._dept("D7批量销售一部", 181)
        cls.dept_b = cls._dept("D7批量销售二部", 182)

        for dept in (cls.dept_a, cls.dept_b):
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action
                ).first()
                if row is None:
                    db.session.add(Permission(
                        dept_id=dept.id,
                        module="customer",
                        action=action,
                        allowed=True,
                    ))
                else:
                    row.allowed = True

        cls.staff_a = cls._user(
            "d7bulk_staff_a", "批量一部员工", staff_role, cls.dept_a
        )
        cls.receiver_a = cls._user(
            "d7bulk_receiver_a", "批量一部接收人", staff_role, cls.dept_a
        )
        cls.manager_a = cls._user(
            "d7bulk_manager_a", "批量一部经理", manager_role, cls.dept_a
        )
        cls.staff_b = cls._user(
            "d7bulk_staff_b", "批量二部员工", staff_role, cls.dept_b
        )
        cls.receiver_b = cls._user(
            "d7bulk_receiver_b", "批量二部接收人", staff_role, cls.dept_b
        )
        cls.gm = cls._user(
            "d7bulk_gm", "批量总经理", gm_role, cls.dept_a
        )
        cls.super_user = cls._user(
            "d7bulk_super", "批量超管", super_role, cls.dept_a
        )
        db.session.commit()
        cls._sequence = 0

    @classmethod
    def _clean(cls):
        customers = Customer.query.filter(
            Customer.customer_no.like(NO + "%")
        ).all()
        customer_ids = [row.id for row in customers]
        customer_nos = [row.customer_no for row in customers]
        if customer_ids:
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(customer_ids)
            ).delete(synchronize_session=False)
        if customer_nos:
            NotificationLog.query.filter(
                NotificationLog.object_id.in_(customer_nos)
            ).delete(synchronize_session=False)
            OpLog.query.filter(
                OpLog.object_id.in_(customer_nos)
            ).delete(synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()
        g.pop("_login_user", None)

    def tearDown(self):
        db.session.rollback()

    def customer(
        self,
        label,
        *,
        owner=None,
        dept=None,
        pool_status=pool_rules.PRIVATE,
        claim_status=pool_rules.CLAIM_STATUS_NONE,
    ):
        type(self)._sequence += 1
        owner = owner if owner is not None else self.staff_a
        if pool_status != pool_rules.PRIVATE:
            owner = None
            dept = None
        dept = dept if dept is not None else (
            owner.dept if owner is not None else None
        )
        name = f"{NO}{label}-{self._sequence}"
        row = Customer(
            customer_no=name,
            name=name,
            std_name=name,
            owner_id=owner.id if owner else None,
            owner_name=owner.real_name if owner else None,
            dept_id=dept.id if dept else None,
            pool_status=pool_status,
            claim_status=claim_status,
            stage="意向",
        )
        db.session.add(row)
        db.session.commit()
        return row

    def add_coowner(self, customer, user):
        db.session.add(CustomerCoOwner(
            customer_id=customer.id,
            user_id=user.id,
            status="active",
        ))
        db.session.commit()

    def login(self, user):
        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def execute_payload(self, customers, target, **overrides):
        payload = {
            "action": "execute",
            "ids": ",".join(str(row.id) for row in customers),
            "to_user_id": str(target.id),
            "reason": "WORKLOAD",
            "note": "批量移交专项测试",
            "confirm": "1",
        }
        payload.update(overrides)
        return payload

    def test_employee_is_forbidden(self):
        customer = self.customer("员工403")
        client = self.login(self.staff_a)
        response = client.get(
            "/crm/transfer/batch",
            query_string={"ids": str(customer.id)},
        )
        self.assertEqual(response.status_code, 403)

    def test_manager_transfers_within_department(self):
        customer = self.customer("同部门成功")
        client = self.login(self.manager_a)
        response = client.post(
            "/crm/transfer/batch",
            data=self.execute_payload(
                [customer], self.receiver_a
            ),
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("逐条移交结果", body)
        self.assertIn("成功 1", body)

        fresh = db.session.get(Customer, customer.id)
        self.assertEqual(fresh.owner_id, self.receiver_a.id)
        self.assertEqual(fresh.dept_id, self.dept_a.id)
        transfer = CustomerTransfer.query.filter_by(
            customer_id=customer.id,
            action="transfer",
        ).one()
        self.assertEqual(transfer.from_user_id, self.staff_a.id)
        self.assertEqual(transfer.to_user_id, self.receiver_a.id)
        self.assertEqual(transfer.reason, "WORKLOAD")

    def test_manager_cross_department_target_fails(self):
        customer = self.customer("跨部门失败")
        client = self.login(self.manager_a)
        response = client.post(
            "/crm/transfer/batch",
            data=self.execute_payload([customer], self.receiver_b),
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("跨部门", body)
        self.assertIn("失败 1", body)

        fresh = db.session.get(Customer, customer.id)
        self.assertEqual(fresh.owner_id, self.staff_a.id)
        self.assertIsNone(CustomerTransfer.query.filter_by(
            customer_id=customer.id
        ).first())

    def test_preview_reports_all_conflict_types(self):
        normal = self.customer("预览可移交")
        coowner_conflict = self.customer("预览协办")
        self.add_coowner(coowner_conflict, self.manager_a)
        pending = self.customer(
            "预览审批中",
            claim_status=pool_rules.CLAIM_STATUS_PENDING,
        )
        public = self.customer(
            "预览非私有",
            pool_status=pool_rules.PUBLIC,
        )
        other_dept = self.customer(
            "预览越权",
            owner=self.staff_b,
            dept=self.dept_b,
        )
        locked = self.customer(
            "预览锁定",
            pool_status=pool_rules.LOCKED,
        )

        manager_client = self.login(self.manager_a)
        response = manager_client.get(
            "/crm/transfer/batch",
            query_string=[
                ("ids", ",".join(str(row.id) for row in (
                    normal, coowner_conflict, pending, public, other_dept
                ))),
                ("to_user_id", str(self.receiver_a.id)),
            ],
        )
        body = response.get_data(as_text=True)
        self.assertIn("协办：", body)
        self.assertIn("审批中：", body)
        self.assertIn("非私有：", body)
        self.assertIn("越权：", body)

        gm_client = self.login(self.gm)
        response = gm_client.get(
            "/crm/transfer/batch",
            query_string=[
                ("ids", ",".join(str(row.id) for row in (
                    normal, locked
                ))),
                ("to_user_id", str(self.receiver_a.id)),
            ],
        )
        self.assertIn("锁定：", response.get_data(as_text=True))

        response = gm_client.get(
            "/crm/transfer/batch",
            query_string=[
                ("ids", str(normal.id)),
                ("to_user_id", str(self.staff_a.id)),
            ],
        )
        self.assertIn("原负责人相同", response.get_data(as_text=True))

    def test_partial_failure_list_does_not_block_success(self):
        transferable = self.customer("部分成功")
        blocked = self.customer(
            "部分失败",
            pool_status=pool_rules.PUBLIC,
        )
        client = self.login(self.manager_a)
        response = client.post(
            "/crm/transfer/batch",
            data=self.execute_payload(
                [transferable, blocked], self.receiver_a
            ),
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("成功 1", body)
        self.assertIn("失败 1", body)
        self.assertIn("非私有：只有私有客户可以移交", body)

        self.assertEqual(
            db.session.get(Customer, transferable.id).owner_id,
            self.receiver_a.id,
        )
        self.assertIsNone(db.session.get(Customer, blocked.id).owner_id)

    def test_missing_reason_is_rejected_without_changes(self):
        customer = self.customer("无原因")
        client = self.login(self.manager_a)
        response = client.post(
            "/crm/transfer/batch",
            data=self.execute_payload(
                [customer],
                self.receiver_a,
                reason="",
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "请选择字典内的移交原因",
            response.get_data(as_text=True),
        )
        fresh = db.session.get(Customer, customer.id)
        self.assertEqual(fresh.owner_id, self.staff_a.id)
        self.assertIsNone(CustomerTransfer.query.filter_by(
            customer_id=customer.id
        ).first())

    def test_result_page_lists_each_customer(self):
        first = self.customer("结果页一")
        second = self.customer("结果页二")
        client = self.login(self.manager_a)
        response = client.post(
            "/crm/transfer/batch",
            data=self.execute_payload(
                [first, second], self.receiver_a
            ),
        )
        body = response.get_data(as_text=True)
        self.assertIn('data-initial-step="5"', body)
        self.assertIn(first.customer_no, body)
        self.assertIn(second.customer_no, body)
        self.assertIn("成功 2", body)


if __name__ == "__main__":
    unittest.main()
