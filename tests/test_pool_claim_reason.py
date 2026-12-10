"""V1.3 public-pool claim reason, release metadata, and R2-10 cooldown."""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d10_pool")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer,
    CustomerClaim,
    CustomerContact,
    CustomerCoOwner,
    CustomerTransfer,
    Dept,
    NotificationLog,
    OpLog,
    Permission,
    Role,
    User,
    get_setting,
    set_setting,
)
from services import customer_transfer_service as flow  # noqa: E402

NO = "D10-"
REASON = "客户业务方向与公司产品匹配"
PLAN = "本周电话确认需求，下周安排拜访"


class PoolClaimReasonTest(unittest.TestCase):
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
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _seed(cls):
        cls.sales_dept = Dept.query.filter_by(name="D10公共池测试部").first()
        if cls.sales_dept is None:
            cls.sales_dept = Dept(
                name="D10公共池测试部", sort=980, dept_type="sales"
            )
            db.session.add(cls.sales_dept)
            db.session.flush()

        def role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.flush()
            return row

        staff_role = role("D10测试员工")
        manager_role = role("部门经理")
        gm_role = role("总经理")
        super_role = role(SUPER_ADMIN)
        for action in ("view", "edit"):
            if Permission.query.filter_by(
                dept_id=cls.sales_dept.id,
                module="customer",
                action=action,
            ).first() is None:
                db.session.add(Permission(
                    dept_id=cls.sales_dept.id,
                    module="customer",
                    action=action,
                    allowed=True,
                ))

        def user(username, real_name, role_row, manager=False, gm=False):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(
                    username=username,
                    real_name=real_name,
                    password_hash="x",
                    must_change_password=False,
                )
                db.session.add(row)
            row.real_name = real_name
            row.role_id = role_row.id
            row.dept_id = cls.sales_dept.id
            row.status = "启用"
            row.is_dept_manager = manager
            row.is_general_manager = gm
            return row

        cls.staff_a = user("d10_staff_a", "D10员工甲", staff_role)
        cls.staff_b = user("d10_staff_b", "D10员工乙", staff_role)
        cls.manager = user(
            "d10_manager", "D10部门经理", manager_role, manager=True
        )
        cls.gm = user("d10_gm", "D10总经理", gm_role, gm=True)
        cls.super_user = user(
            "d10_super", "D10超级管理员", super_role
        )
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
            OpLog.query.filter(
                OpLog.object_id.in_(nos)
            ).delete(synchronize_session=False)
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerContact.query.filter(
                CustomerContact.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False
            )

    def setUp(self):
        db.session.rollback()
        self._clean()
        set_setting("crm_sales_depts", "")
        set_setting("crm_claim_cooldown_days", "0")
        set_setting("crm_claim_release_cooldown_days", "30")
        db.session.commit()

    def _login(self, user):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def _customer(self, suffix, *, owner=None, reason=None, **values):
        pool_status = (
            pool_rules.PRIVATE if owner is not None else pool_rules.PUBLIC
        )
        row = Customer(
            customer_no=NO + suffix,
            name=values.pop("name", "D10客户" + suffix),
            pool_status=values.pop("pool_status", pool_status),
            owner_id=owner.id if owner else None,
            owner_name=owner.real_name if owner else None,
            dept_id=owner.dept_id if owner else None,
            release_reason=reason,
            **values,
        )
        db.session.add(row)
        db.session.commit()
        return row

    def _claim(self, customer, claimant, reason=REASON, plan=PLAN):
        return flow.claim(
            db.session.get(Customer, customer.id),
            db.session.get(User, claimant.id),
            actor=db.session.get(User, claimant.id),
            reason=reason,
            followup_plan=plan,
        )

    def _release(self, customer, *, actor=None, reason="LONG_NO_DEAL"):
        fresh = db.session.get(Customer, customer.id)
        _ = fresh.owner
        return flow.release(
            fresh,
            actor=actor or db.session.get(User, self.gm.id),
            reason=reason,
        )

    def test_reason_and_plan_are_required_persisted_and_rendered(self):
        customer = self._customer("CLAIM", name="D10认领说明客户")
        with self.assertRaises(flow.TransferError):
            self._claim(customer, self.staff_a, reason="太短")
        with self.assertRaises(flow.TransferError):
            self._claim(customer, self.staff_a, plan="短")
        db.session.expire_all()
        self.assertFalse(CustomerClaim.query.filter_by(
            customer_id=customer.id
        ).first())

        claim = self._claim(customer, self.staff_a)
        fresh = db.session.get(CustomerClaim, claim.id)
        self.assertEqual(fresh.reason, REASON)
        self.assertEqual(fresh.followup_plan, PLAN)

        body = self._login(self.manager).get(
            "/crm/claims?tab=pending"
        ).get_data(as_text=True)
        self.assertIn(REASON, body)
        self.assertIn(PLAN, body)
        self.assertIn("认领理由", body)
        self.assertIn("预计跟进计划", body)

    def test_pool_metadata_columns_precise_filters_and_masking(self):
        released = datetime(2026, 12, 1, 9, 30)
        match = self._customer(
            "FILTER-A",
            name="D10意向价格客户",
            stage="意向",
            reason="PRICE",
            released_at=released,
            tax_no="91340000D10SECRET",
            address="D10秘密地址",
            remark="D10内部备注",
        )
        no_demand = self._customer(
            "FILTER-B",
            name="D10线索无需求客户",
            stage="线索",
            reason="NO_DEMAND",
            released_at=released,
        )
        archived = self._customer(
            "FILTER-C",
            name="D10停业客户",
            stage="停业",
            reason="CLOSED",
            released_at=released,
        )
        db.session.add(CustomerContact(
            customer_id=match.id,
            name="D10秘密联系人",
            phone="13900002222",
            is_primary=True,
        ))
        db.session.commit()
        client = self._login(self.staff_a)

        body = client.get(
            "/crm/public?tab=claimable&stage=%E6%84%8F%E5%90%91&reason=PRICE"
        ).get_data(as_text=True)
        self.assertIn("原阶段", body)
        self.assertIn("释放原因", body)
        self.assertIn("释放时间", body)
        self.assertIn(match.name, body)
        self.assertIn("价格不匹配", body)
        self.assertIn("2026-12-01 09:30", body)
        self.assertNotIn(no_demand.name, body)
        self.assertNotIn(archived.name, body)
        for secret in (
            "91340000D10SECRET",
            "D10秘密地址",
            "D10内部备注",
            "D10秘密联系人",
            "13900002222",
        ):
            self.assertNotIn(secret, body)

        archived_body = client.get(
            "/crm/public?tab=claimable&reason=CLOSED"
        ).get_data(as_text=True)
        self.assertIn(archived.name, archived_body)
        self.assertNotIn(match.name, archived_body)

        invalid_body = client.get(
            "/crm/public?tab=claimable&stage=NOT_A_STAGE&reason=price"
        ).get_data(as_text=True)
        self.assertIn(match.name, invalid_body)
        self.assertIn(no_demand.name, invalid_body)

    def test_released_at_is_set_and_survives_lock_unlock_and_claim(self):
        customer = self._customer(
            "TIME", name="D10释放时间客户", owner=self.staff_a
        )
        self._release(customer)
        fresh = db.session.get(Customer, customer.id)
        released_at = fresh.released_at
        self.assertIsNotNone(released_at)
        self.assertEqual(fresh.release_reason, "LONG_NO_DEAL")

        flow.lock(fresh, actor=self.gm, reason="RISK")
        after_lock = db.session.get(Customer, customer.id)
        self.assertEqual(after_lock.released_at, released_at)
        flow.unlock(after_lock, actor=self.gm, reason="OTHER")
        after_unlock = db.session.get(Customer, customer.id)
        self.assertEqual(after_unlock.released_at, released_at)

        claim = self._claim(after_unlock, self.staff_b)
        flow.approve_claim(claim, True, actor=self.manager, opinion="同意")
        after_claim = db.session.get(Customer, customer.id)
        self.assertEqual(after_claim.pool_status, pool_rules.PRIVATE)
        self.assertEqual(after_claim.released_at, released_at)

    def test_release_cooldown_blocks_original_owner_until_expired(self):
        customer = self._customer(
            "COOLDOWN", name="D10释放冷却客户", owner=self.staff_a
        )
        self._release(customer)
        with self.assertRaises(flow.TransferError) as blocked:
            self._claim(customer, self.staff_a)
        message = str(blocked.exception)
        self.assertIn("剩余 30 天", message)
        self.assertIn("crm_claim_release_cooldown_days", message)
        self.assertFalse(CustomerClaim.query.filter_by(
            customer_id=customer.id
        ).first())

        fresh = db.session.get(Customer, customer.id)
        fresh.released_at = datetime.now() - timedelta(days=31)
        db.session.commit()
        claim = self._claim(fresh, self.staff_a)
        self.assertEqual(claim.status, "pending")

    def test_other_staff_and_historical_null_are_not_blocked(self):
        customer = self._customer(
            "OTHER", name="D10他人员工认领客户", owner=self.staff_a
        )
        self._release(customer)
        claim = self._claim(customer, self.staff_b)
        self.assertEqual(claim.claimant_id, self.staff_b.id)

        historical = self._customer(
            "HISTORY", name="D10历史空释放时间客户"
        )
        db.session.add(CustomerTransfer(
            customer_id=historical.id,
            from_user_id=self.staff_a.id,
            from_user_name=self.staff_a.real_name,
            action=flow.ACTION_RELEASE,
            reason="GIVE_UP",
        ))
        historical.release_reason = "GIVE_UP"
        historical.released_at = None
        db.session.commit()

        claim = self._claim(historical, self.staff_a)
        self.assertEqual(claim.status, "pending")
        body = self._login(self.staff_a).get(
            "/crm/public?tab=claimable"
        ).get_data(as_text=True)
        self.assertIn(historical.name, body)
        self.assertIn("—", body)

    def test_historical_claim_without_reason_or_plan_renders(self):
        customer = self._customer("OLD-CLAIM", name="D10历史认领空值客户")
        claim = CustomerClaim(
            customer_id=customer.id,
            claimant_id=self.staff_a.id,
            claimant_name=self.staff_a.real_name,
            approver_id=self.manager.id,
            approver_name=self.manager.real_name,
            status="approved",
            approved_at=datetime.now(),
            reason=None,
            followup_plan=None,
        )
        db.session.add(claim)
        db.session.commit()

        body = self._login(self.manager).get(
            "/crm/claims?tab=history"
        ).get_data(as_text=True)
        self.assertIn(customer.name, body)
        self.assertIn("—", body)

    def test_settings_default_zero_and_validation(self):
        set_setting("crm_claim_release_cooldown_days", "")
        db.session.commit()
        self.assertEqual(flow.claim_release_cooldown_days(), 30)
        body = self._login(self.super_user).get(
            "/settings/crm"
        ).get_data(as_text=True)
        self.assertIn('name="crm_claim_release_cooldown_days"', body)
        self.assertIn("释放后认领冷却期", body)

        client = self._login(self.super_user)
        response = client.post(
            "/settings/save",
            data={
                "section": "crm",
                "crm_claim_release_cooldown_days": "0",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_setting("crm_claim_release_cooldown_days"), "0")
        self.assertEqual(flow.claim_release_cooldown_days(), 0)

        client.post(
            "/settings/save",
            data={
                "section": "crm",
                "crm_claim_release_cooldown_days": "-1",
            },
        )
        self.assertEqual(get_setting("crm_claim_release_cooldown_days"), "0")


if __name__ == "__main__":
    unittest.main()
