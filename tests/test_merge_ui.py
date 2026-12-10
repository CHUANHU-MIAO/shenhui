"""客户 360 合并入口、预览与确认规则测试。"""
import re
import sys
import unittest
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402


setup_env("runtime_d8_merge")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Contract,
    Customer,
    CustomerFollowup,
    CustomerRelation,
    Dept,
    OpLog,
    Permission,
    Role,
    User,
)


NO = "D8-MERGE-"
SEARCH_MARK = "D8合并UI"


class MergeUiTest(unittest.TestCase):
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
    def _seed(cls):
        staff_role = cls._role("员工")
        super_role = cls._role("超级管理员")
        dept = Dept.query.filter_by(name="D8客户合并部").first()
        if dept is None:
            dept = Dept(name="D8客户合并部", dept_type="sales", sort=188)
            db.session.add(dept)
            db.session.flush()
        for action in ("view", "edit"):
            permission = Permission.query.filter_by(
                dept_id=dept.id, module="customer", action=action
            ).first()
            if permission is None:
                permission = Permission(
                    dept_id=dept.id,
                    module="customer",
                    action=action,
                    allowed=True,
                )
                db.session.add(permission)
            else:
                permission.allowed = True

        def ensure_user(username, real_name, role):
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

        cls.staff = ensure_user("d8_merge_staff", "D8合并员工", staff_role)
        cls.other_staff = ensure_user(
            "d8_merge_other", "D8合并次客户负责人", staff_role
        )
        cls.super_admin = ensure_user(
            "d8_merge_super", "D8合并超管", super_role
        )
        cls.dept_id = dept.id
        cls.staff_id = cls.staff.id
        cls.other_staff_id = cls.other_staff.id
        cls.super_admin_id = cls.super_admin.id
        db.session.commit()

    @classmethod
    def _clean(cls):
        ids = [
            row.id
            for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        if ids:
            CustomerRelation.query.filter(
                CustomerRelation.customer_a_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerRelation.query.filter(
                CustomerRelation.customer_b_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Contract.query.filter(
                Contract.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(ids)
            ).delete(synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like(NO + "%")).delete(
            synchronize_session=False
        )
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()

    def tearDown(self):
        db.session.rollback()

    def customer(self, suffix, name, owner_id=None, stage="线索"):
        owner_id = owner_id or self.staff_id
        owner = db.session.get(User, owner_id)
        row = Customer(
            customer_no=NO + suffix,
            name=name,
            std_name=name,
            owner_id=owner.id,
            owner_name=owner.real_name,
            dept_id=self.dept_id,
            pool_status=pool_rules.PRIVATE,
            stage=stage,
            created_by_id=self.staff_id,
        )
        db.session.add(row)
        db.session.flush()
        return row

    def pair(self):
        primary = self.customer(
            "PRIMARY", SEARCH_MARK + "主客户", stage="意向"
        )
        secondary = self.customer(
            "SECONDARY",
            SEARCH_MARK + "重复客户",
            owner_id=self.other_staff_id,
            stage="成交",
        )
        db.session.commit()
        return primary, secondary

    def _login(self, user_id):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user_id)
            session["_fresh"] = True
        return client

    def fresh(self, customer_id):
        db.session.expire_all()
        return db.session.get(Customer, customer_id)

    def test_non_admin_has_no_entry_and_direct_access_is_403(self):
        primary, secondary = self.pair()
        client = self._login(self.staff_id)
        detail = client.get(f"/customers/{primary.id}")
        self.assertEqual(detail.status_code, 200)
        body = detail.get_data(as_text=True)
        merge_url = f"/customers/{primary.id}/merge"
        self.assertNotIn("合并客户", body)
        self.assertNotIn(f'href="{merge_url}"', body)

        self.assertEqual(client.get(merge_url).status_code, 403)
        self.assertEqual(
            client.post(
                merge_url,
                data={
                    "secondary_id": str(secondary.id),
                    "reason": "越权合并",
                    "confirm": "1",
                },
            ).status_code,
            403,
        )
        self.assertFalse(self.fresh(secondary.id).is_deleted)

    def test_admin_sees_entry_and_can_open_merge_page(self):
        primary, _secondary = self.pair()
        client = self._login(self.super_admin_id)
        detail = client.get(f"/customers/{primary.id}")
        self.assertEqual(detail.status_code, 200)
        body = detail.get_data(as_text=True)
        merge_url = f"/customers/{primary.id}/merge"
        self.assertIn(f'href="{merge_url}"', body)
        self.assertIn("⚠ 危险 · 不可撤销", body)

        page = client.get(merge_url)
        self.assertEqual(page.status_code, 200)
        page_body = page.get_data(as_text=True)
        self.assertIn("合并不可撤销", page_body)
        self.assertIn("保留当前客户为主记录", page_body)
        self.assertIn("客户名称或客户编号", page_body)
        self.assertIn('id="mergeCandidates"', page_body)

    def test_candidate_search_excludes_self_and_shows_impact_counts(self):
        primary, secondary = self.pair()
        related = self.customer(
            "RELATED", SEARCH_MARK + "关联对象", stage="意向"
        )
        db.session.add(Contract(
            contract_no=NO + "CONTRACT-1",
            name="D8合并影响合同",
            customer_id=secondary.id,
            status="active",
        ))
        for index in range(2):
            db.session.add(CustomerFollowup(
                customer_id=secondary.id,
                follow_date=date.today(),
                way="电话",
                content=f"D8合并影响跟进 {index + 1}",
                status="active",
                user_id=self.other_staff_id,
                owner_id=self.other_staff_id,
                owner_name="D8合并次客户负责人",
            ))
        db.session.add(CustomerRelation(
            customer_a_id=min(secondary.id, related.id),
            customer_b_id=max(secondary.id, related.id),
            relation_desc="D8合并影响关联",
            status="active",
        ))
        db.session.commit()

        response = self._login(self.super_admin_id).get(
            f"/customers/{primary.id}/merge",
            query_string={"q": SEARCH_MARK},
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        candidates = body[
            body.index('id="mergeCandidates"'):body.index("</section>", body.index('id="mergeCandidates"'))
        ]
        self.assertNotIn(primary.customer_no, candidates)
        self.assertIn(secondary.customer_no, candidates)
        row_match = re.search(
            rf'<tr[^>]*data-customer-no="{re.escape(secondary.customer_no)}".*?</tr>',
            candidates,
            re.S,
        )
        self.assertIsNotNone(row_match)
        row = row_match.group(0)
        self.assertIn('data-impact="contracts">1</b>', row)
        self.assertIn('data-impact="followups">2</b>', row)
        self.assertIn('data-impact="relations">1</b>', row)

    def test_missing_reason_or_confirmation_is_rejected(self):
        primary, secondary = self.pair()
        client = self._login(self.super_admin_id)
        merge_url = f"/customers/{primary.id}/merge"

        no_reason = client.post(
            merge_url,
            data={
                "secondary_id": str(secondary.id),
                "reason": "",
                "confirm": "1",
            },
        )
        self.assertEqual(no_reason.status_code, 400)
        self.assertIn("请填写合并原因", no_reason.get_data(as_text=True))

        no_confirm = client.post(
            merge_url,
            data={
                "secondary_id": str(secondary.id),
                "reason": "名称与税号均相同",
            },
        )
        self.assertEqual(no_confirm.status_code, 400)
        self.assertIn("请勾选不可撤销确认", no_confirm.get_data(as_text=True))
        self.assertFalse(self.fresh(secondary.id).is_deleted)

    def test_successful_merge_keeps_primary_and_hides_secondary(self):
        primary, secondary = self.pair()
        db.session.add(CustomerFollowup(
            customer_id=secondary.id,
            follow_date=date.today(),
            way="走访",
            content="D8合并后应迁移到主记录的进展",
            status="active",
            user_id=self.other_staff_id,
            owner_id=self.other_staff_id,
            owner_name="D8合并次客户负责人",
        ))
        db.session.commit()
        secondary_id = secondary.id
        primary_id = primary.id

        client = self._login(self.super_admin_id)
        response = client.post(
            f"/customers/{primary_id}/merge",
            data={
                "secondary_id": str(secondary_id),
                "reason": "名称与税号均为同一主体",
                "confirm": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        primary_row = self.fresh(primary_id)
        secondary_row = self.fresh(secondary_id)
        self.assertFalse(primary_row.is_deleted)
        self.assertTrue(secondary_row.is_deleted)
        self.assertEqual(
            CustomerFollowup.query.filter_by(customer_id=primary_id).count(), 1
        )
        audit = OpLog.query.filter_by(
            action="客户合并确认", object_id=primary_row.customer_no
        ).one()
        self.assertIn("名称与税号均为同一主体", audit.detail)
        self.assertEqual(client.get(f"/customers/{secondary_id}").status_code, 404)
        self.assertEqual(client.get(f"/customers/{primary_id}").status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
