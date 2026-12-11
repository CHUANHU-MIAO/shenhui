"""认领 SLA、超时退回、认领/释放撤回与锁定原因服务层强制。"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d8_sla")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from jobs import claim_timeout_job  # noqa: E402
from models import (  # noqa: E402
    Customer, CustomerClaim, CustomerCoOwner, CustomerReleaseRequest,
    CustomerTransfer, Dept, NotificationLog, OpLog, Permission, Role, User,
    get_setting, set_setting,
)
from services import customer_release_service as release_service  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402

NO = "D8SLA-"


class ClaimReleaseSlaTest(unittest.TestCase):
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
            db.session.rollback()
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
        row.status = "启用"
        row.must_change_password = False
        db.session.flush()
        return row

    @classmethod
    def _seed(cls):
        set_setting("crm_sales_depts", "")
        set_setting("crm_claim_cooldown_days", "0")
        set_setting("crm_claim_sla_hours", "48")
        set_setting("notification_email_enabled", "0")

        staff_role = cls._role("员工")
        manager_role = cls._role("部门经理")
        gm_role = cls._role("总经理")
        cls.dept = cls._dept("D8认领SLA测试部", 980)
        cls.other_dept = cls._dept("D8认领SLA其他部", 981)
        for dept in (cls.dept, cls.other_dept):
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action
                ).first()
                if row is None:
                    db.session.add(Permission(
                        dept_id=dept.id, module="customer",
                        action=action, allowed=True,
                    ))
                else:
                    row.allowed = True

        cls.staff_a = cls._user(
            "d8sla_staff_a", "D8员工甲", staff_role, cls.dept)
        cls.staff_b = cls._user(
            "d8sla_staff_b", "D8员工乙", staff_role, cls.dept)
        cls.manager = cls._user(
            "d8sla_manager", "D8部门经理", manager_role, cls.dept)
        cls.other_manager = cls._user(
            "d8sla_other_manager", "D8其他经理", manager_role, cls.other_dept)
        cls.gm = cls._user(
            "d8sla_gm", "D8总经理", gm_role, cls.dept)

        # 设置页只允许超管；复用 init_db 生成的 admin。
        cls.admin = User.query.filter_by(username="admin").first()
        if cls.admin is not None:
            cls.admin.must_change_password = False
            cls.admin.status = "启用"
        db.session.commit()

    @classmethod
    def _clean(cls):
        rows = Customer.query.filter(
            Customer.customer_no.like(NO + "%")
        ).all()
        ids = [row.id for row in rows]
        nos = [row.customer_no for row in rows]
        if nos:
            NotificationLog.query.filter(
                NotificationLog.object_id.in_(nos)
            ).delete(synchronize_session=False)
            OpLog.query.filter(OpLog.object_id.in_(nos)).delete(
                synchronize_session=False)
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerReleaseRequest.query.filter(
                CustomerReleaseRequest.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()
        set_setting("crm_claim_sla_hours", "48")
        db.session.commit()

    def tearDown(self):
        db.session.rollback()

    def _login(self, user):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def _customer(self, suffix, name, *, status=pool_rules.PUBLIC,
                  owner=None):
        values = {
            "customer_no": NO + suffix,
            "name": name,
            "std_name": (NO + suffix).lower(),
            "stage": "线索",
            "pool_status": status,
        }
        if owner is not None:
            values.update(
                owner_id=owner.id,
                owner_name=owner.real_name,
                dept_id=owner.dept_id,
            )
        row = Customer(**values)
        db.session.add(row)
        db.session.commit()
        return row

    def _claim(self, customer, claimant):
        return flow.claim(
            db.session.get(Customer, customer.id),
            db.session.get(User, claimant.id),
            actor=db.session.get(User, claimant.id),
        reason="测试认领理由", followup_plan="测试跟进计划")

    def _age_claim(self, claim, hours):
        row = db.session.get(CustomerClaim, claim.id)
        row.submitted_at = datetime.now() - timedelta(hours=hours)
        db.session.commit()
        return row

    def _fresh_customer(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def _fresh_claim(self, cid):
        db.session.expire_all()
        return db.session.get(CustomerClaim, cid)

    # ---------------------------------------------------------------- SLA

    def test_sla_badge_and_settings_positive_integer(self):
        customer = self._customer("BADGE", "D8超时标红客户")
        claim = self._claim(customer, self.staff_a)
        self._age_claim(claim, 50)

        body = self._login(self.manager).get(
            "/crm/claims?tab=pending"
        ).get_data(as_text=True)
        self.assertIn("已超时", body)
        self.assertIn("退回超时申请", body)
        self.assertIn("claim-state rejected", body)

        if self.admin is None:
            self.skipTest("未找到 admin 账号，跳过设置页写入校验")
        admin_client = self._login(self.admin)
        admin_client.post("/settings/save", data={
            "section": "crm", "crm_claim_sla_hours": "abc",
        }, follow_redirects=True)
        self.assertNotEqual(get_setting("crm_claim_sla_hours", ""), "abc")
        admin_client.post("/settings/save", data={
            "section": "crm", "crm_claim_sla_hours": "24",
        }, follow_redirects=True)
        self.assertEqual(get_setting("crm_claim_sla_hours"), "24")
        self.assertEqual(flow.claim_sla_hours(), 24)

    def test_return_overdue_requires_reason_permission_and_clears_mirror(self):
        customer = self._customer("RETURN", "D8退回超时客户")
        claim = self._claim(customer, self.staff_a)
        self._age_claim(claim, 60)

        manager_client = self._login(self.manager)
        manager_client.post(
            f"/crm/claims/return-overdue/{claim.id}", data={"reason": ""}
        )
        self.assertEqual(self._fresh_claim(claim.id).status, "pending")
        self.assertEqual(
            self._fresh_customer(customer.id).claim_status,
            pool_rules.CLAIM_STATUS_PENDING,
        )

        self.assertEqual(
            self._login(self.other_manager).post(
                f"/crm/claims/return-overdue/{claim.id}",
                data={"reason": "越权退回"},
            ).status_code,
            403,
        )

        # 每次切换登录人后重新建立客户端：请求级用户缓存挂在应用上下文上，
        # 复用旧 client 会读到上一位请求用户。
        response = self._login(self.manager).post(
            f"/crm/claims/return-overdue/{claim.id}",
            data={"reason": "长期无人审批，退回重新申请"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._fresh_claim(claim.id).status, "cancelled")
        self.assertEqual(
            self._fresh_customer(customer.id).claim_status,
            pool_rules.CLAIM_STATUS_NONE,
        )
        self.assertIsNotNone(OpLog.query.filter_by(
            action="退回超时认领", object_id=customer.customer_no
        ).first())

    def test_return_non_overdue_is_rejected_by_service(self):
        customer = self._customer("FRESH", "D8未超时客户")
        claim = self._claim(customer, self.staff_a)
        with self.assertRaises(flow.TransferError):
            flow.return_overdue_claim(
                claim, actor=self.manager, reason="未超时不应退回"
            )
        self.assertEqual(self._fresh_claim(claim.id).status, "pending")

    # ------------------------------------------------------------- 撤回认领

    def test_withdraw_claim_only_self_and_restores_claimable(self):
        customer = self._customer("WITHDRAW", "D8撤回认领客户")
        claim = self._claim(customer, self.staff_a)

        self.assertEqual(
            self._login(self.staff_b).post(
                f"/crm/public/claims/{claim.id}/withdraw"
            ).status_code,
            403,
        )
        client = self._login(self.staff_a)
        self.assertIn(
            "撤回申请",
            client.get("/crm/public?tab=claimable").get_data(as_text=True),
        )
        self.assertEqual(
            client.post(f"/crm/public/claims/{claim.id}/withdraw").status_code,
            302,
        )
        self.assertEqual(self._fresh_claim(claim.id).status, "cancelled")
        self.assertEqual(
            self._fresh_customer(customer.id).claim_status,
            pool_rules.CLAIM_STATUS_NONE,
        )
        self.assertIsNotNone(OpLog.query.filter_by(
            action="撤回认领", object_id=customer.customer_no
        ).first())

    # ------------------------------------------------------------- 撤回释放

    def test_withdraw_release_application_only_applicant_and_hidden(self):
        customer = self._customer(
            "RELWITHDRAW", "D8撤回释放客户",
            status=pool_rules.PRIVATE, owner=self.staff_a,
        )
        request = release_service.apply(
            customer, self.staff_a, "CAPACITY", "暂时无法维护"
        )

        manager_body = self._login(self.manager).get(
            "/crm/release-requests?format=json"
        ).get_json()
        self.assertIn(request.id, {row["id"] for row in manager_body})

        applicant_client = self._login(self.staff_a)
        claims_body = applicant_client.get(
            "/crm/claims?tab=pending"
        ).get_data(as_text=True)
        self.assertIn("我的待审批释放申请", claims_body)
        self.assertIn("撤回申请", claims_body)

        self.assertEqual(
            self._login(self.staff_b).post(
                f"/crm/release-requests/{request.id}/withdraw"
            ).status_code,
            403,
        )
        self.assertEqual(
            self._login(self.staff_a).post(
                f"/crm/release-requests/{request.id}/withdraw"
            ).status_code,
            302,
        )
        fresh = db.session.get(CustomerReleaseRequest, request.id)
        db.session.refresh(fresh)
        self.assertEqual(fresh.status, "cancelled")
        self.assertIsNotNone(fresh.decided_at)
        owner_customer = self._fresh_customer(customer.id)
        self.assertEqual(owner_customer.pool_status, pool_rules.PRIVATE)
        self.assertEqual(owner_customer.owner_id, self.staff_a.id)
        self.assertIsNotNone(OpLog.query.filter_by(
            action="撤回释放申请", object_id=customer.customer_no
        ).first())

        after = self._login(self.manager).get(
            "/crm/release-requests?format=json"
        ).get_json()
        self.assertNotIn(request.id, {row["id"] for row in after})

    # ------------------------------------------------------------- 锁定原因

    def test_lock_service_rejects_empty_or_invalid_reason(self):
        customer = self._customer("LOCK", "D8锁定原因客户")

        with self.assertRaises(flow.TransferError):
            flow.lock(customer, actor=self.gm, reason="")
        self.assertEqual(
            self._fresh_customer(customer.id).pool_status, pool_rules.PUBLIC
        )
        with self.assertRaises(flow.TransferError):
            flow.lock(customer, actor=self.gm, reason="NOT_A_REASON")
        self.assertEqual(
            self._fresh_customer(customer.id).pool_status, pool_rules.PUBLIC
        )

        flow.lock(self._fresh_customer(customer.id), actor=self.gm, reason="RISK")
        self.assertEqual(
            self._fresh_customer(customer.id).pool_status, pool_rules.LOCKED
        )

        gm_body = self._login(self.gm).get(
            "/crm/public?tab=locked"
        ).get_data(as_text=True)
        self.assertIn("锁定后员工不可见", gm_body)
        self.assertIn("仅总经理/超管（GM）可解锁", gm_body)

    # ------------------------------------------------------------- 超时任务

    def test_timeout_job_only_expires_overdue_pending(self):
        set_setting("crm_claim_sla_hours", "2")
        db.session.commit()

        old_customer = self._customer("JOBOLD", "D8超时任务旧单")
        old_claim = self._claim(old_customer, self.staff_a)
        self._age_claim(old_claim, 3)

        fresh_customer = self._customer("JOBNEW", "D8超时任务新单")
        new_claim = self._claim(fresh_customer, self.staff_a)
        self._age_claim(new_claim, 1)

        stats = claim_timeout_job.run(now=datetime.now())
        self.assertEqual(stats["sla_hours"], 2)
        self.assertEqual(stats["expired"], 1)

        self.assertEqual(self._fresh_claim(old_claim.id).status, "expired")
        self.assertEqual(
            self._fresh_customer(old_customer.id).claim_status,
            pool_rules.CLAIM_STATUS_NONE,
        )
        self.assertEqual(self._fresh_claim(new_claim.id).status, "pending")
        self.assertEqual(
            self._fresh_customer(fresh_customer.id).claim_status,
            pool_rules.CLAIM_STATUS_PENDING,
        )
        self.assertIsNotNone(OpLog.query.filter_by(
            action="认领超时失效", object_id=old_customer.customer_no
        ).first())
        self.assertIsNone(OpLog.query.filter_by(
            action="认领超时失效", object_id=fresh_customer.customer_no
        ).first())


if __name__ == "__main__":
    unittest.main(verbosity=2)
