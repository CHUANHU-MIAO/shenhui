"""钉钉全量同步发现离职员工后的交接批次与经理待办。"""
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d5_handover")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import DEPT_MANAGER, STAFF  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer, Dept, ExternalIdMap, HandoverBatch, NotificationLog, Role, User,
    USER_STATUS_ACTIVE, USER_STATUS_DISABLED,
)
from services import dingtalk_client as client  # noqa: E402
from services import dingtalk_sync_service as sync_service  # noqa: E402
from services import handover_service  # noqa: E402

PREFIX = "D5-"


class TestLeaverHandover(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()

    def setUp(self):
        self.tag = uuid.uuid4().hex[:8]
        self._ctx = self.app.app_context()
        self._ctx.push()
        with self.app.app_context():
            HandoverBatch.query.delete(synchronize_session=False)
            NotificationLog.query.delete(synchronize_session=False)
            Customer.query.delete(synchronize_session=False)
            ExternalIdMap.query.filter_by(source="dingtalk").delete(
                synchronize_session=False
            )
            for dept in Dept.query.filter(
                    Dept.name.like(f"{PREFIX}%")
            ).all():
                dept.leader_id = None
            db.session.flush()
            User.query.filter(User.username.like(f"{PREFIX}%")).delete(
                synchronize_session=False
            )
            db.session.commit()

            dept = Dept(name=f"{PREFIX}{self.tag}-销售部", sort=91)
            db.session.add(dept)
            db.session.flush()
            self.dept_id = dept.id
            self.staff_role_id = Role.query.filter_by(name=STAFF).one().id
            self.manager_role_id = Role.query.filter_by(name=DEPT_MANAGER).one().id

            self.manager = self._user("manager", "部门经理", self.manager_role_id)
            dept.leader_id = self.manager.id
            self.present = self._user("present", "在职员工", self.staff_role_id)
            self.leaving = self._user("leaving", "离职员工", self.staff_role_id)
            self._remember_employee("dt-present", self.present)
            self._remember_employee("dt-leaving", self.leaving)
            db.session.commit()

            self.dept_id = dept.id
            self.manager_id = self.manager.id
            self.present_id = self.present.id
            self.leaving_id = self.leaving.id
            self.leaving_username = self.leaving.username

    def tearDown(self):
        db.session.remove()
        self._ctx.pop()

    def _user(self, suffix, real_name, role_id):
        user = User(
            username=f"{PREFIX}{self.tag}-{suffix}",
            real_name=real_name,
            password_hash="!",
            status=USER_STATUS_ACTIVE,
            dept_id=self.dept_id,
            role_id=role_id,
        )
        db.session.add(user)
        db.session.flush()
        return user

    def _remember_employee(self, external_id, user):
        db.session.add(ExternalIdMap(
            source="dingtalk",
            external_id=external_id,
            biz_type="employee",
            biz_id=user.id,
        ))

    def _customer(self, suffix):
        with self.app.app_context():
            leaving = db.session.get(User, self.leaving_id)
            customer = Customer(
                customer_no=f"{PREFIX}{self.tag}-{suffix}",
                name=f"{PREFIX}{self.tag}-客户{suffix}",
                std_name=f"{PREFIX}{self.tag}-客户{suffix}",
                owner_id=leaving.id,
                owner_name=leaving.real_name,
                dept_id=self.dept_id,
                pool_status="private",
            )
            db.session.add(customer)
            db.session.commit()
            return customer.id

    def _sync_full(self):
        members = [{"unionid": "dt-present"}]
        detail = {
            "name": "在职员工",
            "deptIdList": [f"dept-{self.tag}"],
        }
        with patch.object(
                client, "fetch_dept_members", return_value=(members, 0)
        ), patch.object(client, "fetch_user_detail", return_value=detail):
            return sync_service.sync_members()

    def _batch(self):
        return HandoverBatch.query.filter_by(owner_id=self.leaving_id).all()

    def _pending_todos(self):
        return NotificationLog.query.filter_by(
            user_id=self.manager_id,
            event="handover.pending",
            object_type="user",
            object_id=self.leaving_username,
            channel="inapp",
        ).all()

    def test_full_sync_creates_batch_and_manager_todo(self):
        customer_ids = [self._customer("C1"), self._customer("C2")]

        self._sync_full()

        leaving = db.session.get(User, self.leaving_id)
        self.assertEqual(leaving.status, USER_STATUS_DISABLED)
        batches = self._batch()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].status, "draft")
        self.assertEqual(batches[0].reason, "离职自动进待交接")
        self.assertEqual(batches[0].customer_count, 2)
        self.assertIsNone(batches[0].operator_id)

        todos = self._pending_todos()
        self.assertEqual(len(todos), 1)
        self.assertEqual(todos[0].status, "pending")

        for customer_id in customer_ids:
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.owner_id, self.leaving_id)
            self.assertEqual(customer.pool_status, "private")
            self.assertEqual(customer.dept_id, self.dept_id)

    def test_repeated_sync_keeps_one_batch_and_one_todo(self):
        self._customer("R1")

        self._sync_full()
        self._sync_full()

        self.assertEqual(len(self._batch()), 1)
        self.assertEqual(len(self._pending_todos()), 1)

    def test_manual_draft_batch_is_not_duplicated(self):
        self._customer("M1")
        with self.app.app_context():
            leaving = db.session.get(User, self.leaving_id)
            handover_service.create_batch(
                leaving, None, reason="手工创建的离职交接"
            )
            db.session.commit()

        self._sync_full()

        batches = self._batch()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].reason, "手工创建的离职交接")
        self.assertEqual(len(self._pending_todos()), 1)

    def test_leaver_without_private_customers_gets_no_batch(self):
        self._sync_full()

        leaving = db.session.get(User, self.leaving_id)
        self.assertEqual(leaving.status, USER_STATUS_DISABLED)
        self.assertEqual(self._batch(), [])
        self.assertEqual(self._pending_todos(), [])

    def test_manager_role_is_used_when_dept_has_no_leader(self):
        self._customer("F1")
        with self.app.app_context():
            dept = db.session.get(Dept, self.dept_id)
            dept.leader_id = None
            db.session.commit()

        self._sync_full()

        self.assertEqual(len(self._batch()), 1)
        self.assertEqual(len(self._pending_todos()), 1)

    def test_missing_manager_does_not_block_batch(self):
        self._customer("N1")
        with self.app.app_context():
            dept = db.session.get(Dept, self.dept_id)
            dept.leader_id = None
            manager = db.session.get(User, self.manager_id)
            manager.role_id = self.staff_role_id
            db.session.commit()

        self._sync_full()

        self.assertEqual(len(self._batch()), 1)
        self.assertEqual(self._pending_todos(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
