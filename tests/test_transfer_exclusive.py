"""直接移交与员工移交申请互斥：消除“幽灵申请”（D9 专项）。

覆盖：

1. 直接移交成功后，同客户 pending 的移交申请在同一事务内置 ``cancelled``，
   写 ``decision_note='已被直接移交取消'``、裁决人/时间，并有可查的
   「取消移交申请」操作日志；
2. 审批前复查：申请提交后客户主负责人已变更 → 同意被拒，申请置
   ``cancelled``，原因「客户负责人已变更」，客户归属不被二次覆盖；
3. 重复处理幂等：已取消的申请再次审批只得到「已处理」，不重复写日志；
4. 申请时复查：已有 pending 申请保持拒绝；客户快照里的负责人与库里不一致
   时拒绝并提示「客户负责人已变更」。

用独立 PostgreSQL 库 runtime_d9_exclusive（D25：setup_env 硬赋值 DATA_DIR，
并清掉外层 shell 的污染变量）。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d9_exclusive")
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
    NotificationLog,
    OpLog,
    Permission,
    Role,
    User,
    set_setting,
)
from services import customer_transfer_request_service as requests  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402

NO = "D9EXC-"


class TransferExclusiveTest(unittest.TestCase):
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
        for action in ("view", "edit"):
            perm = Permission.query.filter_by(
                dept_id=row.id, module="customer", action=action
            ).first()
            if perm is None:
                db.session.add(Permission(
                    dept_id=row.id, module="customer", action=action,
                    allowed=True,
                ))
            else:
                perm.allowed = True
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
        staff_role = cls._role("员工")
        manager_role = cls._role("部门经理")
        cls.dept_a = cls._dept("D9互斥销售一部", 901)
        cls.dept_b = cls._dept("D9互斥销售二部", 902)

        cls.owner = cls._user(
            "d9exc_owner", "互斥原负责人", staff_role, cls.dept_a)
        cls.receiver = cls._user(
            "d9exc_receiver", "互斥接收人", staff_role, cls.dept_a)
        cls.direct_receiver = cls._user(
            "d9exc_direct", "互斥直移接收人", staff_role, cls.dept_a)
        cls.other_owner = cls._user(
            "d9exc_other", "互斥新负责人", staff_role, cls.dept_a)
        cls.manager = cls._user(
            "d9exc_manager", "互斥部门经理", manager_role, cls.dept_a)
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
        NotificationLog.query.filter(
            NotificationLog.object_id.like(f"{NO}%")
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
            name="互斥专项客户",
            owner_id=self.owner.id,
            owner_name=self.owner.real_name,
            dept_id=self.dept_a.id,
            pool_status=pool_rules.PRIVATE,
            stage="意向",
            region="上海市",
            region_code="310000",
            tax_no="D9EXC-TAX-MAIN",
        )
        db.session.add(self.customer)
        db.session.commit()

    # ------------------------------------------------------------- helpers

    def _fresh_customer(self):
        db.session.expire_all()
        return db.session.get(Customer, self.customer.id)

    def _fresh_request(self, request_id):
        db.session.expire_all()
        return db.session.get(CustomerTransferRequest, request_id)

    def _apply(self, customer=None):
        target = self._fresh_customer() if customer is None else customer
        return requests.apply(
            target,
            db.session.get(User, self.receiver.id),
            "DEPT_ADJUST",
            "客户维护分工调整",
            db.session.get(User, self.owner.id),
        )

    def _direct_transfer(self, to_user=None):
        return flow.transfer(
            self._fresh_customer(),
            db.session.get(User, (to_user or self.direct_receiver).id),
            actor=db.session.get(User, self.manager.id),
            reason="DEPT_ADJUST",
            note="经理直接移交",
        )

    def _cancel_logs(self):
        return OpLog.query.filter_by(
            action="取消移交申请", object_id=NO + "MAIN"
        ).all()

    # --------------------------------------------------------------- tests

    def test_direct_transfer_cancels_pending_request_in_same_transaction(self):
        row = self._apply()
        self.assertEqual(self._fresh_request(row.id).status, "pending")

        self._direct_transfer()

        request = self._fresh_request(row.id)
        customer = self._fresh_customer()
        self.assertEqual(customer.owner_id, self.direct_receiver.id)
        self.assertEqual(request.status, "cancelled")
        self.assertEqual(request.decision_note, "已被直接移交取消")
        self.assertEqual(request.decided_by_id, self.manager.id)
        self.assertIsNotNone(request.decided_at)

        # 没有留下任何 pending 幽灵单，经理也批不动了。
        self.assertEqual(
            CustomerTransferRequest.query.filter_by(
                customer_id=self.customer.id, status="pending"
            ).count(),
            0,
        )
        with self.assertRaises(requests.TransferRequestError):
            requests.decide(
                self._fresh_request(row.id), True,
                db.session.get(User, self.manager.id),
            )

        # 直接移交本身的归属流水保持原口径（source=manual，操作人是经理）。
        history = CustomerTransfer.query.filter_by(
            customer_id=self.customer.id, action="transfer"
        ).one()
        self.assertEqual(history.from_user_id, self.owner.id)
        self.assertEqual(history.to_user_id, self.direct_receiver.id)
        self.assertEqual(history.operator_id, self.manager.id)
        self.assertEqual(history.source, "manual")
        self.assertEqual(history.reason, "DEPT_ADJUST")

        # 取消动作有独立、可查的操作日志，并写明原因。
        logs = self._cancel_logs()
        self.assertEqual(len(logs), 1)
        self.assertIn("已被直接移交取消", logs[0].detail)
        self.assertIn(f"移交申请 #{row.id}", logs[0].detail)
        self.assertEqual(logs[0].object_type, "客户")

    def test_direct_transfer_without_pending_request_writes_no_cancel_log(self):
        self._direct_transfer()
        self.assertEqual(self._cancel_logs(), [])
        self.assertEqual(
            CustomerTransfer.query.filter_by(
                customer_id=self.customer.id, action="transfer"
            ).count(),
            1,
        )

    def test_decide_approve_rejected_and_cancelled_when_owner_changed(self):
        row = self._apply()

        # 申请提交后，客户被直接改到另一个负责人（模拟直移/离职移交）。
        db.session.query(Customer).filter(Customer.id == self.customer.id).update(
            {
                "owner_id": self.other_owner.id,
                "owner_name": self.other_owner.real_name,
            },
            synchronize_session=False,
        )
        db.session.commit()

        with self.assertRaises(requests.TransferRequestError) as ctx:
            requests.decide(
                self._fresh_request(row.id), True,
                db.session.get(User, self.manager.id),
            )
        self.assertIn("客户负责人已变更", str(ctx.exception))

        request = self._fresh_request(row.id)
        customer = self._fresh_customer()
        self.assertEqual(request.status, "cancelled")
        self.assertEqual(request.decision_note, "客户负责人已变更")
        self.assertEqual(request.decided_by_id, self.manager.id)
        self.assertIsNotNone(request.decided_at)
        # 归属没有被申请再覆盖成接收人。
        self.assertEqual(customer.owner_id, self.other_owner.id)
        self.assertEqual(
            CustomerTransfer.query.filter_by(customer_id=self.customer.id).count(),
            0,
        )

        logs = self._cancel_logs()
        self.assertEqual(len(logs), 1)
        self.assertIn("客户负责人已变更", logs[0].detail)

        # 幂等：已取消的单再次审批只报「已处理」，不重复写日志、不改归属。
        with self.assertRaises(requests.TransferRequestError) as repeated:
            requests.decide(
                self._fresh_request(row.id), True,
                db.session.get(User, self.manager.id),
            )
        self.assertIn("已处理", str(repeated.exception))
        self.assertEqual(self._fresh_request(row.id).status, "cancelled")
        self.assertEqual(self._fresh_customer().owner_id, self.other_owner.id)
        self.assertEqual(len(self._cancel_logs()), 1)

    def test_apply_rejects_pending_and_changed_owner_snapshot(self):
        row = self._apply()
        self.assertEqual(self._fresh_request(row.id).status, "pending")

        # 已有 pending：保持拒绝，不产生第二条申请。
        with self.assertRaises(requests.TransferRequestError) as duplicate:
            self._apply()
        self.assertIn("已有待审批的移交申请", str(duplicate.exception))
        self.assertEqual(
            CustomerTransferRequest.query.filter_by(
                customer_id=self.customer.id
            ).count(),
            1,
        )

        # 客户快照过期（提交时主负责人已不是快照里那位）：拒绝并提示刷新。
        stale = db.session.get(Customer, self.customer.id)
        db.session.expunge(stale)
        db.session.query(Customer).filter(Customer.id == self.customer.id).update(
            {
                "owner_id": self.other_owner.id,
                "owner_name": self.other_owner.real_name,
            },
            synchronize_session=False,
        )
        db.session.commit()

        with self.assertRaises(requests.TransferRequestError) as changed:
            requests.apply(
                stale,
                db.session.get(User, self.receiver.id),
                "DEPT_ADJUST",
                "快照已过期",
                db.session.get(User, self.other_owner.id),
            )
        self.assertIn("客户负责人已变更", str(changed.exception))
        self.assertEqual(
            CustomerTransferRequest.query.filter_by(
                customer_id=self.customer.id,
                status="pending",
            ).count(),
            1,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
