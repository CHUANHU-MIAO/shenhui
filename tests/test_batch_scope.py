"""PK-07：批量操作统一数据范围校验。"""
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d2_batch")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Contract, Customer, CustomerClaim, CustomerCoOwner, CustomerFollowup,
    CustomerRecycleCandidate, CustomerStageHistory, CustomerTransfer, Dept,
    HandoverBatch, HandoverBatchItem, OpLog, Permission, Role, User,
    USER_STATUS_ACTIVE,
)
from services import customer_transfer_service as flow  # noqa: E402
from services import handover_service  # noqa: E402
from utils import data_scope  # noqa: E402

NO = "D2B-"


class BatchScopeBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls._seed_users()
            cls._clean()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    def setUp(self):
        db.session.rollback()
        self._clean()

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
            row = User(
                username=username, real_name=real_name, password_hash="x",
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
    def _seed_users(cls):
        staff_role = cls._role("员工")
        manager_role = cls._role("部门经理")
        cls.dept_a = cls._dept("D2B销售一部", 81)
        cls.dept_b = cls._dept("D2B销售二部", 82)
        cls.staff_a = cls._user(
            "d2b_staff_a", "D2B员工甲", staff_role, cls.dept_a)
        cls.staff_b = cls._user(
            "d2b_staff_b", "D2B员工乙", staff_role, cls.dept_b)
        cls.manager_a = cls._user(
            "d2b_manager_a", "D2B经理甲", manager_role, cls.dept_a)
        cls.manager_b = cls._user(
            "d2b_manager_b", "D2B经理乙", manager_role, cls.dept_b)
        for action in ("view", "edit"):
            permission = Permission.query.filter_by(
                dept_id=cls.dept_a.id, module="dept", action=action,
            ).first()
            if permission is None:
                permission = Permission(
                    dept_id=cls.dept_a.id, module="dept", action=action)
                db.session.add(permission)
            permission.allowed = True
        db.session.commit()

    @classmethod
    def _clean(cls):
        rows = Customer.query.filter(Customer.customer_no.like(NO + "%")).all()
        ids = [row.id for row in rows]
        Contract.query.filter(Contract.contract_no.like(NO + "%")).delete(
            synchronize_session=False)
        if ids:
            for model in (
                    CustomerStageHistory, CustomerCoOwner, CustomerClaim,
                    CustomerRecycleCandidate, CustomerTransfer,
                    CustomerFollowup, HandoverBatchItem):
                model.query.filter(model.customer_id.in_(ids)).delete(
                    synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like(NO + "%")).delete(
            synchronize_session=False)
        db.session.commit()

    def user(self, attr):
        return db.session.get(User, getattr(self, attr).id)

    def client_for(self, attr):
        from flask import g
        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.user(attr).id)
            session["_fresh"] = True
        return client

    def customer(self, suffix, owner, dept, *, deleted=False):
        row = Customer(
            customer_no=NO + suffix,
            name=f"D2B批量范围客户{suffix}",
            std_name=f"D2B批量范围客户{suffix}",
            owner_id=owner.id,
            owner_name=owner.real_name,
            dept_id=dept.id,
            pool_status=pool_rules.PRIVATE,
            is_deleted=deleted,
            stage="线索",
            status="合作中",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def fresh(self, customer_id):
        db.session.expire_all()
        return db.session.get(Customer, customer_id)

    def snapshot(self, ids):
        ids = list(ids)
        rows = Customer.query.filter(Customer.id.in_(ids)).order_by(Customer.id).all()
        ownership = {
            row.id: (row.owner_id, row.dept_id, row.pool_status, row.release_reason)
            for row in rows
        }
        transfer_count = CustomerTransfer.query.filter(
            CustomerTransfer.customer_id.in_(ids)).count()
        op_log_count = OpLog.query.count()
        return ownership, transfer_count, op_log_count

    def scoped_ids(self, mock):
        self.assertTrue(mock.called, "批量入口必须调用统一 assert_all_in_scope")
        values = mock.call_args.args[0]
        return {getattr(value, "id", value) for value in values}


class TestBatchScope(BatchScopeBase):
    def test_assert_all_in_scope_accepts_ids_and_reports_violation(self):
        staff_a = self.user("staff_a")
        staff_b = self.user("staff_b")
        inside = self.customer("S001", staff_a, self.dept_a)
        outside = self.customer("S002", staff_b, self.dept_b)

        resolved = data_scope.assert_all_in_scope(
            [inside], self.user("manager_a"))
        self.assertEqual([row.id for row in resolved], [inside])

        with self.assertRaises(data_scope.ScopeViolationError) as raised:
            data_scope.assert_all_in_scope(
                [inside, outside], self.user("manager_a"))
        self.assertEqual(raised.exception.out_of_scope_ids, (outside,))
        self.assertIn(outside, raised.exception.reasons)

    def test_batch_transfer_one_out_of_scope_rejects_whole_batch(self):
        staff_b = self.user("staff_b")
        staff_a = self.user("staff_a")
        c1 = self.customer("T001", staff_b, self.dept_b)
        c2 = self.customer("T002", staff_b, self.dept_b)
        outside = self.customer("T003", staff_b, self.dept_a)
        ids = [c1, c2, outside]
        before = self.snapshot(ids)

        original = data_scope.assert_all_in_scope
        with patch.object(
                data_scope, "assert_all_in_scope",
                wraps=original) as scope_gate:
            with self.assertRaises(data_scope.ScopeViolationError) as raised:
                flow.batch_transfer_detailed(
                    staff_b, staff_a, actor=self.user("manager_b"),
                    customer_ids=ids)

        self.assertIn(outside, raised.exception.out_of_scope_ids)
        self.assertIn(str(outside), str(raised.exception))
        self.assertEqual(self.scoped_ids(scope_gate), set(ids))
        db.session.rollback()
        self.assertEqual(self.snapshot(ids), before)
        for customer_id in ids:
            self.assertEqual(self.fresh(customer_id).owner_id, staff_b.id)

    def test_batch_release_returns_business_failure_per_row(self):
        staff_a = self.user("staff_a")
        c1 = self.customer("R001", staff_a, self.dept_a)
        c2 = self.customer("R002", staff_a, self.dept_a)
        rejected = self.customer("R003", staff_a, self.dept_a, deleted=True)
        ids = [c1, c2, rejected]
        before = self.snapshot(ids)

        original = data_scope.assert_all_in_scope
        with patch.object(
                data_scope, "assert_all_in_scope",
                wraps=original) as scope_gate:
            outcome = flow.batch_release_detailed(
                staff_a, actor=self.user("manager_a"), reason="CAPACITY",
                customer_ids=ids)

        self.assertEqual(self.scoped_ids(scope_gate), set(ids))
        self.assertEqual(outcome.ok_count, 2)
        self.assertEqual(outcome.fail_count, 1)
        self.assertEqual(outcome.failures[0].customer_id, rejected)
        self.assertIn("逻辑删除", outcome.failures[0].reason)

        self.assertEqual(self.fresh(c1).pool_status, pool_rules.PUBLIC)
        self.assertEqual(self.fresh(c2).pool_status, pool_rules.PUBLIC)
        kept = self.fresh(rejected)
        self.assertEqual(kept.owner_id, staff_a.id)
        self.assertEqual(kept.pool_status, pool_rules.PRIVATE)
        after = self.snapshot(ids)
        self.assertEqual(after[1], before[1] + 2)
        self.assertGreater(after[2], before[2], "成功条目应留下批量操作日志")

    def test_all_owned_path_uses_same_scope_gate(self):
        staff_a = self.user("staff_a")
        ids = [
            self.customer("A001", staff_a, self.dept_a),
            self.customer("A002", staff_a, self.dept_a),
        ]
        before = self.snapshot(ids)

        original = data_scope.assert_all_in_scope
        with patch.object(
                data_scope, "assert_all_in_scope",
                wraps=original) as scope_gate:
            with self.assertRaises(data_scope.ScopeViolationError) as raised:
                flow.batch_release_detailed(
                    staff_a, actor=self.user("manager_b"), reason="CAPACITY",
                    customer_ids=None)

        self.assertEqual(set(raised.exception.out_of_scope_ids), set(ids))
        self.assertEqual(self.scoped_ids(scope_gate), set(ids))
        db.session.rollback()
        self.assertEqual(self.snapshot(ids), before)

    def test_handover_preflights_before_any_scope_writes(self):
        staff_a = self.user("staff_a")
        customer_id = self.customer("H001", staff_a, self.dept_a)
        contract = Contract(
            contract_no=NO + "C001", name="D2B交接前预检合同", type="销售合同",
            amount=1000, status="active", owner_id=staff_a.id,
            owner_name=staff_a.real_name, dept_id=staff_a.dept_id,
            sign_date=date.today(),
        )
        db.session.add(contract)
        db.session.commit()
        contract_id = contract.id

        original = data_scope.assert_all_in_scope
        with patch.object(
                data_scope, "assert_all_in_scope",
                wraps=original) as scope_gate:
            with self.assertRaises(data_scope.ScopeViolationError):
                handover_service.apply(
                    staff_a, self.user("staff_b"), ["contracts", "customers"],
                    self.user("manager_b"))

        self.assertEqual(self.scoped_ids(scope_gate), {customer_id})
        db.session.rollback()
        self.assertEqual(self.fresh(customer_id).owner_id, staff_a.id)
        moved_contract = db.session.get(Contract, contract_id)
        self.assertEqual(moved_contract.owner_id, staff_a.id)

    def test_handover_route_scope_violation_redirects_without_writes(self):
        staff_a = self.user("staff_a")
        manager_a = self.user("manager_a")
        customer_id = self.customer("HR001", staff_a, self.dept_b)
        contract = Contract(
            contract_no=NO + "HRC001", name="D2B route scope contract",
            type="销售合同", amount=1000, status="active",
            owner_id=staff_a.id, owner_name=staff_a.real_name,
            dept_id=staff_a.dept_id, sign_date=date.today(),
        )
        coowner = CustomerCoOwner(
            customer_id=customer_id, user_id=staff_a.id, status="active",
            added_by=staff_a.id,
        )
        db.session.add_all([contract, coowner])
        db.session.commit()
        contract_id = contract.id
        coowner_id = coowner.id
        before_batches = HandoverBatch.query.count()
        before_transfers = CustomerTransfer.query.filter_by(
            customer_id=customer_id).count()

        response = self.client_for("manager_a").post(
            "/admin/handover",
            data={
                "from_user_id": str(staff_a.id),
                "to_user_id": str(manager_a.id),
                "scopes": ["contracts", "customers"],
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers.get("Location", "").startswith("/admin/handover"))
        db.session.expire_all()
        customer = self.fresh(customer_id)
        self.assertEqual(customer.owner_id, staff_a.id)
        self.assertEqual(customer.dept_id, self.dept_b.id)
        self.assertEqual(
            db.session.get(Contract, contract_id).owner_id, staff_a.id)
        self.assertEqual(
            db.session.get(CustomerCoOwner, coowner_id).status, "active")
        self.assertEqual(HandoverBatch.query.count(), before_batches)
        self.assertEqual(
            CustomerTransfer.query.filter_by(
                customer_id=customer_id).count(),
            before_transfers,
        )

    def test_offboard_prechecks_before_any_writes(self):
        staff_a = self.user("staff_a")
        customer_id = self.customer("OR001", staff_a, self.dept_a)
        coowner = CustomerCoOwner(
            customer_id=customer_id, user_id=staff_a.id, status="active",
            added_by=staff_a.id,
        )
        db.session.add(coowner)
        db.session.commit()
        coowner_id = coowner.id
        before_batches = HandoverBatch.query.count()

        with patch.object(
                data_scope, "assert_all_in_scope",
                side_effect=data_scope.ScopeViolationError(
                    "D2B forced scope violation")) as scope_gate, \
                patch.object(
                    handover_service, "remove_all_coowners_for_user") as remove:
            response = self.client_for("manager_a").post(
                f"/admin/offboard/{staff_a.id}/run",
                data={
                    "mode": "release",
                    "reason": "CAPACITY",
                    "customer_ids": [str(customer_id)],
                    "freeze": "1",
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers.get("Location", "").startswith("/admin/offboard"))
        remove.assert_not_called()
        scope_gate.assert_called_once()
        self.assertEqual(scope_gate.call_args.args[0], [customer_id])
        db.session.expire_all()
        self.assertEqual(HandoverBatch.query.count(), before_batches)
        self.assertEqual(self.user("staff_a").status, USER_STATUS_ACTIVE)
        self.assertEqual(
            db.session.get(CustomerCoOwner, coowner_id).status, "active")


if __name__ == "__main__":
    unittest.main(verbosity=2)
