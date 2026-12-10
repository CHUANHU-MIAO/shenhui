"""客户 360° 详情页：动作矩阵、危险动作授权与客户历程聚合。"""
import sys
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d7_c360")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer,
    CustomerClaim,
    CustomerCoOwner,
    CustomerFollowup,
    CustomerFollowupPlan,
    CustomerReleaseRequest,
    CustomerStageHistory,
    CustomerTransfer,
    Dept,
    OpLog,
    Permission,
    Role,
    User,
    set_setting,
)
from services import customer_timeline_service as timeline_svc  # noqa: E402


NO = "C360-"


class Customer360Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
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
        set_setting("crm_sales_depts", "")
        db.session.commit()

        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        def ensure_dept(name, sort):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, dept_type="sales", sort=sort)
                db.session.add(row)
                db.session.commit()
            for action in ("view", "edit"):
                perm = Permission.query.filter_by(
                    dept_id=row.id, module="customer", action=action
                ).first()
                if perm is None:
                    db.session.add(Permission(
                        dept_id=row.id,
                        module="customer",
                        action=action,
                        allowed=True,
                    ))
            db.session.commit()
            return row

        cls.r_staff = ensure_role("员工")
        cls.r_manager = ensure_role("部门经理")
        cls.r_gm = ensure_role("总经理")
        cls.d1 = ensure_dept("C360销售一部", 101)
        cls.d2 = ensure_dept("C360销售二部", 102)

        def ensure_user(username, real_name, role, dept):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(
                    username=username,
                    real_name=real_name,
                    role_id=role.id,
                    dept_id=dept.id,
                    password_hash="x",
                    status="启用",
                    must_change_password=False,
                )
                db.session.add(row)
            row.real_name = real_name
            row.role_id = role.id
            row.dept_id = dept.id
            row.status = "启用"
            row.must_change_password = False
            db.session.commit()
            return row

        cls.u_owner = ensure_user("c360_owner", "C360主负责人", cls.r_staff, cls.d1)
        cls.u_coowner = ensure_user("c360_coowner", "C360协办人", cls.r_staff, cls.d1)
        cls.u_manager = ensure_user("c360_manager", "C360部门经理", cls.r_manager, cls.d1)
        cls.u_gm = ensure_user("c360_gm", "C360总经理", cls.r_gm, cls.d2)
        cls.u_outsider = ensure_user("c360_outsider", "C360其他员工", cls.r_staff, cls.d2)

    @classmethod
    def _clean(cls):
        customer_ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        if customer_ids:
            CustomerReleaseRequest.query.filter(
                CustomerReleaseRequest.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerStageHistory.query.filter(
                CustomerStageHistory.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerFollowupPlan.query.filter(
                CustomerFollowupPlan.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(customer_ids)
            ).delete(synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like(NO + "%")).delete(
            synchronize_session=False
        )
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()
        now = datetime.now() - timedelta(days=6)
        self.customer = Customer(
            customer_no=NO + "BASE",
            name="C360基础客户",
            owner_id=self.u_owner.id,
            owner_name=self.u_owner.real_name,
            dept_id=self.d1.id,
            pool_status=pool_rules.PRIVATE,
            stage="线索",
            type="企业",
            industry="智能制造",
            region="上海市",
            region_code="310000",
            level="A",
            status="合作中",
            address="上海市测试路 360 号",
            created_by_id=self.u_owner.id,
            created_at=now,
            last_followup_at=now + timedelta(days=2),
        )
        db.session.add(self.customer)
        db.session.flush()
        db.session.add(CustomerCoOwner(
            customer_id=self.customer.id,
            user_id=self.u_coowner.id,
            status="active",
            added_by=self.u_manager.id,
            added_at=now,
        ))
        self.customer_id = self.customer.id
        db.session.commit()

    def customers(self):
        return db.session.get(Customer, self.customer_id)

    def _login(self, user):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def body_for(self, user):
        response = self._login(user).get(f"/customers/{self.customer_id}")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)


class TestActionMatrix(Customer360Base):
    def test_actions_follow_role_scope_and_customer_state(self):
        cid = self.customer_id
        owner_body = self.body_for(self.u_owner)
        self.assertIn('data-dialog-open="followupDialog"', owner_body)
        self.assertIn('data-dialog-open="planFollowupDialog"', owner_body)
        self.assertIn('data-dialog-open="stageDialog"', owner_body)
        self.assertIn(f'action="/crm/customers/{cid}/release/apply"', owner_body)
        self.assertIn(f'href="/customers/{cid}/edit"', owner_body)
        self.assertNotIn(f'href="/crm/customers/{cid}/transfer"', owner_body)
        self.assertNotIn(f'action="/customers/{cid}/delete"', owner_body)

        coowner_body = self.body_for(self.u_coowner)
        self.assertIn('data-dialog-open="followupDialog"', coowner_body)
        self.assertIn('data-dialog-open="planFollowupDialog"', coowner_body)
        self.assertIn("编辑业务字段", coowner_body)
        self.assertNotIn('data-dialog-open="stageDialog"', coowner_body)
        self.assertNotIn(f'href="/crm/customers/{cid}/transfer"', coowner_body)
        self.assertNotIn(f'action="/crm/customers/{cid}/release"', coowner_body)
        self.assertNotIn(f'action="/customers/{cid}/delete"', coowner_body)

        manager_body = self.body_for(self.u_manager)
        self.assertIn('data-dialog-open="followupDialog"', manager_body)
        self.assertIn('data-dialog-open="planFollowupDialog"', manager_body)
        self.assertIn('data-dialog-open="stageDialog"', manager_body)
        self.assertIn(f'href="/crm/customers/{cid}/transfer"', manager_body)
        self.assertIn(f'action="/crm/customers/{cid}/release"', manager_body)
        self.assertNotIn(f'action="/customers/{cid}/delete"', manager_body)

        gm_body = self.body_for(self.u_gm)
        self.assertIn(f'href="/crm/customers/{cid}/transfer"', gm_body)
        self.assertIn(f'action="/crm/customers/{cid}/release"', gm_body)
        self.assertIn(f'action="/customers/{cid}/delete"', gm_body)

        outsider_response = self._login(self.u_outsider).get(
            f"/customers/{self.customer_id}"
        )
        self.assertEqual(outsider_response.status_code, 403)
        outsider_body = outsider_response.get_data(as_text=True)
        self.assertNotIn(f'action="/crm/customers/{cid}/release"', outsider_body)
        self.assertNotIn(f'action="/customers/{cid}/delete"', outsider_body)


class TestDangerousActionAuthorization(Customer360Base):
    def test_hidden_dangerous_actions_remain_403_on_direct_post(self):
        cid = self.customer_id
        body = self.body_for(self.u_coowner)
        self.assertNotIn(f'action="/crm/customers/{cid}/release"', body)
        self.assertNotIn(f'action="/customers/{cid}/delete"', body)

        client = self._login(self.u_coowner)
        release = client.post(
            f"/crm/customers/{cid}/release",
            data={"reason": "OTHER", "note": "越权释放"},
        )
        self.assertEqual(release.status_code, 403)
        deleted = client.post(
            f"/customers/{cid}/delete",
            data={"reason": "越权删除", "confirm": "1"},
        )
        self.assertEqual(deleted.status_code, 403)
        stage = client.post(
            f"/customers/{cid}/stage",
            data={"stage": "意向"},
        )
        self.assertEqual(stage.status_code, 403)

        outsider = self._login(self.u_outsider)
        self.assertEqual(
            outsider.post(
                f"/crm/customers/{cid}/release",
                data={"reason": "OTHER"},
            ).status_code,
            403,
        )
        self.assertEqual(
            outsider.post(
                f"/customers/{cid}/delete",
                data={"reason": "越权", "confirm": "1"},
            ).status_code,
            403,
        )
        fresh = self.customers()
        self.assertEqual(fresh.owner_id, self.u_owner.id)
        self.assertFalse(fresh.is_deleted)


class TestCustomerTimeline(Customer360Base):
    def test_timeline_contains_core_events_and_is_descending(self):
        base = datetime.combine(date(2026, 12, 1), time(9, 0))
        customer = self.customers()
        customer.created_at = base
        db.session.add_all([
            CustomerFollowup(
                customer_id=customer.id,
                follow_date=date(2026, 12, 2),
                way="电话",
                content="确认预算与下一轮样品需求",
                next_at=base + timedelta(days=8),
                user_id=self.u_owner.id,
                owner_id=self.u_owner.id,
                owner_name=self.u_owner.real_name,
                status="active",
                created_at=base + timedelta(days=1),
            ),
            CustomerStageHistory(
                customer_id=customer.id,
                from_stage="线索",
                to_stage="意向",
                source="manual",
                operator_id=self.u_owner.id,
                operator_name=self.u_owner.real_name,
                reason="已确认采购需求",
                created_at=base + timedelta(days=2),
            ),
            CustomerTransfer(
                customer_id=customer.id,
                from_user_id=self.u_owner.id,
                from_user_name=self.u_owner.real_name,
                to_user_id=self.u_target.id
                if hasattr(self, "u_target") else self.u_manager.id,
                to_user_name="C360接收人",
                operator_id=self.u_manager.id,
                operator_name=self.u_manager.real_name,
                action="transfer",
                reason="DEPT_ADJUST",
                note="客户维护分工调整",
                created_at=base + timedelta(days=3),
            ),
        ])
        db.session.commit()

        events = timeline_svc.timeline_for(customer, limit=100)
        types = {item["type"] for item in events}
        self.assertTrue(
            {"created", "stage", "followup", "transfer"}.issubset(types)
        )
        self.assertTrue(all(
            {"at", "type", "title", "detail", "actor"}.issubset(item)
            for item in events
        ))
        self.assertEqual(
            [item["at"] for item in events],
            sorted((item["at"] for item in events), reverse=True),
        )
        self.assertEqual(events[0]["type"], "transfer")
        self.assertEqual(events[0]["actor"], self.u_manager.real_name)


class TestFirstScreenLayout(Customer360Base):
    def test_release_and_delete_forms_are_dialog_only(self):
        cid = self.customer_id
        body = self.body_for(self.u_gm)
        self.assertIn(
            f'href="/static/css/customer360.css"',
            body.replace("?v=", "?v="),
        )
        self.assertIn("客户历程", body)
        self.assertIn("归属与协作", body)
        self.assertIn("阶段进度", body)
        self.assertIn("开放事项", body)
        self.assertIn("计划跟进", body)

        release_start = body.index('id="releaseDialog"')
        release_end = body.index("</dialog>", release_start)
        delete_start = body.index('id="deleteDialog"')
        delete_end = body.index("</dialog>", delete_start)
        release_form = f'action="/crm/customers/{cid}/release"'
        delete_form = f'action="/customers/{cid}/delete"'
        self.assertGreater(body.index(release_form), release_start)
        self.assertLess(body.index(release_form), release_end)
        self.assertGreater(body.index(delete_form), delete_start)
        self.assertLess(body.index(delete_form), delete_end)
        self.assertNotIn("<h2>客户释放</h2>", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
