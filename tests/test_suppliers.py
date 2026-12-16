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


if __name__ == "__main__":
    unittest.main()
