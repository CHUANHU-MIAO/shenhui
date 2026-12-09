"""客户逻辑删除闭环（R1-10 / D17 写路径）验收测试。"""
import os
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_w12_delete")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from blueprints.customers import FORM_FIELDS  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    CustomerRelation, CustomerStageHistory, Dept, OpLog,
                    Permission, Role, User)
from services import customer_delete_service as delete_svc  # noqa: E402
from services import customer_service as customer_svc  # noqa: E402

NO = "W12DEL-"
NAME = "W12逻辑删除测试客户"
DEPT_NAME = "W12删除测试销售部"


class CustomerDeleteTest(unittest.TestCase):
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
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls._wipe()
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _seed_users(cls):
        dept = Dept.query.filter_by(name=DEPT_NAME).first()
        if dept is None:
            dept = Dept(name=DEPT_NAME, dept_type="sales", sort=89)
            db.session.add(dept)
            db.session.flush()
        cls.dept_id = dept.id
        for action in ("view", "edit"):
            if Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action).first() is None:
                db.session.add(Permission(
                    dept_id=dept.id, module="customer", action=action, allowed=True))

        roles = {role.name: role for role in Role.query.all()}

        def user(username, real_name, role_name):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(
                    username=username,
                    real_name=real_name,
                    dept_id=dept.id,
                    role_id=roles[role_name].id,
                    password_hash="x",
                    status="启用",
                    must_change_password=False,
                )
                db.session.add(row)
            row.dept_id = dept.id
            row.role_id = roles[role_name].id
            row.status = "启用"
            row.must_change_password = False
            db.session.flush()
            return row

        cls.staff = user("w12_delete_staff", "W12普通员工", "员工")
        cls.manager = user("w12_delete_manager", "W12部门经理", "部门经理")
        cls.gm = user("w12_delete_gm", "W12总经理", "总经理")
        cls.admin = User.query.filter_by(username="admin").one()
        cls.admin.must_change_password = False
        db.session.commit()

    @classmethod
    def _wipe(cls):
        ids = [row.id for row in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerRelation.query.filter(
                (CustomerRelation.customer_a_id.in_(ids)) |
                (CustomerRelation.customer_b_id.in_(ids))
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerStageHistory.query.filter(
                CustomerStageHistory.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)
        OpLog.query.delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._wipe()

    def _login(self, user):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def _customer(self, suffix, *, owner=None, name=None, tax_no=None):
        owner = owner or self.staff
        row = Customer(
            customer_no=NO + suffix,
            name=name or f"{NAME}{suffix}",
            tax_no=tax_no,
            type="企业",
            stage="线索",
            pool_status="private",
            owner_id=owner.id,
            owner_name=owner.real_name,
            dept_id=owner.dept_id,
            status="合作中",
            address=f"地址{suffix}",
            remark=f"备注{suffix}",
        )
        db.session.add(row)
        db.session.flush()
        db.session.commit()
        return db.session.get(Customer, row.id)

    def _fresh(self, customer_id):
        db.session.expire_all()
        return db.session.get(Customer, customer_id)

    def _delete(self, user, customer, *, reason="业务终止，归档删除", confirm="1"):
        data = {"reason": reason}
        if confirm is not None:
            data["confirm"] = confirm
        return self._login(user).post(
            f"/customers/{customer.id}/delete", data=data, follow_redirects=True)

    def test_permission_matrix_and_template_visibility(self):
        cases = (
            (self.staff, 403),
            (self.manager, 403),
            (self.gm, 200),
            (self.admin, 200),
        )
        for index, (user, expected) in enumerate(cases, 1):
            customer = self._customer(f"P{index:02d}", owner=self.staff)
            detail = self._login(user).get(f"/customers/{customer.id}")
            self.assertEqual(detail.status_code, 200)
            body = detail.get_data(as_text=True)
            delete_url = f"/customers/{customer.id}/delete"
            if expected == 403:
                self.assertNotIn(delete_url, body)
            else:
                self.assertIn(delete_url, body)
                self.assertIn('name="reason"', body)
                self.assertIn('name="confirm" value="1"', body)
                self.assertIn('name="csrf_token"', body)

            response = self._delete(user, customer)
            self.assertEqual(response.status_code, expected)
            fresh = self._fresh(customer.id)
            logs = OpLog.query.filter_by(
                action="删除", object_id=customer.customer_no).count()
            if expected == 403:
                self.assertFalse(fresh.is_deleted)
                self.assertIsNone(fresh.deleted_at)
                self.assertEqual(logs, 0)
            else:
                self.assertTrue(fresh.is_deleted)
                self.assertIsNotNone(fresh.deleted_at)
                self.assertEqual(logs, 1)

    def test_reason_is_required_trimmed_and_limited_without_writes(self):
        customer = self._customer("REASON", owner=self.staff)
        for reason in ("", "   \t  ", "长" * 201):
            response = self._delete(self.gm, customer, reason=reason)
            self.assertEqual(response.status_code, 200)
            fresh = self._fresh(customer.id)
            self.assertFalse(fresh.is_deleted)
            self.assertIsNone(fresh.deleted_at)
            self.assertEqual(OpLog.query.filter_by(
                action="删除", object_id=customer.customer_no).count(), 0)

    def test_missing_second_confirmation_does_not_write(self):
        customer = self._customer("CONFIRM", owner=self.staff)
        response = self._delete(
            self.gm, customer, reason="缺少二次确认", confirm=None)
        self.assertEqual(response.status_code, 200)
        self.assertIn("二次确认", response.get_data(as_text=True))
        fresh = self._fresh(customer.id)
        self.assertFalse(fresh.is_deleted)
        self.assertIsNone(fresh.deleted_at)
        self.assertEqual(OpLog.query.filter_by(
            action="删除", object_id=customer.customer_no).count(), 0)

    def test_success_soft_deletes_preserves_history_and_hides_reads(self):
        customer = self._customer(
            "SUCCESS", owner=self.staff, tax_no="91130400W12DELETE001")
        related = self._customer("RELATED", owner=self.staff)
        relation = CustomerRelation(
            customer_a_id=min(customer.id, related.id),
            customer_b_id=max(customer.id, related.id),
            relation_desc="同一集团",
            status="active",
            created_by=self.staff.id,
        )
        coowner = CustomerCoOwner(
            customer_id=customer.id,
            user_id=self.manager.id,
            status="active",
            added_by=self.staff.id,
        )
        followup = CustomerFollowup(
            customer_id=customer.id,
            follow_date=date.today(),
            way="电话",
            content="删除前已存在的历史跟进记录",
            owner_id=self.staff.id,
            owner_name=self.staff.real_name,
            user_id=self.staff.id,
            status="active",
        )
        history = CustomerStageHistory(
            customer_id=customer.id,
            from_stage="线索",
            to_stage="意向",
            source="manual",
            operator_id=self.staff.id,
        )
        db.session.add_all([relation, coowner, followup, history])
        db.session.commit()

        before_count = Customer.query.count()
        reason = "  业务终止，按客户要求逻辑删除  "
        response = self._delete(self.gm, customer, reason=reason)
        self.assertEqual(response.status_code, 200)
        self.assertIn("已逻辑删除，历史记录已保留", response.get_data(as_text=True))

        fresh = self._fresh(customer.id)
        self.assertTrue(fresh.is_deleted)
        self.assertIsNotNone(fresh.deleted_at)
        self.assertEqual(Customer.query.count(), before_count)
        self.assertEqual(fresh.name, customer.name)
        self.assertEqual(fresh.tax_no, "91130400W12DELETE001")
        self.assertEqual(fresh.stage, customer.stage)
        self.assertEqual(fresh.owner_id, customer.owner_id)
        self.assertEqual(fresh.dept_id, customer.dept_id)
        self.assertEqual(fresh.address, customer.address)
        self.assertEqual(fresh.remark, customer.remark)
        self.assertEqual(CustomerRelation.query.filter_by(
            id=relation.id, status="active").count(), 1)
        self.assertEqual(CustomerCoOwner.query.filter_by(
            id=coowner.id, status="active").count(), 1)
        self.assertEqual(CustomerFollowup.query.filter_by(
            id=followup.id, status="active").count(), 1)
        self.assertEqual(CustomerStageHistory.query.filter_by(
            id=history.id).count(), 1)

        gm_client = self._login(self.gm)
        listing = gm_client.get("/customers").get_data(as_text=True)
        self.assertNotIn(customer.customer_no, listing)
        self.assertNotIn(customer.name, listing)
        self.assertEqual(
            gm_client.get(f"/customers/{customer.id}").status_code, 404)

        log = OpLog.query.filter_by(
            action="删除", object_type="客户",
            object_id=customer.customer_no).one()
        self.assertEqual(log.operator, self.gm.real_name)
        self.assertIn("业务终止，按客户要求逻辑删除", log.detail)
        self.assertIn(f"操作人:{self.gm.real_name}", log.detail)

    def test_soft_deleted_customer_still_blocks_duplicate_create(self):
        customer = self._customer(
            "DUP", owner=self.staff, tax_no="91130400W12DELETE002")
        response = self._delete(self.gm, customer, reason="删除后校验查重")
        self.assertEqual(response.status_code, 200)
        before = Customer.query.count()

        def payload(name, tax_no):
            data = {key: "" for key in FORM_FIELDS}
            data.update({
                "name": name,
                "tax_no": tax_no,
                "type": "企业",
                "stage": "线索",
                "status": "合作中",
                "level": "B",
                "owner_id": self.staff.id,
                "dept_id": self.dept_id,
                "also_supplier": False,
                "confirm": "",
                "__custom__": {},
            })
            return data

        for data in (
            payload(customer.name, "91130400W12DELETE003"),
            payload(f"{NAME}不同名称", "91130400W12DELETE002"),
        ):
            with self.assertRaises(customer_svc.ValidationError) as raised:
                customer_svc.create_customer(data, self.gm)
            message = raised.exception.message
            self.assertIn("疑似重复客户", message)
            self.assertIn("申请恢复", message)
            self.assertNotIn("23505", message)

        self.assertEqual(Customer.query.count(), before)

    def test_service_rejects_repeat_delete_without_extra_log(self):
        customer = self._customer("REPEAT", owner=self.staff)
        delete_svc.soft_delete_customer(customer, self.gm, "首次删除")
        db.session.commit()
        with self.assertRaises(delete_svc.CustomerDeleteError):
            delete_svc.soft_delete_customer(
                self._fresh(customer.id), self.gm, "再次删除")
        self.assertEqual(OpLog.query.filter_by(
            action="删除", object_id=customer.customer_no).count(), 1)


if __name__ == "__main__":
    unittest.main()
