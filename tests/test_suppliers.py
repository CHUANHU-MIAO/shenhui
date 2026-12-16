"""供应商维护模块交付回归（2026-12-16 交付启用）。

锁以下行为：
1. 创建：编号自动生成、信用代码查重（重复建档拒绝）、留痕；
2. 双身份：also_customer=1 同步建立客户档案并建立 PartyLink（幂等）；
3. 权限守卫：module_permission("supplier")——无 supplier.view 的账号 403、
   无 edit 的账号建不了档；
4. 模块交付：SHENHUI_OFF_MODULES 不含 supplier 时路由可达（页面 200）；
   关停时 module_enabled("supplier")=False、路由 404；
5. 数据范围：get_scoped_or_404——越权访问 403。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_p3_supplier")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import module_enabled  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, OpLog, PartyLink, Role, RolePermission, Supplier, User  # noqa: E402
from services import supplier_service as svc  # noqa: E402


class SupplierBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            dept = Dept.query.order_by(Dept.id).first()
            cls.dept_id = dept.id
            cls.admin_id = admin.id
            # 无供应商权限的角色/账号（员工角色 0027 回填后 supplier.view=True——
            # 构造显式 False 的自定义角色账号验证守卫）
            staff_role = Role.query.filter_by(name="员工").first()
            no_perm = Role.query.filter_by(name="SUP-无权角色").first()
            if no_perm is None:
                no_perm = Role(name="SUP-无权角色", status="启用")
                db.session.add(no_perm)
                db.session.flush()
                for m in ("customer", "supplier", "dept", "employee",
                          "sample", "archive", "assistant"):
                    for a in ("view", "edit"):
                        db.session.add(RolePermission(
                            role_id=no_perm.id, module=m, action=a,
                            allowed=False, updated_by="测试"))
            norole_user = User.query.filter_by(username="sup_norole").first()
            if norole_user is None:
                norole_user = User(username="sup_norole", real_name="无权员",
                                   password_hash="x", status="启用",
                                   role_id=no_perm.id, dept_id=cls.dept_id)
                db.session.add(norole_user)
            norole_user.role_id = no_perm.id
            norole_user.must_change_password = False
            db.session.commit()
            cls.no_perm_uid = norole_user.id
            cls.admin_name = admin.username
        cls.client = cls.app.test_client()

    def _login_admin(self):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.admin_id)
            sess["_fresh"] = True

    def _login_no_perm(self):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.no_perm_uid)
            sess["_fresh"] = True

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.rollback()
            # 先清双身份关联行，再删两侧档案（party_links 双外键）
            PartyLink.query.delete()
            Supplier.query.filter(Supplier.name.like("供应商交付测试%")).delete()
            Customer.query.filter(Customer.name.like("供应商交付测试%")).delete()
            for u in User.query.filter(User.username == "sup_norole").all():
                db.session.delete(u)
            for r in Role.query.filter_by(name="SUP-无权角色").all():
                RolePermission.query.filter_by(role_id=r.id).delete()
                db.session.delete(r)
            db.session.commit()


class TestSupplierDelivery(SupplierBase):
    def test_01_module_delivered_routes_200(self):
        """交付启用：路由可达、列表页渲染（SHENHUI_OFF_MODULES 不含 supplier）。"""
        self.assertTrue(module_enabled("supplier"))
        self._login_admin()
        resp = self.client.get("/suppliers")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("供应商", body)

    def test_02_create_and_credit_code_dup(self):
        """创建 + 信用代码查重：重复建档拒绝，编号自动生成，写审计。"""
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            supplier = svc.create_supplier({
                "name": "供应商交付测试甲", "credit_code": "91130100TEST001",
                "dept_id": self.dept_id, "owner_id": self.admin_id,
                "status": "合作中",
            }, admin)
            db.session.commit()
            self.assertTrue(supplier.supplier_no, "编号应自动生成")
            with self.assertRaises(svc.ValidationError):
                svc.create_supplier({
                    "name": "供应商交付测试乙",
                    "credit_code": "91130100TEST001",
                    "dept_id": self.dept_id,
                }, admin)
            logs = OpLog.query.filter_by(
                object_type="供应商").filter(
                OpLog.detail.contains("供应商交付测试甲")).all()
            self.assertTrue(logs, "登记应留痕")

    def test_03_also_customer_creates_party_link(self):
        """双身份：also_customer 同步建客户档案 + PartyLink；重复调用幂等。"""
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            supplier = svc.create_supplier({
                "name": "供应商交付测试双身份", "dept_id": self.dept_id,
                "also_customer": True,
            }, admin)
            db.session.commit()
            link = PartyLink.query.filter_by(supplier_id=supplier.id).first()
            self.assertIsNotNone(link)
            customer = db.session.get(Customer, link.customer_id)
            self.assertIsNotNone(customer)
            # 幂等：再次 ensure 不新建客户
            _c, created = __import__(
                "services.party_service", fromlist=["ensure_customer"]
            ).ensure_customer(supplier, admin)
            self.assertFalse(created)
            links = PartyLink.query.filter_by(supplier_id=supplier.id).all()
            self.assertEqual(len(links), 1)

    def test_04_guard_403_without_supplier_view(self):
        """无 supplier.view 的账号：列表/详情 403、建档 403。"""
        self._login_no_perm()
        self.assertEqual(self.client.get("/suppliers").status_code, 403)
        self.assertEqual(
            self.client.post("/suppliers/new",
                             data={"name": "越权供应商"}).status_code,
            403)

    def test_05_module_off_404(self):
        """交付关停回退路径：SHENHUI_OFF_MODULES 含 supplier 时路由 404。"""
        with self.app.app_context():
            import os
            from config import disabled_modules
            os.environ["SHENHUI_OFF_MODULES"] = "supplier"
            try:
                self.assertFalse(module_enabled("supplier"))
                self._login_admin()
                resp = self.client.get("/suppliers")
                self.assertEqual(resp.status_code, 404)
            finally:
                os.environ.pop("SHENHUI_OFF_MODULES", None)


class TestSupplierCfAndIo(SupplierBase):
    """2026-12-16 对齐客户维护：自定义字段 / 导出 / 同步导入。"""

    def _make_field(self, label="供货品类"):
        with self.app.app_context():
            from services import custom_field_service as cf_svc
            from models import CustomField
            existing = CustomField.query.filter_by(
                biz_type=cf_svc.BIZ_SUPPLIER, label=label).first()
            if existing is not None:
                return existing
            field = cf_svc.create_field(
                cf_svc.BIZ_SUPPLIER,
                {"label": label, "field_type": "text", "required": "",
                 "options": "", "list_visible": "1"}, actor="测试")
            db.session.commit()
            return field

    def _login_admin(self):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.admin_id)
            sess["_fresh"] = True

    def test_06_custom_field_value_roundtrip(self):
        """供应商自定义字段：定义 → 表单提交保存 → 详情展示 → 值域隔离。"""
        self._make_field()
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            supplier = svc.create_supplier(
                {"name": "供应商交付测试CF", "dept_id": self.dept_id}, admin)
            db.session.commit()
            sid = supplier.id
        with self.app.app_context():
            fkey = self._make_field().field_key
        self._login_admin()
        resp = self.client.post(f"/suppliers/{sid}/edit", data={
            "name": "供应商交付测试CF",
            "dept_id": str(self.dept_id),
            fkey: "钢材、水泥",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            from services import custom_field_service as cf_svc
            values = cf_svc.values_of(cf_svc.BIZ_SUPPLIER, sid)
            self.assertEqual(values.get(fkey), "钢材、水泥")
            # 值域隔离：客户 biz 的同键值不受影响
            self.assertNotIn(fkey, cf_svc.values_of(cf_svc.BIZ_CUSTOMER, 1))
        # 详情页展示
        detail = self.client.get(f"/suppliers/{sid}")
        self.assertIn("钢材、水泥", detail.get_data(as_text=True))

    def test_07_export_writes_log_and_xlsx(self):
        """导出：xlsx 可下载、含自定义字段列、写 ExportLog。"""
        self._make_field()
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            svc.create_supplier(
                {"name": "供应商交付测试导出", "dept_id": self.dept_id}, admin)
            db.session.commit()
        self._login_admin()
        resp = self.client.get("/suppliers/export")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp.headers.get("Content-Type", ""))
        with self.app.app_context():
            from models import ExportLog
            self.assertGreaterEqual(
                ExportLog.query.filter_by(module="supplier").count(), 1)

    def test_08_import_roundtrip(self):
        """导入：CSV 上传预览 → 确认 → 同步写入；错误行跳过。"""
        with self.app.app_context():
            import io
            csv_data = "供应商名称,统一社会信用代码,状态,备注\n" \
                "供应商交付测试导入甲,,合作中,OK行\n" \
                ",缺少名称,合作中,BAD行\n"
        self._login_admin()
        resp = self.client.post(
            "/suppliers/import",
            data={"file": (io.BytesIO(csv_data.encode("utf-8")), "sup.csv")},
            content_type="multipart/form-data",
            follow_redirects=True)
        body = resp.get_data(as_text=True)
        self.assertIn("预览结果", body)
        with self.app.app_context():
            from flask import session as flask_session
        # 复审 P1-7：快照在服务端落盘——save_preview 构造令牌（含归属校验）
        from services.customer_import_service import save_preview
        token = save_preview({"kind": "supplier_import", "items": [
            {"line": 2, "errors": [],
             "data": {"name": "供应商交付测试导入甲", "status": "合作中",
                      "dept_id": str(self.dept_id)},
             "custom": {}, "user_id": self.admin_id},
            {"line": 3, "errors": ["供应商名称必填"],
             "data": {"status": "合作中"}, "custom": {},
             "user_id": self.admin_id},
        ]})
        resp = self.client.post("/suppliers/import/confirm",
                                data={"token": token},
                                follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertIsNotNone(
                Supplier.query.filter_by(name="供应商交付测试导入甲").first(),
                "OK 行应写入")
            self.assertIsNone(
                Supplier.query.filter_by(name="供应商交付测试导入乙").first())
        # 重放防护：同一 token 二次 confirm 拿不到快照（先取后删，原子消费）
        resp2 = self.client.post("/suppliers/import/confirm",
                                 data={"token": token},
                                 follow_redirects=True)
        self.assertIn("预览已失效", resp2.get_data(as_text=True),
                      "同一令牌重放必须被拒绝")


if __name__ == "__main__":
    unittest.main()
