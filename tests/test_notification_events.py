"""六类客户业务事件接入通知服务的专项测试。"""
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d3_events")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import DEPT_MANAGER  # noqa: E402
from domain import customer as customer_rules  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from jobs import stale_job  # noqa: E402
from models import (  # noqa: E402
    Customer, CustomerClaim, CustomerCoOwner, CustomerFollowup,
    CustomerRecycleCandidate, CustomerStageHistory, CustomerTransfer, Dept,
    NotificationLog, OpLog, Role, User, set_setting,
)
from services import customer_coowner_service as coowners  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from services import notification_service as notify  # noqa: E402
from services import recycle_service as recycle  # noqa: E402

NO = "D3EV-"
_UNSET = object()


class NotificationEventsTest(unittest.TestCase):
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
            cls._clean_business()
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
    def _dept(cls, name):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=997)
            db.session.add(row)
            db.session.flush()
        return row

    @classmethod
    def _user(cls, username, real_name, role, dept):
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
        row.role_id = role.id
        row.dept_id = dept.id
        row.status = "启用"
        row.must_change_password = False
        db.session.flush()
        return row

    @classmethod
    def _seed(cls):
        cls.staff_role = cls._role("员工")
        cls.manager_role = cls._role(DEPT_MANAGER)
        cls.gm_role = cls._role("总经理")
        cls.dept_a = cls._dept("D3事件销售一部")
        cls.dept_b = cls._dept("D3事件销售二部")
        cls.owner = cls._user("d3ev_owner", "D3事件主负责人", cls.staff_role, cls.dept_a)
        cls.claimant = cls._user("d3ev_claimant", "D3事件申请人", cls.staff_role, cls.dept_a)
        cls.coowner = cls._user("d3ev_coowner", "D3事件协办人", cls.staff_role, cls.dept_a)
        cls.manager = cls._user(
            "d3ev_manager", "D3事件部门经理", cls.manager_role, cls.dept_a)
        cls.other_manager = cls._user(
            "d3ev_manager_b", "D3事件二部经理", cls.manager_role, cls.dept_b)
        cls.gm = cls._user("d3ev_gm", "D3事件总经理", cls.gm_role, cls.dept_a)
        db.session.commit()

    @classmethod
    def _clean_business(cls):
        ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        if ids:
            CustomerRecycleCandidate.query.filter(
                CustomerRecycleCandidate.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerStageHistory.query.filter(
                CustomerStageHistory.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)

        user_ids = [
            row.id for row in User.query.filter(
                User.username.like("d3ev_%")
            ).all()
        ]
        if user_ids:
            NotificationLog.query.filter(
                NotificationLog.user_id.in_(user_ids)
            ).delete(synchronize_session=False)
        NotificationLog.query.filter(
            NotificationLog.object_id.like(NO + "%")
        ).delete(synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like(NO + "%")).delete(
            synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean_business()
        # 本文件专门覆盖「站内 + 邮件」两类行，显式打开邮件开关；
        # 默认关闭与作业跳过由 test_notification_delivery 覆盖。
        set_setting(notify.EMAIL_ENABLED_SETTING, "1")
        db.session.commit()

    def tearDown(self):
        db.session.rollback()

    def customer(self, suffix, name, *, owner=None, pool_status=None,
                 dept=_UNSET, last_followup_at=None, created_by=None):
        row = Customer.query.filter_by(customer_no=NO + suffix).first()
        if row is None:
            row = Customer(customer_no=NO + suffix, name=name, std_name=name)
            db.session.add(row)
            db.session.flush()
        row.name = name
        row.std_name = name
        row.stage = customer_rules.STAGE_DEFAULT
        row.pool_status = pool_status or (
            pool_rules.PRIVATE if owner is not None else pool_rules.PUBLIC
        )
        row.owner_id = owner.id if owner is not None else None
        row.owner_name = owner.real_name if owner is not None else None
        row.created_by_id = created_by.id if created_by is not None else None
        if dept is _UNSET:
            row.dept_id = owner.dept_id if owner is not None else None
        else:
            row.dept_id = dept.id if dept is not None else None
        row.release_reason = None
        row.claim_status = pool_rules.CLAIM_STATUS_NONE
        row.created_at = datetime.now() - timedelta(days=100)
        row.last_followup_at = last_followup_at
        row.last_followup_date = (
            last_followup_at.date() if last_followup_at is not None else None
        )
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        if owner is not None:
            _ = fresh.owner  # 预加载关系，避免 release 后懒加载触发过早 autoflush。
        return fresh

    def rows(self, event, object_id):
        return (
            NotificationLog.query
            .filter_by(event=event, object_type="customer", object_id=object_id)
            .order_by(NotificationLog.id)
            .all()
        )

    def recipients(self, event, object_id):
        return {row.user_id for row in self.rows(event, object_id)}

    def pending_candidate(self, customer, due_at=None):
        row = CustomerRecycleCandidate(
            customer_id=customer.id,
            trigger_type=customer_rules.TRIGGER_INTENT_OVERDUE,
            due_at=due_at or datetime.now(),
            review_result=customer_rules.REVIEW_PENDING,
        )
        db.session.add(row)
        db.session.commit()
        return row

    def test_claim_submitted_notifies_customer_department_manager(self):
        customer = self.customer("C001", "D3事件认领客户")
        flow.claim(customer, self.claimant, actor=self.claimant, reason="测试认领理由", followup_plan="测试跟进计划")
        rows = self.rows(flow.EVENT_CLAIM_SUBMITTED, customer.customer_no)
        self.assertEqual(self.recipients(
            flow.EVENT_CLAIM_SUBMITTED, customer.customer_no), {self.manager.id})
        self.assertEqual({row.channel for row in rows}, {"inapp", "email"})

    def test_claim_approved_notifies_applicant(self):
        customer = self.customer("C002", "D3事件审批通过客户")
        claim_row = flow.claim(customer, self.claimant, actor=self.claimant, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(claim_row, True, actor=self.manager, opinion="资料完整")
        self.assertEqual(self.recipients(
            flow.EVENT_CLAIM_APPROVED, customer.customer_no), {self.claimant.id})

    def test_claim_rejected_notifies_applicant_and_opinion_is_audited_only(self):
        customer = self.customer("C003", "D3事件驳回客户")
        claim_row = flow.claim(customer, self.claimant, actor=self.claimant, reason="测试认领理由", followup_plan="测试跟进计划")
        opinion = "电话13800138000，预计金额10000，暂不通过"
        flow.approve_claim(claim_row, False, actor=self.manager, opinion=opinion)

        self.assertEqual(self.recipients(
            flow.EVENT_CLAIM_REJECTED, customer.customer_no), {self.claimant.id})
        audit = (
            OpLog.query
            .filter_by(action="审批认领", object_id=customer.customer_no)
            .order_by(OpLog.id.desc())
            .first()
        )
        self.assertIsNotNone(audit)
        self.assertIn(opinion, audit.detail)

        with patch.object(notify, "send_mail", return_value=(True, "ok")) as send:
            notify.deliver_pending(limit=100)
        self.assertGreaterEqual(send.call_count, 1)
        for call in send.call_args_list:
            body = call.args[1]
            self.assertNotIn("13800138000", body)
            self.assertNotIn("10000", body)

    def test_release_notifies_original_owner_and_department_manager(self):
        customer = self.customer("R001", "D3事件释放客户", owner=self.owner)
        flow.release(customer, actor=self.manager, reason="CAPACITY")

        rows = self.rows(flow.EVENT_CUSTOMER_RELEASED, customer.customer_no)
        self.assertEqual({row.user_id for row in rows},
                         {self.owner.id, self.manager.id})
        for user_id in (self.owner.id, self.manager.id):
            self.assertEqual(
                {row.channel for row in rows if row.user_id == user_id},
                {"inapp", "email"},
            )

    def test_batch_release_notifies_each_original_owner_and_manager(self):
        c1 = self.customer("R002", "D3事件批量释放一", owner=self.owner)
        c2 = self.customer("R003", "D3事件批量释放二", owner=self.owner)
        outcome = flow.batch_release_detailed(
            self.owner, actor=self.manager, reason="CAPACITY")
        self.assertEqual(outcome.ok_count, 2)
        for customer in (c1, c2):
            self.assertEqual(self.recipients(
                flow.EVENT_CUSTOMER_RELEASED, customer.customer_no),
                {self.owner.id, self.manager.id})

    def test_lock_notifies_creator_and_unlock_is_silent(self):
        customer = self.customer(
            "L001", "D3事件锁定客户", owner=self.owner,
            pool_status=pool_rules.PUBLIC, dept=None,
            created_by=self.claimant,
        )
        flow.lock(customer, actor=self.gm, reason="RISK")
        customer = db.session.get(Customer, customer.id)
        lock_rows = self.rows(flow.EVENT_CUSTOMER_LOCKED, customer.customer_no)
        self.assertEqual({row.user_id for row in lock_rows}, {self.claimant.id})
        self.assertEqual({row.channel for row in lock_rows}, {"inapp", "email"})

        flow.unlock(customer, actor=self.gm, reason="RISK")
        self.assertEqual(
            self.rows(flow.EVENT_CUSTOMER_UNLOCKED, customer.customer_no), []
        )

    def test_recycle_review_notifies_current_owner(self):
        customer = self.customer(
            "Y001", "D3事件复核客户", owner=self.owner,
            last_followup_at=datetime.now() - timedelta(days=200),
        )
        candidate = self.pending_candidate(customer)
        recycle.review(
            candidate.id, customer_rules.REVIEW_EXTENDED,
            actor=self.manager, reason="客户要求延期", extend_days=10,
        )
        self.assertEqual(self.recipients(
            recycle.EVENT_REVIEW_DONE, customer.customer_no), {self.owner.id})

    def test_coowner_add_remove_notifies_owner_and_keeps_target_todo(self):
        customer = self.customer("O001", "D3事件协办客户", owner=self.owner)
        coowners.add_coowner(customer, self.coowner, actor=self.manager)
        customer = db.session.get(Customer, customer.id)
        coowners.remove_coowner(customer, self.coowner, actor=self.manager)

        for event in (coowners.EVENT_COOWNER_ADDED, coowners.EVENT_COOWNER_REMOVED):
            rows = self.rows(event, customer.customer_no)
            self.assertEqual({row.user_id for row in rows},
                             {self.owner.id, self.coowner.id})
            self.assertEqual(
                {row.channel for row in rows if row.user_id == self.owner.id},
                {"inapp", "email"},
            )
            target_rows = [row for row in rows if row.user_id == self.coowner.id]
            self.assertEqual(len(target_rows), 1)
            self.assertEqual(target_rows[0].channel, "inapp")

    def test_stale_job_notifies_owner_and_manager_once_per_day(self):
        old = self.customer(
            "S001", "D3事件停滞客户", owner=self.owner,
            last_followup_at=datetime.now() - timedelta(days=31),
        )
        self.customer(
            "S002", "D3事件正常客户", owner=self.owner,
            last_followup_at=datetime.now() - timedelta(days=3),
        )

        first = stale_job.run(today=date.today())
        second = stale_job.run(today=date.today())
        rows = self.rows(stale_job.EVENT_STALE_FOLLOWUP, old.customer_no)

        self.assertEqual(first["stale"], 1)
        self.assertEqual(second["created"], 0)
        self.assertEqual({row.user_id for row in rows},
                         {self.owner.id, self.manager.id})
        self.assertEqual(len(rows), 4, "负责人与经理各有站内、邮件一条")
        self.assertEqual(
            self.rows(stale_job.EVENT_STALE_FOLLOWUP, NO + "S002"), [],
            "未超阈值客户不通知",
        )

    def test_business_failure_and_scope_denial_create_no_notification(self):
        private_customer = self.customer(
            "F001", "D3事件失败认领客户", owner=self.owner)
        with self.assertRaises(flow.TransferError):
            flow.claim(private_customer, self.claimant, actor=self.claimant, reason="测试认领理由", followup_plan="测试跟进计划")

        coowner_customer = self.customer(
            "F002", "D3事件越权协办客户", owner=self.owner)
        with self.assertRaises(coowners.CoownerPermissionError):
            coowners.add_coowner(
                coowner_customer, self.coowner, actor=self.claimant)

        recycle_customer = self.customer(
            "F003", "D3事件越权复核客户", owner=self.owner,
            last_followup_at=datetime.now() - timedelta(days=200),
        )
        candidate = self.pending_candidate(recycle_customer)
        with self.assertRaises(recycle.RecyclePermissionError):
            recycle.review(
                candidate.id, customer_rules.REVIEW_EXTENDED,
                actor=self.claimant, reason="无权复核", extend_days=10,
            )

        self.assertEqual(NotificationLog.query.count(), 0)


if __name__ == "__main__":
    unittest.main()
