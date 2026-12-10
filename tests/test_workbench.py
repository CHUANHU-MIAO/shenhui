"""今日工作台 / 审批中心专项测试。

覆盖：页面可访问、四张数字卡、角色可见性、行内同意/驳回（驳回必填原因）、
批量同意的成功/失败清单、越权 POST 403、站内待办已读隔离。

独立 PostgreSQL 库 runtime_d7_workbench，不污染其他测试库。
"""
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d7_workbench")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import (DEPT_MANAGER, GENERAL_MANAGER, STAFF, SUPER_ADMIN)  # noqa: E402
from extensions import db  # noqa: E402
from models import (Contract, ContractStatusLog, Customer, CustomerClaim,
                    CustomerFollowup, CustomerFollowupPlan,
                    CustomerRecycleCandidate,
                    CustomerReleaseRequest, CustomerTransfer, Dept,
                    InvoiceContract, NotificationLog, Payment, Permission,
                    Role, User, set_setting)  # noqa: E402

NO_PREFIX = "WB-"


class WorkbenchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with cls.app.app_context():
            init_db()
            cls._seed()

    @classmethod
    def _seed(cls):
        # 本文件独占 runtime_d7_workbench，先清干净业务数据，避免重复运行叠加。
        cls._clean_rows()
        set_setting("crm_sales_depts", "")
        set_setting("crm_stale_days", "30")
        db.session.commit()

        def role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.flush()
            return row

        def dept(name):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, sort=120)
                db.session.add(row)
                db.session.flush()
            return row

        cls.staff_role = role(STAFF)
        cls.manager_role = role(DEPT_MANAGER)
        cls.gm_role = role(GENERAL_MANAGER)
        cls.super_role = role(SUPER_ADMIN)

        cls.dept_a = dept("WB销售一部")
        cls.dept_b = dept("WB销售二部")
        for d in (cls.dept_a, cls.dept_b):
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=d.id, module="customer", action=action).first()
                if row is None:
                    db.session.add(Permission(
                        dept_id=d.id, module="customer", action=action, allowed=True))
                else:
                    row.allowed = True
        db.session.flush()

        def user(username, real_name, dept_row, role_row):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, password_hash="x")
                db.session.add(row)
            row.real_name = real_name
            row.dept_id = dept_row.id
            row.role_id = role_row.id
            row.status = "启用"
            row.must_change_password = False
            db.session.flush()
            return row

        cls.staff_a = user("wb_staff_a", "工作台员工甲", cls.dept_a, cls.staff_role)
        cls.staff_b = user("wb_staff_b", "工作台员工乙", cls.dept_a, cls.staff_role)
        cls.outside = user("wb_outside", "工作台外部门员工", cls.dept_b, cls.staff_role)
        cls.manager = user("wb_manager", "工作台部门经理", cls.dept_a, cls.manager_role)
        cls.gm = user("wb_gm", "工作台总经理", cls.dept_a, cls.gm_role)
        cls.super_user = user("wb_super", "工作台超管", cls.dept_a, cls.super_role)
        db.session.commit()

        cls.ids = {
            "staff_a": cls.staff_a.id,
            "staff_b": cls.staff_b.id,
            "outside": cls.outside.id,
            "manager": cls.manager.id,
            "gm": cls.gm.id,
            "super": cls.super_user.id,
        }

    @classmethod
    def _clean_rows(cls):
        # 先清掉可能指向 WB-* 客户的合同链（单进程连跑多个测试文件时，
        # 其他用例可能把第一条客户写进合同；本库是本文件独占库，可安全清理）。
        wb_ids = [
            row[0] for row in db.session.query(Customer.id).filter(
                Customer.customer_no.like(f"{NO_PREFIX}%")).all()
        ]
        if wb_ids:
            contract_ids = [
                row[0] for row in db.session.query(Contract.id).filter(
                    Contract.customer_id.in_(wb_ids)).all()
            ]
            if contract_ids:
                InvoiceContract.query.filter(
                    InvoiceContract.contract_id.in_(contract_ids)).delete(
                    synchronize_session=False)
                Payment.query.filter(
                    Payment.contract_id.in_(contract_ids)).delete(
                    synchronize_session=False)
                ContractStatusLog.query.filter(
                    ContractStatusLog.contract_id.in_(contract_ids)).delete(
                    synchronize_session=False)
                Contract.query.filter(Contract.id.in_(contract_ids)).delete(
                    synchronize_session=False)
        CustomerClaim.query.delete()
        CustomerReleaseRequest.query.delete()
        CustomerRecycleCandidate.query.delete()
        CustomerFollowupPlan.query.delete()
        CustomerFollowup.query.delete()
        CustomerTransfer.query.delete()
        NotificationLog.query.delete()
        Customer.query.filter(Customer.customer_no.like(f"{NO_PREFIX}%")).delete(
            synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._clean_rows()
        self.client = self.app.test_client()

    # ------------------------------------------------------------ helpers

    def login(self, key):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.ids[key])
            sess["_fresh"] = True

    def _user(self, key):
        return db.session.get(User, self.ids[key])

    def _customer(self, no, name, owner=None, *, pool="private", dept_id=None,
                  tax_no=None, region_code="130400",
                  last_followup_at=None):
        user = self._user(owner) if owner else None
        if tax_no is None:
            tax_no = f"TAX-{no}"
        customer = Customer(
            customer_no=no,
            name=name,
            owner_id=user.id if user else None,
            owner_name=user.real_name if user else None,
            pool_status=pool,
            pool="public" if pool in ("public", "locked") else "private",
            dept_id=dept_id if dept_id is not None else (
                user.dept_id if user and pool == "private" else None),
            tax_no=tax_no,
            region_code=region_code,
            last_followup_at=last_followup_at,
        )
        db.session.add(customer)
        db.session.commit()
        return customer.id

    def _claim(self, customer_id, claimant_id):
        claimant = db.session.get(User, claimant_id)
        row = CustomerClaim(
            customer_id=customer_id,
            claimant_id=claimant_id,
            claimant_name=claimant.real_name,
            status="pending",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _release(self, customer_id, applicant_id):
        row = CustomerReleaseRequest(
            customer_id=customer_id,
            applicant_id=applicant_id,
            reason_code="LONG_NO_DEAL",
            note="工作台测试释放申请",
            status="pending",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _followup(self, customer_id, user_id, next_at, content="工作台测试跟进"):
        row = CustomerFollowup(
            customer_id=customer_id,
            follow_date=date.today() - timedelta(days=3),
            way="电话",
            content=content,
            next_at=next_at,
            next_date=next_at.date() if next_at else None,
            user_id=user_id,
            owner_id=user_id,
            status="active",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _notification(self, user_id, event, customer_no):
        row = NotificationLog(
            user_id=user_id,
            channel="inapp",
            event=event,
            object_type="customer",
            object_id=customer_no,
            status="pending",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _recycle(self, customer_id):
        row = CustomerRecycleCandidate(
            customer_id=customer_id,
            trigger_type="lead_overdue",
            due_at=datetime.now() - timedelta(days=2),
            review_result="pending",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _claim_status(self, claim_id):
        return db.session.get(CustomerClaim, claim_id).status

    def _release_status(self, request_id):
        return db.session.get(CustomerReleaseRequest, request_id).status

    # ------------------------------------------------------------ tests

    def test_page_accessible_and_number_cards(self):
        with self.app.app_context():
            recent = datetime.now() - timedelta(days=2)
            due_customer = self._customer(
                "WB-CARD-1", "卡片待跟进客户", owner="staff_a",
                last_followup_at=recent)
            self._followup(due_customer, self.ids["staff_a"],
                           datetime.now() - timedelta(days=1), "回访已超期")
            public_customer = self._customer(
                "WB-CARD-2", "卡片公共客户", pool="public")
            public_no = db.session.get(Customer, public_customer).customer_no
            self._claim(public_customer, self.ids["staff_a"])
            self._customer(
                "WB-CARD-3", "卡片停滞客户", owner="staff_a",
                last_followup_at=datetime.now() - timedelta(days=45))
            self._notification(self.ids["staff_a"], "claim.submitted", public_no)

        self.login("staff_a")
        resp = self.client.get("/workbench")
        html = resp.get_data(as_text=True)

        self.assertEqual(resp.status_code, 200)
        self.assertIn("工作台", html)
        self.assertIn('id="wb-card-followups" data-count="1"', html)
        # 员工提交的认领只能在「我发起的」中跟踪，不进入「待我处理」。
        self.assertIn('id="wb-card-approvals" data-count="0"', html)
        self.assertIn('id="wb-card-unread" data-count="1"', html)
        self.assertIn('id="wb-card-stale" data-count="1"', html)

    def test_role_visibility_for_approvals(self):
        with self.app.app_context():
            ca = self._customer("WB-VIS-A", "可见性认领A", pool="public")
            cb = self._customer("WB-VIS-B", "可见性认领B", pool="public")
            self._claim(ca, self.ids["staff_a"])
            self._claim(cb, self.ids["outside"])

            ra = self._customer("WB-VIS-RA", "可见性释放A", owner="staff_a")
            rb = self._customer("WB-VIS-RB", "可见性释放B", owner="outside")
            self._release(ra, self.ids["staff_a"])
            self._release(rb, self.ids["outside"])

            rec_a = self._customer("WB-VIS-RCA", "可见性回收A", owner="staff_a")
            rec_b = self._customer("WB-VIS-RCB", "可见性回收B", owner="outside")
            self._recycle(rec_a)
            self._recycle(rec_b)

        self.login("staff_a")
        mine_html = self.client.get(
            "/workbench?tab=approvals&scope=mine"
        ).get_data(as_text=True)
        self.assertNotIn("可见性认领A", mine_html)
        self.assertNotIn("可见性释放A", mine_html)
        self.assertIn("暂无需要我处理的审批", mine_html)

        html = self.client.get(
            "/workbench?tab=approvals&scope=submitted"
        ).get_data(as_text=True)
        self.assertIn("可见性认领A", html)
        self.assertIn("可见性释放A", html)
        self.assertNotIn("可见性认领B", html)
        self.assertNotIn("可见性释放B", html)
        self.assertNotIn("可见性回收A", html)  # 员工看不到回收候选
        self.assertNotIn("进入回收复核", html)

        self.login("manager")
        html = self.client.get("/workbench?tab=approvals").get_data(as_text=True)
        self.assertIn("可见性认领A", html)
        self.assertIn("可见性释放A", html)
        self.assertIn("可见性回收A", html)
        self.assertNotIn("可见性认领B", html)
        self.assertNotIn("可见性释放B", html)
        self.assertNotIn("可见性回收B", html)

        self.login("gm")
        html = self.client.get("/workbench?tab=approvals").get_data(as_text=True)
        for name in ("可见性认领A", "可见性认领B", "可见性释放A",
                     "可见性释放B", "可见性回收A", "可见性回收B"):
            self.assertIn(name, html)

    def test_inline_claim_approve_and_reject_requires_reason(self):
        with self.app.app_context():
            c1 = self._customer("WB-CL-1", "行内认领客户一", pool="public")
            c2 = self._customer("WB-CL-2", "行内认领客户二", pool="public")
            claim1 = self._claim(c1, self.ids["staff_a"])
            claim2 = self._claim(c2, self.ids["staff_b"])

        self.login("manager")
        resp = self.client.post(
            f"/workbench/claims/{claim1}/decide",
            data={"action": "approve", "opinion": "同意认领"},
        )
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(self._claim_status(claim1), "approved")
            customer = db.session.get(Customer, c1)
            self.assertEqual(customer.pool_status, "private")
            self.assertEqual(customer.owner_id, self.ids["staff_a"])

        resp = self.client.post(
            f"/workbench/claims/{claim2}/decide",
            data={"action": "reject", "opinion": ""},
        )
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(self._claim_status(claim2), "pending")

        resp = self.client.post(
            f"/workbench/claims/{claim2}/decide",
            data={"action": "reject", "opinion": "材料不足"},
        )
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(self._claim_status(claim2), "rejected")
            self.assertEqual(db.session.get(Customer, c2).pool_status, "public")

    def test_inline_release_approve_and_reject(self):
        with self.app.app_context():
            ca = self._customer("WB-REL-A", "行内释放客户A", owner="staff_a")
            cb = self._customer("WB-REL-B", "行内释放客户B", owner="staff_b")
            rel_a = self._release(ca, self.ids["staff_a"])
            rel_b = self._release(cb, self.ids["staff_b"])

        self.login("manager")
        resp = self.client.post(
            f"/workbench/release-requests/{rel_a}/decide",
            data={"decision": "approve", "opinion": "同意释放"},
        )
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(self._release_status(rel_a), "approved")
            customer = db.session.get(Customer, ca)
            self.assertEqual(customer.pool_status, "public")
            self.assertIsNone(customer.owner_id)

        resp = self.client.post(
            f"/workbench/release-requests/{rel_b}/decide",
            data={"decision": "reject", "opinion": "再维护一个季度"},
        )
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(self._release_status(rel_b), "rejected")
            self.assertEqual(db.session.get(Customer, cb).owner_id, self.ids["staff_b"])

    def test_batch_approve_returns_success_and_failure_lists(self):
        with self.app.app_context():
            ok_customer = self._customer("WB-BAT-OK", "批量同意客户", pool="public")
            bad_customer = self._customer("WB-BAT-NO", "批量越权客户", pool="public")
            ok_claim = self._claim(ok_customer, self.ids["staff_a"])
            bad_claim = self._claim(bad_customer, self.ids["outside"])

        self.login("manager")
        resp = self.client.post(
            "/workbench/claims/batch-approve",
            data={"claim_ids": [str(ok_claim), str(bad_claim)]},
        )
        html = resp.get_data(as_text=True)

        self.assertEqual(resp.status_code, 200)
        self.assertIn("批量同意结果", html)
        self.assertIn("成功 1 条", html)
        self.assertIn("失败 1 条", html)
        self.assertIn("批量同意客户", html)
        self.assertIn("批量越权客户", html)
        self.assertIn("无权审批该认领申请", html)
        with self.app.app_context():
            self.assertEqual(self._claim_status(ok_claim), "approved")
            self.assertEqual(self._claim_status(bad_claim), "pending")

    def test_cross_scope_posts_return_403(self):
        with self.app.app_context():
            claim_customer = self._customer("WB-403-CL", "越权认领客户", pool="public")
            claim_id = self._claim(claim_customer, self.ids["staff_a"])
            release_customer = self._customer(
                "WB-403-REL", "越权释放客户", owner="outside")
            release_id = self._release(release_customer, self.ids["outside"])

        # 员工不能审批认领（即使是自己的申请）
        self.login("staff_a")
        resp = self.client.post(
            f"/workbench/claims/{claim_id}/decide",
            data={"action": "approve", "opinion": "自己批自己"},
        )
        self.assertEqual(resp.status_code, 403)
        with self.app.app_context():
            self.assertEqual(self._claim_status(claim_id), "pending")

        # 一部经理不能审批二部客户的释放申请
        self.login("manager")
        resp = self.client.post(
            f"/workbench/release-requests/{release_id}/decide",
            data={"decision": "approve", "opinion": "跨部门"},
        )
        self.assertEqual(resp.status_code, 403)
        with self.app.app_context():
            self.assertEqual(self._release_status(release_id), "pending")

    def test_notification_mark_read_is_own_only(self):
        with self.app.app_context():
            customer_id = self._customer("WB-NOTI", "待办客户", owner="staff_a")
            no = db.session.get(Customer, customer_id).customer_no
            own_id = self._notification(self.ids["staff_a"], "claim.submitted", no)
            other_id = self._notification(self.ids["staff_b"], "claim.submitted", no)

        self.login("staff_a")
        resp = self.client.post(f"/workbench/notifications/{own_id}/read")
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(NotificationLog, own_id).read_at)

        resp = self.client.post(f"/workbench/notifications/{other_id}/read")
        self.assertEqual(resp.status_code, 404)
        with self.app.app_context():
            self.assertIsNone(db.session.get(NotificationLog, other_id).read_at)


if __name__ == "__main__":
    unittest.main()
