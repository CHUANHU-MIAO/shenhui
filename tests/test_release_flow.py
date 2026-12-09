"""V1.3 客户释放申请、审批与直接释放专项测试。"""
import os
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402


setup_env("runtime_d4_release")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app  # noqa: E402
from config import (  # noqa: E402
    DEPT_MANAGER,
    GENERAL_MANAGER,
    STAFF,
    SUPER_ADMIN,
)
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
from services import customer_transfer_service as flow  # noqa: E402


NO = "D4REL-"


class ReleaseFlowTest(unittest.TestCase):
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
    def _dept(cls, name, sort):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=sort)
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
        staff_role = cls._role(STAFF)
        manager_role = cls._role(DEPT_MANAGER)
        gm_role = cls._role(GENERAL_MANAGER)
        super_role = cls._role(SUPER_ADMIN)
        cls.dept_a = cls._dept("D4释放销售一部", 104)
        cls.dept_b = cls._dept("D4释放销售二部", 105)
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
        cls.owner = cls._user(
            "d4rel_owner", "D4释放主负责人", staff_role, cls.dept_a
        )
        cls.other_staff = cls._user(
            "d4rel_other", "D4释放其他员工", staff_role, cls.dept_a
        )
        cls.staff_b = cls._user(
            "d4rel_staff_b", "D4释放二部员工", staff_role, cls.dept_b
        )
        cls.manager_a = cls._user(
            "d4rel_manager_a", "D4一部经理", manager_role, cls.dept_a
        )
        cls.manager_b = cls._user(
            "d4rel_manager_b", "D4二部经理", manager_role, cls.dept_b
        )
        cls.gm = cls._user(
            "d4rel_gm", "D4总经理", gm_role, cls.dept_a
        )
        cls.super_user = cls._user(
            "d4rel_super", "D4超管", super_role, cls.dept_a
        )
        db.session.commit()

    @classmethod
    def _clean(cls):
        ids = [
            row.id
            for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        if ids:
            CustomerReleaseRequest.query.filter(
                CustomerReleaseRequest.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False
            )
        user_ids = [
            row.id
            for row in User.query.filter(
                User.username.like("d4rel_%")
            ).all()
        ]
        if user_ids:
            NotificationLog.query.filter(
                NotificationLog.user_id.in_(user_ids)
            ).delete(synchronize_session=False)
        NotificationLog.query.filter(
            NotificationLog.object_id.like(NO + "%")
        ).delete(synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()

    def tearDown(self):
        db.session.rollback()

    def customer(self, suffix, name, owner=None, dept=None):
        owner = owner or self.owner
        dept = dept or owner.dept
        row = Customer(
            customer_no=NO + suffix,
            name=name,
            std_name=name,
            owner_id=owner.id,
            owner_name=owner.real_name,
            dept_id=dept.id,
            pool_status=pool_rules.PRIVATE,
            stage="线索",
        )
        db.session.add(row)
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        _ = fresh.owner  # 预加载关系，避免 release 后懒加载触发过早 autoflush。
        return fresh

    def decide(self, request, approved, actor, **kwargs):
        """审批前预加载客户 owner，避免测试会话 autoflush 时序干扰。"""
        customer = db.session.get(Customer, request.customer_id)
        _ = customer.owner
        return release_service.decide(request, approved, actor, **kwargs)

    def fresh_customer(self, customer_id):
        db.session.expire_all()
        return db.session.get(Customer, customer_id)

    def fresh_request(self, request_id):
        db.session.expire_all()
        return db.session.get(CustomerReleaseRequest, request_id)

    def event_rows(self, event, customer_no):
        return (
            NotificationLog.query
            .filter_by(event=event, object_type="customer", object_id=customer_no)
            .order_by(NotificationLog.id)
            .all()
        )

    def login(self, username):
        from flask import g

        user = User.query.filter_by(username=username).one()
        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def test_apply_creates_pending_and_notifies_manager_without_release(self):
        customer = self.customer("A001", "D4释放申请客户")
        request = release_service.apply(
            customer, self.owner, "CAPACITY", "近期无法持续维护"
        )

        fresh = self.fresh_customer(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(fresh.owner_id, self.owner.id)
        pending = CustomerReleaseRequest.query.filter_by(
            customer_id=customer.id, status="pending"
        ).all()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].id, request.id)
        self.assertIsNone(pending[0].decided_at)

        rows = self.event_rows(
            release_service.EVENT_RELEASE_APPLIED, customer.customer_no
        )
        self.assertEqual({row.user_id for row in rows}, {self.manager_a.id})
        self.assertEqual({row.channel for row in rows}, {"inapp"},
                         "一期邮件默认关闭，只发站内待办")

    def test_manager_approval_releases_customer_and_notifies_applicant(self):
        customer = self.customer("A002", "D4释放审批通过客户")
        request = release_service.apply(
            customer, self.owner, "LONG_NO_DEAL", "长期无成交"
        )
        self.decide(
            request, True, self.manager_a, opinion="同意释放"
        )

        fresh = self.fresh_customer(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertIsNone(fresh.owner_id)
        self.assertIsNone(fresh.dept_id)
        self.assertEqual(fresh.release_reason, "LONG_NO_DEAL")
        self.assertEqual(
            CustomerTransfer.query.filter_by(
                customer_id=customer.id, action=flow.ACTION_RELEASE
            ).count(),
            1,
        )

        decided = self.fresh_request(request.id)
        self.assertEqual(decided.status, "approved")
        self.assertEqual(decided.approver_id, self.manager_a.id)
        self.assertEqual(decided.opinion, "同意释放")
        self.assertIsNotNone(decided.decided_at)
        approved_rows = self.event_rows(
            release_service.EVENT_RELEASE_APPROVED, customer.customer_no
        )
        self.assertEqual(
            {row.user_id for row in approved_rows}, {self.owner.id}
        )

    def test_manager_rejection_keeps_customer_and_preserves_reason_and_opinion(self):
        customer = self.customer("A003", "D4释放驳回客户")
        request = release_service.apply(
            customer, self.owner, "PRICE", "价格无法匹配"
        )
        self.decide(
            request, False, self.manager_a, opinion="仍需继续跟进"
        )

        fresh = self.fresh_customer(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(fresh.owner_id, self.owner.id)
        self.assertEqual(fresh.dept_id, self.dept_a.id)
        self.assertEqual(fresh.release_reason, None)

        decided = self.fresh_request(request.id)
        self.assertEqual(decided.status, "rejected")
        self.assertEqual(decided.reason_code, "PRICE")
        self.assertEqual(decided.opinion, "仍需继续跟进")
        self.assertEqual(decided.approver_id, self.manager_a.id)
        rejected_rows = self.event_rows(
            release_service.EVENT_RELEASE_REJECTED, customer.customer_no
        )
        self.assertEqual(
            {row.user_id for row in rejected_rows}, {self.owner.id}
        )

    def test_release_without_preloaded_owner_satisfies_check(self):
        """0015 CHECK：release 不得在 autoflush 时写出 public+dept（不预加载 owner）。"""
        name = "D4未预加载释放客户"
        row = Customer(
            customer_no=NO + "NOPRE001", name=name, std_name=name,
            owner_id=self.owner.id, owner_name=self.owner.real_name,
            dept_id=self.dept_a.id, pool_status=pool_rules.PRIVATE, stage="线索",
        )
        db.session.add(row)
        db.session.commit()
        cid = row.id
        db.session.expire_all()
        customer = db.session.get(Customer, cid)  # 故意不访问 customer.owner
        flow.release(customer, actor=self.manager_a, reason="CAPACITY",
                     note="未预加载 owner")
        fresh = self.fresh_customer(cid)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertIsNone(fresh.dept_id)
        self.assertIsNone(fresh.owner_id)

    def test_direct_release_permission_matrix_and_http_403(self):
        own_dept = self.customer("A004", "D4经理直放本部门")
        release_service.direct_release(
            own_dept, self.manager_a, "CAPACITY", "本部门直接释放"
        )
        self.assertEqual(
            self.fresh_customer(own_dept.id).pool_status, pool_rules.PUBLIC
        )

        cross_dept = self.customer("A005", "D4经理跨部门拒绝")
        with self.assertRaises(release_service.ReleaseError) as cross_exc:
            release_service.direct_release(
                cross_dept, self.manager_b, "CAPACITY"
            )
        self.assertTrue(cross_exc.exception.permission)
        self.assertEqual(
            self.fresh_customer(cross_dept.id).pool_status, pool_rules.PRIVATE
        )

        staff_customer = self.customer("A006", "D4员工直接释放拒绝")
        with self.assertRaises(release_service.ReleaseError) as staff_exc:
            release_service.direct_release(
                staff_customer, self.owner, "CAPACITY"
            )
        self.assertTrue(staff_exc.exception.permission)

        cross_resp = self.login("d4rel_manager_b").post(
            f"/crm/customers/{cross_dept.id}/release",
            data={"reason": "CAPACITY"},
        )
        staff_resp = self.login("d4rel_owner").post(
            f"/crm/customers/{staff_customer.id}/release",
            data={"reason": "CAPACITY"},
        )
        self.assertEqual(cross_resp.status_code, 403)
        self.assertEqual(staff_resp.status_code, 403)
        self.assertEqual(
            self.fresh_customer(cross_dept.id).pool_status, pool_rules.PRIVATE
        )
        self.assertEqual(
            self.fresh_customer(staff_customer.id).pool_status,
            pool_rules.PRIVATE,
        )

    def test_duplicate_pending_non_owner_and_cross_dept_approval_are_rejected(self):
        customer = self.customer("A007", "D4释放重复与越权")
        request = release_service.apply(customer, self.owner, "CAPACITY")
        with self.assertRaises(release_service.ReleaseError):
            release_service.apply(customer, self.owner, "CAPACITY")

        other_customer = self.customer(
            "A008", "D4释放非负责人申请", owner=self.other_staff
        )
        with self.assertRaises(release_service.ReleaseError) as owner_exc:
            release_service.apply(other_customer, self.owner, "CAPACITY")
        self.assertTrue(owner_exc.exception.permission)

        with self.assertRaises(release_service.ReleaseError) as approve_exc:
            self.decide(request, True, self.manager_b)
        self.assertTrue(approve_exc.exception.permission)
        self.assertEqual(self.fresh_request(request.id).status, "pending")
        self.assertEqual(
            self.fresh_customer(customer.id).pool_status, pool_rules.PRIVATE
        )

    def test_gm_and_super_can_release_or_approve_across_departments(self):
        gm_direct = self.customer(
            "A010", "D4释放GM跨部门直放", owner=self.staff_b
        )
        release_service.direct_release(
            gm_direct, self.gm, "CAPACITY", "GM 跨部门直接释放"
        )
        self.assertEqual(
            self.fresh_customer(gm_direct.id).pool_status, pool_rules.PUBLIC
        )

        super_direct = self.customer(
            "A011", "D4释放超管跨部门直放", owner=self.staff_b
        )
        release_service.direct_release(
            super_direct, self.super_user, "CAPACITY", "超管直接释放"
        )
        self.assertEqual(
            self.fresh_customer(super_direct.id).pool_status,
            pool_rules.PUBLIC,
        )

        gm_approve = self.customer(
            "A012", "D4释放GM跨部门审批", owner=self.staff_b
        )
        gm_request = release_service.apply(
            gm_approve, self.staff_b, "CAPACITY"
        )
        self.decide(gm_request, True, self.gm)
        self.assertEqual(
            self.fresh_customer(gm_approve.id).pool_status, pool_rules.PUBLIC
        )

        super_approve = self.customer(
            "A013", "D4释放超管跨部门审批", owner=self.staff_b
        )
        super_request = release_service.apply(
            super_approve, self.staff_b, "CAPACITY"
        )
        self.decide(super_request, True, self.super_user)
        self.assertEqual(
            self.fresh_customer(super_approve.id).pool_status,
            pool_rules.PUBLIC,
        )

    def test_http_apply_list_scope_and_decide(self):
        customer = self.customer("A009", "D4释放HTTP审批")
        owner_client = self.login("d4rel_owner")
        apply_resp = owner_client.post(
            f"/crm/customers/{customer.id}/release/apply",
            data={"reason": "CAPACITY", "note": "HTTP 提交"},
        )
        self.assertEqual(apply_resp.status_code, 302)
        request = CustomerReleaseRequest.query.filter_by(
            customer_id=customer.id, status="pending"
        ).one()

        manager_body = self.login("d4rel_manager_a").get(
            "/crm/release-requests?format=json"
        ).get_json()
        manager_ids = {row["id"] for row in manager_body}
        self.assertIn(request.id, manager_ids)

        other_body = self.login("d4rel_manager_b").get(
            "/crm/release-requests?format=json"
        ).get_json()
        self.assertNotIn(request.id, {row["id"] for row in other_body})

        self.assertEqual(
            self.login("d4rel_owner").get(
                "/crm/release-requests"
            ).status_code,
            403,
        )

        decide_resp = self.login("d4rel_manager_a").post(
            f"/crm/release-requests/{request.id}/decide",
            data={"decision": "approve", "opinion": "HTTP 审批通过"},
        )
        self.assertEqual(decide_resp.status_code, 302)
        self.assertEqual(
            self.fresh_customer(customer.id).pool_status, pool_rules.PUBLIC
        )
        self.assertEqual(self.fresh_request(request.id).status, "approved")


if __name__ == "__main__":
    unittest.main(verbosity=2)
