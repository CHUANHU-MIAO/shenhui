"""只读数据接口与交付模块开关的验证。

覆盖：
1. 接口默认关闭：未启用 → 403 api_disabled
2. 启用但没生成令牌 → 403 token_missing；令牌错 → 401
3. 正确令牌 → 200，返回 data / total / server_time
4. 金额以两位小数字符串返回（不让对方用浮点算丢分）
5. 分页与 updated_since 增量生效
6. 交付模块开关：关掉 supplier 后，超管也无权、路由 404、导航与首页待办不再出现供应商
7. 关闭的模块不出现在权限矩阵里
"""
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_api_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import MODULE_OFF_ENV  # noqa: E402
from extensions import db  # noqa: E402
from models import Contract, Customer, User, set_setting  # noqa: E402

TOKEN = "shk_test_token_1234567890"


class ApiAndModulesTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            cls.admin_id = admin.id
            cls.dept_id = admin.dept_id
            if Contract.query.filter_by(contract_no="HT-API-0001").first() is None:
                db.session.add(Contract(
                    contract_no="HT-API-0001", name="接口测试合同", type="销售合同",
                    amount=Decimal("1234.50"), status="active", region="邯郸",
                    sign_date=date.today(), owner_id=admin.id, owner_name=admin.real_name,
                    dept_id=admin.dept_id,
                ))
            db.session.commit()

        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    def tearDown(self):
        os.environ.pop(MODULE_OFF_ENV, None)
        with self.app.app_context():
            set_setting("api_enabled", "0")
            set_setting("api_token", "")
            db.session.commit()

    def _enable_api(self, token=TOKEN):
        with self.app.app_context():
            set_setting("api_enabled", "1")
            set_setting("api_token", token)
            db.session.commit()

    def _get(self, path, token=None, headers=None):
        h = dict(headers or {})
        if token:
            h["Authorization"] = "Bearer " + token
        return self.client.get(path, headers=h)

    # ------------------------------------------------------------ 认证
    def test_api_disabled_by_default(self):
        r = self._get("/api/v1/contracts", TOKEN)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.get_json()["code"], "api_disabled")

    def test_enabled_without_token(self):
        with self.app.app_context():
            set_setting("api_enabled", "1")
            db.session.commit()
        r = self._get("/api/v1/contracts", TOKEN)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.get_json()["code"], "token_missing")

    def test_wrong_token(self):
        self._enable_api()
        r = self._get("/api/v1/contracts", "shk_wrong")
        self.assertEqual(r.status_code, 401)

    def test_ping_needs_no_token(self):
        r = self.client.get("/api/v1/ping")
        self.assertEqual(r.status_code, 200)
        self.assertIn("server_time", r.get_json())

    # ------------------------------------------------------------ 数据
    def test_contracts_payload(self):
        self._enable_api()
        r = self._get("/api/v1/contracts?size=200", TOKEN)
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        # 同一个数据目录会被其他用例写入合同，这里只挑本用例建的那条
        rows = [x for x in body["data"] if x["contract_no"] == "HT-API-0001"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertIsInstance(row["amount"], str)
        self.assertEqual(row["amount"], "1234.50")
        self.assertEqual(row["status"], "active")

    def test_pagination(self):
        self._enable_api()
        body = self._get("/api/v1/contracts?page=1&size=1", TOKEN).get_json()
        self.assertEqual(body["page"], 1)
        self.assertEqual(body["size"], 1)
        self.assertGreaterEqual(body["total"], 1)

    def test_updated_since_filters(self):
        self._enable_api()
        future = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        body = self._get("/api/v1/contracts?updated_since=" + future, TOKEN).get_json()
        self.assertEqual(body["data"], [])

    def test_other_resources_ok(self):
        self._enable_api()
        for path in ("/api/v1/customers", "/api/v1/suppliers", "/api/v1/expiry-items"):
            r = self._get(path, TOKEN)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("data", r.get_json())

    def test_customers_excludes_soft_deleted(self):
        """D4：/api/v1/customers 必须过滤软删客户，不能裸查 Customer.query。

        用没有登录会话的独立 client，覆盖真实的「只带令牌」调用路径。
        """
        self._enable_api()
        with self.app.app_context():
            Customer.query.filter(Customer.customer_no.in_(
                ("API-D4-LIVE", "API-D4-DEL"))).delete(synchronize_session=False)
            db.session.add_all([
                Customer(
                    customer_no="API-D4-LIVE", name="接口在用客户",
                    std_name="接口在用客户", status="D4LIVE",
                    pool_status="private", owner_id=self.admin_id,
                    dept_id=self.dept_id,
                ),
                Customer(
                    customer_no="API-D4-DEL", name="接口已删客户",
                    std_name="接口已删客户", status="D4DEL",
                    pool_status="private", owner_id=self.admin_id,
                    dept_id=self.dept_id, is_deleted=True,
                    deleted_at=datetime.now(),
                ),
            ])
            db.session.commit()

        token_client = self.app.test_client()  # 无 Flask-Login 会话
        headers = {"Authorization": "Bearer " + TOKEN}
        live = token_client.get(
            "/api/v1/customers?status=D4LIVE&size=200", headers=headers).get_json()
        self.assertIn("API-D4-LIVE", {row["customer_no"] for row in live["data"]})

        deleted = token_client.get(
            "/api/v1/customers?status=D4DEL&size=200", headers=headers).get_json()
        self.assertEqual(deleted["data"], [])
        self.assertEqual(deleted["total"], 0)

    # ------------------------------------------------------------ 交付开关
    def test_disabled_module_hides_everything(self):
        os.environ[MODULE_OFF_ENV] = "supplier"
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            self.assertFalse(admin.has_permission("supplier", "view"))
            self.assertFalse(admin.has_permission("supplier", "edit"))
            # 未受影响的模块保持正常
            self.assertTrue(admin.has_permission("contract", "view"))

        self.assertEqual(self.client.get("/suppliers").status_code, 404)
        self.assertEqual(self.client.get("/suppliers/new").status_code, 404)

        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("供应商维护", html)

        admin_html = self.client.get("/admin").get_data(as_text=True)
        self.assertNotIn("供应商维护", admin_html)

    def test_disabled_module_restores(self):
        os.environ[MODULE_OFF_ENV] = "supplier"
        os.environ.pop(MODULE_OFF_ENV)
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            self.assertTrue(admin.has_permission("supplier", "view"))
        self.assertEqual(self.client.get("/suppliers").status_code, 200)

    def test_disabled_customer_also_hides_custom_fields(self):
        """自定义字段管理属于客户模块的附属页，关掉客户后要一起 404。"""
        os.environ[MODULE_OFF_ENV] = "customer"
        self.assertEqual(self.client.get("/customers").status_code, 404)
        self.assertEqual(self.client.get("/customers/fields").status_code, 404)
        self.assertEqual(self.client.get("/customers/import").status_code, 404)
        self.assertEqual(self.client.get("/customers/export").status_code, 404)
        os.environ.pop(MODULE_OFF_ENV)
        self.assertEqual(self.client.get("/customers/fields").status_code, 200)

    def test_delivery_profile_off_modules(self):
        """交付裁剪档：统一文件库、AI 助手；员工档案已交付可用。"""
        os.environ[MODULE_OFF_ENV] = "file_library,assistant"

        for path in ("/files", "/assistant"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.get("/employees").status_code, 200)
        # 印章与扩展功能整组已从产品中删除，直达地址一律 404
        for path in ("/seals", "/lab", "/lab/quote"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

        html = self.client.get("/").get_data(as_text=True)
        for word in ("统一文件库", "AI 助手", "扩展功能", "印章登记", "应收账龄"):
            self.assertNotIn(word, html, word)
        self.assertIn("员工档案", html)
        self.assertIn("应收账款", html)

        admin_html = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("员工档案", admin_html)
        self.assertNotIn("印章登记", admin_html)

    def test_delivery_profile_can_restore_one(self):
        """只恢复 AI 助手：文件库仍关闭，说明 key 是逐个生效的。"""
        os.environ[MODULE_OFF_ENV] = "file_library"
        self.assertEqual(self.client.get("/assistant").status_code, 200)
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("AI 助手", html)
        self.assertNotIn("统一文件库", html)


if __name__ == "__main__":
    unittest.main()
