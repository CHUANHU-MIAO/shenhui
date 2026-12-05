"""合同 ↔ 主数据联动端到端验证。

覆盖：
1. 销售合同不选客户、只填对方单位 → 保存成功并自动建档（入口不堵）
2. 选了客户 → 对方单位自动同步、签约快照生成
3. 采购合同导入 → 自动建供应商档案并挂接
4. 客户改名 → 合同快照标记待核对（不自动改写合同）
5. 首页渲染出"客户资料待补全"待办
6. 自动建档缺的字段 → 进入首页待补全待办
"""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_masterdata")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from domain import masterdata  # noqa: E402
from models import Contract, Customer, Supplier, User  # noqa: E402
from services import contract_service, customer_service  # noqa: E402

CUST_NO = "KH-MD-0001"
CON_NO = "HT-MD-0001"
IMP_NO = "HT-MD-0002"
SUP_NAME = "联动测试供应商"
NEW_PARTY = "名录里没有的外部单位"


class TestMasterdataFlow(unittest.TestCase):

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
            cls.customer = Customer(
                customer_no=CUST_NO, name="联动测试客户", status="合作中",
                owner_id=admin.id, dept_id=admin.dept_id,
            )
            db.session.add(cls.customer)
            db.session.commit()
            cls.customer_id = cls.customer.id

    @classmethod
    def _cleanup(cls):
        nos = [CON_NO, IMP_NO, "HT-MD-0004", "HT-MD-0009", "HT-MD-0010", "HT-MD-0011"]
        for con in Contract.query.filter(Contract.contract_no.in_(nos)).all():
            db.session.delete(con)
        for sup in Supplier.query.filter_by(name=SUP_NAME).all():
            db.session.delete(sup)
        for name in (NEW_PARTY, "自动建档供应商甲"):
            for cus in Customer.query.filter_by(name=name).all():
                db.session.delete(cus)
            for sup in Supplier.query.filter_by(name=name).all():
                db.session.delete(sup)
        for cus in Customer.query.filter_by(customer_no=CUST_NO).all():
            db.session.delete(cus)
        db.session.commit()

    def _client(self):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s["_user_id"] = str(self.admin_id)
            s["_fresh"] = True
        return c

    def test_01_sales_contract_auto_creates_customer(self):
        """不选客户档案、只填对方单位 → 直接保存成功，并自动建一条客户档案。

        改的是录入口径：不再要求"先去建档"，登记以合同为主、档案为副；
        缺的字段由首页待办提醒补全（见 test_05）。
        """
        c = self._client()
        r = c.post("/contracts/new", data={
            "contract_no": CON_NO, "name": "未选档案的销售合同",
            "type": "销售合同", "customer_id": "", "counterparty": NEW_PARTY,
            "amount": "1000", "status": "pending",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            con = Contract.query.filter_by(contract_no=CON_NO).first()
            self.assertIsNotNone(con, "只填对方单位也应能保存")
            self.assertIsNotNone(con.customer_id, "应自动建档并挂接客户外键")
            customer = db.session.get(Customer, con.customer_id)
            self.assertEqual(customer.name, NEW_PARTY)
            self.assertEqual(customer.owner_id, self.admin_id, "建档人负责人归登记人")
            self.assertTrue(customer.customer_no.startswith("KH-"), "自动建档走 KH 编号")
            # 只拿到名称：信用代码、地区、地址都缺 → 首页待办里会出现
            missing = masterdata.missing_fields(masterdata.PARTY_CUSTOMER, customer)
            self.assertIn("credit_code", missing)
            self.assertIn("region", missing)

    def test_01b_purchase_contract_auto_creates_supplier(self):
        """采购合同同理：不选供应商档案，只填对方单位 → 自动建供应商档案。"""
        c = self._client()
        r = c.post("/contracts/new", data={
            "contract_no": "HT-MD-0011", "name": "未选档案的采购合同",
            "type": "采购合同", "supplier_id": "", "counterparty": "自动建档供应商甲",
            "amount": "2000", "status": "pending",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            con = Contract.query.filter_by(contract_no="HT-MD-0011").first()
            self.assertIsNotNone(con)
            self.assertIsNotNone(con.supplier_id, "采购合同应自动挂供应商")
            supplier = db.session.get(Supplier, con.supplier_id)
            self.assertEqual(supplier.name, "自动建档供应商甲")
            self.assertTrue(supplier.supplier_no.startswith("GYS-"))
            self.assertEqual(supplier.data_source, "合同登记")

    def test_01c_empty_party_rejected(self):
        """两个都不给（不选档案、也不填对方单位）仍然拒绝——对方主体不能凭空没有。"""
        c = self._client()
        r = c.post("/contracts/new", data={
            "contract_no": "HT-MD-0010", "name": "无对方单位",
            "type": "销售合同", "customer_id": "", "counterparty": "",
            "amount": "100", "status": "pending",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("请填写对方单位", r.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(Contract.query.filter_by(contract_no="HT-MD-0010").first())

    def test_02_contract_freezes_snapshot(self):
        with self.app.app_context():
            old = Contract.query.filter_by(contract_no=CON_NO).first()
            if old is not None:
                db.session.delete(old)
                db.session.commit()
        c = self._client()
        r = c.post("/contracts/new", data={
            "contract_no": CON_NO, "name": "带客户的销售合同",
            "type": "销售合同", "customer_id": str(self.customer_id),
            "counterparty": "客户简称写法", "amount": "1000", "status": "pending",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            con = Contract.query.filter_by(contract_no=CON_NO).first()
            self.assertIsNotNone(con, "合同应已保存")
            self.assertEqual(con.customer_id, self.customer_id)
            self.assertEqual(con.counterparty, "客户简称写法",
                             "对方单位是合同文本写法，手填的不同写法不能被档案名覆盖")
            snapshot = masterdata.load_snapshot(con.party_snapshot)
            self.assertEqual(snapshot.get("name"), "联动测试客户", "快照取主数据名称")
            self.assertIsNotNone(con.snapshot_at)

    def test_02b_typed_name_matches_existing_customer(self):
        """表单里只填对方单位、不选下拉时，按名称归一自动挂接已有客户。"""
        from werkzeug.datastructures import MultiDict
        with self.app.app_context():
            data = contract_service.parse_form(MultiDict({
                "type": "销售合同", "counterparty": "联动测试客户",
            }))
            role, party, created = contract_service.resolve_party(
                data, db.session.get(User, self.admin_id))
            self.assertEqual(role, masterdata.PARTY_CUSTOMER)
            self.assertEqual(party.id, self.customer_id)
            self.assertFalse(created)
            self.assertEqual(data["customer_id"], self.customer_id)


    def test_03_import_purchase_contract_creates_supplier(self):
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            con, err = contract_service.import_row({
                "contract_no": IMP_NO, "name": "采购测试合同",
                "type": "采购合同", "counterparty": SUP_NAME,
                "amount": "5000", "region": "邯郸",
            }, actor, {})
            db.session.commit()
            self.assertIsNone(err)
            self.assertIsNotNone(con.supplier_id, "导入应自动挂接供应商")
            supplier = db.session.get(Supplier, con.supplier_id)
            self.assertEqual(supplier.name, SUP_NAME)
            self.assertEqual(supplier.data_source, "合同导入")
            self.assertEqual(supplier.region, "邯郸")
            self.assertTrue(supplier.supplier_no.startswith("GYS-"))

    def test_03b_multiple_parties_do_not_auto_create(self):
        """多个签约方（OCR 用逗号连接）时只匹配不建档，避免把两家的名字拼成一条档案。"""
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            con, err = contract_service.import_row({
                "contract_no": "HT-MD-0004", "name": "多方合同",
                "type": "采购合同", "counterparty": "甲方材料公司，乙方劳务公司",
            }, actor, {})
            db.session.commit()
            self.assertIsNone(err)
            self.assertIsNone(con.supplier_id)
            self.assertIsNone(Supplier.query.filter(
                Supplier.name.like("%材料公司，%")).first())
            db.session.delete(con)
            db.session.commit()

    def test_04_customer_rename_marks_snapshot_stale(self):
        with self.app.app_context():
            customer = db.session.get(Customer, self.customer_id)
            actor = db.session.get(User, self.admin_id)
            customer_service.update_customer(
                customer, {"name": "联动测试客户（更名）"}, actor)
            con = Contract.query.filter_by(contract_no=CON_NO).first()
            self.assertTrue(con.snapshot_stale, "改名后合同快照应标记待核对")
            snapshot = masterdata.load_snapshot(con.party_snapshot)
            self.assertEqual(snapshot.get("name"), "联动测试客户", "快照不允许被改写")

    def test_05_dashboard_lists_masterdata_todo(self):
        c = self._client()
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("客户资料", html)
        self.assertIn("待补全", html)

    def test_06_supplier_pages_render(self):
        c = self._client()
        for url in ("/suppliers", "/suppliers/new"):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, f"{url} -> {r.status_code}")
        with self.app.app_context():
            supplier = Supplier.query.filter_by(name=SUP_NAME).first()
            sid = supplier.id
        r = c.get(f"/suppliers/{sid}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(SUP_NAME, r.get_data(as_text=True))

    def test_07_contract_form_shows_both_party_selects(self):
        c = self._client()
        html = c.get("/contracts/new").get_data(as_text=True)
        self.assertIn('id="cCustomer"', html)
        self.assertIn('id="cSupplier"', html)

    def test_08_purchase_contract_form_path(self):
        from services import supplier_service
        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            supplier = supplier_service.create_supplier({
                "name": "表单路径供应商", "contact": "张三", "phone": "13800000000",
                "region": "邯郸", "credit_code": "91110000TEST0001X",
                "address": "某路 9 号",
            }, actor)
            sid = supplier.id
        c = self._client()
        r = c.post("/contracts/new", data={
            "contract_no": "HT-MD-0003", "name": "表单采购合同",
            "type": "采购合同", "supplier_id": str(sid),
            "counterparty": "", "amount": "3000", "status": "pending",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            con = Contract.query.filter_by(contract_no="HT-MD-0003").first()
            self.assertIsNotNone(con)
            self.assertEqual(con.supplier_id, sid)
            self.assertEqual(con.counterparty, "表单路径供应商")
            self.assertEqual(con.party_role, masterdata.PARTY_SUPPLIER)
            snapshot = masterdata.load_snapshot(con.party_snapshot)
            self.assertEqual(snapshot.get("name"), "表单路径供应商")
            # 清理，避免影响其它用例的统计
            db.session.delete(con)
            db.session.delete(db.session.get(Supplier, sid))
            db.session.commit()


    def test_09_duplicate_detects_same_party_after_rename(self):
        """客户改名后，同客户同名称的合同仍应判重（按主体外键，不靠文本）。"""
        c = self._client()
        r = c.post("/contracts/new", data={
            "contract_no": "HT-MD-0009", "name": "带客户的销售合同",
            "type": "销售合同", "customer_id": str(self.customer_id),
            "counterparty": "", "amount": "1000", "status": "pending",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("疑似重复合同", r.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(
                Contract.query.filter_by(contract_no="HT-MD-0009").first(),
                "判重命中时不应落库")


if __name__ == "__main__":
    unittest.main()
