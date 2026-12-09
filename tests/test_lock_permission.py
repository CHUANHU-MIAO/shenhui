"""D109/D88 locked-customer permission, creator, and migration tests."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d4_lock")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from flask import g  # noqa: E402
from sqlalchemy import inspect, text  # noqa: E402

from alembic import command  # noqa: E402
from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from migrations import versioning  # noqa: E402
from models import (  # noqa: E402
    Customer, CustomerClaim, CustomerCoOwner, CustomerContact, CustomerFollowup,
    CustomerRecycleCandidate, CustomerStageHistory, CustomerTransfer, Dept,
    NotificationLog, Permission, PermissionGrant, Role, User, set_setting,
)
from services import customer_import_service as import_svc  # noqa: E402
from services import customer_service as customer_svc  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402

NO = "D4LOCK-"


class LockPermissionTest(unittest.TestCase):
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
            cls._clean_users()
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
        set_setting("crm_enabled", "1")
        set_setting("crm_sales_depts", "")
        cls.super_role = cls._role("超级管理员")
        cls.gm_role = cls._role("总经理")
        cls.manager_role = cls._role("部门经理")
        cls.staff_role = cls._role("员工")
        cls.dept = Dept.query.filter_by(name="D4锁定权限部").first()
        if cls.dept is None:
            cls.dept = Dept(name="D4锁定权限部", sort=994)
            db.session.add(cls.dept)
            db.session.flush()
        for action in ("view", "edit"):
            row = Permission.query.filter_by(
                dept_id=cls.dept.id, module="customer", action=action
            ).first()
            if row is None:
                db.session.add(Permission(
                    dept_id=cls.dept.id, module="customer",
                    action=action, allowed=True,
                ))
        db.session.flush()

        cls.superuser = cls._user(
            "d4lock_super", "D4超管", cls.super_role, "super@example.test"
        )
        cls.gm = cls._user(
            "d4lock_gm", "D4总经理", cls.gm_role, "gm@example.test"
        )
        cls.manager = cls._user(
            "d4lock_manager", "D4部门经理", cls.manager_role,
            "manager@example.test",
        )
        cls.staff = cls._user(
            "d4lock_staff", "D4员工", cls.staff_role, "staff@example.test"
        )
        cls.grantee = cls._user(
            "d4lock_grantee", "D4授权点用户", cls.staff_role,
            "grantee@example.test",
        )
        cls.creator = cls._user(
            "d4lock_creator", "D4上传人", cls.staff_role,
            "creator@example.test",
        )
        grant = PermissionGrant.query.filter_by(
            subject_type="user",
            subject_id=cls.grantee.id,
            permission_code="customer.lock",
        ).first()
        if grant is None:
            db.session.add(PermissionGrant(
                subject_type="user",
                subject_id=cls.grantee.id,
                permission_code="customer.lock",
                enabled=True,
            ))
        else:
            grant.enabled = True
            grant.expire_at = None
        db.session.commit()

    @classmethod
    def _user(cls, username, real_name, role, email):
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(
                username=username,
                real_name=real_name,
                role_id=role.id,
                dept_id=cls.dept.id,
                email=email,
                password_hash="x",
                must_change_password=False,
                status="启用",
            )
            db.session.add(row)
        row.real_name = real_name
        row.role_id = role.id
        row.dept_id = cls.dept.id
        row.email = email
        row.must_change_password = False
        row.status = "启用"
        db.session.flush()
        return row

    @classmethod
    def _clean(cls):
        rows = Customer.query.filter(
                Customer.customer_no.like(NO + "%")
                | Customer.customer_no.like("D4CREATED-%")
                | Customer.customer_no.like("D4IMPORTED-%")
            ).all()
        ids = [row.id for row in rows]
        customer_nos = [row.customer_no for row in rows]
        if ids:
            NotificationLog.query.filter(
                NotificationLog.object_type == "customer",
                NotificationLog.object_id.in_(customer_nos),
            ).delete(synchronize_session=False)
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
            CustomerContact.query.filter(
                CustomerContact.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False
            )

    @classmethod
    def _clean_users(cls):
        ids = [
            row.id for row in User.query.filter(
                User.username.like("d4lock_%")
            ).all()
        ]
        if ids:
            NotificationLog.query.filter(
                NotificationLog.user_id.in_(ids)
            ).delete(synchronize_session=False)
            PermissionGrant.query.filter(
                PermissionGrant.subject_type == "user",
                PermissionGrant.subject_id.in_(ids),
            ).delete(synchronize_session=False)
            User.query.filter(User.id.in_(ids)).delete(synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()

    def tearDown(self):
        db.session.rollback()

    def _login(self, user):
        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
        return client

    def _customer(self, suffix, *, status=pool_rules.PUBLIC, creator=None):
        row = Customer(
            customer_no=NO + suffix,
            name=f"D4锁定测试{suffix}",
            std_name=f"d4-lock-{suffix}",
            stage="线索",
            pool_status=status,
            created_by_id=creator.id if creator is not None else None,
        )
        db.session.add(row)
        db.session.commit()
        return row

    def _fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def test_gm_and_super_can_lock_and_unlock(self):
        for actor, suffix in ((self.gm, "GM"), (self.superuser, "SUPER")):
            customer = self._customer(suffix)
            client = self._login(actor)
            self.assertEqual(client.post(
                f"/crm/public/{customer.id}/lock", data={"reason": "RISK"}
            ).status_code, 302)
            self.assertEqual(self._fresh(customer.id).pool_status, pool_rules.LOCKED)
            self.assertEqual(client.post(
                f"/crm/public/{customer.id}/unlock", data={"reason": "OTHER"}
            ).status_code, 302)
            self.assertEqual(self._fresh(customer.id).pool_status, pool_rules.PUBLIC)

    def test_manager_staff_and_lock_grantee_are_forbidden(self):
        locked = self._customer("DENY", status=pool_rules.LOCKED)
        for actor in (self.manager, self.staff, self.grantee):
            client = self._login(actor)
            public = self._customer(f"DENY-{actor.id}")
            self.assertEqual(client.post(
                f"/crm/public/{public.id}/lock", data={"reason": "RISK"}
            ).status_code, 403)
            self.assertEqual(
                self._fresh(public.id).pool_status, pool_rules.PUBLIC
            )
            self.assertEqual(client.post(
                f"/crm/public/{locked.id}/unlock", data={"reason": "OTHER"}
            ).status_code, 403)
            self.assertEqual(
                self._fresh(locked.id).pool_status, pool_rules.LOCKED
            )

    def test_lock_notifies_creator_with_inapp(self):
        customer = self._customer("NOTIFY", creator=self.creator)
        self._login(self.gm).post(
            f"/crm/public/{customer.id}/lock", data={"reason": "RISK"}
        )
        rows = NotificationLog.query.filter_by(
            event=flow.EVENT_CUSTOMER_LOCKED,
            object_type="customer",
            object_id=customer.customer_no,
        ).all()
        self.assertEqual({row.user_id for row in rows}, {self.creator.id})
        self.assertEqual({row.channel for row in rows}, {"inapp"},
                         "一期邮件默认关闭，只发站内待办")

    def test_lock_without_creator_or_when_operator_is_creator_is_silent(self):
        missing = self._customer("NO-CREATOR")
        self._login(self.gm).post(
            f"/crm/public/{missing.id}/lock", data={"reason": "RISK"}
        )
        self.assertEqual(NotificationLog.query.filter_by(
            event=flow.EVENT_CUSTOMER_LOCKED,
            object_id=missing.customer_no,
        ).count(), 0)

        own = self._customer("SELF", creator=self.gm)
        self._login(self.gm).post(
            f"/crm/public/{own.id}/lock", data={"reason": "RISK"}
        )
        self.assertEqual(NotificationLog.query.filter_by(
            event=flow.EVENT_CUSTOMER_LOCKED,
            object_id=own.customer_no,
        ).count(), 0)

    def test_unlock_emits_no_notification(self):
        customer = self._customer("UNLOCK", creator=self.creator)
        self._login(self.gm).post(
            f"/crm/public/{customer.id}/lock", data={"reason": "RISK"}
        )
        NotificationLog.query.filter_by(
            object_type="customer", object_id=customer.customer_no
        ).delete(synchronize_session=False)
        db.session.commit()

        self._login(self.gm).post(
            f"/crm/public/{customer.id}/unlock", data={"reason": "OTHER"}
        )
        self.assertEqual(NotificationLog.query.filter_by(
            object_type="customer", object_id=customer.customer_no
        ).count(), 0)

    def test_manual_create_and_update_preserve_creator(self):
        customer, _files, _errors = customer_svc.create_customer(
            {
                "customer_no": "D4CREATED-001",
                "name": "D4手工建档上传人",
                "stage": "线索",
            },
            self.creator,
        )
        self.assertEqual(customer.created_by_id, self.creator.id)

        customer_svc.update_customer(
            customer,
            {
                "name": customer.name,
                "created_by_id": self.staff.id,
            },
            self.gm,
        )
        self.assertEqual(
            db.session.get(Customer, customer.id).created_by_id,
            self.creator.id,
        )

    def test_import_commit_records_actor_as_creator(self):
        outcome = import_svc.commit_preview(
            {
                "filename": "d4-lock.xlsx",
                "items": [{
                    "line": 2,
                    "errors": [],
                    "data": {
                        "customer_no": "D4IMPORTED-001",
                        "name": "D4导入上传人",
                        "stage": "线索",
                    },
                    "custom": {},
                }],
            },
            self.creator,
        )
        self.assertEqual(outcome[0], 1)
        customer = Customer.query.filter_by(
            customer_no="D4IMPORTED-001"
        ).one()
        self.assertEqual(customer.created_by_id, self.creator.id)


class TestMigrationContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        init_db()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    def test_created_by_column_and_downgrade(self):
        columns = {
            row["name"] for row in inspect(db.engine).get_columns("customers")
        }
        self.assertIn("created_by_id", columns)

        config = versioning._alembic_config()
        try:
            command.downgrade(config, "0012_permission_code_unique")
            columns = {
                row["name"]
                for row in inspect(db.engine).get_columns("customers")
            }
            self.assertNotIn("created_by_id", columns)
        finally:
            command.upgrade(config, "head")
        columns = {
            row["name"] for row in inspect(db.engine).get_columns("customers")
        }
        self.assertIn("created_by_id", columns)


if __name__ == "__main__":
    unittest.main()
