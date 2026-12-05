"""全局搜索 /search：命令面板（Ctrl+K）的数据来源。

覆盖：
1. 未登录不可访问；空关键字直接返回空
2. 按合同号 / 合同名称 / 对方单位都能命中合同，链接指向详情页
3. 客户、供应商、时效各自命中，返回结构带 type / title / url
4. 模块权限：没有 contract 查看权的部门搜合同号也是空
5. 数据范围：别的部门的客户/合同不出现（与列表页同一套过滤）
6. LIKE 通配符（% _）被转义，不会把整表拽出来
"""
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_search_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Contract, Customer, Dept, ExpiryItem, Permission, Role, Supplier, User  # noqa: E402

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

            member_role = Role.query.filter_by(name="员工").first()
            user = User.query.filter_by(username=U1).first()
            if user is None:
                user = User(username=U1, real_name="搜索测试员工", dept_id=depts[D1],
                            role_id=member_role.id if member_role else None,
                            password_hash="x", status="启用")
                db.session.add(user)
            user.dept_id = depts[D1]
            user.must_change_password = False

            # 甲部门：客户 + 合同 + 供应商 + 时效；乙部门：一组同名数据用于越权校验
            if not Customer.query.filter_by(name="肥乡区人民法院").first():
                db.session.add(Customer(customer_no="KH-SRCH-0001", name="肥乡区人民法院",
                                        region="河北省 邯郸市", dept_id=depts[D1],
                                        owner_id=admin.id, owner_name=admin.real_name))
            if not Customer.query.filter_by(name="乙部门独有客户").first():
                db.session.add(Customer(customer_no="KH-SRCH-0002", name="乙部门独有客户",
                                        region="河北省 石家庄市", dept_id=depts[D2]))
            if not Supplier.query.filter_by(name="河北建材供应有限公司").first():
                db.session.add(Supplier(supplier_no="GYS-SRCH-0001", name="河北建材供应有限公司",
                                        region="河北省 邯郸市", dept_id=depts[D1]))
            db.session.commit()

            if not Contract.query.filter_by(contract_no="HT-SRCH-0001").first():
                db.session.add(Contract(
                    contract_no="HT-SRCH-0001", name="综合审判楼咨询合同", type="销售合同",
                    counterparty="肥乡区人民法院", amount=Decimal("880000.00"),
                    status="active", dept_id=depts[D1], owner_id=admin.id,
                    owner_name=admin.real_name, sign_date=date.today(),
                ))
            if not Contract.query.filter_by(contract_no="HT-SRCH-0002").first():
                db.session.add(Contract(
                    contract_no="HT-SRCH-0002", name="乙部门保密合同", type="销售合同",
                    counterparty="乙部门独有客户", amount=Decimal("1000.00"),
                    status="active", dept_id=depts[D2],
                ))
            if not ExpiryItem.query.filter_by(item_no="SX-SRCH-0001").first():
                db.session.add(ExpiryItem(item_no="SX-SRCH-0001", name="工程咨询资信证书",
                                          category="资质证书", cert_no="ZX-2026-0001",
                                          holder="河北鑫奥工程咨询有限公司",
                                          expiry_date=date(2027, 6, 30), dept_id=depts[D1]))
            db.session.commit()

            cls.admin_id = admin.id
            cls.member_id = User.query.filter_by(username=U1).first().id
            cls.dept1 = depts[D1]

        cls._grant(cls.dept1, "contract", True)
        cls._grant(cls.dept1, "customer", True)
        cls._grant(cls.dept1, "supplier", True)
        cls._grant(cls.dept1, "expiry", True)

    @classmethod
    def _grant(cls, dept_id, module, allowed):
        with cls.app.app_context():
            for action in ("view", "edit"):
                row = Permission.query.filter_by(dept_id=dept_id, module=module, action=action).first()
                on = allowed if action == "view" else False
                if row is None:
                    db.session.add(Permission(dept_id=dept_id, module=module, action=action, allowed=on))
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

    # ------------------------------------------------------------ 基本
    def test_requires_login(self):
        resp = self.app.test_client().get("/search?q=x")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    def test_empty_keyword_returns_empty(self):
        self.assertEqual(self._search(""), [])
        self.assertEqual(self._search("   "), [])

    # ------------------------------------------------------------ 命中
    def test_find_contract_by_no(self):
        hits = self._search("HT-SRCH-0001")
        self.assertTrue(hits)
        first = hits[0]
        self.assertEqual(first["type"], "contract")
        self.assertEqual(first["title"], "HT-SRCH-0001")
        self.assertIn("/contracts/", first["url"])

    def test_find_contract_by_name_and_counterparty(self):
        for keyword in ("综合审判楼", "肥乡区人民法院"):
            hits = self._search(keyword)
            self.assertTrue(
                any(h["type"] == "contract" and h["title"] == "HT-SRCH-0001" for h in hits),
                f"关键字 {keyword} 应命中合同",
            )

    def test_find_customer_supplier_expiry(self):
        types = {h["type"] for h in self._search("肥乡")}
        self.assertIn("customer", types)

        hits = self._search("河北建材供应")
        self.assertTrue(any(h["type"] == "supplier" for h in hits))

        hits = self._search("资信证书")
        self.assertTrue(any(h["type"] == "expiry" for h in hits))

        hits = self._search("ZX-2026-0001")   # 证书号也能搜
        self.assertTrue(any(h["type"] == "expiry" for h in hits))

    # ------------------------------------------------------------ 权限与范围
    def test_permission_gate(self):
        try:
            self._grant(self.dept1, "contract", False)
            hits = self._search("HT-SRCH-0001")
            self.assertFalse([h for h in hits if h["type"] == "contract"],
                             "没有合同查看权时不应搜到合同")
        finally:
            self._grant(self.dept1, "contract", True)

    def test_scope_hides_other_dept(self):
        hits = self._search("乙部门")
        self.assertEqual(hits, [], "别的部门的客户与合同不应出现在搜索结果里")

    def test_super_admin_sees_all(self):
        hits = self._search("乙部门", user_id=self.admin_id)
        self.assertTrue(any(h["type"] == "contract" for h in hits))

    # ------------------------------------------------------------ 注入
    def test_like_wildcards_escaped(self):
        for keyword in ("%", "_", "%%"):
            self.assertEqual(self._search(keyword), [],
                             f"{keyword} 应被转义为普通字符，不能整表匹配")


if __name__ == "__main__":
    unittest.main()
