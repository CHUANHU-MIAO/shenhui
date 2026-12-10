"""公共客户池三页签、认领审批工作台与首次跟进待办。"""
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d7_pool")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer, CustomerClaim, CustomerCoOwner, CustomerContact,
    CustomerTransfer, Dept, NotificationLog, OpLog, Permission, Role, User,
    set_setting,
)
from services import customer_transfer_service as flow  # noqa: E402

NO = "D7UI-"


class PoolClaimsUiTest(unittest.TestCase):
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
        set_setting("crm_claim_cooldown_days", "0")
        set_setting("notification_email_enabled", "0")
        cls._clean()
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
                row = Dept(name=name, sort=sort, dept_type="sales")
                db.session.add(row)
                db.session.flush()
            return row

        staff_role = role("D7测试员工")
        manager_role = role("部门经理")
        gm_role = role("总经理")
        cls.sales_dept = dept("D7公共池测试部", 970)
        cls.other_dept = dept("D7其他测试部", 971)
        for target_dept in (cls.sales_dept, cls.other_dept):
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=target_dept.id,
                    module="customer",
                    action=action,
                ).first()
                if row is None:
                    db.session.add(Permission(
                        dept_id=target_dept.id,
                        module="customer",
                        action=action,
                        allowed=True,
                    ))

        def user(username, real_name, role_row, dept_row):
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
            row.dept_id = dept_row.id
            row.status = "启用"
            return row

        cls.staff_a = user(
            "d7_staff_a", "D7员工甲", staff_role, cls.sales_dept
        )
        cls.staff_b = user(
            "d7_staff_b", "D7员工乙", staff_role, cls.sales_dept
        )
        cls.manager = user(
            "d7_manager", "D7部门经理", manager_role, cls.sales_dept
        )
        cls.other_manager = user(
            "d7_other_manager", "D7其他经理", manager_role, cls.other_dept
        )
        cls.gm = user("d7_gm", "D7总经理", gm_role, cls.sales_dept)
        db.session.commit()

    @classmethod
    def _clean(cls):
        ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        nos = [
            row.customer_no for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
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

    def _customer(self, suffix, name, **values):
        row = Customer(
            customer_no=NO + suffix,
            name=name,
            pool_status=values.pop("pool_status", pool_rules.PUBLIC),
            **values,
        )
        db.session.add(row)
        db.session.commit()
        return row

    def _claim(self, customer, claimant):
        row = flow.claim(
            db.session.get(Customer, customer.id),
            db.session.get(User, claimant.id),
            actor=db.session.get(User, claimant.id),
            reason="客户与公司业务匹配，计划持续跟进",
            followup_plan="本周电话确认需求，下周安排拜访",
        )
        return row

    def test_three_tabs_lock_reason_and_permission(self):
        customer = self._customer("LOCK", "D7锁定原因客户")
        gm_client = self._login(self.gm)
        body = gm_client.get("/crm/public?tab=claimable").get_data(as_text=True)
        self.assertIn("可认领", body)
        self.assertIn("已锁定（GM 可见）", body)
        self.assertIn("回收候选（有权限可见）", body)
        self.assertIn("锁定后员工不可见", body)
        self.assertIn('name="csrf_token"', body)

        gm_client.post(
            f"/crm/public/{customer.id}/lock",
            data={"reason": ""},
        )
        self.assertEqual(
            db.session.get(Customer, customer.id).pool_status,
            pool_rules.PUBLIC,
        )
        gm_client.post(
            f"/crm/public/{customer.id}/lock",
            data={"reason": "KEY_ACCOUNT"},
        )
        self.assertEqual(
            db.session.get(Customer, customer.id).pool_status,
            pool_rules.LOCKED,
        )
        locked_body = gm_client.get(
            "/crm/public?tab=locked"
        ).get_data(as_text=True)
        self.assertIn("D7锁定原因客户", locked_body)
        self.assertIn(f"/crm/public/{customer.id}/unlock", locked_body)

        staff_client = self._login(self.staff_a)
        self.assertEqual(
            staff_client.get("/crm/public?tab=locked").status_code,
            403,
        )

    def test_preview_uses_public_whitelist_only(self):
        customer = self._customer(
            "PREVIEW",
            "D7预览客户",
            pool_status=pool_rules.PUBLIC,
            industry="精密仪器",
            tax_no="91340000SECRETTAX",
            address="秘密地址88号",
            remark="内部秘密备注",
        )
        db.session.add(CustomerContact(
            customer_id=customer.id,
            name="秘密联系人",
            phone="13900001111",
            is_primary=True,
        ))
        db.session.commit()

        body = self._login(self.staff_a).get(
            "/crm/public?tab=claimable"
        ).get_data(as_text=True)
        for label in ("企业名称", "所在地区"):
            self.assertIn(label, body)
        preview_match = re.search(r"const previews = (\[.*?\]);", body)
        self.assertIsNotNone(preview_match)
        previews = json.loads(preview_match.group(1))
        self.assertNotIn("industry", previews[0])
        self.assertNotIn("source", previews[0])
        self.assertNotIn("reason_name", previews[0])
        self.assertNotIn("public_note", previews[0])
        for secret in (
            "91340000SECRETTAX",
            "秘密地址88号",
            "内部秘密备注",
            "秘密联系人",
            "13900001111",
        ):
            self.assertNotIn(secret, body)

    def test_withdraw_pending_claim_and_reject_other_user(self):
        customer = self._customer("WITHDRAW", "D7撤回客户")
        claim = self._claim(customer, self.staff_a)

        other_client = self._login(self.staff_b)
        self.assertEqual(
            other_client.post(
                f"/crm/public/claims/{claim.id}/withdraw"
            ).status_code,
            403,
        )

        client = self._login(self.staff_a)
        pool_body = client.get("/crm/public?tab=claimable").get_data(as_text=True)
        self.assertIn("撤回申请", pool_body)
        response = client.post(f"/crm/public/claims/{claim.id}/withdraw")
        self.assertEqual(response.status_code, 302)
        db.session.expire_all()
        self.assertEqual(
            db.session.get(CustomerClaim, claim.id).status,
            "cancelled",
        )
        self.assertEqual(
            db.session.get(Customer, customer.id).claim_status,
            pool_rules.CLAIM_STATUS_NONE,
        )
        self.assertIsNotNone(
            OpLog.query.filter_by(
                action="撤回认领",
                object_id=NO + "WITHDRAW",
            ).first()
        )

    def test_batch_returns_success_and_failure_and_only_success_gets_todo(self):
        first = self._customer("BATCH1", "D7批量成功客户")
        second = self._customer("BATCH2", "D7批量失败客户")
        first_claim = self._claim(first, self.staff_a)
        second_claim = self._claim(second, self.staff_a)

        broken = db.session.get(Customer, second.id)
        broken.pool_status = pool_rules.PRIVATE
        broken.owner_id = self.staff_b.id
        broken.owner_name = self.staff_b.real_name
        broken.dept_id = self.staff_b.dept_id
        broken.claim_status = pool_rules.CLAIM_STATUS_NONE
        db.session.commit()

        response = self._login(self.manager).post(
            "/crm/claims/batch",
            data={
                "action": "approve",
                "opinion": "同意认领",
                "claim_ids": [str(first_claim.id), str(second_claim.id)],
            },
            follow_redirects=True,
        )
        body = response.get_data(as_text=True)
        self.assertIn("批量审批完成：成功 1 条，失败 1 条", body)
        self.assertIn("D7批量成功客户", body)
        self.assertIn("D7批量失败客户", body)
        self.assertIn("客户已不在可认领的公共池状态", body)
        db.session.expire_all()
        self.assertEqual(
            db.session.get(CustomerClaim, first_claim.id).status,
            "approved",
        )
        self.assertEqual(
            db.session.get(CustomerClaim, second_claim.id).status,
            "pending",
        )
        todo_rows = NotificationLog.query.filter_by(
            event="claim.approved.first_followup",
            object_id=NO + "BATCH1",
            user_id=self.staff_a.id,
            channel="inapp",
        ).all()
        self.assertEqual(len(todo_rows), 1)
        self.assertFalse(NotificationLog.query.filter_by(
            event="claim.approved.first_followup",
            object_id=NO + "BATCH2",
        ).first())

    def test_approve_creates_first_followup_todo_and_ownership_flow(self):
        customer = self._customer("TODOFIRST", "D7首次跟进客户")
        claim = self._claim(customer, self.staff_a)
        response = self._login(self.manager).post(
            f"/crm/claims/{claim.id}/approve",
            data={"opinion": "同意认领"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        db.session.expire_all()
        fresh = db.session.get(Customer, customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(fresh.owner_id, self.staff_a.id)
        claim_flows = CustomerTransfer.query.filter_by(
            customer_id=customer.id,
            action=flow.ACTION_CLAIM,
        ).all()
        self.assertGreaterEqual(len(claim_flows), 1)
        self.assertTrue(any(
            row.note == "认领审批通过" for row in claim_flows
        ))
        todo = NotificationLog.query.filter_by(
            event="claim.approved.first_followup",
            object_id=customer.customer_no,
            user_id=self.staff_a.id,
        ).one()
        self.assertEqual(todo.channel, "inapp")
        self.assertEqual(todo.status, "pending")

    def test_reject_reason_required_and_history_shows_decision(self):
        customer = self._customer("HISTORY", "D7历史审批客户")
        claim = self._claim(customer, self.staff_a)
        client = self._login(self.manager)
        client.post(
            f"/crm/claims/{claim.id}/reject",
            data={"opinion": ""},
            follow_redirects=True,
        )
        db.session.expire_all()
        self.assertEqual(
            db.session.get(CustomerClaim, claim.id).status,
            "pending",
        )

        client.post(
            f"/crm/claims/{claim.id}/reject",
            data={"opinion": "跟进计划不完整"},
            follow_redirects=True,
        )
        db.session.expire_all()
        decided = db.session.get(CustomerClaim, claim.id)
        self.assertEqual(decided.status, "rejected")
        self.assertEqual(decided.opinion, "跟进计划不完整")
        body = client.get(
            "/crm/claims?tab=history"
        ).get_data(as_text=True)
        self.assertIn("跟进计划不完整", body)
        self.assertIn("已驳回", body)
        self.assertIn("D7部门经理", body)

    def test_claim_context_and_cross_department_post_403(self):
        customer = self._customer("SCOPE", "D7跨部门客户")
        claim = self._claim(customer, self.staff_a)
        other_staff_body = self._login(self.staff_b).get(
            "/crm/claims?tab=pending"
        ).get_data(as_text=True)
        self.assertNotIn("D7跨部门客户", other_staff_body)

        manager_body = self._login(self.manager).get(
            "/crm/claims?tab=pending"
        ).get_data(as_text=True)
        self.assertIn("D7跨部门客户", manager_body)
        self.assertIn("审批上下文", manager_body)
        self.assertIn("申请人", manager_body)
        self.assertIn("申请部门", manager_body)
        self.assertIn("风险提示", manager_body)
        self.assertIn("重复客户", manager_body)
        self.assertIn("跨部门", manager_body)
        self.assertIn("锁定", manager_body)

        gm_body = self._login(self.gm).get(
            "/crm/claims?tab=pending"
        ).get_data(as_text=True)
        self.assertIn("D7跨部门客户", gm_body)

        response = self._login(self.other_manager).post(
            f"/crm/claims/{claim.id}/approve",
            data={"opinion": "越权同意"},
        )
        self.assertEqual(response.status_code, 403)
        db.session.expire_all()
        self.assertEqual(
            db.session.get(CustomerClaim, claim.id).status,
            "pending",
        )

    def test_claim_post_requires_csrf_and_form_includes_token(self):
        customer = self._customer("CSRF", "D7CSRF客户")
        csrf_app = create_app()
        csrf_app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)
        with csrf_app.app_context():
            from flask import g

            g.pop("_login_user", None)
            client = csrf_app.test_client()
            with client.session_transaction() as csrf_session:
                csrf_session.clear()
                csrf_session["_user_id"] = str(self.staff_a.id)
                csrf_session["_fresh"] = True
            page = client.get("/crm/public?tab=claimable").get_data(as_text=True)
            with client.session_transaction() as csrf_session:
                self.assertTrue(csrf_session.get("csrf_token"))
            match = re.search(
                r'name="csrf_token"\s+value="([^"]+)"',
                page,
            )
            self.assertIsNotNone(match)
            no_token = client.post(f"/crm/public/{customer.id}/claim")
            self.assertEqual(no_token.status_code, 400)
            with_token = client.post(
                f"/crm/public/{customer.id}/claim",
                data={
                    "csrf_token": match.group(1),
                    "reason": "客户与公司业务高度匹配",
                    "followup_plan": "本周联系并确认采购时间",
                },
            )
            self.assertEqual(
                with_token.status_code,
                302,
                with_token.get_data(as_text=True)[:500],
            )
            db.session.expire_all()
            stored_claim = CustomerClaim.query.filter_by(
                customer_id=customer.id
            ).one()
            self.assertEqual(stored_claim.reason, "客户与公司业务高度匹配")
            self.assertEqual(stored_claim.followup_plan, "本周联系并确认采购时间")
            db.session.remove()

    def test_claim_form_collects_reason_and_followup_plan(self):
        customer = self._customer("FORM", "D7认领说明客户")
        body = self._login(self.staff_a).get(
            "/crm/public?tab=claimable"
        ).get_data(as_text=True)
        self.assertIn('name="reason"', body)
        self.assertIn('name="followup_plan"', body)
        self.assertIn("认领理由", body)
        self.assertIn("预计跟进计划", body)
        self.assertIn('<details class="reject-pop claim-pop">', body)
        self.assertIn('<summary class="btn sm">认领</summary>', body)


if __name__ == "__main__":
    unittest.main()
