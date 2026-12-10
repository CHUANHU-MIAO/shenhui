"""D9 客户合并扩展：合同、联系人、关联、附件与待办申请前置校验。"""
import sys
import unittest
from datetime import date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402


setup_env("runtime_d9_merge")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Attachment,
    Contract,
    Customer,
    CustomerClaim,
    CustomerCoOwner,
    CustomerContact,
    CustomerFollowup,
    CustomerRelation,
    CustomerReleaseRequest,
    CustomerStageHistory,
    CustomerTransferRequest,
    Dept,
    OpLog,
    Role,
    User,
    set_setting,
)
from services import customer_service as svc  # noqa: E402


NO = "D9-MERGE-"


class MergeExtensionTest(unittest.TestCase):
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
        super_role = cls._role(SUPER_ADMIN)
        dept = Dept.query.filter_by(name="D9合并扩展部").first()
        if dept is None:
            dept = Dept(name="D9合并扩展部", dept_type="sales", sort=199)
            db.session.add(dept)
            db.session.flush()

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

        cls.staff = ensure_user("d9_merge_staff", "D9合并员工", staff_role)
        cls.other_staff = ensure_user(
            "d9_merge_other", "D9合并其他员工", staff_role)
        cls.admin = ensure_user("d9_merge_admin", "D9合并管理员", super_role)
        cls.dept_id = dept.id
        db.session.commit()

    @classmethod
    def _clean(cls):
        ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")).all()
        ]
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerReleaseRequest.query.filter(
                CustomerReleaseRequest.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerTransferRequest.query.filter(
                CustomerTransferRequest.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerRelation.query.filter(
                CustomerRelation.customer_a_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerRelation.query.filter(
                CustomerRelation.customer_b_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerContact.query.filter(
                CustomerContact.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Contract.query.filter(
                Contract.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerStageHistory.query.filter(
                CustomerStageHistory.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Attachment.query.filter(
                Attachment.biz_type == "customer",
                Attachment.biz_id.in_(ids),
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(ids)
            ).delete(synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like(NO + "%")).delete(
            synchronize_session=False)
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()
        set_setting("crm_relation_max", "20")
        db.session.commit()

    def tearDown(self):
        db.session.rollback()

    def customer(self, suffix, name):
        row = Customer(
            customer_no=NO + suffix,
            name=NO + name,
            std_name=NO + name,
            owner_id=self.staff.id,
            owner_name=self.staff.real_name,
            dept_id=self.dept_id,
            pool_status="private",
            stage="线索",
            created_by_id=self.staff.id,
        )
        db.session.add(row)
        db.session.flush()
        return row

    def pair(self):
        primary = self.customer("PRIMARY", "合并主记录")
        secondary = self.customer("SECONDARY", "合并从记录")
        db.session.commit()
        return primary, secondary

    def fresh(self, model, row_id):
        db.session.expire_all()
        return db.session.get(model, row_id)

    def test_contract_contact_relation_attachment_move_and_snapshot_stays(self):
        primary, secondary = self.pair()
        related = self.customer("RELATED", "关联客户")
        contract = Contract(
            contract_no=NO + "CONTRACT-1",
            name="D9合并合同",
            customer_id=secondary.id,
            counterparty="签约时客户名称",
            party_snapshot='{"name":"签约时客户名称","tax_no":"OLD-TAX"}',
            snapshot_at=datetime(2026, 1, 2, 3, 4, 5),
        )
        contact = CustomerContact(
            customer_id=secondary.id, name="D9联系人", is_primary=False)
        relation = CustomerRelation(
            customer_a_id=min(secondary.id, related.id),
            customer_b_id=max(secondary.id, related.id),
            relation_desc="D9业务关联",
            status="active",
        )
        attachment = Attachment(
            biz_type="customer",
            biz_id=secondary.id,
            original_name="d9.txt",
            storage_path="d9/merge.txt",
        )
        db.session.add_all([contract, contact, relation, attachment])
        db.session.commit()
        contract_id, contact_id, relation_id, attachment_id = (
            contract.id, contact.id, relation.id, attachment.id)
        snapshot = contract.party_snapshot

        result = svc.merge_customers(primary, secondary, self.admin)

        self.assertEqual(result.id, primary.id)
        self.assertEqual(result.merge_summary["contracts"], 1)
        self.assertEqual(result.merge_summary["contacts"], 1)
        self.assertEqual(result.merge_summary["relations"], 1)
        self.assertEqual(result.merge_summary["relations_skipped"], 0)
        self.assertEqual(result.merge_summary["attachments"], 1)
        moved_contract = self.fresh(Contract, contract_id)
        self.assertEqual(moved_contract.customer_id, primary.id)
        self.assertEqual(moved_contract.counterparty, "签约时客户名称")
        self.assertEqual(moved_contract.party_snapshot, snapshot)
        self.assertEqual(
            self.fresh(CustomerContact, contact_id).customer_id, primary.id)
        self.assertEqual(
            self.fresh(Attachment, attachment_id).biz_id, primary.id)
        moved_relation = self.fresh(CustomerRelation, relation_id)
        self.assertIn(primary.id, (
            moved_relation.customer_a_id, moved_relation.customer_b_id))
        self.assertNotIn(secondary.id, (
            moved_relation.customer_a_id, moved_relation.customer_b_id))
        self.assertTrue(self.fresh(Customer, secondary.id).is_deleted)

    def test_secondary_primary_contact_is_demoted_when_primary_exists(self):
        primary, secondary = self.pair()
        db.session.add_all([
            CustomerContact(
                customer_id=primary.id, name="主记录主联系人", is_primary=True),
            CustomerContact(
                customer_id=secondary.id, name="从记录主联系人", is_primary=True),
        ])
        db.session.commit()

        svc.merge_customers(primary, secondary, self.admin)

        contacts = CustomerContact.query.filter_by(customer_id=primary.id).all()
        by_name = {row.name: row.is_primary for row in contacts}
        self.assertTrue(by_name["主记录主联系人"])
        self.assertFalse(by_name["从记录主联系人"])

    def test_relation_self_and_duplicate_conflicts_are_skipped_and_reported(self):
        primary, secondary = self.pair()
        duplicate_other = self.customer("DUP-OTHER", "重复关联对方")
        moved_other = self.customer("MOVED-OTHER", "可迁移关联对方")
        db.session.add_all([
            CustomerRelation(
                customer_a_id=min(primary.id, duplicate_other.id),
                customer_b_id=max(primary.id, duplicate_other.id),
                relation_desc="主记录已有关系",
                status="active",
            ),
            CustomerRelation(
                customer_a_id=min(secondary.id, duplicate_other.id),
                customer_b_id=max(secondary.id, duplicate_other.id),
                relation_desc="从记录重复关系",
                status="active",
            ),
            CustomerRelation(
                customer_a_id=min(primary.id, secondary.id),
                customer_b_id=max(primary.id, secondary.id),
                relation_desc="主从记录互相关联",
                status="active",
            ),
            CustomerRelation(
                customer_a_id=min(secondary.id, moved_other.id),
                customer_b_id=max(secondary.id, moved_other.id),
                relation_desc="可迁移关系",
                status="active",
            ),
        ])
        db.session.commit()

        result = svc.merge_customers(primary, secondary, self.admin)

        self.assertEqual(result.merge_summary["relations"], 1)
        self.assertEqual(result.merge_summary["relations_skipped"], 2)
        conflicts = "\n".join(result.merge_summary["relation_conflicts"])
        self.assertIn("自关联", conflicts)
        self.assertIn("重复对", conflicts)
        active_to_duplicate = CustomerRelation.query.filter(
            CustomerRelation.status == "active",
            CustomerRelation.customer_a_id == min(primary.id, duplicate_other.id),
            CustomerRelation.customer_b_id == max(primary.id, duplicate_other.id),
        ).count()
        self.assertEqual(active_to_duplicate, 1)
        active_to_moved = CustomerRelation.query.filter(
            CustomerRelation.status == "active",
            CustomerRelation.customer_a_id == min(primary.id, moved_other.id),
            CustomerRelation.customer_b_id == max(primary.id, moved_other.id),
        ).count()
        self.assertEqual(active_to_moved, 1)
        audit = OpLog.query.filter_by(
            action="合并客户", object_id=primary.customer_no).one()
        self.assertIn("关联 1（跳过 2）", audit.detail)
        self.assertIn("自关联", audit.detail)
        self.assertIn("重复对", audit.detail)

    def test_relation_over_limit_is_skipped_and_reported(self):
        set_setting("crm_relation_max", "1")
        db.session.commit()
        primary, secondary = self.pair()
        existing_other = self.customer("LIMIT-EXISTING", "已有关联对象")
        incoming_other = self.customer("LIMIT-INCOMING", "超限关联对象")
        db.session.add_all([
            CustomerRelation(
                customer_a_id=min(primary.id, existing_other.id),
                customer_b_id=max(primary.id, existing_other.id),
                relation_desc="已达到上限的关联",
                status="active",
            ),
            CustomerRelation(
                customer_a_id=min(secondary.id, incoming_other.id),
                customer_b_id=max(secondary.id, incoming_other.id),
                relation_desc="应被上限阻止迁移的关联",
                status="active",
            ),
        ])
        db.session.commit()

        result = svc.merge_customers(primary, secondary, self.admin)

        self.assertEqual(result.merge_summary["relations"], 0)
        self.assertEqual(result.merge_summary["relations_skipped"], 1)
        self.assertIn("超过 1 条有效关联上限",
                      "\n".join(result.merge_summary["relation_conflicts"]))
        audit = OpLog.query.filter_by(
            action="合并客户", object_id=primary.customer_no).one()
        self.assertIn("关联 0（跳过 1）", audit.detail)
        self.assertIn("超过 1 条有效关联上限", audit.detail)

    def test_pending_applications_block_merge_until_resolved(self):
        primary, secondary = self.pair()
        builders = (
            (
                CustomerClaim,
                "认领申请",
                lambda: CustomerClaim(
                    customer_id=secondary.id,
                    claimant_id=self.staff.id,
                    status="pending",
                ),
            ),
            (
                CustomerReleaseRequest,
                "释放申请",
                lambda: CustomerReleaseRequest(
                    customer_id=secondary.id,
                    applicant_id=self.staff.id,
                    reason_code="NO_DEMAND",
                    status="pending",
                ),
            ),
            (
                CustomerTransferRequest,
                "移交申请",
                lambda: CustomerTransferRequest(
                    customer_id=secondary.id,
                    applicant_id=self.staff.id,
                    from_user_id=self.staff.id,
                    to_user_id=self.other_staff.id,
                    reason="DEPT_ADJUST",
                    status="pending",
                ),
            ),
        )
        for model, label, build in builders:
            with self.subTest(application=label):
                request = build()
                db.session.add(request)
                db.session.commit()
                with self.assertRaises(svc.ValidationError) as ctx:
                    svc.merge_customers(primary, secondary, self.admin)
                self.assertIn(label, ctx.exception.message)
                self.assertIn("请先处理", ctx.exception.message)
                self.assertFalse(self.fresh(Customer, secondary.id).is_deleted)
                db.session.delete(request)
                db.session.commit()

    def test_existing_followup_stage_and_coowner_migration_still_works(self):
        primary, secondary = self.pair()
        followup = CustomerFollowup(
            customer_id=secondary.id,
            follow_date=date(2026, 12, 1),
            way="电话",
            content="D9原有进展迁移回归",
            status="active",
            user_id=self.other_staff.id,
            owner_id=self.other_staff.id,
            owner_name=self.other_staff.real_name,
        )
        history = CustomerStageHistory(
            customer_id=secondary.id,
            from_stage="线索",
            to_stage="意向",
            source="manual",
            reason="D9原有阶段流水",
        )
        coowner = CustomerCoOwner(
            customer_id=secondary.id,
            user_id=self.other_staff.id,
            status="active",
            added_at=datetime.now(),
        )
        db.session.add_all([followup, history, coowner])
        db.session.commit()
        followup_id, history_id, coowner_id = (
            followup.id, history.id, coowner.id)

        result = svc.merge_customers(primary, secondary, self.admin)

        moved_followup = self.fresh(CustomerFollowup, followup_id)
        self.assertEqual(moved_followup.customer_id, primary.id)
        self.assertIn(NO + "SECONDARY", moved_followup.content)
        moved_history = self.fresh(CustomerStageHistory, history_id)
        self.assertEqual(moved_history.customer_id, primary.id)
        self.assertEqual(moved_history.source, "merge")
        self.assertIn(NO + "SECONDARY", moved_history.reason)
        self.assertEqual(
            self.fresh(CustomerCoOwner, coowner_id).customer_id, primary.id)
        self.assertEqual(result.merge_summary["followups"], 1)
        self.assertEqual(result.merge_summary["stage_history"], 1)
        self.assertEqual(result.merge_summary["coowners"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
