"""双身份 / 人员交接 / 跟进权限 三块新功能的回归验证。

覆盖：
1. 客户勾"同时是供应商" → 自动建供应商档案并关联；改名同步到供应商
2. 同信用代码已有供应商 → 只建关联，不重复建档
3. 取消勾选 → 只解除关联，两个档案都保留
4. 人员交接：按范围批量改负责人并同步部门，重复执行不重复计数
5. 跟进记录删改权限：本人/客户责任人/部门管理员/超管可删，其余拒绝
6. 跟进软删除：状态置 deleted，记录仍在库里
7. 地区字典：region 分类存在，表单渲染出全局 datalist
"""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_party_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import DICT_CATEGORIES, DICT_DEFAULTS  # noqa: E402
from domain import customer as customer_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Contract, Customer, CustomerFollowup, PartyLink, Role, Supplier, User,
)
from services import (  # noqa: E402
    customer_service, handover_service, party_service,
)

CUST_NO = "KH-PL-0001"
CUST_NO2 = "KH-PL-0002"
SUP_NAME = "双身份测试供应商"
SUP_CODE = "91130400PLTEST001X"


class PartyHandoverFollowupTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            cls._cleanup()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
            cls.dept_id = admin.dept_id
            member_role = Role.query.filter_by(name="员工").first()
            cls.member = User.query.filter_by(username="PL0001").first()
            if cls.member is None:
                cls.member = User(
                    username="PL0001", real_name="交接测试员工",
                    dept_id=admin.dept_id, role_id=member_role.id if member_role else None,
                    password_hash="x", status="启用",
                )
                db.session.add(cls.member)
                db.session.commit()
            cls.member_id = cls.member.id

    @classmethod
    def _cleanup(cls):
        for con in Contract.query.filter(Contract.contract_no.like("HT-PL-%")).all():
            db.session.delete(con)
        for cus in Customer.query.filter(Customer.customer_no.in_([CUST_NO, CUST_NO2])).all():
            PartyLink.query.filter_by(customer_id=cus.id).delete()
            for f in CustomerFollowup.query.filter_by(customer_id=cus.id).all():
                db.session.delete(f)
            db.session.delete(cus)
        for sup in Supplier.query.filter(Supplier.name.like("双身份测试%")).all():
            PartyLink.query.filter_by(supplier_id=sup.id).delete()
            db.session.delete(sup)
        db.session.commit()

    # ------------------------------------------------------------ 双身份

    def test_01_customer_with_supplier_role(self):
        """勾选"同时是供应商"：生成供应商档案并建立关联。"""
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            customer, _n, _e = customer_service.create_customer({
                "customer_no": CUST_NO, "name": "双身份测试客户",
                "credit_code": SUP_CODE, "region": "邯郸", "level": "A",
                "status": "合作中", "also_supplier": True,
            }, actor)
            self.assertIsNotNone(customer.party_link, "应建立客户-供应商关联")
            supplier = customer.party_link.supplier
            self.assertEqual(supplier.name, "双身份测试客户")
            self.assertEqual(supplier.credit_code, SUP_CODE)
            self.assertEqual(supplier.region, "邯郸")
            self.assertEqual(PartyLink.query.count(), 1)

    def test_02_rename_syncs_to_supplier(self):
        """客户改名/改地区：同步到关联的供应商档案。"""
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            customer = Customer.query.filter_by(customer_no=CUST_NO).first()
            supplier_id = customer.party_link.supplier_id
            customer_service.update_customer(customer, {
                "customer_no": CUST_NO, "name": "双身份测试客户（改名）",
                "credit_code": SUP_CODE, "region": "石家庄", "level": "A",
                "status": "合作中", "also_supplier": True,
            }, actor)
            supplier = db.session.get(Supplier, supplier_id)
            self.assertEqual(supplier.name, "双身份测试客户（改名）")
            self.assertEqual(supplier.region, "石家庄")

    def test_03_reuse_existing_supplier_by_credit_code(self):
        """同信用代码已有供应商档案时只建关联，不重复建档。"""
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            # 先独立建一家供应商（客户表里没有这个信用代码，不会被客户查重挡住）
            reuse = Supplier(
                supplier_no="GYS-PL-0001", name="双身份测试已有供应商",
                credit_code="91130400PLTEST002Y", region="邯郸", status="合作中",
                owner_id=actor.id, dept_id=actor.dept_id,
            )
            db.session.add(reuse)
            db.session.commit()
            before = Supplier.query.count()
            customer, _n, _e = customer_service.create_customer({
                "customer_no": CUST_NO2, "name": "双身份测试复用客户",
                "credit_code": "91130400PLTEST002Y", "region": "邯郸", "level": "B",
                "status": "合作中", "also_supplier": True,
            }, actor)
            self.assertEqual(Supplier.query.count(), before, "不应新建供应商")
            self.assertIsNotNone(customer.party_link)
            self.assertEqual(customer.party_link.supplier_id, reuse.id)
            self.assertEqual(customer.party_link.supplier.name, "双身份测试已有供应商")

    def test_04_uncheck_keeps_both_records(self):
        """取消勾选：只删关联行，客户与供应商档案都保留。"""
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            customer = Customer.query.filter_by(customer_no=CUST_NO2).first()
            supplier_id = customer.party_link.supplier_id
            customer_service.update_customer(customer, {
                "customer_no": CUST_NO2, "name": "双身份测试复用客户",
                "credit_code": "91130400PLTEST002Y", "region": "邯郸", "level": "B",
                "status": "合作中", "also_supplier": False,
            }, actor)
            self.assertIsNone(
                PartyLink.query.filter_by(customer_id=customer.id).first(),
                "关联应已解除")
            self.assertIsNotNone(db.session.get(Customer, customer.id))
            self.assertIsNotNone(db.session.get(Supplier, supplier_id))

    # ------------------------------------------------------------ 人员交接

    def test_05_handover_moves_records_and_dept(self):
        """按范围转交：负责人与部门一起改，重复执行不再计数。"""
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            target = db.session.get(User, self.admin_id)
            source = db.session.get(User, self.member_id)
            con = Contract(
                contract_no="HT-PL-0001", name="交接测试合同", type="销售合同",
                amount=1000, status="active", owner_id=source.id,
                owner_name=source.real_name, dept_id=source.dept_id,
                sign_date=date.today(),
            )
            db.session.add(con)
            db.session.commit()
            con_id = con.id

            before = handover_service.counts(source.id)
            self.assertGreaterEqual(before["contracts"], 1)

            moved = handover_service.apply(source, target, ["contracts"], actor)
            self.assertEqual(moved["contracts"], before["contracts"])
            row = db.session.get(Contract, con_id)
            self.assertEqual(row.owner_id, target.id)
            self.assertEqual(row.owner_name, target.real_name)
            self.assertEqual(row.dept_id, target.dept_id)

            again = handover_service.apply(source, target, ["contracts"], actor)
            self.assertEqual(again["contracts"], 0, "重复交接应为 0 条")

    def test_06_pending_total_blocks_delete(self):
        """交接前 pending_total 应大于 0（删账号的前置拦截依据）。"""
        with self.app.app_context():
            source = db.session.get(User, self.member_id)
            db.session.add(Customer(
                customer_no="KH-PL-9001", name="待交接客户",
                owner_id=source.id, owner_name=source.real_name,
                dept_id=source.dept_id, status="合作中", level="C",
            ))
            db.session.commit()
            try:
                self.assertGreater(handover_service.pending_total(self.member_id), 0)
            finally:
                row = Customer.query.filter_by(customer_no="KH-PL-9001").first()
                if row is not None:
                    db.session.delete(row)
                    db.session.commit()

    # ------------------------------------------------------------ 跟进权限

    def test_07_followup_permission_matrix(self):
        with self.app.app_context():
            customer = Customer.query.filter_by(customer_no=CUST_NO).first()
            other = db.session.get(User, self.member_id)
            own = CustomerFollowup(
                customer_id=customer.id, follow_date=date.today(),
                owner_id=self.admin_id, owner_name="系统管理员",
            )
            self.assertTrue(customer_rules.can_modify_followup(
                own, customer, db.session.get(User, self.admin_id), is_super=True))
            self.assertFalse(customer_rules.can_modify_followup(
                own, customer, other, is_super=False))
            # 客户责任人可删别人录的跟进
            customer.owner_id = other.id
            self.assertTrue(customer_rules.can_modify_followup(
                own, customer, other, is_super=False))
            # 客户责任人换回超管，再验证跨部门部门管理员不可删
            customer.owner_id = self.admin_id
            # 同部门部门管理员可删
            self.assertTrue(customer_rules.can_modify_followup(
                own, customer, other, is_super=False,
                is_dept_admin=True, same_dept=True))
            # 跨部门部门管理员不可删
            self.assertFalse(customer_rules.can_modify_followup(
                own, customer, other, is_super=False,
                is_dept_admin=True, same_dept=False))

    def test_08_followup_soft_delete(self):
        """本人可作废；记录保留（status=deleted），不物理删除。"""
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            customer = Customer.query.filter_by(customer_no=CUST_NO).first()
            follow = CustomerFollowup(
                customer_id=customer.id, follow_date=date.today(),
                content="待作废的跟进", owner_id=actor.id,
                owner_name=actor.real_name,
            )
            db.session.add(follow)
            db.session.commit()
            fid = follow.id

            customer_service.delete_followup(customer, fid, actor)
            row = db.session.get(CustomerFollowup, fid)
            self.assertIsNotNone(row, "软删除后记录仍在")
            self.assertEqual(row.status, "deleted")
            self.assertIsNotNone(row.deleted_at)
            self.assertFalse(
                customer_rules.active_followups([row]),
                "作废后不再进入有效跟进列表")

    def test_09_followup_delete_rejected_for_outsider(self):
        with self.app.app_context():
            customer = Customer.query.filter_by(customer_no=CUST_NO).first()
            customer.owner_id = self.admin_id
            actor = db.session.get(User, self.member_id)
            follow = CustomerFollowup(
                customer_id=customer.id, follow_date=date.today(),
                content="他人录入", owner_id=self.admin_id, owner_name="系统管理员",
            )
            db.session.add(follow)
            db.session.commit()
            with self.assertRaises(customer_service.ValidationError):
                customer_service.delete_followup(customer, follow.id, actor)
            db.session.rollback()

    # ------------------------------------------------------------ 字典与表单

    def test_10_region_picker_installed(self):
        """地区候选改为全国区划（后端检索），页面挂的是 data-region-picker，不再用 datalist。"""
        self.assertIn("region", DICT_CATEGORIES)
        client = self.app.test_client()
        with client.session_transaction() as s:
            s["_user_id"] = str(self.admin_id)
            s["_fresh"] = True
        html = client.get("/customers/new").get_data(as_text=True)
        self.assertIn('data-region-picker', html, "地区输入框应挂地区选择器")
        self.assertIn('/static/js/region-picker.js', html, "地区选择器脚本应加载")
        self.assertNotIn('id="regionOptions"', html, "不再注入全量 datalist")

    def test_11_handover_page_renders(self):
        """交接页三步流程：名下无记录时给空状态，不摆一个转了也没用的表单。"""
        client = self.app.test_client()
        with client.session_transaction() as s:
            s["_user_id"] = str(self.admin_id)
            s["_fresh"] = True
        r = client.get(f"/admin/handover?from_user_id={self.member_id}")
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn("人员交接", body)
        self.assertIn("选择离任人", body)
        self.assertIn("确认要转交的记录", body)
        # 该测试账号名下没有业务记录 → 走空状态分支
        self.assertIn("没有需要转交的记录", body)
        self.assertNotIn("执行转交", body, "0 条时不应出现转交按钮")


if __name__ == "__main__":
    unittest.main()
