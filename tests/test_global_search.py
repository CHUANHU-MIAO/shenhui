"""全局搜索 /search：命令面板（Ctrl+K）的数据来源（客户、供应商）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_search_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Permission, Role, Supplier, User  # noqa: E402

D1, D2 = "搜索测试部甲", "搜索测试部乙"
U1 = "SR0001"


class GlobalSearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False

            depts = {}
            for name in (D1, D2):
                dept = Dept.query.filter_by(name=name).first()
                if dept is None:
                    dept = Dept(name=name, sort=98)
                    db.session.add(dept)
                    db.session.commit()
                depts[name] = dept.id

            # 复审 P1-9：权限闸切角色绑定口径——搜索用户配独立自定义角色，
            # _grant 直接写该角色的 RolePermission（不再依赖部门矩阵回退）。
            member_role = Role.query.filter_by(name="搜索员工").first()
            if member_role is None:
                member_role = Role(name="搜索员工")
                db.session.add(member_role)
                db.session.commit()
            user = User.query.filter_by(username=U1).first()
            if user is None:
                user = User(username=U1, real_name="搜索测试员工", dept_id=depts[D1],
                            role_id=member_role.id if member_role else None,
                            password_hash="x", status="启用")
                db.session.add(user)
            user.dept_id = depts[D1]
            user.must_change_password = False

            if not Customer.query.filter_by(customer_no="KH-SRCH-0001").first():
                db.session.add(Customer(
                    customer_no="KH-SRCH-0001", name="肥乡区人民法院",
                    region="河北省 邯郸市", dept_id=depts[D1],
                    owner_id=admin.id, owner_name=admin.real_name))
            if not Customer.query.filter_by(customer_no="KH-SRCH-0002").first():
                db.session.add(Customer(
                    customer_no="KH-SRCH-0002", name="乙部门独有客户",
                    region="河北省 石家庄市", dept_id=depts[D2]))
            if not Supplier.query.filter_by(supplier_no="GYS-SRCH-0001").first():
                db.session.add(Supplier(
                    supplier_no="GYS-SRCH-0001", name="河北建材供应有限公司",
                    region="河北省 邯郸市", dept_id=depts[D1]))
            db.session.commit()

            cls.admin_id = admin.id
            cls.member_id = user.id
            cls.dept1 = depts[D1]

        cls._grant(cls.dept1, "customer", True)
        cls._grant(cls.dept1, "supplier", True)

    @classmethod
    def _grant(cls, dept_id, module, allowed):
        """复审 P1-9：权限闸已切角色绑定口径（矩阵仅剩回退语义）——
        搜索账号的角色为自定义角色，直接写其 RolePermission。"""
        with cls.app.app_context():
            from models import RolePermission as _RP
            role = Role.query.filter_by(name="搜索员工").first()
            if role is None:
                return
            for action in ("view", "edit"):
                row = _RP.query.filter_by(
                    role_id=role.id, module=module, action=action).first()
                on = allowed if action == "view" else False
                if row is None:
                    db.session.add(_RP(
                        role_id=role.id, module=module, action=action, allowed=on,
                        updated_by="测试"))
                else:
                    row.allowed = on
            db.session.commit()

    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def _search(self, keyword, user_id=None):
        client = self._client(user_id or self.member_id)
        resp = client.get("/search", query_string={"q": keyword})
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()["data"]

    def test_requires_login(self):
        resp = self.app.test_client().get("/search?q=x")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    def test_empty_keyword_returns_empty(self):
        self.assertEqual(self._search(""), [])
        self.assertEqual(self._search("   "), [])

    def test_find_customer_and_supplier(self):
        types = {h["type"] for h in self._search("肥乡区人民法院")}
        self.assertIn("customer", types)
        hits = self._search("河北建材供应")
        self.assertTrue(any(h["type"] == "supplier" for h in hits))
        self.assertFalse(any(h["type"] in ("contract", "expiry") for h in hits))

    def test_permission_gate_supplier(self):
        try:
            self._grant(self.dept1, "supplier", False)
            hits = self._search("河北建材供应")
            self.assertFalse(any(h["type"] == "supplier" for h in hits))
        finally:
            self._grant(self.dept1, "supplier", True)

    def test_like_wildcards_escaped(self):
        for keyword in ("%", "_", "%%"):
            self.assertEqual(self._search(keyword), [])


if __name__ == "__main__":
    unittest.main()
