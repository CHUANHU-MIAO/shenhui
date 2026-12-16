"""Customer follow-up plan lifecycle and workbench integration."""
import sys
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d8_plan")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import DEPT_MANAGER, GENERAL_MANAGER, STAFF  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerFollowup,
                    CustomerFollowupPlan, Dept, OpLog, Permission, Role, User,
                    set_setting)  # noqa: E402
from services import customer_followup_plan_service as plan_svc  # noqa: E402


NO = "D8-PLAN-"


class FollowupPlanTest(unittest.TestCase):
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
        set_setting("crm_sales_depts", "")
        db.session.commit()

        def role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.flush()
            return row

        def dept(name, sort):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, dept_type="sales", sort=sort)
                db.session.add(row)
                db.session.flush()
            for action in ("view", "edit"):
                permission = Permission.query.filter_by(
                    dept_id=row.id, module="customer", action=action
                ).first()
                if permission is None:
                    db.session.add(Permission(
                        dept_id=row.id,
                        module="customer",
                        action=action,
                        allowed=True,
                    ))
            db.session.flush()
            return row

        cls.staff_role = role(STAFF)
        cls.manager_role = role(DEPT_MANAGER)
        cls.gm_role = role(GENERAL_MANAGER)
        cls.dept_a = dept("D8 计划销售一部", 201)
        cls.dept_b = dept("D8 计划销售二部", 202)

        def user(username, real_name, role_row, dept_row):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, password_hash="x")
                db.session.add(row)
            row.real_name = real_name
            row.role_id = role_row.id
            row.dept_id = dept_row.id
            row.status = "启用"
            row.must_change_password = False
            db.session.flush()
            return row

        cls.owner = user("d8_plan_owner", "计划主负责人", cls.staff_role, cls.dept_a)
        cls.coowner = user("d8_plan_coowner", "计划协办人", cls.staff_role, cls.dept_a)
        cls.manager = user("d8_plan_manager", "计划部门经理", cls.manager_role, cls.dept_a)
        cls.gm = user("d8_plan_gm", "计划总经理", cls.gm_role, cls.dept_b)
        cls.outsider = user("d8_plan_outsider", "计划外部员工", cls.staff_role, cls.dept_b)
        db.session.commit()
        cls.owner_id = cls.owner.id
        cls.coowner_id = cls.coowner.id
        cls.manager_id = cls.manager.id
        cls.gm_id = cls.gm.id
        cls.outsider_id = cls.outsider.id
        cls.dept_a_id = cls.dept_a.id
        cls.dept_b_id = cls.dept_b.id

    @classmethod
    def _clean(cls):
        customer_ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(f"{NO}%")
            ).all()
        ]
        if customer_ids:
            CustomerFollowupPlan.query.filter(
                CustomerFollowupPlan.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            ids = [str(value) for value in customer_ids]
            OpLog.query.filter(OpLog.object_id.in_(ids)).delete(
                synchronize_session=False
            )
            Customer.query.filter(Customer.id.in_(customer_ids)).delete(
                synchronize_session=False
            )
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        db.session.remove()
        self._clean()
        self.owner = db.session.get(User, self.owner_id)
        self.coowner = db.session.get(User, self.coowner_id)
        self.manager = db.session.get(User, self.manager_id)
        self.gm = db.session.get(User, self.gm_id)
        self.outsider = db.session.get(User, self.outsider_id)
        self.dept_a = db.session.get(Dept, self.dept_a_id)
        self.dept_b = db.session.get(Dept, self.dept_b_id)
        customer = Customer(
            customer_no=NO + "BASE",
            name="D8 计划测试客户",
            owner_id=self.owner.id,
            owner_name=self.owner.real_name,
            dept_id=self.dept_a.id,
            pool_status="private",
            stage="线索",
            tax_no="D8-PLAN-TAX",
            region_code="310000",
        )
        db.session.add(customer)
        db.session.flush()
        db.session.add(CustomerCoOwner(
            customer_id=customer.id,
            user_id=self.coowner.id,
            status="active",
            added_by=self.manager.id,
        ))
        db.session.commit()
        self.customer_id = customer.id
        self.client = self.app.test_client()

    def customer(self):
        return db.session.get(Customer, self.customer_id)

    def _login(self, user):
        from flask import g

        g.pop("_login_user", None)
        with self.client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return self.client

    def test_create_plan_persists_owner_and_audit(self):
        plan = plan_svc.create_plan(
            self.customer(),
            date.today(),
            "电话",
            "确认预算与决策人",
            self.owner,
            self.owner,
        )

        fresh = db.session.get(CustomerFollowupPlan, plan.id)
        self.assertEqual(fresh.status, "planned")
        self.assertEqual(fresh.owner_id, self.owner.id)
        self.assertEqual(fresh.created_by_id, self.owner.id)
        self.assertEqual(fresh.plan_date, date.today())
        log = OpLog.query.filter_by(action="创建跟进计划").one()
        self.assertEqual(log.object_id, str(self.customer_id))
        self.assertEqual(log.operator, self.owner.real_name)

    def test_complete_writes_followup_and_next_plan(self):
        next_day = date.today() + timedelta(days=5)
        plan = plan_svc.create_plan(
            self.customer(),
            date.today() - timedelta(days=1),
            "走访",
            "确认样品反馈",
            self.owner,
            self.owner,
        )

        result = plan_svc.complete_plan(
            plan,
            "客户确认样品通过，要求补充正式报价。",
            "周五前发送正式报价并约下次评审。",
            next_day,
            self.owner,
        )

        db.session.expire_all()
        fresh = db.session.get(CustomerFollowupPlan, plan.id)
        follow = db.session.get(CustomerFollowup, result["followup"].id)
        next_plan = db.session.get(CustomerFollowupPlan, result["next_plan"].id)
        self.assertEqual(fresh.status, "completed")
        self.assertIsNotNone(fresh.completed_at)
        self.assertEqual(fresh.result, "客户确认样品通过，要求补充正式报价。")
        self.assertEqual(follow.way, "走访")
        self.assertEqual(follow.content, fresh.result)
        self.assertEqual(follow.next_date, next_day)
        self.assertEqual(follow.next_at, datetime.combine(next_day, time.min))
        self.assertEqual(next_plan.status, "planned")
        self.assertEqual(next_plan.plan_date, next_day)
        self.assertEqual(next_plan.note, "周五前发送正式报价并约下次评审。")
        self.assertEqual(next_plan.owner_id, self.owner.id)
        self.assertEqual(
            OpLog.query.filter_by(action="完成跟进计划").count(), 1
        )
        self.assertEqual(
            db.session.get(Customer, self.customer_id).last_followup_at.date(),
            date.today(),
        )

    def test_cancel_requires_planned_and_blocks_completion(self):
        plan = plan_svc.create_plan(
            self.customer(), date.today(), "邮件", "发送资料",
            self.owner, self.owner,
        )
        plan_svc.cancel_plan(plan, self.owner, "客户临时取消")
        db.session.expire_all()
        self.assertEqual(
            db.session.get(CustomerFollowupPlan, plan.id).status, "cancelled"
        )
        self.assertEqual(
            OpLog.query.filter_by(action="取消跟进计划").count(), 1
        )
        with self.assertRaises(plan_svc.FollowupPlanError):
            plan_svc.complete_plan(plan, "不应写入", "", None, self.owner)
        with self.assertRaises(plan_svc.FollowupPlanError):
            plan_svc.cancel_plan(plan, self.owner)

    def test_coowner_cannot_complete_someone_elses_plan(self):
        plan = plan_svc.create_plan(
            self.customer(), date.today(), "电话", "主负责人计划",
            self.owner, self.owner,
        )
        with self.assertRaises(plan_svc.FollowupPlanPermissionError):
            plan_svc.complete_plan(plan, "越权提交", "", None, self.coowner)

        self._login(self.coowner)
        response = self.client.post(
            f"/customers/{self.customer_id}/plans/{plan.id}/complete",
            data={"result": "越权提交"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            db.session.get(CustomerFollowupPlan, plan.id).status, "planned"
        )

    def test_outsider_cannot_create_plan(self):
        with self.assertRaises(plan_svc.FollowupPlanPermissionError):
            plan_svc.create_plan(
                self.customer(), date.today(), "电话", "越权创建",
                self.outsider, self.outsider,
            )

    def test_manager_can_manage_department_plan(self):
        plan = plan_svc.create_plan(
            self.customer(), date.today(), "电话", "经理代管",
            self.owner, self.owner,
        )
        result = plan_svc.complete_plan(
            plan, "经理代录结果", "", None, self.manager
        )
        self.assertEqual(result["plan"].status, "completed")

    def test_customer_360_renders_open_plan_actions(self):
        plan = plan_svc.create_plan(
            self.customer(), date.today(), "走访", "客户 360 计划展示",
            self.coowner, self.coowner,
        )

        self._login(self.coowner)
        response = self.client.get(f"/customers/{self.customer_id}")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-dialog-open="planFollowupDialog"', body)
        self.assertIn("客户 360 计划展示", body)
        self.assertIn("负责人 计划协办人", body)
        self.assertIn(f'data-dialog-open="planCompleteDialog-{plan.id}"', body)
        self.assertIn(
            f'action="/customers/{self.customer_id}/plans/{plan.id}/complete"',
            body,
        )
        self.assertIn(
            f'action="/customers/{self.customer_id}/plans/{plan.id}/reschedule"',
            body,
        )
        self.assertIn(
            f'action="/customers/{self.customer_id}/plans/{plan.id}/cancel"',
            body,
        )

    def test_workbench_lists_due_plan_with_owner(self):
        due = plan_svc.create_plan(
            self.customer(), date.today(), "电话", "今日到期计划",
            self.owner, self.owner,
        )
        plan_svc.create_plan(
            self.customer(), date.today() + timedelta(days=3),
            "走访", "未来计划", self.owner, self.owner,
        )

        self._login(self.owner)
        response = self.client.get("/workbench?tab=followups")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("D8 计划测试客户", body)
        self.assertIn("今日到期计划", body)
        self.assertIn("负责人：计划主负责人", body)
        self.assertIn('id="wb-card-followups" data-count="1"', body)
        self.assertEqual(due.status, "planned")


    def test_my_plans_include_future_items_and_skip_closed(self):
        past = plan_svc.create_plan(
            self.customer(), date.today() - timedelta(days=2), "电话",
            "逾期未办结", self.owner, self.owner,
        )
        future = plan_svc.create_plan(
            self.customer(), date.today() + timedelta(days=3), "走访",
            "未来未办结", self.owner, self.owner,
        )
        due_today = plan_svc.create_plan(
            self.customer(), date.today(), "邮件", "今日未办结",
            self.owner, self.owner,
        )
        completed = plan_svc.create_plan(
            self.customer(), date.today() + timedelta(days=1), "电话",
            "完成后不显示", self.owner, self.owner,
        )
        plan_svc.complete_plan(
            completed, "已完成", "", None, self.owner
        )
        cancelled = plan_svc.create_plan(
            self.customer(), date.today() + timedelta(days=2), "电话",
            "取消后不显示", self.owner, self.owner,
        )
        plan_svc.cancel_plan(cancelled, self.owner, "测试取消")

        rows = plan_svc.my_plans(self.owner, mine_only=True)
        self.assertEqual(
            [row.id for row in rows],
            [past.id, due_today.id, future.id],
        )

    def test_my_plans_respect_owner_and_manager_scope(self):
        own = plan_svc.create_plan(
            self.customer(), date.today(), "电话", "负责人本人计划",
            self.owner, self.owner,
        )
        plan_svc.create_plan(
            self.customer(), date.today(), "邮件", "协办人计划",
            self.coowner, self.coowner,
        )

        own_rows = plan_svc.my_plans(self.owner, mine_only=True)
        self.assertEqual([row.id for row in own_rows], [own.id])

        manager_visible = [
            row.id for row in plan_svc.my_plans(self.manager, mine_only=False)
        ]
        self.assertIn(own.id, manager_visible)
        manager_mine = [
            row.id for row in plan_svc.my_plans(self.manager, mine_only=True)
        ]
        self.assertNotIn(own.id, manager_mine)
        outsider_rows = [
            row.id for row in plan_svc.my_plans(self.outsider, mine_only=False)
        ]
        self.assertNotIn(own.id, outsider_rows)

    def test_workbench_my_plans_page_sorts_and_marks_due(self):
        past = plan_svc.create_plan(
            self.customer(), date.today() - timedelta(days=3), "电话",
            "工作台逾期计划", self.owner, self.owner,
        )
        future = plan_svc.create_plan(
            self.customer(), date.today() + timedelta(days=5), "走访",
            "工作台未来计划", self.owner, self.owner,
        )
        closed = plan_svc.create_plan(
            self.customer(), date.today(), "邮件", "工作台已完成计划",
            self.owner, self.owner,
        )
        plan_svc.complete_plan(closed, "已完成", "", None, self.owner)

        self._login(self.owner)
        response = self.client.get("/workbench?tab=plans")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("我的计划", body)
        self.assertIn("工作台逾期计划", body)
        self.assertIn("工作台未来计划", body)
        self.assertNotIn("工作台已完成计划", body)
        self.assertIn("逾期 3 天", body)
        self.assertLess(
            body.index("工作台逾期计划"), body.index("工作台未来计划")
        )
        self.assertIn(f'id="wb-tab-plans" class="wb-tab on"', body)
        self.assertIn("负责人：计划主负责人", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
